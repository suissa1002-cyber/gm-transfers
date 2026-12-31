"""
שכבת DB לאפליקציית הקליטה.
תומך בשני מנועים: SQLite (פיתוח, ברירת מחדל) ו-PostgreSQL (Render, אם DATABASE_URL מוגדר).
ה-SQL נכתב עם placeholder אחיד `?` ומומר ל-`%s` עבור Postgres.

טבלאות:
  transfers       — פעולת העברה אחת (operationType=5): מקור/יעד/סטטוס/חותמות זמן/דגלי התראה
  transfer_items  — שורה לכל יחידה פיזית (פר-סריאל אם יש, אחרת פר-יחידת כמות)
  receive_scans   — לוג כל סריקה שבוצעה במסך הקליטה (audit)
"""

import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta

import config as cfg


def _norm_serial(s) -> str:
    """נרמול סריאל להשוואה: אותיות+ספרות בלבד, אותיות גדולות.
    מטפל בסריאלים עם לוכסן/מקף/רווח (למשל '35785/AGAAJF2SU03507')."""
    return re.sub(r"[^A-Za-z0-9]", "", str(s or "")).upper()


def _serial_tokens(s) -> list:
    return [_norm_serial(t) for t in re.split(r"[^A-Za-z0-9]+", str(s or "")) if _norm_serial(t)]


def _is_subsequence(small: str, big: str) -> bool:
    """האם small הוא תת-רצף של big (כל התווים מופיעים בסדר, לא בהכרח רצוף)."""
    it = iter(big)
    return all(ch in it for ch in small)


def _serial_loose_eq(scanned, stored) -> bool:
    """התאמה דטרמיניסטית-חזקה: מנורמל זהה, או אותם מקטעים בסדר הפוך
    (ברקודים עם לוכסן). לא כולל תת-רצף — זה נבדק רק במצב חד-משמעי."""
    ns, nt = _norm_serial(scanned), _norm_serial(stored)
    if not ns or not nt:
        return False
    if ns == nt:
        return True
    st, sc = _serial_tokens(stored), _serial_tokens(scanned)
    if len(st) >= 2 and sorted(st) == sorted(sc):
        return True
    if len(st) == 2 and ns in (st[0] + st[1], st[1] + st[0]):
        return True
    short, lng = (ns, nt) if len(ns) <= len(nt) else (nt, ns)
    return len(short) >= 8 and (lng.endswith(short) or lng.startswith(short))


def _serial_subseq_match(scanned, stored) -> bool:
    """התאמת תת-רצף — לסורק מצלמה שמשמיט תווים אך שומר על הסדר
    (למשל 'L1729000001F7P00YU3B' נקרא כ-'1729000001700U3').
    גייטים: סרוק ≥10 תווים ו-≥55% מאורך המאוחסן. בטוח רק במצב חד-משמעי
    (מתאים לבדיוק מכשיר ממתין אחד) — נאכף ב-receive_scan."""
    ns, nt = _norm_serial(scanned), _norm_serial(stored)
    if len(ns) < 10 or not nt or len(ns) < 0.55 * len(nt):
        return False
    return _is_subsequence(ns, nt)

_USE_PG = bool(cfg.DATABASE_URL)
_lock = threading.RLock()
# סכמה ייעודית ב-Postgres כדי לבודד את הטבלאות שלנו (חולקים instance עם stock_watcher)
_PG_SCHEMA = os.getenv("PG_SCHEMA", "transfers_app")

_pool = None
if _USE_PG:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    # מאגר חיבורים — חיבורים נשמרים וממוחזרים במקום לפתוח חיבור חדש (TLS+auth+
    # search_path) בכל שאילתה. זה היה צוואר הבקבוק: טעינת הזמנות = עשרות שאילתות
    # קטנות × ~120ms חיבור כל אחת. עם pool — מילישניות. max_size קטן כי חולקים
    # instance עם stock_watcher.
    def _pg_configure(c):
        # מגדיר search_path פעם אחת לכל חיבור חדש ב-pool, ומקבע (commit) כדי
        # שלא יתאפס ב-rollback של טרנזקציה מאוחרת.
        c.execute(f"SET search_path TO {_PG_SCHEMA}")
        c.commit()

    # max_size מוגדר ב-env כי web ו-worker חולקים את ה-Postgres (+ stock_watcher);
    # מגבילים סך החיבורים. web=8, worker=4 (פחות מקביליות).
    _POOL_MAX = int(os.getenv("DB_POOL_MAX", "8"))
    _pool = ConnectionPool(
        cfg.DATABASE_URL, min_size=1, max_size=_POOL_MAX, timeout=20,
        kwargs={"row_factory": dict_row, "autocommit": False},
        configure=_pg_configure, open=True,
    )
else:
    import sqlite3


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _q(sql: str) -> str:
    """המרת placeholders: SQLite משתמש ב-? , Postgres ב-%s ."""
    return sql.replace("?", "%s") if _USE_PG else sql


@contextmanager
def _conn():
    """חיבור DB עם dict-rows. Postgres — מתוך ה-pool (חיבורים ממוחזרים, ללא נעילה
    גלובלית → web ו-jobs רצים במקביל). SQLite — חיבור-לכל-קריאה תחת נעילה (כותב יחיד)."""
    if _USE_PG:
        with _pool.connection() as conn:      # search_path מוגדר ב-configure ביצירת החיבור
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    else:
        with _lock:
            conn = sqlite3.connect(cfg.SQLITE_PATH)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


# Postgres רוצה SERIAL/BIGINT; SQLite רוצה INTEGER PRIMARY KEY AUTOINCREMENT.
_PK = "BIGSERIAL PRIMARY KEY" if _USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"

