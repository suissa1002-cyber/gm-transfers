"""
🧾 צ'קים — מאגר עצמאי ב-GreenOS (31/12/2026), במקום לוח "צ׳קים" ב-Monday.

מתג אחד קובע מי מקור האמת (app_settings.checks_mode):
  monday  — ברירת המחדל. המסך קורא וכותב ל-Monday כמו תמיד; ברקע נשמר אצלנו עותק.
  greenos — המאגר שלנו הוא המקור. כל שינוי נכתב גם ל-Monday כל עוד checks_mirror=on.

העתקה (checks_import): off | items (נתונים בלבד) | full (נתונים + צילומים). רצה ב-worker.
צילום מוקטן נשמר ב-DB; המקור המלא ב-Cloudflare R2 (פרטי), יחד עם עותק יומי של הנתונים.
שום דבר לא נמחק: "בוטל" הוא מצב, וכל שינוי נרשם ב-ck_log.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
import uuid
from zoneinfo import ZoneInfo

import requests

import db

logger = logging.getLogger("transfers.checks")

BOARD_ID = 1689501530
G_ACTIVE, G_PASSED, G_CANCELLED = "topics", "group_title", "group_mkzhynwd"
GROUP_TITLES = {G_ACTIVE: "צ׳קים לפני פרעון", G_PASSED: "צ׳קים לאחר תאריך פרעון", G_CANCELLED: "צ׳קים שבוטלו"}
C_SUP, C_SUP_OLD, C_AMT, C_DUE, C_ENTRY, C_FILE, C_NOTE, C_BANK = (
    "dropdown_mm0gxfbd", "status", "numbers__1", "date__1", "date4", "files__1", "text7__1", "dropdown__1")
_IL = ZoneInfo("Asia/Jerusalem")
_FIELDS = ("number", "supplier", "bank", "amount", "due_date", "entry_date", "notes", "grp")
_DB_IMG_PX = 1800

_BLOB = "BYTEA" if db._USE_PG else "BLOB"
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS ck_check (
        id TEXT PRIMARY KEY,          -- מזהה Monday לצ'קים שהועתקו, 'gc…' לצ'קים שנוצרו אצלנו
        monday_id TEXT, client_id TEXT UNIQUE,
        number TEXT, supplier TEXT, bank TEXT, amount NUMERIC, due_date TEXT, entry_date TEXT,
        notes TEXT, grp TEXT, raw TEXT, missing_in_monday INTEGER NOT NULL DEFAULT 0,
        mirror TEXT NOT NULL DEFAULT '',   -- '' = מסונכרן · 'pending' = ממתין לכתיבה ל-Monday
        mirror_err TEXT, created_at TEXT, created_by TEXT, updated_at TEXT, updated_by TEXT)""",
    f"""CREATE TABLE IF NOT EXISTS ck_image (
        id TEXT PRIMARY KEY,          -- asset id של Monday, או 'g…' לצילום שהועלה אצלנו
        check_id TEXT NOT NULL, pos INTEGER NOT NULL DEFAULT 0, name TEXT, mime TEXT,
        data {_BLOB}, orig {_BLOB},   -- orig נשמר רק עד שהמקור עלה ל-R2
        orig_size BIGINT, orig_sha TEXT, r2_key TEXT, err TEXT, active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_ck_image_check ON ck_image(check_id)",
    """CREATE TABLE IF NOT EXISTS ck_log (
        id TEXT PRIMARY KEY, check_id TEXT, at TEXT, by_name TEXT, action TEXT, detail TEXT)""",
]
_ready = False


def ensure():
    global _ready
    if _ready:
        return
    with db._conn() as c:
        cur = c.cursor()
        for s in SCHEMA:
            cur.execute(s)
    _ready = True


def mode() -> str:
    return "greenos" if (db.setting_get("checks_mode") or "") == "greenos" else "monday"


def mirror_on() -> bool:
    return mode() == "greenos" and (db.setting_get("checks_mirror") or "on") == "on"


def import_level() -> str:
    v = db.setting_get("checks_import") or "off"
    return v if v in ("items", "full") else "off"


def today_il() -> str:
    return dt.datetime.now(_IL).date().isoformat()


def _rows(sql, args=()):
    ensure()
    with db._conn() as c:
        cur = c.cursor()
        cur.execute(db._q(sql), tuple(args))
        return [dict(r) for r in cur.fetchall()]


def _amt(v) -> float:
    return round(float(v or 0), 2)


# ───────────────────────── Monday ─────────────────────────
class MondayLimit(RuntimeError):
    pass


def gql(query: str, variables=None, timeout=60) -> dict:
    tok = os.getenv("MONDAY_API_TOKEN", "").strip()
    if not tok:
        raise RuntimeError("MONDAY_API_TOKEN לא מוגדר")
    r = requests.post("https://api.monday.com/v2", json={"query": query, "variables": variables or {}},
                      headers={"Authorization": tok, "API-Version": "2024-10"}, timeout=timeout)
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        raise RuntimeError(f"Monday החזיר תשובה לא תקינה ({r.status_code})")
    if j.get("errors") or j.get("error_message") or not isinstance(j.get("data"), dict):
        if "DAILY_LIMIT" in str(j):
            sec = re.search(r"'retry_in_seconds': (\d+)", str(j))
            t = (dt.datetime.now(_IL) + dt.timedelta(seconds=int(sec[1]))).strftime("%H:%M") if sec else "חצות"
            raise MondayLimit(f"Monday הגיע למכסה היומית. שמירה תתאפשר שוב בסביבות {t}")
        raise RuntimeError(str(j.get("errors") or j.get("error_message") or j)[:300])
    return j["data"]


_ITEM = ('id name created_at group { id } column_values(ids: ["%s"]) { id text }' %
         '","'.join((C_SUP, C_SUP_OLD, C_AMT, C_DUE, C_ENTRY, C_FILE, C_NOTE, C_BANK)))


def asset_ids(files_text: str) -> list:
    return re.findall(r"resources/(\d+)/", files_text or "")


def parse_item(it: dict) -> dict:
    c = {v["id"]: (v.get("text") or "") for v in it.get("column_values") or []}
    return {"id": str(it["id"]), "monday_id": str(it["id"]), "number": it.get("name") or "",
            "supplier": c.get(C_SUP) or c.get(C_SUP_OLD) or "", "bank": c.get(C_BANK) or "",
            "amount": _amt(c.get(C_AMT)), "due_date": (c.get(C_DUE) or "")[:10],
            "entry_date": (c.get(C_ENTRY) or "")[:10], "notes": c.get(C_NOTE) or "",
            "grp": (it.get("group") or {}).get("id") or G_ACTIVE, "created_at": it.get("created_at") or "",
            "assets": asset_ids(c.get(C_FILE)), "raw": json.dumps(c, ensure_ascii=False)}


def monday_fetch_all() -> list:
    out, cur = [], None
    while True:
        if cur:
            pg = gql("query ($c: String!) { next_items_page(cursor: $c, limit: 500) { cursor items { %s } } }" % _ITEM,
                     {"c": cur})["next_items_page"]
        else:
            boards = gql("{ boards(ids: [%d]) { items_page(limit: 500) { cursor items { %s } } } }" % (BOARD_ID, _ITEM))["boards"]
            if not boards:
                raise RuntimeError("לוח הצ'קים לא נמצא ב-Monday")
            pg = boards[0]["items_page"]
        out += [parse_item(i) for i in pg["items"]]
        cur = pg.get("cursor")
        if not cur:
            return out


def _monday_cols(d: dict) -> dict:
    cols = {C_SUP: {"labels": [d["supplier"]]}, C_AMT: ("%.2f" % _amt(d["amount"])).rstrip("0").rstrip("."),
            C_DUE: {"date": d["due_date"]}, C_NOTE: d.get("notes") or "",
            C_BANK: {"labels": [d["bank"]]} if d.get("bank") else {"labels": []}}
    if d.get("entry_date"):
        cols[C_ENTRY] = {"date": d["entry_date"]}
    return cols


def monday_create(d: dict) -> str:
    r = gql("""mutation ($n: String!, $g: String!, $v: JSON!) { create_item(board_id: %d, group_id: $g, item_name: $n,
               column_values: $v, create_labels_if_missing: true) { id } }""" % BOARD_ID,
            {"n": d["number"], "g": d.get("grp") or G_ACTIVE, "v": json.dumps(_monday_cols(d), ensure_ascii=False)})
    return str(r["create_item"]["id"])


def monday_upload(item_id, data: bytes, name: str, mime: str):
    q = ('mutation ($file: File!) { add_file_to_column(item_id: %d, column_id: "%s", file: $file) { id } }'
         % (int(item_id), C_FILE))
    r = requests.post("https://api.monday.com/v2/file",
                      headers={"Authorization": os.getenv("MONDAY_API_TOKEN", ""), "API-Version": "2024-10"},
                      data={"query": q}, files={"variables[file]": (name or "check.jpg", data, mime or "image/jpeg")},
                      timeout=90)
    j = r.json()
    if j.get("errors") or not ((j.get("data") or {}).get("add_file_to_column") or {}).get("id"):
        raise RuntimeError(str(j.get("errors") or j)[:200])


def _asset_urls(ids: list) -> dict:
    a = gql("query ($i: [ID!]!) { assets(ids: $i) { id name public_url } }", {"i": [str(x) for x in ids]})["assets"]
    return {str(x["id"]): (x.get("public_url"), x.get("name") or "") for x in a or []}


# ───────────────────────── תמונות ─────────────────────────
def shrink(raw: bytes, px=_DB_IMG_PX, quality=82) -> bytes:
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:  # noqa: BLE001
        pass
    im = Image.open(io.BytesIO(raw))
    # ⚠️ לא ImageOps.exif_transpose: הוא כותב מחדש את כל ה-EXIF, ו-34 צילומים עם ערך 0/0 נפלו ב-ZeroDivisionError
    try:
        turn = {2: [0], 3: [3], 4: [1], 5: [5], 6: [4], 7: [6], 8: [2]}.get(im.getexif().get(0x0112), [])
    except Exception:  # noqa: BLE001
        turn = []
    im.draft("RGB", (px, px))          # JPEG: פענוח מוקטן — חוסך זיכרון בצילומי 12MP
    im = im.convert("RGB")
    for t in turn:
        im = im.transpose(t)
    im.thumbnail((px, px))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=quality, optimize=True)
    return b.getvalue()


def image_get(img_id: str):
    r = _rows("SELECT data, orig, mime FROM ck_image WHERE id = ?", (str(img_id),))
    if not r or not (r[0]["data"] or r[0]["orig"]):
        return None
    return bytes(r[0]["data"] or r[0]["orig"])


def monday_image(asset_id) -> bytes:
    url = (_asset_urls([asset_id]).get(str(asset_id)) or (None,))[0]
    if not url:
        return b""
    return _download(url)


def _download(url) -> bytes:
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return r.content


# ───────────────────────── קריאה ─────────────────────────
def _public(d: dict, img: str, grp: str) -> dict:
    return {"id": d["id"], "number": d["number"] or "", "supplier": d["supplier"] or "", "bank": d["bank"] or "",
            "amount": _amt(d["amount"]), "due": d["due_date"] or "", "entry": d["entry_date"] or "",
            "notes": d["notes"] or "", "group": grp, "group_title": GROUP_TITLES.get(grp, ""), "image": img or ""}


def eff_group(d: dict, today: str) -> str:
    """אצלנו "אחרי פרעון" נקבע מהתאריך, לא מהזזה ידנית. רק "בוטל" הוא מצב שמור."""
    if d["grp"] == G_CANCELLED:
        return G_CANCELLED
    return G_PASSED if (d["due_date"] or "9999") < today else G_ACTIVE


def list_checks(cached=False) -> dict:
    """cached — מסך הבית: מהעותק שלנו, בלי לבזבז קריאות ל-Monday (המכסה היומית משותפת לכולם)."""
    if mode() == "monday":
        at = db.setting_get("checks_items_at") or ""
        if not (cached and at):
            try:
                live = [_public(d, (d["assets"] or [""])[0], d["grp"]) for d in monday_fetch_all()]
                wait = {r["id"] for r in _rows("SELECT id FROM ck_check WHERE monday_id IS NULL")}
                return {"mode": "monday", "checks": live + ([x for x in _stored(lambda d: d["grp"]) if x["id"] in wait] if wait else [])}
            except Exception as e:  # noqa: BLE001 — Monday לא זמין: מציגים את העותק האחרון, ואומרים את זה
                if not at:
                    raise
                logger.warning("checks list: Monday unavailable, serving copy from %s: %s", at, e)
        return {"mode": "monday", "as_of": at, "checks": _stored(lambda d: d["grp"])}
    t = today_il()
    return {"mode": "greenos", "checks": _stored(lambda d: eff_group(d, t))}


def _stored(grp) -> list:
    imgs = {}
    for r in _rows("SELECT id, check_id FROM ck_image WHERE active = 1 ORDER BY pos DESC, created_at"):
        imgs[r["check_id"]] = r["id"]      # האחרון שנכתב = pos הנמוך ביותר, החדש ביותר
    rows = _rows("SELECT %s, id FROM ck_check WHERE missing_in_monday = 0 ORDER BY due_date" % ", ".join(_FIELDS))
    return [_public(d, imgs.get(d["id"], ""), grp(d)) for d in rows]


# ───────────────────────── כתיבה ─────────────────────────
class BadCheck(ValueError):
    pass


def clean(f: dict) -> dict:
    def s(k, n):
        return re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:n]
    d = {"number": s("number", 40), "supplier": s("supplier", 120), "bank": s("bank", 60),
         "due_date": s("due", 10), "entry_date": s("entry", 10) or today_il(), "notes": str(f.get("notes") or "").strip()[:1000]}
    try:
        d["amount"] = _amt(str(f.get("amount") or "").replace(",", ""))
    except ValueError:
        raise BadCheck("הסכום לא תקין")
    if not d["number"] or not d["supplier"]:
        raise BadCheck("חסר מספר צ'ק או ספק")
    if not (0 < d["amount"] < 100_000_000):      # פוסל גם nan/inf
        raise BadCheck("הסכום לא תקין")
    for k in ("due_date", "entry_date"):
        try:
            dt.date.fromisoformat(d[k])
        except ValueError:
            raise BadCheck("התאריך לא תקין")
    return d


def _log(cur, cid, by, action, detail):
    cur.execute(db._q("INSERT INTO ck_log (id, check_id, at, by_name, action, detail) VALUES (?,?,?,?,?,?)"),
                (uuid.uuid4().hex, cid, db.now_iso(), by, action, json.dumps(detail, ensure_ascii=False)))


def _img_insert(cur, img_id, cid, name, mime, raw, small):
    cur.execute(db._q("""INSERT INTO ck_image (id, check_id, pos, name, mime, data, orig, orig_size, orig_sha, created_at)
                         VALUES (?,?,0,?,?,?,?,?,?,?)"""),
                (img_id, cid, name, mime, small, raw, len(raw), hashlib.sha256(raw).hexdigest(), db.now_iso()))


def add(fields: dict, by: str, image=None, client_id="") -> dict:
    """image = (bytes, name, mime) או None. צ'ק וצילום נשמרים יחד או בכלל לא."""
    d = clean(fields)
    small = None
    if image:
        try:
            small = shrink(image[0])
        except Exception:  # noqa: BLE001
            raise BadCheck("לא הצלחתי לקרוא את הצילום")
    wait = False
    if mode() == "monday":
        try:
            mid = monday_create({**d, "grp": G_ACTIVE})
        except MondayLimit:      # המכסה היומית נגמרה: שומרים אצלנו, וה-worker יכתוב ל-Monday כשתתחדש
            wait, mid = True, None
        if mid and image:
            try:
                monday_upload(mid, *image)
            except Exception as e:  # noqa: BLE001 — כמו במסך הישן: בלי צילום אין צ'ק
                logger.warning("checks: upload failed, removing item %s: %s", mid, e)
                gql("mutation { delete_item(item_id: %d) { id } }" % int(mid))
                raise RuntimeError("העלאת הצילום נכשלה — הצ'ק לא נוסף")
        if mid:
            return {"id": mid, "mode": "monday"}
    ensure()
    client_id = client_id[:64] or None
    if client_id:                              # לחיצה כפולה / ניסיון חוזר → אותו צ'ק
        r = _rows("SELECT id FROM ck_check WHERE client_id = ?", (client_id,))
        if r:
            return {"id": r[0]["id"], "mode": mode(), "existing": True}
    cid, now = "gc" + uuid.uuid4().hex[:14], db.now_iso()
    with db._conn() as c:
        cur = c.cursor()
        cur.execute(db._q("""INSERT INTO ck_check (id, client_id, number, supplier, bank, amount, due_date, entry_date,
                             notes, grp, mirror, created_at, created_by, updated_at, updated_by)
                             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""),
                    (cid, client_id, d["number"], d["supplier"], d["bank"], d["amount"], d["due_date"], d["entry_date"],
                     d["notes"], G_ACTIVE, "pending" if wait or mirror_on() else "", now, by, now, by))
        if image:
            _img_insert(cur, "g" + uuid.uuid4().hex, cid, image[1], image[2], image[0], small)
        _log(cur, cid, by, "add", d)
    return {"id": cid, "mode": mode(), "waiting": wait}


def edit(cid: str, fields: dict, by: str, image=None) -> dict:
    if mode() != "greenos":
        raise BadCheck("עריכה אפשרית רק אחרי המעבר ל-GreenOS")
    cur_row = (_rows("SELECT * FROM ck_check WHERE id = ?", (cid,)) or [None])[0]
    if not cur_row:
        raise KeyError(cid)
    d = {k: _amt(cur_row[k]) if k == "amount" else (cur_row[k] or "") for k in _FIELDS}
    sent = {k: v for k, v in fields.items() if v is not None and k != "cancelled"}
    if sent:                                   # רק שדות שנשלחו משתנים; השאר נשארים בדיוק כמו שהיו
        c2 = clean({"number": d["number"], "supplier": d["supplier"], "bank": d["bank"], "amount": d["amount"],
                    "due": d["due_date"], "entry": d["entry_date"], "notes": d["notes"], **sent})
        d.update({k: c2[k] for k in c2 if {"due_date": "due", "entry_date": "entry"}.get(k, k) in sent})
    d["grp"] = cur_row["grp"]
    if fields.get("cancelled") is not None:
        d["grp"] = G_CANCELLED if fields["cancelled"] else (G_ACTIVE if cur_row["grp"] == G_CANCELLED else cur_row["grp"])
    diff = {k: [_amt(cur_row[k]) if k == "amount" else cur_row[k], d[k]] for k in _FIELDS
            if (_amt(cur_row[k]) if k == "amount" else (cur_row[k] or "")) != (d[k] or ("" if k != "amount" else 0))}
    small = None
    if image:
        try:
            small = shrink(image[0])
        except Exception:  # noqa: BLE001
            raise BadCheck("לא הצלחתי לקרוא את הצילום")
        diff["image"] = ["", image[1]]
    if not diff:
        return {"id": cid, "changed": []}
    with db._conn() as c:
        cur = c.cursor()
        cur.execute(db._q("UPDATE ck_check SET %s, updated_at = ?, updated_by = ?, mirror = ? WHERE id = ?"
                          % ", ".join(f"{k} = ?" for k in _FIELDS)),
                    tuple(d[k] for k in _FIELDS) + (db.now_iso(), by, "pending" if mirror_on() else cur_row["mirror"], cid))
        if image:
            cur.execute(db._q("UPDATE ck_image SET active = 0 WHERE check_id = ?"), (cid,))   # הישן נשמר, לא נמחק
            _img_insert(cur, "g" + uuid.uuid4().hex, cid, image[1], image[2], image[0], small)
        _log(cur, cid, by, "edit", diff)
    return {"id": cid, "changed": sorted(diff)}


# ───────────────────────── העתקה מ-Monday ─────────────────────────
def import_items() -> dict:
    """נתוני כל הצ'קים. רק במצב monday — אחרי המעבר אסור לדרוס את המאגר שלנו."""
    ensure()
    items = monday_fetch_all()
    have = {(r["monday_id"] or r["id"]): r for r in _rows("SELECT * FROM ck_check")}
    pend = {r["id"] for r in _rows("SELECT id FROM ck_check WHERE mirror = 'pending'")}
    if have and len(items) < 0.8 * len(have):
        raise RuntimeError(f"Monday החזיר רק {len(items)} מתוך {len(have)} — לא מעדכן")
    assets = {r["id"] for r in _rows("SELECT id FROM ck_image")}
    if mode() != "monday":
        return {"skipped": "greenos"}
    now, n_new, n_upd = db.now_iso(), 0, 0
    with db._conn() as c:
        cur = c.cursor()
        for d in items:
            h = have.get(d["id"])
            if not h:
                cur.execute(db._q("""INSERT INTO ck_check (id, monday_id, number, supplier, bank, amount, due_date, entry_date,
                                     notes, grp, raw, created_at, created_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""),
                            (d["id"], d["id"]) + tuple(d[k] for k in _FIELDS) + (d["raw"], d["created_at"], "Monday", now))
                n_new += 1
            elif h["id"] not in pend and (h["raw"] != d["raw"] or h["number"] != d["number"] or h["grp"] != d["grp"] or h["missing_in_monday"]):
                cur.execute(db._q("UPDATE ck_check SET %s, raw = ?, missing_in_monday = 0, updated_at = ? WHERE id = ?"
                                  % ", ".join(f"{k} = ?" for k in _FIELDS)),
                            tuple(d[k] for k in _FIELDS) + (d["raw"], now, h["id"]))
                n_upd += 1
            if h and h["id"] in pend:      # עוד באמצע כתיבה ל-Monday — לא נוגעים בצילומים שלו
                continue
            for i, a in enumerate(d["assets"]):
                if a not in assets:
                    cur.execute(db._q("INSERT INTO ck_image (id, check_id, pos, created_at) VALUES (?,?,?,?)"), (a, h["id"] if h else d["id"], i, now))
                    assets.add(a)
        live, live_assets = {d["id"] for d in items}, {a for d in items for a in d["assets"]}
        for i in have:
            if i not in live and have[i]["monday_id"] and not have[i]["missing_in_monday"]:   # בלי monday_id = עוד לא נכתב לשם
                cur.execute(db._q("UPDATE ck_check SET missing_in_monday = 1, updated_at = ? WHERE id = ?"), (now, have[i]["id"]))
        for r in _rows("SELECT id, check_id FROM ck_image WHERE active = 1"):
            if r["id"] not in live_assets and r["check_id"] not in pend:
                cur.execute(db._q("UPDATE ck_image SET active = 0 WHERE id = ?"), (r["id"],))
    db.setting_set("checks_items_at", now, "checks")
    return {"total": len(items), "new": n_new, "updated": n_upd}


def import_images(budget=80, pause=0.6) -> dict:
    """צילומים שעוד לא אצלנו. ממשיך מאיפה שעצר, אחד-אחד, כדי לא להעמיס."""
    end, ok, bad = time.time() + budget, 0, 0
    todo = [r["id"] for r in _rows("""SELECT id FROM ck_image WHERE data IS NULL AND active = 1
                                      ORDER BY CASE WHEN err IS NULL THEN 0 ELSE 1 END, created_at DESC, id DESC LIMIT 60""")]
    for i in range(0, len(todo), 20):
        if time.time() > end:
            break
        urls = _asset_urls(todo[i:i + 20])
        for a in todo[i:i + 20]:
            if time.time() > end:
                break
            url, name = urls.get(a) or (None, "")
            try:
                if not url:
                    raise RuntimeError("אין קישור לצילום ב-Monday")
                r = requests.get(url, timeout=60)
                r.raise_for_status()
                raw = r.content
                small = shrink(raw)
                with db._conn() as c:
                    c.cursor().execute(db._q("""UPDATE ck_image SET data = ?, mime = ?, name = ?, orig_size = ?, orig_sha = ?,
                                                err = NULL WHERE id = ?"""),
                                       (small, r.headers.get("Content-Type") or "", name, len(raw),
                                        hashlib.sha256(raw).hexdigest(), a))
                ok += 1
            except Exception as e:  # noqa: BLE001
                bad += 1
                with db._conn() as c:
                    c.cursor().execute(db._q("UPDATE ck_image SET err = ? WHERE id = ?"), (str(e)[:200], a))
            time.sleep(pause)
    return {"ok": ok, "failed": bad}


def verify() -> dict:
    """השוואה חיה, שדה-שדה, מול Monday. אפס הבדלים = תנאי למעבר."""
    items = monday_fetch_all()
    ours = {(r["monday_id"] or r["id"]): r for r in _rows("SELECT * FROM ck_check WHERE missing_in_monday = 0")}
    imgs = {r["id"]: r for r in _rows("""SELECT id, active, orig_size, r2_key, err, CASE WHEN data IS NULL THEN 0 ELSE 1 END AS has
                                         FROM ck_image""")}
    diffs, seen, no_img = [], set(), []
    sum_m = sum_o = 0.0
    prim, t = mode() == "greenos", today_il()
    for d in items:
        seen.add(d["id"])
        o = ours.get(d["id"])
        sum_m += d["amount"]
        if not o:
            diffs.append({"id": d["id"], "number": d["number"], "field": "חסר אצלנו"})
            continue
        sum_o += _amt(o["amount"])
        for k in _FIELDS:
            a, b = (d[k], _amt(o[k])) if k == "amount" else (d[k] or "", o[k] or "")
            if k == "grp" and prim:            # אחרי המעבר רק "בוטל" משמעותי
                a, b = a == G_CANCELLED, b == G_CANCELLED
            if a != b:
                diffs.append({"id": d["id"], "number": d["number"], "field": k, "monday": a, "greenos": b})
        if not prim:
            no_img += [{"id": d["id"], "number": d["number"], "asset": a, "err": (imgs.get(a) or {}).get("err")}
                       for a in d["assets"] if not (imgs.get(a) or {}).get("has")]
    extra = [{"id": o["id"], "number": o["number"], "field": "חסר ב-Monday"} for k, o in ours.items() if k not in seen]
    act = [r for r in imgs.values() if r["active"]]
    return {"mode": mode(), "today": t, "monday": len(items), "greenos": len(ours), "sum_monday": round(sum_m, 2),
            "sum_greenos": round(sum_o, 2), "diffs": len(diffs) + len(extra), "examples": (diffs + extra)[:30],
            "images": len(act), "images_missing": len(no_img), "images_missing_examples": no_img[:15],
            "originals_in_r2": sum(1 for r in act if r["r2_key"]),
            "ok": not diffs and not extra and not no_img and round(sum_m, 2) == round(sum_o, 2)}


def status() -> dict:
    n = _rows("SELECT COUNT(*) AS n FROM ck_check WHERE missing_in_monday = 0")[0]["n"]
    i = _rows("""SELECT COUNT(*) AS n, SUM(CASE WHEN data IS NULL THEN 0 ELSE 1 END) AS got,
                 SUM(CASE WHEN r2_key IS NULL THEN 0 ELSE 1 END) AS r2, SUM(CASE WHEN err IS NULL THEN 0 ELSE 1 END) AS err,
                 SUM(LENGTH(data)) AS bytes, SUM(orig_size) AS orig FROM ck_image WHERE active = 1""")[0]
    p = _rows("SELECT COUNT(*) AS n FROM ck_check WHERE mirror = 'pending'")[0]["n"]
    return {"mode": mode(), "import": import_level(), "mirror": mirror_on(), "checks": n, "mirror_pending": p,
            "images": {k: int(v or 0) for k, v in i.items()}, "r2_ready": r2_ready(), "r2_used": r2_used(),
            "items_at": db.setting_get("checks_items_at"), "r2_backup_at": db.setting_get("checks_r2_backup_at"),
            "last_error": db.setting_get("checks_last_error") or ""}


def switch(to: str, by: str) -> dict:
    """המעבר עצמו. ל-greenos רק אחרי השוואה נקייה ועותק שני מלא; חזרה ל-monday רק כשהכול נכתב לשם."""
    if to == mode():
        return {"mode": to, "changed": False}
    if to == "greenos":
        import_items()
        v = verify()
        if not v["ok"]:
            raise BadCheck("יש הבדלים מול Monday — לא עוברים (%d הבדלים, %d צילומים חסרים)" % (v["diffs"], v["images_missing"]))
        if not r2_ready() or v["originals_in_r2"] < v["images"]:
            raise BadCheck("העותק השני עוד לא מלא (%d מתוך %d צילומים)" % (v["originals_in_r2"], v["images"]))
        backup_r2()
    elif to == "monday":
        if _rows("SELECT id FROM ck_check WHERE mirror = 'pending' LIMIT 1") or not mirror_on():
            raise BadCheck("יש שינויים שעוד לא נכתבו ל-Monday — לא חוזרים")
    else:
        raise BadCheck("מצב לא מוכר")
    db.setting_set("checks_mode", to, by)
    logger.warning("checks mode -> %s by %s", to, by)
    return {"mode": to, "changed": True}


# ───────────────────────── כתיבה כפולה ל-Monday (תקופת ביטחון) ─────────────────────────
def mirror_push(limit=20) -> dict:
    if mode() == "greenos" and not mirror_on():
        return {"skipped": True}
    ok = bad = 0
    for r in _rows("SELECT * FROM ck_check WHERE mirror = 'pending' ORDER BY updated_at LIMIT ?", (int(limit),)):
        try:
            mid = r["monday_id"]
            if not mid:
                mid = monday_create(r)
                with db._conn() as c:      # נשמר מיד, שניסיון חוזר לא ייצור כפול
                    c.cursor().execute(db._q("UPDATE ck_check SET monday_id = ? WHERE id = ?"), (mid, r["id"]))
            else:
                gql("""mutation ($i: ID!, $v: JSON!) { change_multiple_column_values(board_id: %d, item_id: $i,
                       column_values: $v, create_labels_if_missing: true) { id } }""" % BOARD_ID,
                    {"i": mid, "v": json.dumps({**_monday_cols(r), "name": r["number"]}, ensure_ascii=False)})
                gql("mutation ($i: ID!, $g: String!) { move_item_to_group(item_id: $i, group_id: $g) { id } }",
                    {"i": mid, "g": r["grp"] or G_ACTIVE})
            for im in _rows("""SELECT id, name, mime, orig, data FROM ck_image WHERE check_id = ? AND active = 1
                               AND id LIKE 'g%' AND COALESCE(err, '') <> 'mirrored'""".replace("%'", "%%'" if db._USE_PG else "%'"), (r["id"],)):
                monday_upload(mid, bytes(im["orig"] or im["data"]), im["name"], im["mime"])
                with db._conn() as c:
                    c.cursor().execute(db._q("UPDATE ck_image SET err = 'mirrored' WHERE id = ?"), (im["id"],))
            with db._conn() as c:          # רק אם לא השתנה שוב בינתיים
                c.cursor().execute(db._q("UPDATE ck_check SET mirror = '', mirror_err = NULL WHERE id = ? AND updated_at = ?"),
                                   (r["id"], r["updated_at"]))
            ok += 1
        except Exception as e:  # noqa: BLE001
            bad += 1
            logger.warning("checks mirror %s failed: %s", r["id"], e)
            if isinstance(e, MondayLimit):
                break
            with db._conn() as c:
                c.cursor().execute(db._q("UPDATE ck_check SET mirror_err = ? WHERE id = ?"), (str(e)[:200], r["id"]))
    return {"ok": ok, "failed": bad}


# ───────────────────────── Cloudflare R2 (עותק שני, פרטי) ─────────────────────────
def _r2_cfg():
    return [os.getenv(k, "").strip() for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")]


def r2_ready() -> bool:
    return all(v and not v.startswith("PASTE") for v in _r2_cfg())   # PASTE… = עוד לא הוזן מפתח


# עד 10GB ב-R2 זה חינם, והכרטיס בחשבון פרטי → עוצרים לפני, ומתריעים (אסי, 31/12/2026)
R2_LIMIT = 8_000_000_000


def r2_used() -> int:
    n = _rows("SELECT COALESCE(SUM(orig_size), 0) AS n FROM ck_image WHERE r2_key IS NOT NULL")[0]["n"]
    return int(n or 0) + int(db.setting_get("checks_r2_daily_bytes") or 0)


def _r2_guard(size: int):
    if r2_used() + size <= R2_LIMIT:
        return
    if db.setting_get("checks_r2_full_alert") != today_il():
        db.setting_set("checks_r2_full_alert", today_il(), "checks")
        try:
            import main
            main._tg_admin("🧾 גיבוי הצ'קים ב-Cloudflare הגיע ל-8 ג'יגה ונעצר, כדי לא להגיע לחיוב. הצ'קים עצמם ממשיכים להישמר ב-GreenOS.")
        except Exception as e:  # noqa: BLE001
            logger.warning("checks r2 alert failed: %s", e)
    raise RuntimeError("R2: הגענו ל-8GB — ההעלאה נעצרה")


def sign_v4(method, host, path, payload_sha, key_id, secret, amz_date, region="auto", service="s3", extra=None) -> dict:
    h = {"host": host, "x-amz-content-sha256": payload_sha, "x-amz-date": amz_date, **(extra or {})}
    names = ";".join(sorted(h))
    creq = "\n".join([method, path, "", "".join(f"{k}:{h[k]}\n" for k in sorted(h)), names, payload_sha])
    scope = f"{amz_date[:8]}/{region}/{service}/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(creq.encode()).hexdigest()])
    k = ("AWS4" + secret).encode()
    for p in (amz_date[:8], region, service, "aws4_request"):
        k = hmac.new(k, p.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    out = {n: v for n, v in h.items() if n != "host"}
    out["Authorization"] = f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={names}, Signature={sig}"
    return out


def r2_put(key: str, data: bytes, mime="application/octet-stream"):
    acc, kid, sec, bucket = _r2_cfg()
    if not r2_ready():
        raise RuntimeError("R2 לא מוגדר")
    _r2_guard(len(data))
    host, path = f"{acc}.r2.cloudflarestorage.com", f"/{bucket}/{key}"
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    h = sign_v4("PUT", host, path, hashlib.sha256(data).hexdigest(), kid, sec, now)
    r = requests.put(f"https://{host}{path}", data=data, headers={**h, "Content-Type": mime}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"R2 {r.status_code}: {r.text[:150]}")
    if (r.headers.get("ETag") or "").strip('"') != hashlib.md5(data).hexdigest():
        raise RuntimeError("R2: הקובץ שנשמר לא זהה למקור")


def r2_originals(budget=80, pause=0.4) -> dict:
    """מקורות מלאים → R2. צילום מ-Monday נמשך שוב; צילום שהועלה אצלנו נלקח מ-orig, ואז orig מתפנה."""
    if not r2_ready():
        return {"skipped": True}
    end, ok, bad = time.time() + budget, 0, 0
    rows = _rows("SELECT id, check_id, name, mime, orig_sha FROM ck_image WHERE r2_key IS NULL AND data IS NOT NULL ORDER BY active DESC, id DESC LIMIT 60")
    need = [r["id"] for r in rows if r["id"].isdigit()]
    urls = _asset_urls(need) if need else {}   # קריאה אחת ל-60 צילומים: קריאה לכל צילום גמרה את המכסה היומית (31/12/2026)
    for r in rows:
        if time.time() > end:
            break
        try:
            o = _rows("SELECT orig FROM ck_image WHERE id = ?", (r["id"],))[0]["orig"]
            url = (urls.get(r["id"]) or (None,))[0]
            raw = bytes(o) if o else (_download(url) if url else b"")
            if not raw or hashlib.sha256(raw).hexdigest() != r["orig_sha"]:
                raise RuntimeError("המקור לא זהה למה שהועתק")
            ext = (re.search(r"\.([A-Za-z0-9]{2,5})$", r["name"] or "") or [None, "jpg"])[1].lower()
            key = f"checks/originals/{r['check_id']}/{r['id']}.{ext}"
            r2_put(key, raw, r["mime"] or "application/octet-stream")
            with db._conn() as c:
                c.cursor().execute(db._q("UPDATE ck_image SET r2_key = ?, orig = NULL WHERE id = ?"), (key, r["id"]))
            ok += 1
        except Exception as e:  # noqa: BLE001
            bad += 1
            logger.warning("checks r2 original %s failed: %s", r["id"], e)
            if bad >= 5:
                break
        time.sleep(pause)
    return {"ok": ok, "failed": bad}


def backup_r2() -> str:
    data = {"at": db.now_iso(), "mode": mode(),
            "checks": [{**r, "amount": str(r["amount"])} for r in _rows("SELECT * FROM ck_check")],
            "images": _rows("SELECT id, check_id, pos, name, mime, orig_size, orig_sha, r2_key, active, created_at FROM ck_image"),
            "log": _rows("SELECT * FROM ck_log")}
    key = f"checks/daily/{today_il()}.json"
    body = json.dumps(data, ensure_ascii=False, default=str).encode()
    r2_put(key, body, "application/json")
    db.setting_set("checks_r2_daily_bytes", int(db.setting_get("checks_r2_daily_bytes") or 0) + len(body), "checks")
    db.setting_set("checks_r2_backup_at", db.now_iso(), "checks")
    return key


# ───────────────────────── עבודת הרקע (worker, כל 2 דק') ─────────────────────────
_items_ts = 0.0


def tick():
    global _items_ts
    errs = []

    def run(name, fn):
        try:
            r = fn()
            if any((r or {}).get(k) for k in ("ok", "failed", "new", "updated")) if isinstance(r, dict) else r:
                logger.info("checks %s: %s", name, r)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {e}"[:200])
            logger.warning("checks %s failed: %s", name, e)

    lvl = import_level()
    if mode() == "monday" and lvl != "off" and time.time() - _items_ts > 1800:   # מכסת ה-API של Monday
        _items_ts = time.time()
        run("items", import_items)
    if lvl == "full":
        run("images", import_images)
    run("mirror", mirror_push)     # גם במצב monday: צ'קים שנשמרו כשהמכסה היומית נגמרה
    if lvl == "full" or mode() == "greenos":
        run("originals", r2_originals)
        if r2_ready() and (db.setting_get("checks_r2_backup_at") or "")[:10] != today_il():
            run("backup", backup_r2)
    if errs or lvl != "off" or mode() == "greenos":
        new = " | ".join(errs)
        if new != (db.setting_get("checks_last_error") or ""):
            db.setting_set("checks_last_error", new, "checks")