_SCHEMA = [
    f"""
    CREATE TABLE IF NOT EXISTS transfers (
        op_id          TEXT PRIMARY KEY,
        from_branch_id INTEGER,
        to_branch_id   INTEGER,
        op_type        INTEGER,
        employee       TEXT,
        created_at     TEXT,
        first_seen     TEXT,
        total_units    INTEGER DEFAULT 0,
        received_units INTEGER DEFAULT 0,
        status         TEXT DEFAULT 'in_transit',   -- in_transit | partial | received | closed
        received_at    TEXT,
        close_reason   TEXT,
        closed_by      TEXT,
        notified_new   INTEGER DEFAULT 0,
        reminded       INTEGER DEFAULT 0,
        escalated      INTEGER DEFAULT 0
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS transfer_items (
        id           {_PK},
        op_id        TEXT NOT NULL,
        product_id   TEXT,
        name         TEXT,
        serial       TEXT,            -- NULL/'' כשהמוצר לא מנוהל-סריאל
        barcode      TEXT,            -- ברקוד המוצר (למוצרים לא-סידוריים)
        line_idx     INTEGER DEFAULT 0,
        received     INTEGER DEFAULT 0,
        received_at  TEXT,
        received_by  TEXT,
        received_method TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS receive_scans (
        id           {pk},
        op_id        TEXT,
        branch_id    INTEGER,
        scanned_code TEXT,
        matched      INTEGER DEFAULT 0,   -- 1 אם הותאם לפריט צפוי
        item_id      BIGINT,
        scanned_at   TEXT,
        note         TEXT,
        method       TEXT                 -- scanner | manual | paste
    )
    """.format(pk=_PK),
    """
    CREATE TABLE IF NOT EXISTS serial_index (
        serial       TEXT PRIMARY KEY,
        product_id   TEXT,
        product_name TEXT,
        synced_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS misroutes (
        id                 {pk},
        serial             TEXT,
        product_name       TEXT,
        expected_branch_id INTEGER,
        scanned_branch_id  INTEGER,
        scanned_by         TEXT,
        created_at         TEXT,
        status             TEXT DEFAULT 'open',   -- open | resolved
        resolved_at        TEXT,
        resolved_reason    TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_items_op ON transfer_items(op_id)",
    "CREATE INDEX IF NOT EXISTS idx_items_serial ON transfer_items(serial)",
    "CREATE INDEX IF NOT EXISTS idx_items_barcode ON transfer_items(barcode)",
    """
    CREATE TABLE IF NOT EXISTS rebalance (
        id           {pk},
        product_id   TEXT,
        name         TEXT,
        kind         TEXT,          -- serial | barcode
        stock_json   TEXT,          -- JSON branch to qty
        needs_json   TEXT,          -- JSON list of branchIds with 0
        surplus_json TEXT,          -- JSON list of branchIds with 2 or more
        scanned_at   TEXT
    )
    """.format(pk=_PK),
    """
    CREATE TABLE IF NOT EXISTS transfer_plan (
        id          {pk},
        product_id  TEXT,
        name        TEXT,
        from_branch INTEGER,
        to_branch   INTEGER,
        qty         INTEGER DEFAULT 1,
        created_at  TEXT
    )
    """.format(pk=_PK),
    # ── 13/10/2026: משתמשי GreenOS — כניסה אישית והרשאות לפי פיצ'ר (perms.py) ──
    """
    CREATE TABLE IF NOT EXISTS users (
        id          {pk},
        username    TEXT UNIQUE,
        name        TEXT,
        pw_hash     TEXT,
        role        TEXT DEFAULT 'user',
        perms       TEXT DEFAULT '[]',
        active      INTEGER DEFAULT 1,
        created_at  TEXT,
        last_login  TEXT
    )
    """.format(pk=_PK),
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        token_hash   TEXT PRIMARY KEY,
        user_id      INTEGER,
        device_token TEXT,
        created_at   TEXT,
        last_seen    TEXT,
        expires_at   TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions(user_id)",
    # ── 13/10/2026: צ'אט צוות פנימי — חדר אחד, תיוג (@), קבצים/תמונות, קישור לשיחת לקוח ──
    # הבייטים של קובץ מצורף נשמרים ב-wa_media_blob תחת 'chat:<uuid>' (אותו מנגנון הגשה).
    """
    CREATE TABLE IF NOT EXISTS team_chat (
        id           {pk},
        user_id      INTEGER,
        user_name    TEXT,
        text         TEXT,
        mentions     TEXT DEFAULT '[]',
        attach_key   TEXT,
        attach_name  TEXT,
        attach_mime  TEXT,
        attach_size  INTEGER,
        wa_phone     TEXT,
        reply_to     INTEGER,
        ts           BIGINT,
        created_at   TEXT,
        deleted      INTEGER DEFAULT 0,
        topic_id     INTEGER DEFAULT 0,
        system       INTEGER DEFAULT 0
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_team_chat_topic ON team_chat(topic_id, id)",
    # ── GreenDay · לוח מוצרים (15/10/2026) — מראה של Monday 2014994464, שלב 1 (ראה greenday.py) ──
    """
    CREATE TABLE IF NOT EXISTS gd_product (
        id             {pk},
        monday_id      TEXT UNIQUE,
        name           TEXT,
        grp            TEXT,
        status         TEXT,
        price          REAL,
        pos_sku        TEXT,
        colors         TEXT,
        storages       TEXT DEFAULT '[]',
        notes          TEXT,
        image_link     TEXT,
        wc_id          TEXT,
        list_type      TEXT,
        mdate          TEXT,
        monday_created TEXT,
        monday_updated TEXT,
        synced_at      TEXT,
        deleted        INTEGER DEFAULT 0
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_gd_product_grp ON gd_product(grp)",
    """
    CREATE TABLE IF NOT EXISTS gd_product_sub (
        monday_id    TEXT PRIMARY KEY,
        product_mid  TEXT,
        pos          INTEGER,
        name         TEXT,
        notes        TEXT,
        colors       TEXT,
        price        TEXT,
        warranty     TEXT,
        link         TEXT,
        status       TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gd_sub_product ON gd_product_sub(product_mid)",
    """
    CREATE TABLE IF NOT EXISTS gd_product_update (
        monday_id    TEXT PRIMARY KEY,
        product_mid  TEXT,
        author       TEXT,
        body         TEXT,
        created_at   TEXT,
        assets       TEXT DEFAULT '[]',
        replies      TEXT DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gd_upd_product ON gd_product_update(product_mid)",
    # תזכורות פנימיות על מוצר (18/10/2026) — "המבצע מסתיים היום, להאריך?" · לא מפעילות סוכנים
    """
    CREATE TABLE IF NOT EXISTS gd_reminder (
        id           {pk},
        product_mid  TEXT,
        due_date     TEXT,
        text         TEXT,
        created_by   TEXT,
        created_at   TEXT,
        done_at      TEXT,
        done_by      TEXT,
        notified_at  TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_gd_rem_due ON gd_reminder(done_at, due_date)",
    # חשבונית ספק (21/10/2026): מסמך שהועלה לנושא ב-GreenDay ↔ כניסה למלאי ב-NewOrder
    """
    CREATE TABLE IF NOT EXISTS supplier_invoice (
        id           {pk},
        topic_id     INTEGER,
        attach_key   TEXT,
        mime         TEXT,
        uploaded_by  INTEGER,
        uploaded_name TEXT,
        status       TEXT DEFAULT 'pending',
        extracted    TEXT,
        result       TEXT,
        error        TEXT,
        attempts     INTEGER DEFAULT 0,
        created_at   TEXT,
        checked_at   TEXT,
        notified     TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_si_topic ON supplier_invoice(topic_id)",
    # נושא/טיקט (מיני-Slack): שאלה / בקשה / משימה, עם אחראים וסטטוס. topic_id=0 = ערוץ "כללי".
    """
    CREATE TABLE IF NOT EXISTS team_topic (
        id           {pk},
        title        TEXT,
        kind         TEXT DEFAULT 'question',
        status       TEXT DEFAULT 'open',
        created_by   INTEGER,
        created_name TEXT,
        assignees    TEXT DEFAULT '[]',
        wa_phone     TEXT,
        created_at   TEXT,
        last_ts      BIGINT,
        closed_name  TEXT,
        closed_at    TEXT
    )
    """.format(pk=_PK),
    """
    CREATE TABLE IF NOT EXISTS team_chat_read (
        user_id  INTEGER,
        topic_id INTEGER,
        last_id  INTEGER,
        PRIMARY KEY (user_id, topic_id)
    )
    """,
    # ── 05/10/2026: בקשת העברה להזמנה שבוצעה בפועל בקופה. שורת transfer_plan נמחקת
    # ברגע ההתאמה, ואיתה הקשר להזמנה — אז נשמר כאן order↔op כדי שההזמנה תציג
    # "הועבר מ-X — ממתין לקליטה" עד שהמוצר נקלט. ──
    """
    CREATE TABLE IF NOT EXISTS plan_fulfilled (
        id           {pk},
        order_number TEXT,
        op_id        TEXT,
        from_branch  INTEGER,
        to_branch    INTEGER,
        product_id   TEXT,
        name         TEXT,
        qty          INTEGER DEFAULT 1,
        created_at   TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_plan_fulfilled_order ON plan_fulfilled(order_number)",
    """
    CREATE TABLE IF NOT EXISTS broadcasts (
        branch_id    INTEGER PRIMARY KEY,
        broadcast_at TEXT
    )
    """,
    # ── מאגר מכירות (Sales Cache) — נבנה מ-/api/Documents/line-items ──
    # qty חתום: מכירה (docType 0) חיובי, החזרה/זיכוי (docType 5) שלילי → SUM(qty)=מכירה נטו
    """
    CREATE TABLE IF NOT EXISTS sales (
        id          {pk},
        doc_id      TEXT,
        line_no     INTEGER,
        product_id  TEXT,
        name        TEXT,
        qty         REAL,
        price       REAL,
        serial      TEXT,
        branch_id   INTEGER,
        doc_type    INTEGER,
        sale_date   TEXT,
        UNIQUE(doc_id, line_no)
    )
    """.format(pk=_PK),
    # מצב איסוף מצטבר (cursor): מפתח→ערך
    """
    CREATE TABLE IF NOT EXISTS sales_ingest_state (
        k  TEXT PRIMARY KEY,
        v  TEXT
    )
    """,
    # הורדות מלאי בסניף מרלוג (operationType=2). חצי-קופה — הורדה = מכירה בפועל.
    """
    CREATE TABLE IF NOT EXISTS removals (
        id          {pk},
        op_id       TEXT,
        line_no     INTEGER,
        product_id  TEXT,
        name        TEXT,
        qty         REAL,
        serials     TEXT,
        employee    TEXT,
        note        TEXT,
        branch_id   INTEGER,
        removed_at  TEXT,
        UNIQUE(op_id, line_no)
    )
    """.format(pk=_PK),
    # מכשירים מאושרים — device allowlist (אבטחת גישה לאפליקציה)
    """
    CREATE TABLE IF NOT EXISTS devices (
        token       TEXT PRIMARY KEY,
        name        TEXT,
        status      TEXT DEFAULT 'pending',   -- pending / approved / denied
        auto        INTEGER DEFAULT 0,        -- 1 = אושר אוטומטית (מכשיר קיים)
        ua          TEXT,
        ip          TEXT,
        branch_hint TEXT,
        created_at  TEXT,
        approved_at TEXT,
        last_seen   TEXT
    )
    """,
    # קטלוג מוצרים (cache ב-DB) — שורד restart; נבנה ע"י job מתוזמן, לא בכל בקשה.
    # כך המלצות ההזמנה קוראות מ-DB (מיידי, 0 קריאות NewOrder) ולא מפוצצות את הטוקן המשותף.
    """
    CREATE TABLE IF NOT EXISTS catalog (
        product_id  TEXT PRIMARY KEY,
        name        TEXT,
        stock       REAL,
        supplier    TEXT,
        category    TEXT,
        kind        TEXT,
        barcode     TEXT,
        active      INTEGER,
        is_stock    INTEGER,
        updated_at  TEXT
    )
    """,
    # טיוטת הזמנה (רשימה שטוחה; מקביל ל-transfer_plan)
    """
    CREATE TABLE IF NOT EXISTS order_plan (
        id          {pk},
        product_id  TEXT,
        name        TEXT,
        qty         INTEGER DEFAULT 1,
        supplier    TEXT,
        category    TEXT,
        kind        TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    # 💬 וואטסאפ: שכבת מטא משלנו מעל ConnectOp (מעקב/הערות) — "מתקדם יותר מקונקטופ"
    """
    CREATE TABLE IF NOT EXISTS wa_meta (
        phone       TEXT PRIMARY KEY,
        star        INTEGER DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS wa_notes (
        id          {pk},
        phone       TEXT,
        text        TEXT,
        author      TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_wa_notes_phone ON wa_notes(phone)",
    # תשובות מוכנות (canned replies) לשליחה מהירה בוואטסאפ
    """
    CREATE TABLE IF NOT EXISTS wa_canned (
        id          {pk},
        title       TEXT,
        text        TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    # קישורי תשלום מהירים (ללא הזמנת WC) — קונסולת מעקב: סטטוס, אישור, 4 ספרות
    """
    CREATE TABLE IF NOT EXISTS pay_links (
        id          {pk},
        pru         TEXT,
        descr       TEXT,
        amount      REAL,
        name        TEXT,
        phone       TEXT,
        status      TEXT DEFAULT 'pending',
        tx          TEXT,
        approval    TEXT,
        four_digits TEXT,
        brand       TEXT,
        created_at  TEXT,
        paid_at     TEXT
    )
    """.format(pk=_PK),
    # יומן צל להודעות שנשלחו ישירות דרך Meta Cloud API (תבניות כפתור, reply) —
    # הן לא מופיעות בשיחה של ConnectOp, אז נשמרות כאן וממוזגות לתצוגת השיחה
    """
    CREATE TABLE IF NOT EXISTS wa_shadow (
        id            {pk},
        phone         TEXT,
        wamid         TEXT,
        text          TEXT,
        reply_to      TEXT,
        reply_preview TEXT,
        ts            BIGINT,
        created_at    TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_wa_shadow_phone ON wa_shadow(phone)",
    # ── מערכת התראות משמרות: עובדים רשומים (שם ↔ telegram_id) לקבלת DM על שידור העברה ──
    """
    CREATE TABLE IF NOT EXISTS shift_employees (
        id            {pk},
        name          TEXT,
        telegram_id   TEXT UNIQUE,
        registered_at TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_shift_emp_name ON shift_employees(name)",
    # ── סידור עבודה שבועי (מזין את התראות המשמרת) ──
    """
    CREATE TABLE IF NOT EXISTS shift_roster (
        id         {pk},
        branch_id  INTEGER,
        dow        INTEGER,
        employee   TEXT,
        hours      TEXT,
        updated_at TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_shift_roster_bd ON shift_roster(branch_id, dow)",
    # ── התראות משמרת שנדחו (שודרו מחוץ לשעות) — נשלחות בבוקר הפתיחה ──
    """
    CREATE TABLE IF NOT EXISTS pending_shift_alerts (
        id         {pk},
        branch_id  INTEGER,
        text       TEXT,
        created_at TEXT
    )
    """.format(pk=_PK),
    # ── יומן שיחות טלפון ממרכזיית 1com (webhook) — זיהוי לקוח לפי מספר ──
    """
    CREATE TABLE IF NOT EXISTS pbx_calls (
        id           {pk},
        phone        TEXT,
        direction    TEXT,
        uid          TEXT,
        matched_name TEXT,
        orders       INTEGER,
        last_status  TEXT,
        ts           TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_pbx_calls_phone ON pbx_calls(phone)",
    # נתיב שיחה חי שנלכד מ-CHANNELS (worker רקע) — מדויק לכל שיחה כולל שלא נענו.
    # מקור האמת לתיוג היסטוריה/אנליטיקה (CDR לבדו לא יכול לשחזר סניף לשיחה שלא נענתה).
    # handled_at = סומן 'טופל' במעקב מחמצות; answered=1 אם נציג ענה בפועל.
    """
    CREATE TABLE IF NOT EXISTS pbx_route (
        uid        TEXT PRIMARY KEY,
        phone      TEXT,
        route      TEXT,
        branch     TEXT,
        answered   INTEGER DEFAULT 0,
        first_ts   TEXT,
        last_ts    TEXT,
        handled_at TEXT,
        note       TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pbx_route_phone ON pbx_route(phone)",
    # ── WhatsApp עצמאי (פרויקט ניתוק קונקטופ) — חנות ההודעות שלנו ──
    # מתמלאת מ-webhook ישיר של מטא. כל הודעה (נכנסת/יוצאת) + מדיה + סטטוס מסירה.
    """
    CREATE TABLE IF NOT EXISTS wa_msg (
        id            {pk},
        wamid         TEXT,
        phone         TEXT,
        direction     TEXT,
        type          TEXT,
        text          TEXT,
        media_id      TEXT,
        media_mime    TEXT,
        media_name    TEXT,
        media_url     TEXT,
        reply_to      TEXT,
        ts            BIGINT,
        status        TEXT,
        raw           TEXT,
        created_at    TEXT
    )
    """.format(pk=_PK),
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_wa_msg_wamid ON wa_msg(wamid)",
    "CREATE INDEX IF NOT EXISTS idx_wa_msg_phone_ts ON wa_msg(phone, ts)",
    # אנשי קשר + מצב חלון 24ש (last_in_ts) + דגלים
    """
    CREATE TABLE IF NOT EXISTS wa_contact (
        phone        TEXT PRIMARY KEY,
        name         TEXT,
        wa_id        TEXT,
        last_in_ts   BIGINT,
        last_msg_ts  BIGINT,
        live_chat    INTEGER DEFAULT 0,
        unread       INTEGER DEFAULT 0,
        archived     INTEGER DEFAULT 0,
        updated_at   TEXT
    )
    """,
    # מעקב backfill — אילו שיחות כבר נשאבו (resumable: לדלג עליהן בריצה הבאה)
    "CREATE TABLE IF NOT EXISTS wa_backfill_done (phone TEXT PRIMARY KEY, done_at TEXT)",
    # שליחה מתוזמנת — "שלח בשעה X". רץ בצד שרת (GreenOS תמיד פעיל), לא תלוי בסשן/אורי.
    """
    CREATE TABLE IF NOT EXISTS wa_scheduled (
        id           {pk},
        phone        TEXT,
        text         TEXT,
        name         TEXT,
        order_number TEXT,
        total        TEXT,
        pru          TEXT,
        descr        TEXT,
        send_at      TEXT,
        status       TEXT DEFAULT 'pending',
        created_by   TEXT,
        created_at   TEXT,
        sent_at      TEXT,
        via          TEXT,
        err          TEXT
    )
    """.format(pk=_PK),
    # שינוי סטטוס הזמנה מתוזמן (רץ בשרת — לא תלוי ב-Claude/מחשב פתוח)
    """
    CREATE TABLE IF NOT EXISTS scheduled_status (
        id           {pk},
        order_id     TEXT,
        order_number TEXT,
        status       TEXT,
        status_label TEXT,
        run_at       TEXT,
        state        TEXT DEFAULT 'pending',
        created_by   TEXT,
        created_at   TEXT,
        done_at      TEXT,
        err          TEXT
    )
    """.format(pk=_PK),
    # שלב 6 — בוט native: מצב שיחה לכל לקוח (איפה הוא בעץ הזרימה)
    """
    CREATE TABLE IF NOT EXISTS wa_bot_session (
        phone       TEXT PRIMARY KEY,
        state       TEXT,
        data        TEXT,
        updated_at  TEXT
    )
    """,
    # חשבוניות לקוח שנקלטו ממייל (הקופה שולחת עותק מקור ל-greenmobile.eshop@gmail)
    # — לשליחה חוזרת ללקוח בוואטסאפ בלי להיכנס לקופה. ה-PDF נשמר base64.
    """
    CREATE TABLE IF NOT EXISTS customer_invoices (
        id            {pk},
        doc_number    TEXT,
        doc_type      TEXT,
        total         TEXT,
        issued_date   TEXT,
        customer_name TEXT,
        customer_phone TEXT,
        order_number  TEXT,
        filename      TEXT,
        subject       TEXT,
        email_uid     TEXT,
        pdf_b64       TEXT,
        captured_at   TEXT
    )
    """.format(pk=_PK),
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cust_inv_uid ON customer_invoices(email_uid)",
    "CREATE INDEX IF NOT EXISTS idx_cust_inv_phone ON customer_invoices(customer_phone)",
    "CREATE INDEX IF NOT EXISTS idx_cust_inv_doc ON customer_invoices(doc_number)",
    # תור משימות לסוכן אורי (claude על המק של אסי, חיוב Max — לא API)
    """
    CREATE TABLE IF NOT EXISTS uri_jobs (
        id          {pk},
        phone       TEXT,
        question    TEXT,
        status      TEXT DEFAULT 'pending',
        answer      TEXT,
        created_at  TEXT,
        answered_at TEXT
    )
    """.format(pk=_PK),
    # מנויי Web Push (PWA באייפון/דסקטופ) להתראות וואטסאפ
    """
    CREATE TABLE IF NOT EXISTS wa_push_subs (
        id          {pk},
        endpoint    TEXT UNIQUE,
        sub         TEXT,
        ua          TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_misroutes_serial ON misroutes(serial)",
    "CREATE INDEX IF NOT EXISTS idx_misroutes_status ON misroutes(status)",
    "CREATE INDEX IF NOT EXISTS idx_transfers_to ON transfers(to_branch_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_sales_product ON sales(product_id, sale_date)",
    "CREATE INDEX IF NOT EXISTS idx_sales_date ON sales(sale_date)",
    "CREATE INDEX IF NOT EXISTS idx_removals_product ON removals(product_id, removed_at)",
    "CREATE INDEX IF NOT EXISTS idx_removals_date ON removals(removed_at)",
    # גיבוי מדיה נכנסת ממטא (תמונות/מסמכים) — base64, כדי שלא יאבד כשמטא ימחק (~30 יום)
    """
    CREATE TABLE IF NOT EXISTS wa_media_blob (
        wamid       TEXT PRIMARY KEY,
        mime        TEXT,
        b64         TEXT,
        created_at  TEXT
    )
    """,
    # מדיה שמורה פר-לקוח — הועלתה ידנית בקונסולה לתיוק, בלי שליחה בשיחה.
    # ה-bytes נשמרים ב-wa_media_blob תחת המפתח 'sv:<id>' (אותו מנגנון הגשה/גיבוי).
    """
    CREATE TABLE IF NOT EXISTS wa_saved_media (
        id          {pk},
        phone       TEXT,
        mime        TEXT,
        caption     TEXT,
        author      TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_saved_media_phone ON wa_saved_media(phone)",
    # פלייבוק שירותי לאלה — לקחים שנצברים מהעבודה (מוזרק לפרומפט הבוט והפאנל)
    """
    CREATE TABLE IF NOT EXISTS service_kb (
        id          {pk},
        lesson      TEXT,
        created_by  TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    # למידה-מהשיחות של אלה: טיוטות לקחים ושאלות לאסי — ממתינים לאישור/תשובה
    """
    CREATE TABLE IF NOT EXISTS kb_pending (
        id          {pk},
        kind        TEXT,
        phone       TEXT,
        case_txt    TEXT,
        text        TEXT,
        created_at  TEXT
    )
    """.format(pk=_PK),
    # לוג טריאז' הונאות — ורדיקט לכל הזמנת קוד + התוצאה בפועל (לכיול והכשרת אוטומציה)
    """
    CREATE TABLE IF NOT EXISTS fraud_log (
        order_number  TEXT PRIMARY KEY,
        level         TEXT,
        risk          INTEGER,
        protected     INTEGER,
        method        TEXT,
        total         REAL,
        reasons       TEXT,
        signals       TEXT,
        triaged_at    BIGINT,
        wc_status     TEXT,
        outcome       TEXT,
        outcome_at    BIGINT,
        outcome_by    TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fraud_log_level ON fraud_log(level)",
    "CREATE INDEX IF NOT EXISTS idx_fraud_log_outcome ON fraud_log(outcome)",
    # Stellr — מיפוי מוצרי WC → productRef, ולוג קודים שהונפקו (line_ref ייחודי = חסם כפל-הנפקה)
    """
    CREATE TABLE IF NOT EXISTS stellr_map (
        wc_key      TEXT PRIMARY KEY,
        wc_name     TEXT,
        product_ref TEXT,
        value       REAL,
        active      INTEGER DEFAULT 1,
        updated_at  BIGINT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stellr_codes (
        id           {pk},
        order_number TEXT,
        line_ref     TEXT UNIQUE,
        wc_name      TEXT,
        product_ref  TEXT,
        value        REAL,
        currency     TEXT,
        mode         TEXT,
        status       TEXT,
        tx_id        TEXT,
        pan          TEXT,
        pin          TEXT,
        error        TEXT,
        created_at   BIGINT,
        sent_at      BIGINT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_stellr_codes_order ON stellr_codes(order_number)",
    # בקשות הנפקה מקופה ידנית (סיטי) — דורשות אישור אסי בטלגרם לפני הנפקה
    """
    CREATE TABLE IF NOT EXISTS stellr_requests (
        id           {pk},
        branch       TEXT,
        items        TEXT,
        phone        TEXT,
        mode         TEXT,
        status       TEXT DEFAULT 'pending',
        requested_by TEXT,
        created_at   BIGINT,
        decided_at   BIGINT,
        error        TEXT
    )
    """.format(pk=_PK),
    # ── תזמון מענה (אלה): שליחת הודעה ללקוח בשעה עתידית שאסי ביקש בפאנל ──
    f"""
    CREATE TABLE IF NOT EXISTS scheduled_sends (
        id         {_PK},
        phone      TEXT,
        text       TEXT,
        send_at    BIGINT,
        status     TEXT DEFAULT 'pending',
        created_by TEXT,
        created_at BIGINT,
        sent_at    BIGINT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sched_sends_due ON scheduled_sends(status, send_at)",
    # Green Care — דריסת הגדרות הגנה מורחבת פר מוצר-הורה (WooCommerce parent id).
    # ההגדרה חלה על כל הווריאציות (meta על ההורה). דריסה ריקה (NULL) = מחיר לפי נוסחה.
    """
    CREATE TABLE IF NOT EXISTS greencare_overrides (
        wc_product_id INTEGER PRIMARY KEY,
        enabled       INTEGER NOT NULL DEFAULT 1,
        tier_gc       INTEGER NOT NULL DEFAULT 1,
        tier_gcp      INTEGER NOT NULL DEFAULT 1,
        price_gc      REAL,
        price_gcp     REAL,
        updated_at    TEXT,
        updated_by    TEXT
    )
    """,
    # ── שירות-לקוח בתוך הזמנה: פוליסת Green Care שנמכרה ללקוח מסוים ──
    # plan: 'gc' (הרחבת שנה שנייה) / 'gcp' (הגנה מלאה 24ח'). start/end = תוקף.
    f"""
    CREATE TABLE IF NOT EXISTS greencare_policies (
        id             {_PK},
        order_id       INTEGER,
        customer_name  TEXT,
        customer_phone TEXT,
        wc_product_id  INTEGER,
        device_label   TEXT,
        plan           TEXT,
        price_paid     REAL,
        tl_deductible  REAL,
        start_date     TEXT,
        end_date       TEXT,
        status         TEXT DEFAULT 'active',
        created_at     TEXT,
        created_by     TEXT
    )
    """,
    # ── מימושי Green Care: component / screen / total_loss / repair ──
    f"""
    CREATE TABLE IF NOT EXISTS greencare_claims (
        id          {_PK},
        policy_id   INTEGER,
        claim_type  TEXT,
        claim_date  TEXT,
        note        TEXT,
        deductible  REAL,
        created_by  TEXT
    )
    """,
    # ── רשומת טרייד-אין פר-הזמנה (מכשיר ישן שנמסר תמורת זיכוי) ──
    f"""
    CREATE TABLE IF NOT EXISTS tradein_records (
        id          {_PK},
        order_id    INTEGER,
        brand       TEXT,
        model       TEXT,
        storage     TEXT,
        est_value   REAL,
        final_value REAL,
        status      TEXT DEFAULT 'pending_pickup',
        notes       TEXT,
        created_at  TEXT,
        updated_at  TEXT,
        created_by  TEXT
    )
    """,
    # מתגי שירות גלובליים (kv) — מקור-אמת לדגלי on/off שהאתר החי קורא
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key        TEXT PRIMARY KEY,
        value      TEXT,
        updated_at TEXT,
        updated_by TEXT
    )
    """,
    # תור "הורדה מהמלאי" — נקלט ב-GreenOS (מסך הקליטה בסיטי), ומוזן לקופה ע"י
    # סוכן ה-RPA על מכונת ה-Windows. פעולה אחת = תעודה אחת עם סכום כללי + פריטים.
    """
    CREATE TABLE IF NOT EXISTS pos_removals (
        id            {pk},
        created_at    TEXT,
        status        TEXT DEFAULT 'pending',   -- pending / applying / done / error / cancelled
        branch_id     INTEGER,                  -- סניף ההורדה (סיטי=3)
        employee_name TEXT,                     -- העובד שביצע (חובה)
        employee_no   TEXT,                     -- מס' עובד בקופה (אם ידוע)
        amount        REAL,                     -- סכום כללי לפעולה (נכנס ל"תיאור פעולה")
        note          TEXT,                     -- הערה חופשית (מצטרפת לתיאור)
        items         TEXT,                     -- JSON: [{{sku,name,qty,serial}}]
        created_by    TEXT,                     -- מי קלט (אדמין/מכשיר סניף)
        applied_at    TEXT,                     -- מתי הסוכן הזין לקופה
        pos_doc_no    TEXT,                     -- מס' תעודה שהקופה החזירה
        error         TEXT,                     -- סיבת הכשל האחרון (גם כשחוזר לתור)
        attempts      INTEGER DEFAULT 0,        -- כמה ניסיונות הזנה בוצעו
        next_try_at   TEXT,                     -- מתי מותר לנסות שוב (backoff)
        last_try_at   TEXT                      -- מתי נתפס לאחרונה (זיהוי תקיעה)
    )
    """.format(pk=_PK),
    # עדכונים מהמטה לסניפים — מחליף הודעות בקבוצת וואטסאפ. היתרון שבגללו
    # זה קיים: מיקוד לסניף, תוקף אוטומטי, ו**מי קרא** (branch_updates_reads).
    """
    CREATE TABLE IF NOT EXISTS branch_updates (
        id          {pk},
        created_at  TEXT,
        kind        TEXT,        -- deal / new / note / info
        title       TEXT,
        body        TEXT,
        image_url   TEXT,
        sku         TEXT,        -- מוצר מהקטלוג (מושך תמונה/מחיר/קישור)
        permalink   TEXT,
        price_now   REAL,
        price_old   REAL,
        branches    TEXT,        -- CSV של מזהי סניפים; ריק = כל הסניפים
        starts_at   TEXT,
        ends_at     TEXT,        -- ריק = ללא תוקף
        ack         INTEGER DEFAULT 0,   -- דורש אישור קריאה מפורש (נהלים)
        pinned      INTEGER DEFAULT 0,
        status      TEXT DEFAULT 'published',   -- published / draft / archived
        created_by  TEXT
    )
    """.format(pk=_PK),
    # קריאה/אישור לכל (עדכון, סניף) — הבסיס לדוח "2/5 סניפים קראו"
    """
    CREATE TABLE IF NOT EXISTS branch_update_questions (
        id          {pk},
        update_id   INTEGER,
        branch_id   INTEGER,
        employee    TEXT,
        text        TEXT,
        created_at  TEXT,
        answer      TEXT,
        answered_at TEXT,
        answered_by TEXT
    )
    """.format(pk=_PK),
    # ── הרשמה מוקדמת להשקה (אסי, 14/10/2026) ───────────────────────────────
    # למה טבלת קמפיינים ולא קוד קשיח ל-iPhone Duo: כל השקה הבאה (Galaxy, Pixel,
    # קונסולה) היא אותו תהליך בדיוק. הקמפיין נושא את השאלות שלו כ-JSON, והבוט
    # רק הולך על הרשימה — השקה חדשה = שורה בטבלה, לא דיפלוי.
    """
    CREATE TABLE IF NOT EXISTS preorder_campaigns (
        id          {pk},
        created_at  TEXT,
        slug        TEXT,        -- מזהה קצר (iphone-duo)
        title       TEXT,        -- שם לתצוגה (iPhone Duo)
        active      INTEGER DEFAULT 1,
        keywords    TEXT,        -- CSV לזיהוי ההודעה הנכנסת מהבאנר
        intro       TEXT,        -- הודעת האישור הראשונה (לפני השאלות)
        steps       TEXT,        -- JSON: [{{id,q,mode:buttons|list,opts:[[val,label],...]}}]
        outro       TEXT,        -- הודעת הסיום אחרי שכל השאלות נענו
        note        TEXT
    )
    """.format(pk=_PK),
    # ⚠️ הנרשם נשמר **לפני** השאלות (status=new). לקוח שנטש באמצע הוא עדיין ליד —
    # איבוד שלו היה הופך את כל הזרימה לחסרת ערך.
    """
    CREATE TABLE IF NOT EXISTS preorder_signups (
        id            {pk},
        created_at    TEXT,
        updated_at    TEXT,
        campaign      TEXT,       -- slug מ-preorder_campaigns
        phone         TEXT,
        name          TEXT,
        answers       TEXT,       -- JSON: {{step_id: value}}
        summary       TEXT,       -- תצוגה מוכנה ("Night Sky · 512GB")
        status        TEXT DEFAULT 'new',   -- new / contacted / ordered / cancelled
        source        TEXT DEFAULT 'bot',   -- bot / manual
        note          TEXT,
        contacted_at  TEXT,
        contacted_by  TEXT
    )
    """.format(pk=_PK),
    """
    CREATE TABLE IF NOT EXISTS branch_updates_reads (
        id         {pk},
        update_id  INTEGER,
        branch_id  INTEGER,
        employee   TEXT,
        read_at    TEXT,
        acked      INTEGER DEFAULT 0
    )
    """.format(pk=_PK),
    # ── 📦 GreenDay · סנכרון מלאי ספקים (19/10/2026) — ראה supplier_stock.py ──
    # ספק = קונפיג פרסור+כללים (JSON). מיפוי = ברקוד ספק → יחידה באתר, מאושר ידנית לפני סנכרון.
    """
    CREATE TABLE IF NOT EXISTS ss_supplier (
        id          {pk},
        skey        TEXT UNIQUE,
        name        TEXT,
        config      TEXT DEFAULT '{{}}',
        active      INTEGER DEFAULT 1,
        created_at  TEXT,
        updated_at  TEXT
    )
    """.format(pk=_PK),
    """
    CREATE TABLE IF NOT EXISTS ss_map (
        supplier_id       INTEGER NOT NULL,
        barcode           TEXT NOT NULL,
        model             TEXT,
        description       TEXT,
        wc_product_id     BIGINT,
        wc_variation_id   BIGINT,
        label             TEXT,
        confirmed         INTEGER DEFAULT 0,
        ignored           INTEGER DEFAULT 0,
        source            TEXT,       -- sku / model / seed / manual
        note              TEXT,
        confirmed_by      TEXT,
        confirmed_at      TEXT,
        first_seen_report INTEGER,
        updated_at        TEXT,
        PRIMARY KEY (supplier_id, barcode)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ss_report (
        id           {pk},
        supplier_id  INTEGER,
        file_name    TEXT,
        uploaded_by  TEXT,
        uploaded_at  TEXT,
        n_rows       INTEGER,
        rows         TEXT DEFAULT '[]'
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_ss_report_sup ON ss_report(supplier_id, id)",
    """
    CREATE TABLE IF NOT EXISTS ss_run (
        id           {pk},
        supplier_id  INTEGER,
        report_id    INTEGER,
        file_name    TEXT,
        started_by   TEXT,
        started_at   TEXT,
        finished_at  TEXT,
        status       TEXT DEFAULT 'running',   -- running / done / error
        phase        TEXT,
        total        INTEGER DEFAULT 0,
        done         INTEGER DEFAULT 0,
        summary      TEXT,
        diff         TEXT,
        results      TEXT,
        error        TEXT
    )
    """.format(pk=_PK),
    "CREATE INDEX IF NOT EXISTS idx_ss_run_sup ON ss_run(supplier_id, id)",
]


def init_db():
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            # יוצרים את הסכמה לפני הטבלאות (search_path כבר מצביע אליה)
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {_PG_SCHEMA}")
        for stmt in _SCHEMA:
            cur.execute(stmt)
    _migrate()


def _migrate():
    """מוסיף עמודות חדשות לטבלאות קיימות (idempotent)."""
    cols = [
        ("transfer_items", "received_method", "TEXT"),
        ("transfer_items", "barcode", "TEXT"),
        ("receive_scans",  "method", "TEXT"),
        ("transfers",      "close_reason", "TEXT"),
        ("transfers",      "closed_by", "TEXT"),
        ("removals",       "note", "TEXT"),
        # בקשות העברה: serial = יחידה ספציפית (להתאמה אוטומטית מול העברות);
        # bcast = מצב שידור למסך הסניף (0=לא שודר, 1=פעיל/מוצג, 2=נסגר ע"י הסניף)
        ("transfer_plan",  "serial", "TEXT"),
        ("transfer_plan",  "bcast", "INTEGER"),
        ("transfer_plan",  "created_by", "TEXT"),
        ("transfer_plan",  "note", "TEXT"),     # הערה חופשית לסניף (רשמי/eSIM וכו')
        ("wa_msg",         "err", "TEXT"),       # סיבת כשל מסירה ממטא (code · title)
        ("wa_msg",         "sent_by", "TEXT"),   # מי ענה: שם המשתמש / בוט / אוטומטי (13/10/2026)
        ("wa_msg",         "sent_kind", "TEXT"), # user|console|bot|system|scheduled
        ("wa_push_subs",   "user_id", "INTEGER"), # מכשיר של משתמש מחובר — לפוש תיוג בצ'אט צוות
        ("team_chat",      "likes", "TEXT"),       # [user_id,...] — "אהבתי" על עדכון (14/10/2026)
        ("team_chat",      "edited_at", "TEXT"),   # נערך
        ("team_topic",     "gd_mid", "TEXT"),      # נושא שנפתח על מוצר בלוח GreenDay (22/10/2026)
        ("shift_roster",   "week_start", "TEXT"), # תאריך ראשון של השבוע (YYYY-MM-DD) — סידור מתוארך
        ("pbx_calls",      "route", "TEXT"),       # היעד בשיחה (סיטי/מעבדה/הזמנות...) מ-1com
        ("pbx_calls",      "order_number", "TEXT"),
        ("pbx_calls",      "items", "TEXT"),
        # נעילת סניף: הסניף המאושר של המכשיר — שינוי רק באישור מנהל (טלגרם)
        ("devices",        "branch_locked", "TEXT"),
        # is_stock=0 → מוצר דיגיטלי/לא-מנוהל-מלאי (גיפט קארד/קוד) — מדלגים על שידור/OOS
        ("catalog",        "is_stock", "INTEGER"),
        # מספר הזמנת אתר מתוך החשבונית — מקשר חשבונית→הזמנה→לקוח
        ("customer_invoices", "order_number", "TEXT"),
        # מקור משימת אורי: panel (טיוטה לאסי) / bot (תשובה אוטומטית ללקוח)
        ("uri_jobs", "source", "TEXT"),
        ("pbx_route", "note", "TEXT"),    # הערה פנימית על שיחה (תיעוד/איכות מענה)
        # עמוד ניהול הקודים: מי הנפיק, מאיזה סניף, לאן נשלח (וואטסאפ) — לשקיפות ושחזור
        ("stellr_codes", "branch", "TEXT"),
        ("stellr_codes", "actor", "TEXT"),
        ("stellr_codes", "phone", "TEXT"),
        # פוליסת Green Care שנוצרת בסניף נקשרת למספר הסידורי (אין הזמנת אתר)
        ("greencare_policies", "serial", "TEXT"),
        # מס' חשבונית (קופה/אתר) — מוזן/נערך מאזור ניהול הפוליסות
        ("greencare_policies", "invoice_ref", "TEXT"),
        # רשת ביטחון להורדות מהמלאי: כשל אינו סופי — הפעולה חוזרת לתור ומנוסה
        # שוב (backoff), עד שהיא באמת יורדת. אסור שהורדה "תיעלם" בשגיאה.
        ("pos_removals", "attempts", "INTEGER"),
        ("pos_removals", "next_try_at", "TEXT"),
        ("pos_removals", "last_try_at", "TEXT"),
        # השקה שכבר הגיעה למלאי: פנייה של "מתעניין/מחיר/זמין" אינה הרשמה —
        # היא ליד חם שצריך אדם. ריק = אין מצב מלאי, הקמפיין נשאר רישום בלבד.
        ("preorder_campaigns", "inquiry_reply", "TEXT"),
    ]
    for table, col, typ in cols:
        try:
            with _conn() as c:
                cur = c.cursor()
                if _USE_PG:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {typ}")
                else:
                    cur.execute(f"PRAGMA table_info({table})")
                    have = {r["name"] for r in cur.fetchall()}
                    if col not in have:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        except Exception as e:  # noqa: BLE001
            import logging
            logging.getLogger("transfers.db").warning("migrate %s.%s: %s", table, col, e)


# ──────────────────────────────────────────────────────────────
# Poller upsert
# ──────────────────────────────────────────────────────────────
def transfer_exists(op_id: str) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT 1 FROM transfers WHERE op_id = ?"), (str(op_id),))
        return cur.fetchone() is not None


def _transfer_item_rows(op: dict) -> list:
    """שורות פריטים מפעולת העברה: פר-סריאל אם יש, אחרת פר-יחידת כמות (לפי ברקוד)."""
    items = []
    for idx, it in enumerate(op.get("stockItems", []) or []):
        pid = str(it.get("id") or "")
        name = it.get("name") or ""
        barcode = (it.get("barcode") or "").strip() or None
        serials = [s for s in (it.get("serials") or []) if s]
        if serials:
            for s in serials:
                items.append((pid, name, str(s), barcode, idx))
        else:
            qty = int(abs(it.get("quantity") or 0)) or 1
            for _ in range(qty):
                items.append((pid, name, None, barcode, idx))
    return items


def transfer_is_empty_recent(op_id: str, hours: int = 24) -> bool:
    """העברה שנקלטה **בלי פריטים** ועדיין פתוחה, ב-24 השעות האחרונות.

    ⚠️ 01/10/2026 (op 16372, סטאר→אתר): NewOrder כותבים את כותרת ההעברה לפני
    הפריטים. הפולר תפס אותה 41 שניות אחרי יצירה, ה-endpoint של הפריטים החזיר
    [] — וההעברה נכנסה עם 0 פריטים. upsert_transfer לא נוגע בהעברה קיימת, אז
    היא נשארה ריקה לתמיד (0/0), למרות שבקופה היה בה Xiaomi Smart Band 9 Active.
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT total_units, status, first_seen FROM transfers
                          WHERE op_id = ?"""), (str(op_id),))
        r = cur.fetchone()
    if not r or int(r["total_units"] or 0) != 0 or r["status"] not in ("in_transit", "partial"):
        return False
    try:
        seen = _dt.fromisoformat(str(r["first_seen"]))
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=_tz.utc)
        return _dt.now(_tz.utc) - seen < _td(hours=hours)
    except Exception:  # noqa: BLE001
        return False


def fill_empty_transfer(op: dict) -> int:
    """משלים פריטים להעברה שנקלטה ריקה. מחזיר כמה יחידות נוספו (0 = לא נגענו).
    נוגע **רק** בהעברה פתוחה עם total_units=0 — אף פעם לא דורס קליטה קיימת."""
    op_id = str(op.get("id") or "")
    items = _transfer_item_rows(op)
    if not op_id or not items:
        return 0
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT total_units, status FROM transfers WHERE op_id = ?"""), (op_id,))
        r = cur.fetchone()
        if not r or int(r["total_units"] or 0) != 0 or r["status"] not in ("in_transit", "partial"):
            return 0
        cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ?"), (op_id,))
        if int(cur.fetchone()["n"] or 0):
            return 0
        for (pid, name, serial, barcode, idx) in items:
            cur.execute(_q("""
                INSERT INTO transfer_items (op_id, product_id, name, serial, barcode, line_idx)
                VALUES (?, ?, ?, ?, ?, ?)
            """), (op_id, pid, name, serial, barcode, idx))
        cur.execute(_q("UPDATE transfers SET total_units = ? WHERE op_id = ?"), (len(items), op_id))
    return len(items)


def upsert_transfer(op: dict) -> bool:
    """
    מכניס/מעדכן פעולת העברה ואת פריטיה. מחזיר True אם זו פעולה חדשה (לראשונה ב-DB).
    `op` הוא אובייקט תנועת מלאי גולמי מ-NewOrder (stock-operations).
    למוצרים לא-סידוריים, אם ה-poller צירף `it["barcode"]` — הוא יישמר להתאמת סריקה.
    """
    op_id = str(op.get("id"))
    if not op_id:
        return False
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT op_id FROM transfers WHERE op_id = ?"), (op_id,))
        exists = cur.fetchone() is not None
        if exists:
            return False  # כבר קיים — לא נוגעים (סטטוס הקליטה מנוהל אצלנו, לא בקופה)

        items = _transfer_item_rows(op)
        total_units = len(items)
        cur.execute(_q("""
            INSERT INTO transfers
              (op_id, from_branch_id, to_branch_id, op_type, employee,
               created_at, first_seen, total_units, received_units, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'in_transit')
        """), (
            op_id,
            op.get("branchId"),
            op.get("receivingBranchId"),
            op.get("operationType"),
            op.get("employee") or "",
            op.get("createDate") or "",
            now_iso(),
            total_units,
        ))
        for (pid, name, serial, barcode, idx) in items:
            cur.execute(_q("""
                INSERT INTO transfer_items (op_id, product_id, name, serial, barcode, line_idx)
                VALUES (?, ?, ?, ?, ?, ?)
            """), (op_id, pid, name, serial, barcode, idx))
        return True


# ──────────────────────────────────────────────────────────────
# Queries לתצוגה
# ──────────────────────────────────────────────────────────────
def _row_to_dict(row) -> dict:
    return dict(row) if row is not None else None


def list_in_transit(to_branch_id: int) -> list[dict]:
    """העברות שטרם נקלטו במלואן, שמיועדות לסניף הנתון. כולל מונה התקדמות."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT * FROM transfers
            WHERE to_branch_id = ? AND status IN ('in_transit','partial')
            ORDER BY created_at DESC
        """), (to_branch_id,))
        return [dict(r) for r in cur.fetchall()]


def close_transfer(op_id: str, reason: str = "", by: str = "", kept_allowed: bool = False) -> dict:
    """סגירה ידנית: פריטים שלא נסרקו → חוסר (3); ההעברה יוצאת מהלוח עם סיבה.
    kept_allowed (אדמין בלבד) + סיבה 'נשאר בסניף המקור' → received=5 (החלטה, **לא חוסר**) —
    לא נספר בחוסרים, וההעברה נסגרת נקייה ('received') אם אין חוסר אמיתי אחר."""
    op_id = str(op_id)
    kept = kept_allowed and (reason or "").startswith("נשאר בסניף המקור")
    code = 5 if kept else 3
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE transfer_items SET received = ?, received_at = ?
            WHERE op_id = ? AND received = 0
        """), (code, now_iso(), op_id))
        cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ? AND received IN (1,2)"), (op_id,))
        rec = cur.fetchone()["n"]
        # 'נשאר במקור' ללא חוסר אמיתי → 'received' (נקייה); אחרת 'closed' (חוסר)
        status = "closed"
        if kept:
            cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ? AND received = 3"), (op_id,))
            status = "closed" if cur.fetchone()["n"] > 0 else "received"
        cur.execute(_q("""
            UPDATE transfers SET status=?, received_units=?,
                   received_at=COALESCE(received_at, ?), close_reason=?, closed_by=?
            WHERE op_id = ?
        """), (status, rec, now_iso(), reason, by, op_id))
    return get_transfer(op_id)


def resolve_transfer_received(op_id, by: str = "") -> dict:
    """תיקון ידני (אדמין): כרטיס שנסגר-כחוסר אך המכשיר בפועל הגיע/תקין → כל הפריטים
    מסומנים נקלטו (received=1) וההעברה → 'received' (יוצאת מלוח 'נסגר חוסר')."""
    op_id = str(op_id)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE transfer_items SET received = 1, "
                       "received_at = COALESCE(received_at, ?) WHERE op_id = ?"),
                    (now_iso(), op_id))
        cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ?"), (op_id,))
        n = cur.fetchone()["n"]
        cur.execute(_q("""UPDATE transfers SET status='received', received_units=?,
                       received_at=COALESCE(received_at, ?), closed_by=? WHERE op_id = ?"""),
                    (n, now_iso(), by, op_id))
    return get_transfer(op_id)


def get_transfer(op_id: str) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM transfers WHERE op_id = ?"), (str(op_id),))
        t = _row_to_dict(cur.fetchone())
        if not t:
            return None
        cur.execute(_q("""
            SELECT * FROM transfer_items WHERE op_id = ?
            ORDER BY line_idx, id
        """), (str(op_id),))
        t["items"] = [dict(r) for r in cur.fetchall()]
        return t


def serial_history(serial: str) -> dict:
    """כל ההעברות והסריקות של יחידה סידורית, מהחדש לישן. קריאה בלבד.
    מסך הקליטה מציג רק העברות פתוחות — אחרי שנקלט אין איפה לראות מי סרק ומתי (אסי, 29/12/2026)."""
    sn = str(serial or "").strip()
    if len(sn) < 5:
        return {"transfers": [], "scans": []}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT t.op_id, t.from_branch_id, t.to_branch_id, t.employee, t.created_at, t.status, t.closed_by,
                   t.close_reason, i.name, i.received, i.received_at, i.received_by, i.received_method
            FROM transfer_items i JOIN transfers t ON t.op_id = i.op_id
            WHERE i.serial = ? ORDER BY t.created_at DESC, i.id DESC LIMIT 50"""), (sn,))
        tr = [dict(r) for r in cur.fetchall()]
        cur.execute(_q("""SELECT op_id, branch_id, matched, scanned_at, note, method FROM receive_scans
                          WHERE scanned_code = ? ORDER BY id DESC LIMIT 50"""), (sn,))
        return {"transfers": tr, "scans": [dict(r) for r in cur.fetchall()]}


def receive_item_manual(item_id, op_id, employee=None) -> dict:
    """קליטה ידנית של פריט **ללא סריאל וללא ברקוד** (אין מה לסרוק — למשל מארז Corsair).
    מסמן את השורה הספציפית כנקלטה (received=1, method=manual). ⚠️ גארד: רק פריט שאין לו
    serial וגם אין barcode — כדי שלא יעקפו סריקה של פריט סידורי. מחזיר {matched, transfer}."""
    received_by = (employee or "").strip() or "ידני"
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM transfer_items WHERE id = ? AND op_id = ?"),
                    (item_id, str(op_id)))
        item = _row_to_dict(cur.fetchone())
        if not item:
            return {"matched": False, "message": "הפריט לא נמצא בהעברה"}
        if int(item.get("received") or 0) != 0:
            return {"matched": False, "message": "הפריט כבר נקלט"}
        if (item.get("serial") or "").strip() or (item.get("barcode") or "").strip():
            return {"matched": False, "message": "לפריט יש סריאל/ברקוד — יש לסרוק, לא לקלוט ידנית"}
        cur.execute(_q("""UPDATE transfer_items SET received = 1, received_at = ?,
                          received_by = ?, received_method = 'manual' WHERE id = ?"""),
                    (now_iso(), received_by, item["id"]))
        _recount(cur, str(op_id))
    return {"matched": True, "transfer": get_transfer(str(op_id)), "message": "✓ נקלט ידנית"}


def _recount(cur, op_id: str):
    """
    מעדכן received_units/status. "נקלט" לצורך השלמה = received בערך 1 (כאן) או 2 (הופנה).
    received=3 = חוסר (נסגר ידנית). העברה שנסגרה ('closed') לא משנה סטטוס.
    """
    cur.execute(_q("SELECT status FROM transfers WHERE op_id = ?"), (op_id,))
    row = cur.fetchone()
    cur_status = row["status"] if row else None
    cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ?"), (op_id,))
    total = cur.fetchone()["n"]
    cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ? AND received IN (1,2)"), (op_id,))
    rec = cur.fetchone()["n"]
    if cur_status == "closed":
        cur.execute(_q("UPDATE transfers SET received_units = ? WHERE op_id = ?"), (rec, op_id))
        return rec, total, "closed"
    if rec == 0:
        status = "in_transit"
    elif rec < total:
        status = "partial"
    else:
        status = "received"
    received_at = now_iso() if status == "received" else None
    cur.execute(_q("""
        UPDATE transfers SET received_units = ?, status = ?,
               received_at = COALESCE(received_at, ?)
        WHERE op_id = ?
    """), (rec, status, received_at, op_id))
    return rec, total, status


def _sale_near_or_after(sale_date: str, start: str, grace_min: int = 180) -> bool:
    """האם המכירה אירעה סביב/אחרי תחילת ההעברה (פרסור תאריכים עמיד, לא השוואת
    מחרוזות). חלון חסד לאחור (grace_min) — מכירה ויצירת העברה יכולות לקרות באותה
    דקה. תאריך לא-פריק → לא חוסם (עדיף לסגור מאשר להשאיר תקוע)."""
    from datetime import datetime, timedelta
    if not start:
        return True

    def _p(s):
        s = (s or "").strip()
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:  # noqa: BLE001
            try:
                return datetime.fromisoformat(s[:19])
            except Exception:  # noqa: BLE001
                return None
    sd, st = _p(sale_date), _p(start)
    if sd is None or st is None:
        return True
    if sd.tzinfo is None or st.tzinfo is None:   # נרמול: אם אחד naive — משווים בלי tz
        sd, st = sd.replace(tzinfo=None), st.replace(tzinfo=None)
    return sd >= st - timedelta(minutes=grace_min)


def reconcile_sold_transfer_items() -> list:
    """סוגר אוטומטית כרטיסי קליטה שהמכשיר שלהם נמכר לפני שבוצעה קליטה.
    עובר על פריטי-העברה פתוחים (received=0, עם סיריאלי, בהעברות in_transit/partial);
    אם הסיריאלי מופיע כמכירה ב-NewOrder (doc_type=0, qty>0) אחרי תחילת ההעברה —
    מסמן את הפריט כנקלט (received=1 אם נמכר ביעד, =2 אם נמכר בסניף אחר), מעדכן/סוגר
    את ההעברה, ומחזיר רשימה להתראה. שני המקרים מנקים את הכרטיס מהדשבורד."""
    out = []
    with _conn() as c:
        cur = c.cursor()
        # פריטים לריפוי: (א) פתוחים שלא נקלטו (received=0, in_transit/partial); וגם
        # (ב) פריטים שסומנו **חוסר** (received=3) בהעברה שנסגרה לאחרונה — race: ההעברה
        # נסגרה-כחוסר לפני שהמכירה נקלטה (כמו 13933, פער שניות). _sale_near_or_after
        # עדיין מוודא שהמכירה סביב תחילת ההעברה, אז גם חוסר ישן לא ייתפס בטעות.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        cur.execute(_q("""
            SELECT ti.id AS item_id, ti.op_id, ti.serial, ti.name, ti.received,
                   t.to_branch_id, t.from_branch_id,
                   COALESCE(t.first_seen, t.created_at) AS t_start
            FROM transfer_items ti
            JOIN transfers t ON t.op_id = ti.op_id
            WHERE ti.serial IS NOT NULL AND ti.serial <> ''
              AND ( (ti.received = 0 AND t.status IN ('in_transit', 'partial'))
                 OR (ti.received = 3 AND t.status = 'closed'
                     AND COALESCE(t.created_at, '') >= ?) )
        """), (cutoff,))
        items = [dict(r) for r in cur.fetchall()]
        for it in items:
            start = it.get("t_start") or ""
            # match = {when, branch_id, via} מאחד מכירה (sales) או הורדת-מלאי (removals).
            # לא מסננים תאריך ב-SQL (השוואת מחרוזות שבירה — פורמט/אזור-זמן שונים בין
            # createDate ל-first_seen); לוקחים את האחרונה ומסננים בזמן אמיתי עם _sale_near_or_after.
            match = None
            # (1) מכירה רגילה ב-NewOrder (מסמך מכירה, doc_type=0)
            cur.execute(_q("""
                SELECT branch_id, sale_date FROM sales
                WHERE serial = ? AND doc_type = 0 AND qty > 0
                ORDER BY sale_date DESC LIMIT 1
            """), (it["serial"],))
            row = cur.fetchone()
            if row:
                s = dict(row)
                # המכירה צריכה להיות סביב/אחרי תחילת ההעברה — חלון חסד, כי מכירה בקופה
                # ויצירת ההעברה יכולות לקרות באותה דקה (בכל סדר), כמו 13933 (פער 3 שניות).
                if _sale_near_or_after(s.get("sale_date"), start, grace_min=180):
                    match = {"when": s.get("sale_date"), "branch_id": s.get("branch_id"), "via": "נמכר"}
            # (2) הורדת-מלאי ידנית (טבלת removals; סניף 3 עובד בחצי-קופה → הורדה = מכירה
            #     בפועל). לא ב-sales/doc_type, אז (1) מפספס — בלי זה ההעברה נתקעת לנצח
            #     (op 14119, Apple Watch, 25/06). serials מאוחסן מופרד-פסיק → LIKE כפרה-פילטר
            #     + בדיקת-טוקן מדויקת (סיריאלי לא תת-מחרוזת של אחר).
            if not match:
                cur.execute(_q("""SELECT branch_id, removed_at, serials FROM removals
                                  WHERE serials LIKE ? ORDER BY removed_at DESC"""),
                            ("%" + it["serial"] + "%",))
                for rr in cur.fetchall():
                    r = dict(rr)
                    toks = [x.strip() for x in (r.get("serials") or "").split(",")]
                    if it["serial"] in toks and _sale_near_or_after(r.get("removed_at"), start, grace_min=180):
                        match = {"when": r.get("removed_at"), "branch_id": r.get("branch_id"), "via": "הורד מהמלאי"}
                        break
            if not match:
                continue
            sold_b = match["branch_id"]
            when = match["when"]
            via = match["via"]
            try:
                same = sold_b is not None and int(sold_b) == int(it["to_branch_id"])
            except (TypeError, ValueError):
                same = False
            recv = 1 if same else 2
            cur.execute(_q("""
                UPDATE transfer_items
                SET received = ?, received_at = ?, received_by = ?, received_method = ?
                WHERE id = ?
            """), (recv, when or now_iso(), f"{via} (אוטומטי)",
                   via if same else f"{via} בסניף אחר", it["item_id"]))
            rec, total, status = _recount(cur, it["op_id"])
            # אם ההעברה נסגרה-כחוסר ועכשיו **אין יותר חוסרים** (כל הפריטים נקלטו/נמכרו,
            # received∈{1,2}) — מקדמים ל-'received' כדי שתצא מ'באיחור' ומ'נסגר(חוסר)'.
            cur.execute(_q("""SELECT COUNT(*) AS n FROM transfer_items
                              WHERE op_id = ? AND received NOT IN (1, 2)"""), (it["op_id"],))
            if cur.fetchone()["n"] == 0:
                cur.execute(_q("""UPDATE transfers
                    SET status='received', received_at=COALESCE(received_at, ?)
                    WHERE op_id = ?"""), (when or now_iso(), it["op_id"]))
                status = "received"
            out.append({
                "serial": it["serial"], "name": it.get("name") or "", "op_id": it["op_id"],
                "to_branch_id": it["to_branch_id"], "sold_branch_id": sold_b,
                "same_branch": same, "sale_date": when, "via": via,
                "transfer_closed": status in ("received", "closed"),
                "was_missing": it.get("received") == 3,  # תוקן מחוסר-שקרי → נמכר/הורד
            })
    return out


def reconcile_sold_plan_items() -> list:
    """מנקה שורות **בקשת-שידור** (transfer_plan) סריאליות שהמכשיר שלהן כבר נמכר/הורד —
    הבקשה מתה (אי אפשר לשדר יחידה שכבר נמכרה/יצאה מהמלאי). זה מקביל ל-
    reconcile_sold_transfer_items אבל על בקשות-השידור, לא על כרטיסי הקליטה.
    (אסי 29/06: בקשת שידור סטאר→אתר נשארה אחרי שהמכשיר נמכר באתר ונקלט.)"""
    out = []
    with _conn() as c:
        cur = c.cursor()
        try:
            cur.execute(_q("""SELECT id, product_id, name, serial, from_branch, to_branch, created_at
                              FROM transfer_plan WHERE serial IS NOT NULL AND serial <> ''"""))
        except Exception:  # noqa: BLE001 — אין עמודת serial (סכמה ישנה)
            return out
        for r in (dict(x) for x in cur.fetchall()):
            sn = r["serial"]
            start = r.get("created_at") or ""
            match = None
            cur.execute(_q("""SELECT branch_id, sale_date FROM sales
                              WHERE serial = ? AND doc_type = 0 AND qty > 0
                              ORDER BY sale_date DESC LIMIT 1"""), (sn,))
            srow = cur.fetchone()
            if srow:
                s = dict(srow)
                if _sale_near_or_after(s.get("sale_date"), start, grace_min=180):
                    match = {"when": s.get("sale_date"), "branch_id": s.get("branch_id"), "via": "נמכר"}
            if not match:
                cur.execute(_q("""SELECT branch_id, removed_at, serials FROM removals
                                  WHERE serials LIKE ? ORDER BY removed_at DESC"""), ("%" + sn + "%",))
                for rr in cur.fetchall():
                    rd = dict(rr)
                    toks = [x.strip() for x in (rd.get("serials") or "").split(",")]
                    if sn in toks and _sale_near_or_after(rd.get("removed_at"), start, grace_min=180):
                        match = {"when": rd.get("removed_at"), "branch_id": rd.get("branch_id"), "via": "הורד מהמלאי"}
                        break
            if not match:
                continue
            cur.execute(_q("DELETE FROM transfer_plan WHERE id = ?"), (r["id"],))
            out.append({"serial": sn, "name": r.get("name") or "", "product_id": r.get("product_id"),
                        "from_branch": r.get("from_branch"), "to_branch": r.get("to_branch"),
                        "via": match["via"], "when": match["when"], "sold_branch_id": match["branch_id"]})
    return out


def promote_resolved_closed_transfers() -> int:
    """העברות שנסגרו-כחוסר אך כעת **כל** פריטיהן נקלטו/נמכרו (received∈{1,2}) → 'received'
    (יוצאות מ'באיחור' ומתווית 'נסגר חוסר'). מטפל גם בהעברות שרוקנו לפני התיקון (כמו 13933)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT t.op_id FROM transfers t
            WHERE t.status = 'closed'
              AND EXISTS (SELECT 1 FROM transfer_items ti WHERE ti.op_id = t.op_id)
              AND NOT EXISTS (SELECT 1 FROM transfer_items ti
                              WHERE ti.op_id = t.op_id AND ti.received NOT IN (1, 2))
        """))
        ops = [r["op_id"] for r in cur.fetchall()]
        for op in ops:
            cur.execute(_q("""UPDATE transfers SET status='received',
                received_at = COALESCE(received_at, ?) WHERE op_id = ?"""), (now_iso(), op))
        return len(ops)


def promote_fully_resolved_transfers() -> int:
    """העברה **פתוחה** (in_transit/partial) שכל פריטיה נפתרו — received∈{1,2,4} (נקלט/נמכר/
    בומרנג) → 'received'. תופס את הפער הזמני: שורת בומרנג סומנה received=4 אך פריטים אחרים
    באותה העברה נקלטו רק מאוחר יותר, ו-_recount (שסופר רק 1,2) השאיר את הכרטיס 'partial'
    באיחור לנצח (op 13987: 6 נקלטו + iPad בומרנג=4, נתקע 6/7)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT t.op_id FROM transfers t
            WHERE t.status IN ('in_transit', 'partial')
              AND EXISTS (SELECT 1 FROM transfer_items ti WHERE ti.op_id = t.op_id)
              AND EXISTS (SELECT 1 FROM transfer_items ti
                          WHERE ti.op_id = t.op_id AND ti.received = 4)
              AND NOT EXISTS (SELECT 1 FROM transfer_items ti
                              WHERE ti.op_id = t.op_id AND ti.received NOT IN (1, 2, 4))
        """))
        ops = [r["op_id"] for r in cur.fetchall()]
        for op in ops:
            cur.execute(_q("""UPDATE transfers SET status='received',
                received_at = COALESCE(received_at, ?) WHERE op_id = ?"""), (now_iso(), op))
        return len(ops)


def reconcile_boomerang_transfers() -> list:
    """בומרנג: מכשיר שיצא בהעברה A (X→Y, received=0) ונשלח **בחזרה למקור** בהעברה פתוחה
    מאוחרת יותר B (Y→X, received=0) — מבלי שנקלט אי-פעם בדרך. כלומר חזר למקור בלי שנסרק
    בשום שלב, ולכן תקוע 'בהעברה' בשני הכיוונים. סוגר את שתי השורות (received=4 'בומרנג')
    ומקדם כל העברה ל-'received' אם כל פריטיה נפתרו (1/2/4).
    ⚠️ גארד כפול נגד false-positive: (א) שתי השורות חייבות received=0 — אם המכשיר נקלט/
    נמכר אי-שם, לא נוגעים; (ב) הענפים חייבים להיות **הפוכים מדויקים** (יעד B=מקור A
    ולהפך) ו-B מאוחר מ-A. סריאל ייחודי למכשיר → סיכון התנגשות זניח. מחזיר רשימה להתראה."""
    out = []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT a.id AS a_item, a.op_id AS a_op, a.serial AS serial, a.name AS name,
                   ta.from_branch_id AS x, ta.to_branch_id AS y,
                   b.id AS b_item, b.op_id AS b_op
            FROM transfer_items a
            JOIN transfers ta ON ta.op_id = a.op_id
            JOIN transfer_items b ON b.serial = a.serial AND b.op_id <> a.op_id
            JOIN transfers tb ON tb.op_id = b.op_id
            WHERE a.serial IS NOT NULL AND a.serial <> ''
              AND a.received = 0 AND b.received = 0
              AND ta.status IN ('in_transit', 'partial')
              AND tb.status IN ('in_transit', 'partial')
              AND ta.from_branch_id = tb.to_branch_id
              AND ta.to_branch_id   = tb.from_branch_id
              AND ta.from_branch_id <> ta.to_branch_id
              AND COALESCE(tb.created_at, '') > COALESCE(ta.created_at, '')
              AND COALESCE(ta.created_at, '') >= ?
        """), (cutoff,))
        pairs = [dict(r) for r in cur.fetchall()]
        seen = set()
        for p in pairs:
            key = tuple(sorted((p["a_item"], p["b_item"])))
            if key in seen:
                continue
            seen.add(key)
            ts = now_iso()
            for item_id, op_id in ((p["a_item"], p["a_op"]), (p["b_item"], p["b_op"])):
                cur.execute(_q("""
                    UPDATE transfer_items
                    SET received = 4, received_at = ?, received_by = ?, received_method = ?
                    WHERE id = ? AND received = 0
                """), (ts, "בומרנג (אוטומטי)", "בומרנג / חזר למקור", item_id))
                cur.execute(_q("""SELECT COUNT(*) AS n FROM transfer_items
                                  WHERE op_id = ? AND received NOT IN (1, 2, 4)"""), (op_id,))
                if cur.fetchone()["n"] == 0:
                    cur.execute(_q("""UPDATE transfers SET status='received',
                        received_at = COALESCE(received_at, ?) WHERE op_id = ?"""), (ts, op_id))
            out.append({"serial": p["serial"], "name": p.get("name") or "",
                        "origin_branch_id": p["x"], "via_branch_id": p["y"],
                        "op_out": p["a_op"], "op_back": p["b_op"]})
    return out


def receive_scan(branch_id: int, code: str, op_id: str = None, employee: str = None,
                 method: str = None) -> dict:
    """
    מטפל בסריקה בודדת. מתאים לפי **סריאל או ברקוד** (מוצרים לא-סידוריים).
    אם op_id סופק — מחפש בתוך אותה העברה; אחרת בכל ההעברות הפתוחות של הסניף.
    `employee` — שם הנציג (received_by). `method` — אופן הקלט (scanner|manual|paste).
    מחזיר {matched, item, transfer, message}.
    """
    code = (code or "").strip()
    received_by = (employee or "").strip() or f"branch:{branch_id}"
    method = (method or "").strip() or "unknown"
    with _conn() as c:
        cur = c.cursor()
        # פריט צפוי שלא נקלט: סריאל מדויק, או ברקוד תואם (לא-סידורי)
        params = [code, code, branch_id]
        sql = """
            SELECT ti.* FROM transfer_items ti
            JOIN transfers t ON t.op_id = ti.op_id
            WHERE (ti.serial = ? OR ti.barcode = ?) AND t.to_branch_id = ? AND ti.received = 0
        """
        if op_id:
            sql += " AND ti.op_id = ?"
            params.append(str(op_id))
        # סריאל קודם (מדויק), ואז הוותיק ביותר
        sql += " ORDER BY (CASE WHEN ti.serial = ? THEN 0 ELSE 1 END), t.created_at ASC LIMIT 1"
        params.append(code)
        cur.execute(_q(sql), tuple(params))
        item = _row_to_dict(cur.fetchone())

        # fallback: הברקוד הפיזי לא תמיד זהה לסריאל המאוחסן —
        #   (א) היפוך מקטעים סביב לוכסן  (ב) סורק מצלמה שמשמיט תווים (תת-רצף).
        # נטען את הפריטים הסריאליים הפתוחים ומתאימים. תת-רצף מתקבל רק אם
        # הוא חד-משמעי (בדיוק מועמד אחד) — אחרת מבקשים סריקה חוזרת.
        if item is None and len(_norm_serial(code)) >= 4:
            fb_sql = """
                SELECT ti.* FROM transfer_items ti
                JOIN transfers t ON t.op_id = ti.op_id
                WHERE t.to_branch_id = ? AND ti.received = 0
                  AND ti.serial IS NOT NULL AND ti.serial != ?
            """
            fb_params = [branch_id, ""]
            if op_id:
                fb_sql += " AND ti.op_id = ?"
                fb_params.append(str(op_id))
            fb_sql += " ORDER BY t.created_at ASC"
            cur.execute(_q(fb_sql), tuple(fb_params))
            cands = [_row_to_dict(r) for r in cur.fetchall()]
            # 1) התאמה דטרמיניסטית חזקה (זהה-מנורמל / היפוך מקטעים)
            strong = [c for c in cands if _serial_loose_eq(code, c.get("serial"))]
            if len(strong) == 1:
                item = strong[0]
            elif not strong:
                # 2) תת-רצף (סורק מצלמה) — רק אם חד-משמעי
                subq = [c for c in cands if _serial_subseq_match(code, c.get("serial"))]
                if len(subq) == 1:
                    item = subq[0]

        matched = item is not None
        target_op = item["op_id"] if matched else op_id

        if matched:
            cur.execute(_q("""
                UPDATE transfer_items SET received = 1, received_at = ?, received_by = ?,
                       received_method = ?
                WHERE id = ?
            """), (now_iso(), received_by, method, item["id"]))
            _recount(cur, item["op_id"])
            msg = "✓ נקלט"
            # התאמה חוצת-העברות: אותו סריאל ממתין בהעברות פתוחות אחרות → "הופנה"
            sn = item.get("serial")
            if sn:
                cur.execute(_q("""
                    SELECT id, op_id FROM transfer_items
                    WHERE serial = ? AND id != ? AND received = 0
                """), (sn, item["id"]))
                others = [dict(r) for r in cur.fetchall()]
                note = f"↪ {cfg.branch_name(branch_id)}"
                for o in others:
                    cur.execute(_q("""
                        UPDATE transfer_items SET received = 2, received_at = ?, received_by = ?,
                               received_method = 'redirected'
                        WHERE id = ?
                    """), (now_iso(), note, o["id"]))
                    _recount(cur, o["op_id"])
        else:
            # אולי כבר נקלט קודם? בדיקה לשיפור ההודעה
            cur.execute(_q("""
                SELECT received FROM transfer_items
                WHERE serial = ? OR barcode = ? ORDER BY received DESC LIMIT 1
            """), (code, code))
            prev = _row_to_dict(cur.fetchone())
            if prev and prev["received"]:
                msg = "כבר נסרק קודם"
            else:
                msg = "לא שייך להעברה נכנסת"

        cur.execute(_q("""
            INSERT INTO receive_scans (op_id, branch_id, scanned_code, matched, item_id, scanned_at, note, method)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """), (target_op, branch_id, code, 1 if matched else 0,
               item["id"] if matched else None, now_iso(), received_by, method))

    # קוראים את ההעברה אחרי commit (חיבור נפרד לא רואה שינוי לא-מחויב)
    transfer = get_transfer(target_op) if target_op else None
    return {"matched": matched, "message": msg, "item": item, "transfer": transfer}


def mark_transfer_flag(op_id: str, flag: str):
    """מסמן דגל התראה (notified_new/reminded/escalated) כדי לא לשלוח כפול."""
    assert flag in ("notified_new", "reminded", "escalated")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"UPDATE transfers SET {flag} = 1 WHERE op_id = ?"), (str(op_id),))


def open_transfers_for_alerts() -> list[dict]:
    """כל ההעברות הפתוחות (לא נקלטו) — לשירות ההתראות/הסלמה."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM transfers WHERE status != 'received' ORDER BY created_at ASC"))
        return [dict(r) for r in cur.fetchall()]


def list_all_transfers(include_received_days: int = 7) -> list[dict]:
    """
    כל ההעברות לתצוגת ניהול: כל הפתוחות (in_transit/partial) + שנקלטו ב-N הימים האחרונים.
    ממוין לפי created_at יורד.
    """
    with _conn() as c:
        cur = c.cursor()
        cutoff = (datetime.now(timezone.utc).astimezone()
                  - timedelta(days=include_received_days)).isoformat(timespec="seconds")
        cur.execute(_q("""
            SELECT * FROM transfers
            WHERE status IN ('in_transit','partial')
               OR (status IN ('received','closed') AND received_at IS NOT NULL AND received_at >= ?)
            ORDER BY created_at DESC
        """), (cutoff,))
        return [dict(r) for r in cur.fetchall()]


# ──────────────────────────────────────────────────────────────
# אינדקס סריאל→מוצר (מיפוי קבוע; הסניף נבדק חי בזמן הסריקה)
# ──────────────────────────────────────────────────────────────
def serial_index_upsert_many(rows: list):
    """rows = [(serial, product_id, product_name), ...]."""
    if not rows:
        return 0
    ts = now_iso()
    with _conn() as c:
        cur = c.cursor()
        for serial, pid, name in rows:
            if not serial:
                continue
            cur.execute(_q("""
                INSERT INTO serial_index (serial, product_id, product_name, synced_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(serial) DO UPDATE SET
                    product_id=excluded.product_id,
                    product_name=excluded.product_name,
                    synced_at=excluded.synced_at
            """), (str(serial), str(pid) if pid is not None else None, name, ts))
    return len(rows)


def serial_product(serial: str) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM serial_index WHERE serial = ?"), (str(serial).strip(),))
        return _row_to_dict(cur.fetchone())


def serial_search(q: str, limit: int = 20) -> list:
    """חיפוש סריאל חלקי (substring) באינדקס — לטאב מלאי חי."""
    q = (q or "").strip()
    if not q:
        return []
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT serial, product_id, product_name FROM serial_index
            WHERE serial LIKE ? ORDER BY serial LIMIT ?
        """), ("%" + q + "%", limit))
        return [dict(r) for r in cur.fetchall()]


def serial_dynamic_status(serials: list) -> dict:
    """סטטוס דינמי לכל סריאל לפי ה-DB שלנו (בלי NewOrder):
      transit  — יחידה בהעברה פתוחה שטרם נקלטה (→ סניף יעד)
      reserved — יחידה בבקשת העברה משודרת (→ סניף יעד)
    מחזיר {serial: {kind, to_branch}}; סריאל ללא רשומה לא יופיע (=זמין)."""
    serials = [str(s) for s in serials if s]
    if not serials:
        return {}
    ph = ",".join("?" * len(serials))
    out = {}
    with _conn() as c:
        cur = c.cursor()
        # בהעברה פתוחה (טרם נקלט: received=0) — הסטטוס החזק יותר, נכתב אחרון
        cur.execute(_q(f"""
            SELECT i.serial AS serial, t.to_branch_id AS to_branch
            FROM transfer_items i JOIN transfers t ON t.op_id = i.op_id
            WHERE i.serial IN ({ph}) AND i.received = 0
              AND t.status IN ('in_transit','partial')
        """), tuple(serials))
        transit = {str(r["serial"]): r["to_branch"] for r in cur.fetchall()}
        # משוריין בבקשת העברה
        cur.execute(_q(f"""
            SELECT serial, to_branch FROM transfer_plan WHERE serial IN ({ph})
        """), tuple(serials))
        for r in cur.fetchall():
            out[str(r["serial"])] = {"kind": "reserved", "to_branch": r["to_branch"]}
        for sn, tb in transit.items():
            out[sn] = {"kind": "transit", "to_branch": tb}   # גובר על reserved
    return out


def product_branch_status(product_id: str) -> dict:
    """לכל סניף שמחזיק יחידה של המוצר שמשוריינת/בהעברה — {branch_id: {kind, to_branch, n}}.
    נגזר מ-transfer_plan (משוריין) ו-transfer_items פתוחים (בהעברה). transit גובר."""
    pid = str(product_id)
    out = {}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT from_branch AS fb, to_branch AS tb, COUNT(*) AS n
                          FROM transfer_plan WHERE product_id = ? GROUP BY from_branch, to_branch"""), (pid,))
        for r in cur.fetchall():
            if r["fb"] is not None:
                out[int(r["fb"])] = {"kind": "reserved", "to_branch": r["tb"], "n": r["n"]}
        cur.execute(_q("""SELECT t.from_branch_id AS fb, t.to_branch_id AS tb, COUNT(*) AS n
                          FROM transfer_items i JOIN transfers t ON t.op_id = i.op_id
                          WHERE i.product_id = ? AND i.received = 0
                            AND t.status IN ('in_transit','partial')
                          GROUP BY t.from_branch_id, t.to_branch_id"""), (pid,))
        for r in cur.fetchall():
            # ⚠️ הסימון נתלה על **הסניף המקבל** ולא על השולח (אסי, 25/08/2026).
            # בקופה ההעברה היא פעולת המעביר בלבד והמלאי עובר מיד — כלומר לשולח
            # כבר אין את היחידה, וסימון אצלו חסר משמעות. מה שצריך לדעת הוא
            # שהיחידה שנספרת אצל המקבל **עדיין לא הגיעה פיזית**.
            # ⛔ 'reserved' נשאר על השולח: שם היחידה באמת עדיין נמצאת.
            if r["tb"] is not None:
                out[int(r["tb"])] = {"kind": "transit", "from_branch": r["fb"], "n": r["n"]}
    return out


def serial_index_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT COUNT(*) AS n FROM serial_index"))
        return cur.fetchone()["n"]


def serial_index_last_sync() -> str:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT MAX(synced_at) AS m FROM serial_index")
        row = cur.fetchone()
        return (row["m"] if row else None) or None


# ──────────────────────────────────────────────────────────────
# חריגות "מכשיר לא במקום"
# ──────────────────────────────────────────────────────────────
def open_misroute(serial: str, product_name: str, expected_branch_id,
                  scanned_branch_id, scanned_by: str) -> bool:
    """פותח חריגה אם אין כבר אחת פתוחה לאותו סריאל. מחזיר True אם נפתחה חדשה."""
    serial = str(serial).strip()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id FROM misroutes WHERE serial = ? AND status = 'open'"), (serial,))
        if cur.fetchone():
            return False
        cur.execute(_q("""
            INSERT INTO misroutes (serial, product_name, expected_branch_id, scanned_branch_id,
                                   scanned_by, created_at, status)
            VALUES (?, ?, ?, ?, ?, ?, 'open')
        """), (serial, product_name, expected_branch_id, scanned_branch_id,
               scanned_by, now_iso()))
        return True


def resolve_misroutes(serial: str, reason: str = "נקלט בסניף הנכון") -> int:
    serial = str(serial).strip()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE misroutes SET status='resolved', resolved_at=?, resolved_reason=?
            WHERE serial = ? AND status='open'
        """), (now_iso(), reason, serial))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


def relabel_receiver(op_id: str, name: str) -> int:
    """תיקון ידני של שם הקולט בהעברה (למשל אם נסרק סריאל לשדה השם)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE transfer_items SET received_by = ?
            WHERE op_id = ? AND received IN (1,2)
        """), (name, str(op_id)))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


def numeric_receivers() -> list:
    """רשומות שבהן הקולט נראה כמו מספר/סריאל (באג ישן) — להצגה/תיקון."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT op_id, received_by, COUNT(*) AS n FROM transfer_items
            WHERE received = 1 AND received_by ~ '^[0-9]+$'
            GROUP BY op_id, received_by ORDER BY op_id
        """) if _USE_PG else
        "SELECT op_id, received_by, COUNT(*) AS n FROM transfer_items "
        "WHERE received=1 AND received_by GLOB '[0-9]*' AND received_by NOT GLOB '*[^0-9]*' "
        "GROUP BY op_id, received_by ORDER BY op_id")
        return [dict(r) for r in cur.fetchall()]


def resolve_misroute_by_id(mid, reason: str = "טופל ידנית") -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE misroutes SET status='resolved', resolved_at=?, resolved_reason=?
            WHERE id = ? AND status='open'
        """), (now_iso(), reason, mid))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


def list_open_misroutes() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM misroutes WHERE status='open' ORDER BY created_at DESC"))
        return [dict(r) for r in cur.fetchall()]


def transfer_manual_count(op_id: str) -> int:
    """כמה פריטים בהעברה נקלטו ידנית/בהדבקה (לא בסורק) — דגל אנטי-הונאה לניהול."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT COUNT(*) AS n FROM transfer_items
            WHERE op_id = ? AND received = 1
              AND received_method IS NOT NULL AND received_method IN ('manual','paste')
        """), (str(op_id),))
        return cur.fetchone()["n"]


def transfer_search_text(op_id: str) -> str:
    """טקסט חיפוש להעברה — כל הסריאלים/ברקודים/שמות הפריטים (לחיפוש בלוח הניהול)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT serial, barcode, name FROM transfer_items WHERE op_id = ?"),
                    (str(op_id),))
        parts = []
        for r in cur.fetchall():
            for k in ("serial", "barcode", "name"):
                v = r[k]
                if v:
                    parts.append(str(v))
        return " ".join(parts)


def transfer_state_counts(op_id: str) -> dict:
    """{redirected, missing} — פריטים שהופנו לסניף אחר / סומנו כחוסר."""
    with _conn() as c:
        cur = c.cursor()
        out = {}
        for key, val in (("redirected", 2), ("missing", 3)):
            cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_items WHERE op_id = ? AND received = ?"),
                        (str(op_id), val))
            out[key] = cur.fetchone()["n"]
        return out


def transfer_receivers(op_id: str) -> list:
    """שמות הנציגים שקלטו פריטים בהעברה (distinct), ללא placeholder 'branch:'."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT DISTINCT received_by FROM transfer_items
            WHERE op_id = ? AND received = 1 AND received_by IS NOT NULL
        """), (str(op_id),))
        names = [r["received_by"] for r in cur.fetchall()]
        return [n for n in names if n and not str(n).startswith("branch:")]


def transfers_overview_aggregates(op_ids: list) -> dict:
    """כל אגרגטי ה-transfer_items עבור רשימת op_ids בשאילתה אחת (במקום N+1 = 4 שאילתות לכל העברה).
    מחזיר {op_id: {receivers[], manual_count, redirected, missing, search_text}}."""
    if not op_ids:
        return {}
    ids = [str(x) for x in op_ids]
    ph = ",".join("?" for _ in ids)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"""
            SELECT op_id, received, received_method, received_by, serial, barcode, name
            FROM transfer_items WHERE op_id IN ({ph})
        """), tuple(ids))
        rows = cur.fetchall()
    acc = {op: {"receivers": set(), "manual_count": 0, "redirected": 0, "missing": 0, "parts": []}
           for op in ids}
    for r in rows:
        op = str(r["op_id"])
        d = acc.get(op)
        if d is None:
            d = acc[op] = {"receivers": set(), "manual_count": 0, "redirected": 0, "missing": 0, "parts": []}
        rec = r["received"]
        if rec == 1:
            rb = r["received_by"]
            if rb and not str(rb).startswith("branch:"):
                d["receivers"].add(rb)
            if r["received_method"] in ("manual", "paste"):
                d["manual_count"] += 1
        elif rec == 2:
            d["redirected"] += 1
        elif rec == 3:
            d["missing"] += 1
        for k in ("serial", "barcode", "name"):
            v = r[k]
            if v:
                d["parts"].append(str(v))
    return {op: {"receivers": list(d["receivers"]), "manual_count": d["manual_count"],
                 "redirected": d["redirected"], "missing": d["missing"],
                 "search_text": " ".join(d["parts"])}
            for op, d in acc.items()}


def rebalance_replace(rows: list, scanned_at: str):
    """מחליף את כל רשימת האיזון בתוצאות סריקה חדשות."""
    import json as _json
    with _conn() as c:
        cur = c.cursor()
        cur.execute("DELETE FROM rebalance")
        for r in rows:
            cur.execute(_q("""
                INSERT INTO rebalance (product_id, name, kind, stock_json, needs_json, surplus_json, scanned_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """), (str(r["product_id"]), r.get("name") or "", r.get("kind"),
                   _json.dumps(r.get("stock") or {}), _json.dumps(r.get("needs") or []),
                   _json.dumps(r.get("surplus") or []), scanned_at))


def rebalance_list() -> list:
    import json as _json
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM rebalance ORDER BY name")
        out = []
        for r in cur.fetchall():
            d = dict(r)
            for k in ("stock_json", "needs_json", "surplus_json"):
                try: d[k.replace("_json", "")] = _json.loads(d.pop(k) or ("[]" if k != "stock_json" else "{}"))
                except Exception: d[k.replace("_json", "")] = {} if k == "stock_json" else []
            out.append(d)
        return out


def plan_add(lines: list, created_by: str = "") -> list:
    """מוסיף שורות לתוכנית ההעברות. line: {product_id,name,from_branch,to_branch,qty,serial?}.
    created_by — מי יצר (קונסולה/מכשיר סניף). מחזיר את ה-ids של השורות שנוספו."""
    ids = []
    with _conn() as c:
        cur = c.cursor()
        for ln in lines:
            vals = (str(ln.get("product_id") or ""), ln.get("name") or "",
                    int(ln.get("from_branch")), int(ln.get("to_branch")),
                    int(ln.get("qty") or 1), (ln.get("serial") or "").strip(),
                    created_by or "", now_iso())
            if _USE_PG:
                cur.execute(_q("""
                    INSERT INTO transfer_plan (product_id, name, from_branch, to_branch, qty, serial, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
                """), vals)
                ids.append(cur.fetchone()["id"])
            else:
                cur.execute(_q("""
                    INSERT INTO transfer_plan (product_id, name, from_branch, to_branch, qty, serial, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """), vals)
                ids.append(cur.lastrowid)
    return ids


def plan_replace_product(product_id, lines: list, created_by: str = "") -> int:
    """מחליף את כל שורות התוכנית למוצר אחד (מחיקה + הוספה). lines ריק = הסרת הבקשה."""
    pid = str(product_id)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM transfer_plan WHERE product_id = ?"), (pid,))
        for ln in lines:
            cur.execute(_q("""
                INSERT INTO transfer_plan (product_id, name, from_branch, to_branch, qty, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """), (pid, ln.get("name") or "", int(ln.get("from_branch")),
                   int(ln.get("to_branch")), int(ln.get("qty") or 1),
                   created_by or "", now_iso()))
        return len(lines)


def plan_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM transfer_plan ORDER BY from_branch, name")
        return [dict(r) for r in cur.fetchall()]


def plan_delete(pid) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM transfer_plan WHERE id = ?"), (pid,))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


def plan_set_note(product_id, note, from_branch=None, to_branch=None, name="") -> dict:
    """הערה חופשית לסניף על פריט. אם הפריט כבר בבקשה — מעדכן את ההערה בכל שורותיו;
    אחרת מוסיף שורת בקשה (לפי המלצת עודף→חוסר, כמות 1) עם ההערה. מחזיר {note, added}."""
    pid = str(product_id)
    note = (note or "").strip()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT COUNT(*) AS n FROM transfer_plan WHERE product_id = ?"), (pid,))
        exists = cur.fetchone()["n"]
        if exists:
            cur.execute(_q("UPDATE transfer_plan SET note = ? WHERE product_id = ?"), (note, pid))
            return {"product_id": pid, "note": note, "added": 0}
        cur.execute(_q("""INSERT INTO transfer_plan
            (product_id, name, from_branch, to_branch, qty, note, created_by, created_at)
            VALUES (?,?,?,?,?,?,?,?)"""),
            (pid, name or "", int(from_branch or 0), int(to_branch or 0), 1, note,
             "קונסולת ניהול", now_iso()))
        return {"product_id": pid, "note": note, "added": 1}


def plan_get(line_id):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM transfer_plan WHERE id = ?"), (int(line_id),))
        r = cur.fetchone()
        return dict(r) if r else None


def plan_reroute(line_id, new_from_branch, clear_serial: bool = True) -> bool:
    """שינוי שידור לסניף אחר: מעדכן את סניף-המקור ומדליק שידור מחדש (bcast=1). היעד נשאר.
    clear_serial=True (ברירת מחדל) → מנקה את הסריאל (בקשה גנרית, הסניף החדש ישלח את שלו).
    clear_serial=False → שומר את הסריאל (בקשה ספציפית — הסריאל המבוקש באמת בסניף החדש,
    למשל אחריות/פיצ'ר ספציפי; אסי 30/06). הקורא מחליט לפי מיקום הסריאל בקופה."""
    with _conn() as c:
        cur = c.cursor()
        if clear_serial:
            cur.execute(_q("UPDATE transfer_plan SET from_branch = ?, bcast = 1, serial = NULL WHERE id = ?"),
                        (int(new_from_branch), int(line_id)))
        else:
            cur.execute(_q("UPDATE transfer_plan SET from_branch = ?, bcast = 1 WHERE id = ?"),
                        (int(new_from_branch), int(line_id)))
        return (cur.rowcount or 0) > 0 if hasattr(cur, "rowcount") else True


def plan_clear(from_branch=None):
    with _conn() as c:
        cur = c.cursor()
        if from_branch is None:
            cur.execute("DELETE FROM transfer_plan")
        else:
            cur.execute(_q("DELETE FROM transfer_plan WHERE from_branch = ?"), (int(from_branch),))


def plan_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM transfer_plan")
        return cur.fetchone()["n"]


# ── שידור בקשות העברה למסך הסניף ──────────────────────────────────
# מודל: כל שורת תוכנית נושאת bcast (0/NULL=לא שודר, 1=מוצג במסך הסניף, 2=נסגר ע"י הסניף).
# במסך הסניף השורות הפעילות מקובצות לפי סניף יעד → טייל אחד לכל יעד; בקשה חדשה
# לאותו יעד מצטרפת לטייל הקיים. קליטת העברה תואמת בקופה מוחקת את השורה (plan_match_transfer).

def plan_mark_broadcast(branch_id, line_ids=None) -> int:
    """משדר: מסמן bcast=1. עם line_ids — רק שורות אלה; בלעדיהם — כל שורות הסניף (כולל שידור חוזר)."""
    with _conn() as c:
        cur = c.cursor()
        if line_ids:
            ph = ",".join("?" * len(line_ids))
            cur.execute(_q(f"UPDATE transfer_plan SET bcast = 1 WHERE id IN ({ph})"),
                        tuple(int(i) for i in line_ids))
        else:
            cur.execute(_q("UPDATE transfer_plan SET bcast = 1 WHERE from_branch = ?"), (int(branch_id),))
        n = cur.rowcount if hasattr(cur, "rowcount") else 0
        return max(n or 0, 0)


def broadcast_groups(branch_id) -> list:
    """הבקשות הפעילות לסניף, מקובצות לפי סניף יעד: [{to_branch, latest, lines:[...]}]."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT * FROM transfer_plan WHERE from_branch = ? AND bcast = 1
            ORDER BY to_branch, name
        """), (int(branch_id),))
        rows = [dict(r) for r in cur.fetchall()]
    groups = {}
    for r in rows:
        g = groups.setdefault(int(r["to_branch"]), {"to_branch": int(r["to_branch"]),
                                                    "latest": "", "lines": []})
        g["lines"].append(r)
        g["latest"] = max(g["latest"], r.get("created_at") or "")
    return sorted(groups.values(), key=lambda g: g["latest"], reverse=True)


def broadcast_dismiss_group(branch_id, to_branch=None):
    """הסניף סגר טייל: bcast=2 (השורות נשארות בתוכנית). בלי to_branch — סוגר הכל."""
    with _conn() as c:
        cur = c.cursor()
        if to_branch is None:
            cur.execute(_q("UPDATE transfer_plan SET bcast = 2 WHERE from_branch = ? AND bcast = 1"),
                        (int(branch_id),))
        else:
            cur.execute(_q("""UPDATE transfer_plan SET bcast = 2
                              WHERE from_branch = ? AND to_branch = ? AND bcast = 1"""),
                        (int(branch_id), int(to_branch)))


def broadcast_branches() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT DISTINCT from_branch AS b FROM transfer_plan WHERE bcast = 1")
        return [r["b"] for r in cur.fetchall()]


def plan_match_transfer(from_branch, to_branch, items, op_id: str = "") -> int:
    """ניקוי אוטומטי: העברה אמיתית בקופה מ-from ל-to מוחקת שורות בקשה תואמות.
    item: {product_id, serials:[...], qty}. סריאל תואם → מחיקת השורה הסריאלית;
    מוצר לא-סריאלי → הפחתת qty משורת המוצר (מחיקה כשמגיע ל-0). מחזיר כמה שורות נוקו."""
    cleaned = 0
    fb, tb = int(from_branch or 0), int(to_branch or 0)
    if not fb or not tb:
        return 0
    consumed = []   # שורות בקשה שההעברה סיפקה — לקישור הזמנה↔העברה
    with _conn() as c:
        cur = c.cursor()
        for it in items or []:
            pid = str(it.get("product_id") or "")
            serials = [s for s in (it.get("serials") or []) if s]
            if serials:
                for sn in serials:
                    cur.execute(_q("""SELECT id, product_id, name, created_by FROM transfer_plan
                                      WHERE from_branch = ? AND to_branch = ? AND serial = ?"""),
                                (fb, tb, str(sn)))
                    rows = [dict(r) for r in cur.fetchall()]
                    for r in rows:
                        cur.execute(_q("DELETE FROM transfer_plan WHERE id = ?"), (r["id"],))
                        consumed.append({**r, "qty": 1})
                    if rows:
                        cleaned += len(rows)
                    else:
                        # אין בקשה על הסריאל הזה — יחידה שהועברה מספקת בקשה כלשהי על אותו מוצר:
                        # כמותית, **או סריאלית עם סריאל אחר** (למשל אחרי reroute / סריאל-פנטום
                        # בסניף המקור והסניף שלח סריאל אחר — אסי 30/06). מנקים שורה אחת.
                        cleaned += _plan_satisfy_one(cur, fb, tb, pid, consumed)
            else:
                qty = int(it.get("qty") or 0)
                if qty > 0 and pid:
                    cleaned += _plan_decrement(cur, fb, tb, pid, qty, consumed)
        _plan_record_fulfilled(cur, consumed, op_id, fb, tb)
    return cleaned


_ORDER_REF_RE = re.compile(r"הזמנת אתר #(\d+)")


def _plan_record_fulfilled(cur, consumed, op_id, fb, tb):
    """שורות בקשה שנצרכו ושייכות להזמנת אתר → plan_fulfilled (order↔op)."""
    if not op_id:
        return
    for r in consumed:
        m = _ORDER_REF_RE.search(str(r.get("created_by") or ""))
        if not m or str(r.get("created_by") or "").startswith("השלמה"):
            continue          # השלמה אוטומטית בין סניפים — לא העברה של ההזמנה
        cur.execute(_q("""INSERT INTO plan_fulfilled
                          (order_number, op_id, from_branch, to_branch, product_id, name, qty, created_at)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?)"""),
                    (m.group(1), str(op_id), fb, tb, str(r.get("product_id") or ""),
                     r.get("name") or "", int(r.get("qty") or 1), now_iso()))


def plan_fulfilled_for_order(order_number) -> list:
    """העברות שבוצעו בפועל עבור הזמנה, עם מצב הקליטה העדכני מטבלת transfers."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT f.op_id, f.from_branch, f.to_branch, f.product_id, f.name, f.qty,
                                 f.created_at, t.status, t.received_units, t.total_units, t.received_at
                          FROM plan_fulfilled f LEFT JOIN transfers t ON t.op_id = f.op_id
                          WHERE f.order_number = ? ORDER BY f.id"""), (str(order_number),))
        rows = [dict(r) for r in cur.fetchall()]
        # ⚠️ 05/10/2026 (op 16445): העברה אחת נשאה 3 פריטים של **הזמנות שונות**. מצב/מונה
        # ברמת ההעברה ("נקלט חלקית 1/3") מטעה — ה-Pixel של 52490 יכול להיות נקלט כשהשניים
        # האחרים לא. המצב מחושב לפי הפריטים של **המוצר הזה** בהעברה.
        for r in rows:
            cur.execute(_q("""SELECT COUNT(*) AS n,
                                     SUM(CASE WHEN received IN (1,2) THEN 1 ELSE 0 END) AS got,
                                     SUM(CASE WHEN received = 3 THEN 1 ELSE 0 END) AS short
                              FROM transfer_items WHERE op_id = ? AND product_id = ?"""),
                        (str(r.get("op_id")), str(r.get("product_id") or "")))
            it = dict(cur.fetchone() or {})
            n, got, short = int(it.get("n") or 0), int(it.get("got") or 0), int(it.get("short") or 0)
            if not n:
                continue   # אין פריטים מהמוצר בהעברה (עדיין) — משאירים את מצב ההעברה
            need = min(int(r.get("qty") or 1), n)
            r["total_units"], r["received_units"] = need, min(got, need)
            if got >= need:
                r["status"] = "received"
            elif short and got + short >= need:
                r["status"] = "closed"
            elif got:
                r["status"] = "partial"
            else:
                r["status"] = "closed" if r.get("status") == "closed" else "in_transit"
        return rows


def _plan_decrement(cur, fb, tb, pid, qty, consumed=None) -> int:
    """מפחית כמות משורת בקשה כמותית (ללא סריאל) של המוצר; מוחק כשמתאפסת."""
    cur.execute(_q("""SELECT id, qty, product_id, name, created_by FROM transfer_plan
                      WHERE from_branch = ? AND to_branch = ? AND product_id = ?
                        AND (serial IS NULL OR serial = '') ORDER BY id"""), (fb, tb, str(pid)))
    rows = [dict(r) for r in cur.fetchall()]
    cleaned = 0
    for r in rows:
        if qty <= 0:
            break
        take = min(qty, int(r["qty"] or 1))
        left = int(r["qty"] or 1) - take
        qty -= take
        if consumed is not None:
            consumed.append({**r, "qty": take})
        if left <= 0:
            cur.execute(_q("DELETE FROM transfer_plan WHERE id = ?"), (r["id"],))
            cleaned += 1
        else:
            cur.execute(_q("UPDATE transfer_plan SET qty = ? WHERE id = ?"), (left, r["id"]))
    return cleaned


def _plan_satisfy_one(cur, fb, tb, pid, consumed=None) -> int:
    """העברת יחידה של מוצר מ-fb→tb מספקת בקשה אחת על אותו מוצר: קודם שורת-כמות (הפחתה),
    ואם אין — מוחקת שורה **סריאלית** כלשהי של אותו מוצר (סריאל הבקשה כבר לא רלוונטי —
    reroute / סריאל-פנטום בסניף המקור)."""
    # ⚠️ 05/10/2026: _plan_decrement מחזיר כמה שורות **נמחקו**, לא כמה יחידות נלקחו.
    # בשורת-כמות של 3 → ירדה ל-2, הוחזר 0, והקוד המשיך ומחק גם שורה סריאלית —
    # כלומר יחידה אחת סיפקה שתי בקשות. בודקים אם נלקחה יחידה, לא אם נמחקה שורה.
    took = []
    n = _plan_decrement(cur, fb, tb, pid, 1, took)
    if took:
        if consumed is not None:
            consumed.extend(took)
        return max(n, 1)
    cur.execute(_q("""SELECT id, product_id, name, created_by FROM transfer_plan
                      WHERE from_branch = ? AND to_branch = ? AND product_id = ?
                      ORDER BY id LIMIT 1"""), (fb, tb, str(pid)))
    row = cur.fetchone()
    if row:
        cur.execute(_q("DELETE FROM transfer_plan WHERE id = ?"), (row["id"],))
        if consumed is not None:
            consumed.append({**dict(row), "qty": 1})
        return 1
    return 0


# legacy (טבלת broadcasts הישנה) — נשמר לקריאת מצב ישן בלבד בזמן מעבר גרסה
def broadcast_get(branch_id):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT broadcast_at FROM broadcasts WHERE branch_id = ?"), (int(branch_id),))
        r = cur.fetchone()
        return r["broadcast_at"] if r else None


def broadcast_clear(branch_id):
    with _conn() as c:
        c.cursor().execute(_q("DELETE FROM broadcasts WHERE branch_id = ?"), (int(branch_id),))


def plan_for_branch(branch_id) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM transfer_plan WHERE from_branch = ? ORDER BY name"), (int(branch_id),))
        return [dict(r) for r in cur.fetchall()]


# ── מאגר מכירות (Sales Cache) ─────────────────────────────────────
def sales_insert(rows: list) -> int:
    """הוספת שורות מכירה (idempotent לפי doc_id+line_no). row: {doc_id,line_no,product_id,name,qty,price,serial,branch_id,doc_type,sale_date}."""
    if not rows:
        return 0
    n = 0
    with _conn() as c:
        cur = c.cursor()
        for r in rows:
            cur.execute(_q("""
                INSERT INTO sales (doc_id, line_no, product_id, name, qty, price, serial, branch_id, doc_type, sale_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id, line_no) DO NOTHING
            """), (str(r.get("doc_id")), int(r.get("line_no") or 0), str(r.get("product_id") or ""),
                   r.get("name") or "", float(r.get("qty") or 0), float(r.get("price") or 0),
                   (r.get("serial") or "").strip(),
                   int(r["branch_id"]) if r.get("branch_id") not in (None, "") else None,
                   int(r.get("doc_type") or 0), r.get("sale_date") or ""))
            n += 1
    return n


def sales_state_get(k: str, default=None):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT v FROM sales_ingest_state WHERE k = ?"), (k,))
        r = cur.fetchone()
        return r["v"] if r else default



def sales_state_get_many(keys) -> dict:
    """כמה מפתחות בשאילתה **אחת** — {k: v} (רק מה שקיים).

    ⚠️ למה: sales_state_get פותח שאילתה למפתח, וקריאה בתוך לולאה = N נסיעות
    ל-Neon. במסך ההזמנות זה היה 25 שאילתות בכל טעינה (~1 שנייה) על נתון
    בוליאני יחיד לכל שורה (אסי, 05/08/2026 — איטיות ב-GreenOS)."""
    ks = [str(k) for k in (keys or []) if str(k or "").strip()]
    if not ks:
        return {}
    with _conn() as c:
        cur = c.cursor()
        ph = ",".join("?" * len(ks))
        cur.execute(_q(f"SELECT k, v FROM sales_ingest_state WHERE k IN ({ph})"), tuple(ks))
        return {r["k"]: r["v"] for r in cur.fetchall()}


def sales_state_prefix(prefix: str) -> list:
    """כל המפתחות שמתחילים ב-prefix — [(k, v), ...] (למשל learn_pending:*)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT k, v FROM sales_ingest_state WHERE k LIKE ?"),
                    (prefix + "%",))
        return [(r["k"], r["v"]) for r in cur.fetchall()]


def sales_state_set(k: str, v: str):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO sales_ingest_state (k, v) VALUES (?, ?)
            ON CONFLICT(k) DO UPDATE SET v=excluded.v
        """), (k, str(v)))


# ── 🔔 התראות משמרות: עובדים רשומים ──
def shift_employee_register(name: str, telegram_id) -> None:
    """רישום/עדכון עובד למערכת ההתראות (לפי telegram_id — upsert)."""
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO shift_employees (name, telegram_id, registered_at)
            VALUES (?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET name=excluded.name
        """), ((name or "").strip(), str(telegram_id), now_iso()))


def shift_employees_all() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT name, telegram_id, registered_at FROM shift_employees ORDER BY name"))
        return [dict(r) for r in cur.fetchall()]


# ── חסימת טלגרם (אבטחה): חשבון עובד שנפרץ — שום הודעה לא יוצאת אליו ─────────

def tg_blocklist() -> set:
    """קבוצת telegram_ids חסומים (sales_state 'tg_blocklist', מופרד בפסיקים)."""
    raw = sales_state_get("tg_blocklist") or ""
    return {x.strip() for x in raw.split(",") if x.strip()}


def tg_block_add(telegram_id) -> set:
    ids = tg_blocklist()
    ids.add(str(telegram_id).strip())
    sales_state_set("tg_blocklist", ",".join(sorted(ids)))
    return ids


def shift_employee_delete(name: str = "", telegram_id: str = "") -> int:
    """מחיקת רישום עובד מהתראות המשמרות — לפי שם או telegram_id."""
    with _conn() as c:
        cur = c.cursor()
        if telegram_id:
            cur.execute(_q("DELETE FROM shift_employees WHERE telegram_id = ?"), (str(telegram_id),))
        elif name:
            cur.execute(_q("DELETE FROM shift_employees WHERE TRIM(name) = ?"), (name.strip(),))
        else:
            return 0
        return cur.rowcount


def shift_telegram_ids_for_names(names: list) -> list:
    """telegram_ids של עובדים לפי שמות (להפניית DM לפי הסידור). התאמה לא-רגישה לרווחים."""
    norm = {(n or "").strip() for n in names if (n or "").strip()}
    if not norm:
        return []
    out = []
    for e in shift_employees_all():
        if (e.get("name") or "").strip() in norm and e.get("telegram_id"):
            out.append(e["telegram_id"])
    return out


def shift_roster_for_week(week_start: str) -> list:
    """שורות הסידור של שבוע נתון — [{branch_id, dow, employee, hours}]."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT branch_id, dow, employee, hours FROM shift_roster "
                       "WHERE week_start=? ORDER BY branch_id, dow, employee"), (str(week_start),))
        return [dict(r) for r in cur.fetchall()]


def shift_roster_replace(week_start: str, rows: list) -> int:
    """החלפה אטומית של סידור שבוע נתון. rows = [{branch_id, dow, employee, hours}]."""
    ts = now_iso()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM shift_roster WHERE week_start=?"), (str(week_start),))
        n = 0
        for r in (rows or []):
            emp = (r.get("employee") or "").strip()
            if not emp:
                continue
            cur.execute(_q("INSERT INTO shift_roster (branch_id, dow, employee, hours, week_start, updated_at) "
                           "VALUES (?,?,?,?,?,?)"),
                        (int(r.get("branch_id") or 0), int(r.get("dow") or 0), emp,
                         (r.get("hours") or "").strip(), str(week_start), ts))
            n += 1
        return n


def shift_roster_weeks() -> list:
    """רשימת השבועות שיש להם סידור (week_start), מהחדש לישן."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT week_start, COUNT(*) AS n FROM shift_roster "
                       "WHERE week_start IS NOT NULL AND week_start<>'' "
                       "GROUP BY week_start ORDER BY week_start DESC"))
        return [dict(r) for r in cur.fetchall()]


def shift_roster_range(date_from: str, date_to: str) -> list:
    """כל שורות הסידור בשבועות שתאריך-הראשון שלהם בטווח [date_from, date_to] (לסיכומים)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT week_start, branch_id, dow, employee, hours FROM shift_roster "
                       "WHERE week_start>=? AND week_start<=? ORDER BY week_start, branch_id, dow"),
                    (str(date_from), str(date_to)))
        return [dict(r) for r in cur.fetchall()]


def shift_employees_on(branch_id: int, dow: int, week_start: str) -> list:
    """שמות העובדים המשובצים לסניף ביום נתון בשבוע נתון — [{employee, hours}]."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT employee, hours FROM shift_roster "
                       "WHERE branch_id=? AND dow=? AND week_start=?"),
                    (int(branch_id), int(dow), str(week_start)))
        return [dict(r) for r in cur.fetchall()]


def shift_alert_enqueue(branch_id: int, text: str) -> None:
    """דחיית התראת משמרת (שודרה מחוץ לשעות) — לשליחה בבוקר הפתיחה."""
    with _conn() as c:
        c.cursor().execute(_q("INSERT INTO pending_shift_alerts (branch_id, text, created_at) "
                              "VALUES (?,?,?)"), (int(branch_id), text, now_iso()))


def shift_alerts_pending() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, branch_id, text FROM pending_shift_alerts ORDER BY id"))
        return [dict(r) for r in cur.fetchall()]


def shift_alerts_clear(ids: list) -> None:
    if not ids:
        return
    with _conn() as c:
        cur = c.cursor()
        for i in ids:
            cur.execute(_q("DELETE FROM pending_shift_alerts WHERE id=?"), (int(i),))


def pbx_call_log(phone, direction, uid, name, orders, last_status,
                 route="", order_number="", items="") -> int:
    """תיעוד שיחת טלפון ממרכזיית 1com. מחזיר את ה-id."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(
            "INSERT INTO pbx_calls (phone, direction, uid, matched_name, orders, last_status, "
            "route, order_number, items, ts) VALUES (?,?,?,?,?,?,?,?,?,?)"),
            (str(phone or ""), str(direction or ""), str(uid or ""), str(name or ""),
             int(orders or 0), str(last_status or ""), str(route or ""),
             str(order_number or ""), str(items or ""), now_iso()))
        try:
            return int(cur.lastrowid)
        except Exception:  # noqa: BLE001
            return 0


def pbx_calls_recent(limit: int = 100) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, phone, direction, uid, matched_name, orders, last_status, "
                       "route, order_number, items, ts FROM pbx_calls ORDER BY id DESC LIMIT ?"),
                    (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def pbx_calls_since(after_id: int = 0) -> list:
    """שיחות שנכנסו אחרי id נתון (לפולינג הפופאפ ב-frontend). רק שיחות נכנסות אמיתיות."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, phone, direction, matched_name, orders, last_status, "
                       "route, order_number, items, ts FROM pbx_calls "
                       "WHERE id>? AND direction='in' ORDER BY id DESC LIMIT 20"), (int(after_id),))
        return [dict(r) for r in cur.fetchall()]


def pbx_call_upsert(phone, direction, uid, name, orders, last_status,
                    route="", order_number="", items="", window_sec: int = 120,
                    force_new: bool = False) -> tuple:
    """שיחה נכנסת מ-1com: אם קיימת שורה טרייה (תוך window_sec שניות) לאותו מספר+כיוון —
    *מעדכן* אותה (ממזג את ה-route שנבחר ב-IVR + הזיהוי) במקום ליצור שורה חדשה. כך שיחה אחת
    = שורה אחת = פופאפ אחד שמתעדכן כשהמתקשר בוחר שלוחה. מחזיר (id, is_new).
    force_new=True (curl הכניסה, `&new=1`) → תמיד שורה חדשה, כדי שניתוק+חיוג-חוזר מאותו
    מספר ייספר כשיחה נפרדת (ולא יתמזג לשיחה הקודמת שעדיין בחלון)."""
    direction = direction or "in"
    phone = str(phone or "")
    with _conn() as c:
        cur = c.cursor()
        row = None
        if not force_new:
            cur.execute(_q("SELECT id, route, matched_name, orders, last_status, order_number, items, ts "
                           "FROM pbx_calls WHERE phone=? AND direction=? ORDER BY id DESC LIMIT 1"),
                        (phone, direction))
            row = cur.fetchone()
        recent = False
        r = dict(row) if row else {}
        if row:
            try:
                ts = datetime.fromisoformat(str(r.get("ts")))
                recent = (datetime.now(timezone.utc).astimezone() - ts).total_seconds() <= window_sec
            except Exception:  # noqa: BLE001
                recent = False
        if row and recent:
            rid = int(r["id"])
            # route מצטבר היררכי: כל רמת הקשה ב-IVR מוסיפה מקטע לנתיב ("סיטי › מעבדה").
            # כניסה גנרית (route ריק) לא משנה; מקטע זהה לאחרון לא מוכפל.
            existing_route = str(r.get("route") or "")
            seg = str(route or "").strip()
            if seg:
                parts = [p for p in existing_route.split(" › ") if p]
                if not parts or parts[-1] != seg:
                    parts.append(seg)
                new_route = " › ".join(parts)
            else:
                new_route = existing_route
            # מיזוג שאר השדות: ערך חדש לא-ריק גובר, אחרת שומרים את הקיים (לא מוחקים זיהוי)
            cur.execute(_q("UPDATE pbx_calls SET route=?, matched_name=?, orders=?, last_status=?, "
                           "order_number=?, items=?, ts=? WHERE id=?"),
                        (new_route,
                         str(name or "") or str(r.get("matched_name") or ""),
                         int(orders or 0) or int(r.get("orders") or 0),
                         str(last_status or "") or str(r.get("last_status") or ""),
                         str(order_number or "") or str(r.get("order_number") or ""),
                         str(items or "") or str(r.get("items") or ""),
                         now_iso(), rid))
            return (rid, False)
        cur.execute(_q(
            "INSERT INTO pbx_calls (phone, direction, uid, matched_name, orders, last_status, "
            "route, order_number, items, ts) VALUES (?,?,?,?,?,?,?,?,?,?)"),
            (phone, direction, str(uid or ""), str(name or ""), int(orders or 0),
             str(last_status or ""), str(route or ""), str(order_number or ""),
             str(items or ""), now_iso()))
        try:
            return (int(cur.lastrowid), True)
        except Exception:  # noqa: BLE001
            return (0, True)


def pbx_calls_active(window_sec: int = 150) -> list:
    """שיחות נכנסות *פעילות* (ts בחלון האחרון) לפולינג הפופאפ — כולל ה-route העדכני.
    מאפשר ל-frontend לזהות גם שיחה חדשה וגם שינוי שלוחה (route) על אותה שיחה."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, phone, direction, matched_name, orders, last_status, "
                       "route, order_number, items, ts FROM pbx_calls "
                       "WHERE direction='in' ORDER BY id DESC LIMIT 30"))
        rows = [dict(r) for r in cur.fetchall()]
    nowt = datetime.now(timezone.utc).astimezone()
    out = []
    for r in rows:
        try:
            if (nowt - datetime.fromisoformat(str(r.get("ts")))).total_seconds() <= window_sec:
                out.append(r)
        except Exception:  # noqa: BLE001
            out.append(r)
    return out


def pbx_calls_by_phone(phone, limit: int = 50) -> list:
    """כל השיחות של מספר נתון (לכרטיס לקוח 360). אינדקס על phone → זול."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, phone, direction, matched_name, orders, last_status, "
                       "route, order_number, items, ts FROM pbx_calls "
                       "WHERE phone=? ORDER BY id DESC LIMIT ?"), (str(phone or ""), int(limit)))
        return [dict(r) for r in cur.fetchall()]


def pbx_stats(days: int = 30, route: str = "", date_from: str = "", date_to: str = "") -> dict:
    """אנליטיקת שיחות נכנסות לסעיף ה-CRM. מחושב מ-5000 השיחות האחרונות.
    חלון הזמן: date_from/date_to (YYYY-MM-DD) אם ניתנו, אחרת days אחרונים.
    `route` מסנן את המדדים/הסדרה/השעות לסניף/מחלקה. תמיד מוחזר פילוח מלא
    (branches/paths) למסננים. הסדרה היומית נפרשת על כל החלון (שבועי אם >92 ימים)."""
    route = (route or "").strip()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT phone, matched_name, route, ts FROM pbx_calls "
                       "WHERE direction='in' ORDER BY id DESC LIMIT 5000"))
        rows = [dict(r) for r in cur.fetchall()]
    now = datetime.now(timezone.utc).astimezone()
    today = now.date()
    start = end = None
    if date_from and date_to:
        try:
            start = datetime.strptime(date_from, "%Y-%m-%d").date()
            end = datetime.strptime(date_to, "%Y-%m-%d").date()
        except Exception:  # noqa: BLE001
            start = end = None
    if not (start and end):
        end = today
        start = today - timedelta(days=max(0, int(days) - 1))
    if start > end:
        start, end = end, start
    span = (end - start).days + 1
    per_day = {}
    per_branch, per_path = {}, {}     # פילוח מלא (לא מסונן) — למסננים ולתצוגת נפח
    per_hour = {h: 0 for h in range(24)}
    seen = {}
    total = ident = today_n = week_n = 0
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r.get("ts")))
        except Exception:  # noqa: BLE001
            continue
        d = ts.date()
        if d < start or d > end:
            continue
        full = (str(r.get("route") or "")).strip()
        branch = (full.split(" › ")[0]).strip() or "—"
        per_branch[branch] = per_branch.get(branch, 0) + 1
        if full:
            per_path[full] = per_path.get(full, 0) + 1
        if route and not (branch == route or full == route or full.startswith(route + " › ")):
            continue
        total += 1
        seen[str(r.get("phone") or "")] = seen.get(str(r.get("phone") or ""), 0) + 1
        if str(r.get("matched_name") or "").strip():
            ident += 1
        if d == today:
            today_n += 1
        if (today - d).days < 7:
            week_n += 1
        per_day[d.isoformat()] = per_day.get(d.isoformat(), 0) + 1
        per_hour[ts.hour] = per_hour.get(ts.hour, 0) + 1
    # סדרה: יומית עד 92 ימים, אחרת מקבצים שבועיים
    series = []
    if span <= 92:
        for i in range(span):
            dd = (start + timedelta(days=i)).isoformat()
            series.append({"date": dd, "count": per_day.get(dd, 0)})
    else:
        cur_d = start
        while cur_d <= end:
            wk_end = min(cur_d + timedelta(days=6), end)
            cnt = sum(per_day.get((cur_d + timedelta(days=j)).isoformat(), 0)
                      for j in range((wk_end - cur_d).days + 1))
            series.append({"date": cur_d.isoformat(), "count": cnt})
            cur_d = wk_end + timedelta(days=1)
    branches = sorted([{"branch": k, "count": v} for k, v in per_branch.items()],
                      key=lambda x: -x["count"])
    paths = sorted([{"path": k, "count": v} for k, v in per_path.items()],
                   key=lambda x: -x["count"])
    hours = [{"hour": h, "count": per_hour.get(h, 0)} for h in range(24)]
    return {
        "total": total, "today": today_n, "week": week_n,
        "identified": ident, "identified_pct": round(100 * ident / total) if total else 0,
        "unique_callers": len(seen),
        "repeat_callers": sum(1 for n in seen.values() if n > 1),
        "series": series, "branches": branches, "paths": paths,
        "hours": hours, "days": days, "route": route,
        "from": start.isoformat(), "to": end.isoformat(), "span": span,
    }


# ── 📞 נתיב שיחה חי (נלכד מ-CHANNELS ע"י worker רקע) ──
def pbx_route_upsert(uid: str, phone: str, route: str, branch: str,
                     answered: bool, ts: str):
    """שומר/מעדכן נתיב שיחה. שומר את הנתיב הספציפי ביותר (הארוך), answered דביק."""
    if not uid:
        return
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT route, answered FROM pbx_route WHERE uid=?"), (uid,))
        row = cur.fetchone()
        if row:
            old_route = row["route"] or ""
            keep = route if len(route or "") >= len(old_route) else old_route
            new_ans = 1 if (answered or (row["answered"] or 0)) else 0
            cur.execute(_q("UPDATE pbx_route SET route=?, branch=?, answered=?, "
                           "last_ts=?, phone=? WHERE uid=?"),
                        (keep, branch or "", new_ans, ts, phone, uid))
        else:
            cur.execute(_q("INSERT INTO pbx_route(uid, phone, route, branch, answered, "
                           "first_ts, last_ts) VALUES(?,?,?,?,?,?,?)"),
                        (uid, phone, route or "", branch or "",
                         1 if answered else 0, ts, ts))


def pbx_routes_by_uids(uids: list) -> dict:
    """מיפוי uid→{route,branch,answered,handled_at} לצירוף עם CDR בהיסטוריה."""
    uids = [u for u in (uids or []) if u]
    if not uids:
        return {}
    out = {}
    with _conn() as c:
        cur = c.cursor()
        for i in range(0, len(uids), 400):
            chunk = uids[i:i + 400]
            ph = ",".join(["?"] * len(chunk))
            cur.execute(_q(f"SELECT uid, route, branch, answered, handled_at, note "
                           f"FROM pbx_route WHERE uid IN ({ph})"), tuple(chunk))
            for r in cur.fetchall():
                out[r["uid"]] = dict(r)
    return out


def pbx_routes_recent(limit: int = 20) -> list:
    """השורות האחרונות ב-pbx_route — לאבחון לכידת ה-worker/live."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT uid, phone, route, branch, answered, last_ts, handled_at "
                       "FROM pbx_route ORDER BY last_ts DESC LIMIT ?"), (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def pbx_note_set(uid: str, note: str):
    """הערה פנימית על שיחה (תיעוד/איכות). upsert — עובד גם לשיחה שלא נלכדה ע"י ה-worker."""
    if not uid:
        return
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE pbx_route SET note=? WHERE uid=?"), (note, uid))
        if not cur.rowcount:
            try:
                cur.execute(_q("INSERT INTO pbx_route(uid, note) VALUES(?,?)"), (uid, note))
            except Exception:  # noqa: BLE001
                pass


def pbx_route_mark_handled(uid: str, when: str):
    if not uid:
        return
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE pbx_route SET handled_at=? WHERE uid=?"), (when, uid))
        # שיחה שלא נלכדה ע"י ה-worker (אין שורה) — יוצרים שורה רק לסימון הטיפול
        if not cur.rowcount:
            try:
                cur.execute(_q("INSERT INTO pbx_route(uid, handled_at) VALUES(?,?)"), (uid, when))
            except Exception:  # noqa: BLE001
                pass


# ── 💬 וואטסאפ: מטא משלנו (מעקב/הערות) ──
def wa_star_set(phone: str, star: bool):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO wa_meta (phone, star) VALUES (?, ?)
            ON CONFLICT(phone) DO UPDATE SET star=excluded.star
        """), (phone, 1 if star else 0))


def wa_stars() -> dict:
    """{phone: 1} לכל השיחות המסומנות במעקב."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT phone, star FROM wa_meta WHERE star = 1"))
        return {r["phone"]: 1 for r in cur.fetchall()}


def wa_note_add(phone: str, text: str, author: str = "") -> int:
    with _conn() as c:
        cur = c.cursor()
        vals = (phone, text, author, now_iso())
        if _USE_PG:
            cur.execute(_q("""
                INSERT INTO wa_notes (phone, text, author, created_at)
                VALUES (?, ?, ?, ?) RETURNING id
            """), vals)
            return cur.fetchone()["id"]
        cur.execute(_q("""
            INSERT INTO wa_notes (phone, text, author, created_at)
            VALUES (?, ?, ?, ?)
        """), vals)
        return cur.lastrowid


def wa_notes_list(phone: str) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT id, text, author, created_at FROM wa_notes
            WHERE phone = ? ORDER BY id DESC
        """), (phone,))
        return [dict(r) for r in cur.fetchall()]


def wa_note_delete(nid: int) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM wa_notes WHERE id = ?"), (nid,))
        return cur.rowcount > 0


def wa_canned_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, title, text FROM wa_canned ORDER BY title"))
        return [dict(r) for r in cur.fetchall()]


def pay_link_add(pru, descr, amount, name, phone):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO pay_links (pru, descr, amount, name, phone, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """), (pru or "", descr or "", float(amount or 0), name or "", phone or "", now_iso()))


def pay_link_mark_paid(pru, tx="", approval="", four_digits="", brand=""):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE pay_links SET status='paid', tx=?, approval=?, four_digits=?, brand=?, paid_at=?
            WHERE pru = ? AND status != 'paid'
        """), (tx or "", approval or "", four_digits or "", brand or "", now_iso(), pru or ""))
        return bool(cur.rowcount)



def pay_link_void(pru) -> bool:
    """קישור שלא שולם ובוטל ידנית (לא נספר יותר בגבייה)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE pay_links SET status='void' WHERE pru = ? AND status != 'paid'"), (pru or "",))
        return bool(cur.rowcount)


def pay_link_get(pru) -> dict:
    """רשומת קישור תשלום לפי pru. נדרש כדי שאימות תשלום יוכל ליפול לדוח
    העסקאות של PayPlus לפי הסכום, כשה-IPN שותק (30/07/2026)."""
    if not (pru or "").strip():
        return {}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM pay_links WHERE pru = ? LIMIT 1"), (pru.strip(),))
        r = cur.fetchone()
        return dict(r) if r else {}


def pay_links_list(q="", limit=60) -> list:
    with _conn() as c:
        cur = c.cursor()
        if (q or "").strip():
            like = f"%{q.strip()}%"
            cur.execute(_q("""SELECT * FROM pay_links
                WHERE descr LIKE ? OR name LIKE ? OR phone LIKE ? OR approval LIKE ? OR four_digits LIKE ?
                ORDER BY id DESC LIMIT ?"""), (like, like, like, like, like, int(limit)))
        else:
            cur.execute(_q("SELECT * FROM pay_links ORDER BY id DESC LIMIT ?"), (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def wa_shadow_add(phone: str, wamid: str, text: str, reply_to: str = "",
                  reply_preview: str = "", ts: int = 0):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO wa_shadow (phone, wamid, text, reply_to, reply_preview, ts, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """), (str(phone), wamid or "", text or "", reply_to or "",
               (reply_preview or "")[:120], int(ts or 0), now_iso()))


def wa_shadow_list(phone: str, limit: int = 80) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT wamid, text, reply_to, reply_preview, ts FROM wa_shadow
                          WHERE phone = ? ORDER BY ts DESC LIMIT ?"""), (str(phone), int(limit)))
        return [dict(r) for r in cur.fetchall()]


# ── WhatsApp עצמאי: חנות ההודעות (מ-webhook ישיר של מטא) ──
def wa_msg_upsert(wamid, phone, direction, mtype, text="", media_id="", media_mime="",
                  media_name="", media_url="", reply_to="", ts=0, status="", raw="",
                  sent_by="", sent_kind="") -> bool:
    """מוסיף הודעה (אידמפוטנטי לפי wamid — Meta עלול לשלוח שוב). מחזיר True אם חדשה."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            INSERT INTO wa_msg (wamid, phone, direction, type, text, media_id, media_mime,
                                media_name, media_url, reply_to, ts, status, raw, created_at,
                                sent_by, sent_kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(wamid) DO NOTHING
        """), (wamid or "", str(phone), direction, mtype, text or "", media_id or "",
               media_mime or "", media_name or "", media_url or "", reply_to or "",
               int(ts or 0), status or "", (raw or "")[:8000], now_iso(),
               sent_by or "", sent_kind or ""))
        return bool(getattr(cur, "rowcount", 0))


def wa_search_inbound(since_ts, keywords, limit=500):
    """חיפוש ראיות: הודעות נכנסות מ-since_ts שמכילות אחת ממילות המפתח. קריאה-בלבד."""
    kws = [k for k in (keywords or []) if k]
    if not kws:
        return []
    like = " OR ".join(["text LIKE ?" for _ in kws])
    params = [int(since_ts or 0)] + [f"%{k}%" for k in kws] + [int(limit)]
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT phone, ts, text FROM wa_msg WHERE direction='in' "
                       "AND ts >= ? AND (" + like + ") ORDER BY ts ASC LIMIT ?"), tuple(params))
        return [{"phone": r["phone"], "ts": r["ts"], "text": r["text"]} for r in cur.fetchall()]


def wa_msg_set_status(wamid: str, status: str, err: str = ""):
    if not wamid:
        return
    with _conn() as c:
        if err:
            c.cursor().execute(_q("UPDATE wa_msg SET status = ?, err = ? WHERE wamid = ?"),
                               (status, err[:300], wamid))
        else:
            c.cursor().execute(_q("UPDATE wa_msg SET status = ? WHERE wamid = ?"), (status, wamid))


def wa_failed_sends(days: int = 7, limit: int = 60) -> list:
    """הודעות יוצאות שנכשלו במסירה (status='failed') + סיבת מטא (err) — לניטור כשלים."""
    import time as _t
    cutoff = int(_t.time()) - int(days) * 86400
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT phone, text, type, err, ts FROM wa_msg
                          WHERE direction = 'out' AND status = 'failed' AND ts >= ?
                          ORDER BY ts DESC LIMIT ?"""), (cutoff, int(limit)))
        return [dict(r) for r in cur.fetchall()]


def wa_msg_set_media_url(wamid: str, url: str):
    if not wamid:
        return
    with _conn() as c:
        c.cursor().execute(_q("UPDATE wa_msg SET media_url = ? WHERE wamid = ?"), (url, wamid))


def wa_media_blob_set(wamid: str, mime: str, data: bytes):
    """שומר גיבוי מדיה (base64) — אידמפוטנטי לפי wamid."""
    if not wamid or not data:
        return
    import base64
    from datetime import datetime, timezone
    b64 = base64.b64encode(data).decode("ascii")
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q("""INSERT INTO wa_media_blob (wamid, mime, b64, created_at)
                              VALUES (?, ?, ?, ?)
                              ON CONFLICT (wamid) DO UPDATE SET mime = EXCLUDED.mime,
                                  b64 = EXCLUDED.b64"""), (wamid, mime or "", b64, now))
        else:
            cur.execute(_q("""INSERT OR REPLACE INTO wa_media_blob (wamid, mime, b64, created_at)
                              VALUES (?, ?, ?, ?)"""), (wamid, mime or "", b64, now))


def wa_media_blob_get(wamid: str):
    """מחזיר (mime, bytes) מהגיבוי, או None."""
    if not wamid:
        return None
    import base64
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT mime, b64 FROM wa_media_blob WHERE wamid = ?"), (wamid,))
        r = cur.fetchone()
        if not r or not r["b64"]:
            return None
        try:
            return r["mime"], base64.b64decode(r["b64"])
        except Exception:  # noqa: BLE001
            return None


def wa_media_blob_del(wamid: str):
    """מחיקת blob (למשל תמונת פרופיל שהועלתה ידנית)."""
    if not wamid:
        return
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM wa_media_blob WHERE wamid = ?"), (wamid,))


# ── מדיה שמורה פר-לקוח (הועלתה ידנית בקונסולה — לא נשלחה בשיחה) ──────────

def wa_saved_media_add(phone: str, mime: str, caption: str, author: str, data: bytes) -> int:
    """שומר קובץ לתיוק תחת הלקוח: שורת אינדקס + blob תחת 'sv:<id>'."""
    with _conn() as c:
        cur = c.cursor()
        vals = (phone, mime or "", caption or "", author or "", now_iso())
        if _USE_PG:
            cur.execute(_q("""
                INSERT INTO wa_saved_media (phone, mime, caption, author, created_at)
                VALUES (?, ?, ?, ?, ?) RETURNING id
            """), vals)
            sid = cur.fetchone()["id"]
        else:
            cur.execute(_q("""
                INSERT INTO wa_saved_media (phone, mime, caption, author, created_at)
                VALUES (?, ?, ?, ?, ?)
            """), vals)
            sid = cur.lastrowid
    wa_media_blob_set(f"sv:{sid}", mime, data)
    return sid


def wa_saved_media_list(phone: str) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT id, mime, caption, author, created_at
                          FROM wa_saved_media WHERE phone = ? ORDER BY id DESC"""), (phone,))
        return [dict(r) for r in cur.fetchall()]


def wa_saved_media_delete(sid: int) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM wa_saved_media WHERE id = ?"), (sid,))
        deleted = cur.rowcount > 0
    wa_media_blob_del(f"sv:{sid}")
    return deleted


def wa_contact_pic_phones() -> set:
    """קבוצת הטלפונים שיש להם תמונת פרופיל שהועלתה ידנית (מפתח 'cpic:<phone>')."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT wamid FROM wa_media_blob WHERE wamid LIKE 'cpic:%'"))
        return {str(r["wamid"])[5:] for r in cur.fetchall()}


def wa_media_pending(limit: int = 50):
    """הודעות מדיה נכנסות שיש להן media_id אך עדיין לא גובו (אין blob) — לגיבוי יזום."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT m.wamid, m.media_id FROM wa_msg m
                          LEFT JOIN wa_media_blob b ON b.wamid = m.wamid
                          WHERE m.direction = 'in' AND m.media_id IS NOT NULL
                            AND m.media_id <> '' AND b.wamid IS NULL
                          ORDER BY m.ts DESC LIMIT ?"""), (limit,))
        return [{"wamid": r["wamid"], "media_id": r["media_id"]} for r in cur.fetchall()]


def wa_contact_upsert(phone, name=None, wa_id=None, in_ts: int = 0, out_ts: int = 0):
    """מעדכן/יוצר איש קשר + חותמות זמן (last_in_ts לחלון 24ש, last_msg_ts לכל הודעה)."""
    msg_ts = int(in_ts or out_ts or 0)
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO wa_contact (phone, name, wa_id, last_in_ts, last_msg_ts, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET
                name        = COALESCE(excluded.name, wa_contact.name),
                wa_id       = COALESCE(excluded.wa_id, wa_contact.wa_id),
                last_in_ts  = CASE WHEN excluded.last_in_ts  > COALESCE(wa_contact.last_in_ts, 0)
                                   THEN excluded.last_in_ts  ELSE wa_contact.last_in_ts END,
                last_msg_ts = CASE WHEN excluded.last_msg_ts > COALESCE(wa_contact.last_msg_ts, 0)
                                   THEN excluded.last_msg_ts ELSE wa_contact.last_msg_ts END,
                -- הודעה נכנסת חדשה מבטלת ארכוב (השיחה חוזרת ל-inbox)
                archived    = CASE WHEN excluded.last_in_ts > 0 THEN 0 ELSE wa_contact.archived END,
                updated_at  = excluded.updated_at
        """), (str(phone), name, wa_id, int(in_ts or 0), msg_ts, now_iso()))


def bot_session_get(phone: str) -> dict:
    """מצב שיחת הבוט ללקוח. חוזר {state, data} (data כ-dict)."""
    import json as _j
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT state, data FROM wa_bot_session WHERE phone = ?"), (str(phone),))
        r = cur.fetchone()
        if not r:
            return {"state": None, "data": {}}
        try:
            data = _j.loads(r["data"]) if r["data"] else {}
        except Exception:  # noqa: BLE001
            data = {}
        return {"state": r["state"], "data": data}


def bot_session_set(phone: str, state: str, data: dict = None):
    import json as _j
    d = _j.dumps(data or {}, ensure_ascii=False)
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q("""INSERT INTO wa_bot_session (phone, state, data, updated_at)
                              VALUES (?,?,?,?)
                              ON CONFLICT(phone) DO UPDATE SET state=excluded.state,
                              data=excluded.data, updated_at=excluded.updated_at"""),
                        (str(phone), state, d, now_iso()))
        else:
            cur.execute(_q("INSERT OR REPLACE INTO wa_bot_session (phone, state, data, updated_at) VALUES (?,?,?,?)"),
                        (str(phone), state, d, now_iso()))


def bot_session_clear(phone: str):
    with _conn() as c:
        c.cursor().execute(_q("DELETE FROM wa_bot_session WHERE phone = ?"), (str(phone),))


def bot_handoff_phones(hours: int = 12) -> set:
    """phones שכרגע ב-handoff פעיל לנציג (state='agent', חותמת צעירה מ-hours).
    משמש לחיווי האייקון 'מצב אנושי' ברשימת השיחות."""
    import json as _j
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    out = set()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT phone, data FROM wa_bot_session WHERE state = 'agent'"))
        for r in cur.fetchall():
            try:
                d = _j.loads(r["data"]) if r["data"] else {}
            except Exception:  # noqa: BLE001
                d = {}
            ts = d.get("ts")
            if not ts:
                out.add(r["phone"]); continue
            try:
                t = datetime.fromisoformat(str(ts)).astimezone(timezone.utc)
                if (now - t).total_seconds() < hours * 3600:
                    out.add(r["phone"])
            except Exception:  # noqa: BLE001
                out.add(r["phone"])
    return out


def bot_awaiting_agent_phones(hours: int = 12) -> set:
    """phones שביקשו נציג אנושי ו**טרם נענו ע"י אדם** (state='agent' בלי data.human,
    חותמת צעירה מ-hours). זה ה'ממתין-לנציג' האמיתי — בלי קשר אם הבוט שלח את הודעת
    ההעברה אחרונה (שמאפסת unread). משמש לחלון הצף + לבאדג' '💬'. ברגע שאדם עונה
    (`_bot_handoff_on` מסמן human=True) הלקוח נושר מכאן אוטומטית."""
    import json as _j
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    out = set()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT phone, data FROM wa_bot_session WHERE state = 'agent'"))
        for r in cur.fetchall():
            try:
                d = _j.loads(r["data"]) if r["data"] else {}
            except Exception:  # noqa: BLE001
                d = {}
            if d.get("human"):                      # אדם כבר ענה → לא 'ממתין'
                continue
            ts = d.get("ts")
            if not ts:
                out.add(r["phone"]); continue
            try:
                t = datetime.fromisoformat(str(ts)).astimezone(timezone.utc)
                if (now - t).total_seconds() < hours * 3600:
                    out.add(r["phone"])
            except Exception:  # noqa: BLE001
                out.add(r["phone"])
    return out


def wa_set_archived(phone, archived: bool):
    """ארכוב/שחזור שיחה בחנות שלנו (מה שה-inbox ה-native קורא)."""
    with _conn() as c:
        c.cursor().execute(_q("UPDATE wa_contact SET archived = ? WHERE phone = ?"),
                           (1 if archived else 0, str(phone)))


def wa_flow_stats(top: int = 50) -> dict:
    """ניתוח כמותי של כל ההיסטוריה לבניית הבוט ה-native: צמתי בוט (פקודות יוצאות
    נפוצות), קלטי לקוח נפוצים, שיעור מעבר-לנציג, אורך שיחות, ואותות תסכול."""
    out = {}
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS m, COUNT(DISTINCT phone) AS p FROM wa_msg")
        r = cur.fetchone(); out["messages"] = r["m"]; out["conversations"] = r["p"]
        # צמתי בוט — הודעות יוצאות נפוצות (התפריטים/פקודות). מנקים [interactive].
        cur.execute(_q("""
            SELECT REPLACE(text, '[interactive]', '') AS t, COUNT(*) AS n
            FROM wa_msg WHERE direction='out' AND text IS NOT NULL AND text <> ''
            GROUP BY REPLACE(text, '[interactive]', '') ORDER BY n DESC LIMIT ?"""), (top,))
        out["bot_prompts"] = [{"text": (r["t"] or "").strip()[:160], "n": r["n"]} for r in cur.fetchall()]
        # קלטי לקוח נפוצים (בחירות תפריט / תשובות)
        cur.execute(_q("""
            SELECT text AS t, COUNT(*) AS n FROM wa_msg
            WHERE direction='in' AND text IS NOT NULL AND text <> ''
            GROUP BY text ORDER BY n DESC LIMIT ?"""), (top,))
        out["customer_inputs"] = [{"text": (r["t"] or "").strip()[:120], "n": r["n"]} for r in cur.fetchall()]
        # מעבר לנציג — כמה שיחות הגיעו לזה
        cur.execute(_q("""SELECT COUNT(DISTINCT phone) AS n FROM wa_msg
                          WHERE direction='in' AND text LIKE '%נציג%'"""))
        out["handoff_convs"] = cur.fetchone()["n"]
        # אותות תסכול בקלט לקוח
        frus = {}
        for kw in ["לא הבנתי", "לא עובד", "נמאס", "אותו דבר", "כבר אמרתי", "מה זה",
                   "לא רוצה", "תפסיק", "אנושי", "בנאדם", "מישהו"]:
            cur.execute(_q("SELECT COUNT(*) AS n FROM wa_msg WHERE direction='in' AND text LIKE ?"),
                        (f"%{kw}%",))
            frus[kw] = cur.fetchone()["n"]
        out["frustration"] = frus
        # התפלגות אורך שיחות (כמה הודעות לכל שיחה)
        cur.execute(_q("""
            SELECT CASE WHEN n<=2 THEN '1-2' WHEN n<=5 THEN '3-5' WHEN n<=10 THEN '6-10'
                        WHEN n<=20 THEN '11-20' ELSE '20+' END AS bucket, COUNT(*) AS c
            FROM (SELECT phone, COUNT(*) AS n FROM wa_msg GROUP BY phone) q
            GROUP BY 1 ORDER BY MIN(n)"""))
        out["length_buckets"] = [{"bucket": r["bucket"], "convs": r["c"]} for r in cur.fetchall()]
    return out


def wa_sample_threads(limit: int = 30, min_msgs: int = 4, max_msgs: int = 30) -> list:
    """דגימת שיחות מלאות (קומפקטי: כיוון+טקסט) לקריאת זרימה איכותנית."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT phone FROM (
                SELECT phone, COUNT(*) AS n FROM wa_msg GROUP BY phone
            ) q WHERE n >= ? AND n <= ? ORDER BY phone DESC LIMIT ?"""),
            (min_msgs, max_msgs, limit))
        phones = [r["phone"] for r in cur.fetchall()]
        threads = []
        for ph in phones:
            cur.execute(_q("""SELECT direction, text FROM wa_msg WHERE phone=?
                              ORDER BY ts ASC LIMIT 40"""), (ph,))
            msgs = [{"d": r["direction"], "t": (r["text"] or "").replace("[interactive]", "").strip()[:140]}
                    for r in cur.fetchall()]
            threads.append({"phone": ph, "msgs": msgs})
        return threads


def wa_archive_all_except(keep_phones: list) -> dict:
    """מעביר את כל השיחות לארכיון חוץ מ-keep_phones (שמשוחזרות). 2 שאילתות."""
    keep = [str(p) for p in keep_phones if p]
    with _conn() as c:
        cur = c.cursor()
        cur.execute("UPDATE wa_contact SET archived = 1")
        if keep:
            ph = ",".join(["?"] * len(keep))
            cur.execute(_q(f"UPDATE wa_contact SET archived = 0 WHERE phone IN ({ph})"), tuple(keep))
        cur.execute("SELECT COUNT(*) AS n FROM wa_contact WHERE archived = 1")
        arch = cur.fetchone()["n"]
    return {"archived": arch, "kept": len(keep)}


def wa_msg_thread(phone: str, limit: int = 80, since: int = 0) -> list:
    """הודעות שיחה (ישן→חדש) מהחנות שלנו — לקריאת inbox עצמאית (שלב 3).
    since>0 → כל ההודעות מאותו רגע ואילך (קפיצה לתוצאת חיפוש ישנה), עד 1500."""
    cols = """wamid, phone, direction, type, text, media_id, media_mime,
              media_name, media_url, reply_to, ts, status, err, sent_by, sent_kind"""
    with _conn() as c:
        cur = c.cursor()
        if since:
            cur.execute(_q(f"SELECT {cols} FROM wa_msg WHERE phone = ? AND ts >= ? ORDER BY ts DESC LIMIT 1500"),
                        (str(phone), int(since)))
        else:
            cur.execute(_q(f"SELECT {cols} FROM wa_msg WHERE phone = ? ORDER BY ts DESC LIMIT ?"),
                        (str(phone), int(limit)))
        rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows


_CURRENCY_TOKENS = {'ש"ח', "שח", "₪", "שקל", "שקלים", "nis", "ils"}


def wa_search_tokens(q: str) -> list:
    """מילות החיפוש אחרי נרמול: בלי פסיקים במספרים (5,800=5800), גרשיים אחידים, בלי מילות מטבע."""
    q = (q or "").lower().replace(",", "").replace("״", '"').replace("%", "").replace("_", "")
    return [w for w in q.split() if w and w not in _CURRENCY_TOKENS]


class WaSearchBusy(Exception):
    """חיפוש אחר בכל ההודעות כבר רץ."""


class WaSearchSlow(Exception):
    """החיפוש עבר את הזמן המותר והופסק."""


# 🔴 31/12/2026: חיפוש בכל ההודעות סורק את כל הטבלה (48–77 שניות כשרצים כמה יחד), והמסך
# שלח אחד על כל עצירה בהקלדה. 8 כאלה תפסו את כל 8 החיבורים ב-pool → השרת לא ענה 50 שניות,
# 502 לכולם ו-Render הפעיל אותו מחדש. לכן: אחד בכל רגע, ועם תקרת זמן.
_WA_SEARCH_LOCK = threading.Lock()
_WA_SEARCH_MAX_S = 15


def wa_msg_search(q: str, phone: str = "", limit: int = 60) -> list:
    """חיפוש טקסט חופשי בתוכן ההודעות (כמו בוואטסאפ) — בכל השיחות או בשיחה אחת. חדש→ישן.
    כל המילים חייבות להופיע (לא כביטוי מדויק), אחרי אותו נרמול משני הצדדים."""
    toks = wa_search_tokens(q)
    if not toks or len("".join(toks)) < 2:
        return []
    norm = "REPLACE(REPLACE(LOWER(text), ',', ''), '״', '\"')"
    sql = "SELECT wamid, phone, direction, text, ts FROM wa_msg WHERE " + " AND ".join(f"{norm} LIKE ?" for _ in toks)
    args = ["%" + w + "%" for w in toks]
    if phone:
        sql += " AND phone = ?"
        args.append(str(phone))
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(int(limit))
    whole = not phone          # שיחה אחת = אינדקס, מהיר; כל השיחות = סריקה מלאה
    if whole and not _WA_SEARCH_LOCK.acquire(blocking=False):
        raise WaSearchBusy()
    try:
        with _conn() as c:
            cur = c.cursor()
            if _USE_PG:
                cur.execute(f"SET LOCAL statement_timeout = '{_WA_SEARCH_MAX_S}s'")   # לטרנזקציה הזו בלבד
            cur.execute(_q(sql), tuple(args))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        if type(e).__name__ == "QueryCanceled":
            raise WaSearchSlow() from e
        raise
    finally:
        if whole:
            _WA_SEARCH_LOCK.release()


def wa_msg_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM wa_msg")
        return cur.fetchone()["n"]


def wa_first_inbound_ts(phone: str) -> int:
    """זמן ההודעה הנכנסת הראשונה מהמספר (epoch). 0 אם מעולם לא כתב לנו.
    משמש להבחין 'לקוח מוכר לפני ההזמנה' מ'יצר קשר אחרי' (רדף אחרי קוד)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT MIN(ts) AS t FROM wa_msg WHERE phone = ? AND direction = 'in'"),
                    (str(phone),))
        r = cur.fetchone()
        return int((r["t"] if r and r["t"] else 0) or 0)


# ── פלייבוק שירותי לאלה ───────────────────────────────────────────────────
def kb_add(lesson: str, by: str = "") -> int:
    import datetime as _dt
    with _conn() as c:
        cur = c.cursor()
        args = (lesson.strip(), by or "", _dt.datetime.now().isoformat(timespec="seconds"))
        if _USE_PG:   # ל-psycopg2 אין lastrowid — משתמשים ב-RETURNING
            cur.execute(_q("INSERT INTO service_kb (lesson, created_by, created_at) "
                           "VALUES (?, ?, ?) RETURNING id"), args)
            row = cur.fetchone()
            return int(row["id"] if row else 0)
        cur.execute(_q("INSERT INTO service_kb (lesson, created_by, created_at) VALUES (?, ?, ?)"),
                    args)
        return cur.lastrowid or 0


def kb_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM service_kb ORDER BY id")
        return [dict(r) for r in cur.fetchall()]


def kb_delete(kb_id: int) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM service_kb WHERE id = ?"), (int(kb_id),))
        return cur.rowcount


def kbp_add(kind: str, phone: str, case_txt: str, text: str) -> int:
    """טיוטת למידה: kind='lesson' (לקח מוצע) או 'question' (שאלה לאסי)."""
    import datetime as _dt
    with _conn() as c:
        cur = c.cursor()
        args = (kind, str(phone or ""), (case_txt or "").strip(), (text or "").strip(),
                _dt.datetime.now().isoformat(timespec="seconds"))
        if _USE_PG:
            cur.execute(_q("INSERT INTO kb_pending (kind, phone, case_txt, text, created_at) "
                           "VALUES (?, ?, ?, ?, ?) RETURNING id"), args)
            row = cur.fetchone()
            return int(row["id"] if row else 0)
        cur.execute(_q("INSERT INTO kb_pending (kind, phone, case_txt, text, created_at) "
                       "VALUES (?, ?, ?, ?, ?)"), args)
        return cur.lastrowid or 0


def kbp_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM kb_pending ORDER BY id")
        return [dict(r) for r in cur.fetchall()]


def kbp_get(pid: int):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM kb_pending WHERE id = ?"), (int(pid),))
        r = cur.fetchone()
        return dict(r) if r else None


def kbp_delete(pid: int) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM kb_pending WHERE id = ?"), (int(pid),))
        return cur.rowcount


# ── לוג טריאז' הונאות ─────────────────────────────────────────────────────
def fraud_log_upsert(order_number, level, risk, protected, method, total,
                     reasons_json, signals_json, ts, wc_status=""):
    """רושם/מעדכן את הוורדיקט להזמנה. לא נוגע ב-outcome (התיוג האנושי) אם קיים."""
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO fraud_log (order_number, level, risk, protected, method, total,
                                   reasons, signals, triaged_at, wc_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_number) DO UPDATE SET
                level=excluded.level, risk=excluded.risk, protected=excluded.protected,
                method=excluded.method, total=excluded.total, reasons=excluded.reasons,
                signals=excluded.signals, triaged_at=excluded.triaged_at,
                wc_status=excluded.wc_status
        """), (str(order_number), level, int(risk or 0), 1 if protected else 0,
               method or "", float(total or 0), reasons_json, signals_json,
               int(ts or 0), wc_status or ""))


def fraud_log_set_outcome(order_number, outcome, by=""):
    """תיוג אנושי של התוצאה: fraud / legit / chargeback / '' (ניקוי). ground-truth."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""UPDATE fraud_log SET outcome=?, outcome_by=?,
                          outcome_at=? WHERE order_number=?"""),
                    (outcome or None, by or "", 0, str(order_number)))
        return cur.rowcount


def fraud_log_get(order_number) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM fraud_log WHERE order_number = ?"),
                    (str(order_number),))
        r = cur.fetchone()
        return dict(r) if r else {}


def fraud_log_list(limit: int = 200, level: str = "", outcome: str = "") -> list:
    q = "SELECT * FROM fraud_log"
    conds, args = [], []
    if level:
        conds.append("level = ?"); args.append(level)
    if outcome == "__none__":
        conds.append("(outcome IS NULL OR outcome = '')")
    elif outcome:
        conds.append("outcome = ?"); args.append(outcome)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY triaged_at DESC LIMIT ?"
    args.append(int(limit))
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(q), tuple(args))
        return [dict(r) for r in cur.fetchall()]


def fraud_log_stats() -> dict:
    """אגרגציה לכיול: לכל רמה — כמה סה""כ, כמה תויגו הונאה/תקין/צ'ארג'בק."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT level,
                            COUNT(*) AS n,
                            SUM(CASE WHEN outcome='fraud' THEN 1 ELSE 0 END) AS fraud,
                            SUM(CASE WHEN outcome='legit' THEN 1 ELSE 0 END) AS legit,
                            SUM(CASE WHEN outcome='chargeback' THEN 1 ELSE 0 END) AS cb,
                            SUM(CASE WHEN outcome IS NULL OR outcome='' THEN 1 ELSE 0 END) AS pending
                          FROM fraud_log GROUP BY level"""))
        return {r["level"]: dict(r) for r in cur.fetchall()}


# ── Stellr — קודים דיגיטליים (מיפוי + לוג הנפקות) ──
def stellr_map_upsert(wc_key, wc_name, product_ref, value, active=1):
    import time as _t
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO stellr_map (wc_key, wc_name, product_ref, value, active, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(wc_key) DO UPDATE SET wc_name=excluded.wc_name,
                product_ref=excluded.product_ref, value=excluded.value,
                active=excluded.active, updated_at=excluded.updated_at
        """), (str(wc_key), wc_name or "", str(product_ref), float(value or 0),
               1 if active else 0, int(_t.time())))


def stellr_map_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM stellr_map ORDER BY wc_name"))
        return [dict(r) for r in cur.fetchall()]


def stellr_map_get(wc_key) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM stellr_map WHERE wc_key = ?"), (str(wc_key),))
        r = cur.fetchone()
        return dict(r) if r else {}


def stellr_map_delete(wc_key) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM stellr_map WHERE wc_key = ?"), (str(wc_key),))
        return cur.rowcount


def stellr_code_exists(line_ref) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT 1 FROM stellr_codes WHERE line_ref = ?"), (str(line_ref),))
        return cur.fetchone() is not None


def stellr_code_add(order_number, line_ref, wc_name, product_ref, value,
                    currency, mode, status, tx_id="", pan="", pin="", error="",
                    branch="", actor="", phone="") -> int:
    import time as _t
    with _conn() as c:
        cur = c.cursor()
        args = (str(order_number), str(line_ref), wc_name or "", str(product_ref or ""),
                float(value or 0), currency or "", mode or "", status or "",
                tx_id or "", pan or "", pin or "", error or "", int(_t.time()),
                str(branch or ""), actor or "", str(phone or ""))
        if _USE_PG:
            cur.execute(_q("""INSERT INTO stellr_codes
                (order_number, line_ref, wc_name, product_ref, value, currency,
                 mode, status, tx_id, pan, pin, error, created_at, branch, actor, phone)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id"""), args)
            return int(cur.fetchone()["id"])
        cur.execute(_q("""INSERT INTO stellr_codes
            (order_number, line_ref, wc_name, product_ref, value, currency,
             mode, status, tx_id, pan, pin, error, created_at, branch, actor, phone)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""), args)
        return int(cur.lastrowid)


def stellr_code_reserve(order_number, line_ref, wc_name, product_ref, value,
                        currency, mode, branch="", actor="", phone=""):
    """תופס את השורה לפני הפנייה לספק. מחזיר id, או None אם כבר תפוסה.

    ⚠️ למה (10/08/2026, קבלה 20057462): הבדיקה הישנה קראה מהמסד ורק *אחרי*
    תשובת סטלר (30-60 שניות) כתבה שורה. בחלון הזה לחיצה שנייה עברה את
    הבדיקה, שתי הנפקות יצאו לאותו מזהה, והשנייה חטפה 403 "המזהה כבר קיים" —
    בלי קוד ובלי דרך לדעת מה קרה לראשונה. התפיסה סוגרת את החלון: ה-UNIQUE
    על line_ref הוא מה שמכריע, לא תזמון.
    """
    try:
        return stellr_code_add(order_number, line_ref, wc_name, product_ref, value,
                               currency, mode, "pending", branch=branch,
                               actor=actor, phone=phone)
    except Exception:  # noqa: BLE001  — כולל IntegrityError בכל מנוע
        return None


def stellr_code_update(code_id, **kw):
    allowed = {"status", "tx_id", "pan", "pin", "error", "sent_at", "phone", "mode"}
    sets = {k: v for k, v in kw.items() if k in allowed}
    if not sets:
        return 0
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"UPDATE stellr_codes SET {', '.join(k+'=?' for k in sets)} WHERE id=?"),
                    (*sets.values(), int(code_id)))
        return cur.rowcount


def stellr_codes_for_order(order_number) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM stellr_codes WHERE order_number = ? ORDER BY id"),
                    (str(order_number),))
        return [dict(r) for r in cur.fetchall()]


def stellr_pos_count_today(branch) -> int:
    """כמה קודים הנפיק סניף היום (תקרה יומית) — קבלות (pos-) + בקשות ידניות (req-)."""
    from datetime import datetime as _dt
    midnight = int(_dt.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT COUNT(*) AS n FROM stellr_codes
                          WHERE (order_number LIKE ? OR order_number LIKE ?)
                            AND created_at >= ? AND status IN ('issued','sent')"""),
                    (f"pos-{branch}-%", f"req-{branch}-%", midnight))
        r = cur.fetchone()
        return int(r["n"] if r else 0)


def stellr_req_add(branch, items_json, phone, mode, requested_by) -> int:
    import time as _t
    with _conn() as c:
        cur = c.cursor()
        args = (str(branch), items_json, phone or "", mode or "print",
                requested_by or "", int(_t.time()))
        if _USE_PG:
            cur.execute(_q("""INSERT INTO stellr_requests
                (branch, items, phone, mode, requested_by, created_at)
                VALUES (?,?,?,?,?,?) RETURNING id"""), args)
            return int(cur.fetchone()["id"])
        cur.execute(_q("""INSERT INTO stellr_requests
            (branch, items, phone, mode, requested_by, created_at)
            VALUES (?,?,?,?,?,?)"""), args)
        return int(cur.lastrowid)


def stellr_req_get(rid) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM stellr_requests WHERE id = ?"), (int(rid),))
        r = cur.fetchone()
        return dict(r) if r else {}


def stellr_req_recent(branch, since_ts: int, status: str = "issued") -> list:
    """בקשות קופה-ידנית שהונפקו בסניף מאז since_ts — לשחזור קוד (סיטי)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT * FROM stellr_requests WHERE branch = ? AND status = ?
                          AND created_at >= ? ORDER BY id DESC LIMIT 40"""),
                    (str(branch), status, int(since_ts)))
        return [dict(r) for r in cur.fetchall()]


def stellr_req_set(rid, status, error="") -> int:
    import time as _t
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""UPDATE stellr_requests SET status=?, decided_at=?, error=?
                          WHERE id=?"""),
                    (status, int(_t.time()), error or "", int(rid)))
        return cur.rowcount


def stellr_codes_list(limit: int = 100) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM stellr_codes ORDER BY id DESC LIMIT ?"), (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def stellr_code_get(code_id) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM stellr_codes WHERE id = ?"), (int(code_id),))
        r = cur.fetchone()
        return dict(r) if r else {}


def stellr_code_delete(code_id) -> int:
    """מחיקת רשומת קוד (ניקוי רשומות בדיקה/שגויות בלבד — אדמין)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM stellr_codes WHERE id = ?"), (int(code_id),))
        return cur.rowcount


# ── תזמון מענה (אלה) ──────────────────────────────────────────
def scheduled_send_add(phone, text, send_at, created_by="אלה") -> int:
    import time as _t
    with _conn() as c:
        cur = c.cursor()
        args = (str(phone), str(text), int(send_at), "pending",
                created_by or "", int(_t.time()))
        if _USE_PG:
            cur.execute(_q("""INSERT INTO scheduled_sends
                (phone, text, send_at, status, created_by, created_at)
                VALUES (?,?,?,?,?,?) RETURNING id"""), args)
            return int(cur.fetchone()["id"])
        cur.execute(_q("""INSERT INTO scheduled_sends
            (phone, text, send_at, status, created_by, created_at)
            VALUES (?,?,?,?,?,?)"""), args)
        return int(cur.lastrowid)


def scheduled_sends_due(now_ts) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM scheduled_sends WHERE status='pending' "
                       "AND send_at <= ? ORDER BY send_at"), (int(now_ts),))
        return [dict(r) for r in cur.fetchall()]


def scheduled_sends_pending() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM scheduled_sends WHERE status='pending' "
                       "ORDER BY send_at"))
        return [dict(r) for r in cur.fetchall()]


def scheduled_send_mark(sid, status, sent_at=None):
    import time as _t
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE scheduled_sends SET status=?, sent_at=? WHERE id=?"),
                    (str(status), int(sent_at or _t.time()), int(sid)))
        return cur.rowcount


def scheduled_send_cancel(sid) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE scheduled_sends SET status='cancelled' "
                       "WHERE id=? AND status='pending'"), (int(sid),))
        return cur.rowcount


# ── הגדרות אפליקציה (kv) — מתגי שירות גלובליים ──
def setting_get(key, default=None):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT value FROM app_settings WHERE key = ?"), (str(key),))
        r = cur.fetchone()
        return (dict(r)["value"] if r else default)


def setting_set(key, value, by=""):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO app_settings (key, value, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                updated_at=excluded.updated_at, updated_by=excluded.updated_by
        """), (str(key), str(value), now_iso(), by or ""))


# ── Green Care — דריסת הגדרות פר מוצר-הורה ──
def greencare_get(wc_product_id) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM greencare_overrides WHERE wc_product_id = ?"),
                    (int(wc_product_id),))
        r = cur.fetchone()
        return dict(r) if r else {}


def greencare_set(wc_product_id, enabled, tier_gc, tier_gcp,
                  price_gc=None, price_gcp=None, by="") -> dict:
    """שומר/מעדכן דריסה. price_gc/price_gcp = None → מחיר לפי נוסחה. מחזיר את השורה."""
    pgc = None if (price_gc is None or price_gc == "") else float(price_gc)
    pgcp = None if (price_gcp is None or price_gcp == "") else float(price_gcp)
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO greencare_overrides (wc_product_id, enabled, tier_gc, tier_gcp,
                                             price_gc, price_gcp, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(wc_product_id) DO UPDATE SET
                enabled=excluded.enabled, tier_gc=excluded.tier_gc,
                tier_gcp=excluded.tier_gcp, price_gc=excluded.price_gc,
                price_gcp=excluded.price_gcp, updated_at=excluded.updated_at,
                updated_by=excluded.updated_by
        """), (int(wc_product_id), 1 if enabled else 0, 1 if tier_gc else 0,
               1 if tier_gcp else 0, pgc, pgcp, now_iso(), by or ""))
    return greencare_get(wc_product_id)


def greencare_delete(wc_product_id) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM greencare_overrides WHERE wc_product_id = ?"),
                    (int(wc_product_id),))
        return cur.rowcount


# ── Green Care — פוליסות פר-לקוח + מימושים ─────────────────────────────
def gc_policy_create(order_id, customer_name, customer_phone, wc_product_id,
                     device_label, plan, price_paid, tl_deductible,
                     start_date, end_date, created_by="", serial="") -> int:
    """יוצר פוליסת Green Care ומחזיר את ה-id. serial — למכירה בסניף (בלי הזמנת אתר)."""
    args = (int(order_id) if order_id else None, customer_name or "",
            customer_phone or "", int(wc_product_id) if wc_product_id else None,
            device_label or "", plan or "gc",
            float(price_paid or 0), float(tl_deductible or 0),
            start_date or "", end_date or "", "active", now_iso(), created_by or "",
            str(serial or "").strip())
    cols = ("order_id, customer_name, customer_phone, wc_product_id, device_label, "
            "plan, price_paid, tl_deductible, start_date, end_date, status, "
            "created_at, created_by, serial")
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(f"INSERT INTO greencare_policies ({cols}) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id"), args)
            row = cur.fetchone()
            return int(row["id"] if row else 0)
        cur.execute(_q(f"INSERT INTO greencare_policies ({cols}) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"), args)
        return int(cur.lastrowid or 0)


def gc_policy_get(policy_id) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM greencare_policies WHERE id = ?"), (int(policy_id),))
        r = cur.fetchone()
        return dict(r) if r else {}


def gc_policy_delete(policy_id) -> int:
    """מחיקה לצמיתות של פוליסה + המימושים שלה. שכבת ה-API אוכפת שרק
    פוליסה מבוטלת נמחקת."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM greencare_claims WHERE policy_id = ?"), (int(policy_id),))
        cur.execute(_q("DELETE FROM greencare_policies WHERE id = ?"), (int(policy_id),))
        return int(cur.rowcount or 0)


def gc_policy_set_invoice(policy_id, invoice_ref) -> dict:
    with _conn() as c:
        c.cursor().execute(_q("UPDATE greencare_policies SET invoice_ref = ? WHERE id = ?"),
                           (str(invoice_ref or "").strip(), int(policy_id)))
    return gc_policy_get(policy_id)


def gc_policy_set_serial(policy_id, serial) -> dict:
    """IMEI/סידורי של המכשיר המכוסה — בעיקר לפוליסות אתר (נוצרות בלי סידורי)."""
    with _conn() as c:
        c.cursor().execute(_q("UPDATE greencare_policies SET serial = ? WHERE id = ?"),
                           (str(serial or "").strip(), int(policy_id)))
    return gc_policy_get(policy_id)


def gc_policies_list(limit: int = 500) -> list:
    """כל הפוליסות (אתר + סניפים), החדשה ראשונה — לאזור ניהול הפוליסות."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM greencare_policies ORDER BY id DESC LIMIT ?"),
                    (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def gc_claims_for_policies(policy_ids: list) -> dict:
    """{policy_id: [claims]} בשאילתה אחת — לחישוב שימוש ברשימת הפוליסות."""
    ids = [int(i) for i in (policy_ids or []) if i]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    out = {}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"SELECT * FROM greencare_claims WHERE policy_id IN ({marks}) "
                       "ORDER BY id"), tuple(ids))
        for r in cur.fetchall():
            d = dict(r)
            out.setdefault(int(d["policy_id"]), []).append(d)
    return out


def gc_policy_by_serial(serial: str) -> list:
    """כל הפוליסות על מספר סידורי (החדשה ראשונה) — לבדיקת פוליסה קיימת בסניף."""
    sn = str(serial or "").strip()
    if not sn:
        return []
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM greencare_policies WHERE serial = ? ORDER BY id DESC"),
                    (sn,))
        return [dict(r) for r in cur.fetchall()]


def gc_policy_by_order(order_id) -> dict:
    """הפוליסה האחרונה שנוצרה להזמנה (או {} אם אין)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM greencare_policies WHERE order_id = ? "
                       "ORDER BY id DESC LIMIT 1"), (int(order_id),))
        r = cur.fetchone()
        return dict(r) if r else {}


def gc_policy_set_status(policy_id, status) -> dict:
    with _conn() as c:
        c.cursor().execute(_q("UPDATE greencare_policies SET status = ? WHERE id = ?"),
                           (str(status), int(policy_id)))
    return gc_policy_get(policy_id)


def gc_policy_set_tl_deductible(policy_id, tl_deductible) -> dict:
    with _conn() as c:
        c.cursor().execute(_q("UPDATE greencare_policies SET tl_deductible = ? WHERE id = ?"),
                           (float(tl_deductible or 0), int(policy_id)))
    return gc_policy_get(policy_id)


def gc_claims_list(policy_id) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM greencare_claims WHERE policy_id = ? ORDER BY id"),
                    (int(policy_id),))
        return [dict(r) for r in cur.fetchall()]


def gc_claim_add(policy_id, claim_type, claim_date, note, deductible, created_by="") -> int:
    args = (int(policy_id), claim_type or "", claim_date or now_iso(),
            note or "", float(deductible or 0), created_by or "")
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q("INSERT INTO greencare_claims (policy_id, claim_type, claim_date, "
                           "note, deductible, created_by) VALUES (?,?,?,?,?,?) RETURNING id"), args)
            row = cur.fetchone()
            return int(row["id"] if row else 0)
        cur.execute(_q("INSERT INTO greencare_claims (policy_id, claim_type, claim_date, "
                       "note, deductible, created_by) VALUES (?,?,?,?,?,?)"), args)
        return int(cur.lastrowid or 0)


# ── Trade-In — רשומת מכשיר ישן פר-הזמנה ────────────────────────────────
def tradein_create(order_id, brand, model, storage, est_value,
                   notes="", created_by="") -> int:
    args = (int(order_id) if order_id else None, brand or "", model or "",
            storage or "", float(est_value or 0), None, "pending_pickup",
            notes or "", now_iso(), now_iso(), created_by or "")
    cols = ("order_id, brand, model, storage, est_value, final_value, status, "
            "notes, created_at, updated_at, created_by")
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(f"INSERT INTO tradein_records ({cols}) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id"), args)
            row = cur.fetchone()
            return int(row["id"] if row else 0)
        cur.execute(_q(f"INSERT INTO tradein_records ({cols}) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?)"), args)
        return int(cur.lastrowid or 0)


def tradein_get(rec_id) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM tradein_records WHERE id = ?"), (int(rec_id),))
        r = cur.fetchone()
        return dict(r) if r else {}


def tradein_by_order(order_id) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM tradein_records WHERE order_id = ? "
                       "ORDER BY id DESC LIMIT 1"), (int(order_id),))
        r = cur.fetchone()
        return dict(r) if r else {}


def tradein_set_status(rec_id, status, final_value=None, note=None) -> dict:
    """מקדם סטטוס טרייד-אין. final_value/note אופציונליים (note מתווסף בסוגריים)."""
    rec = tradein_get(rec_id)
    if not rec:
        return {}
    notes = rec.get("notes") or ""
    if note:
        stamp = now_iso()[:16].replace("T", " ")
        notes = (notes + "\n" if notes else "") + f"[{stamp}] {note}"
    fv = rec.get("final_value") if final_value is None else float(final_value)
    with _conn() as c:
        c.cursor().execute(_q("UPDATE tradein_records SET status = ?, final_value = ?, "
                              "notes = ?, updated_at = ? WHERE id = ?"),
                           (str(status), fv, notes, now_iso(), int(rec_id)))
    return tradein_get(rec_id)


def wa_msg_get(wamid: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM wa_msg WHERE wamid = ?"), (str(wamid),))
        r = cur.fetchone()
        return dict(r) if r else None


def wa_contact_get(phone: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM wa_contact WHERE phone = ?"), (str(phone),))
        r = cur.fetchone()
        return dict(r) if r else None


def wa_conversations(limit: int = 300) -> list:
    """רשימת שיחות מהחנות שלנו (איש קשר + הודעה אחרונה) — לקריאת inbox עצמאית."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT c.phone, c.name, c.last_in_ts, c.last_msg_ts, c.live_chat, c.archived,
                   (SELECT m.text FROM wa_msg m WHERE m.phone = c.phone
                    ORDER BY m.ts DESC LIMIT 1) AS last_msg
            FROM wa_contact c
            WHERE c.last_msg_ts IS NOT NULL
            ORDER BY c.last_msg_ts DESC LIMIT ?
        """), (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def wa_search(q: str, limit: int = 50) -> list:
    """חיפוש native באנשי הקשר (שם/טלפון) — מחליף את חיפוש ה-dashboard של קונקטופ.
    אותו פורמט כמו wa_conversations."""
    q = (q or "").strip()
    if not q:
        return []
    digits = "".join(ch for ch in q if ch.isdigit())
    like = "%" + q + "%"
    sel = ("SELECT c.phone, c.name, c.last_in_ts, c.last_msg_ts, c.live_chat, c.archived, "
           "(SELECT m.text FROM wa_msg m WHERE m.phone = c.phone ORDER BY m.ts DESC LIMIT 1) AS last_msg "
           "FROM wa_contact c WHERE ")
    with _conn() as c:
        cur = c.cursor()
        # חיפוש לפי טלפון רק כשהשאילתה *היא* מספר טלפון ("5800 ש\"ח" ≠ טלפון — 26/10, אסי)
        if digits and len(digits) >= 4 and re.fullmatch(r"[\d\s+\-()]+", q):
            cur.execute(_q(sel + "(c.phone LIKE ? OR c.name LIKE ?) "
                           "ORDER BY c.last_msg_ts DESC LIMIT ?"),
                        ("%" + digits + "%", like, int(limit)))
        else:
            cur.execute(_q(sel + "c.name LIKE ? ORDER BY c.last_msg_ts DESC LIMIT ?"),
                        (like, int(limit)))
        return [dict(r) for r in cur.fetchall()]


# ── שליחה מתוזמנת ──
def wa_sched_add(phone, text, send_at, name="", order_number="", total="", pru="",
                 descr="", created_by="") -> int:
    vals = (str(phone), text or "", name or "", order_number or "", total or "", pru or "",
            descr or "", send_at, created_by or "", now_iso())
    cols = "(phone, text, name, order_number, total, pru, descr, send_at, status, created_by, created_at)"
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(f"INSERT INTO wa_scheduled {cols} VALUES (?,?,?,?,?,?,?,?,'pending',?,?) RETURNING id"), vals)
            return cur.fetchone()["id"]
        cur.execute(_q(f"INSERT INTO wa_scheduled {cols} VALUES (?,?,?,?,?,?,?,?,'pending',?,?)"), vals)
        return cur.lastrowid


def wa_sched_due(now_iso_str: str) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT * FROM wa_scheduled
                          WHERE status = 'pending' AND send_at <= ? ORDER BY send_at"""),
                    (now_iso_str,))
        return [dict(r) for r in cur.fetchall()]


def wa_sched_pending() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM wa_scheduled WHERE status = 'pending' ORDER BY send_at")
        return [dict(r) for r in cur.fetchall()]


def wa_sched_mark(sid, status, via="", err="", sent_at=""):
    with _conn() as c:
        c.cursor().execute(_q("""UPDATE wa_scheduled SET status=?, via=?, err=?, sent_at=?
                                 WHERE id=?"""), (status, via or "", (err or "")[:300],
                                                  sent_at or now_iso(), int(sid)))


def wa_sched_cancel(sid) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE wa_scheduled SET status='canceled' WHERE id=? AND status='pending'"),
                    (int(sid),))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


# ── שינוי סטטוס הזמנה מתוזמן ──
def sched_status_add(order_id, status, run_at, order_number="", status_label="",
                     created_by="") -> int:
    vals = (str(order_id), str(order_number or ""), status, status_label or "",
            run_at, created_by or "", now_iso())
    cols = "(order_id, order_number, status, status_label, run_at, state, created_by, created_at)"
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(f"INSERT INTO scheduled_status {cols} VALUES (?,?,?,?,?,'pending',?,?) RETURNING id"), vals)
            return cur.fetchone()["id"]
        cur.execute(_q(f"INSERT INTO scheduled_status {cols} VALUES (?,?,?,?,?,'pending',?,?)"), vals)
        return cur.lastrowid


def sched_status_due(now_iso_str: str) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT * FROM scheduled_status
                          WHERE state = 'pending' AND run_at <= ? ORDER BY run_at"""),
                    (now_iso_str,))
        return [dict(r) for r in cur.fetchall()]


def sched_status_pending() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM scheduled_status WHERE state = 'pending' ORDER BY run_at")
        return [dict(r) for r in cur.fetchall()]


def sched_status_mark(sid, state, err=""):
    with _conn() as c:
        c.cursor().execute(_q("""UPDATE scheduled_status SET state=?, err=?, done_at=?
                                 WHERE id=?"""), (state, (err or "")[:300], now_iso(), int(sid)))


def sched_status_cancel(sid) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE scheduled_status SET state='canceled' WHERE id=? AND state='pending'"),
                    (int(sid),))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


# ── חשבוניות לקוח (נקלטו ממייל הקופה) ──
def invoice_exists(email_uid: str) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT 1 FROM customer_invoices WHERE email_uid = ?"), (str(email_uid),))
        return cur.fetchone() is not None


def invoice_doc_exists(doc_number: str) -> bool:
    dn = str(doc_number or "").strip()
    if not dn:
        return False
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT 1 FROM customer_invoices WHERE doc_number = ?"), (dn,))
        return cur.fetchone() is not None


def invoices_reset() -> int:
    """מוחק את כל החשבוניות שנקלטו — לקליטה מחדש אחרי כיוונון פענוח."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute("DELETE FROM customer_invoices")
        return cur.rowcount if hasattr(cur, "rowcount") else 0


def invoice_add(email_uid, pdf_b64, doc_number="", doc_type="", total="",
                issued_date="", customer_name="", customer_phone="",
                order_number="", filename="", subject="") -> int:
    cols = ("(doc_number, doc_type, total, issued_date, customer_name, customer_phone, "
            "order_number, filename, subject, email_uid, pdf_b64, captured_at)")
    vals = (str(doc_number or ""), doc_type or "", str(total or ""), issued_date or "",
            customer_name or "", customer_phone or "", str(order_number or ""),
            filename or "", (subject or "")[:300], str(email_uid), pdf_b64 or "", now_iso())
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(f"INSERT INTO customer_invoices {cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                           "ON CONFLICT (email_uid) DO NOTHING RETURNING id"), vals)
            row = cur.fetchone()
            return row["id"] if row else 0
        try:
            cur.execute(_q(f"INSERT INTO customer_invoices {cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"), vals)
            return cur.lastrowid
        except Exception:  # noqa: BLE001 — sqlite unique violation (dedup)
            return 0


def invoice_search(phone="", q="", order="", limit=40) -> list:
    """חיפוש חשבוניות לפי טלפון לקוח ו/או טקסט (מספר מסמך/שם/סכום). בלי ה-PDF."""
    fields = ("id, doc_number, doc_type, total, issued_date, customer_name, "
              "customer_phone, order_number, filename, subject, captured_at")
    where, args = [], []
    if phone:
        d = "".join(ch for ch in str(phone) if ch.isdigit())[-9:]
        where.append("customer_phone LIKE ?")
        args.append(f"%{d}%")
    if order:
        where.append("order_number = ?")
        args.append(str(order).strip())
    if q:
        where.append("(doc_number LIKE ? OR customer_name LIKE ? OR total LIKE ? "
                     "OR order_number LIKE ? OR subject LIKE ?)")
        args += [f"%{q}%"] * 5
    sql = f"SELECT {fields} FROM customer_invoices"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(sql), tuple(args))
        return [dict(r) for r in cur.fetchall()]


def invoice_get(iid: int, with_pdf: bool = False):
    cols = "*" if with_pdf else ("id, doc_number, doc_type, total, issued_date, "
                                  "customer_name, customer_phone, filename, subject, captured_at")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"SELECT {cols} FROM customer_invoices WHERE id = ?"), (int(iid),))
        r = cur.fetchone()
        return dict(r) if r else None


def invoice_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM customer_invoices")
        return cur.fetchone()["n"]


def wa_bf_done_set(phone: str):
    with _conn() as c:
        c.cursor().execute(_q("""INSERT INTO wa_backfill_done (phone, done_at) VALUES (?, ?)
                                 ON CONFLICT(phone) DO NOTHING"""), (str(phone), now_iso()))


def wa_bf_done_all() -> set:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT phone FROM wa_backfill_done")
        return {r["phone"] for r in cur.fetchall()}


def wa_bf_done_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM wa_backfill_done")
        return cur.fetchone()["n"]


def wa_canned_add(title: str, text: str):
    with _conn() as c:
        c.cursor().execute(_q(
            "INSERT INTO wa_canned (title, text, created_at) VALUES (?, ?, ?)"),
            (title, text, now_iso()))


def wa_canned_delete(cid: int) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM wa_canned WHERE id = ?"), (cid,))
        return cur.rowcount > 0


# ── תור אורי ──
def uri_job_add(phone: str, question: str, source: str = "panel") -> int:
    """source='panel' → טיוטה לאסי בקונסולה. source='bot' → תשובה אוטומטית ללקוח."""
    with _conn() as c:
        cur = c.cursor()
        vals = (phone, question, source, now_iso())
        if _USE_PG:
            cur.execute(_q("""
                INSERT INTO uri_jobs (phone, question, source, created_at)
                VALUES (?, ?, ?, ?) RETURNING id"""), vals)
            return cur.fetchone()["id"]
        cur.execute(_q("""
            INSERT INTO uri_jobs (phone, question, source, created_at) VALUES (?, ?, ?, ?)"""), vals)
        return cur.lastrowid


def uri_job_get(jid: int):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM uri_jobs WHERE id = ?"), (jid,))
        r = cur.fetchone()
        return dict(r) if r else None


def uri_job_stats(hours: int = 24) -> dict:
    """שיעור הכשל של אלה בחלון נתון + הכשלים האחרונים.

    ⚠️ למה (אסי, 19/08/2026): "יותר מדי כאלו נתקעת" — הלקוחות קיבלו
    "סליחה, יש לי תקלה רגעית" שוב ושוב, ולא הייתה **שום** מדידה של כמה
    זה קורה. בלי המספר אי אפשר לדעת אם תיקון עזר.
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    cut = (_dt.now(_tz.utc).astimezone() - _td(hours=hours)).isoformat(timespec="seconds")
    out = {"hours": hours, "by_status": {}, "total": 0, "error_rate": 0.0, "recent_errors": []}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT status, COUNT(*) AS n FROM uri_jobs
                          WHERE created_at >= ? AND question <> '[WARMUP]'
                          GROUP BY status"""), (cut,))
        for r in cur.fetchall():
            out["by_status"][str(r["status"])] = int(r["n"])
        out["total"] = sum(out["by_status"].values())
        err = out["by_status"].get("error", 0)
        out["error_rate"] = round(err * 100.0 / out["total"], 1) if out["total"] else 0.0
        cur.execute(_q("""SELECT id, phone, question, created_at, answered_at
                          FROM uri_jobs WHERE status = 'error' AND created_at >= ?
                          ORDER BY id DESC LIMIT 12"""), (cut,))
        out["recent_errors"] = [dict(r) for r in cur.fetchall()]
    # ⚠️ הסיבה נשמרת ב-sales_state בנפרד מהתשובה (שלא תדלוף ללקוח) — מצרפים כאן
    for e in out["recent_errors"]:
        try:
            e["reason"] = sales_state_get(f"urierr:{e.get('id')}") or ""
        except Exception:  # noqa: BLE001
            e["reason"] = ""
    return out


def uri_history(phone: str, limit: int = 80) -> list:
    """היסטוריית השיחה עם אורי לטלפון נתון (להמשכיות בין מכשירים).
    מחזיר את ה-jobs שכבר נענו, מהישן לחדש; מדלג על warmup ועל ריקים."""
    phone = (phone or "").strip()
    if not phone:
        return []
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT id, question, status, answer, created_at, answered_at
            FROM uri_jobs
            WHERE phone = ? AND status IN ('done','error')
                  AND question <> '[WARMUP]'
            ORDER BY id DESC LIMIT ?"""), (phone, int(limit)))
        rows = [dict(r) for r in cur.fetchall()]
    rows.reverse()
    return rows


def uri_jobs_pending(mark_running: bool = True) -> list:
    """משימות ממתינות לגשר; מסומנות running כדי שלא יימשכו פעמיים."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT id, phone, question, source FROM uri_jobs
            WHERE status = 'pending' ORDER BY id LIMIT 5"""))
        jobs = [dict(r) for r in cur.fetchall()]
        if mark_running and jobs:
            ids = tuple(j["id"] for j in jobs)
            cur.execute(_q(
                f"UPDATE uri_jobs SET status='running' WHERE id IN ({','.join('?'*len(ids))})"),
                ids)
    return jobs


def uri_job_answer(jid: int, answer: str, status: str = "done"):
    with _conn() as c:
        c.cursor().execute(_q("""
            UPDATE uri_jobs SET answer = ?, status = ?, answered_at = ? WHERE id = ?"""),
            (answer, status, now_iso(), jid))


def uri_jobs_requeue_stuck(minutes: int = 10):
    """משימות שנתקעו ב-running (הגשר נפל באמצע) — חוזרות לתור."""
    cutoff = (datetime.now(timezone.utc).astimezone()
              - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    with _conn() as c:
        c.cursor().execute(_q("""
            UPDATE uri_jobs SET status='pending'
            WHERE status='running' AND created_at < ?"""), (cutoff,))


def wa_push_sub_add(endpoint: str, sub_json: str, ua: str = ""):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO wa_push_subs (endpoint, sub, ua, created_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET sub=excluded.sub, ua=excluded.ua
        """), (endpoint, sub_json, ua, now_iso()))


def wa_push_subs() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, endpoint, sub, ua, user_id FROM wa_push_subs"))
        return [dict(r) for r in cur.fetchall()]


def wa_push_sub_delete(endpoint: str):
    with _conn() as c:
        c.cursor().execute(_q("DELETE FROM wa_push_subs WHERE endpoint = ?"), (endpoint,))


def sales_docids_since(since_prefix: str) -> set:
    """doc_ids שכבר נקלטו עם sale_date >= since_prefix (לדילוג באיסוף)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT DISTINCT doc_id FROM sales WHERE sale_date >= ?"), (since_prefix,))
        return {str(r["doc_id"]) for r in cur.fetchall()}


def sales_by_serial(serial: str) -> list:
    """כל שורות המכירה לסריאל נתון (אבחון: doc_type/branch/qty/date) — למה ריפוי לא תפס."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT doc_id, name, qty, price, serial, branch_id, doc_type, sale_date
                          FROM sales WHERE serial = ? ORDER BY sale_date DESC LIMIT 20"""), (serial,))
        return [dict(r) for r in cur.fetchall()]


def transfer_items_by_serial(serial: str) -> list:
    """פריטי-העברה לסריאל + סטטוס ההעברה והזמנים — לאבחון למה ריפוי-נמכר לא תפס."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT ti.id AS item_id, ti.op_id, ti.serial, ti.received, ti.name,
                   t.status, t.to_branch_id, t.from_branch_id,
                   t.created_at, t.first_seen
            FROM transfer_items ti JOIN transfers t ON t.op_id = ti.op_id
            WHERE ti.serial = ? ORDER BY t.created_at DESC LIMIT 10"""), (serial,))
        return [dict(r) for r in cur.fetchall()]


def sales_summary() -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS lines, COUNT(DISTINCT doc_id) AS docs, MIN(sale_date) AS min_d, MAX(sale_date) AS max_d FROM sales")
        r = dict(cur.fetchone())
        return {"lines": r.get("lines") or 0, "docs": r.get("docs") or 0,
                "min_date": r.get("min_d"), "max_date": r.get("max_d")}


def sales_aggregate(since_date: str, branch_id=None) -> dict:
    """סך מכירה נטו לכל מוצר מאז תאריך (כולל). מחזיר {product_id: {qty, last_date, branches:{b:qty}}}.
    qty חתום (החזרות שליליות) → נטו. since_date בפורמט ISO (משווים על prefix sale_date)."""
    out = {}
    with _conn() as c:
        cur = c.cursor()
        sql = "SELECT product_id, branch_id, qty, sale_date FROM sales WHERE sale_date >= ?"
        params = [since_date]
        if branch_id not in (None, "", "all"):
            sql += " AND branch_id = ?"
            params.append(int(branch_id))
        cur.execute(_q(sql), tuple(params))
        for r in cur.fetchall():
            pid = str(r["product_id"])
            d = out.setdefault(pid, {"qty": 0.0, "last_date": "", "branches": {}})
            q = float(r["qty"] or 0)
            d["qty"] += q
            b = r["branch_id"]
            if b is not None:
                d["branches"][int(b)] = d["branches"].get(int(b), 0.0) + q
            sd = r["sale_date"] or ""
            if sd > d["last_date"]:
                d["last_date"] = sd
    return out


def _il_today():
    """תאריך 'היום' בשעון ישראל (Asia/Jerusalem) — לא UTC, אחרת drift סביב חצות."""
    from datetime import datetime, timedelta
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Jerusalem"))
    except Exception:  # noqa: BLE001
        from datetime import timezone
        return datetime.now(timezone.utc) + timedelta(hours=3)   # fallback: IL קיץ (UTC+3)


# פריטי משלוח/איסוף אינם 'מכירה' — מסוננים מהמכירות/קטגוריות/אחרונות (אסי, 26/06).
# ⚠️ ה-LIKE דרך **פרמטרים** ('משלוח%'), לא % מילולי ב-SQL — אחרת psycopg2 שובר
# על Postgres (ה-% מתנגש עם placeholder ה-%s ש-_q מייצר). _SALES_SHIP_PARAMS נוסף לכל שאילתה.
_SALES_SHIP_FILTER = " AND {a}name NOT LIKE ? AND {a}name NOT LIKE ? "
_SALES_SHIP_PARAMS = ["משלוח%", "איסוף%"]

import re as _re_amt
# סיטי (סניף 3) עובד בחצי-קופה — סכום ה"מכירה" כתוב בהערת ההורדה ("הורדה מהמלאי 1220שח").
_REMOVAL_AMT = _re_amt.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:ש[\"'׳״]?ח|₪)")
# נפילה: 'הורדה מהמלאי 1350' (ספרות בלי מילת מטבע — אורי לפעמים שוכח את 'ש"ח')
_REMOVAL_AMT_PREFIX = _re_amt.compile(r"הורד[הת]?\s*(?:מ|מה)?המלאי\s*(\d[\d,]*(?:\.\d+)?)")
_REMOVAL_AMT_BARE = _re_amt.compile(r"(?<![\d.])(\d[\d,]*(?:\.\d+)?)(?![\d.])")


def _parse_removal_amount(note) -> float:
    """מחלץ סכום מהערת הורדת-מלאי (סיטי): 'הורדה מהמלאי 1220שח' → 1220.0. 0 אם אין.
    תופס גם ספרות-בלבד (בלי 'ש"ח'): אחרי 'הורדה מהמלאי', או מספר-מחיר יחיד בהערה."""
    s = str(note or "")
    m = _REMOVAL_AMT.search(s) or _REMOVAL_AMT_PREFIX.search(s)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except (TypeError, ValueError):
            return 0.0
    # נפילה אחרונה: מספר בודד בטווח-מחיר (100–50000) — מק"טים (5xxxxx) וכמויות קטנות מסוננים.
    # רק כשיש **מספר יחיד** סביר; ריבוי מספרים = עמום → 0 (אסי ימלא ידנית).
    nums = []
    for x in _REMOVAL_AMT_BARE.findall(s):
        try:
            v = float(x.replace(",", ""))
        except (TypeError, ValueError):
            continue
        if 100 <= v <= 50000:
            nums.append(v)
    return nums[0] if len(nums) == 1 else 0.0


def removal_amount_set(op_id, amount) -> None:
    """סכום ידני להורדת-מלאי (op) — כשהעובד שכח לרשום בהערה, **או כשטעה בסכום**.
    נשמר אצלנו (לא בקופה) ו**גובר על הסכום שבהערה** (ראה removal_effective_amount).
    amount=0 מנקה את העקיפה וחוזרים לסכום שבהערה."""
    sales_state_set(f"rem_amt:{op_id}", str(round(float(amount or 0), 2)))


def removal_amount_get(op_id) -> float:
    v = sales_state_get(f"rem_amt:{op_id}")
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def removal_effective_amount(note, op_id) -> float:
    """סכום הורדה אפקטיבי: **הסכום הידני שהוזן אצלנו גובר** (=תיקון מפורש של אסי, גם כשהעובד
    רשם סכום שגוי בהערה), ורק בהיעדרו נופלים לסכום שנפרס מההערה."""
    return removal_amount_get(op_id) or _parse_removal_amount(note)


def _city_removal_sales(cur, since, until=None) -> list:
    """הורדות-מלאי סיטי (סניף 3, חצי-קופה) כ'מכירות' — מאוחדות לפי op. ⚠️ ה-note עם הסכום
    הוא ברמת ה-op אך מאוחסן על כל שורות-הפריט שלו, לכן סופרים את הסכום **פעם אחת לכל op**
    (אחרת כפל-ספירה ב-op רב-פריטי). הסכום: הידני שהוזן אצלנו אם קיים (תיקון), אחרת מההערה.
    מחזיר [{op_id, product_id, name, amount, removed_at}]. since/until = טווח removed_at."""
    if until is not None:
        cur.execute(_q("""SELECT op_id, product_id, name, note, removed_at FROM removals
            WHERE removed_at >= ? AND removed_at <= ? ORDER BY op_id, line_no"""), (since, until))
    else:
        cur.execute(_q("""SELECT op_id, product_id, name, note, removed_at FROM removals
            WHERE removed_at >= ? ORDER BY op_id, line_no"""), (since,))
    ops = {}
    for r in cur.fetchall():
        op = ops.get(r["op_id"])
        if op is None:
            ops[r["op_id"]] = {"op_id": r["op_id"], "product_id": r["product_id"],
                               "name": (r["name"] or "").strip() or "הורדת מלאי",
                               "note_amt": _parse_removal_amount(r["note"]), "removed_at": r["removed_at"]}
        else:
            if not op["note_amt"]:
                op["note_amt"] = _parse_removal_amount(r["note"])
            if op["name"] == "הורדת מלאי" and (r["name"] or "").strip():
                op["name"] = r["name"].strip()
    out = []
    for op in ops.values():
        amt = removal_amount_get(op["op_id"]) or op["note_amt"]   # תיקון ידני גובר על ההערה
        if not amt:
            continue
        out.append({"op_id": op["op_id"], "product_id": op["product_id"],
                    "name": op["name"], "amount": amt, "removed_at": op["removed_at"]})
    return out


def sales_dashboard(branch_id=None, from_date=None, to_date=None, period=None) -> dict:
    """מכירות ללוח הבית (טבלת sales; qty חתום: מכירה +, זיכוי −). ברירת מחדל=היום (שעון IL).
    period='yesterday' → אתמול · from_date/to_date (YYYY-MM-DD) → טווח. by_branch/today/
    categories/recent מעל הטווח; weekly=14 ימים אחרונים (sparkline קבוע). פריטי משלוח/איסוף
    מסוננים (אינם 'מכירה'). recent מקובץ לפי מסמך (עסקה אחת = שורה אחת), לא לפי שורת-פריט."""
    from datetime import timedelta
    now = _il_today()
    today = now.strftime("%Y-%m-%d")
    if period == "yesterday":
        f = t = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    elif from_date:
        f = str(from_date)[:10]
        t = (str(to_date)[:10] if to_date else f)
    else:
        f = t = today
    t_end = t + "T99"   # כולל את כל שעות יום-הסיום (sale_date הוא ISO 'YYYY-MM-DDThh:mm')
    d14 = (now - timedelta(days=13)).strftime("%Y-%m-%d")
    bsel = None
    if branch_id not in (None, "", "all"):
        try:
            bsel = int(branch_id)
        except (TypeError, ValueError):
            bsel = None
    ship = _SALES_SHIP_FILTER.format(a="")        # בלי alias
    ship_s = _SALES_SHIP_FILTER.format(a="s.")    # עם alias s
    out = {"by_branch": {}, "today": {"revenue": 0, "credits": 0, "count": 0},
           "categories": [], "recent": [], "weekly": [], "from": f, "to": t, "date": f}
    with _conn() as c:
        cur = c.cursor()
        # סך לכל סניף בטווח (revenue=מכירה doc_type 0 · credits=זיכוי doc_type 5)
        # revenue = נטו: מכירות (0) + זיכויים/ביטולים (5, qty שלילי) — תואם "מכירות בקופה" של NewOrder.
        # כולל משלוח (NewOrder כולל אותו בסך). credits מוצג בנפרד (אינפורמטיבי).
        cur.execute(_q("""SELECT branch_id,
            SUM(CASE WHEN doc_type IN (0,5) THEN qty*price ELSE 0 END) AS revenue,
            SUM(CASE WHEN doc_type=5 THEN qty*price ELSE 0 END) AS credits,
            COUNT(DISTINCT CASE WHEN doc_type=0 THEN doc_id END) AS cnt
            FROM sales WHERE sale_date >= ? AND sale_date <= ?
            GROUP BY branch_id"""), (f, t_end))
        for r in cur.fetchall():
            b = r["branch_id"]
            if b is None:
                continue
            out["by_branch"][int(b)] = {"revenue": round(float(r["revenue"] or 0)),
                                        "credits": round(abs(float(r["credits"] or 0))),
                                        "count": int(r["cnt"] or 0)}
        # סיטי (סניף 3, חצי-קופה): המכירות הן הורדות-מלאי עם הסכום בהערה — מסכמים ומשייכים כסניף 3
        city_rem = _city_removal_sales(cur, f, t_end)        # מאוחד לפי op (בלי כפל-ספירה)
        rem_sum = sum(cr["amount"] for cr in city_rem)
        rem_cnt = len(city_rem)
        if rem_sum:
            b3 = out["by_branch"].setdefault(3, {"revenue": 0, "credits": 0, "count": 0})
            b3["revenue"] = round(b3["revenue"] + rem_sum)
            b3["count"] += rem_cnt
        if bsel is not None:
            out["today"] = dict(out["by_branch"].get(bsel, {"revenue": 0, "credits": 0, "count": 0}))
        else:
            out["today"] = {"revenue": round(sum(v["revenue"] for v in out["by_branch"].values())),
                            "credits": round(sum(v["credits"] for v in out["by_branch"].values())),
                            "count": sum(v["count"] for v in out["by_branch"].values())}
        bfilt = " AND s.branch_id = ?" if bsel is not None else ""
        bp = [bsel] if bsel is not None else []
        # פילוח קטגוריות (מכירות בלבד, ללא משלוחים)
        cur.execute(_q("""SELECT COALESCE(NULLIF(c.category,''),'אחר') AS cat, SUM(s.qty*s.price) AS rev
            FROM sales s LEFT JOIN catalog c ON s.product_id = c.product_id
            WHERE s.sale_date >= ? AND s.sale_date <= ? AND s.doc_type IN (0,5)""" + ship_s + bfilt + """
            GROUP BY cat"""), tuple([f, t_end] + _SALES_SHIP_PARAMS + bp))
        cat_rev = {}
        for r in cur.fetchall():
            rev = float(r["rev"] or 0)
            if rev > 0:
                cat_rev[r["cat"]] = cat_rev.get(r["cat"], 0.0) + rev
        # הורדות-סיטי לפי קטגוריית המוצר (כשמציגים הכל או את סיטי) — משלים את הדונט
        if (bsel is None or bsel == 3) and city_rem:
            pids = [cr["product_id"] for cr in city_rem if cr["product_id"]]
            catmap = {}
            if pids:
                qm = ",".join(["?"] * len(pids))
                cur.execute(_q("SELECT product_id, category FROM catalog WHERE product_id IN (" + qm + ")"),
                            tuple(pids))
                catmap = {str(r["product_id"]): (r["category"] or "").strip() for r in cur.fetchall()}
            for cr in city_rem:
                cat = catmap.get(str(cr["product_id"])) or "אחר"
                cat_rev[cat] = cat_rev.get(cat, 0.0) + cr["amount"]
        out["categories"] = sorted(
            [{"category": k, "revenue": round(v)} for k, v in cat_rev.items() if v > 0],
            key=lambda x: x["revenue"], reverse=True)[:12]
        # מכירות אחרונות — לפי מסמך (עסקה), לא לפי שורת-פריט. שם=הפריט היקר בעסקה.
        cur.execute(_q("""SELECT doc_id, branch_id, name, qty, price, sale_date FROM sales s
            WHERE s.sale_date >= ? AND s.sale_date <= ? AND s.doc_type=0""" + ship_s + bfilt + """
            ORDER BY sale_date DESC LIMIT 500"""), tuple([f, t_end] + _SALES_SHIP_PARAMS + bp))
        docs = {}
        for r in cur.fetchall():
            did = r["doc_id"]
            amt = float(r["qty"] or 0) * float(r["price"] or 0)
            d = docs.get(did)
            if d is None:
                d = docs[did] = {"doc_id": did, "branch_id": r["branch_id"],
                                 "ts": r["sale_date"], "amount": 0.0, "name": r["name"] or "",
                                 "_top": -1e18, "items": 0}
            d["amount"] += amt
            d["items"] += 1
            if (r["sale_date"] or "") > (d["ts"] or ""):
                d["ts"] = r["sale_date"]
            if amt > d["_top"]:
                d["_top"] = amt
                d["name"] = r["name"] or d["name"]
        recent_items = [{"name": d["name"], "amount": round(d["amount"]), "items": d["items"],
                         "branch_id": d["branch_id"], "ts": d["ts"]} for d in docs.values()]
        # הורדות-סיטי כשורות-מכירה (שם המוצר הסריאלי + הסכום שחולץ מההערה) — כשמציגים הכל/סיטי
        if (bsel is None or bsel == 3) and city_rem:
            for cr in city_rem:
                recent_items.append({"name": cr["name"], "amount": round(cr["amount"]), "items": 1,
                                     "branch_id": 3, "ts": cr["removed_at"]})
        out["recent"] = sorted(recent_items, key=lambda x: x["ts"] or "", reverse=True)[:25]
        # הכנסה יומית 14 ימים (sparkline שבוע-מול-שבוע) — קבוע, לא תלוי בטווח הנבחר
        cur.execute(_q("""SELECT substr(sale_date,1,10) AS day, SUM(s.qty*s.price) AS rev FROM sales s
            WHERE s.sale_date >= ? AND s.doc_type IN (0,5)""" + bfilt + """
            GROUP BY day ORDER BY day"""), tuple([d14] + bp))
        daymap = {r["day"]: round(float(r["rev"] or 0)) for r in cur.fetchall()}
        # הורדות-סיטי לגרף — רק כשמציגים הכל או את סיטי (סניף 3); מאוחד לפי op (בלי כפל)
        if bsel is None or bsel == 3:
            for cr in _city_removal_sales(cur, d14):
                day = (cr["removed_at"] or "")[:10]
                daymap[day] = round(daymap.get(day, 0) + cr["amount"])
        days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(13, -1, -1)]
        out["weekly"] = [{"day": d, "revenue": daymap.get(d, 0)} for d in days]
    return out


# ── הורדות מלאי מרלוג (removals) ───────────────────────────────────
def removals_insert(rows: list) -> int:
    """row: {op_id,line_no,product_id,name,qty,serials,employee,branch_id,removed_at}. idempotent."""
    if not rows:
        return 0
    n = 0
    with _conn() as c:
        cur = c.cursor()
        for r in rows:
            cur.execute(_q("""
                INSERT INTO removals (op_id, line_no, product_id, name, qty, serials, employee, note, branch_id, removed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(op_id, line_no) DO NOTHING
            """), (str(r.get("op_id")), int(r.get("line_no") or 0), str(r.get("product_id") or ""),
                   r.get("name") or "", float(r.get("qty") or 0), r.get("serials") or "",
                   r.get("employee") or "", r.get("note") or "",
                   int(r["branch_id"]) if r.get("branch_id") not in (None, "") else None,
                   r.get("removed_at") or ""))
            n += 1
    return n


def pos_open_transfer_match(branch_id, code) -> list:
    """קריאה-בלבד: פריטי העברה **פתוחים** (received=0) לסניף היעד שתואמים לקוד
    (סריאל או ברקוד). לא מסמן כלום — משמש את מסך הסריקה החכם כדי להחליט אם
    הסריקה היא קליטת-העברה או הורדה-מהמלאי. `is_serial` מבדיל מקרה חד-משמעי
    (סריאל) מדו-משמעי (ברקוד לא-סידורי שיכול להיות גם קליטה וגם הורדה)."""
    code = (code or "").strip()
    if not code:
        return []
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            SELECT ti.id, ti.op_id, ti.product_id, ti.name, ti.serial, ti.barcode,
                   t.from_branch_id
              FROM transfer_items ti
              JOIN transfers t ON t.op_id = ti.op_id
             WHERE (ti.serial = ? OR ti.barcode = ?)
               AND t.to_branch_id = ? AND ti.received = 0
        """), (code, code, int(branch_id)))
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["is_serial"] = bool((r.get("serial") or "").strip()
                              and str(r.get("serial")).strip() == code)
        r["from_name"] = cfg.branch_name(r.get("from_branch_id"))
    return rows


# ── pos_removals: תור "הורדה מהמלאי" מ-GreenOS אל הקופה (דרך סוכן RPA) ──
def pos_removal_add(branch_id, employee_name, amount, items, note="",
                    employee_no="", created_by="") -> int:
    """קולט פעולת הורדה אחת (תעודה) לתור. items = list[{sku,name,qty,serial}]."""
    import json as _json
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            INSERT INTO pos_removals
              (created_at, status, branch_id, employee_name, employee_no,
               amount, note, items, created_by)
            VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
        """) if _USE_PG else """
            INSERT INTO pos_removals
              (created_at, status, branch_id, employee_name, employee_no,
               amount, note, items, created_by)
            VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?)
        """.replace("?", "?"),
            (now_iso(),
             int(branch_id) if str(branch_id).strip() not in ("", "None") else None,
             (employee_name or "").strip(), (employee_no or "").strip(),
             float(amount or 0), (note or "").strip(),
             _json.dumps(items or [], ensure_ascii=False), (created_by or "").strip()))
        if _USE_PG:
            return int(cur.fetchone()["id"])
        return int(cur.lastrowid)


def _pos_removal_row(r) -> dict:
    import json as _json
    d = dict(r)
    try:
        d["items"] = _json.loads(d.get("items") or "[]")
    except Exception:  # noqa: BLE001
        d["items"] = []
    return d


def pos_removals_list(status=None, limit=100, due_only=False) -> list:
    """due_only = רק פעולות שהגיע זמנן (אחרי backoff של ניסיון שנכשל) — לסוכן."""
    with _conn() as c:
        cur = c.cursor()
        if status and due_only:
            cur.execute(_q("SELECT * FROM pos_removals WHERE status = ? "
                           "AND (next_try_at IS NULL OR next_try_at <= ?) "
                           "ORDER BY id ASC LIMIT ?"), (status, now_iso(), int(limit)))
        elif status:
            cur.execute(_q("SELECT * FROM pos_removals WHERE status = ? "
                           "ORDER BY id DESC LIMIT ?"), (status, int(limit)))
        else:
            cur.execute(_q("SELECT * FROM pos_removals ORDER BY id DESC LIMIT ?"),
                        (int(limit),))
        return [_pos_removal_row(r) for r in cur.fetchall()]


def pos_removal_get(rid) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM pos_removals WHERE id = ?"), (int(rid),))
        row = cur.fetchone()
        return _pos_removal_row(row) if row else None


def pos_removal_claim(rid) -> bool:
    """תפיסה אטומית: pending → applying. מחזיר True אם נתפס עכשיו (מונע הרצה כפולה
    של הסוכן על אותה פעולה). False = כבר לא pending (מישהו/משהו אחר תפס).
    מקדם attempts ומסמן last_try_at — כדי לזהות תקיעה ולחשב backoff."""
    with _conn() as c:
        cur = c.cursor()
        # ⚠️ גם ה-backoff נאכף כאן ולא רק בשאילתת ה"ממתינות": סוכן בגרסה ישנה
        # (או כל קורא אחר) לא יוכל לעקוף אותו ולהצית לולאת ניסיונות צמודה.
        cur.execute(_q("UPDATE pos_removals "
                       "SET status='applying', attempts = COALESCE(attempts,0) + 1, "
                       "    last_try_at = ? "
                       "WHERE id = ? AND status = 'pending' "
                       "  AND (next_try_at IS NULL OR next_try_at <= ?)"),
                    (now_iso(), int(rid), now_iso()))
        return (cur.rowcount or 0) > 0


def pos_removal_retry(rid, error=None, delay_sec=60) -> None:
    """כשל אינו סוף הדרך: הפעולה חוזרת ל-pending עם זמן ניסיון הבא.
    ⚠️ עיקרון: פריט שהוזן להורדה חייב בסוף לרדת בקופה — לא נוטשים אותו בשגיאה."""
    nxt = (datetime.now(timezone.utc).astimezone()
           + timedelta(seconds=int(delay_sec))).isoformat(timespec="seconds")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE pos_removals
               SET status = 'pending', next_try_at = ?, error = ?, applied_at = NULL
             WHERE id = ?
        """), (nxt, (str(error)[:400] if error else None), int(rid)))


def pos_removals_requeue_stale(max_sec=900) -> int:
    """פעולה שנתפסה (applying) והסוכן קרס/נסגר באמצע — חוזרת לתור אחרי max_sec.
    בלי זה היא הייתה נשארת 'מוזן עכשיו' לנצח, והמלאי לא היה יורד."""
    cutoff = (datetime.now(timezone.utc).astimezone()
              - timedelta(seconds=int(max_sec))).isoformat(timespec="seconds")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE pos_removals
               SET status = 'pending', next_try_at = NULL,
                   error = 'הסוכן נעצר באמצע ההזנה — הפעולה הוחזרה לתור'
             WHERE status = 'applying' AND COALESCE(last_try_at, created_at) < ?
        """), (cutoff,))
        return cur.rowcount or 0


def pos_removals_purge(keep_done=False) -> int:
    """ניקוי הרשימה (התחלה מחדש). keep_done=True משאיר פעולות שהושלמו."""
    with _conn() as c:
        cur = c.cursor()
        if keep_done:
            cur.execute(_q("DELETE FROM pos_removals WHERE status <> 'done'"))
        else:
            cur.execute(_q("DELETE FROM pos_removals"))
        return cur.rowcount or 0


def pos_removal_set_status(rid, status, pos_doc_no=None, error=None) -> None:
    if status == "pending":
        # חזרה מוצלחת לתור (הרצה יבשה) — לא נחשבת ניסיון כושל; מאפסים את המונה
        # כדי שלא תיצבע בטעות כ"תקועה".
        with _conn() as c:
            cur = c.cursor()
            cur.execute(_q("UPDATE pos_removals SET status='pending', attempts=0, "
                           "next_try_at=NULL, applied_at=NULL, error=? WHERE id=?"),
                        ((str(error)[:400] if error else None), int(rid)))
        return
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""
            UPDATE pos_removals
               SET status = ?, applied_at = ?, pos_doc_no = ?, error = ?
             WHERE id = ?
        """), (status,
               now_iso() if status in ("done", "error") else None,
               (str(pos_doc_no) if pos_doc_no else None),
               (str(error)[:400] if error else None), int(rid)))


def removals_opids_since(since_prefix: str) -> set:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT DISTINCT op_id FROM removals WHERE removed_at >= ?"), (since_prefix,))
        return {str(r["op_id"]) for r in cur.fetchall()}


def removals_aggregate(since_date: str, branch_id=None) -> dict:
    """סך כמות שהורדה לכל מוצר מאז תאריך. {product_id: qty}. (מרלוג בלבד = מכירות בפועל)."""
    out = {}
    with _conn() as c:
        cur = c.cursor()
        sql = "SELECT product_id, qty FROM removals WHERE removed_at >= ?"
        params = [since_date]
        if branch_id not in (None, "", "all"):
            sql += " AND branch_id = ?"
            params.append(int(branch_id))
        cur.execute(_q(sql), tuple(params))
        for r in cur.fetchall():
            pid = str(r["product_id"])
            out[pid] = out.get(pid, 0.0) + float(r["qty"] or 0)
    return out


def removals_list(from_date: str, to_date: str = None) -> list:
    """שורות הורדה בטווח (removed_at בין from..to). מוחזר ממוין מהחדש לישן."""
    with _conn() as c:
        cur = c.cursor()
        if to_date:
            cur.execute(_q("""SELECT * FROM removals WHERE removed_at >= ? AND removed_at <= ?
                              ORDER BY removed_at DESC"""), (from_date, to_date + "T99"))
        else:
            cur.execute(_q("SELECT * FROM removals WHERE removed_at >= ? ORDER BY removed_at DESC"),
                        (from_date,))
        return [dict(r) for r in cur.fetchall()]


def removals_summary() -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS lines, COUNT(DISTINCT op_id) AS ops, MIN(removed_at) AS mn, MAX(removed_at) AS mx FROM removals")
        r = dict(cur.fetchone())
        return {"lines": r.get("lines") or 0, "ops": r.get("ops") or 0,
                "min_date": r.get("mn"), "max_date": r.get("mx")}


# ── טיוטת הזמנה (order_plan) — רשימה שטוחה ─────────────────────────
def order_add(lines: list) -> int:
    with _conn() as c:
        cur = c.cursor()
        for ln in lines:
            cur.execute(_q("""
                INSERT INTO order_plan (product_id, name, qty, supplier, category, kind, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """), (str(ln.get("product_id") or ""), ln.get("name") or "", int(ln.get("qty") or 1),
                   ln.get("supplier") or "", ln.get("category") or "", ln.get("kind") or "", now_iso()))
        return len(lines)


def order_replace_product(product_id, lines: list) -> int:
    """מחליף את שורת ההזמנה למוצר (מחיקה+הוספה). lines ריק = הסרה."""
    pid = str(product_id)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM order_plan WHERE product_id = ?"), (pid,))
        for ln in lines:
            cur.execute(_q("""
                INSERT INTO order_plan (product_id, name, qty, supplier, category, kind, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """), (pid, ln.get("name") or "", int(ln.get("qty") or 1),
                   ln.get("supplier") or "", ln.get("category") or "", ln.get("kind") or "", now_iso()))
        return len(lines)


def order_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM order_plan ORDER BY supplier, name")
        return [dict(r) for r in cur.fetchall()]


def order_delete(pid_row) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM order_plan WHERE id = ?"), (pid_row,))
        return cur.rowcount if hasattr(cur, "rowcount") else 0


def order_clear():
    with _conn() as c:
        c.cursor().execute("DELETE FROM order_plan")


def order_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM order_plan")
        return cur.fetchone()["n"]


def order_product_ids() -> set:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT DISTINCT product_id FROM order_plan")
        return {str(r["product_id"]) for r in cur.fetchall()}


# ── קטלוג מוצרים (cache ב-DB) ──────────────────────────────────────
def catalog_replace(rows: list):
    """מחליף את כל הקטלוג. row: {product_id,name,stock,supplier,category,kind,barcode,active}."""
    ts = now_iso()
    with _conn() as c:
        cur = c.cursor()
        cur.execute("DELETE FROM catalog")
        for r in rows:
            cur.execute(_q("""
                INSERT INTO catalog (product_id, name, stock, supplier, category, kind, barcode, active, is_stock, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """), (str(r.get("product_id")), r.get("name") or "", float(r.get("stock") or 0),
                   r.get("supplier") or "", r.get("category") or "", r.get("kind") or "",
                   r.get("barcode") or "", 1 if r.get("active") else 0,
                   1 if r.get("is_stock", True) else 0, ts))


def catalog_load() -> dict:
    """{pid: {name,stock,supplier,category,kind,barcode,active}}."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM catalog")
        out = {}
        for r in cur.fetchall():
            d = dict(r)
            out[str(d["product_id"])] = {
                "name": d["name"], "stock": d["stock"], "supplier": d["supplier"],
                "category": d["category"], "kind": d["kind"], "barcode": d["barcode"],
                "active": bool(d["active"]),
                # ברירת מחדל True לרשומות ישנות שעוד לא רועננו עם העמודה
                "is_stock": bool(d["is_stock"]) if d.get("is_stock") is not None else True,
            }
        return out


def catalog_meta() -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM catalog")
        r = dict(cur.fetchone())
        return {"count": r.get("n") or 0, "updated_at": r.get("u")}


# ── מכשירים מאושרים (device allowlist) ─────────────────────────────
def device_get(token: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM devices WHERE token = ?"), (str(token),))
        return _row_to_dict(cur.fetchone())


def device_register(token, name, ua, ip, branch_hint, status, auto=False):
    with _conn() as c:
        c.cursor().execute(_q("""
            INSERT INTO devices (token, name, status, auto, ua, ip, branch_hint, created_at, last_seen, approved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(token) DO NOTHING
        """), (str(token), name or "", status, 1 if auto else 0, ua or "", ip or "",
               str(branch_hint or ""), now_iso(), now_iso(),
               now_iso() if status == "approved" else None))


def device_set_name(token: str, name: str) -> bool:
    """שם תצוגה לעמדה (מופיע ב'נוצרה ע"י' של פוליסות/העברות)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE devices SET name = ? WHERE token = ?"), (name, str(token)))
        return cur.rowcount > 0


def actor_rename(old: str, new: str) -> dict:
    """שינוי שם עמדה מתפשט גם לרישומים היסטוריים — 'נוצרה ע"י' הוא צילום טקסט,
    אחרת שם ישן ('מכשיר קיים (2)') נשאר להופיע לנצח בפאנלים."""
    out = {}
    with _conn() as c:
        cur = c.cursor()
        for table in ("greencare_policies", "greencare_claims", "transfer_plan"):
            try:
                cur.execute(_q(f"UPDATE {table} SET created_by = ? WHERE created_by = ?"),
                            (new, old))
                out[table] = cur.rowcount
            except Exception:
                out[table] = -1
    return out


def device_set_status(token: str, status: str) -> bool:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""UPDATE devices SET status = ?, approved_at = ?
                          WHERE token = ?"""),
                    (status, now_iso() if status == "approved" else None, str(token)))
        return bool(cur.rowcount)


def device_set_locked(token: str, branch_id) -> bool:
    """קובע את הסניף הנעול של המכשיר (אימוץ ראשוני או אחרי אישור מנהל)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE devices SET branch_locked = ? WHERE token = ?"),
                    (str(branch_id), str(token)))
        return bool(cur.rowcount)


def device_touch(token: str, branch_id=None):
    """מעדכן last_seen, ואם סופק branch_id — גם את הסניף הנוכחי (כדי שלוח
    ניהול המכשירים יראה מאיפה המכשיר עובד עכשיו, לא איפה שנרשם לראשונה)."""
    with _conn() as c:
        cur = c.cursor()
        if branch_id:
            cur.execute(_q("UPDATE devices SET last_seen = ?, branch_hint = ? WHERE token = ?"),
                        (now_iso(), str(branch_id), str(token)))
        else:
            cur.execute(_q("UPDATE devices SET last_seen = ? WHERE token = ?"),
                        (now_iso(), str(token)))


def device_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM devices ORDER BY created_at DESC")
        return [dict(r) for r in cur.fetchall()]


def catalog_light() -> list:
    """קטלוג מצומצם לחיפוש בצד הלקוח (טאב מלאי חי).
    `stock` (סך כל הסניפים, מהרענון האחרון) משמש רק לסינון/מיון "רק עם מלאי" —
    הכמויות המוצגות עצמן תמיד נקראות חי."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT product_id, name, barcode, kind, category, supplier, active, stock FROM catalog")
        return [{"product_id": r["product_id"], "name": r["name"], "barcode": r["barcode"],
                 "kind": r["kind"], "category": r["category"], "supplier": r["supplier"],
                 "active": bool(r["active"]), "stock": r["stock"] or 0} for r in cur.fetchall()]


def rebalance_last_scan() -> str:
    with _conn() as c:
        cur = c.cursor()
        cur.execute("SELECT MAX(scanned_at) AS m FROM rebalance")
        row = cur.fetchone()
        return (row["m"] if row else None) or None


def stats() -> dict:
    with _conn() as c:
        cur = c.cursor()
        out = {}
        for st in ("in_transit", "partial", "received"):
            cur.execute(_q("SELECT COUNT(*) AS n FROM transfers WHERE status = ?"), (st,))
            out[st] = cur.fetchone()["n"]
        return out


# ── עדכונים לסניפים ──────────────────────────────────────────────────
def _bu_row(r) -> dict:
    d = dict(r)
    d["branches"] = [b for b in (d.get("branches") or "").split(",") if b]
    d["ack"] = bool(d.get("ack"))
    d["pinned"] = bool(d.get("pinned"))
    return d


def branch_update_add(**kw) -> int:
    cols = ("kind", "title", "body", "image_url", "sku", "permalink", "price_now",
            "price_old", "branches", "starts_at", "ends_at", "ack", "pinned",
            "status", "created_by")
    vals = [kw.get(c) for c in cols]
    with _conn() as c:
        cur = c.cursor()
        q = ("INSERT INTO branch_updates (created_at, %s) VALUES (%s)"
             % (", ".join(cols), ", ".join(["?"] * (len(cols) + 1))))
        if _USE_PG:
            cur.execute(_q(q + " RETURNING id"), [now_iso()] + vals)
            return int(cur.fetchone()["id"])
        cur.execute(q, [now_iso()] + vals)
        return int(cur.lastrowid)


def branch_update_set(uid, **kw) -> None:
    if not kw:
        return
    sets = ", ".join("%s = ?" % k for k in kw)
    with _conn() as c:
        c.cursor().execute(_q("UPDATE branch_updates SET %s WHERE id = ?" % sets),
                           list(kw.values()) + [int(uid)])


def branch_updates_list(status="published", limit=100) -> list:
    with _conn() as c:
        cur = c.cursor()
        if status:
            cur.execute(_q("SELECT * FROM branch_updates WHERE status = ? "
                           "ORDER BY pinned DESC, id DESC LIMIT ?"), (status, int(limit)))
        else:
            cur.execute(_q("SELECT * FROM branch_updates ORDER BY id DESC LIMIT ?"),
                        (int(limit),))
        return [_bu_row(r) for r in cur.fetchall()]


def branch_updates_for(branch_id, limit=30) -> list:
    """עדכונים שרלוונטיים לסניף **עכשיו**: פורסמו, בתוקף, וממוקדים אליו.
    ⚠️ הסינון כאן ולא בצד הלקוח — מבצע שפג תוקפו לא אמור להגיע למכשיר בכלל."""
    today = now_iso()[:10]
    out = []
    for u in branch_updates_list("published", 200):
        if u.get("starts_at") and str(u["starts_at"])[:10] > today:
            continue
        if u.get("ends_at") and str(u["ends_at"])[:10] < today:
            continue
        if u["branches"] and str(branch_id) not in u["branches"]:
            continue
        out.append(u)
        if len(out) >= limit:
            break
    return out


def branch_update_read(uid, branch_id, employee="", acked=False) -> None:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id FROM branch_updates_reads WHERE update_id = ? "
                       "AND branch_id = ?"), (int(uid), int(branch_id)))
        row = cur.fetchone()
        if row:
            if acked:
                cur.execute(_q("UPDATE branch_updates_reads SET acked = 1, employee = ?, "
                               "read_at = ? WHERE id = ?"),
                            (employee or "", now_iso(), row["id"]))
            return
        cur.execute(_q("INSERT INTO branch_updates_reads (update_id, branch_id, employee, "
                       "read_at, acked) VALUES (?, ?, ?, ?, ?)"),
                    (int(uid), int(branch_id), employee or "", now_iso(), 1 if acked else 0))


def branch_updates_reads(uid) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM branch_updates_reads WHERE update_id = ? "
                       "ORDER BY read_at"), (int(uid),))
        return [dict(r) for r in cur.fetchall()]


def branch_updates_read_map(uids) -> dict:
    """{update_id: [branch_id,...]} — לדוח הקריאה במסך הניהול."""
    uids = [int(u) for u in uids if u is not None]
    if not uids:
        return {}
    out = {}
    with _conn() as c:
        cur = c.cursor()
        marks = ",".join(["?"] * len(uids))
        cur.execute(_q("SELECT update_id, branch_id FROM branch_updates_reads "
                       "WHERE update_id IN (%s)" % marks), uids)
        for r in cur.fetchall():
            out.setdefault(int(r["update_id"]), []).append(int(r["branch_id"]))
    return out


def branch_update_question_add(uid, branch_id, employee, text) -> int:
    with _conn() as c:
        cur = c.cursor()
        q = ("INSERT INTO branch_update_questions (update_id, branch_id, employee, text, "
             "created_at) VALUES (?, ?, ?, ?, ?)")
        args = (int(uid), int(branch_id), (employee or "").strip(),
                (text or "").strip(), now_iso())
        if _USE_PG:
            cur.execute(_q(q + " RETURNING id"), args)
            return int(cur.fetchone()["id"])
        cur.execute(q, args)
        return int(cur.lastrowid)


def branch_update_question_answer(qid, answer, by="") -> None:
    with _conn() as c:
        c.cursor().execute(_q("UPDATE branch_update_questions SET answer = ?, "
                              "answered_at = ?, answered_by = ? WHERE id = ?"),
                           ((answer or "").strip(), now_iso(), by or "", int(qid)))


def branch_update_questions(uid=None, unanswered=False) -> list:
    where, args = [], []
    if uid is not None:
        where.append("update_id = ?")
        args.append(int(uid))
    if unanswered:
        where.append("(answer IS NULL OR answer = '')")
    sql = "SELECT * FROM branch_update_questions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT 200"
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(sql), args)
        return [dict(r) for r in cur.fetchall()]


def branch_update_delete(uid) -> str:
    """מוחק עדכון + הקריאות + השאלות, ומחזיר את מפתח התמונה למחיקה.
    ⚠️ התמונות הן מה שתופח באמת (blob לכל עדכון), לא השורות."""
    uid = int(uid)
    img = ""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT image_url FROM branch_updates WHERE id = ?"), (uid,))
        r = cur.fetchone()
        if r:
            u = str(r["image_url"] or "")
            if "/api/branch-updates/image/" in u:
                img = u.rsplit("/", 1)[-1]
        cur.execute(_q("DELETE FROM branch_update_questions WHERE update_id = ?"), (uid,))
        cur.execute(_q("DELETE FROM branch_updates_reads WHERE update_id = ?"), (uid,))
        cur.execute(_q("DELETE FROM branch_updates WHERE id = ?"), (uid,))
    if img:
        try:
            with _conn() as c:
                c.cursor().execute(_q("DELETE FROM wa_media_blob WHERE wamid = ?"), (img,))
        except Exception:  # noqa: BLE001
            pass
    return img


def branch_updates_stale(days=90) -> list:
    """עדכונים שראוי לנקות: מוסתרים, או שתוקפם פג לפני יותר מ-days."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc).astimezone()
              - timedelta(days=int(days))).strftime("%Y-%m-%d")
    out = []
    for u in branch_updates_list(None, 500):
        ends = str(u.get("ends_at") or "")[:10]
        created = str(u.get("created_at") or "")[:10]
        if u.get("status") == "archived" and created and created < cutoff:
            out.append(u["id"])
        elif ends and ends < cutoff:
            out.append(u["id"])
    return out



# ──────────────────────────────────────────────────────────────
# 👤 משתמשי GreenOS (13/10/2026)
# ──────────────────────────────────────────────────────────────
# סיסמאות: PBKDF2-SHA256 מהספרייה הסטנדרטית (בלי תלות חדשה). אסימון סשן נשמר
# כ-SHA256 בלבד — דליפת ה-DB לא חושפת סשנים פעילים.
import hashlib as _hl
import hmac as _hmac
import json
import secrets as _secrets

_PBKDF2_ITERS = 200_000


def pw_hash(password: str) -> str:
    salt = _secrets.token_bytes(16)
    h = _hl.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERS)
    return f"pbkdf2${_PBKDF2_ITERS}${salt.hex()}${h.hex()}"


def pw_check(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, h = (stored or "").split("$")
        if algo != "pbkdf2":
            return False
        got = _hl.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters))
        return _hmac.compare_digest(got.hex(), h)
    except Exception:  # noqa: BLE001
        return False


def _user_row(r):
    d = _row_to_dict(r)
    if not d:
        return None
    try:
        d["perms"] = json.loads(d.get("perms") or "[]")
    except Exception:  # noqa: BLE001
        d["perms"] = []
    d["active"] = bool(int(d.get("active") or 0))
    return d


def user_create(username, name, password, role="user", perms=None) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""INSERT INTO users (username, name, pw_hash, role, perms, active, created_at)
                          VALUES (?, ?, ?, ?, ?, 1, ?)"""),
                    (username.strip().lower(), name.strip(), pw_hash(password), role,
                     json.dumps(list(perms or [])), now_iso()))
    return user_get_by_username(username)


def user_get(uid):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM users WHERE id = ?"), (int(uid),))
        return _user_row(cur.fetchone())


def user_get_by_username(username):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM users WHERE username = ?"), ((username or "").strip().lower(),))
        return _user_row(cur.fetchone())


def users_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM users ORDER BY role DESC, name"))
        return [_user_row(r) for r in cur.fetchall()]


def users_owner_count() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT COUNT(*) AS n FROM users WHERE role = 'owner' AND active = 1"))
        return int(cur.fetchone()["n"])


def user_update(uid, **kw):
    allowed = {"name", "role", "perms", "active"}
    sets, vals = [], []
    for k, v in kw.items():
        if k not in allowed or v is None:
            continue
        if k == "perms":
            v = json.dumps(list(v))
        if k == "active":
            v = 1 if v else 0
        sets.append(f"{k} = ?"); vals.append(v)
    if not sets:
        return user_get(uid)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"UPDATE users SET {', '.join(sets)} WHERE id = ?"), (*vals, int(uid)))
    return user_get(uid)


def user_set_password(uid, password):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE users SET pw_hash = ? WHERE id = ?"), (pw_hash(password), int(uid)))


def _tok_hash(token: str) -> str:
    return _hl.sha256((token or "").encode("utf-8")).hexdigest()


def session_create(uid, device_token="", days=30) -> str:
    from datetime import datetime as _dt, timedelta as _td
    token = _secrets.token_urlsafe(32)
    exp = (_dt.now() + _td(days=days)).isoformat(timespec="seconds")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""INSERT INTO user_sessions (token_hash, user_id, device_token, created_at, last_seen, expires_at)
                          VALUES (?, ?, ?, ?, ?, ?)"""),
                    (_tok_hash(token), int(uid), device_token or "", now_iso(), now_iso(), exp))
        cur.execute(_q("UPDATE users SET last_login = ? WHERE id = ?"), (now_iso(), int(uid)))
    return token


def session_user(token: str):
    """(user, session) לאסימון תקף ומשתמש פעיל; אחרת (None, None)."""
    from datetime import datetime as _dt
    if not token:
        return None, None
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM user_sessions WHERE token_hash = ?"), (_tok_hash(token),))
        sess = _row_to_dict(cur.fetchone())
    if not sess or str(sess.get("expires_at") or "") < _dt.now().isoformat(timespec="seconds"):
        return None, None
    if str(sess.get("device_token") or "").startswith("quick:"):
        # כניסה מהירה: לשונית שנסגרה (בלי פעילות שעה) לא חוזרת לחיים ב"שחזר לשונית"
        seen = _dt.fromisoformat(str(sess["last_seen"]))
        if (_dt.now(seen.tzinfo) - seen).total_seconds() > 3600:
            return None, None
    u = user_get(sess["user_id"])
    if not u or not u["active"]:
        return None, None
    return u, sess


def session_touch(token: str, days: int = 30):
    """פעילות = הארכה. ⚠️ 12/11/2026: התוקף היה קבוע 30 יום מהכניסה — אסי נזרק החוצה בדיוק חודש
    אחרי הכניסה למרות שימוש יומי. עכשיו כל שימוש (לכל היותר פעם ב-5 דק') מזיז את התפוגה 30 יום קדימה."""
    from datetime import datetime as _dt, timedelta as _td
    exp = (_dt.now() + _td(days=days)).isoformat(timespec="seconds")
    with _conn() as c:
        cur = c.cursor()
        # כניסה מהירה (quick:) לא מתארכת — נגמרת בשעה שנקבעה באישור
        cur.execute(_q("""UPDATE user_sessions SET last_seen = ?,
                          expires_at = CASE WHEN substr(device_token, 1, 6) = 'quick:' THEN expires_at ELSE ? END
                          WHERE token_hash = ?"""),
                    (now_iso(), exp, _tok_hash(token)))


def session_delete(token: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM user_sessions WHERE token_hash = ?"), (_tok_hash(token),))


def session_delete_hash(token_hash: str) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM user_sessions WHERE token_hash = ?"), (str(token_hash),))
        return cur.rowcount or 0


def sessions_delete_for_user(uid) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM user_sessions WHERE user_id = ?"), (int(uid),))
        return cur.rowcount or 0


def users_last_seen() -> dict:
    """user_id → epoch של הפעילות האחרונה (last_seen של הסשן; מתעדכן כל ~5 דק') — ל"נמסר"."""
    from datetime import datetime
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT user_id, MAX(last_seen) AS ls FROM user_sessions GROUP BY user_id"))
        out = {}
        for r in cur.fetchall():
            try:
                out[int(r["user_id"])] = datetime.fromisoformat(str(r["ls"])).timestamp()
            except Exception:  # noqa: BLE001
                pass
        return out


def sessions_for_user(uid) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT device_token, created_at, last_seen, expires_at FROM user_sessions
                          WHERE user_id = ? ORDER BY last_seen DESC"""), (int(uid),))
        return [dict(r) for r in cur.fetchall()]


# ── 💬 צ'אט צוות (13/10/2026) ──
def _chat_row(r) -> dict:
    d = dict(r)
    for k in ("mentions", "likes"):
        try:
            d[k] = [int(x) for x in json.loads(d.get(k) or "[]")]
        except Exception:  # noqa: BLE001
            d[k] = []
    return d


def chat_add(user_id, user_name, text, mentions=None, attach_key="", attach_name="",
             attach_mime="", attach_size=0, wa_phone="", reply_to=None, topic_id=0, system=0) -> dict:
    import time as _t
    now = int(_t.time())
    args = (int(user_id), user_name or "", text or "", json.dumps([int(x) for x in (mentions or [])]),
            attach_key or "", attach_name or "", attach_mime or "", int(attach_size or 0),
            wa_phone or "", int(reply_to) if reply_to else None, now, now_iso(),
            int(topic_id or 0), int(system or 0))
    sql = """INSERT INTO team_chat (user_id, user_name, text, mentions, attach_key, attach_name,
                                    attach_mime, attach_size, wa_phone, reply_to, ts, created_at,
                                    topic_id, system)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(sql + " RETURNING id"), args)
            mid = int(cur.fetchone()["id"])
        else:
            cur.execute(_q(sql), args)
            mid = int(cur.lastrowid)
        if topic_id:
            cur.execute(_q("UPDATE team_topic SET last_ts = ? WHERE id = ?"), (now, int(topic_id)))
    return chat_get(mid)


def chat_get(mid):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM team_chat WHERE id = ?"), (int(mid),))
        r = cur.fetchone()
        return _chat_row(r) if r else None


def chat_list(after_id=0, before_id=0, limit=60, topic_id=0) -> list:
    """הודעות של נושא (0=כללי). after_id>0 → חדשות מאז (סקר חי); אחרת האחרונות, ישן→חדש."""
    t = int(topic_id or 0)
    with _conn() as c:
        cur = c.cursor()
        if after_id:
            cur.execute(_q("SELECT * FROM team_chat WHERE topic_id = ? AND id > ? ORDER BY id ASC LIMIT ?"),
                        (t, int(after_id), int(limit)))
            return [_chat_row(r) for r in cur.fetchall()]
        if before_id:
            cur.execute(_q("SELECT * FROM team_chat WHERE topic_id = ? AND id < ? ORDER BY id DESC LIMIT ?"),
                        (t, int(before_id), int(limit)))
        else:
            cur.execute(_q("SELECT * FROM team_chat WHERE topic_id = ? ORDER BY id DESC LIMIT ?"),
                        (t, int(limit)))
        rows = [_chat_row(r) for r in cur.fetchall()]
        rows.reverse()
        return rows


def chat_search(q: str, limit: int = 20) -> list:
    """חיפוש טקסט בכל הצ'אט (כל הנושאים, בלי תקרת 300 האחרונות) — לאיתור שרשור ישן."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM team_chat WHERE text LIKE ? ORDER BY id DESC LIMIT ?"),
                    (f"%{q}%", int(limit)))
        return [_chat_row(r) for r in cur.fetchall()]


def bot_user_ensure(username: str, name: str) -> dict:
    """משתמש-סוכן (Claude) בצ'אט: אפשר לתייג אותו, אבל אי אפשר להתחבר בשמו (pw_hash ריק → pw_check=False)."""
    u = user_get_by_username(username)
    if u:
        return u
    with _conn() as c:
        c.cursor().execute(_q("""INSERT INTO users (username, name, pw_hash, role, perms, active, created_at)
                                 VALUES (?, ?, '', 'bot', '[]', 1, ?)"""), (username, name, now_iso()))
    return user_get_by_username(username)


def chat_after_all(after_id: int, limit: int = 300) -> list:
    """הודעות חדשות מכל הנושאים (לתיבת הדואר של Claude)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM team_chat WHERE id > ? ORDER BY id ASC LIMIT ?"), (int(after_id), int(limit)))
        return [_chat_row(r) for r in cur.fetchall()]


def chat_max_id() -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT MAX(id) AS m FROM team_chat"))
        r = cur.fetchone()
        return int((r["m"] if r else 0) or 0)


def chat_thread(root_id: int, limit: int = 60) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM team_chat WHERE id = ? OR reply_to = ? ORDER BY id ASC LIMIT ?"),
                    (int(root_id), int(root_id), int(limit)))
        return [_chat_row(r) for r in cur.fetchall()]


def chat_roots_by_user(user_id: int) -> set:
    """שרשורים שהמשתמש כתב בהם (עדכון ראשי או תגובה)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT DISTINCT COALESCE(reply_to, id) AS r FROM team_chat WHERE user_id = ? AND deleted = 0"),
                    (int(user_id),))
        return {int(x["r"]) for x in cur.fetchall()}


def chat_like_toggle(mid, user_id) -> list:
    m = chat_get(mid)
    if not m or m.get("deleted") or m.get("system"):
        return None
    likes = [x for x in m["likes"] if x != int(user_id)]
    if len(likes) == len(m["likes"]):
        likes.append(int(user_id))
    with _conn() as c:
        c.cursor().execute(_q("UPDATE team_chat SET likes = ? WHERE id = ?"), (json.dumps(likes), int(mid)))
    return likes


def chat_edit(mid, user_id, text) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""UPDATE team_chat SET text = ?, edited_at = ?
                          WHERE id = ? AND user_id = ? AND system = 0 AND deleted = 0"""),
                    (text, now_iso(), int(mid), int(user_id)))
        return cur.rowcount or 0


def chat_reads(topic_id) -> dict:
    """עד איזו הודעה כל משתמש קרא בנושא — ל"נצפה ע״י"."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT user_id, last_id FROM team_chat_read WHERE topic_id = ?"), (int(topic_id or 0),))
        return {int(r["user_id"]): int(r["last_id"] or 0) for r in cur.fetchall()}


def topic_msg_counts(topic_ids) -> dict:
    ids = [int(x) for x in topic_ids]
    if not ids:
        return {}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT topic_id, COUNT(*) AS n FROM team_chat WHERE system = 0 AND deleted = 0 AND topic_id IN (" +
                       ",".join("?" * len(ids)) + ") GROUP BY topic_id"), tuple(ids))
        return {int(r["topic_id"]): int(r["n"]) for r in cur.fetchall()}


def chat_delete(mid, user_id, agent_too=False) -> int:
    """מחיקה רכה — רק של הודעה שלך (בעלים: גם הודעות סוכנים, user_id=0). נשאר "ההודעה נמחקה" בתיעוד."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("UPDATE team_chat SET deleted = 1 WHERE id = ? AND (user_id = ? OR (? = 1 AND user_id = 0)) AND system = 0"),
                    (int(mid), int(user_id), 1 if agent_too else 0))
        return cur.rowcount or 0


def chat_read_set(user_id, last_id, topic_id=0):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""INSERT INTO team_chat_read (user_id, topic_id, last_id) VALUES (?, ?, ?)
                          ON CONFLICT(user_id, topic_id) DO UPDATE SET last_id = excluded.last_id
                          WHERE excluded.last_id > team_chat_read.last_id"""),
                    (int(user_id), int(topic_id or 0), int(last_id)))


def topics_involving(user_id) -> set:
    """נושאים שהמשתמש מעורב בהם: פתח / אחראי / כתב / תויג. (עובד רואה רק אותם.)"""
    uid = int(user_id)
    out = set()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, created_by, assignees FROM team_topic"))
        for r in cur.fetchall():
            t = _topic_row(r)
            if t["created_by"] == uid or uid in t["assignees"]:
                out.add(int(t["id"]))
        cur.execute(_q("SELECT topic_id, user_id, mentions FROM team_chat WHERE topic_id > 0 AND deleted = 0"))
        for r in cur.fetchall():
            d = _chat_row(r)
            if int(d["user_id"]) == uid or uid in d["mentions"]:
                out.add(int(d["topic_id"]))
    return out


def chat_unread(user_id, visible=None, counted=None) -> dict:
    """הודעות של אחרים שטרם נקראו (30 יום אחרונים), פר-נושא + כמה מתייגות אותי.
    visible = קבוצת נושאים שמותר לו לראות (None = הכל, לבעלים). "כללי" (0) תמיד."""
    import time as _t
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT m.topic_id, m.mentions FROM team_chat m
                          LEFT JOIN team_chat_read r ON r.user_id = ? AND r.topic_id = m.topic_id
                          WHERE m.id > COALESCE(r.last_id, 0) AND m.user_id <> ? AND m.deleted = 0
                            AND m.ts > ?"""),
                    (int(user_id), int(user_id), int(_t.time()) - 30 * 86400))
        rows = [_chat_row(r) for r in cur.fetchall()]
    if visible is not None:
        rows = [r for r in rows if int(r.get("topic_id") or 0) == 0 or int(r["topic_id"]) in visible]
    by_topic: dict = {}
    for r in rows:
        k = str(int(r.get("topic_id") or 0))
        by_topic[k] = by_topic.get(k, 0) + 1
    # המונה הכללי (באדג' "צוות") — רק "כללי" ונושאים שאני מעורב בהם; בעלים רואים הכל ברשימה
    # (by_topic) אבל לא נספרים להם שיחות של אחרים (14/10, אסי).
    if counted is not None:
        rows = [r for r in rows if int(r.get("topic_id") or 0) == 0 or int(r["topic_id"]) in counted]
    # נושא שסומן "טופל" לא נספר בבאדג' — לא דורש כלום (14/10, אסי: "3 בבאדג' ואין כלום פתוח")
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id FROM team_topic WHERE status = 'done'"))
        done = {int(r["id"]) for r in cur.fetchall()}
    if done:
        rows = [r for r in rows if int(r.get("topic_id") or 0) not in done]
    return {"count": len(rows), "mentions": sum(1 for r in rows if int(user_id) in r["mentions"]),
            "by_topic": by_topic}


def _topic_row(r) -> dict:
    d = dict(r)
    try:
        d["assignees"] = [int(x) for x in json.loads(d.get("assignees") or "[]")]
    except Exception:  # noqa: BLE001
        d["assignees"] = []
    return d


def topic_add(title, kind, user_id, user_name, assignees=None, wa_phone="", gd_mid="") -> dict:
    import time as _t
    args = ((title or "")[:200], kind or "question", int(user_id), user_name or "",
            json.dumps([int(x) for x in (assignees or [])]), wa_phone or "", now_iso(), int(_t.time()),
            (gd_mid or "")[:40])
    sql = """INSERT INTO team_topic (title, kind, created_by, created_name, assignees, wa_phone,
                                     created_at, last_ts, gd_mid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"""
    with _conn() as c:
        cur = c.cursor()
        if _USE_PG:
            cur.execute(_q(sql + " RETURNING id"), args)
            tid = int(cur.fetchone()["id"])
        else:
            cur.execute(_q(sql), args)
            tid = int(cur.lastrowid)
    return topic_get(tid)


def topics_for_gd(mid) -> list:
    """נושאי צוות שנפתחו על מוצר בלוח GreenDay — לתצוגה בכרטיס המוצר."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM team_topic WHERE gd_mid = ? ORDER BY last_ts DESC LIMIT 30"), (str(mid),))
        return [_topic_row(r) for r in cur.fetchall()]


def topic_get(tid):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM team_topic WHERE id = ?"), (int(tid),))
        r = cur.fetchone()
        return _topic_row(r) if r else None


def topic_list(status="open", limit=200) -> list:
    with _conn() as c:
        cur = c.cursor()
        if status == "open":   # כל מה שלא טופל (פתוח / בעבודה / ממתין לתשובה)
            cur.execute(_q("SELECT * FROM team_topic WHERE status <> 'done' ORDER BY last_ts DESC LIMIT ?"),
                        (int(limit),))
        elif status == "done":
            cur.execute(_q("SELECT * FROM team_topic WHERE status = 'done' ORDER BY last_ts DESC LIMIT ?"),
                        (int(limit),))
        else:
            cur.execute(_q("SELECT * FROM team_topic ORDER BY last_ts DESC LIMIT ?"), (int(limit),))
        return [_topic_row(r) for r in cur.fetchall()]


def topic_update(tid, status=None, closed_name="", assignees=None, title=None):
    sets, args = [], []
    if status is not None:
        sets += ["status = ?", "closed_name = ?", "closed_at = ?"]
        args += [status, closed_name if status == "done" else "", now_iso() if status == "done" else ""]
    if assignees is not None:
        sets.append("assignees = ?")
        args.append(json.dumps([int(x) for x in assignees]))
    if title is not None:
        sets.append("title = ?")
        args.append(title[:200])
    if not sets:
        return topic_get(tid)
    with _conn() as c:
        c.cursor().execute(_q("UPDATE team_topic SET " + ", ".join(sets) + " WHERE id = ?"),
                           tuple(args) + (int(tid),))
    return topic_get(tid)


def topic_participants(tid) -> set:
    """מי שכתב בנושא או תויג בו — "עוקבים" שמקבלים התראה על כל תגובה."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT user_id, mentions FROM team_chat WHERE topic_id = ? AND deleted = 0"), (int(tid),))
        out = set()
        for r in cur.fetchall():
            d = _chat_row(r)
            out.add(int(d["user_id"]))
            out.update(d["mentions"])
        return out


def topic_last_msgs(topic_ids) -> dict:
    """ההודעה האחרונה בכל נושא — לתצוגה מקדימה ברשימה."""
    ids = [int(x) for x in topic_ids]
    if not ids:
        return {}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT topic_id, user_name, text, attach_name, deleted FROM team_chat WHERE id IN "
                       "(SELECT MAX(id) FROM team_chat WHERE topic_id IN (" + ",".join("?" * len(ids)) +
                       ") GROUP BY topic_id)"), tuple(ids))
        return {int(r["topic_id"]): dict(r) for r in cur.fetchall()}


def wa_push_sub_set_user(endpoint: str, user_id):
    with _conn() as c:
        c.cursor().execute(_q("UPDATE wa_push_subs SET user_id = ? WHERE endpoint = ?"),
                           (int(user_id) if user_id else None, endpoint))


# ══════════════════════════════════════════════════════════════════════════
# הרשמה מוקדמת להשקה (אסי, 14/10/2026)
# הבאנר שולח לוואטסאפ עם הודעה מוכנה; הבוט מזהה לפי keywords, רושם מיד,
# ואז שואל את השאלות של הקמפיין. ראה wa_bot._preorder_* ו-/preorder.
# ══════════════════════════════════════════════════════════════════════════

def _pc_row(r) -> dict:
    d = dict(r)
    for k in ("steps",):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except Exception:  # noqa: BLE001
            d[k] = []
    d["active"] = bool(d.get("active"))
    d["keywords_list"] = [w.strip() for w in (d.get("keywords") or "").split(",") if w.strip()]
    return d


def _ps_row(r) -> dict:
    d = dict(r)
    try:
        d["answers"] = json.loads(d.get("answers") or "{}")
    except Exception:  # noqa: BLE001
        d["answers"] = {}
    return d


def preorder_campaigns_list(active_only=False) -> list:
    with _conn() as c:
        cur = c.cursor()
        q = "SELECT * FROM preorder_campaigns"
        if active_only:
            q += " WHERE active = 1"
        cur.execute(_q(q + " ORDER BY id DESC"))
        return [_pc_row(r) for r in cur.fetchall()]


def preorder_campaign_get(slug: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM preorder_campaigns WHERE slug = ?"), (str(slug),))
        r = cur.fetchone()
        return _pc_row(r) if r else None


def preorder_campaign_save(slug: str, **kw) -> int:
    """יוצר או מעדכן קמפיין לפי slug (idempotent — בטוח לקרוא מ-seed)."""
    cols = ("title", "active", "keywords", "intro", "steps", "outro", "note",
            "inquiry_reply")
    if isinstance(kw.get("steps"), (list, dict)):
        kw["steps"] = json.dumps(kw["steps"], ensure_ascii=False)
    if "active" in kw:
        kw["active"] = 1 if kw["active"] else 0
    cur_row = preorder_campaign_get(slug)
    with _conn() as c:
        cur = c.cursor()
        if cur_row:
            sets = {k: kw[k] for k in cols if k in kw}
            if sets:
                cur.execute(_q("UPDATE preorder_campaigns SET %s WHERE slug = ?"
                               % ", ".join("%s = ?" % k for k in sets)),
                            list(sets.values()) + [str(slug)])
            return int(cur_row["id"])
        vals = [kw.get(k) for k in cols]
        q = ("INSERT INTO preorder_campaigns (created_at, slug, %s) VALUES (%s)"
             % (", ".join(cols), ", ".join(["?"] * (len(cols) + 2))))
        if _USE_PG:
            cur.execute(_q(q + " RETURNING id"), [now_iso(), str(slug)] + vals)
            return int(cur.fetchone()["id"])
        cur.execute(_q(q), [now_iso(), str(slug)] + vals)
        return int(cur.lastrowid)


def preorder_signup_get(campaign: str, phone: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM preorder_signups WHERE campaign = ? AND phone = ?"),
                    (str(campaign), str(phone)))
        r = cur.fetchone()
        return _ps_row(r) if r else None


def preorder_signup_upsert(campaign: str, phone: str, name: str = "", answers: dict = None,
                           summary: str = "", source: str = "bot", note: str = "") -> int:
    """רישום/עדכון נרשם. **לא** דורס תשובות קיימות בריק — לקוח שחוזר ומשנה צבע
    מעדכן רק את מה ששלח, וסטטוס 'ordered' לא חוזר ל-new."""
    row = preorder_signup_get(campaign, phone)
    merged = dict((row or {}).get("answers") or {})
    merged.update({k: v for k, v in (answers or {}).items() if v not in (None, "")})
    with _conn() as c:
        cur = c.cursor()
        if row:
            cur.execute(_q("UPDATE preorder_signups SET updated_at = ?, name = ?, "
                           "answers = ?, summary = ?, note = ? WHERE id = ?"),
                        (now_iso(), name or row.get("name") or "",
                         json.dumps(merged, ensure_ascii=False),
                         summary or row.get("summary") or "",
                         note or row.get("note") or "", int(row["id"])))
            return int(row["id"])
        q = ("INSERT INTO preorder_signups (created_at, updated_at, campaign, phone, name, "
             "answers, summary, status, source, note) VALUES (?,?,?,?,?,?,?,?,?,?)")
        args = (now_iso(), now_iso(), str(campaign), str(phone), name or "",
                json.dumps(merged, ensure_ascii=False), summary or "", "new", source, note or "")
        if _USE_PG:
            cur.execute(_q(q + " RETURNING id"), args)
            return int(cur.fetchone()["id"])
        cur.execute(_q(q), args)
        return int(cur.lastrowid)


def preorder_signups_list(campaign="", status="", q="", limit=500) -> list:
    where, args = [], []
    if campaign:
        where.append("campaign = ?"); args.append(str(campaign))
    if status:
        where.append("status = ?"); args.append(str(status))
    if q:
        where.append("(phone LIKE ? OR name LIKE ? OR summary LIKE ?)")
        args += [f"%{q}%"] * 3
    sql = "SELECT * FROM preorder_signups"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(sql), args)
        return [_ps_row(r) for r in cur.fetchall()]


def preorder_signup_set(sid: int, **kw) -> None:
    kw = {k: v for k, v in kw.items()
          if k in ("status", "note", "name", "summary", "contacted_at", "contacted_by")}
    if not kw:
        return
    kw["updated_at"] = now_iso()
    with _conn() as c:
        c.cursor().execute(_q("UPDATE preorder_signups SET %s WHERE id = ?"
                              % ", ".join("%s = ?" % k for k in kw)),
                           list(kw.values()) + [int(sid)])


def preorder_signup_delete(sid: int) -> bool:
    """מחיקת נרשם — לשורות בדיקה/ספאם. ⚠️ בלתי הפיכה; אין כאן soft-delete
    בכוונה, כדי שספירת ההקצאה תישאר המספר האמיתי בלי סינונים נסתרים."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM preorder_signups WHERE id = ?"), (int(sid),))
        return (cur.rowcount or 0) > 0


def preorder_stats(campaign: str) -> dict:
    """פילוח לרשימת ההקצאה: כמה לכל סטטוס, וכמה לכל ערך בכל שאלה."""
    rows = preorder_signups_list(campaign=campaign, limit=10000)
    camp = preorder_campaign_get(campaign) or {}
    labels = {}
    for st in camp.get("steps") or []:
        if not st.get("opts"):      # שאלת טקסט חופשי (שם) — לא קטגוריה לפילוח
            continue
        labels[st.get("id")] = {str(o[0]): (o[1] if len(o) > 1 else o[0])
                                for o in st["opts"]}
    by_status, by_step = {}, {}
    for r in rows:
        by_status[r.get("status") or "new"] = by_status.get(r.get("status") or "new", 0) + 1
        for k, v in (r.get("answers") or {}).items():
            if k not in labels:
                continue
            lab = labels[k].get(str(v), str(v))
            by_step.setdefault(k, {})
            by_step[k][lab] = by_step[k].get(lab, 0) + 1
    return {"total": len(rows), "by_status": by_status, "by_step": by_step,
            "answered": sum(1 for r in rows if len(r.get("answers") or {})
                            >= len(camp.get("steps") or []) and camp.get("steps"))}


# ── GreenDay · לוח מוצרים (15/10/2026) ──
_GD_COLS = ("name", "grp", "status", "price", "pos_sku", "colors", "storages", "notes", "image_link",
            "wc_id", "list_type", "mdate")


def gd_monday_versions() -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT monday_id, monday_updated FROM gd_product WHERE deleted = 0"))
        return {r["monday_id"]: r["monday_updated"] for r in cur.fetchall()}


def gd_product_upsert(p: dict):
    vals = [p.get(k) for k in _GD_COLS]
    vals[_GD_COLS.index("storages")] = json.dumps(p.get("storages") or [], ensure_ascii=False)
    sets = ", ".join(f"{k} = excluded.{k}" for k in _GD_COLS)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"""INSERT INTO gd_product (monday_id, {", ".join(_GD_COLS)}, monday_created, monday_updated,
                                                  synced_at, deleted)
                          VALUES (?, {", ".join("?" * len(_GD_COLS))}, ?, ?, ?, 0)
                          ON CONFLICT(monday_id) DO UPDATE SET {sets}, monday_updated = excluded.monday_updated,
                              synced_at = excluded.synced_at, deleted = 0"""),
                    tuple([p["monday_id"]] + vals + [p.get("created_at") or "", p.get("monday_updated") or "", now_iso()]))
        cur.execute(_q("DELETE FROM gd_product_sub WHERE product_mid = ?"), (p["monday_id"],))
        for i, sb in enumerate(p.get("subs") or []):
            cur.execute(_q("""INSERT INTO gd_product_sub (monday_id, product_mid, pos, name, notes, colors, price,
                                                          warranty, link, status)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                              ON CONFLICT(monday_id) DO UPDATE SET product_mid = excluded.product_mid,
                                  pos = excluded.pos, name = excluded.name, notes = excluded.notes,
                                  colors = excluded.colors, price = excluded.price, warranty = excluded.warranty,
                                  link = excluded.link, status = excluded.status"""),
                        (sb["monday_id"], p["monday_id"], i, sb.get("name") or "", sb.get("notes") or "",
                         sb.get("colors") or "", sb.get("price") or "", sb.get("warranty") or "",
                         sb.get("link") or "", sb.get("status") or ""))


def gd_updates_replace(product_mid: str, ups: list):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("DELETE FROM gd_product_update WHERE product_mid = ?"), (str(product_mid),))
        for u in ups:
            cur.execute(_q("""INSERT INTO gd_product_update (monday_id, product_mid, author, body, created_at, assets, replies)
                              VALUES (?, ?, ?, ?, ?, ?, ?)
                              ON CONFLICT(monday_id) DO UPDATE SET product_mid = excluded.product_mid,
                                  author = excluded.author, body = excluded.body, created_at = excluded.created_at,
                                  assets = excluded.assets, replies = excluded.replies"""),
                        (u["monday_id"], str(product_mid), u.get("author") or "", u.get("body") or "",
                         u.get("created_at") or "", json.dumps(u.get("assets") or [], ensure_ascii=False),
                         json.dumps(u.get("replies") or [], ensure_ascii=False)))


def gd_mark_deleted(seen_ids) -> int:
    """פריט שנמחק/הועבר מהלוח במאנדיי — מסומן כמחוק (לא נמחק מה-DB)."""
    seen = {str(x) for x in seen_ids}
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT monday_id FROM gd_product WHERE deleted = 0"))
        gone = [r["monday_id"] for r in cur.fetchall() if r["monday_id"] not in seen]
        for mid in gone:
            cur.execute(_q("UPDATE gd_product SET deleted = 1 WHERE monday_id = ?"), (mid,))
        return len(gone)


def gd_active_ids(groups) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT monday_id, grp FROM gd_product WHERE deleted = 0"))
        return [r["monday_id"] for r in cur.fetchall() if r["grp"] in set(groups)]


def gd_mark_deleted_ids(ids):
    with _conn() as c:
        cur = c.cursor()
        for mid in ids:
            cur.execute(_q("UPDATE gd_product SET deleted = 1 WHERE monday_id = ?"), (str(mid),))


def _gd_row(r) -> dict:
    d = dict(r)
    try:
        d["storages"] = json.loads(d.get("storages") or "[]")
    except Exception:  # noqa: BLE001
        d["storages"] = []
    return d


def gd_instruction_examples(authors, must="קטגורי", limit=400) -> list:
    """הוראות העלאה שכתבו בעבר (אודי) — לדוגמאות סגנון לפאבל. [{name, body, price}]"""
    ph = ",".join("?" * len(authors))
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q(f"""SELECT p.name, p.price, u.body FROM gd_product_update u JOIN gd_product p ON p.monday_id = u.product_mid
                           WHERE u.author IN ({ph}) AND u.body LIKE ? ORDER BY u.created_at DESC LIMIT ?"""),
                    (*authors, f"%{must}%", int(limit)))
        return [dict(r) for r in cur.fetchall()]


def gd_products_list() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT p.*, (SELECT COUNT(*) FROM gd_product_update u WHERE u.product_mid = p.monday_id) AS n_updates,
                                 (SELECT COUNT(*) FROM gd_product_sub s WHERE s.product_mid = p.monday_id) AS n_subs
                          FROM gd_product p WHERE p.deleted = 0 ORDER BY p.monday_created DESC"""))
        return [_gd_row(r) for r in cur.fetchall()]


def gd_product_get(monday_id: str):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM gd_product WHERE monday_id = ? AND deleted = 0"), (str(monday_id),))
        r = cur.fetchone()
        if not r:
            return None
        p = _gd_row(r)
        cur.execute(_q("SELECT * FROM gd_product_sub WHERE product_mid = ? ORDER BY pos"), (str(monday_id),))
        p["subs"] = [dict(x) for x in cur.fetchall()]
        cur.execute(_q("SELECT * FROM gd_product_update WHERE product_mid = ? ORDER BY created_at DESC"), (str(monday_id),))
        ups = []
        for x in cur.fetchall():
            u = dict(x)
            for k in ("assets", "replies"):
                try:
                    u[k] = json.loads(u.get(k) or "[]")
                except Exception:  # noqa: BLE001
                    u[k] = []
            ups.append(u)
        p["updates"] = ups
        return p


# ── GreenDay כמקור (מצב primary, 15/10/2026) — כתיבה מקומית בלי Monday ──
def gd_set_field(mid, field, value):
    if field not in _GD_COLS:
        raise ValueError("שדה לא מוכר")
    if field == "storages":
        value = json.dumps(list(value or []), ensure_ascii=False)
    elif field == "list_type" and isinstance(value, list):
        value = value[0] if value else ""
    elif field == "price":
        value = None if value in (None, "") else float(value)
    with _conn() as c:
        c.cursor().execute(_q(f"UPDATE gd_product SET {field} = ?, monday_updated = ? WHERE monday_id = ?"),
                           (value, now_iso(), str(mid)))


def gd_create_local(name, grp, values) -> str:
    import uuid
    mid = "gd" + uuid.uuid4().hex[:10]
    p = {"monday_id": mid, "name": name, "grp": grp, "created_at": now_iso(), "monday_updated": now_iso(), "subs": []}
    for k in _GD_COLS:
        if k in (values or {}) and k not in ("name", "grp"):
            p[k] = values[k]
    if isinstance(p.get("list_type"), list):
        p["list_type"] = (p["list_type"] or [""])[0]
    if p.get("price") in ("",):
        p["price"] = None
    gd_product_upsert(p)
    return mid


def gd_update_add(product_mid, author, body) -> str:
    import uuid
    uid = "gdu" + uuid.uuid4().hex[:10]
    with _conn() as c:
        c.cursor().execute(_q("""INSERT INTO gd_product_update (monday_id, product_mid, author, body, created_at, assets, replies)
                                 VALUES (?, ?, ?, ?, ?, '[]', '[]')"""),
                           (uid, str(product_mid), author or "", body or "", datetime.now(timezone.utc).isoformat()))
        c.cursor().execute(_q("UPDATE gd_product SET monday_updated = ? WHERE monday_id = ?"), (now_iso(), str(product_mid)))
    return uid


def gd_reminder_add(product_mid, due_date, text, by) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""INSERT INTO gd_reminder (product_mid, due_date, text, created_by, created_at)
                          VALUES (?, ?, ?, ?, ?)"""), (str(product_mid), due_date, text or "", by or "", now_iso()))
        cur.execute(_q("SELECT MAX(id) AS id FROM gd_reminder WHERE product_mid = ?"), (str(product_mid),))
        return int(cur.fetchone()["id"])


def gd_reminders_for(product_mid) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM gd_reminder WHERE product_mid = ? ORDER BY (done_at IS NOT NULL), due_date"),
                    (str(product_mid),))
        return [dict(r) for r in cur.fetchall()]


def gd_reminders_open() -> list:
    """תזכורות פתוחות (לא בוצעו) של מוצרים קיימים, עם שם המוצר — לפס ולעמודה בלוח."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT r.*, p.name AS product_name, p.grp AS grp FROM gd_reminder r
                          JOIN gd_product p ON p.monday_id = r.product_mid AND p.deleted = 0
                          WHERE r.done_at IS NULL ORDER BY r.due_date"""))
        return [dict(r) for r in cur.fetchall()]


def gd_reminder_get(rid):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM gd_reminder WHERE id = ?"), (int(rid),))
        r = cur.fetchone()
        return dict(r) if r else None


def gd_reminder_done(rid, by, undo=False):
    with _conn() as c:
        if undo:
            c.cursor().execute(_q("UPDATE gd_reminder SET done_at = NULL, done_by = NULL WHERE id = ?"), (int(rid),))
        else:
            c.cursor().execute(_q("UPDATE gd_reminder SET done_at = ?, done_by = ? WHERE id = ?"),
                               (now_iso(), by or "", int(rid)))


def gd_reminder_delete(rid):
    with _conn() as c:
        c.cursor().execute(_q("DELETE FROM gd_reminder WHERE id = ?"), (int(rid),))


def gd_reminder_set(rid, due_date, text):
    """עריכה/דחייה — תאריך חדש מאפס את סימון "נשלחה התראה" כדי שתצא שוב ביום החדש."""
    with _conn() as c:
        c.cursor().execute(_q("UPDATE gd_reminder SET due_date = ?, text = ?, notified_at = NULL WHERE id = ?"),
                           (due_date, text or "", int(rid)))


def gd_reminders_due(today: str) -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT r.*, p.name AS product_name FROM gd_reminder r
                          JOIN gd_product p ON p.monday_id = r.product_mid AND p.deleted = 0
                          WHERE r.done_at IS NULL AND r.notified_at IS NULL AND r.due_date <= ?"""), (today,))
        return [dict(r) for r in cur.fetchall()]


def gd_reminder_notified(rid):
    with _conn() as c:
        c.cursor().execute(_q("UPDATE gd_reminder SET notified_at = ? WHERE id = ?"), (now_iso(), int(rid)))


_SI_COLS = {"status", "extracted", "result", "error", "attempts", "checked_at", "notified"}


def si_add(topic_id, attach_key, mime, user_id, user_name) -> int:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""INSERT INTO supplier_invoice (topic_id, attach_key, mime, uploaded_by, uploaded_name, created_at)
                          VALUES (?, ?, ?, ?, ?, ?)"""), (int(topic_id), attach_key, mime or "", int(user_id), user_name or "", now_iso()))
        cur.execute(_q("SELECT MAX(id) AS id FROM supplier_invoice WHERE topic_id = ?"), (int(topic_id),))
        return int(cur.fetchone()["id"])


def _si_row(r):
    d = dict(r)
    for k in ("extracted", "result"):
        try:
            d[k] = json.loads(d.get(k) or "null")
        except Exception:  # noqa: BLE001
            d[k] = None
    return d


def si_get(sid):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM supplier_invoice WHERE id = ?"), (int(sid),))
        r = cur.fetchone()
        return _si_row(r) if r else None


def si_for_topic(topic_id):
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM supplier_invoice WHERE topic_id = ? ORDER BY id DESC LIMIT 1"), (int(topic_id),))
        r = cur.fetchone()
        return _si_row(r) if r else None


def si_set(sid, **kw):
    kw = {k: (json.dumps(v, ensure_ascii=False) if k in ("extracted", "result") and v is not None else v)
          for k, v in kw.items() if k in _SI_COLS}
    if not kw:
        return
    with _conn() as c:
        c.cursor().execute(_q("UPDATE supplier_invoice SET " + ", ".join(f"{k} = ?" for k in kw) + " WHERE id = ?"),
                           (*kw.values(), int(sid)))


def si_list(limit=2000) -> list:
    """מודול חשבוניות ספק: כל הסריקות + כותרת הנושא, מהחדש לישן (הסינון בצד השרת ב-main)."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT s.*, t.title AS topic_title, t.status AS topic_status FROM supplier_invoice s
                          LEFT JOIN team_topic t ON t.id = s.topic_id ORDER BY s.id DESC LIMIT ?"""), (int(limit),))
        return [_si_row(r) for r in cur.fetchall()]


def topic_delete(tid) -> list:
    """מחיקת נושא מלא (הודעות, קריאות, חשבונית ספק). מחזיר את מפתחות הקבצים כדי למחוק גם אותם."""
    tid = int(tid)
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT attach_key FROM team_chat WHERE topic_id = ? AND attach_key IS NOT NULL AND attach_key <> ''"), (tid,))
        keys = [r["attach_key"] for r in cur.fetchall()]
        cur.execute(_q("SELECT attach_key FROM supplier_invoice WHERE topic_id = ?"), (tid,))
        keys += [r["attach_key"] for r in cur.fetchall() if r["attach_key"]]
        for sql in ("DELETE FROM team_chat WHERE topic_id = ?", "DELETE FROM team_chat_read WHERE topic_id = ?",
                    "DELETE FROM supplier_invoice WHERE topic_id = ?", "DELETE FROM team_topic WHERE id = ?"):
            cur.execute(_q(sql), (tid,))
    return sorted(set(keys))


def si_set_attach(sid, key, mime):
    with _conn() as c:
        c.cursor().execute(_q("UPDATE supplier_invoice SET attach_key = ?, mime = ? WHERE id = ?"), (key, mime, int(sid)))


def si_waiting() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM supplier_invoice WHERE status IN ('waiting_stock', 'pending', 'reading', 'searching')"))
        return [_si_row(r) for r in cur.fetchall()]


def gd_update_edit(uid, body):
    with _conn() as c:
        c.cursor().execute(_q("UPDATE gd_product_update SET body = ? WHERE monday_id = ?"), (body or "", str(uid)))


# ──────────────────────────────────────────────────────────────
# 📦 GreenDay · סנכרון מלאי ספקים (19/10/2026) — הלוגיקה ב-supplier_stock.py
# ──────────────────────────────────────────────────────────────
import json as _json_ss


def _ss_insert(cur, sql: str, args) -> int:
    """INSERT שמחזיר id בשני המנועים (PG: RETURNING, SQLite: lastrowid)."""
    if _USE_PG:
        cur.execute(_q(sql + " RETURNING id"), args)
        row = cur.fetchone()
        return int(row["id"] if row else 0)
    cur.execute(_q(sql), args)
    return int(cur.lastrowid or 0)


def _ss_sup_row(r) -> dict:
    d = dict(r)
    try:
        d["config"] = _json_ss.loads(d.get("config") or "{}")
    except Exception:  # noqa: BLE001
        d["config"] = {}
    return d


def ss_suppliers() -> list:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM ss_supplier WHERE active = 1 ORDER BY id"))
        return [_ss_sup_row(r) for r in cur.fetchall()]


def ss_supplier_get(sid) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM ss_supplier WHERE id = ?"), (int(sid),))
        r = cur.fetchone()
        return _ss_sup_row(r) if r else None


def ss_supplier_by_key(skey) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM ss_supplier WHERE skey = ?"), (str(skey),))
        r = cur.fetchone()
        return _ss_sup_row(r) if r else None


def ss_supplier_save(name, config: dict, sid=None, skey=None) -> int:
    cj = _json_ss.dumps(config or {}, ensure_ascii=False)
    with _conn() as c:
        cur = c.cursor()
        if sid:
            cur.execute(_q("UPDATE ss_supplier SET name = ?, config = ?, updated_at = ? WHERE id = ?"),
                        (name, cj, now_iso(), int(sid)))
            return int(sid)
        import uuid
        return _ss_insert(cur, "INSERT INTO ss_supplier (skey, name, config, active, created_at, updated_at) "
                               "VALUES (?, ?, ?, 1, ?, ?)",
                          (skey or ("sup-" + uuid.uuid4().hex[:8]), name, cj, now_iso(), now_iso()))


def ss_map_all(sid) -> dict:
    """{barcode: row} לכל המיפויים של הספק."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM ss_map WHERE supplier_id = ?"), (int(sid),))
        return {r["barcode"]: dict(r) for r in cur.fetchall()}


def ss_map_upsert(sid, barcode, **f):
    """יצירה/עדכון שורת מיפוי. f = עמודות לעדכון (רק מה שנשלח)."""
    allowed = ("model", "description", "wc_product_id", "wc_variation_id", "label", "confirmed", "ignored",
               "source", "note", "confirmed_by", "confirmed_at", "first_seen_report")
    f = {k: v for k, v in f.items() if k in allowed}
    f["updated_at"] = now_iso()
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT 1 FROM ss_map WHERE supplier_id = ? AND barcode = ?"), (int(sid), str(barcode)))
        if cur.fetchone():
            sets = ", ".join(f"{k} = ?" for k in f)
            cur.execute(_q(f"UPDATE ss_map SET {sets} WHERE supplier_id = ? AND barcode = ?"),
                        (*f.values(), int(sid), str(barcode)))
        else:
            cols = ["supplier_id", "barcode", *f.keys()]
            cur.execute(_q(f"INSERT INTO ss_map ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"),
                        (int(sid), str(barcode), *f.values()))


def ss_report_add(sid, file_name, by, rows: list) -> int:
    with _conn() as c:
        cur = c.cursor()
        return _ss_insert(cur, "INSERT INTO ss_report (supplier_id, file_name, uploaded_by, uploaded_at, n_rows, rows) "
                               "VALUES (?, ?, ?, ?, ?, ?)",
                          (int(sid), file_name or "", by or "", now_iso(), len(rows),
                           _json_ss.dumps(rows, ensure_ascii=False)))


def _ss_report_row(r) -> dict:
    d = dict(r)
    try:
        d["rows"] = _json_ss.loads(d.get("rows") or "[]")
    except Exception:  # noqa: BLE001
        d["rows"] = []
    return d


def ss_report_get(rid) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM ss_report WHERE id = ?"), (int(rid),))
        r = cur.fetchone()
        return _ss_report_row(r) if r else None


def ss_report_prev(sid, rid) -> dict:
    """הדוח הקודם של אותו ספק — עדיפות לדוח שסונכרן בפועל, אחרת כל דוח קודם."""
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("""SELECT r.* FROM ss_report r WHERE r.supplier_id = ? AND r.id < ?
                          AND EXISTS (SELECT 1 FROM ss_run u WHERE u.report_id = r.id AND u.status = 'done')
                          ORDER BY r.id DESC LIMIT 1"""), (int(sid), int(rid)))
        r = cur.fetchone()
        if not r:
            cur.execute(_q("SELECT * FROM ss_report WHERE supplier_id = ? AND id < ? ORDER BY id DESC LIMIT 1"),
                        (int(sid), int(rid)))
            r = cur.fetchone()
        return _ss_report_row(r) if r else None


def ss_report_last(sid) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id, supplier_id, file_name, uploaded_by, uploaded_at, n_rows FROM ss_report "
                       "WHERE supplier_id = ? ORDER BY id DESC LIMIT 1"), (int(sid),))
        r = cur.fetchone()
        return dict(r) if r else None


def ss_run_add(sid, rid, file_name, by) -> int:
    with _conn() as c:
        cur = c.cursor()
        return _ss_insert(cur, "INSERT INTO ss_run (supplier_id, report_id, file_name, started_by, started_at, status, "
                               "phase, total, done) VALUES (?, ?, ?, ?, ?, 'running', ?, 0, 0)",
                          (int(sid), int(rid), file_name or "", by or "", now_iso(), "מתחיל…"))


def ss_run_update(run_id, **f):
    """עדכון התקדמות/סיום. summary/diff/results — dict/list ⇒ JSON."""
    allowed = ("status", "phase", "total", "done", "summary", "diff", "results", "error", "finished_at")
    f = {k: (_json_ss.dumps(v, ensure_ascii=False) if k in ("summary", "diff", "results") and v is not None else v)
         for k, v in f.items() if k in allowed}
    if not f:
        return
    with _conn() as c:
        sets = ", ".join(f"{k} = ?" for k in f)
        c.cursor().execute(_q(f"UPDATE ss_run SET {sets} WHERE id = ?"), (*f.values(), int(run_id)))


def _ss_run_row(r, full=True) -> dict:
    d = dict(r)
    for k in ("summary", "diff", "results"):
        if not full and k == "results":
            d.pop(k, None)
            continue
        try:
            d[k] = _json_ss.loads(d.get(k)) if d.get(k) else None
        except Exception:  # noqa: BLE001
            d[k] = None
    return d


def ss_run_get(run_id) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT * FROM ss_run WHERE id = ?"), (int(run_id),))
        r = cur.fetchone()
        return _ss_run_row(r) if r else None


def ss_runs(sid=None, limit=20) -> list:
    """היסטוריית ריצות (בלי results המלאים — כבדים)."""
    with _conn() as c:
        cur = c.cursor()
        if sid:
            cur.execute(_q("SELECT * FROM ss_run WHERE supplier_id = ? ORDER BY id DESC LIMIT ?"), (int(sid), int(limit)))
        else:
            cur.execute(_q("SELECT * FROM ss_run ORDER BY id DESC LIMIT ?"), (int(limit),))
        return [_ss_run_row(r, full=False) for r in cur.fetchall()]


def ss_run_active(sid) -> dict:
    with _conn() as c:
        cur = c.cursor()
        cur.execute(_q("SELECT id FROM ss_run WHERE supplier_id = ? AND status = 'running' ORDER BY id DESC LIMIT 1"),
                    (int(sid),))
        r = cur.fetchone()
        return dict(r) if r else None
