"""
Transfers app — FastAPI backend.
מגיש את ה-SPA, חושף API לקליטה/לוח-בהעברה, ומריץ poller + התראות ברקע (APScheduler).
"""

import os
import uuid
import re
import json as json_mod
import logging
from typing import Optional
from datetime import datetime, timedelta

from fastapi import FastAPI, HTTPException, Header, Request, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler

import config as cfg
import db
import poller
import misroute
import stellr
import greencare

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("transfers.main")

app = FastAPI(title=cfg.APP_TITLE)
# דחיסת תשובות גדולות (קטלוג החיפוש של מלאי-חי ~5,600 מוצרים)
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
app.add_middleware(GZipMiddleware, minimum_size=1024)


# ──────────────────────────────────────────────────────────────
# 👤 משתמשים והרשאות (13/10/2026)
# ──────────────────────────────────────────────────────────────
# בקשה עם X-User-Token: המשתמש מזוהה כאן, ההרשאה לנתיב נאכפת כאן (perms.py),
# והמשתמש נשמר ב-contextvar. _require_admin ושות' מקבלים משתמש מזוהה במקום
# הסיסמה המשותפת — כך כל 239 נקודות הקצה מכוסות בלי לגעת באף אחת מהן.
# בקשה בלי אסימון — עוברת כמו קודם (סיסמה משותפת / מכשיר סניף / ציבורי).
import contextvars as _cv
import perms as _perms
_CURRENT_USER = _cv.ContextVar("gm_user", default=None)
_SESSION_TOUCH: dict = {}
_PRESENCE: dict = {}   # user_id → זמן הבקשה האחרונה (תהליך web יחיד; אתחול = כולם "לא מחובר" לכמה שניות)


def _current_user():
    return _CURRENT_USER.get()


# 🔒 ביטול הסיסמה המשותפת בדפדפנים (מתג במסך המשתמשים). שירותי שרת (סוכן הקופות,
# Stock Watcher) ממשיכים להשתמש בה — לכן נחסם רק מה שמגיע מדפדפן: דפדפנים שולחים
# Sec-Fetch-* תמיד, ו-GreenOS שולח גם X-Device-Token; requests/curl מהשרתים — לא.
_LEGACY_UI = {"off": False, "ts": 0.0}
# מי עדיין שולח את הסיסמה המשותפת מדפדפן — כדי לראות לפני החסימה את מי היא תנתק.
# בזיכרון (מתאפס בפריסה; המכשירים סוקרים כל 20ש, אז הרשימה מתמלאת תוך דקה).
_LEGACY_SEEN: dict = {}   # device_token → {"ts", "branch"}
_BOOT_TS = __import__("time").time()


def _legacy_ui_blocked() -> bool:
    import time as _tm
    if _tm.time() - _LEGACY_UI["ts"] > 30:
        try:
            _LEGACY_UI["off"] = db.setting_get("legacy_ui_blocked") == "1"
        except Exception:  # noqa: BLE001
            pass
        _LEGACY_UI["ts"] = _tm.time()
    return bool(_LEGACY_UI["off"])


def _from_browser(request) -> bool:
    h = request.headers
    return bool(h.get("sec-fetch-site") or h.get("sec-fetch-mode") or h.get("x-device-token"))


@app.middleware("http")
async def _user_auth_mw(request: Request, call_next):
    tok = request.headers.get("x-user-token")
    if not tok:
        # ייחוס וואטסאפ גם בלי כניסה אישית: סיסמה משותפת = "צוות", גשר אלה = "אלה"
        akey = request.headers.get("x-admin-key") or ""
        bkey = request.headers.get("x-bridge-key") or ""
        actor = None
        if cfg.ADMIN_PASSWORD and akey == cfg.ADMIN_PASSWORD:
            from starlette.concurrency import run_in_threadpool as _rtp
            _agent = request.headers.get("x-agent") or ""
            if _from_browser(request):
                import time as _tm
                _LEGACY_SEEN[request.headers.get("x-device-token") or "?"] = {
                    "ts": _tm.time(), "branch": request.query_params.get("branch_id") or ""}
            if _from_browser(request) and await _rtp(_legacy_ui_blocked):
                return JSONResponse(status_code=401, content={
                    "detail": "הסיסמה המשותפת בוטלה — יש להיכנס עם שם משתמש וסיסמה אישיים",
                    "code": "legacy_off"})
            actor = {"kind": "console", "name": "צוות"}
            if _agent and not _from_browser(request):   # סוכן מקומי (גלי/יובל/QA) → GreenDay בשמו
                from urllib.parse import unquote as _uq
                actor = {"kind": "console", "name": _uq(_agent)[:40], "agent": True}
        elif bkey and bkey == globals().get("URI_BRIDGE_KEY"):
            actor = {"kind": "bot", "name": "אלה"}
        if actor is None:
            return await call_next(request)
        actx = _perms.ACTOR.set(actor)
        try:
            return await call_next(request)
        finally:
            _perms.ACTOR.reset(actx)
    from starlette.concurrency import run_in_threadpool
    u, _sess = await run_in_threadpool(db.session_user, tok)
    if not u:
        return JSONResponse(status_code=401, content={
            "detail": "הכניסה פגה — יש להתחבר מחדש", "code": "user_session"})
    if u["role"] != "owner":
        # ⚠️ עובד רק ממכשיר מאושר — לא מהבית עם קישור ששמר (דרישת אסי)
        dtok = request.headers.get("x-device-token") or ""
        d = await run_in_threadpool(db.device_get, dtok) if dtok else None
        if not d or d.get("status") != "approved":
            return JSONResponse(status_code=403, content={
                "detail": "המכשיר הזה לא מאושר לכניסה. פנה לאסי או לאודי.", "code": "user_device"})
    need = _perms.feature_for_path(request.url.path)
    if u["role"] != "owner" and need:
        if need == "owner" or need not in _perms.clean_perms(u.get("perms") or []):
            label = next((f[1] for f in _perms.FEATURES if f[0] == need), None)
            msg = f"אין לך הרשאה ל{label}" if label else "המסך הזה שמור לבעלים בלבד"
            return JSONResponse(status_code=403, content={
                "detail": msg, "code": "user_perm", "need": need})
    import time as _tm
    _PRESENCE[u["id"]] = _tm.time()   # 🟢 מחובר/לא מחובר בצ'אט הצוות
    if _tm.time() - _SESSION_TOUCH.get(tok, 0) > 300:   # לא כתיבה ל-DB בכל בקשה
        _SESSION_TOUCH[tok] = _tm.time()
        await run_in_threadpool(db.session_touch, tok)
    ctx = _CURRENT_USER.set(u)
    actx = _perms.ACTOR.set({"kind": "user", "name": u.get("name") or u.get("username")})
    try:
        return await call_next(request)
    finally:
        _perms.ACTOR.reset(actx)
        _CURRENT_USER.reset(ctx)


def _need(perm: str):
    """פעולה רגישה (perms.SENSITIVE) — נבדקת בתוך נקודת הקצה. סיסמה משותפת/בעלים עוברים."""
    u = _current_user()
    if u is None or u["role"] == "owner":
        return
    if perm not in (u.get("perms") or []):
        label = next((x[1] for x in _perms.SENSITIVE if x[0] == perm), perm)
        raise HTTPException(403, f"אין לך הרשאה ל{label}")



# ──────────────────────────────────────────────────────────────
# 🛡️ כשהאתר מחזיר דף חסימה במקום JSON
# ──────────────────────────────────────────────────────────────
# 8/09/2026: השרת (LiteSpeed/הגנת האחסון) החזיר ל-Render דף אתגר JavaScript
# עם קוד HTTP 200 במקום JSON. כל 106 מקומות ב-main שקוראים r.json() קרסו,
# והמשתמש ראה "טעינת הזמנה נכשלה" בלי שום רמז למה. במקום לעטוף כל אחד
# מהם בנפרד — מטפל חריגות אחד תופס את JSONDecodeError, מסביר מה קרה,
# ושומר תמונת-מצב של התשובה החוסמת כדי שלא נצטרך לחפור מאפס בפעם הבאה.
_WC_BLOCK_KEY = "wc_block_last"


def _wc_block_snapshot():
    """מצלם את מה שהאתר מחזיר עכשיו — כותרות + תחילת הגוף — לצורך אבחון."""
    try:
        import requests as _rq
        import time as _t
        creds = _wc_creds()
        if not creds:
            return {"error": "אין פרטי התחברות ל-WooCommerce"}
        base, k, s_ = creds
        t0 = _t.perf_counter()
        rr = _rq.get(f"{base}/wp-json/wc/v3/orders", auth=(k, s_),
                     params={"per_page": 1, "_fields": "id"}, timeout=30)
        snap = {
            "ms": round((_t.perf_counter() - t0) * 1000),
            "http": rr.status_code,
            "hdr": {k2: v[:70] for k2, v in rr.headers.items()
                    if k2.lower() not in ("set-cookie", "date", "content-length")},
            "body": (rr.text or "")[:900],
        }
        # ⚠️ 8/09/2026: ניסיתי לבדוק ידנית אם החסימה תלויה בזיהוי הבקשה (UA)
        # ונכשלתי — האפיזודה נגמרה לפני שהדחיפה הספיקה להיפרס. אפיזודות
        # נמשכות ~20 דקות ומתחילות בלי התראה, אז הבדיקה חייבת לרוץ ברגע
        # שהחסימה נתפסת. אם אחד הזיהויים עובר — יש עקיפה בקוד.
        snap["ua_test"] = {}
        for nm, ua in (("requests", "python-requests/2.32.3"),
                       ("wordpress", f"WordPress/6.9; {base}"),
                       ("browser", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/140.0 Safari/537.36"),
                       ("woo-app", "WooCommerce/9.0")):
            try:
                r2 = _rq.get(f"{base}/wp-json/wc/v3/orders", auth=(k, s_),
                             params={"per_page": 1, "_fields": "id"},
                             headers={"User-Agent": ua}, timeout=20)
                ct2 = (r2.headers.get("content-type") or "")
                snap["ua_test"][nm] = ("✅ עובר" if (r2.status_code == 200
                                                    and "json" in ct2.lower())
                                       else f"⛔ {r2.status_code} {ct2[:20]}")
            except Exception as e2:  # noqa: BLE001
                snap["ua_test"][nm] = f"שגיאה: {str(e2)[:50]}"
        return snap
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


_WC_BLOCK_LOG_KEY = "wc_block_log"
_wc_block_last_snap = [0.0]   # חותמת הצילום האחרון — לוויסות


@app.exception_handler(json_mod.JSONDecodeError)
def _wc_not_json_handler(request: Request, exc: json_mod.JSONDecodeError):
    # ⚠️ ויסות: אפיזודת חסימה נמשכת ~20 דקות והפולר פונה כל 30 שניות. בלי
    # התנאי הזה כל בקשה שנכשלת הייתה יורה עוד 5 קריאות לאתר — כלומר מציפה
    # את Imunify360 בדיוק כשהוא כבר חושד בנו. צילום אחד ל-10 דקות מספיק.
    import time as _tm
    now = _tm.time()
    snap = None
    if now - _wc_block_last_snap[0] > 600:
        _wc_block_last_snap[0] = now
        snap = _wc_block_snapshot()
        at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            db.sales_state_set(_WC_BLOCK_KEY, json_mod.dumps(
                {"at": at, "path": str(request.url.path), "snap": snap},
                ensure_ascii=False))
            # יומן אפיזודות — כדי שיהיה מה להראות ללייבדיאנס אם יטענו שזה נדיר
            hist = json_mod.loads(db.sales_state_get(_WC_BLOCK_LOG_KEY) or "[]")
            hist.append({"at": at, "ua": (snap or {}).get("ua_test")})
            db.sales_state_set(_WC_BLOCK_LOG_KEY,
                               json_mod.dumps(hist[-40:], ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
    if snap is None:
        snap = {"http": None, "hdr": {}}
    srv = (snap.get("hdr") or {}).get("server") or (snap.get("hdr") or {}).get("Server") or ""
    logger.error("WooCommerce החזיר תשובה שאינה JSON | path=%s | http=%s | server=%s",
                 request.url.path, snap.get("http"), srv)
    return JSONResponse(status_code=503, content={
        "detail": "האתר מחזיר דף חסימה במקום נתונים — לא תקלה ב-GreenOS. "
                  "הפרטים נשמרו; אפשר לראות אותם ב-diag תחת wc_block.",
        "wc_block": {"http": snap.get("http"),
                     "content_type": (snap.get("hdr") or {}).get("content-type", ""),
                     "server": srv},
    })

_here = os.path.dirname(__file__)
_static_dir = os.path.join(_here, "static")

scheduler = BackgroundScheduler(timezone=cfg.TZ)


# ──────────────────────────────────────────────────────────────
# רקע: poller + התראות
# ──────────────────────────────────────────────────────────────
_last_api_poll = {"t": 0.0}


def _poll_job():
    # ⏱️ קצב מותאם-שעות: ה-job עצמו מתוזמן בקצב המהיר, ובשעות הלילה הוא **מדלג**
    # על הקריאה בפועל עד שעובר `poll_interval_now()`. כך הסניפים מקבלים ~75ש בשעות
    # עבודה בלי לשרוף את אותו קצב על שעות שבהן לא זזה העברה (מכסת NewOrder, 26/07).
    # החותמת poll_last_run מתעדכנת גם בדילוג — ה-job חי, הוא רק בחר לא לקרוא.
    import time as _tp
    _iv_now = cfg.poll_interval_now()
    if _tp.time() - _last_api_poll["t"] < _iv_now - 5:      # -5ש: סבילות ל-jitter
        try:
            from datetime import datetime as _dts, timezone as _tzs
            db.sales_state_set("poll_last_run", _dts.now(_tzs.utc).isoformat())
        except Exception:  # noqa: BLE001
            pass
        return
    _last_api_poll["t"] = _tp.time()
    result = poller.poll_once()
    # ── 🩺 ניטור בריאות ה-poller: NewOrder נופל (500) → ה-poller עיוור והעברות
    # נתקעות בשקט. מתריעים בטלגרם אחרי 3 כשלים רצופים (~1.5 דק'), תזכורת כל ~30 דק',
    # והודעת "חזר לעבוד" בהתאוששות. (POLL_INTERVAL_SEC=30) ──
    try:
        # חותמת "ה-job רץ" (הצלחה או כשל) — Sentinel בודק אותה כ-watchdog חיצוני:
        # אם היא מתיישנת, ה-job עצמו מת (כמו באג next_run_time=None), מצב שהתראה
        # שחיה בתוך ה-job עיוורת אליו.
        from datetime import datetime as _dt0, timezone as _tz0
        db.sales_state_set("poll_last_run", _dt0.now(_tz0.utc).isoformat())
        if result.get("error"):
            streak = int(db.sales_state_get("poll_fail_streak", 0) or 0) + 1
            db.sales_state_set("poll_fail_streak", str(streak))
            if streak == 3 or (streak > 3 and streak % 60 == 0):
                mins = streak * cfg.POLL_INTERVAL_SEC // 60
                _tg_admin("🔴 <b>סנכרון ההעברות תקוע</b>\n"
                          f"ה-poller נכשל {streak} פעמים ברצף (~{mins} דק') — NewOrder לא מגיב.\n"
                          f"<code>{str(result.get('error'))[:200]}</code>\n\n"
                          "⚠️ העברות לא יתנקו ולא ייווצרו כרטיסי קליטה עד שהשרת של NewOrder יחזור.")
                db.sales_state_set("poll_alerted", "1")
        else:
            if (db.sales_state_get("poll_alerted") or "") == "1":
                _tg_admin("🟢 <b>סנכרון ההעברות חזר לעבוד</b>\n"
                          "NewOrder מגיב שוב — ה-poller ממשיך כרגיל. כדאי להריץ סריקה אם יש דרישות תקועות.")
            db.sales_state_set("poll_fail_streak", "0")
            db.sales_state_set("poll_alerted", "")
            from datetime import datetime as _dt, timezone as _tz
            db.sales_state_set("poll_last_ok", _dt.now(_tz.utc).isoformat())
    except Exception as e:  # noqa: BLE001
        logger.warning("poll health tracking failed: %s", e)
    if result.get("new"):
        try:
            import alerts
            alerts.on_new_transfers(result["new"])
        except Exception as e:  # noqa: BLE001
            logger.warning("alerts.on_new_transfers failed: %s", e)


def _alerts_job():
    try:
        import alerts
        alerts.check_aging()
    except Exception as e:  # noqa: BLE001
        logger.warning("alerts.check_aging failed: %s", e)


def _digest_job():
    try:
        import alerts
        alerts.daily_digest()
    except Exception as e:  # noqa: BLE001
        logger.warning("alerts.daily_digest failed: %s", e)


def _serial_sync_job(include_zero_stock: bool = True):
    """⚠️ include_zero_stock=True: אחרת יחידה שיושבת בסניף כשהאגרגט בקטלוג שלנו
    אפס נשארת מחוץ לאינדקס, והסריקה מחזירה "לא נמצא בקופה"."""
    try:
        import serial_sync
        serial_sync.full_sync(include_zero_stock=include_zero_stock)
    except Exception as e:  # noqa: BLE001
        logger.warning("serial_sync failed: %s", e)


def _serial_ops_job():
    """אינדוקס סריאלים מתנועות המלאי — זול (1-2 קריאות) ותופס מכשירים שהגיעו
    אחרי הסבב היומי. בלעדיו סריקה של מכשיר חדש אמרה "לא נמצא בקופה"."""
    try:
        import serial_sync
        serial_sync.index_from_operations(days=45)
    except Exception as e:  # noqa: BLE001
        logger.warning("serial ops index failed: %s", e)


def _pos_agent_watchdog():
    """התראה כשסוכן ההורדות שותק.

    ⚠️ למה זה קיים: ב-11-18/08/2026 הסוכן היה כבוי 6.7 ימים ואיש לא ידע —
    הדרך היחידה לגלות הייתה שמישהו יבחין שהורדות לא יורדות. חותמת החיים
    כבר קיימת (ping מהסוכן), רק אף אחד לא הסתכל עליה.

    התראה אחת לכל אירוע שתיקה (לא הצפה), והודעת רגיעה כשהוא חוזר. שקט
    כשהסוכן מושבת בכוונה — אז אין מה להתריע עליו."""
    try:
        if db.setting_get("pos_agent_enabled") != "1":
            return                     # מושבת בכוונה — אין על מה להתריע
        secs = _agent_seen_sec()
        alerted = db.setting_get("pos_agent_alerted") == "1"
        if secs is None or secs > POS_AGENT_SILENT_SEC:
            if alerted:
                return
            pend = [r for r in (db.pos_removals_list(limit=100) or [])
                    if r.get("status") in ("pending", "applying")]
            mins = int((secs or 0) / 60)
            _tg_admin(
                "🔌 <b>סוכן ההורדות בסיטי לא מדווח</b>%s.\n"
                "%s ממתינות בתור ולא יורדות בקופה.\n"
                "לבדוק שהמחשב בקופה דולק ושחלון הסוכן פתוח "
                "(המשימה GreenOS POS Agent אמורה להעלות אותו לבד)."
                % (" כבר %d דק׳" % mins if secs else " (מעולם לא דיווח)",
                   len(pend) if pend else "אין הורדות"))
            db.setting_set("pos_agent_alerted", "1", "watchdog")
            return
        if alerted:
            _tg_admin("✅ <b>סוכן ההורדות בסיטי חזר לדווח.</b> "
                      "הורדות ממתינות יתבצעו עכשיו.")
            db.setting_set("pos_agent_alerted", "0", "watchdog")
    except Exception as e:  # noqa: BLE001
        logger.warning("pos agent watchdog failed: %s", e)


def _rebalance_job():
    try:
        import rebalance_scan
        rebalance_scan.scan()
    except Exception as e:  # noqa: BLE001
        logger.warning("rebalance_scan failed: %s", e)


def _sales_ingest_job():
    try:
        import sales_ingest
        # ⚠️ מכסת NewOrder (26/07): ברוב הריצות (כל 15 דק') אוספים **רק את היום** —
        # קריאה אחת. ימים סגורים לא משתנים, וקראנו אותם מחדש כל רבע שעה. החפיפה
        # המלאה (3 ימים, לתפוס מסמך שנרשם באיחור) רצה בריצה הראשונה של כל שעה.
        from datetime import datetime as _dtq
        full = _dtq.now().minute < 15
        sales_ingest.ingest_incremental(lookback_days=None if full else 0)
    except Exception as e:  # noqa: BLE001
        logger.warning("sales_ingest failed: %s", e)
    _sold_reconcile_job()   # אחרי כל קליטת מכירות — מזהה מכשירים שנמכרו לפני קליטה


def _sold_reconcile_job():
    """סוגר אוטומטית כרטיסי קליטה שהמכשיר שלהם נמכר לפני קליטה, ומתריע בטלגרם.
    case1: נמכר בסניף היעד · case2: נמכר בסניף שונה מהיעד — בשניהם מנקה מהדשבורד."""
    try:
        rows = db.reconcile_sold_transfer_items()
        db.promote_resolved_closed_transfers()  # closed-but-resolved → received (יוצא מ'באיחור')
        for r in rows:
            to_name = cfg.branch_name(r.get("to_branch_id"))
            sold_name = cfg.branch_name(r.get("sold_branch_id"))
            via = r.get("via") or "נמכר"   # "נמכר" (מסמך מכירה) או "הורד מהמלאי" (סניף 3)
            if r.get("same_branch"):
                head = f"📦✅ <b>מכשיר {via} לפני קליטה</b>"
                where = f"{via} בסניף היעד (<b>{to_name}</b>) לפני שבוצעה קליטה ב-GreenOS."
            else:
                head = f"📦↪️ <b>מכשיר {via} בסניף שונה מהיעד</b>"
                where = f"היעד היה <b>{to_name}</b>, אך {via} ב<b>{sold_name}</b>."
            cleared = ("כרטיס הקליטה נסגר ונוקה מהדשבורד."
                       if r.get("transfer_closed") else f"הפריט סומן כ{via} ונוקה מהכרטיס.")
            fixed = f"\n🔧 תוקן מ'חוסר' שגוי → '{via}'." if r.get("was_missing") else ""
            _tg_admin(f"{head}\n{r.get('name')} (סריאלי <code>{r.get('serial')}</code>)\n"
                      f"{where}\n{cleared}{fixed}")
            logger.info("sold-reconcile: serial=%s op=%s same=%s closed=%s",
                        r.get("serial"), r.get("op_id"), r.get("same_branch"),
                        r.get("transfer_closed"))
        if rows:
            logger.info("sold-reconcile: closed %d stuck receive item(s)", len(rows))
        # בומרנג: מכשיר שיצא וחזר למקור בלי שנקלט בדרך → תקוע בשני הכיוונים. פותר אוטומטית.
        for b in db.reconcile_boomerang_transfers():
            origin = cfg.branch_name(b.get("origin_branch_id"))
            via = cfg.branch_name(b.get("via_branch_id"))
            _tg_admin(f"🔁 <b>בומרנג העברה — נפתר אוטומטית</b>\n{b.get('name')} "
                      f"(סריאלי <code>{b.get('serial')}</code>)\nיצא <b>{origin}</b>→<b>{via}</b> "
                      f"(op {b.get('op_out')}) וחזר <b>{via}</b>→<b>{origin}</b> (op {b.get('op_back')}) "
                      f"בלי שנקלט בדרך.\nשתי ההעברות נסגרו, המכשיר חזר להיות זמין ב<b>{origin}</b>.")
            logger.info("boomerang-reconcile: serial=%s out=%s back=%s",
                        b.get("serial"), b.get("op_out"), b.get("op_back"))
        # כרטיסים שכל פריטיהם נפתרו (כולל בומרנג=4 + פריטים שנקלטו מאוחר) → received
        np = db.promote_fully_resolved_transfers()
        if np:
            logger.info("promote-resolved: %d open transfer(s) closed (all items resolved)", np)
        # בקשות-שידור (transfer_plan) של מכשיר שכבר נמכר/הורד → מנקים (הבקשה מתה)
        for p in db.reconcile_sold_plan_items():
            fn = cfg.branch_name(p.get("from_branch"))
            tn = cfg.branch_name(p.get("to_branch"))
            _tg_admin(f"🧹 <b>בקשת שידור נוקתה — המכשיר {p.get('via')}</b>\n"
                      f"{p.get('name')} (סריאלי <code>{p.get('serial')}</code>)\n"
                      f"הבקשה הייתה <b>{fn}</b>→<b>{tn}</b>, אך המכשיר כבר {p.get('via')} — הוסרה.")
            logger.info("sold-plan-reconcile: serial=%s %s->%s via=%s",
                        p.get("serial"), p.get("from_branch"), p.get("to_branch"), p.get("via"))
    except Exception as e:  # noqa: BLE001
        logger.warning("sold reconcile job error: %s", e)


def _sales_backfill_job(days: int = 90, max_new_docs: int = 1500):
    try:
        import sales_ingest
        sales_ingest.backfill(days=days, max_new_docs=max_new_docs)
    except Exception as e:  # noqa: BLE001
        logger.warning("sales_backfill failed: %s", e)


def _catalog_refresh_job():
    try:
        import order_recommend
        order_recommend.refresh_catalog_to_db()
    except Exception as e:  # noqa: BLE001
        logger.warning("catalog_refresh failed: %s", e)


def _home_refresh_job():
    """רענון חי של דף הבית: רבי-מכר (60 יום)/מבצעים/חדש מ-WC → עמוד 48664."""
    try:
        import home_refresh
        res = home_refresh.refresh_home()
        if res.get("ok"):
            logger.info("home_refresh ok: %s", res.get("counts"))
        else:
            logger.warning("home_refresh skipped: %s", res.get("error"))
        return res
    except Exception as e:  # noqa: BLE001
        logger.warning("home_refresh failed: %s", e)
        return {"ok": False, "error": str(e)}


def _special_refresh_job():
    """רענון עמודי הרשימה המלאים (best-sellers/deals/new-arrivals) — סוגר את
    הפער מול סקשני דף הבית: אותם נתונים, אותה תדירות, אותו worker (GMLIST splice)."""
    try:
        import special_refresh
        res = special_refresh.refresh_special()
        if res.get("ok"):
            logger.info("special_refresh ok: %s", {k: v for k, v in res.items() if k != "ok"})
        else:
            logger.warning("special_refresh partial/failed: %s", res)
        return res
    except Exception as e:  # noqa: BLE001
        logger.warning("special_refresh failed: %s", e)
        return {"ok": False, "error": str(e)}


def _zap_hours_ok() -> bool:
    """שעות הפעילות של החנות (שעון ישראל): א'-ה' 9-21, ו' 9-14, שבת סגור.
    מחוץ להן אין טעם לסרוק — המחירים בזאפ לא זזים ואף אחד לא פועל על התוצאה."""
    try:
        from zoneinfo import ZoneInfo as _ZI
        now = datetime.now(_ZI(cfg.TZ))
    except Exception:  # noqa: BLE001
        now = datetime.now()
    dow, h = now.weekday(), now.hour     # Mon=0 … Sat=5, Sun=6
    if dow == 5:                          # שבת
        return False
    if dow == 4:                          # שישי
        return 9 <= h < 14
    return 9 <= h < 21                    # ראשון-חמישי


# כמה שעות מותר לתמונת המצב להיות ישנה בשעות הפעילות לפני שהשומר מרים סריקה.
# 4 שעות = בערך פער בין סריקות מתוזמנות + מרווח, כך שהשומר מתערב רק כשמשהו
# באמת לא רץ ולא רודף אחרי סריקה שכבר בדרך.
_ZAP_STALE_H = 4


_ZAP_ALERT_H = 6       # לא יותר מהתראה אחת לתחום בכל 6 שעות
_ZAP_STALE_ALERT_H = 6  # בשעות הפעילות: תמונה ישנה מ-6 שעות = תקלה (יש 4 סבבים ביום)


def _zap_alert(cat, reason: str):
    """🔔 התראת טלגרם כשסריקת זאפ נכשלת/תקועה.
    ⚠️ 09/11/2026: הכלי הציג תמונה מ-12/08 במשך שלושה חודשים בלי שאיש ידע —
    כל הגארדים "משאירים את התמונה הקודמת" בשקט, וזה בדיוק מה שהסתיר את התקלה
    (Pixel 11 לא הופיע בכלל). עכשיו כל כשל מדווח מיד, עם מצערת."""
    try:
        import zap_scan
        key = f"zap_alert_at:{int(cat or zap_scan.DEFAULT_CAT)}"
        last = db.sales_state_get(key)
        if last:
            try:
                if (datetime.now() - datetime.fromisoformat(last)).total_seconds() < _ZAP_ALERT_H * 3600:
                    return
            except Exception:  # noqa: BLE001
                pass
        label = zap_scan.cat_cfg(cat).get("label") or str(cat)
        snap = zap_scan.latest(cat) or {}
        _tg_admin(f"⚠️ <b>סריקת זאפ ({label}) לא מתעדכנת</b>\n{reason}\n"
                  f"התמונה במסך מתאריך: {snap.get('date') or 'אין'}")
        db.sales_state_set(key, datetime.now().isoformat(timespec="seconds"))
    except Exception as e:  # noqa: BLE001
        logger.warning("zap alert failed: %s", e)


def _zap_recovered(cat):
    """אחרי התראה — הודעת "חזר לעבוד" אחת, ואיפוס המצערת."""
    try:
        import zap_scan
        key = f"zap_alert_at:{int(cat or zap_scan.DEFAULT_CAT)}"
        if db.sales_state_get(key):
            db.sales_state_set(key, "")
            label = zap_scan.cat_cfg(cat).get("label") or str(cat)
            _tg_admin(f"✅ סריקת זאפ ({label}) חזרה לעבוד — התמונה עודכנה")
    except Exception as e:  # noqa: BLE001
        logger.warning("zap recovered notice failed: %s", e)


def _zap_stale_guard_job():
    """🛡️ השורש המבני: עד 08/2026 הסריקה הייתה תלויה **רק** בקרון. כשהיא חדלה
    לרוץ (29/07 → 05/08, שני התחומים) איש לא ידע, והמסך הציג נתון בן שבוע כאילו
    הוא טרי — מוצר חדש (FreeClip 2S) פשוט לא הופיע. כאן בודקים את **התוצאה** ולא
    את התזמון: אם בשעות הפעילות תמונת המצב ישנה מ-_ZAP_STALE_H ואין סריקה רצה —
    מרימים סריקה. כך גם קרון שהושמט/מופע שנפל לא משביתים את הכלי בשקט."""
    if not _zap_hours_ok():
        return {"ok": True, "skipped": "מחוץ לשעות הפעילות"}
    try:
        import json as _j
        import zap_scan
        out = []
        for c in zap_scan.ZAP_CATS:
            prog = db.sales_state_get(zap_scan._prog_key(c)) or ""
            if prog:                       # סריקה כבר רצה — לא נוגעים
                try:
                    beat = _j.loads(prog).get("beat")
                    if beat and (datetime.now() - datetime.fromisoformat(beat)).total_seconds() < 420:
                        continue
                except Exception:  # noqa: BLE001
                    pass
            last = db.sales_state_get(f"zap_scan_done:{c}")
            age = None
            if last:
                try:
                    age = (datetime.now() - datetime.fromisoformat(last)).total_seconds() / 3600
                    if age < _ZAP_STALE_H:
                        continue
                except Exception:  # noqa: BLE001
                    pass
            if age is None or age >= _ZAP_STALE_ALERT_H:
                _zap_alert(c, "אין סריקה מוצלחת " + (f"כבר {age:.0f} שעות" if age is not None
                                                      else "רשומה בכלל") + " — מרים סריקה עכשיו")
            logger.warning("zap stale-guard: תחום %s ללא סריקה טרייה — מרים סריקה", c)
            _zap_start_scan(c, "stale-guard")
            out.append(c)
            break        # תחום אחד בכל סבב — שתי סריקות במקביל מסכנות חסימה
        return {"ok": True, "started": out}
    except Exception as e:  # noqa: BLE001
        logger.warning("zap stale guard failed: %s", e)
        return {"ok": False, "error": str(e)}


def _zap_start_scan(cat, why: str = "cron"):
    """מרים סריקה בת'רד — הנתיב היחיד להתחלת סריקה מתוזמנת/אוטומטית.
    ⚠️ לא דרך run_date של ה-scheduler: הוא בשעון ישראל בעוד datetime.now() על
    Render הוא UTC, ולכן משימה כזו נופלת 3 שעות אחורה ומושמטת כ-misfire."""
    import threading
    logger.info("zap scan start (cat=%s, why=%s)", cat, why)
    threading.Thread(target=_zap_scan_job, args=(cat,),
                     name=f"zap-scan-{cat}", daemon=True).start()


def _zap_scan_job_hours(cat=None):
    """סריקה מתוזמנת שרצה **רק בשעות הפעילות**. הקרון עצמו כבר מוגבל לשעות
    האלה; הבדיקה כאן מגנה מפני misfire שנדחה אל מחוץ להן."""
    if not _zap_hours_ok():
        logger.info("zap cron: מחוץ לשעות הפעילות — מדלג (cat=%s)", cat)
        return {"ok": True, "skipped": True}
    return _zap_scan_job(cat)


def _zap_watchdog_job(cat=None):
    """ממשיך סריקת זאפ שנעצרה באמצע.
    ⚠️ הסריקה רצה בת'רד; deploy או מיחזור מופע הורגים אותה, ואז ההתקדמות
    קופאת (ראינו 15/104 יותר משעה, ו-42/104 אחר כך). מיפוי דגם→modelid נשמר
    לצמיתות לכל מוצר שכבר נפתר, ולכן **המשך** הסריקה מדלג עליהם — לא מתחילים
    מאפס. תקרה של 3 ניסיונות ליום כדי שכשל אמיתי לא ייכנס ללולאה."""
    import json as _j
    from datetime import date as _d
    import zap_scan
    if cat is None:      # סבב על כל התחומים — לכל אחד דגל התקדמות משלו
        return [_zap_watchdog_job(c) for c in zap_scan.ZAP_CATS]
    pkey = zap_scan._prog_key(cat)
    prog = db.sales_state_get(pkey) or ""
    if not prog:
        return {"ok": True, "idle": True, "cat": cat}
    try:
        d0 = _j.loads(prog)
        beat = d0.get("beat")
        if beat and (datetime.now() - datetime.fromisoformat(beat)).total_seconds() < 420:
            return {"ok": True, "running": True, "done": d0.get("done")}
    except Exception:  # noqa: BLE001
        return {"ok": False}
    key = f"zap_resume:{cat}:{_d.today().isoformat()}"
    tries = int(db.sales_state_get(key) or 0)
    if tries >= 3:
        db.sales_state_set(pkey, "")
        logger.warning("zap watchdog: 3 ניסיונות היום — מפסיק")
        _zap_alert(cat, "הסריקה נקטעה 3 פעמים היום (deploy/מיחזור מופע?) — הפסקתי לנסות עד מחר")
        return {"ok": False, "gave_up": True}
    db.sales_state_set(key, str(tries + 1))
    db.sales_state_set(pkey, "")
    logger.warning("zap watchdog: סריקה נעצרה ב-%s/%s — ממשיך (ניסיון %d)",
                   d0.get("done"), d0.get("total"), tries + 1)
    import threading
    threading.Thread(target=_zap_scan_job, args=(cat,), name="zap-resume", daemon=True).start()
    return {"ok": True, "resumed": True, "from": d0.get("done")}


def _zap_scan_job(cat=None):
    """סריקת זאפ יומית — המיקום שלנו מול המתחרים על כל סמארטפון עם מלאי.
    ~250 דגמים, ~1.1ש בין קריאות ⇒ כ-5 דקות. רץ בשעה שקטה כדי לא להתחרות
    בעומס היום. ⚠️ בניגוד ל-KSP, זאפ נענה ישירות ל-urllib (בלי דפדפן)."""
    try:
        import zap_scan
        snap = zap_scan.run(cat)
        # חותמת הצלחה פר-תחום — עליה נשען _zap_stale_guard_job. נכתבת רק כשבאמת
        # נשמרה תמונה. ⚠️ run מחזיר ok=False **עם** rows כשמספר השורות קרס (התמונה
        # לא נשמרה) — עד 09/11 זה נחשב הצלחה וה"שומר" נרגע על תמונה ישנה.
        if snap.get("rows") and snap.get("ok") is not False:
            db.sales_state_set(f"zap_scan_done:{int(cat or zap_scan.DEFAULT_CAT)}",
                               datetime.now().isoformat(timespec="seconds"))
            _zap_recovered(cat)
            logger.info("zap_scan ok: %s", snap.get("summary"))
        else:
            _zap_alert(cat, "הסריקה נכשלה: " + str(snap.get("error") or "לא נשמרה תמונה"))
            logger.warning("zap_scan not saved: %s", snap.get("error"))
        return snap.get("summary")
    except Exception as e:  # noqa: BLE001
        logger.warning("zap_scan failed: %s", e)
        _zap_alert(cat, f"הסריקה קרסה: {str(e)[:300]}")
        return {"ok": False, "error": str(e)}


def _removals_ingest_job():
    try:
        import removals_ingest
        removals_ingest.ingest_incremental()
    except Exception as e:  # noqa: BLE001
        logger.warning("removals_ingest failed: %s", e)


def _auto_transfer_job():
    try:
        import auto_transfer
        auto_transfer.scan_orders()
    except Exception as e:  # noqa: BLE001
        logger.warning("auto_transfer failed: %s", e)
    finally:
        # חותמת "ה-job רץ" (גם בכשל) — ה-watchdog בודק אותה; אם מתיישנת = ה-job מת
        # (כמו באג next_run_time=None שהשבית את הפולר 24/06) ומריץ ריפוי-עצמי.
        try:
            from datetime import datetime as _dt0, timezone as _tz0
            db.sales_state_set("auto_transfer_last_run", _dt0.now(_tz0.utc).isoformat())
        except Exception:  # noqa: BLE001
            pass


def _shift_alert_flush_job():
    """בוקר 09:15 — שולח התראות משמרת שנדחו מחוץ-לשעות לצוות הבוקר של אותו סניף."""
    try:
        import auto_transfer
        auto_transfer.flush_pending_shift_alerts()
    except Exception as e:  # noqa: BLE001
        logger.warning("shift alert flush failed: %s", e)


def _media_backup_job():
    """מגבה מדיה נכנסת ממטא (תמונות/מסמכים) לפני שמטא מוחק (~30 יום). מוריד עד 30
    פריטים שטרם גובו בכל ריצה (rate-limit ידידותי)."""
    try:
        import wa
        pend = db.wa_media_pending(limit=30)
        if not pend:
            return
        ok = 0
        for it in pend:
            if wa.backup_media(it["wamid"], it["media_id"]):
                ok += 1
        if ok:
            logger.info("media backup: saved %d/%d", ok, len(pend))
    except Exception as e:  # noqa: BLE001
        logger.warning("media backup failed: %s", e)


def _cargo_shipping_advance_job():
    """כלל פשוט: הודפסה תווית Cargo (קיים `cslfw_shipping`) → ההזמנה ל'בהפצה'.
    תופס תוויות מכל מקור (תוסף Cargo / WP / GreenOS). כולל 'הושלם' — אצל
    Green Mobile זה מצב מוקדם (NewOrder קובע אותו בהנפקת חשבונית), לא סופי.
    מקדם **פעם אחת** לכל הזמנה (דגל cargo_adv) — לא נלחם בשינויים ידניים אחר כך.
    _advance_to_shipping ממילא לא נוגע בנמסר/מוכנה-לאיסוף/בוטל/זוכה (סטטוס סופי)."""
    try:
        creds = _wc_creds()
        if not creds:
            return
        base, k, s = creds
        import requests as _rq
        r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                    params={"per_page": 50, "orderby": "date", "order": "desc",
                            "status": "processing,on-hold,send-cargo,order-processing,completed"},
                    auth=(k, s), timeout=40)
        if not r.ok:
            return
        for o in r.json():
            oid = o.get("id")
            meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
            if not meta.get("cslfw_shipping"):
                continue                       # אין תווית/משלוח Cargo — לא נוגעים
            if db.sales_state_get(f"cargo_adv:{oid}"):
                continue                       # כבר קודם פעם אחת — לא חוזרים
            ns = _advance_to_shipping(oid)
            db.sales_state_set(f"cargo_adv:{oid}", "1")
            if ns == "shipping-stage":
                logger.info("cargo auto-advance -> shipping-stage: order %s", o.get("number"))
    except Exception as e:  # noqa: BLE001
        logger.warning("cargo shipping-advance failed: %s", e)


def _removals_backfill_job(days: int = 90):
    try:
        import removals_ingest
        removals_ingest.backfill(days=days)
    except Exception as e:  # noqa: BLE001
        logger.warning("removals_backfill failed: %s", e)


def _greenday_sync_job():
    try:
        import greenday
        greenday.sync()
    except Exception as e:  # noqa: BLE001
        logger.warning("greenday sync failed: %s", e)


def _greenday_full_job():
    try:
        import greenday
        greenday.sync(full=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("greenday full sync failed: %s", e)


def _token_watch_job():
    try:
        import token_watch
        token_watch.check()
    except Exception as e:  # noqa: BLE001
        logger.warning("token_watch failed: %s", e)


def _wa_push_job():
    try:
        import wa_push
        wa_push.poll_and_push()
    except Exception as e:  # noqa: BLE001
        logger.warning("wa_push failed: %s", e)


def _orders_push_job():
    try:
        import wa_push
        if not wa_push.db.wa_push_subs():
            return   # אין מכשירים רשומים — לא שורפים קריאות
        wa_push.poll_and_push_orders(_orders_latest_raw())   # מקור משותף עם התראת המסך (22/10/2026)
    except Exception as e:  # noqa: BLE001
        logger.warning("orders_push failed: %s", e)


def _is_stale(iso_ts, hours: float) -> bool:
    """האם חותמת זמן ISO ישנה מ-X שעות (או חסרה/לא תקינה)."""
    if not iso_ts:
        return True
    try:
        t = datetime.fromisoformat(str(iso_ts))
        now = datetime.now(t.tzinfo) if t.tzinfo else datetime.now()
        return (now - t).total_seconds() > hours * 3600
    except Exception:  # noqa: BLE001
        return True


# RUN_JOBS=0 → מצב "web בלבד": לא מריצים את עבודות הרקע החוזרות (הן רצות בשירות
# worker נפרד, כדי שעיבוד הרקע לא יגזול CPU מבקשות המשתמשים). ברירת מחדל=מופעל
# (תאימות לאחור לשירות יחיד). השרת עדיין מפעיל את ה-scheduler לטריגרים חד-פעמיים.
_RUN_JOBS = os.getenv("RUN_JOBS", "1").strip() not in ("0", "false", "no")


def _keepalive_job():
    """פינג לשירותי Render חינמיים כדי שלא יירדמו (נרדמים אחרי 15 דק' חוסר פעילות).
    URLs ב-KEEPALIVE_URLS (מופרד בפסיק); ברירת מחדל = invoice-manager."""
    import requests as _rq
    urls = [u.strip() for u in os.getenv(
        "KEEPALIVE_URLS", "https://invoice-manager-tfqj.onrender.com").split(",") if u.strip()]
    for u in urls:
        try:
            _rq.get(u, timeout=20)
        except Exception as e:  # noqa: BLE001
            logger.warning("keepalive ping failed %s: %s", u, e)


def _pbx_route_poll_job():
    """דוגם CHANNELS כל כמה שניות ושומר את הנתיב המלא (סניף › תת-מחלקה) לכל שיחה
    פעילה — כולל שיחות שלא נענו (ש-CDR לא יכול לשחזר). מקור האמת לתיוג היסטוריה."""
    try:
        import onecom_client
        if not onecom_client.is_configured():
            return
        raw = onecom_client.active_channels()
        if not raw:
            return
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).astimezone().isoformat()
        for cid, e in _pbx_normalize_channels(raw).items():
            route, branch, _sub = _pbx_route_of(cid, e)
            if route or e.get("answered"):
                db.pbx_route_upsert(e["uid"], _il_phone(cid), route, branch,
                                    e.get("answered", False), now)
    except Exception as ex:  # noqa: BLE001
        logger.warning("pbx route poll failed: %s", ex)


def _poll_watchdog_job():
    """🐕 Watchdog עצמאי לפולר ההעברות — job **נפרד** מ-_poll_job, כך שהוא שורד גם
    כש-_poll_job מושבת/מת (כמו באג next_run_time=None שהשבית את הפולר 24/06). בודק
    את poll_last_run; אם הפולר לא רץ מעבר ל-6 דק' → מתריע (ההתראה שבתוך _poll_job
    עצמו עיוורת למצב הזה). דדופ + הודעת התאוששות."""
    try:
        from datetime import datetime as _dt, timezone as _tz
        v = db.sales_state_get("poll_last_run")
        age = None
        if v:
            try:
                age = (_dt.now(_tz.utc) - _dt.fromisoformat(str(v))).total_seconds()
            except Exception:  # noqa: BLE001
                age = None
        dead = (age is None) or (age > 360)        # 6 דק' = 12 פולים שהוחמצו
        alerted = (db.sales_state_get("poll_watchdog_alerted") or "") == "1"
        if dead and not alerted:
            mago = f"~{int(age // 60)} דק'" if age else "מעולם (מאז עליית השרת)"
            _tg_admin("🚨 <b>פולר ההעברות לא רץ!</b>\n"
                      f"ה-job <code>_poll_job</code> לא רץ {mago} — <b>ה-job עצמו מת</b> "
                      "(לא תקלת NewOrder). ⚠️ סנכרון ההעברות מושבת לחלוטין — "
                      "בדוק deploy / רישום jobs / next_run_time.")
            db.sales_state_set("poll_watchdog_alerted", "1")
        elif not dead and alerted:
            _tg_admin("🟢 <b>פולר ההעברות חזר לרוץ</b> — ה-watchdog רגוע.")
            db.sales_state_set("poll_watchdog_alerted", "")
    except Exception as e:  # noqa: BLE001
        logger.warning("poll watchdog failed: %s", e)
    # ── 🐕 בריאות שידור ההזמנות (auto_transfer) + ריפוי-עצמי ──
    try:
        from datetime import datetime as _dt2, timezone as _tz2
        av = db.sales_state_get("auto_transfer_last_run")
        aage = None
        if av:
            try:
                aage = (_dt2.now(_tz2.utc) - _dt2.fromisoformat(str(av))).total_seconds()
            except Exception:  # noqa: BLE001
                aage = None
        adead = (aage is None) or (aage > 900)        # 15 דק' = 3 מחזורים שהוחמצו
        a_alerted = (db.sales_state_get("auto_transfer_watchdog_alerted") or "") == "1"
        if adead:
            # ריפוי-עצמי: רישום מחדש של ה-job (משחזר next_run_time=None / job שנעלם)
            try:
                scheduler.add_job(_auto_transfer_job, "interval", minutes=5,
                                  id="auto_transfer", max_instances=1,
                                  replace_existing=True, next_run_time=_dt2.now())
                logger.warning("auto_transfer re-registered by watchdog (age=%s)", aage)
            except Exception as e:  # noqa: BLE001
                logger.warning("auto_transfer self-heal failed: %s", e)
            if not a_alerted:
                mago = f"~{int(aage // 60)} דק'" if aage else "מעולם (מאז עליית השרת)"
                _tg_admin("🚨 <b>שידור ההזמנות נתקע!</b>\n"
                          f"ה-job <code>auto_transfer</code> לא רץ {mago} — רשמתי אותו מחדש "
                          "(ריפוי-עצמי). אם חוזר על עצמו — בדוק deploy / רישום jobs.")
                db.sales_state_set("auto_transfer_watchdog_alerted", "1")
        elif a_alerted:
            _tg_admin("🟢 <b>שידור ההזמנות חזר לרוץ</b> — ה-watchdog רגוע.")
            db.sales_state_set("auto_transfer_watchdog_alerted", "")
    except Exception as e:  # noqa: BLE001
        logger.warning("auto_transfer watchdog failed: %s", e)


def register_recurring_jobs():
    """רושם את כל עבודות הרקע החוזרות. נקרא מ-_startup (אם _RUN_JOBS) או מ-worker.py."""
    # לכידת נתיב שיחות חי מ-CHANNELS (מהיר עם nodename) — לתיוג היסטוריה/אנליטיקה מדויק
    scheduler.add_job(_pbx_route_poll_job, "interval", seconds=2,
                      id="pbx_route", max_instances=1, coalesce=True)
    # סבב ראשון מיד, ואז לפי האינטרוול. ⚠️ next_run_time=None ב-APScheduler = job
    # מושהה שלא רץ לעולם! חייב datetime.now() (או להשמיט) — אחרת פולר ההעברות מת בשקט.
    scheduler.add_job(_poll_job, "interval", seconds=cfg.POLL_INTERVAL_SEC,
                      id="poll", next_run_time=datetime.now(), max_instances=1)
    # 🐕 watchdog עצמאי לפולר — job נפרד, שורד גם כש-_poll_job מושבת/מת
    scheduler.add_job(_poll_watchdog_job, "interval", minutes=5,
                      id="poll_watchdog", max_instances=1)
    scheduler.add_job(_alerts_job, "interval", minutes=15, id="alerts", max_instances=1)
    # 🔴 רשת ביטחון: "שולם" בלי עסקת PayPlus (הונאה 54856, 24/11/26) → בהמתנה + טלגרם
    scheduler.add_job(_nopay_guard_job, "interval", minutes=2, id="nopay_guard", max_instances=1, coalesce=True)
    scheduler.add_job(_paid_cancelled_guard_job, "interval", minutes=5, id="paid_cancelled_guard", max_instances=1, coalesce=True)
    # 🟩 GreenDay · לוח מוצרים ← Monday: קבוצות פעילות כל 5 דק', הלוח המלא כל 6 שעות (מכסת API!)
    scheduler.add_job(_greenday_sync_job, "interval", minutes=5, id="greenday_sync",
                      max_instances=1, coalesce=True)
    scheduler.add_job(_greenday_reminders_job, "interval", minutes=15, id="greenday_reminders",
                      max_instances=1, coalesce=True)
    scheduler.add_job(_invoice_recheck_job, "interval", hours=1, id="invoice_recheck",
                      max_instances=1, coalesce=True)
    scheduler.add_job(_greenday_full_job, "interval", hours=6, id="greenday_full",
                      next_run_time=datetime.now() if not db.setting_get("greenday_full_synced_at") else None,
                      max_instances=1, coalesce=True)
    # ניקוי עדכונים ישנים לסניפים — 03:30 יומי (ראה _branch_updates_cleanup_job)
    scheduler.add_job(_branch_updates_cleanup_job, "cron", id="upd_cleanup",
                      hour=3, minute=30, max_instances=1)
    # דוח יומי 09:00 (Sun-Thu) למנהלים
    scheduler.add_job(_digest_job, "cron", id="digest",
                      hour=cfg.DIGEST_HOUR, minute=0, day_of_week=cfg.DIGEST_DAYS,
                      max_instances=1)
    # אינדקס סריאל→מוצר: סבב baseline כל 3 שעות. ריצה ראשונית רק אם האינדקס ישן —
    # הוא נשמר ב-DB, ואין סיבה לשרוף ~555 קריאות אחרי כל deploy/restart
    # (זה גם מה שגרם ל"שגיאת קופה" בטאב מלאי חי: הסנכרון הרווה את מגבלת הקצב).
    # ⚠️ יומי ב-04:00, לא כל 3 שעות (26/07): מיפוי סריאל→מוצר **לא משתנה לעולם**,
    # ובכל זאת בנינו אותו מחדש 8 פעמים ביום = ~3,900 קריאות/יום ל-NewOrder — הצרכן #2
    # בדוח של רפי. שקלנו שבועי, אבל האינדקס מזין את זיהוי "מכשיר לא במקום" בסריקה
    # (misroute), ומכשיר שהגיע **מספק** (לא בהעברה) נכנס אליו רק בסבב הזה — שבוע היה
    # אומר "מכשיר לא מזוהה" לעובד בסניף. יומי בלילה = לכל היותר יממה, בלי להפריע.
    # (הקליטה עצמה לא תלויה באינדקס — receive_scan מתאים מול פריטי ההעברה.)
    scheduler.add_job(_serial_sync_job, "cron", hour=4, minute=0,
                      id="serial_sync", max_instances=1)
    # ⚡ השלמה שעתית מתנועות המלאי — מכשיר שהגיע היום נמצא תוך שעה, ובסריקה
    # עצמה יש גם השלמה מיידית (ראה pos_lookup).
    scheduler.add_job(_serial_ops_job, "cron", minute=17, id="serial_ops", max_instances=1)
    # שומר הסוכן: מגלה שתיקה תוך 10 דקות במקום תוך ימים
    scheduler.add_job(_pos_agent_watchdog, "interval", minutes=10,
                      id="pos_agent_watchdog", max_instances=1)
    # רענון קטלוג אוטומטי אחרי שינוי מחיר — בודק כל 2 דק׳, מרענן כשהשקט נמשך
    scheduler.add_job(_catalog_auto_job, "interval", minutes=2,
                      id="catalog_auto", max_instances=1)
    if _is_stale(db.serial_index_last_sync(), hours=24):
        scheduler.add_job(_serial_sync_job, "date", id="serial_sync_initial",
                          run_date=datetime.now() + timedelta(seconds=60))
    else:
        logger.info("serial index fresh — skipping initial full sync")
    # איזון מלאי: פעמיים ביום (כך שתמיד נופל בתוך שעות הפעילות של איזה יום) — תחילת/סוף יום
    scheduler.add_job(_rebalance_job, "cron", id="rebalance_am", hour=8, minute=30, max_instances=1)
    scheduler.add_job(_rebalance_job, "cron", id="rebalance_pm", hour=21, minute=0, max_instances=1)
    # איסוף מכירות מצטבר: כל 3 שעות. ריצה ראשונית רק אם האיסוף האחרון ישן —
    # deploys תכופים לא צריכים להפעיל אותו שוב ושוב (מעמיס על הקצב המשותף).
    scheduler.add_job(_sales_ingest_job, "interval", minutes=15, id="sales_ingest", max_instances=1)  # ל-לוח בית: "היום" טרי
    # סגירת כרטיסי קליטה למכשירים שנמכרו לפני קליטה — גם עצמאית (גיבוי ל-hook באיסוף)
    scheduler.add_job(_sold_reconcile_job, "interval", minutes=30, id="sold_reconcile", max_instances=1)
    # טריאז' הונאות להזמנות קוד דיגיטלי — מטמון רמות למרקר ברשימה (הבאנר בפירוט חי תמיד)
    scheduler.add_job(_fraud_triage_job, "interval", minutes=30, id="fraud_triage", max_instances=1)
    # 🎓 למידת אלה משיחות שאסי ענה בהן (learn_pending → משימת learn לגשר)
    scheduler.add_job(_ella_learn_job, "interval", minutes=30, id="ella_learn", max_instances=1)
    # 🧹 איחוד הפלייבוק — פעם ביום בלילה, כדי שהוא לא יגדל לנצח וידלל את עצמו
    scheduler.add_job(_ella_consolidate_job, "cron", hour=3, minute=20,
                      id="ella_consolidate", max_instances=1)
    # 🔎 ידע שהתיישן — שבועי בלבד (ראשון 08:30). דיווח בלבד, בלי מחיקה.
    scheduler.add_job(_ella_stale_job, "cron", day_of_week="sun", hour=8, minute=30,
                      id="ella_stale", max_instances=1)
    # 🎫 Stellr — הנפקה אוטומטית לירוק מוחלט (STELLR_AUTO=dry/on; off=לא עושה כלום)
    scheduler.add_job(_stellr_auto_job, "interval", minutes=5, id="stellr_auto", max_instances=1)
    # 🎫 Watcher ל-allowlist של Stellr (GET בלבד): מתריע ברגע שהקטלוג חי / מזכיר נדנוד
    scheduler.add_job(_stellr_watch_job, "interval", minutes=20, id="stellr_watch", max_instances=1)
    # 🎫 חילוץ הנפקות שנתקעו אצל הספק (GET בלבד — לעולם לא מנפיק)
    scheduler.add_job(_stellr_orphan_job, "interval", minutes=10, id="stellr_orphan", max_instances=1)
    # 🕐 מריץ את המשימות המתוזמנות של וורדפרס מבחוץ — בלי זה הן לא רצות והאתר נחנק
    scheduler.add_job(_wp_cron_job, "interval", minutes=5, id="wp_cron", max_instances=1)
    # ⏰ מענים מתוזמנים של אלה — שליחה כשמגיע הזמן
    scheduler.add_job(_scheduled_sends_job, "interval", minutes=1, id="scheduled_sends", max_instances=1)
    # 🛟 רשת-ביטחון: שיחה שנתקעה על 'בודקת עבורך' (אלה לא ענתה) → מענה ביניים + נציג + התראה
    scheduler.add_job(_uri_dropped_recover_job, "interval", minutes=3,
                      id="uri_dropped_recover", max_instances=1)
    # 🪑 תג "בית לקוח" ↔ מלאי קופה (כיסאות כבדים): אזל→תיוג, חזר→הסרה
    # יומי (היה כל 6ש, 26/07): ~62 קריאות מלאי לריצה = 248/יום ל-NewOrder על קטגוריה
    # שזזה לאט (כיסאות גיימינג כבדים). קיצוץ מכסה אחרי תלונת רפי.
    scheduler.add_job(_beit_lakoach_sync_job, "interval", hours=24,
                      id="beit_lakoach_sync", max_instances=1, coalesce=True)
    # 🔄 המילטון (בית לקוח): מחיר+מלאי כל 15 דק׳ + ריצה ראשונית דקה אחרי עלייה
    scheduler.add_job(_hamilton_sync_job, "interval", minutes=15,
                      id="hamilton_sync", max_instances=1, coalesce=True)
    scheduler.add_job(_hamilton_sync_job, "date", id="hamilton_sync_initial",
                      run_date=datetime.now() + timedelta(seconds=60))
    scheduler.add_job(_competitors_reminder_job, "cron", day_of_week="sun,mon,tue,wed,thu", hour=10, minute=30,
                      id="competitors_reminder", max_instances=1)
    scheduler.add_job(_fraud_triage_job, "date", id="fraud_triage_initial",
                      run_date=datetime.now() + timedelta(seconds=90))
    # 🎫 כפתורי אישור/דחייה בטלגרם (הנפקת קודים בקופה ידנית) — רישום webhook לבוט האדמין
    scheduler.add_job(_tg_register_webhook, "date", id="tg_webhook_reg",
                      run_date=datetime.now() + timedelta(seconds=20))
    if _is_stale(db.sales_state_get("last_run"), hours=2):
        scheduler.add_job(_sales_ingest_job, "date", id="sales_ingest_initial",
                          run_date=datetime.now() + timedelta(seconds=120))
    else:
        logger.info("sales ingest fresh — skipping initial run")
    # backfill היסטוריית מכירות — כדי שטווחי לוח-הבית (אתמול/7/30/חודש שעבר) יציגו נתונים,
    # לא רק 3 הימים של ה-incremental. יומי בלילה + ריצה ראשונית אם ההיסטוריה ישנה.
    scheduler.add_job(lambda: _sales_backfill_job(days=45, max_new_docs=1500), "cron",
                      hour=4, minute=25, id="sales_backfill_daily", max_instances=1)
    if _is_stale(db.sales_state_get("backfill_last_run"), hours=20):
        scheduler.add_job(lambda: _sales_backfill_job(days=45, max_new_docs=1500), "date",
                          id="sales_backfill_initial", run_date=datetime.now() + timedelta(seconds=300))
    # הורדות מלאי מרלוג: כל 3 שעות. ריצה ראשונית רק אם ישן (אותו היגיון).
    scheduler.add_job(_removals_ingest_job, "interval", hours=3, id="removals_ingest", max_instances=1)
    if _is_stale(db.sales_state_get("removals_last_run"), hours=2):
        scheduler.add_job(_removals_ingest_job, "date", id="removals_initial",
                          run_date=datetime.now() + timedelta(seconds=180))
    else:
        logger.info("removals ingest fresh — skipping initial run")
    # קטלוג מוצרים ל-DB: רענון כל 6 שעות. ריצה ראשונית רק אם הקטלוג ישן (נשמר ב-DB).
    scheduler.add_job(_catalog_refresh_job, "interval", hours=6, id="catalog_refresh", max_instances=1)
    # 🏠 רענון דף הבית: רבי-מכר(60י')/מבצעים/חדש מ-WC → עמוד 48664. כל 4 שעות + ריצה ראשונית.
    scheduler.add_job(_home_refresh_job, "interval", hours=4, id="home_refresh",
                      max_instances=1, coalesce=True)
    scheduler.add_job(_home_refresh_job, "date", id="home_refresh_initial",
                      run_date=datetime.now() + timedelta(seconds=150))
    # 📄 רענון עמודי הרשימה המלאים (best-sellers/deals/new-arrivals) — צמוד לדף הבית:
    # אותם נתונים ואותה תדירות, כדי שלא ייווצר פער בין הסקשן לעמוד המלא (אסי 15/07).
    scheduler.add_job(_special_refresh_job, "interval", hours=4, id="special_refresh",
                      max_instances=1, coalesce=True)
    scheduler.add_job(_special_refresh_job, "date", id="special_refresh_initial",
                      run_date=datetime.now() + timedelta(seconds=210))
    # 🏷️ זאפ — סריקה יומית של המיקום שלנו מול המתחרים (05:20, לפני פתיחת החנויות,
    # כדי שהנתון על השולחן בבוקר). ראה zap_scan.py לרקע ולממצא שהוליד את זה.
    # ⚠️ משרה נפרדת לכל תחום, במרווח של 40 דקות: הן חולקות את אותו יעד
    # (זאפ) ואת אותה חיבוריות, ושתי סריקות במקביל מכפילות את קצב הבקשות
    # ומסכנות חסימה — בדיוק מה שהגארד ב-scan-now מונע ידנית (28/07/2026).
    import zap_scan as _zs0
    for _i, _c in enumerate(_zs0.ZAP_CATS):
        _m = 20 + _i * 40
        scheduler.add_job(_zap_scan_job, "cron", hour=5 + _m // 60, minute=_m % 60,
                          id=f"zap_scan_{_c}", args=(_c,),
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
    # 🕘 סריקות נוספות **בשעות הפעילות בלבד** (אסי, 05/08/2026): מחירי המתחרים
    # זזים במהלך היום, ומוצר שנוסף בבוקר לא אמור לחכות ליום המחרת כדי להופיע
    # בכלי. מחוץ לשעות אין ערך — המחירים סטטיים ואיש לא פועל על התוצאה.
    # ראשון-חמישי 4 סבבים (10/13/16/19), שישי 2 (10/13) לפני הסגירה ב-14.
    # ⚠️ אותו כלל הפרדה כמו בסריקה היומית: תחום שני ב-40 דקות אחרי הראשון,
    # כדי ששתי סריקות לא יפגיזו את זאפ במקביל ויסכנו חסימה.
    try:
        from zoneinfo import ZoneInfo as _ZIz
        _tz_zap = _ZIz(cfg.TZ)
        for _i, _c in enumerate(_zs0.ZAP_CATS):
            _off = _i * 40
            scheduler.add_job(_zap_scan_job_hours, "cron", id=f"zap_scan_day_{_c}",
                              day_of_week="sun,mon,tue,wed,thu", hour="10,13,16,19",
                              minute=_off, timezone=_tz_zap, args=(_c,),
                              max_instances=1, coalesce=True, misfire_grace_time=1800,
                              replace_existing=True)
            scheduler.add_job(_zap_scan_job_hours, "cron", id=f"zap_scan_fri_{_c}",
                              day_of_week="fri", hour="10,12", minute=_off,
                              timezone=_tz_zap, args=(_c,),
                              max_instances=1, coalesce=True, misfire_grace_time=1800,
                              replace_existing=True)
        logger.info("zap: registered business-hours scans for %d categories", len(_zs0.ZAP_CATS))
    except Exception as e:  # noqa: BLE001
        logger.warning("zap business-hours schedule failed: %s", e)
    # 🛡️ שומר-סף על **התוצאה**: אם בשעות הפעילות התמונה ישנה מ-4 שעות — מרים
    # סריקה בעצמו. זה מה שהיה חסר כשהסריקה שתקה שבוע שלם (29/07→05/08) בלי
    # שאיש ידע, והמסך הציג נתון בן שבוע כאילו הוא טרי.
    scheduler.add_job(_zap_stale_guard_job, "interval", minutes=30,
                      id="zap_stale_guard", max_instances=1, coalesce=True,
                      misfire_grace_time=900)
    # ⚠️ שומר סף לסריקה: ת'רד שנהרג (deploy/מיחזור מופע ב-Render) השאיר סריקה
    # חצי-גמורה, והתמונה במסך נשארה ישנה עד שמישהו הריץ ידנית. כל 10 דקות
    # בודקים אם הסריקה נעצרה באמצע וממשיכים אותה (אסי, 27/07/2026).
    scheduler.add_job(_zap_watchdog_job, "interval", minutes=10, id="zap_watchdog",
                      max_instances=1, coalesce=True, misfire_grace_time=600)
    # גיבוי מדיה נכנסת ממטא (תמונות/מסמכים) — כל 5 דק', כדי שלא יאבד כשמטא ימחק (~30 יום)
    scheduler.add_job(_media_backup_job, "interval", minutes=5, id="media_backup", max_instances=1)
    scheduler.add_job(_media_backup_job, "date", id="media_backup_initial",
                      run_date=datetime.now() + timedelta(seconds=45))
    # שידור אוטומטי של בקשות העברה לאתר על הזמנות אתר ששולמו
    scheduler.add_job(_auto_transfer_job, "interval", minutes=5, id="auto_transfer", max_instances=1)
    # דייג'סט בוקר יומי לטלגרם (סקירת היום) — 09:45 שעון ישראל
    try:
        from zoneinfo import ZoneInfo as _ZI
        scheduler.add_job(_morning_digest_job, "cron", hour=9, minute=45,
                          timezone=_ZI(cfg.TZ), id="morning_digest",
                          max_instances=1, replace_existing=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("morning digest schedule failed: %s", e)
    # התראות משמרת שנדחו (שודרו מחוץ לשעות) — נשלחות בבוקר הפתיחה לצוות היום (09:15)
    try:
        from zoneinfo import ZoneInfo as _ZI2
        scheduler.add_job(_shift_alert_flush_job, "cron", hour=9, minute=15,
                          timezone=_ZI2(cfg.TZ), id="shift_alert_flush",
                          max_instances=1, replace_existing=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("shift alert flush schedule failed: %s", e)
    # קידום ל'בהפצה' להזמנות עם משלוח Cargo (גם תוויות שהודפסו מחוץ ל-GreenOS)
    scheduler.add_job(_cargo_shipping_advance_job, "interval", minutes=3,
                      id="cargo_shipping_advance", max_instances=1, coalesce=True)
    # מסירת Cargo (נמסר) → 'נמסרה' (+חוו"ד) → +24ש 'הושלם'; ישנות → ישר 'הושלם'
    # ⚠️ חימום מסך ההזמנות: וורדפרס עונה ב-3-6 שניות, ולכן המסך מוגש ממטמון
    # שמשרה זו מרעננת. בלי החימום הלחיצה הראשונה אחרי שקט הייתה משלמת את
    # מלוא ההמתנה (אסי, 10/08/2026).
    # ⛔ 22/10/2026: היה כל 20 ש' מסביב לשעון (~180 שאילתות הזמנות כבדות בשעה, גם בלילה) —
    # חלק מהעומס הקבוע שהפיל את ה-PHP באתר. 3 דק' מספיקות לחימום.
    scheduler.add_job(_orders_prefetch_job, "interval", seconds=180,
                      id="orders_prefetch", max_instances=1, coalesce=True,
                      misfire_grace_time=30)
    scheduler.add_job(_cargo_delivery_sync_job, "interval", minutes=30,
                      id="cargo_delivery", max_instances=1, coalesce=True)
    # עדכוני סטטוס אוטומטיים ללקוח (בהפצה/מוכן לאיסוף/נק' מסירה) — מחליף קונקטופ
    scheduler.add_job(_status_notify_job, "interval", minutes=3,
                      id="status_notify", max_instances=1, coalesce=True)
    # catch-up בהפעלה אם הקטלוג ישן מ-2ש' — כך דפלויים תכופים לא מרעיבים את רענון
    # ה-6ש' ומשאירים מוצרים שחוברו לאחרונה מחוץ לקטלוג (חוסם שידור הזמנות).
    if _is_stale(db.catalog_meta().get("updated_at"), hours=2):
        scheduler.add_job(_catalog_refresh_job, "date", id="catalog_initial",
                          run_date=datetime.now() + timedelta(seconds=150))
    else:
        logger.info("catalog fresh — skipping initial refresh")
    # Web Push וואטסאפ: זיהוי הודעות נכנסות כל 60ש (מדלג כשאין מכשירים רשומים)
    scheduler.add_job(_wa_push_job, "interval", seconds=60, id="wa_push", max_instances=1)
    # Web Push הזמנות חדשות: 🎉 push על הזמנת אתר חדשה כל 60ש (גם כשהאפליקציה סגורה)
    scheduler.add_job(_orders_push_job, "interval", seconds=60, id="orders_push", max_instances=1)
    # שליחה מתוזמנת ("שלח בשעה X") — בדיקה כל 30ש, שולח מה שהגיע זמנו
    scheduler.add_job(_wa_scheduled_job, "interval", seconds=30, id="wa_scheduled", max_instances=1)
    # שינוי סטטוס הזמנה מתוזמן — בדיקה כל 30ש, מחיל מה שהגיע זמנו
    scheduler.add_job(_scheduled_status_job, "interval", seconds=30, id="scheduled_status", max_instances=1)
    # קליטת חשבוניות ממייל הקופה — כל 20 דק' (3 שעות השאירו קבלות באינבוקס חצי יום;
    # הסריקה זולה — 80 הודעות, רק חדשות מעובדות. כשל IMAP רגעי נסלח בסבב הבא הקרוב)
    scheduler.add_job(_invoice_capture_job, "interval", minutes=20, id="invoice_capture", max_instances=1)
    # catch-up בהפעלה: דפלוי תכוף מאפס את טיימר ה-3ש' → היום אף קליטה לא רצה. ריצה
    # קצרה אחרי כל הפעלה (אידמפוטנטית — רק חדשות) מבטיחה שלא נפספס יום שלם.
    scheduler.add_job(_invoice_capture_job, "date", id="invoice_capture_initial",
                      run_date=datetime.now() + timedelta(seconds=90))
    # backfill היסטוריית וואטסאפ — רץ רק בשעות שקטות (21:00-09:00 IL); resumable.
    # פייר בכל שעה בחלון; max_instances=1 → ריצה ארוכה אחת ללילה + התאוששות מ-restart.
    scheduler.add_job(_wa_backfill_job, "cron", hour="21-23,0-8", minute=10,
                      id="wa_backfill_nightly", max_instances=1, coalesce=True)
    # ניטור טוקן ConnectOp — מושבת 21/06/2026 (ניתוק מקונקטופ, "אנחנו עצמאים").
    # הוואטסאפ native, קונקטופ נסגר 30/06; ניטור הטוקן מיותר ורק יזרוק התראות-שווא
    # "הטוקן פג" כשהחשבון ימות. הפונקציה _token_watch_job נשארת אם נצטרך אי-פעם.
    # scheduler.add_job(_token_watch_job, "cron", id="token_watch", hour=9, minute=30, max_instances=1)
    # scheduler.add_job(_token_watch_job, "date", id="token_watch_initial", run_date=datetime.now() + timedelta(seconds=45))
    # keep-alive: שומר שירותי Render חינמיים ערים (נרדמים אחרי 15 דק' חוסר פעילות).
    # invoice-manager (Itzik) מריץ פולינג Gmail פנימי שמפסיק בשינה — הפינג מחליף את
    # ה-cron של GitHub Actions (שנחסם עם מכסת הדקות).
    if os.getenv("KEEPALIVE_URLS", "https://invoice-manager-tfqj.onrender.com").strip():
        scheduler.add_job(_keepalive_job, "interval", minutes=10, id="keepalive", max_instances=1)
    # מספור משימות Monday (שעתי) + סיכום פתוחות יומי (10:30 IL) — הועברו מ-GitHub Actions
    # ("Dvir Sentinel"), שהושבת 16/06 בגלל בעיית חיוב. תשתית always-on במקום חינם שביר.
    # עטוף ב-try כדי ש-import/תזמון בעייתי לעולם לא ימנע מה-worker לעלות.
    try:
        import dvir_tasks
        from zoneinfo import ZoneInfo as _ZI3
        scheduler.add_job(dvir_tasks.run_numberer, "interval", hours=1,
                          id="dvir_numberer", max_instances=1, coalesce=True)
        scheduler.add_job(dvir_tasks.run_summary, "cron", hour=10, minute=30,
                          timezone=_ZI3(cfg.TZ), id="dvir_summary",
                          max_instances=1, replace_existing=True)
        # סבב מספור ראשוני אחרי הפעלה (אידמפוטנטי) — לא לחכות שעה אחרי כל deploy.
        scheduler.add_job(dvir_tasks.run_numberer, "date", id="dvir_numberer_initial",
                          run_date=datetime.now() + timedelta(seconds=75))
        logger.info("registered dvir task numberer (hourly) + daily summary (10:30 IL)")
    except Exception as e:  # noqa: BLE001
        logger.warning("could not register dvir task jobs: %s", e)


@app.on_event("startup")
def _startup():
    db.init_db()
    logger.info("DB ready (%s)", "Postgres" if cfg.DATABASE_URL else "SQLite")
    # קמפיין ההרשמה המוקדמת הראשון — נזרע פעם אחת אם אינו קיים. עריכה שוטפת
    # ב-/preorder (הטקסטים חיים ב-DB, לא בקוד) — הזריעה לא דורסת שינויים.
    try:
        if not db.preorder_campaign_get("iphone-duo"):
            import seed_preorder_iphone_duo as _seed
            db.preorder_campaign_save(
                "iphone-duo", title="iPhone Duo", active=True,
                keywords="iphone duo,איפון דואו,אייפון דואו",
                intro=_seed.INTRO, steps=_seed.STEPS, outro=_seed.OUTRO,
                note="באנר 'בקרוב במלאי' → wa.me. השקה רשמית 23/10/2026.")
            logger.info("seeded preorder campaign: iphone-duo")
        else:
            # הוספת שאלת השם לקמפיין שכבר קיים (אסי, 14/10: "לא שאל לשמי").
            # ⛔ לא דורסים טקסטים שנערכו ב-/preorder — רק משלימים שאלה חסרה.
            _c = db.preorder_campaign_get("iphone-duo")
            if not any(st.get("id") == "name" for st in (_c.get("steps") or [])):
                import seed_preorder_iphone_duo as _seed
                _name_step = next(st for st in _seed.STEPS if st["id"] == "name")
                db.preorder_campaign_save("iphone-duo",
                                          steps=[_name_step] + list(_c["steps"]))
                logger.info("preorder: added conditional name step to iphone-duo")
    except Exception as e:  # noqa: BLE001 — זריעה לא חוסמת עלייה
        logger.warning("preorder seed skipped: %s", e)
    # ⚠️ תהליך חדש ⇒ אין סריקת זאפ רצה, בהגדרה. הדגל שנשאר מסריקה שנהרגה
    # באמצע (deploy) הציג "סריקה רצה" שעה שלמה והשאיר את הכפתור מושבת.
    try:
        # ⚠️ מנקים רק דגל **מת**, לא כל דגל. Render מרים מופע חדש בזמן
        # שהישן עדיין רץ (zero-downtime), והניקוי הגורף מחק את הדגל של
        # סריקה חיה — המסך הציג "אין סריקה", ואז מפעילים עוד אחת מעליה
        # ומכפילים את קצב הבקשות מול זאפ (28/07/2026).
        import json as _pj
        import zap_scan as _zs
        for _c in _zs.ZAP_CATS:
            _raw = db.sales_state_get(_zs._prog_key(_c))
            if not _raw:
                continue
            try:
                _b = _pj.loads(_raw).get("beat")
                _live = _b and (datetime.now() - datetime.fromisoformat(_b)).total_seconds() < 360
            except Exception:  # noqa: BLE001
                _live = False
            if _live:
                logger.info("zap: scan still alive on cat %s — leaving progress", _c)
                continue
            db.sales_state_set(_zs._prog_key(_c), "")
            logger.info("zap: cleared stale scan progress on startup (cat %s)", _c)
    except Exception as e:  # noqa: BLE001
        logger.warning("zap progress cleanup failed: %s", e)

    # ⚠️ חימום מטמוני זאפ ברקע. בניית מפת האטריביוטים לוקחת ~88 שניות, ובלי
    # החימום היא נופלת על **הלחיצה הראשונה של אסי** אחרי כל deploy — הוא ראה
    # ספינר של יותר משלוש דקות (28/07/2026). ת'רד נפרד כדי לא לעכב את העלייה.
    def _zap_warm():
        try:
            import zap_price
            zap_price._term_slugs(*zap_price._wc())
            zap_price._shadow_map_cached()
            logger.info("zap: caches warmed")
        except Exception as e:  # noqa: BLE001
            logger.warning("zap warm failed: %s", e)

    import threading as _th
    _th.Thread(target=_zap_warm, name="zap-warm", daemon=True).start()
    # פיתוח מקומי: DISABLE_BACKGROUND_JOBS=1 מכבה את כל עבודות הרקע.
    if os.getenv("DISABLE_BACKGROUND_JOBS", "").strip() in ("1", "true", "yes"):
        logger.warning("background jobs DISABLED (DISABLE_BACKGROUND_JOBS)")
        return
    scheduler.start()   # תמיד — גם במצב web (לטריגרים חד-פעמיים מ-endpoints, כמו תשלום)
    if not _RUN_JOBS:
        logger.info("WEB mode — recurring jobs run in the separate worker service")
        return
    register_recurring_jobs()
    try:
        poller.poll_once()   # סבב ראשוני קצר כדי שהלוח לא יהיה ריק בהפעלה
    except Exception as e:  # noqa: BLE001
        logger.warning("initial poll failed: %s", e)


@app.on_event("shutdown")
def _shutdown():
    if scheduler.running:
        scheduler.shutdown(wait=False)


# ──────────────────────────────────────────────────────────────
# API
# ──────────────────────────────────────────────────────────────
def _require_admin(x_admin_key: Optional[str] = Header(None)):
    """הגנת קונסולת הניהול. אם ADMIN_PASSWORD ריק — פתוח (פיתוח)."""
    if not cfg.ADMIN_PASSWORD or _current_user() is not None:
        return
    if (x_admin_key or "") != cfg.ADMIN_PASSWORD:
        raise HTTPException(401, "admin auth required")


def _admin_key_ok(x_admin_key) -> bool:
    """סיסמה משותפת נכונה, או משתמש מחובר (נבדק כבר ב-_user_auth_mw)."""
    return (not cfg.ADMIN_PASSWORD) or (x_admin_key or "") == cfg.ADMIN_PASSWORD \
        or _current_user() is not None


def _require_admin_or_bridge(x_admin_key, x_bridge_key):
    """מנהל (סיסמה) **או** גשר אורי/אלה (URI_BRIDGE_KEY). אלה רצה כשירות Render נפרד
    (uri-bridge) שאין לו ADMIN_PASSWORD ב-env, אבל כן יש לו URI_BRIDGE_KEY — כך שהיא
    יכולה לתזמן מענה מבלי לקבל גישת אדמין מלאה."""
    if _admin_key_ok(x_admin_key):
        return
    if URI_BRIDGE_KEY and (x_bridge_key or "") == URI_BRIDGE_KEY:
        return
    raise HTTPException(401, "admin or bridge key required")


def _actor_name(x_admin_key, x_device_token) -> str:
    """מי ביצע את הפעולה — משתמש מחובר, קונסולה או מכשיר סניף מאושר (לתיעוד)."""
    u = _current_user()
    if u is not None:   # 13/10/2026: כניסה אישית — השם האמיתי במקום "קונסולת ניהול"
        return u.get("name") or u.get("username") or "משתמש"
    if cfg.ADMIN_PASSWORD and (x_admin_key or "") == cfg.ADMIN_PASSWORD:
        return "קונסולת ניהול"
    d = db.device_get(x_device_token or "") if x_device_token else None
    if d:
        nm = (d.get("name") or "").strip()
        bh = (d.get("branch_hint") or "").strip()
        return f"{nm} ({bh})" if nm and bh else (nm or bh or "מכשיר מאושר")
    return ""


def _require_admin_or_device(x_admin_key, x_device_token):
    """גישה למנהל (סיסמה) או למכשיר סניף מאושר — לפיצ'רים שפתוחים לסניפים
    (מלאי חי, בקשת משיכה). הניהול המלא נשאר בסיסמה בלבד."""
    if not cfg.ADMIN_PASSWORD or (x_admin_key or "") == cfg.ADMIN_PASSWORD or _current_user() is not None:
        return
    d = db.device_get(x_device_token or "") if x_device_token else None
    if d and d.get("status") == "approved":
        return
    raise HTTPException(401, "admin or approved device required")


def _caller_device(x_admin_key, x_device_token):
    """כמו _require_admin_or_device, אבל מחזיר זהות: None=מנהל, dict=מכשיר סניפי."""
    if not cfg.ADMIN_PASSWORD or (x_admin_key or "") == cfg.ADMIN_PASSWORD or _current_user() is not None:
        return None
    d = db.device_get(x_device_token or "") if x_device_token else None
    if d and d.get("status") == "approved":
        return d
    raise HTTPException(401, "admin or approved device required")


def _device_branch(d) -> str:
    """הסניף הנעול של מכשיר. מכשיר ותיק בלי נעילה — מאמץ חד-פעמית את הסניף שנרשם."""
    locked = (d.get("branch_locked") or "").strip()
    if not locked:
        locked = (d.get("branch_hint") or "").strip()
        if locked:
            db.device_set_locked(d["token"], locked)
    return locked


@app.get("/health")
def health():
    return {"ok": True, "stats": db.stats()}


# ── WhatsApp Cloud API webhook (פרויקט ניתוק קונקטופ, שלב 1 — קבלה ישירה ממטא) ──
# רדום עד שמפנים את override_callback_uri אלינו ב-Meta. ציבורי (מטא קוראת לו);
# אבטחה דרך verify-token (GET) + חתימת HMAC (POST).
@app.get("/api/wa/webhook")
def wa_webhook_verify(request: Request):
    p = request.query_params
    expect = os.getenv("META_WEBHOOK_VERIFY_TOKEN", "").strip()
    if p.get("hub.mode") == "subscribe" and expect and p.get("hub.verify_token") == expect:
        return PlainTextResponse(p.get("hub.challenge") or "")
    raise HTTPException(403, "verify failed")


_HANDLED_WAMIDS = set()   # מניעת כפילות: מטא שולחת webhook שוב כשהתגובה איטית


def _typing_keepalive(wamid, stop_evt, max_seconds=150):
    """שומר על חיווי ההקלדה *חי* לכל אורך עיבוד הבוט. חיווי מטא פג אחרי ~25 שניות,
    אז כשהבוט עובד זמן רב (מנוע חיפוש → אורי → API) הלקוח רואה 'דממה'. כאן משדרים
    את החיווי מחדש כל 20 שניות עד שהבוט מסיים (stop_evt) או עד תקרה — כך הלקוח תמיד
    רואה שמשהו קורה בצד השני, בכל סיטואציה."""
    import wa
    waited = 0
    while waited < max_seconds:
        try:
            wa.send_typing(wamid)
        except Exception:  # noqa: BLE001
            pass
        if stop_evt.wait(8):       # רענון כל 8ש (החיווי פג אחרי ~25ש) — בלי פערים
            return
        waited += 8


def _dispatch_bot(bot_sender, inb):
    """ריצת הבוט ברקע — כדי שה-webhook יחזיר 200 מיד (מונע retry של מטא וכפילות)."""
    import threading
    wamid = inb[4] if len(inb) > 4 else ""
    stop_evt = threading.Event()
    if wamid:                      # חיווי הקלדה רציף לכל אורך העיבוד (לא רק 25ש)
        threading.Thread(target=_typing_keepalive, args=(wamid, stop_evt),
                         daemon=True).start()
    try:
        import wa_bot
        wa_bot.handle(bot_sender, inb[1], inb[2] or "text",
                      reply_id=(inb[3] if len(inb) > 3 else ""),
                      wamid=wamid)
    except Exception as e:  # noqa: BLE001
        logger.warning("wa bot dispatch failed: %s", e)
    finally:
        stop_evt.set()             # עוצר את חיווי ההקלדה ברגע שיש תשובה


@app.post("/api/wa/webhook")
async def wa_webhook_recv(request: Request, background: BackgroundTasks):
    raw = await request.body()
    import wa_webhook
    sig = request.headers.get("x-hub-signature-256", "")
    # שלב 6 (גלגול בטוח): אם השולח ב-BOT_WHITELIST → הבוט ה-native מטפל בו, ולכן
    # *לא* מעבירים לקונקטופ (אחרת הלקוח יקבל שתי תשובות). כל שאר הלקוחות —
    # מועברים לקונקטופ כרגיל. כל פעולה כאן עטופה ב-try; כשל → ברירת מחדל בטוחה
    # (מעבירים לקונקטופ), כך שלקוחות אמיתיים לעולם לא מושפעים.
    bot_sender = None
    try:
        import wa_bot
        snd = wa_webhook.extract_sender(raw)
        if snd and wa_bot.enabled_for(snd):
            bot_sender = snd
    except Exception:  # noqa: BLE001
        bot_sender = None
    if not bot_sender:
        wa_webhook.forward_to_connectop(raw, sig)
    # העיבוד והשמירה שלנו — רק על חתימה תקפה (מגן על החנות שלנו, לא על קונקטופ).
    if wa_webhook.verify_signature(raw, sig):
        try:
            wa_webhook.process(raw)
        except Exception as e:  # noqa: BLE001
            logger.warning("wa webhook process failed: %s", e)
        if bot_sender:                       # הבוט ה-native — רק לשולח whitelisted
            try:
                inb = wa_webhook.extract_inbound(raw)
                if inb and inb[1] is not None:
                    wamid = inb[4] if len(inb) > 4 else ""
                    if wamid and wamid in _HANDLED_WAMIDS:
                        pass                     # אותה הודעה כבר טופלה (retry) — דילוג
                    else:
                        if wamid:
                            _HANDLED_WAMIDS.add(wamid)
                            if len(_HANDLED_WAMIDS) > 800:
                                _HANDLED_WAMIDS.clear()
                        # ריצה ברקע → 200 מיידי, בלי retry מצד מטא
                        background.add_task(_dispatch_bot, bot_sender, inb)
            except Exception as e:  # noqa: BLE001
                logger.warning("wa bot dispatch failed: %s", e)
    else:
        logger.warning("wa webhook bad signature — הועבר לקונקטופ, דילגנו על שמירה מקומית")
    return {"ok": True}


@app.get("/api/wa/media")
def wa_media(wamid: str, t: Optional[str] = None, x_admin_key: Optional[str] = Header(None)):
    """מדיה: היסטורי → redirect ל-CDN של ChatRace; חי (מטא) → גיבוי שלנו או הורדה
    ממטא (ומגבה תוך כדי). אימות: כותרת ניהול **או** טוקן חתום ב-?t= (כדי ש-<img>
    יוכל לטעון בלי כותרת)."""
    import wa
    if not (t and wa.media_token(wamid) == t):
        _require_admin(x_admin_key)
    if wamid.startswith("sv:"):  # מדיה שמורה (הועלתה ידנית) — ישירות מהגיבוי
        blob = db.wa_media_blob_get(wamid)
        if not blob:
            raise HTTPException(404, "מדיה שמורה לא נמצאה")
        from fastapi.responses import Response
        return Response(blob[1], media_type=blob[0] or "application/octet-stream",
                        headers={"Cache-Control": "private, max-age=86400"})
    m = db.wa_msg_get(wamid)
    if not m:
        raise HTTPException(404, "הודעה לא נמצאה")
    if m.get("media_url"):
        from fastapi.responses import RedirectResponse
        return RedirectResponse(m["media_url"])
    try:
        content, mime = wa.serve_media(wamid)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)[:200])
    from fastapi.responses import Response
    return Response(content, media_type=mime,
                    headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/admin/wa/store-stats")
def wa_store_stats(x_admin_key: Optional[str] = Header(None)):
    """כמה הודעות כבר נאספו בחנות העצמאית — לניטור שלב הקבלה."""
    _require_admin(x_admin_key)
    import wa_backfill
    return {"messages": db.wa_msg_count(), "backfill": wa_backfill.progress()}


def _wa_backfill_job():
    try:
        import wa_backfill
        wa_backfill.run()
    except Exception as e:  # noqa: BLE001
        logger.warning("wa_backfill failed: %s", e)


@app.post("/api/admin/wa/backfill")
def wa_backfill_start(x_admin_key: Optional[str] = Header(None)):
    """מפעיל ידנית שאיבת היסטוריה (resumable; עוצר לבד בשעות מענה 09-21 IL)."""
    _require_admin(x_admin_key)
    db.sales_state_set("wa_backfill_stop", "0")
    scheduler.add_job(_wa_backfill_job, "date", id="wa_backfill_manual", max_instances=1,
                      replace_existing=True)
    return {"started": True}


# ── רענון אוטומטי אחרי שינוי מחיר ────────────────────────────────────
# ⚠️ למה זה קיים: עמודי העיצוב החדש **אפויים** ומתרעננים פעם ביום, ולכן כל
# עדכון מחיר לא הופיע עד הריצה הבאה — אסי ביקש רענון ידני שלוש פעמים בשבוע
# אחד (09/2026). התהליך: ווקומרס מודיע על שינוי מחיר → מסמנים "מלוכלך" →
# ⏳ המתנה עד שהשקט נמשך CATALOG_QUIET_SEC (עריכה מרוכזת של 30 מוצרים =
#   ריצה אחת ולא 30) → הענן מרענן דף בית + עמודי רשימה, והמק מושך את
#   עמודי הקטגוריה (הם נבנים שם, לא כאן).
CATALOG_QUIET_SEC = 300          # שקט נדרש לפני רענון
CATALOG_MAX_WAIT_SEC = 1800      # לא לחכות לנצח אם מעדכנים ברצף


def _catalog_mark_dirty(pid: int = 0) -> dict:
    now = datetime.now().isoformat()
    st = db.setting_get("catalog_dirty_since") or now
    ids = [x for x in (db.setting_get("catalog_dirty_ids") or "").split(",") if x]
    if pid and str(pid) not in ids:
        ids = (ids + [str(pid)])[-50:]
    db.setting_set("catalog_dirty_since", st, "wc")
    db.setting_set("catalog_dirty_last", now, "wc")
    db.setting_set("catalog_dirty_ids", ",".join(ids), "wc")
    return {"since": st, "last": now, "products": len(ids)}


@app.post("/api/admin/catalog/price-changed")
def catalog_price_changed(request: Request, product: int = 0,
                          x_admin_key: Optional[str] = Header(None),
                          x_gm_token: Optional[str] = Header(None)):
    """ווקומרס מודיע שמחיר השתנה. מסמן בלבד — הרענון עצמו מושהה (debounce).

    אימות: מפתח מנהל **או** טוקן ייעודי (`catalog_hook_token`), כדי שסניפט
    בוורדפרס לא יחזיק את סיסמת המנהל."""
    tok = db.setting_get("catalog_hook_token")
    ok = (cfg.ADMIN_PASSWORD and x_admin_key == cfg.ADMIN_PASSWORD) or \
         (tok and x_gm_token == tok)
    if not ok:
        raise HTTPException(401, "bad token")
    return {"ok": True, **_catalog_mark_dirty(product)}


@app.post("/api/admin/catalog/hook-token")
def catalog_hook_token(rotate: int = 0, x_admin_key: Optional[str] = Header(None)):
    """הטוקן שהסניפט בוורדפרס מזדהה איתו. נוצר פעם אחת; rotate=1 מחליף אותו
    (ואז צריך לעדכן גם את הסניפט)."""
    _require_admin(x_admin_key)
    tok = db.setting_get("catalog_hook_token")
    if not tok or rotate:
        tok = uuid.uuid4().hex
        db.setting_set("catalog_hook_token", tok, "admin")
    return {"token": tok}


@app.get("/api/admin/catalog/dirty")
def catalog_dirty(claim: int = 0, x_admin_key: Optional[str] = Header(None)):
    """המק שואל "יש מה לבנות?". claim=1 מנקה את הדגל ולוקח אחריות על הריצה.

    ⚠️ מחזיר dirty רק אחרי שהשקט נמשך — אחרת עריכה מרוכזת הייתה מפילה
    בנייה מקומית על כל מוצר בנפרד."""
    _require_admin(x_admin_key)
    since = db.setting_get("catalog_dirty_since")
    last = db.setting_get("catalog_dirty_last")
    if not since:
        return {"dirty": False}
    quiet = _catalog_quiet_for(last)
    waited = _catalog_quiet_for(since)
    ready = quiet >= CATALOG_QUIET_SEC or waited >= CATALOG_MAX_WAIT_SEC
    out = {"dirty": bool(ready), "pending": True, "since": since,
           "quiet_sec": int(quiet), "products": len(
               [x for x in (db.setting_get("catalog_dirty_ids") or "").split(",") if x])}
    if ready and claim:
        for k in ("catalog_dirty_since", "catalog_dirty_last", "catalog_dirty_ids"):
            db.setting_set(k, "", "claim")
        db.setting_set("catalog_claimed_at", datetime.now().isoformat(), "claim")
    return out


def _catalog_quiet_for(ts: str) -> float:
    if not ts:
        return 1e9
    try:
        return (datetime.now() - datetime.fromisoformat(ts)).total_seconds()
    except ValueError:
        return 1e9


def _catalog_auto_job():
    """מרענן בענן את מה שהענן יודע לבנות: דף הבית ועמודי הרשימה.
    עמודי הקטגוריה נבנים במק — הוא מושך אותם דרך /catalog/dirty."""
    try:
        since = db.setting_get("catalog_dirty_since")
        if not since:
            return
        last = db.setting_get("catalog_dirty_last")
        if _catalog_quiet_for(last) < CATALOG_QUIET_SEC and \
           _catalog_quiet_for(since) < CATALOG_MAX_WAIT_SEC:
            return                       # עדיין עורכים — מחכים לשקט
        if db.setting_get("catalog_cloud_done_for") == since:
            return                       # כבר רוענן על אותו אירוע
        n = len([x for x in (db.setting_get("catalog_dirty_ids") or "").split(",") if x])
        logger.info("catalog auto-refresh: %d product(s) changed since %s", n, since)
        try:
            _home_refresh_job()
        except Exception as e:           # noqa: BLE001
            logger.warning("catalog auto: home refresh failed: %s", e)
        try:
            _special_refresh_job()       # עמודי רבי-מכר / מבצעים / חדש
        except Exception as e:           # noqa: BLE001
            logger.warning("catalog auto: special refresh failed: %s", e)
        db.setting_set("catalog_cloud_done_for", since, "auto")
        db.setting_set("catalog_cloud_done_at", datetime.now().isoformat(), "auto")
    except Exception as e:               # noqa: BLE001
        logger.warning("catalog auto job failed: %s", e)


@app.post("/api/admin/home/refresh")
def home_refresh_now(x_admin_key: Optional[str] = Header(None)):
    """רענון ידני של דף הבית (רבי-מכר 60י'/מבצעים/חדש → עמוד 48664)."""
    _require_admin(x_admin_key)
    return _home_refresh_job()


# ── 💲 מחירי מתחרים (KSP / מחסני חשמל) — איסוף מהדפדפן של עובד דרך תוסף Chrome ──
@app.get("/competitors")
def competitors_page():
    p = os.path.join(_static_dir, "competitors.html")
    if os.path.exists(p):
        return FileResponse(p, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


@app.get("/api/competitors/state")
def competitors_state(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import competitor_prices as _cp
    try:
        calc = json_mod.loads(db.setting_get("cmp_last_calc") or "{}")
    except Exception:  # noqa: BLE001
        calc = {}
    return {"sources": _cp.sources(), "chains": _cp.CHAINS, "fresh": _cp.freshness(),
            "counts": {ch: len(_cp.chain_data(ch).get("items", [])) for ch in _cp.CHAINS},
            "calc": calc, "overrides": _cp.overrides(),
            "hamilton_last_run": db.sales_state_get("hamilton_last_run")}


class CmpSourcesIn(BaseModel):
    sources: list


@app.post("/api/competitors/sources")
def competitors_sources(body: CmpSourcesIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import competitor_prices as _cp
    u = _current_user() or {}
    return {"sources": _cp.set_sources(body.sources, by=u.get("name") or "console")}


class CmpApproveIn(BaseModel):
    wc_id: int
    price: float


@app.post("/api/competitors/approve")
def competitors_approve(body: CmpApproveIn, x_admin_key: Optional[str] = Header(None)):
    """אישור ידני של מחיר שנעצר בהגנת הקפיצה (40%). נשמר לפי מוצר+מחיר — אם המחיר
    המחושב ישתנה שוב, ההגנה חוזרת לפעול. מפעיל סנכרון מיד."""
    _require_admin(x_admin_key)
    try:
        ap = json_mod.loads(db.setting_get("cmp_approved") or "{}")
    except Exception:  # noqa: BLE001
        ap = {}
    ap[str(body.wc_id)] = body.price
    u = _current_user() or {}
    db.setting_set("cmp_approved", json_mod.dumps(ap), u.get("name") or "console")
    import threading as _th
    _th.Thread(target=_hamilton_sync_job, daemon=True).start()
    return {"ok": True}


@app.post("/api/competitors/recalc")
def competitors_recalc(x_admin_key: Optional[str] = Header(None)):
    """חישוב מחדש גם כשחלק מהמקורות לא דיווחו (הסנכרון האוטומטי רץ רק כשכולם דיווחו)."""
    _require_admin(x_admin_key)
    import threading as _th
    _th.Thread(target=_hamilton_sync_job, daemon=True).start()
    return {"ok": True}


class CmpOverrideIn(BaseModel):
    wc_id: int
    chain: str
    value: Optional[str] = None


@app.post("/api/competitors/override")
def competitors_override(body: CmpOverrideIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import competitor_prices as _cp
    if body.chain not in _cp.CHAINS:
        raise HTTPException(400, "רשת לא מוכרת")
    u = _current_user() or {}
    _cp.set_override(body.wc_id, body.chain, body.value, by=u.get("name") or "console")
    import threading as _th
    _th.Thread(target=_hamilton_sync_job, daemon=True).start()
    return {"ok": True}


@app.post("/api/competitors/run/start")
def competitors_run_start(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import competitor_prices as _cp
    u = _current_user() or {}
    r = _cp.start_run(by=u.get("name") or "console")
    r["api"] = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    return r


@app.get("/api/competitors/run/{token}")
def competitors_run_status(token: str, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import competitor_prices as _cp
    return _cp.run_status(token) or {}


class CmpIngestIn(BaseModel):
    token: str
    source_id: str
    items: list
    page_url: Optional[str] = ""


@app.post("/api/competitors/ingest")
def competitors_ingest(body: CmpIngestIn):
    """נקרא מתוסף ה-Chrome (בלי סיסמה) — מאומת ע"י טוקן ריצה חד-פעמי שהונפק ב-run/start."""
    import competitor_prices as _cp
    try:
        r = _cp.ingest(body.token, body.source_id, body.items, body.page_url or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    if r.get("done"):
        import threading as _th
        _th.Thread(target=_hamilton_sync_job, daemon=True).start()
    return r


def _competitors_reminder_job():
    """תזכורת יומית: אם מחירי המתחרים לא נסרקו ב-20 השעות האחרונות."""
    try:
        import time as _t
        import competitor_prices as _cp
        fr = _cp.freshness()
        old = [(_cp.CHAINS[ch], ts) for ch, ts in fr.items() if _t.time() - (ts or 0) > 20 * 3600]
        if not old:
            return
        base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
        _tg_admin("💲 <b>מחירי מתחרים</b> לא עודכנו היום ("
                  + ", ".join(n for n, _ in old) + ").\n"
                  f"לחיצה אחת: <a href=\"{base}/competitors\">סנכרן מחירי מתחרים</a> "
                  "(מהמחשב שבו מותקן התוסף).")
    except Exception as e:  # noqa: BLE001
        logger.warning("competitors reminder: %s", e)


@app.post("/api/admin/hamilton/sync")
def hamilton_sync_now(x_admin_key: Optional[str] = Header(None)):
    """סנכרון ידני מחיר+מלאי מול המילטון (אותה ריצה של הג'וב כל 15 דק׳)."""
    _require_admin(x_admin_key)
    return _hamilton_sync_job()


@app.post("/api/admin/special/refresh")
def special_refresh_now(x_admin_key: Optional[str] = Header(None)):
    """רענון ידני של עמודי הרשימה המלאים (best-sellers/deals/new-arrivals)."""
    _require_admin(x_admin_key)
    return _special_refresh_job()


@app.post("/api/admin/wa/backfill/stop")
def wa_backfill_stop(x_admin_key: Optional[str] = Header(None)):
    """עצירה ידנית — הריצה תיעצר בשיחה הבאה (resumable; ממשיכה בלילה הבא)."""
    _require_admin(x_admin_key)
    db.sales_state_set("wa_backfill_stop", "1")
    return {"stopping": True}


# ── קריאה עצמאית (שלב 3) — endpoints בדיקה מול החנות שלנו, בלי לגעת בקריאה החיה ──
@app.get("/api/admin/wa/conversations-native")
def wa_conversations_native(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    return {"conversations": wa.list_conversations_native()}


@app.get("/api/admin/wa/thread-native/{phone}")
def wa_thread_native(phone: str, limit: int = 80, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    return wa.get_thread_native(phone, limit=limit)


@app.get("/api/config")
def app_config():
    """דגלים ל-frontend: האם הניהול דורש סיסמה."""
    return {"admin_required": bool(cfg.ADMIN_PASSWORD),
            "admin_branch_id": cfg.ADMIN_BRANCH_ID}


class AdminLogin(BaseModel):
    password: str


@app.post("/api/admin/login")
def admin_login(body: AdminLogin, request: Request):
    if cfg.ADMIN_PASSWORD and body.password == cfg.ADMIN_PASSWORD and _from_browser(request) \
            and _legacy_ui_blocked():
        raise HTTPException(403, "הסיסמה המשותפת בוטלה — יש להיכנס עם שם משתמש וסיסמה אישיים")
    if not cfg.ADMIN_PASSWORD or body.password == cfg.ADMIN_PASSWORD:
        return {"ok": True}
    raise HTTPException(401, "wrong password")


# ── 👤 כניסה אישית וניהול משתמשים (13/10/2026) ──
class UserLoginIn(BaseModel):
    username: str
    password: str


_LOGIN_FAILS: dict = {}   # (username|ip) → [count, first_ts] — הגנה מניחוש סיסמאות


def _user_public(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "name": u["name"], "role": u["role"],
            "perms": _perms.clean_perms(u["perms"]) if u["role"] != "owner" else sorted(_perms.ALL_KEYS),
            "active": u["active"], "last_login": u.get("last_login")}


@app.post("/api/auth/login")
def auth_login(body: UserLoginIn, request: Request):
    """כניסה אישית. עובד (לא בעלים) — רק ממכשיר מאושר (X-Device-Token)."""
    import time as _tm
    ip = _client_ip(request)
    key = f"{(body.username or '').strip().lower()}|{ip}"
    n, t0 = _LOGIN_FAILS.get(key, [0, _tm.time()])
    if n >= 5 and _tm.time() - t0 < 600:
        raise HTTPException(429, "יותר מדי ניסיונות. נסה שוב בעוד 10 דקות.")
    u = db.user_get_by_username(body.username)
    if not u or not db.pw_check(body.password or "", u.get("pw_hash") or ""):
        if _tm.time() - t0 >= 600:
            n, t0 = 0, _tm.time()
        _LOGIN_FAILS[key] = [n + 1, t0]
        raise HTTPException(401, "שם משתמש או סיסמה שגויים")
    if not u["active"]:
        raise HTTPException(403, "המשתמש חסום. פנה לאסי או לאודי.")
    dtok = request.headers.get("x-device-token") or ""
    if u["role"] != "owner":
        d = db.device_get(dtok) if dtok else None
        if not d or d.get("status") != "approved":
            raise HTTPException(403, "המכשיר הזה לא מאושר לכניסה. פנה לאסי או לאודי.")
    _LOGIN_FAILS.pop(key, None)
    token = db.session_create(u["id"], dtok)
    return {"ok": True, "token": token, "user": _user_public(u)}


@app.post("/api/auth/logout")
def auth_logout(x_user_token: Optional[str] = Header(None)):
    if x_user_token:
        db.session_delete(x_user_token)
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(x_user_token: Optional[str] = Header(None)):
    u, _ = db.session_user(x_user_token or "")
    if not u:
        raise HTTPException(401, "לא מחובר")
    return {"user": _user_public(u), "catalog": _perms.catalog()}


class PwChangeIn(BaseModel):
    old: str
    new: str


@app.post("/api/auth/password")
def auth_password(body: PwChangeIn, x_user_token: Optional[str] = Header(None)):
    u, _ = db.session_user(x_user_token or "")
    if not u:
        raise HTTPException(401, "לא מחובר")
    if not db.pw_check(body.old or "", u.get("pw_hash") or ""):
        raise HTTPException(400, "הסיסמה הנוכחית שגויה")
    if len(body.new or "") < 6:
        raise HTTPException(400, "סיסמה חייבת להיות לפחות 6 תווים")
    db.user_set_password(u["id"], body.new)
    return {"ok": True}


def _require_owner(x_admin_key):
    """ניהול משתמשים: בעלים מחובר, או הסיסמה המשותפת (לאתחול — יצירת המשתמש הראשון)."""
    u = _current_user()
    if u is not None:
        if u["role"] != "owner":
            raise HTTPException(403, "רק בעלים מנהלים משתמשים")
        return
    _require_admin(x_admin_key)


class UserIn(BaseModel):
    username: str
    name: str
    password: str
    role: str = "user"
    perms: list = []


class UserPatch(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    perms: Optional[list] = None
    active: Optional[bool] = None


@app.get("/api/admin/users")
def admin_users_list(x_admin_key: Optional[str] = Header(None)):
    _require_owner(x_admin_key)
    out = []
    for u in db.users_list():
        pu = _user_public(u)
        pu["sessions"] = len(db.sessions_for_user(u["id"]))
        out.append(pu)
    return {"users": out, "catalog": _perms.catalog()}


@app.post("/api/admin/users")
def admin_users_create(body: UserIn, x_admin_key: Optional[str] = Header(None)):
    _require_owner(x_admin_key)
    import re as _reu
    un = (body.username or "").strip().lower()
    if not _reu.fullmatch(r"[a-z0-9._-]{3,30}", un):
        raise HTTPException(400, "שם משתמש: 3-30 תווים, אותיות באנגלית/ספרות/נקודה/קו")
    if db.user_get_by_username(un):
        raise HTTPException(400, "שם המשתמש תפוס")
    if len(body.password or "") < 6:
        raise HTTPException(400, "סיסמה חייבת להיות לפחות 6 תווים")
    if not (body.name or "").strip():
        raise HTTPException(400, "חסר שם")
    role = "owner" if body.role == "owner" else "user"
    u = db.user_create(un, body.name, body.password, role, _perms.clean_perms(body.perms))
    return {"ok": True, "user": _user_public(u)}


@app.put("/api/admin/users/{uid}")
def admin_users_update(uid: int, body: UserPatch, x_admin_key: Optional[str] = Header(None)):
    _require_owner(x_admin_key)
    u = db.user_get(uid)
    if not u:
        raise HTTPException(404, "המשתמש לא נמצא")
    role = None if body.role is None else ("owner" if body.role == "owner" else "user")
    losing_owner = u["role"] == "owner" and u["active"] and (role == "user" or body.active is False)
    if losing_owner and db.users_owner_count() <= 1:
        raise HTTPException(400, "אי אפשר להסיר את הבעלים האחרון — אחרת אף אחד לא יוכל לנהל משתמשים")
    u = db.user_update(uid, name=(body.name or None), role=role,
                       perms=(None if body.perms is None else _perms.clean_perms(body.perms)),
                       active=body.active)
    if body.active is False:
        db.sessions_delete_for_user(uid)   # חסימה = ניתוק מיידי מכל המכשירים
    return {"ok": True, "user": _user_public(u)}


class PwResetIn(BaseModel):
    password: str


@app.post("/api/admin/users/{uid}/password")
def admin_users_reset_pw(uid: int, body: PwResetIn, x_admin_key: Optional[str] = Header(None)):
    """שחזור סיסמה למשתמש ששכח — הבעלים קובע סיסמה חדשה. מנתק את כל הסשנים."""
    _require_owner(x_admin_key)
    if not db.user_get(uid):
        raise HTTPException(404, "המשתמש לא נמצא")
    if len(body.password or "") < 6:
        raise HTTPException(400, "סיסמה חייבת להיות לפחות 6 תווים")
    db.user_set_password(uid, body.password)
    n = db.sessions_delete_for_user(uid)
    return {"ok": True, "sessions_closed": n}


@app.get("/api/admin/legacy-key")
def legacy_key_state(x_admin_key: Optional[str] = Header(None)):
    _require_owner(x_admin_key)
    import time as _tm
    _LEGACY_UI["ts"] = 0
    now = _tm.time()
    devs = []
    for tok, v in sorted(_LEGACY_SEEN.items(), key=lambda kv: -kv[1]["ts"]):
        if now - v["ts"] > 3600:
            continue
        d = db.device_get(tok) if tok != "?" else None
        br = (d and _device_branch(d)) or v.get("branch") or ""
        devs.append({"name": (d or {}).get("name") or "מכשיר לא רשום",
                     "branch": cfg.BRANCHES.get(int(br), br) if str(br).isdigit() else br,
                     "admin_branch": str(br) == str(cfg.ADMIN_BRANCH_ID),
                     "ago": int(now - v["ts"])})
    return {"blocked": _legacy_ui_blocked(), "devices": devs, "watch_sec": int(now - _BOOT_TS)}


class LegacyKeyIn(BaseModel):
    blocked: bool


@app.post("/api/admin/legacy-key")
def legacy_key_set(body: LegacyKeyIn):
    """חסימה/החזרה של הסיסמה המשותפת בדפדפנים. רק בעלים בכניסה אישית — כך מי שחוסם
    כבר הוכיח שהכניסה האישית שלו עובדת, ואי אפשר לנעול את כולם בחוץ."""
    u = _current_user()
    if u is None or u["role"] != "owner":
        raise HTTPException(403, "רק בעלים בכניסה אישית יכול לשנות את זה")
    db.setting_set("legacy_ui_blocked", "1" if body.blocked else "0", by=u["name"])
    import time as _tm
    _LEGACY_UI.update(off=bool(body.blocked), ts=_tm.time())
    try:
        _tg_admin(("🔒" if body.blocked else "🔓") + f" <b>הסיסמה המשותפת {'נחסמה' if body.blocked else 'הוחזרה'} בדפדפנים</b> — ע\"י {u['name']}")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "blocked": bool(body.blocked)}


@app.post("/api/admin/users/{uid}/logout-all")
def admin_users_logout_all(uid: int, x_admin_key: Optional[str] = Header(None)):
    _require_owner(x_admin_key)
    return {"ok": True, "sessions_closed": db.sessions_delete_for_user(uid)}


# ── 💬 צ'אט צוות פנימי (13/10/2026) ──
# חדר אחד לכל המשתמשים. כל הודעה = מי כתב + מתי (תיעוד מלא, מחיקה רכה בלבד).
# תיוג (@) → push למכשירים של המתויג. קבצים/תמונות ב-wa_media_blob ('chat:<uid>'),
# מוגשים בקישור חתום כדי ש-<img> יטען בלי כותרות. דורש כניסה אישית — הסיסמה
# המשותפת לא מזהה מי כותב.
_CHAT_MAX_FILE = 15 * 1024 * 1024


def _chat_user():
    u = _current_user()
    if u is None:
        raise HTTPException(401, "צ'אט הצוות דורש כניסה אישית (שם משתמש וסיסמה)")
    return u


def _chat_out(m: dict) -> dict:
    import wa
    d = {k: m.get(k) for k in ("id", "user_id", "user_name", "text", "mentions", "attach_name",
                               "attach_mime", "attach_size", "wa_phone", "reply_to", "ts",
                               "topic_id", "system", "likes", "edited_at")}
    if m.get("deleted"):
        d.update(text="", attach_name="", attach_mime="", attach_size=0, wa_phone="", deleted=True)
    elif m.get("attach_key"):
        uid = m["attach_key"].split(":", 1)[-1]
        d["attach_url"] = f"/api/chat/file/{uid}?t={wa.media_token(m['attach_key'])}"
    return d


_TOPIC_KINDS = {"question": "שאלה", "request": "בקשה", "task": "משימה", "update": "עדכון", "invoice": "חשבונית ספק"}
# סטטוסים בסגנון Monday (14/10): כל מה שאינו done = פתוח לעניין רשימות/מונים
_TOPIC_STATUS = {"open": "פתוח", "working": "בעבודה", "waiting": "ממתין לתשובה", "done": "טופל"}


def _chat_visible(u):
    """נושאים שהמשתמש רשאי לראות: בעלים — הכל (None); עובד — רק מה שהוא מעורב בו."""
    return None if u["role"] == "owner" else db.topics_involving(u["id"])


def _chat_unread(u, vis="?"):
    """לא-נקראו: by_topic לכל מה שגלוי; המונה הכללי רק על מה שהמשתמש מעורב בו."""
    if vis == "?":
        vis = _chat_visible(u)
    counted = db.topics_involving(u["id"]) if vis is None else None
    return db.chat_unread(u["id"], vis, counted)


def _chat_topic_for(u, tid):
    """נושא לפי מזהה, רק אם מותר למשתמש לראות אותו (אחרת 404 — לא חושפים שקיים)."""
    t = db.topic_get(tid) if tid else None
    vis = _chat_visible(u) if t else None
    if tid and (not t or (vis is not None and int(tid) not in vis)):
        raise HTTPException(404, "הנושא לא נמצא")
    return t


def _owner_ids() -> set:
    return {x["id"] for x in db.users_list() if x["active"] and x["role"] == "owner"}


def _chat_users() -> list:
    """משתמשים פעילים + נוכחות: online = בקשה ב-90 השניות האחרונות (GreenOS פתוח)."""
    import time as _tm
    now = _tm.time()
    out = []
    try:
        last = db.users_last_seen()   # שורד אתחול שרת (בניגוד ל-_PRESENCE שבזיכרון)
    except Exception:  # noqa: BLE001
        last = {}
    for x in db.users_list():
        if not x["active"]:
            continue
        seen = _PRESENCE.get(x["id"])
        act = max(seen or 0, last.get(x["id"], 0))
        out.append({"id": x["id"], "name": x["name"], "online": bool(seen and now - seen < 90),
                    "seen_ago": int(now - act) if act else None,
                    "active_ts": int(act) if act else 0})   # ל"נמסר": היה פעיל אחרי שההודעה נכתבה
    return out


@app.get("/api/chat/messages")
def chat_messages(topic: int = 0, after: int = 0, before: int = 0):
    """הודעות נושא (0=כללי). after → רק חדשות (סקר חי); before → היסטוריה; אחרת 60 האחרונות."""
    u = _chat_user()
    t = _chat_topic_for(u, topic)
    rows = db.chat_list(after_id=after, before_id=before, limit=200 if after else 300, topic_id=topic)
    out = {"messages": [_chat_out(m) for m in rows], "unread": _chat_unread(u),
           "users": _chat_users(), "me": u["id"],
           "reads": {str(k): v for k, v in db.chat_reads(topic).items()}}
    if t:
        out["topic"] = t
    return out


@app.get("/api/chat/topics")
def chat_topics(status: str = "open"):
    """רשימת נושאים/טיקטים + לא-נקראו פר-נושא + תצוגה מקדימה + נוכחות משתמשים."""
    u = _chat_user()
    vis = _chat_visible(u)
    topics = [t for t in db.topic_list(status) if vis is None or t["id"] in vis]
    last = db.topic_last_msgs([t["id"] for t in topics])
    counts = db.topic_msg_counts([t["id"] for t in topics])
    unread = _chat_unread(u, vis)
    for t in topics:
        lm = last.get(t["id"]) or {}
        t["last"] = "" if lm.get("deleted") else ((lm.get("user_name") or "") + ": " +
                                                    ((lm.get("text") or lm.get("attach_name") or "")[:80])) if lm else ""
        t["unread"] = unread["by_topic"].get(str(t["id"]), 0)
        t["count"] = counts.get(t["id"], 0)
        t["mine"] = u["id"] in t["assignees"]
    return {"topics": topics, "unread": unread, "users": _chat_users(), "me": u["id"],
            "kinds": _TOPIC_KINDS, "statuses": _TOPIC_STATUS}


class TopicIn(BaseModel):
    title: str = ""
    kind: str = "question"
    assignees: list = []
    text: str = ""
    wa_phone: str = ""
    attach_key: str = ""        # חשבונית ספק — המסמך עצמו (חובה בסוג הזה)
    attach_name: str = ""
    attach_mime: str = ""
    attach_size: int = 0
    attach_keys: list = []      # חשבונית של כמה עמודים — מאוחדים ל-PDF אחד
    gd_mid: str = ""            # שאלה על מוצר מלוח GreenDay (מתייגים את אודי/יעקב מתוך כרטיס המוצר)


@app.post("/api/chat/topics")
def chat_topic_create(body: TopicIn):
    """נושא חדש (שאלה/בקשה/משימה/עדכון) — עם הודעה ראשונה; האחראים מתויגים ומקבלים push."""
    u = _chat_user()
    title = (body.title or "").strip()
    kind = body.kind if body.kind in _TOPIC_KINDS else "question"
    key = (body.attach_key or "").strip()
    pages = [str(k) for k in (body.attach_keys or []) if re.fullmatch(r"chat:[0-9a-f]{32}", str(k))]
    if kind == "invoice" and len(pages) > 1:
        m = _merge_pages(pages[:_SNAP_MAX_PAGES])
        key, body.attach_name, body.attach_mime, body.attach_size = m["attach_key"], m["attach_name"], m["attach_mime"], m["attach_size"]
    elif kind == "invoice" and pages and not key:
        key = pages[0]
        got = db.wa_media_blob_get(key)
        body.attach_mime = (got[0] if got else "") or body.attach_mime
        body.attach_size = len(got[1]) if got else 0
        body.attach_name = body.attach_name or "חשבונית"
    if kind == "invoice":
        if not re.fullmatch(r"chat:[0-9a-f]{32}", key):
            raise HTTPException(400, "צריך לצרף את החשבונית (תמונה או PDF)")
        if not ((body.attach_mime or "").startswith("image/") or body.attach_mime == "application/pdf"):
            raise HTTPException(400, "החשבונית צריכה להיות תמונה או PDF")
        if not title:
            from zoneinfo import ZoneInfo as _ZIi
            title = "חשבונית ספק · " + datetime.now(_ZIi("Asia/Jerusalem")).strftime("%d/%m %H:%M")
    elif key:
        raise HTTPException(400, "צירוף קובץ בפתיחת נושא — רק בחשבונית ספק")
    if not title:
        raise HTTPException(400, "חסרה כותרת")
    active = {x["id"] for x in db.users_list() if x["active"]}
    raw = [str(x) for x in (body.assignees or [])]
    assignees = sorted(active - {u["id"]}) if "all" in raw else \
        sorted({int(x) for x in raw if x.isdigit() and int(x) in active})
    phone = re.sub(r"\D", "", body.wa_phone or "")[:15]
    gd_mid = (body.gd_mid or "").strip()
    if gd_mid and not db.gd_product_get(gd_mid):
        raise HTTPException(400, "המוצר לא נמצא בלוח")
    t = db.topic_add(title, kind, u["id"], u["name"], assignees, phone, gd_mid=gd_mid)
    first = (body.text or "").strip()
    who = ", ".join(x["name"] for x in db.users_list() if x["id"] in assignees)
    db.chat_add(u["id"], u["name"], f"פתח/ה {_TOPIC_KINDS[kind]}" + (f" ל{who}" if who else "") + f": {title}",
                topic_id=t["id"], system=1)
    if first or key:
        db.chat_add(u["id"], u["name"], first[:4000], [a for a in assignees if a != u["id"]],
                    key, (body.attach_name or "")[:200], (body.attach_mime or "")[:100], body.attach_size or 0,
                    topic_id=t["id"], wa_phone=phone)
    if kind == "invoice":
        sid = db.si_add(t["id"], key, body.attach_mime, u["id"], u["name"])
        import threading
        threading.Thread(target=_invoice_run, args=(sid,), daemon=True).start()
    if assignees:
        _chat_push([a for a in assignees if a != u["id"]], f"{u['name']}: {_TOPIC_KINDS[kind]} חדשה בשבילך",
                   title, t["id"])
    else:   # בלי אחראי = לבעלים (אסי ואודי)
        _chat_push(sorted(_owner_ids() - {u["id"]}), f"{u['name']}: {_TOPIC_KINDS[kind]} חדשה", title, t["id"])
    return {"ok": True, "topic": db.topic_get(t["id"])}


# ── חשבונית ספק ↔ כניסה למלאי ב-NewOrder (21/10/2026, אסי) — התוצאה לבעלים בלבד ──
_SI_FINAL = {"ok", "mismatch", "unreadable", "not_found", "error"}
_SI_WAIT_DAYS = 3


def _invoice_run(sid, reextract=False):
    """קורא את המסמך (פעם אחת), מחפש את הכניסה למלאי ומשווה. בלי כניסה עדיין → waiting_stock,
    וה-job השעתי ינסה שוב עד 3 ימים. כל תוצאה שאינה "תואם" → push לבעלים (פעם אחת לכל סטטוס)."""
    import supplier_invoice as SI
    si = db.si_get(sid)
    if not si:
        return
    t = db.topic_get(si["topic_id"]) or {}
    try:
        created = datetime.fromisoformat(si["created_at"]).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        created = datetime.now()
    status, extra = "error", {}
    try:
        ex = None if reextract else si.get("extracted")
        if not ex:
            db.si_set(sid, status="reading")
            got = db.wa_media_blob_get(si["attach_key"])
            if not got:
                raise RuntimeError("הקובץ לא נמצא")
            ex = SI.extract(got[1], got[0] or si.get("mime") or "")
            db.si_set(sid, extracted=ex)
        db.si_set(sid, status="searching")   # החיפוש בקופה איטי (מכסת NewOrder) — שיראו שהקריאה הסתיימה
        if not ex.get("readable") or not ex.get("items"):
            status = "unreadable"
        else:
            ops, how = SI.find_ops(ex, created, poller.client())
            db.si_set(sid, attempts=int(si.get("attempts") or 0) + 1)
            if not ops:
                status = "not_found" if datetime.now() - created > timedelta(days=_SI_WAIT_DAYS) else "waiting_stock"
            else:
                stock = SI.stock_lines(ops)
                cmp = SI.compare(ex["items"], stock, SI.map_lines(ex["items"], stock))
                extra["result"] = {**cmp, "ops": SI.op_summary(ops), "how": how}
                status = "ok" if cmp["overall"] == "ok" else "mismatch"
        db.si_set(sid, status=status, error="", checked_at=db.now_iso(), **extra)
    except Exception as e:  # noqa: BLE001
        logger.warning("invoice check %s failed: %s", sid, e)
        db.si_set(sid, status="error", error=str(e)[:300], checked_at=db.now_iso())
        ex = (db.si_get(sid) or {}).get("extracted") or {}
    if status not in ("ok", "waiting_stock") and (db.si_get(sid) or {}).get("notified") != status:
        ex = (db.si_get(sid) or {}).get("extracted") or {}
        what = " ".join(x for x in [(ex.get("supplier") or "").strip(), (ex.get("doc_number") or "").strip()] if x)
        msg = {"mismatch": "לא תואמת לכניסה למלאי", "unreadable": "לא קריאה — צריך צילום חדש",
               "not_found": f"לא נמצאה כניסה למלאי גם אחרי {_SI_WAIT_DAYS} ימים", "error": "הבדיקה נכשלה"}[status]
        _chat_push(sorted(_owner_ids()), f"חשבונית ספק {msg}", what or t.get("title") or "", si["topic_id"])
        db.si_set(sid, notified=status)


def _invoice_recheck_job():
    """כל שעה: חשבוניות שעוד מחכות לכניסה בקופה (עד 3 ימים), או בדיקה שנקטעה (אתחול שרת)."""
    try:
        for si in db.si_waiting():
            try:
                age = datetime.now() - datetime.fromisoformat(si["created_at"]).replace(tzinfo=None)
            except Exception:  # noqa: BLE001
                continue
            if si["status"] != "waiting_stock" and age < timedelta(minutes=15):
                continue   # עוד רץ עכשיו
            _invoice_run(si["id"])
    except Exception as e:  # noqa: BLE001
        logger.warning("invoice recheck job failed: %s", e)


@app.get("/api/chat/topics/{tid}/invoice")
def chat_topic_invoice(tid: int):
    u = _chat_user()
    if u["role"] != "owner":
        raise HTTPException(403, "בדיקת החשבונית גלויה לבעלים בלבד")
    _chat_topic_for(u, tid)
    si = db.si_for_topic(tid)
    if not si:
        raise HTTPException(404, "אין חשבונית בנושא הזה")
    return {"invoice": {k: si.get(k) for k in ("id", "status", "extracted", "result", "error", "attempts",
                                                 "created_at", "checked_at", "uploaded_name")}}


@app.post("/api/chat/topics/{tid}/invoice/recheck")
def chat_topic_invoice_recheck(tid: int, reread: int = 0):
    u = _chat_user()
    if u["role"] != "owner":
        raise HTTPException(403, "בעלים בלבד")
    si = db.si_for_topic(tid)
    if not si:
        raise HTTPException(404, "אין חשבונית בנושא הזה")
    db.si_set(si["id"], status="reading" if reread else "pending", notified="")
    import threading
    threading.Thread(target=_invoice_run, args=(si["id"],), kwargs={"reextract": bool(reread)}, daemon=True).start()
    return {"ok": True}


@app.get("/api/chat/invoices")
def chat_invoices(q: str = "", supplier: str = "", frm: str = "", to: str = "", status: str = ""):
    """מודול "חשבוניות ספק" (בעלים): כל המסמכים שנסרקו ב-GreenDay + הפענוח והאימות מול הקופה.
    סינון: חיפוש חופשי (ספק / מספר מסמך / מוצר / מי העלה / כותרת), ספק, טווח תאריכים (תאריך המסמך,
    ואם חסר — תאריך ההעלאה), סטטוס."""
    u = _chat_user()
    if u["role"] != "owner":
        raise HTTPException(403, "בעלים בלבד")
    import wa
    ql = (q or "").strip().lower()
    out, suppliers = [], {}
    for si in db.si_list():
        ex = si.get("extracted") or {}
        res = si.get("result") or {}
        sup = (ex.get("supplier") or "").strip()
        if sup:
            suppliers[sup] = suppliers.get(sup, 0) + 1
        day = (ex.get("doc_date") or "")[:10] or (si.get("created_at") or "")[:10]
        items = ex.get("items") or []
        hay = " ".join([sup, ex.get("doc_number") or "", si.get("uploaded_name") or "", si.get("topic_title") or "",
                        " ".join((i.get("description") or "") + " " + (i.get("code") or "") for i in items),
                        " ".join(m.get("name") or "" for ln in res.get("lines") or [] for m in ln.get("matched") or [])]).lower()
        if ql and ql not in hay:
            continue
        if supplier and sup != supplier:
            continue
        if frm and day < frm[:10]:
            continue
        if to and day > to[:10]:
            continue
        if status and si.get("status") != status:
            continue
        key = si.get("attach_key") or ""
        url = f"/api/chat/file/{key.split(':', 1)[1]}?t={wa.media_token(key)}" if key.startswith("chat:") else ""
        out.append({"id": si["id"], "topic_id": si["topic_id"], "topic_title": si.get("topic_title") or "",
                    "status": si.get("status"), "supplier": sup, "doc_type": ex.get("doc_type") or "",
                    "doc_number": ex.get("doc_number") or "", "doc_date": ex.get("doc_date") or "", "day": day,
                    "uploaded_name": si.get("uploaded_name") or "", "created_at": si.get("created_at") or "",
                    "mime": si.get("mime") or "", "url": url, "items": items,
                    "lines": res.get("lines") or [], "extras": res.get("extras") or [], "ops": res.get("ops") or [],
                    "inv_qty": res.get("inv_qty"), "stock_qty": res.get("stock_qty")})
    return {"invoices": out[:500], "total": len(out),
            "suppliers": sorted(suppliers, key=lambda k: (-suppliers[k], k))}


class InvPagesIn(BaseModel):
    attach_keys: list


@app.post("/api/chat/topics/{tid}/invoice/pages")
def chat_topic_invoice_pages(tid: int, body: InvPagesIn):
    """עמודים נוספים לחשבונית שכבר הועלתה (22/10, אסי: "העליתי דף אחד ויש 3") — מאוחדים עם הקיים
    ל-PDF אחד, נשלחים בנושא, והחשבונית נקראת ונבדקת מחדש. מי שהעלה או בעלים."""
    u = _chat_user()
    t = _chat_topic_for(u, tid)
    si = db.si_for_topic(tid)
    if not t or not si:
        raise HTTPException(404, "אין חשבונית בנושא הזה")
    if u["role"] != "owner" and si.get("uploaded_by") != u["id"]:
        raise HTTPException(403, "רק מי שהעלה את החשבונית או בעלים")
    new = [str(k) for k in (body.attach_keys or []) if re.fullmatch(r"chat:[0-9a-f]{32}", str(k))]
    if not new:
        raise HTTPException(400, "לא נבחרו עמודים")
    m = _merge_pages([si["attach_key"]] + new[:_SNAP_MAX_PAGES])
    db.si_set_attach(si["id"], m["attach_key"], m["attach_mime"])
    db.chat_add(u["id"], u["name"], f"הוסיף/ה {len(new)} עמודים לחשבונית — עכשיו {m['attach_name'].split('(')[-1].rstrip(').pdf')}",
                [], m["attach_key"], m["attach_name"], m["attach_mime"], m["attach_size"], topic_id=tid)
    db.si_set(si["id"], status="reading", notified="", extracted=None, result=None)
    import threading
    threading.Thread(target=_invoice_run, args=(si["id"],), kwargs={"reextract": True}, daemon=True).start()
    return {"ok": True, "pages_file": m["attach_name"]}


# ── שידור שורות החשבונית למוצרים חדשים ב-GreenDay (22/10, אסי) ──
def _inv_owner_si(tid):
    u = _chat_user()
    if u["role"] != "owner":
        raise HTTPException(403, "בעלים בלבד")
    _chat_topic_for(u, tid)
    si = db.si_for_topic(tid)
    if not si or not (si.get("result") or {}).get("lines"):
        raise HTTPException(400, "אין עדיין בדיקה עם שורות לחשבונית הזו")
    return u, si


def _wc_get(path, params=None):
    creds = _wc_creds()
    if not creds:
        return None
    base, k, sec = creds
    import requests as _rq
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3{path}", params=params or {}, auth=(k, sec), timeout=20)
        return r.json() if r.ok else None
    except Exception:  # noqa: BLE001
        return None


def _wc_put(path, body):
    creds = _wc_creds()
    if not creds:
        raise HTTPException(400, "אין חיבור לאתר (WC)")
    base, k, sec = creds
    import requests as _rq
    r = _rq.put(f"{base}/wp-json/wc/v3{path}", json=body, auth=(k, sec), timeout=30)
    if not r.ok:
        raise HTTPException(502, f"האתר דחה את העדכון ({r.status_code})")
    return r.json()


_WC_STOCK_FIELDS = "id,parent_id,name,status,type,stock_status,manage_stock,stock_quantity,permalink"


def _wc_by_sku(sku):
    """מוצר/וריאציה לפי מק״ט. status=any של WC לא כולל את הפח — אז בודקים גם שם (17/12, אסי:
    מוצר שאזל לתקופה הועבר לפח; אסור לסמן אותו "לא קיים" ולשדר כחדש). מחזיר עם status="trash" כשבפח."""
    arr = _wc_get("/products", {"sku": sku, "status": "any", "_fields": _WC_STOCK_FIELDS}) or []
    arr = [x for x in arr if x.get("status") != "trash"]
    if arr:
        x = arr[0]
        if x.get("parent_id"):   # וריאציה — אולי ההורה שלה בפח
            par = _wc_get(f"/products/{x['parent_id']}", {"_fields": "id,status,name,permalink"}) or {}
            if par.get("status") == "trash":
                x = dict(x, status="trash", name=par.get("name") or x.get("name"))
        return x
    arr = _wc_get("/products", {"sku": sku, "status": "trash", "_fields": _WC_STOCK_FIELDS}) or []
    return arr[0] if arr else None


def _wc_trash_by_name(name):
    """אין התאמת מק״ט — אולי המוצר בפח בלי מק״ט/עם מק״ט אחר: חיפוש בפח לפי שם הדגם (בלי נפח/צבע)."""
    q = re.split(r"(?i)\s\d+\s*(?:gb|tb|/)|\s\d+\+|\s-\s|\s\d+(?:\.\d+)?\"", name or "")[0].strip()
    if len(q) < 4:
        return []
    arr = _wc_get("/products", {"search": q, "status": "trash", "per_page": 5, "_fields": "id,name,sku"}) or []
    toks = [t for t in q.lower().split() if t]
    return [{"id": x["id"], "name": x.get("name") or "", "sku": x.get("sku") or ""} for x in arr
            if all(t in (x.get("name") or "").lower() for t in toks)][:3]   # החיפוש של WC עושה OR — רק כשכל מילות הדגם בשם


def _site_stock_row(sku, name, received):
    """מצב מק״ט אחד: מה נכנס, כמה בקופה עכשיו (בלי 'אתר' = משוריין להזמנות), ומה רשום באתר."""
    try:
        st = poller.client().get_product_stock(sku) or {}
        pos = int(sum(q for b, q in st.items() if int(b) != 5 and (q or 0) > 0))
    except Exception:  # noqa: BLE001
        pos = None
    x = _wc_by_sku(sku)
    row = {"sku": sku, "name": name, "received": received, "pos_stock": pos, "wc": None, "need": False, "suggest": None}
    if not x:
        row["trash_maybe"] = _wc_trash_by_name(name)
        return row
    managed = bool(x.get("manage_stock"))
    qty = x.get("stock_quantity")
    row["wc"] = {"id": x.get("id"), "parent": x.get("parent_id") or 0, "name": x.get("name") or "",
                 "status": x.get("status"), "stock_status": x.get("stock_status"), "managed": managed,
                 "qty": qty if managed else None, "url": x.get("permalink") or ""}
    # (אסי, 22/10) לעדכן כשבאתר "אזל", או כשהכמות המנוהלת באתר קטנה ממה שנכנס עכשיו
    if x.get("status") == "trash":       # בפח → שחזור כטיוטה (פאבל בודק לפני פרסום) + מלאי
        row["need"] = True
        row["suggest"] = max(pos or 0, received) if managed else None
        return row
    if x.get("stock_status") != "instock" or (managed and (qty or 0) < received):
        row["need"] = True
        row["suggest"] = max(pos or 0, received) if managed else None
    return row


@app.post("/api/chat/topics/{tid}/invoice/site-stock")
def chat_invoice_site_stock(tid: int):
    """אחרי שהכניסה למלאי אומתה: לכל מק״ט שנכנס — קיים באתר? במלאי באתר? צריך לעדכן?"""
    u, si = _inv_owner_si(tid)
    res = si["result"]
    got = {}
    for ln in res.get("lines") or []:
        for mt in ln.get("matched") or []:
            g = got.setdefault(str(mt["id"]), {"name": mt.get("name") or "", "qty": 0.0})
            g["qty"] += float(mt.get("qty") or 0)
    for ex in res.get("extras") or []:
        g = got.setdefault(str(ex["id"]), {"name": ex.get("name") or "", "qty": 0.0})
        g["qty"] += float(ex.get("qty") or 0)
    rows = [_site_stock_row(sku, g["name"], int(g["qty"])) for sku, g in got.items()]
    return {"rows": rows}


class SiteStockIn(BaseModel):
    items: list   # [{sku, qty}] — qty רלוונטי רק למוצר עם ניהול מלאי באתר


@app.post("/api/chat/topics/{tid}/invoice/site-stock/apply")
def chat_invoice_site_stock_apply(tid: int, body: SiteStockIn):
    """עדכון מלאי באתר אחרי אישור מפורש של הבעלים, מק״ט-מק״ט; נרשם ביומן הנושא."""
    u, si = _inv_owner_si(tid)
    done, errs = [], []
    for it in (body.items or [])[:50]:
        sku = str((it or {}).get("sku") or "").strip()
        x = _wc_by_sku(sku) if sku else None
        if not x:
            errs.append(f"{sku}: לא נמצא באתר")
            continue
        path = f"/products/{x['parent_id']}/variations/{x['id']}" if x.get("parent_id") else f"/products/{x['id']}"
        restored = ""
        if x.get("status") == "trash":
            try:
                _wc_put(f"/products/{x.get('parent_id') or x['id']}", {"status": "draft"})
                restored = " (שוחזר מהפח כטיוטה — לבדיקה ופרסום)"
            except HTTPException as e:
                errs.append(f"{sku}: שחזור מהפח נכשל — {e.detail}")
                continue
        if x.get("manage_stock"):
            try:
                q = int(float((it or {}).get("qty")))
            except (TypeError, ValueError):
                errs.append(f"{sku}: כמות לא תקינה")
                continue
            if q < 0 or q > 9999:
                errs.append(f"{sku}: כמות לא תקינה")
                continue
            upd = {"stock_quantity": q, "stock_status": "instock" if q > 0 else "outofstock"}
            label = f"{x.get('name') or sku} → {q} יח׳"
        else:
            upd = {"stock_status": "instock"}
            label = f"{x.get('name') or sku} → במלאי"
        try:
            _wc_put(path, upd)
            done.append(label + restored)
        except HTTPException as e:
            errs.append(f"{sku}: {e.detail}")
    if done:
        db.chat_add(u["id"], u["name"], "עדכן/ה מלאי באתר: " + " · ".join(done), topic_id=tid, system=1)
    return {"ok": not errs, "done": done, "errors": errs}


def _inv_enrich(groups):
    """לכל וריאציה: מחיר מכירה מהקופה (פעם אחת) + האם המק״ט כבר מחובר באתר (בכל פתיחה — טרי).
    group.site: new (אין באתר) / partial (חלק מהווריאציות כבר במוצר קיים → הוספת וריאציות) / all (הכל קיים)."""
    for g in groups:
        parents = []
        for v in g["variants"]:
            sku = v.get("sku") or ""
            if sku and "price" not in v:
                try:
                    v["price"] = float((poller.client().get_product(sku) or {}).get("price") or 0) or None
                except Exception:  # noqa: BLE001
                    v["price"] = None
            v["wc"] = None
            if sku:
                arr = _wc_get("/products", {"sku": sku, "status": "any"}) or []
                arr = [x for x in arr if x.get("status") != "trash"] or \
                    (_wc_get("/products", {"sku": sku, "status": "trash"}) or [])   # בפח = קיים (לשחזר, לא לשדר כחדש)
                if arr:
                    x = arr[0]
                    pid = x.get("parent_id") or x.get("id")
                    v["wc"] = {"id": x.get("id"), "parent": pid, "name": x.get("name") or "", "status": x.get("status")}
                    parents.append(pid)
        have = sum(1 for v in g["variants"] if v.get("wc"))
        g["site"] = "new" if not have else ("all" if have == len(g["variants"]) else "partial")
        g["wc_parent"] = max(set(parents), key=parents.count) if parents else None
    return groups


@app.post("/api/chat/topics/{tid}/invoice/products")
def chat_invoice_products(tid: int, refresh: int = 0):
    """קיבוץ שורות החשבונית למוצרים + וריאציות (לפי השמות בקופה), מחיר מהקופה ומה כבר קיים באתר."""
    u, si = _inv_owner_si(tid)
    res = si["result"]
    if refresh or not res.get("groups"):
        import supplier_invoice as SI
        res["groups"] = SI.group_products(res["lines"])
        res["sent"] = {}
    _inv_enrich(res["groups"])
    db.si_set(si["id"], result=res)
    existing = {}
    for p in db.gd_products_list():   # כבר יש ב-GreenDay פריט עם אותו מק"ט קופה?
        for sku in re.findall(r"\d{5,}", p.get("pos_sku") or ""):
            existing.setdefault(sku, {"monday_id": p["monday_id"], "name": p["name"], "status": p.get("status")})
    for g in res["groups"]:
        for v in g["variants"]:
            v["exists"] = existing.get(v.get("sku") or "")
    return {"groups": res["groups"], "sent": res.get("sent") or {}, "warranty_options": _warranty_options()}


_WARRANTY_BASE = ["שנה אחריות גרין מובייל", "שנתיים אחריות יבואן רשמי המילטון", "שנה אחריות יבואן רשמי",
                  "שנתיים אחריות יבואן רשמי", "שנה אחריות יבואן מקביל", "12 חודשי אחריות יבואן"]


def _warranty_options() -> list:
    """נוסחי אחריות שכבר בשימוש: קבועים + מה שאודי כתב בהוראות (שורות "אחריות ..."), לפי שכיחות."""
    from collections import Counter
    cnt = Counter()
    try:
        for r in db.gd_instruction_examples(("Udi Pizhaza", "אודי"), must="אחריות", limit=600):
            for m in re.findall(r"(?m)^[^\n]*אחריות[^\n]{3,60}$", r.get("body") or ""):
                t = re.sub(r"^\s*(אחריות\s*[-:–]\s*)", "", m.strip()).strip(" -:–")
                if 6 <= len(t) <= 60 and "יש להזין" not in t:
                    cnt[t] += 1
    except Exception:  # noqa: BLE001
        pass
    seen = list(_WARRANTY_BASE)
    for t, _ in cnt.most_common(20):
        if t not in seen:
            seen.append(t)
    return seen[:20]


class InvSendIn(BaseModel):
    index: int
    name: str = ""
    warranty: str = ""          # חובה — הקופה לא יודעת (Redmi 10 מהמילטון = שנה גרין מובייל)


def _pavel_notes_run(mid, group, ex, tid, existing_wc, by_name):
    """פאבל כותב את הוראות ההעלאה (במקום אודי) → עדכון בפריט + מחיר → "ממתין" (הסוכנים מתחילים).
    ביטחון נמוך / כשל → הפריט נשאר בהמתנה ואודי מתויג עם הספקות."""
    import greenday as gd
    import product_notes as PN
    ok, doubts = False, ""
    try:
        exs = PN.examples_for(group["name"], group.get("brand"), db.gd_instruction_examples(PN.UDI))
        if existing_wc:
            ref = _wc_get(f"/products/{int(existing_wc)}")
        else:
            ref = PN.ref_product(group["name"], group.get("brand"), _wc_get, group)
        r = PN.write_note(group, ex.get("supplier"), exs, PN.ref_summary(ref)
                          + (f"\n⚠ זה המוצר הקיים עצמו — להוסיף לו את הווריאציות החדשות בלבד (לא ליצור מוצר חדש)." if existing_wc else ""))
        gd.create_update(mid, "פאבל (QA)", r["note"] + (f"\n\nלאימות: {r['doubts']}" if r.get("doubts") else ""))
        prices = [v["price"] for v in group["variants"] if v.get("price")]
        if prices:
            gd.set_field(mid, "price", min(prices))
        doubts = r.get("doubts") or ""
        ok = r.get("confidence") != "low"
        if ok:
            gd.set_field(mid, "status", "ממתין")
    except Exception as e:  # noqa: BLE001
        logger.warning("pavel notes failed for %s: %s", mid, e)
        doubts = f"כתיבת ההוראות נכשלה: {e}"
    others = sorted(_owner_ids())
    if ok:
        if tid:
            db.chat_add(0, "פאבל (QA)", f"✓ כתבתי הוראות העלאה ל-{group['name']} והעברתי ל\"ממתין\" — גלי ויובל מתחילים."
                        + (f" לאימות: {doubts}" if doubts else ""), [], topic_id=tid)
    else:
        udi = [x["id"] for x in db.users_list() if x["id"] in others and x["name"] != by_name]
        names = ", ".join("@" + x["name"] for x in db.users_list() if x["id"] in udi)
        if tid:
            db.chat_add(0, "פאבל (QA)", f"⏸ {group['name']} נשאר ב'טיוטה – ממתין להערות' — לא היה לי מספיק בסיס לכתוב הוראות בביטחון. "
                        f"{names} נא להשלים ולהעביר ל\"ממתין\". {doubts}", udi, topic_id=tid)
        import wa_push
        wa_push.send_to_all(title="מוצר חדש ממתין להערות שלך", body=f"{group['name']} — {doubts}"[:140],
                            url=f"/?gd={mid}", kind="greenday", tag=f"gdnew{mid}", user_ids=udi)


def _broadcast_group(u, g, name, warranty, source_text, notes_text, supplier, tid=0):
    """מוצר אחד (עם הווריאציות שעוד לא באתר) → פריט ב-GreenDay + פאבל כותב הוראות (ברקע).
    משותף לשידור מחשבונית ולשידור ידני לפי מק״טים. מחזיר (mid, partial, variants, name)."""
    _inv_enrich([g])
    g["warranty"] = warranty
    if g["site"] == "all":
        tr = any((v.get("wc") or {}).get("status") == "trash" for v in g["variants"])
        raise HTTPException(409, "כל הווריאציות כבר קיימות באתר" + (" (חלקן בפח — לשחזר דרך 'בדיקת מלאי באתר')" if tr else "") + " — אין מה להעלות")
    import greenday as gd
    vs = [v for v in g["variants"] if not v.get("wc")]
    g["variants"] = vs
    partial = g["site"] == "partial"
    colors = list(dict.fromkeys(v["color"] for v in vs if v.get("color")))
    stor = [x for x in dict.fromkeys(v["storage"] for v in vs if v.get("storage")) if x in gd.STORAGES]
    skus = [v["sku"] for v in vs if v.get("sku")]
    name = ((name or g["name"]).strip()[:200]) + (" — הוספת וריאציות" if partial else "")
    vals = {"status": gd.STATUS_HOLD, "colors": ", ".join(colors), "storages": stor, "pos_sku": ", ".join(skus),
            "list_type": "ליסט וריאציות" if len(vs) > 1 or partial else "ליסט רגיל.עד 1 וריאציה", "notes": notes_text}
    if partial:
        vals["wc_id"] = str(g["wc_parent"])
    lines = []
    for v in vs:
        spec = " · ".join(x for x in [v.get("ram") and v["ram"] + " RAM", v.get("storage"), v.get("color")] if x)
        lines.append(f"• {spec or v.get('desc')} — " + (f"מק״ט קופה {v['sku']} ({v['pos_name']})" if v.get("sku") else "⚠ לא נמצא בקופה")
                     + (f" · ₪{v['price']:g}" if v.get("price") else "") + f" · {float(v.get('qty') or 0):g} יח׳")
    upd = (f"נוצר {source_text} ע״י {u['name']}.\n"
           + (f"⚠ המוצר כבר קיים באתר (WC {g['wc_parent']}) — להוסיף לו רק את הווריאציות האלה:\n" if partial else
              f"{'מוצר עם ' + str(len(vs)) + ' וריאציות' if len(vs) > 1 else 'מוצר בודד'} — לחבר כל וריאציה למק״ט הקופה שלה:\n")
           + "\n".join(lines) + f"\n\nאחריות (נקבע בשידור): {warranty}\n"
           "פאבל כותב עכשיו את הוראות ההעלאה (קטגוריות, תכונות, מחיר).")
    try:
        mid = gd.create_item(name, gd.GROUPS[1][0] if partial else "topics", vals)
        gd.create_update(mid, u["name"], upd)
        try:
            gd.refresh_item(mid)
        except Exception:  # noqa: BLE001
            pass
    except RuntimeError as e:
        raise HTTPException(502, f"יצירה ב-GreenDay נכשלה: {e}")
    import threading
    threading.Thread(target=_pavel_notes_run, args=(mid, g, {"supplier": supplier or ""}, tid,
                                                    g["wc_parent"] if partial else None, u["name"]), daemon=True).start()
    return mid, partial, vs, name


# ── מוצר מהקופה לפי מק״ט — בלי חשבונית (22/10, אסי) ──
def _pos_get(cl, sku):
    """get_product עם ניסיון חוזר אחד (הקופה מחזירה שגיאה חולפת תחת עומס/מכסה)."""
    import time as _t
    for i in range(2):
        try:
            return cl.get_product(sku) or {}
        except Exception as e:  # noqa: BLE001
            logger.warning("pos lookup %s failed (%s): %s", sku, i, e)
            _t.sleep(2)
    return {}


def _pos_family(name: str) -> str:
    """'Xiaomi Redmi 10 4RAM + 128GB - Gray' → 'Xiaomi Redmi 10' (בלי צבע / נפח / RAM)."""
    base = (name or "").split(" - ")[0]
    base = re.sub(r"(?i)\b\d+\s*(gb|tb|ram)\b|\b\d+\s*\+\s*\d+\s*(gb|tb)?\b|\+", " ", base)
    return re.sub(r"\s+", " ", base).strip()


class PosLookupIn(BaseModel):
    skus: list


@app.post("/api/greenday/pos/lookup")
def gd_pos_lookup(body: PosLookupIn):
    """מק״טים שהוזנו → המוצרים בקופה + כל הווריאציות של אותו דגם (צבעים/נפחים/RAM) להצעה."""
    _gd_owner()
    skus = [re.sub(r"\D", "", str(x)) for x in body.skus or []]
    skus = [x for x in dict.fromkeys(skus) if x][:30]
    if not skus:
        raise HTTPException(400, "הזינו מק״ט אחד לפחות")
    cl = poller.client()
    entered, fams, cand = [], {}, {}
    for sku in skus:
        p = _pos_get(cl, sku)
        entered.append({"sku": sku, "found": bool(p.get("name")), "name": p.get("name") or ""})
        if p.get("name"):
            # חיפוש בקופה לפי תחילת השם עד הנפח/RAM/צבע ("Xiaomi Redmi Note 17 Pro Max 512GB - Whi" → "...Pro Max")
            q = re.split(r"(?i)\s\d+\s*(?:gb|tb|ram)\b|\s\d+\s*\+|\s-\s", p["name"])[0].strip()
            fams[_pos_family(p["name"])] = q
            cand[sku] = p
    for fam, q in fams.items():
        try:
            res = cl.get_products(search=q) or []
        except Exception:  # noqa: BLE001
            res = []
        fl = fam.lower()
        for p in res:
            if p.get("isActive") is False:
                continue
            if _pos_family(p.get("name")).lower() == fl:   # אותו דגם בדיוק (Pro ≠ Pro Max, 2022 ≠ בסיסי)
                cand.setdefault(str(p.get("id")), p)
    out = [{"sku": str(p.get("id")), "name": p.get("name") or "", "price": p.get("price"), "stock": p.get("currentStock"),
            "supplier": (p.get("supplier") or {}).get("name") or "", "entered": str(p.get("id")) in skus,
            "family": _pos_family(p.get("name") or "")} for p in cand.values()]
    out.sort(key=lambda x: (x["family"], x["name"]))
    return {"entered": entered, "candidates": out}


@app.post("/api/greenday/pos/group")
def gd_pos_group(body: PosLookupIn):
    """המק״טים שאושרו → קיבוץ למוצרים+וריאציות, מחיר מהקופה, מה כבר באתר. נשמר זמנית לשידור."""
    _gd_owner()
    skus = [re.sub(r"\D", "", str(x)) for x in body.skus or []]
    skus = [x for x in dict.fromkeys(skus) if x][:40]
    if not skus:
        raise HTTPException(400, "לא נבחרו מק״טים")
    cl = poller.client()
    lines = []
    for sku in skus:
        p = _pos_get(cl, sku)
        if not p.get("name"):
            continue
        st = float(p.get("currentStock") or 0)
        lines.append({"description": p["name"], "qty": st, "matched": [{"id": sku, "name": p["name"], "qty": st}]})
    if not lines:
        raise HTTPException(404, "המק״טים לא נמצאו בקופה")
    import secrets, supplier_invoice as SI
    groups = _inv_enrich(SI.group_products(lines))
    existing = {}
    for p in db.gd_products_list():
        for sku in re.findall(r"\d{5,}", p.get("pos_sku") or ""):
            existing.setdefault(sku, {"monday_id": p["monday_id"], "name": p["name"], "status": p.get("status")})
    for g in groups:
        for v in g["variants"]:
            v["exists"] = existing.get(v.get("sku") or "")
    tok = secrets.token_hex(12)
    db.setting_set("posbc:" + tok, json_mod.dumps({"groups": groups, "sent": {}}, ensure_ascii=False), "greenday")
    return {"token": tok, "groups": groups, "sent": {}, "warranty_options": _warranty_options()}


class PosSendIn(BaseModel):
    token: str
    index: int
    name: str = ""
    warranty: str = ""


@app.post("/api/greenday/pos/send")
def gd_pos_send(body: PosSendIn):
    u = _gd_owner()
    if not re.fullmatch(r"[0-9a-f]{24}", body.token or ""):
        raise HTTPException(400, "פתחו מחדש")
    raw = db.setting_get("posbc:" + body.token)
    st = json_mod.loads(raw) if raw else None
    if not st or not (0 <= body.index < len(st["groups"])):
        raise HTTPException(400, "המוצר לא נמצא — פתחו מחדש")
    if str(body.index) in st["sent"]:
        raise HTTPException(409, "המוצר הזה כבר שודר ל-GreenDay")
    warranty = (body.warranty or "").strip()[:120]
    if not warranty:
        raise HTTPException(400, "חסרה אחריות למוצר")
    g = dict(st["groups"][body.index])
    sup = next((v.get("supplier") for v in g["variants"] if v.get("supplier")), "")
    mid, partial, vs, name = _broadcast_group(u, g, body.name, warranty, "ידנית לפי מק״טי קופה",
                                               "נוצר לפי מק״טי קופה (בלי חשבונית)", sup, 0)
    st["sent"][str(body.index)] = {"monday_id": mid, "name": name}
    db.setting_set("posbc:" + body.token, json_mod.dumps(st, ensure_ascii=False), "greenday")
    return {"ok": True, "monday_id": mid, "sent": st["sent"]}


@app.post("/api/chat/topics/{tid}/invoice/products/send")
def chat_invoice_product_send(tid: int, body: InvSendIn):
    """מוצר אחד (עם הווריאציות שעוד לא באתר) → GreenDay. חדש לגמרי → "מוצרים חדשים";
    חלק מהווריאציות כבר במוצר קיים → "מוצרים קיימים — עדכונים" עם ה-WC של המוצר (הוספת וריאציות).
    נוצר בהמתנה, ופאבל כותב את ההוראות ומעביר ל"ממתין" — בלי הערות של אודי."""
    u, si = _inv_owner_si(tid)
    res = si["result"]
    groups = res.get("groups") or []
    if not (0 <= body.index < len(groups)):
        raise HTTPException(400, "מוצר לא נמצא — פתחו מחדש")
    sent = res.setdefault("sent", {})
    if str(body.index) in sent:
        raise HTTPException(409, "המוצר הזה כבר שודר ל-GreenDay")
    warranty = (body.warranty or "").strip()[:120]
    if not warranty:
        raise HTTPException(400, "חסרה אחריות למוצר")
    g = dict(groups[body.index])
    ex = si.get("extracted") or {}
    mid, partial, vs, name = _broadcast_group(u, g, body.name, warranty,
                                               f"מחשבונית ספק ({ex.get('supplier') or ''} · {ex.get('doc_type') or 'מסמך'} {ex.get('doc_number') or ''})",
                                               f"מחשבונית ספק: {ex.get('supplier') or ''} {ex.get('doc_number') or ''}".strip(), ex.get("supplier"), tid)
    sent[str(body.index)] = {"monday_id": mid, "name": name}
    db.si_set(si["id"], result=res)
    db.chat_add(u["id"], u["name"], f"שודר ל-GreenDay · {'מוצרים קיימים (הוספת וריאציות)' if partial else 'מוצרים חדשים'}: {name} "
                f"({len(vs)} וריאציות). פאבל כותב הוראות העלאה.", [], topic_id=tid)
    return {"ok": True, "monday_id": mid, "sent": sent}


@app.delete("/api/chat/topics/{tid}")
def chat_topic_delete(tid: int):
    """מחיקת נושא לגמרי (כולל קבצים וחשבונית) — בעלים, או מי שפתח אותו. לא ניתן לשחזר."""
    u = _chat_user()
    t = _chat_topic_for(u, tid)
    if not t:
        raise HTTPException(404, "הנושא לא נמצא")
    if u["role"] != "owner" and t["created_by"] != u["id"]:
        raise HTTPException(403, "רק מי שפתח את הנושא או בעלים יכולים למחוק")
    for k in db.topic_delete(tid):
        try:
            db.wa_media_blob_del(k)
        except Exception:  # noqa: BLE001
            pass
    logger.info("topic %s deleted by %s (%s)", tid, u["name"], t.get("title"))
    return {"ok": True}


class TopicPatch(BaseModel):
    status: Optional[str] = None
    assignees: Optional[list] = None


@app.post("/api/chat/topics/{tid}")
def chat_topic_update(tid: int, body: TopicPatch):
    """סגירה/פתיחה מחדש של נושא, או שינוי אחראים — נרשם כהודעת מערכת בשרשור."""
    u = _chat_user()
    t = _chat_topic_for(u, tid)
    if body.status in _TOPIC_STATUS and body.status != t["status"]:
        db.topic_update(tid, status=body.status, closed_name=u["name"])
        txt = ("סימן/ה כטופל" if body.status == "done" else
               "פתח/ה מחדש" if body.status == "open" and t["status"] == "done" else
               f"שינה/תה סטטוס ל\"{_TOPIC_STATUS[body.status]}\"")
        db.chat_add(u["id"], u["name"], txt, topic_id=tid, system=1)
        # טופל / ממתין לתשובה → פותח הנושא מקבל התראה (אם לא הוא ששינה)
        if body.status in ("done", "waiting") and t["created_by"] != u["id"]:
            _chat_push([t["created_by"]], f"{u['name']}: {_TOPIC_STATUS[body.status]}", t["title"], tid)
    if body.assignees is not None:
        active = {x["id"]: x["name"] for x in db.users_list() if x["active"]}
        new = sorted({int(x) for x in body.assignees if str(x).isdigit() and int(x) in active})
        if new != t["assignees"]:
            db.topic_update(tid, assignees=new)
            db.chat_add(u["id"], u["name"], "עדכן/ה למי מיועד: " + (", ".join(active[i] for i in new) or "לבעלים"),
                        topic_id=tid, system=1)
            _chat_push([i for i in new if i not in t["assignees"] and i != u["id"]],
                       f"{u['name']} הוסיף/ה אותך לנושא", t["title"], tid)
    return {"ok": True, "topic": db.topic_get(tid)}


def _chat_push(user_ids, title, body, topic_id=0):
    if not user_ids:
        return
    import threading
    import wa_push
    threading.Thread(target=wa_push.send_to_all, daemon=True, kwargs=dict(
        title=title, body=(body or "")[:140], url=f"/?chat=1&topic={int(topic_id or 0)}", kind="chat",
        tag=f"chat{int(topic_id or 0)}", user_ids=list(user_ids))).start()


@app.get("/api/chat/unread")
def chat_unread():
    u = _current_user()
    if u is None:
        return {"count": 0, "mentions": 0, "personal": False}
    return {**_chat_unread(u), "personal": True}


class ChatIn(BaseModel):
    text: str = ""
    mentions: list = []
    attach_key: str = ""
    attach_name: str = ""
    attach_mime: str = ""
    attach_size: int = 0
    wa_phone: str = ""
    reply_to: Optional[int] = None
    topic_id: int = 0


@app.post("/api/chat/send")
def chat_send(body: ChatIn):
    u = _chat_user()
    text = (body.text or "").strip()[:4000]
    key = (body.attach_key or "").strip()
    if key and not re.fullmatch(r"chat:[0-9a-f]{32}", key):
        raise HTTPException(400, "קובץ לא תקין")
    if not text and not key:
        raise HTTPException(400, "הודעה ריקה")
    active = {x["id"] for x in db.users_list() if x["active"]}
    raw = [str(x) for x in (body.mentions or [])]
    if "all" in raw:   # @כולם
        mentions = sorted(active - {u["id"]})
    else:
        mentions = sorted({int(x) for x in raw if x.isdigit() and int(x) in active and int(x) != u["id"]})
    phone = re.sub(r"\D", "", body.wa_phone or "")[:15]
    tid = int(body.topic_id or 0)
    t = _chat_topic_for(u, tid)
    reply_to = None
    if body.reply_to:   # תגובה = שרשור תחת העדכון (תגובה לתגובה → לאותו עדכון ראשי)
        p = db.chat_get(body.reply_to)
        if not p or int(p.get("topic_id") or 0) != tid:
            raise HTTPException(400, "העדכון לא נמצא")
        if p.get("reply_to"):
            root = db.chat_get(p["reply_to"])
            p = root if root and int(root.get("topic_id") or 0) == tid else p
        reply_to = p["id"]
    m = db.chat_add(u["id"], u["name"], text, mentions, key, (body.attach_name or "")[:200],
                    (body.attach_mime or "")[:100], body.attach_size or 0, phone, reply_to,
                    topic_id=tid)
    if reply_to and not t:   # בכללי: תגובה מתריעה לכותב העדכון ולמי שהגיב בשרשור
        thr = {x["user_id"] for x in db.chat_list(topic_id=0, limit=300) if x.get("reply_to") == reply_to or x["id"] == reply_to}
        _chat_push(sorted(thr - {u["id"]} - set(mentions)), f"{u['name']} הגיב/ה לעדכון", text[:140] or "קובץ מצורף", 0)
    db.chat_read_set(u["id"], m["id"], tid)   # ההודעה שלי = נקראה אצלי
    prev = text[:140] or ("תמונה" if (body.attach_mime or "").startswith("image/") else "קובץ מצורף")
    _chat_push(mentions, f"{u['name']} תייג/ה אותך" + (f" · {t['title'][:40]}" if t else ""), prev, tid)
    if t:   # תגובה בנושא → רק המעורבים: פותח, מיועד ל, מי שכתב/תויג בו. בעלים שלא השתתפו
        # מקבלים push רק על פתיחת נושא בלי "מיועד ל" — לא על כל התכתבות אחריו (14/10, אסי)
        others = {t["created_by"], *t["assignees"]} | db.topic_participants(tid)
        others = (others & active) - {u["id"]} - set(mentions)
        _chat_push(sorted(others), f"{u['name']} · {t['title'][:50]}", prev, tid)
    return {"ok": True, "message": _chat_out(m)}


class AdminChatPostIn(BaseModel):
    text: str
    topic_id: int = 0
    mentions: list = []
    reply_to: Optional[int] = None
    author: str = "Claude (פיתוח)"


@app.post("/api/admin/chat/post")
def admin_chat_post(body: AdminChatPostIn, x_admin_key: Optional[str] = Header(None)):
    """עדכון לצוות מסוכן פיתוח (בלי כניסה אישית — מפתח אדמין בלבד), כמו ההודעות של פאבל:
    כותב בשם הסוכן, מתייג ושולח push. (21/10, אסי: "תעדכן את אודי בגרין דיי")"""
    _require_admin(x_admin_key)
    text = (body.text or "").strip()[:4000]
    if not text:
        raise HTTPException(400, "הודעה ריקה")
    active = {x["id"] for x in db.users_list() if x["active"]}
    mentions = sorted({int(x) for x in body.mentions if str(x).isdigit() and int(x) in active})
    reply_to = None
    if body.reply_to:
        p = db.chat_get(body.reply_to)
        if not p or int(p.get("topic_id") or 0) != int(body.topic_id or 0):
            raise HTTPException(400, "העדכון לא נמצא")
        reply_to = p.get("reply_to") or p["id"]
    m = db.chat_add(0, (body.author or "Claude (פיתוח)")[:40], text, mentions, "", "", "", 0, "", reply_to,
                    topic_id=int(body.topic_id or 0))
    _chat_push(mentions, f"{m['user_name']} תייג/ה אותך", text[:140], int(body.topic_id or 0))
    return {"ok": True, "id": m["id"]}


@app.get("/api/admin/chat/find")
def admin_chat_find(q: str, topic_id: int = 0, x_admin_key: Optional[str] = Header(None)):
    """איתור הודעה בצ'אט (לתגובה בשרשור הנכון) — קריאה בלבד."""
    _require_admin(x_admin_key)
    rows = [r for r in db.chat_list(topic_id=topic_id, limit=300) if q in (r.get("text") or "")]
    return {"messages": [{k: r.get(k) for k in ("id", "user_name", "text", "ts", "reply_to")} for r in rows[-10:]]}


@app.post("/api/chat/upload")
async def chat_upload(request: Request, hq: int = 0):
    """קובץ/תמונה לצ'אט (גם הדבקה מהלוח). תמונה גדולה מוקטנת ל-2400px. מחזיר מפתח לשליחה.
    hq=1 (חשבונית ספק): נשמרת חדה — הקטנה רק מעל 4MB, עד 3600px ואיכות 92, כדי שיהיה אפשר לקרוא אותה."""
    _chat_user()
    form = await request.form()
    up = form.get("file")
    if up is None or isinstance(up, str):
        raise HTTPException(400, "לא נבחר קובץ")
    data = await up.read()
    if not data:
        raise HTTPException(400, "קובץ ריק")
    if len(data) > _CHAT_MAX_FILE:
        raise HTTPException(400, "קובץ גדול מדי (עד 15MB)")
    return _chat_blob_store(data, (up.content_type or "application/octet-stream")[:100], (up.filename or "file")[:200], hq)


def _chat_blob_store(data: bytes, mime: str, name: str, hq: int = 0) -> dict:
    if hq and not (mime == "application/pdf" or mime in ("image/jpeg", "image/png", "image/webp")):
        try:   # HEIC מאייפון / סוג לא מוצהר → JPEG (שיוצג גם בדפדפן וגם יקרא ע"י Claude)
            import supplier_invoice as _SI
            data, mime = _SI._sniff(data, mime)
        except Exception:  # noqa: BLE001
            pass
    if mime in ("image/jpeg", "image/png", "image/webp") and len(data) > (4_000_000 if hq else 1_500_000):
        try:
            import io
            from PIL import Image, ImageOps
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
            im.thumbnail((3600, 3600) if hq else (2400, 2400))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=92 if hq else 85)
            data, mime = buf.getvalue(), "image/jpeg"
        except Exception as e:  # noqa: BLE001
            logger.warning("chat image resize failed: %s", e)
    import uuid
    key = "chat:" + uuid.uuid4().hex
    db.wa_media_blob_set(key, mime, data)
    return {"ok": True, "attach_key": key, "attach_name": name, "attach_mime": mime, "attach_size": len(data)}


# ── צילום בטלפון דרך QR (21/10/2026, אסי): מהמחשב פותחים קוד, סורקים בטלפון → מצלמה → הקובץ חוזר לטופס ──
_SNAP_TTL = 15 * 60
_SNAP_MAX_PAGES = 12


def _merge_pages(keys) -> dict:
    """חשבונית של כמה עמודים → PDF אחד (תמונות + PDF-ים לפי הסדר). נפתח בדפדפן עם זום מלא
    ו-Claude קורא את כל העמודים בבת אחת."""
    import fitz
    out = fitz.open()
    for k in keys:
        got = db.wa_media_blob_get(k)
        if not got:
            continue
        mime, data = got
        if mime == "application/pdf" or data[:5] == b"%PDF-":
            with fitz.open(stream=data, filetype="pdf") as src:
                out.insert_pdf(src)
        else:
            with fitz.open(stream=data, filetype=(mime or "image/jpeg").split("/")[-1]) as im:
                rect = im[0].rect
                pg = out.new_page(width=rect.width, height=rect.height)
                pg.insert_image(rect, stream=data)
    if not out.page_count:
        raise HTTPException(400, "העמודים לא נמצאו — העלו שוב")
    data = out.tobytes(garbage=3, deflate=True)
    return _chat_blob_store(data, "application/pdf", f"חשבונית ({out.page_count} עמודים).pdf", 0)


def _snap_get(tok: str):
    if not re.fullmatch(r"[0-9a-f]{32}", tok or ""):
        return None
    raw = db.setting_get("snap:" + tok)
    try:
        d = json_mod.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None
    import time as _t
    return d if d and _t.time() - d.get("ts", 0) < _SNAP_TTL else None


@app.post("/api/chat/handoff")
def chat_handoff_create(request: Request):
    """קוד חד-פעמי (15 דק') — הטלפון מעלה אליו קובץ בלי להתחבר; המחשב שואל עד שמגיע."""
    u = _chat_user()
    import secrets, time as _t, io, segno
    tok = secrets.token_hex(16)
    db.setting_set("snap:" + tok, json_mod.dumps({"ts": _t.time(), "uid": u["id"], "by": u["name"], "files": []}), u["name"])
    base = (os.getenv("APP_BASE_URL") or str(request.base_url)).rstrip("/")
    url = f"{base}/snap/{tok}"
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", scale=6, border=2, dark="#111")
    return {"token": tok, "url": url, "qr_svg": buf.getvalue().decode(), "ttl": _SNAP_TTL}


@app.get("/api/chat/handoff/{tok}")
def chat_handoff_status(tok: str):
    u = _chat_user()
    d = _snap_get(tok)
    if not d or d.get("uid") != u["id"]:
        return {"state": "expired"}
    import wa
    files = [{**f, "url": f"/api/chat/file/{f['attach_key'].split(':', 1)[1]}?t={wa.media_token(f['attach_key'])}"}
             for f in d.get("files") or []]
    return {"state": "done" if files else "waiting", "files": files}


@app.get("/snap/{tok}")
def snap_page(tok: str):
    d = _snap_get(tok)
    if not d:
        return HTMLResponse(_SNAP_HTML.replace("{{BODY}}", '<h1>הקישור פג</h1><p>פתחו קוד חדש מהמחשב ב-GreenOS.</p>'), status_code=410)
    import html as _html
    form = _SNAP_FORM_CHECK if d.get("kind") == "check" else _SNAP_FORM
    return HTMLResponse(_SNAP_HTML.replace("{{BODY}}", form.replace("{{TOK}}", tok).replace("{{BY}}", _html.escape(d.get("by") or ""))))


@app.post("/snap/{tok}/upload")
async def snap_upload(tok: str, request: Request):
    d = _snap_get(tok)
    if not d:
        raise HTTPException(410, "הקישור פג — פתחו קוד חדש מהמחשב")
    if len(d.get("files") or []) >= _SNAP_MAX_PAGES:
        raise HTTPException(409, f"עד {_SNAP_MAX_PAGES} עמודים בקישור אחד")
    form = await request.form()
    up = form.get("file")
    if up is None or isinstance(up, str):
        raise HTTPException(400, "לא נבחר קובץ")
    data = await up.read()
    if not data or len(data) > _CHAT_MAX_FILE:
        raise HTTPException(400, "קובץ ריק או גדול מדי (עד 15MB)")
    from starlette.concurrency import run_in_threadpool
    f = await run_in_threadpool(_chat_blob_store, data, (up.content_type or "application/octet-stream")[:100],
                                (up.filename or "חשבונית-טלפון.jpg")[:200], 1)
    if not ((f["attach_mime"] or "").startswith("image/") or f["attach_mime"] == "application/pdf"):
        raise HTTPException(400, "צריך תמונה או PDF")
    d = _snap_get(tok) or d   # קריאה טרייה — שני עמודים ברצף מהר
    d.setdefault("files", []).append({k: f[k] for k in ("attach_key", "attach_name", "attach_mime", "attach_size")})
    db.setting_set("snap:" + tok, json_mod.dumps(d), "snap")
    return {"ok": True, "pages": len(d["files"])}


_SNAP_HTML = """<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>צילום חשבונית · GreenOS</title>
<style>*{box-sizing:border-box}body{margin:0;font-family:-apple-system,system-ui,"Heebo",Arial,sans-serif;background:#f4f6f8;color:#16181d;
min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.c{background:#fff;border-radius:20px;padding:26px 22px;max-width:420px;width:100%;text-align:center;box-shadow:0 8px 30px rgba(0,0,0,.08)}
h1{font-size:22px;margin:6px 0 8px}p{color:#5b6170;font-size:15px;line-height:1.6;margin:0 0 18px}
.b{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;padding:16px;border-radius:14px;font-size:18px;font-weight:700;
border:0;margin-bottom:10px;cursor:pointer}.p{background:#00a884;color:#fff}.g{background:#eef1f4;color:#16181d;font-size:15px;padding:12px}
input{display:none}.ok{font-size:64px;color:#00a884}#st{font-size:15px;min-height:22px;margin-top:6px}
img{max-width:100%;border-radius:12px;margin:8px 0 14px;max-height:45vh}.brand{font-weight:800;color:#00a884;font-size:15px}</style></head>
<body><div class="c"><div class="brand">GreenOS</div>{{BODY}}</div></body></html>"""

_SNAP_FORM_CHECK = """<h1>צילום צ'ק</h1><p>הניחו את הצ'ק על משטח כהה ומישורי, צלמו מלמעלה — כל הצ'ק בתמונה, חד ובלי צל. הוא יופיע אצל {{BY}} במחשב והפרטים ימולאו אוטומטית.</p>
<img id="pv" style="display:none">
<label class="b p" id="cam">📷 צלם צ'ק<input type="file" accept="image/*" capture="environment" onchange="go(this.files[0])"></label>
<label class="b g">בחירה מהגלריה<input type="file" accept="image/*" onchange="go(this.files[0])"></label>
<div id="st"></div>
<script>
async function go(f){ if(!f) return; const st=document.getElementById('st');
  const pv=document.getElementById('pv'); pv.src=URL.createObjectURL(f); pv.style.display='block';
  st.textContent='שולח…'; st.style.color='#5b6170';
  const fd=new FormData(); fd.append('file',f,f.name||'check.jpg');
  try{ const r=await fetch('/snap/{{TOK}}/upload',{method:'POST',body:fd}); const j=await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.detail||'השליחה נכשלה');
    document.querySelector('.c').innerHTML='<div class="brand">GreenOS</div><div class="ok">✓</div><h1>נשלח למחשב</h1><p>הצ&#39;ק מופיע עכשיו בטופס במחשב והפרטים מפוענחים. אפשר לסגור את הדף.</p>';
  }catch(e){ st.textContent=e.message+' — נסו שוב'; st.style.color='#dc2626'; } }
</script>"""

_SNAP_FORM = """<h1>צילום חשבונית</h1><p>צלמו את החשבונית או תעודת המשלוח — ישר, באור טוב, כל הדף בתמונה. היא תופיע אצל {{BY}} במחשב. כמה עמודים? צלמו אחד אחרי השני.</p>
<img id="pv" style="display:none">
<label class="b p" id="cam">📷 צלם חשבונית<input type="file" accept="image/*" capture="environment" onchange="go(this.files[0])"></label>
<label class="b g">בחירה מהגלריה / קובץ PDF<input type="file" accept="image/*,application/pdf" onchange="go(this.files[0])"></label>
<div id="st"></div>
<button class="b g" id="done" style="display:none;margin-top:10px" onclick="fin()">סיימתי</button>
<script>
async function go(f){ if(!f) return; const st=document.getElementById('st');
  if(f.type.startsWith('image/')){ const pv=document.getElementById('pv'); pv.src=URL.createObjectURL(f); pv.style.display='block'; }
  st.textContent='שולח…'; st.style.color='#5b6170';
  const fd=new FormData(); fd.append('file',f,f.name||'invoice.jpg');
  try{ const r=await fetch('/snap/{{TOK}}/upload',{method:'POST',body:fd}); const j=await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.detail||'השליחה נכשלה');
    document.getElementById('pv').style.display='none';
    document.getElementById('cam').firstChild.textContent='📷 צלם עמוד נוסף';
    document.getElementById('done').style.display='flex';
    st.innerHTML='<b style="color:#00a884">✓ עמוד '+j.pages+' נשלח למחשב.</b><br>לחשבונית יש עוד עמוד? צלמו אותו. אם לא — סיימתם.';
    st.style.color='#16181d';
  }catch(e){ st.textContent=e.message+' — נסו שוב'; st.style.color='#dc2626'; } }
function fin(){ document.querySelector('.c').innerHTML='<div class="brand">GreenOS</div><div class="ok">✓</div><h1>נשלח למחשב</h1><p>כל העמודים מופיעים בטופס במחשב. אפשר לסגור את הדף.</p>'; }
</script>"""


@app.get("/api/chat/file/{uid}")
def chat_file(uid: str, t: str = "", dl: int = 0):
    import hmac
    import wa
    key = "chat:" + uid
    if not re.fullmatch(r"[0-9a-f]{32}", uid) or not hmac.compare_digest(t or "", wa.media_token(key)):
        raise HTTPException(403, "קישור לא תקין")
    got = db.wa_media_blob_get(key)
    if not got:
        raise HTTPException(404, "הקובץ לא נמצא")
    mime, data = got
    hdr = {"Cache-Control": "private, max-age=604800"}
    if dl:
        hdr["Content-Disposition"] = "attachment"
    return _Resp(content=data, media_type=mime or "application/octet-stream", headers=hdr)


class ChatReadIn(BaseModel):
    last_id: int
    topic_id: int = 0


@app.post("/api/chat/read")
def chat_read(body: ChatReadIn):
    u = _chat_user()
    db.chat_read_set(u["id"], body.last_id, body.topic_id)
    return {"ok": True, "unread": _chat_unread(u)}


def _chat_msg_for(u, mid):
    m = db.chat_get(mid)
    if not m:
        raise HTTPException(404, "העדכון לא נמצא")
    _chat_topic_for(u, int(m.get("topic_id") or 0))
    return m


@app.post("/api/chat/{mid}/like")
def chat_like(mid: int):
    u = _chat_user()
    _chat_msg_for(u, mid)
    likes = db.chat_like_toggle(mid, u["id"])
    if likes is None:
        raise HTTPException(400, "אי אפשר לסמן אהבתי על זה")
    return {"ok": True, "likes": likes}


class ChatEditIn(BaseModel):
    text: str


@app.post("/api/chat/{mid}/edit")
def chat_edit_ep(mid: int, body: ChatEditIn):
    u = _chat_user()
    _chat_msg_for(u, mid)
    text = (body.text or "").strip()[:4000]
    if not text:
        raise HTTPException(400, "עדכון ריק")
    if not db.chat_edit(mid, u["id"], text):
        raise HTTPException(403, "אפשר לערוך רק עדכון שלך")
    return {"ok": True}


@app.post("/api/chat/{mid}/delete")
def chat_del(mid: int):
    u = _chat_user()
    # בעלים מוחקים גם הודעות של סוכנים (פאבל / Claude) — אין להן "כותב" שיכול למחוק (21/10)
    if not db.chat_delete(mid, u["id"], agent_too=u["role"] == "owner"):
        raise HTTPException(403, "אפשר למחוק רק הודעה שלך")
    return {"ok": True}


@app.get("/api/chat/wa-links")
def chat_wa_links():
    """נושאי צוות שמקושרים לשיחות וואטסאפ (שהמשתמש רשאי לראות) — לסימון בשיחה וברשימה.
    מפתח = 9 הספרות האחרונות של הטלפון (972.../05... זהים)."""
    u = _current_user()
    if u is None:
        return {"links": {}}
    vis = _chat_visible(u)
    unread = _chat_unread(u, vis)["by_topic"]
    links: dict = {}
    for t in db.topic_list("all", limit=500):
        ph = re.sub(r"\D", "", t.get("wa_phone") or "")
        if len(ph) < 9 or (vis is not None and t["id"] not in vis):
            continue
        links.setdefault(ph[-9:], []).append({"id": t["id"], "title": t["title"], "kind": t["kind"],
                                              "status": t["status"], "unread": unread.get(str(t["id"]), 0)})
    for v in links.values():
        v.sort(key=lambda x: (x["status"] == "done", -x["id"]))
    return {"links": links}


@app.get("/api/chat/push-key")
def chat_push_key():
    _chat_user()
    import wa_push
    return {"key": wa_push.VAPID_PUBLIC}


class ChatPushSub(BaseModel):
    sub: dict
    ua: str = ""


@app.post("/api/chat/push-subscribe")
def chat_push_subscribe(body: ChatPushSub):
    """הפעלת התראות למשתמש מחובר (גם בלי הרשאת וואטסאפ) — המכשיר משויך אליו."""
    u = _chat_user()
    import wa_push
    out = wa_push.subscribe(body.sub, body.ua)
    db.wa_push_sub_set_user((body.sub or {}).get("endpoint", ""), u["id"])
    return out


def _ua_short(ua: str) -> str:
    ua = ua or ""
    return ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua
            else "Mac" if "Macintosh" in ua else "Windows" if "Windows" in ua else "מכשיר")


@app.get("/api/chat/push-status")
def chat_push_status():
    """לכל משתמש: אילו מכשירים יקבלו ממנו התראות צוות (מכשירים משויכים)."""
    _chat_user()
    by: dict = {}
    for sub in db.wa_push_subs():
        if sub.get("user_id"):
            by.setdefault(int(sub["user_id"]), []).append(_ua_short(sub.get("ua")))
    return {"devices": {str(k): v for k, v in by.items()}}


@app.post("/api/chat/push-test")
def chat_push_test():
    """התראת בדיקה רק למכשירים שלי — לבדיקה עם אייפון נעול."""
    u = _chat_user()
    import wa_push
    n = wa_push.send_to_all(title="GreenOS · בדיקת צוות", body=f"{u['name']}, ככה תיראה התראה על תיוג או נושא חדש",
                            url="/?chat=1", kind="chat", tag="chat-test", user_ids=[u["id"]])
    return {"sent": n}


# ── 🟩 GreenDay · לוח מוצרים (בעלים בלבד; שלב 1 = חלון ל-Monday, כתיבה ישירה אליו) ──
def _gd_owner():
    """בעלים מחוברים, או סוכן מקומי (מפתח ניהול + X-Agent, לא מדפדפן) — בשם הסוכן."""
    u = _current_user()
    if u is None:
        a = _perms.ACTOR.get()
        if a and a.get("agent"):
            return {"id": 0, "name": a["name"], "role": "agent"}
        raise HTTPException(403, "לוח המוצרים פתוח לבעלים בלבד")
    if u["role"] != "owner":
        raise HTTPException(403, "לוח המוצרים פתוח לבעלים בלבד")
    return u


def _gd_light(p: dict) -> dict:
    return {k: p.get(k) for k in ("monday_id", "name", "grp", "status", "price", "pos_sku", "colors", "storages",
                                  "notes", "image_link", "wc_id", "list_type", "mdate", "monday_created",
                                  "monday_updated", "n_updates", "n_subs")}


@app.get("/api/greenday/board")
def gd_board():
    _gd_owner()
    import greenday as gd
    return {"groups": [{"id": g, "title": t, "color": c} for g, t, c in gd.GROUPS],
            "statuses": [{"label": l, "color": c} for l, c in gd.STATUSES],
            "storages": gd.STORAGES, "list_types": gd.LIST_TYPES,
            "products": [_gd_light(p) for p in db.gd_products_list()],
            "reminders": db.gd_reminders_open(), "today": _gd_today(),
            "mode": "primary" if gd.is_primary() else "mirror",
            "synced_at": int(db.setting_get("greenday_synced_at") or 0),
            "full_synced_at": int(db.setting_get("greenday_full_synced_at") or 0)}


@app.get("/api/greenday/products/{mid}")
def gd_product(mid: str):
    _gd_owner()
    p = db.gd_product_get(mid)
    if not p:
        raise HTTPException(404, "המוצר לא נמצא")
    import greenday as gd
    for u in p.get("updates") or []:   # כותב אמיתי (אודי) במקום בעל הטוקן (Asi)
        u["author"], u["body"], u["gd"] = gd.split_author(u.get("body") or "", u.get("author") or "")
        u["gd"] = u["gd"] or str(u.get("monday_id") or "").startswith("gdu")
        for r in u.get("replies") or []:
            r["author"], r["body"], _x = gd.split_author(r.get("body") or "", r.get("author") or "")
    p["reminders"] = db.gd_reminders_for(mid)
    p["topics"] = [{k: x.get(k) for k in ("id", "title", "kind", "status", "assignees", "created_name", "last_ts")}
                   for x in db.topics_for_gd(mid)]
    return {"product": p, "monday_url": "" if str(mid).startswith("gd") else gd.item_url(mid),
            "mode": "primary" if gd.is_primary() else "mirror"}


# ── תזכורות פנימיות על מוצר (18/10/2026, אסי) — לא תלויות בקבוצה: קופצות גם כשהמוצר בארכיון ──
def _gd_today() -> str:
    from zoneinfo import ZoneInfo as _ZIr
    return datetime.now(_ZIr("Asia/Jerusalem")).strftime("%Y-%m-%d")


class GdReminderIn(BaseModel):
    due: str
    text: str


def _gd_due_ok(due: str) -> str:
    try:
        return datetime.strptime((due or "").strip()[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "תאריך לא תקין")


@app.post("/api/greenday/products/{mid}/reminders")
def gd_reminder_create(mid: str, body: GdReminderIn):
    u = _gd_owner()
    if not db.gd_product_get(mid):
        raise HTTPException(404, "המוצר לא נמצא")
    due, text = _gd_due_ok(body.due), (body.text or "").strip()[:500]
    if not text:
        raise HTTPException(400, "חסר טקסט לתזכורת")
    rid = db.gd_reminder_add(mid, due, text, u["name"])
    db.gd_update_add(mid, u["name"], f"נקבעה תזכורת ל-{datetime.strptime(due, '%Y-%m-%d').strftime('%d/%m/%y')}: {text}")
    return {"ok": True, "id": rid, "reminders": db.gd_reminders_for(mid)}


class GdReminderAct(BaseModel):
    action: str                 # done | undo | delete | edit
    due: str = ""
    text: str = ""


@app.post("/api/greenday/reminders/{rid}")
def gd_reminder_act(rid: int, body: GdReminderAct):
    u = _gd_owner()
    r = db.gd_reminder_get(rid)
    if not r:
        raise HTTPException(404, "התזכורת לא נמצאה")
    if body.action == "done":
        db.gd_reminder_done(rid, u["name"])
        db.gd_update_add(r["product_mid"], u["name"], f"תזכורת טופלה: {r['text']}")
    elif body.action == "undo":
        db.gd_reminder_done(rid, u["name"], undo=True)
    elif body.action == "delete":
        db.gd_reminder_delete(rid)
    elif body.action == "edit":
        due = _gd_due_ok(body.due or r["due_date"])
        db.gd_reminder_set(rid, due, (body.text or r["text"]).strip()[:500])
        if due != r["due_date"]:
            db.gd_update_add(r["product_mid"], u["name"],
                             f"התזכורת נדחתה ל-{datetime.strptime(due, '%Y-%m-%d').strftime('%d/%m/%y')}: {body.text or r['text']}")
    else:
        raise HTTPException(400, "פעולה לא מוכרת")
    return {"ok": True, "reminders": db.gd_reminders_for(r["product_mid"])}


def _greenday_reminders_job():
    """כל 15 דק': תזכורות שהגיע יומן (שעון ישראל, מ-09:00) → push לבעלים + עדכון במוצר, פעם אחת."""
    try:
        from zoneinfo import ZoneInfo as _ZIr
        now = datetime.now(_ZIr("Asia/Jerusalem"))
        if now.hour < 9:
            return
        due = db.gd_reminders_due(now.strftime("%Y-%m-%d"))
        if not due:
            return
        owners = [x["id"] for x in db.users_list() if x.get("role") == "owner" and x.get("active")]
        import wa_push
        for r in due:
            name = r.get("product_name") or ""
            try:
                wa_push.send_to_all(title="תזכורת GreenDay", body=f"{name}: {r['text']}"[:180],
                                    url=f"/?gd={r['product_mid']}", kind="greenday",
                                    tag=f"gdr{r['id']}", user_ids=owners)
            except Exception as e:  # noqa: BLE001
                logger.warning("gd reminder push failed: %s", e)
            db.gd_update_add(r["product_mid"], "תזכורת", f"תזכורת להיום: {r['text']}")
            db.gd_reminder_notified(r["id"])
            logger.info("gd reminder fired: %s (%s)", r["id"], name)
    except Exception as e:  # noqa: BLE001
        logger.warning("gd reminders job failed: %s", e)


class GdPatch(BaseModel):
    field: str
    value: Optional[object] = None


@app.post("/api/greenday/products/{mid}")
def gd_product_patch(mid: str, body: GdPatch):
    """עריכת שדה → נכתב מיד ל-Monday (שם הסוכנים קוראים) → מושכים חזרה ל-DB."""
    _gd_owner()
    import greenday as gd
    if not db.gd_product_get(mid):
        raise HTTPException(404, "המוצר לא נמצא")
    try:
        if body.field == "grp":
            gd.move_group(mid, str(body.value or ""))
        else:
            v = body.value
            if body.field == "storages":
                v = [x for x in (v or []) if x in gd.STORAGES]
            elif body.field == "list_type":
                v = [x for x in ([v] if isinstance(v, str) else (v or [])) if x in gd.LIST_TYPES]
            elif body.field == "name" and not str(v or "").strip():
                raise ValueError("חסר שם")
            gd.set_field(mid, body.field, v)
        gd.refresh_item(mid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, f"Monday: {e}")
    return {"ok": True, "product": _gd_light(next((p for p in db.gd_products_list() if p["monday_id"] == mid), {}))}


class GdCreate(BaseModel):
    name: str
    grp: str = "topics"
    values: dict = {}
    update: str = ""


@app.post("/api/greenday/products")
def gd_product_create(body: GdCreate):
    """מוצר חדש — נוצר ב-Monday (בקבוצה שבחרו, ברירת מחדל: מוצרים חדשים) כך שהסוכנים יאספו אותו."""
    u = _gd_owner()
    import greenday as gd
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "חסר שם מוצר")
    if body.grp not in gd.GROUP_IDS:
        raise HTTPException(400, "קבוצה לא מוכרת")
    vals = dict(body.values or {})
    vals.setdefault("status", "ממתין")
    try:
        mid = gd.create_item(name, body.grp, vals)
        if (body.update or "").strip():
            gd.create_update(mid, u["name"], body.update.strip())
        gd.refresh_item(mid)
    except RuntimeError as e:
        raise HTTPException(502, f"Monday: {e}")
    return {"ok": True, "monday_id": mid}


@app.get("/api/greenday/wc-find")
def gd_wc_find(q: str = ""):
    """בחירת מוצר קיים באתר לבקשת "עדכון למוצר קיים" — לפי מספר מוצר (ID) או שם. רמה של מוצר
    (לא וריאציות), כולל טיוטות, עם תמונה/צבעים לזיהוי מהיר."""
    _gd_owner()
    creds = _wc_creds()
    q = (q or "").strip()
    if not creds or len(q) < 2:
        return {"results": []}
    base, k, s = creds
    import requests as _rq
    import re as _re
    try:
        m = _re.search(r"(?:post=|^)(\d{3,7})$", q) or _re.search(r"[?&]p=(\d+)", q)
        if m:
            r = _rq.get(f"{base}/wp-json/wc/v3/products/{int(m.group(1))}", auth=(k, s), timeout=15)
            prods = [r.json()] if r.ok else []
        else:
            slug = q.rstrip("/").split("/product/")[-1].split("/")[0] if "/product/" in q else ""
            params = {"slug": slug} if slug else {"search": q, "per_page": 12, "status": "any"}
            r = _rq.get(f"{base}/wp-json/wc/v3/products", params=params, auth=(k, s), timeout=20)
            prods = r.json() if r.ok and isinstance(r.json(), list) else []
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"חיפוש באתר נכשל: {e}")
    out = []
    for p in prods:
        if not isinstance(p, dict) or p.get("status") == "trash":
            continue
        colors = next((a.get("options") or [] for a in (p.get("attributes") or []) if "צבע" in (a.get("name") or "")), [])
        out.append({"id": p.get("id"), "name": p.get("name") or "", "status": p.get("status"), "type": p.get("type"),
                    "sku": p.get("sku") or "", "price": p.get("price") or "", "permalink": p.get("permalink") or "",
                    "image": ((p.get("images") or [{}])[0] or {}).get("src", ""), "colors": colors[:8]})
    return {"results": out}


class GdUpdateIn(BaseModel):
    text: str


@app.post("/api/greenday/products/{mid}/update")
def gd_product_update(mid: str, body: GdUpdateIn):
    """עדכון (הוראות לסוכנים — קטגוריות, תכונות, אחריות) → נכתב ל-Monday בשם הכותב."""
    u = _gd_owner()
    import greenday as gd
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "עדכון ריק")
    try:
        gd.create_update(mid, u["name"], text[:8000])
        gd.refresh_item(mid)
    except RuntimeError as e:
        raise HTTPException(502, f"Monday: {e}")
    return {"ok": True, "product": db.gd_product_get(mid)}


class GdBulk(BaseModel):
    ids: list
    action: str          # grp | status
    value: str


def _gd_delete(ids) -> int:
    """מחיקת מוצרים מהלוח (22/10, אסי). מחיקה רכה — לא מוצג ולא נאסף ע"י הסוכנים. רק במצב "מקור"
    (במצב מראה הסנכרון מ-Monday היה מחזיר אותם). פריט ששודר מחשבונית ספק — מסומן שוב כלא-שודר,
    כדי שאפשר יהיה לשדר אותו מחדש."""
    import greenday as gd
    if not gd.is_primary():
        raise HTTPException(400, "מחיקה זמינה רק כש-GreenDay הוא המקור")
    ids = {str(x) for x in ids}
    db.gd_mark_deleted_ids(ids)
    for si in db.si_list():
        res = si.get("result") or {}
        sent = res.get("sent") or {}
        keep = {k: v for k, v in sent.items() if str((v or {}).get("monday_id")) not in ids}
        if keep != sent:
            res["sent"] = keep
            db.si_set(si["id"], result=res)
    logger.info("greenday delete: %s", sorted(ids))
    return len(ids)


@app.delete("/api/greenday/products/{mid}")
def gd_product_delete(mid: str):
    _gd_owner()
    if not db.gd_product_get(mid):
        raise HTTPException(404, "המוצר לא נמצא")
    _gd_delete([mid])
    return {"ok": True}


@app.post("/api/greenday/bulk")
def gd_bulk(body: GdBulk):
    """פעולה על כמה מוצרים (העברת קבוצה / ארכיון / סטטוס) — כל אחד נכתב ל-Monday."""
    _gd_owner()
    import greenday as gd
    ids = [str(x) for x in (body.ids or [])][:200]
    if not ids:
        raise HTTPException(400, "לא נבחרו מוצרים")
    if body.action == "grp" and body.value not in gd.GROUP_IDS:
        raise HTTPException(400, "קבוצה לא מוכרת")
    if body.action == "status" and body.value not in gd.STATUS_LABELS:
        raise HTTPException(400, "סטטוס לא מוכר")
    if body.action == "delete":
        return {"ok": True, "done": _gd_delete(ids), "failed": []}
    if body.action not in ("grp", "status"):
        raise HTTPException(400, "פעולה לא מוכרת")
    done, failed = [], []
    for mid in ids:
        try:
            if body.action == "grp":
                gd.move_group(mid, body.value)
            else:
                gd.set_field(mid, "status", body.value)
            done.append(mid)
        except Exception as e:  # noqa: BLE001
            failed.append({"id": mid, "error": str(e)[:150]})
    try:
        gd.refresh_items(done)
    except Exception as e:  # noqa: BLE001
        logger.warning("greenday bulk refresh failed: %s", e)
    return {"ok": not failed, "done": len(done), "failed": failed}


@app.post("/api/greenday/products/{mid}/update/{uid}")
def gd_product_update_edit(mid: str, uid: str, body: GdUpdateIn):
    """עריכת עדכון — רק עדכון שנכתב ב-GreenDay ע"י אותו משתמש. נשמר גם ב-Monday (edit_update)."""
    u = _gd_owner()
    import greenday as gd
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "עדכון ריק")
    p = db.gd_product_get(mid)
    up = next((x for x in (p or {}).get("updates") or [] if str(x["monday_id"]) == str(uid)), None)
    if not up:
        raise HTTPException(404, "העדכון לא נמצא")
    author, _b, via_gd = gd.split_author(up.get("body") or "", up.get("author") or "")
    via_gd = via_gd or str(uid).startswith("gdu")   # עדכון שנכתב ב-GreenDay במצב מקור
    if not via_gd or author != u["name"]:
        raise HTTPException(403, "אפשר לערוך רק עדכון שכתבת ב-GreenDay")
    try:
        gd.edit_update(uid, u["name"], text[:8000])
        gd.refresh_item(mid)
    except RuntimeError as e:
        raise HTTPException(502, f"Monday: {e}")
    return {"ok": True}


@app.get("/api/greenday/agent/items")
def gd_agent_items(groups: str = "topics"):
    """לסוכנים (גלי/יובל/QA/בריאות): פריטים מלאים כולל עדכונים — במקום Monday."""
    _gd_owner()
    import greenday as gd
    gs = [g for g in groups.split(",") if g in gd.GROUP_IDS]
    out = []
    for lp in db.gd_products_list():
        if lp["grp"] in gs:
            out.append(_gd_agent_item(lp["monday_id"]))
    return {"items": [x for x in out if x], "mode": "primary" if gd.is_primary() else "mirror"}


def _gd_agent_item(mid):
    import greenday as gd
    p = db.gd_product_get(mid)
    if not p:
        return None
    for u in p.get("updates") or []:
        u["author"], u["body"], _x = gd.split_author(u.get("body") or "", u.get("author") or "")
    p["updates"] = [{"author": u["author"], "body": u["body"], "created_at": u.get("created_at")} for u in p.get("updates") or []]
    return p


@app.get("/api/greenday/agent/items/{mid}")
def gd_agent_item(mid: str):
    _gd_owner()
    p = _gd_agent_item(mid)
    if not p:
        raise HTTPException(404, "הפריט לא נמצא")
    return {"item": p}


class GdMode(BaseModel):
    mode: str   # mirror | primary


@app.post("/api/greenday/mode")
def gd_set_mode(body: GdMode, x_admin_key: Optional[str] = Header(None)):
    """מעבר: primary = GreenDay מקור האמת (Monday מוקפא). mirror = חזרה לשלב 1. בעלים בלבד (או מפתח מהשרת)."""
    u = _current_user()
    if u is None:
        _require_admin(x_admin_key)
    elif u["role"] != "owner":
        raise HTTPException(403, "בעלים בלבד")
    if body.mode not in ("mirror", "primary"):
        raise HTTPException(400, "mode לא מוכר")
    db.setting_set("greenday_mode", body.mode, by=(u or {}).get("name", "server"))
    try:
        _tg_admin(f"🟩 GreenDay mode → <b>{body.mode}</b>")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "mode": body.mode}


# ── 🟩 הרצת סוכנים ידנית + מצב הסוכנים (הם רצים על המק של אסי — השרת רק מתווך) ──
def _gd_agents_state() -> dict:
    import time as _t
    def _j(k):
        try:
            return json_mod.loads(db.setting_get(k) or "{}")
        except Exception:  # noqa: BLE001
            return {}
    hb, req = _j("greenday_agents_hb"), _j("greenday_run_request")
    now = int(_t.time())
    return {"request": req, "ack_ts": int(db.setting_get("greenday_run_ack") or 0),
            "heartbeat": hb, "mac_seen_ago": (now - int(hb.get("ts") or 0)) if hb.get("ts") else None, "now": now}


@app.get("/api/greenday/agents")
def gd_agents():
    _gd_owner()
    return _gd_agents_state()


@app.post("/api/greenday/run")
def gd_run_agents():
    """בקשת הרצה מיידית (גם בשישי/שבת/אחרי השעות) — המק קולט תוך דקה ופותח חלון של 3 שעות."""
    u = _gd_owner()
    import time as _t
    db.setting_set("greenday_run_request", json_mod.dumps({"ts": int(_t.time()), "by": u["name"]}, ensure_ascii=False), by=u["name"])
    return _gd_agents_state()


class GdHeartbeat(BaseModel):
    running: dict = {}
    queue: dict = {}
    manual_until: int = 0
    handled_request_ts: int = 0


@app.post("/api/greenday/agents/heartbeat")
def gd_agents_heartbeat(body: GdHeartbeat):
    """שולח המשימות במק מדווח כל דקה: מי רץ, כמה בתור, ואם קלט בקשה ידנית."""
    _gd_owner()
    import time as _t
    db.setting_set("greenday_agents_hb", json_mod.dumps({"ts": int(_t.time()), "running": body.running,
                                                    "queue": body.queue, "manual_until": body.manual_until},
                                                   ensure_ascii=False), by="dispatcher")
    if body.handled_request_ts:
        db.setting_set("greenday_run_ack", str(int(body.handled_request_ts)), by="dispatcher")
    return {"ok": True, "request": _gd_agents_state()["request"]}


@app.post("/api/greenday/sync")
def gd_sync_now(full: int = 0):
    _gd_owner()
    import greenday as gd
    try:
        return gd.sync(full=bool(full))
    except RuntimeError as e:
        raise HTTPException(502, f"Monday: {e}")


# ── 📦 GreenDay · סנכרון מלאי ספקים (19/10/2026, אסי) — בעלים בלבד; הלוגיקה ב-supplier_stock.py ──
# דוח זמינות שבועי מהיבואן → תצוגה מקדימה (dry-run) → "אשר וסנכרן" (thread + התקדמות חיה).
# ⛔ סנכרון חסום עד שכל שורה בדוח מותאמת+מאושרת או מסומנת "לא נמכר אצלנו".
def _ss_wc():
    import supplier_stock as ss
    return ss.WC.from_env()


def _ss_sup(sid: int) -> dict:
    s = db.ss_supplier_get(sid)
    if not s or not s.get("active"):
        raise HTTPException(404, "הספק לא נמצא")
    return s


def _ss_plan_out(plan: dict) -> dict:
    plan = dict(plan)
    plan.pop("_products", None)
    for p in plan.get("rows") or []:
        p.pop("_desc", None)
    import supplier_stock as ss
    plan["groups"] = [{"id": g, "title": t} for g, t in ss.GROUPS]
    return plan


@app.get("/api/greenday/stock/suppliers")
def ss_suppliers_list():
    _gd_owner()
    import supplier_stock as ss
    ss.ensure_seed()
    out = []
    for s in db.ss_suppliers():
        last = db.ss_report_last(s["id"])
        runs = db.ss_runs(s["id"], limit=1)
        maps = db.ss_map_all(s["id"])
        age = ss.report_age_days(last["uploaded_at"]) if last else None
        out.append({"id": s["id"], "name": s["name"], "config": s["config"], "last_report": last,
                    "report_age_days": round(age, 1) if age is not None else None,
                    "stale": age is None or age > ss.STALE_DAYS,
                    "last_run": runs[0] if runs else None,
                    "map_stats": {"total": len(maps), "confirmed": sum(1 for m in maps.values() if m.get("confirmed")),
                                  "ignored": sum(1 for m in maps.values() if m.get("ignored"))}})
    return {"suppliers": out, "defaults": ss.DEFAULT_CONFIG, "wc": bool(_ss_wc())}


class SsSupplierIn(BaseModel):
    id: Optional[int] = None
    name: str
    config: dict = {}


@app.post("/api/greenday/stock/suppliers")
def ss_supplier_save(body: SsSupplierIn):
    _gd_owner()
    import supplier_stock as ss
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "חסר שם ספק")
    cfg_ = {**ss.DEFAULT_CONFIG, **(body.config or {})}
    try:
        for k, v in (cfg_.get("columns") or {}).items():
            if v not in (None, ""):
                ss.col_idx(v)
        if cfg_.get("note_lead_regex"):
            re.compile(cfg_["note_lead_regex"])
    except (ValueError, re.error) as e:
        raise HTTPException(400, f"הגדרה לא חוקית: {e}")
    for k in ("in_values", "out_values", "note_keep"):
        cfg_[k] = [str(x).strip() for x in (cfg_.get(k) or []) if str(x).strip()]
    if not cfg_["in_values"] or not cfg_["out_values"]:
        raise HTTPException(400, "צריך לפחות ערך אחד ל'במלאי' ואחד ל'אזל'")
    if body.id:
        _ss_sup(body.id)
    sid = db.ss_supplier_save(name, cfg_, sid=body.id)
    return {"id": sid}


class SsUploadIn(BaseModel):
    file_name: str
    content_b64: str


@app.post("/api/greenday/stock/suppliers/{sid}/upload")
def ss_upload(sid: int, body: SsUploadIn):
    """העלאת דוח → פרסור → שמירה → הצעות התאמה → תצוגה מקדימה."""
    u = _gd_owner()
    import supplier_stock as ss
    sup = _ss_sup(sid)
    fn = (body.file_name or "").strip()
    if not fn.lower().endswith((".xlsx", ".xlsm", ".csv", ".txt")):
        raise HTTPException(400, "קובץ xlsx או csv בלבד")
    try:
        content = ss.decode_upload(body.content_b64)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "הקובץ לא נקרא")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(400, "הקובץ גדול מדי")
    try:
        rows = ss.parse_report(content, fn, sup["config"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"פרסור הקובץ נכשל: {e}")
    if not rows:
        raise HTTPException(400, "לא נמצאו שורות נתונים (ברקוד + זמינות מוכרת) — בדקו את מיפוי העמודות בהגדרות הספק")
    rid = db.ss_report_add(sid, fn, u["name"], rows)
    wc = _ss_wc()
    try:
        stats = ss.suggest_mappings(sid, rows, wc, report_id=rid)
    except Exception as e:  # noqa: BLE001
        logger.warning("supplier stock suggest failed: %s", e)
        stats = {"error": str(e)[:200]}
    try:
        plan = ss.plan_for_report(sid, rid, wc)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"קריאת האתר נכשלה: {e}")
    out = _ss_plan_out(plan)
    out["suggest"] = stats
    return out


@app.get("/api/greenday/stock/reports/{rid}/preview")
def ss_preview(rid: int, fresh: int = 0):
    _gd_owner()
    import supplier_stock as ss
    rep = db.ss_report_get(rid)
    if not rep:
        raise HTTPException(404, "הדוח לא נמצא")
    if fresh:   # "רענון מול האתר" — גם מחפש התאמות חדשות (ליסט שעלה מאז ההעלאה, כולל ברקוד שסומן 'לא נמכר')
        try:
            ss.suggest_mappings(rep["supplier_id"], rep["rows"], _ss_wc(), report_id=rid)
        except Exception as e:  # noqa: BLE001
            logger.warning("supplier stock re-suggest failed: %s", e)
    try:
        plan = ss.plan_for_report(rep["supplier_id"], rid, _ss_wc(), fresh=bool(fresh))
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"קריאת האתר נכשלה: {e}")
    return _ss_plan_out(plan)


@app.get("/api/greenday/stock/suppliers/{sid}/last-preview")
def ss_last_preview(sid: int):
    """התצוגה המקדימה של הדוח האחרון (פתיחה חוזרת של הטאב)."""
    _gd_owner()
    last = db.ss_report_last(sid)
    if not last:
        return {"empty": True}
    return ss_preview(last["id"])


class SsMapIn(BaseModel):
    barcode: str
    action: str                      # confirm | ignore | unignore | set | clear
    wc_product_id: Optional[int] = None
    wc_variation_id: Optional[int] = None
    label: str = ""


@app.post("/api/greenday/stock/suppliers/{sid}/mapping")
def ss_mapping(sid: int, body: SsMapIn):
    u = _gd_owner()
    import supplier_stock as ss
    _ss_sup(sid)
    if body.action == "set" and body.wc_product_id:
        # אימות מול האתר שהיחידה קיימת (ושאם המוצר משתנה — נבחרה וריאציה)
        wc = _ss_wc()
        if wc:
            prods = ss.fetch_products(wc, [body.wc_product_id], fresh=True)
            unit, prod = ss.resolve_unit(prods, body.wc_product_id, body.wc_variation_id)
            if not unit:
                raise HTTPException(400, "היחידה לא נמצאה באתר" if not prod else "מוצר משתנה — צריך לבחור וריאציה")
    try:
        m = ss.map_action(sid, body.barcode, body.action, u["name"], pid=body.wc_product_id,
                          vid=body.wc_variation_id, label=body.label)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "map": m}


class SsConfirmIn(BaseModel):
    report_id: Optional[int] = None


@app.post("/api/greenday/stock/suppliers/{sid}/mapping/confirm-certain")
def ss_mapping_confirm_certain(sid: int, body: SsConfirmIn):
    """"אשר את כל ההתאמות הוודאיות" — SKU זהה לברקוד + זרעים ידניים. הצעות לפי דגם נשארות לאישור פרטני."""
    u = _gd_owner()
    import supplier_stock as ss
    _ss_sup(sid)
    bcs = None
    if body.report_id:
        rep = db.ss_report_get(body.report_id)
        bcs = {r["barcode"] for r in (rep or {}).get("rows") or []}
    return {"confirmed": ss.confirm_certain(sid, u["name"], bcs)}


@app.get("/api/greenday/stock/wc-search")
def ss_wc_search(q: str = ""):
    _gd_owner()
    import supplier_stock as ss
    q = (q or "").strip()
    if len(q) < 2:
        return {"items": []}
    wc = _ss_wc()
    if not wc:
        raise HTTPException(503, "אין חיבור לאתר (WC_* חסרים)")
    try:
        return {"items": ss.wc_search(wc, q)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"החיפוש באתר נכשל: {e}")


def _ss_notify(text: str):
    import alerts as _al
    chat = os.getenv("TELEGRAM_TASKS_CHAT_ID") or os.getenv("TELEGRAM_ADMIN_CHAT", "448181407")
    _al._send(chat, text)


@app.post("/api/greenday/stock/reports/{rid}/apply")
def ss_apply(rid: int):
    """"אשר וסנכרן" — בודק חסימה, פותח רשומת ריצה ומריץ ברקע. ה-UI מושך /runs/{id} כל שנייה."""
    u = _gd_owner()
    import supplier_stock as ss
    rep = db.ss_report_get(rid)
    if not rep:
        raise HTTPException(404, "הדוח לא נמצא")
    sid = int(rep["supplier_id"])
    _ss_sup(sid)
    act = db.ss_run_active(sid)
    if act and not ss.run_is_stale(db.ss_run_get(act["id"])):
        raise HTTPException(409, "סנכרון של הספק הזה כבר רץ")
    wc = _ss_wc()
    if not wc:
        raise HTTPException(503, "אין חיבור לאתר (WC_* חסרים)")
    try:
        plan = ss.plan_for_report(sid, rid, wc)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"קריאת האתר נכשלה: {e}")
    if plan["blocked"]:
        raise HTTPException(409, f"הסנכרון חסום: {plan['n_blocked']} שורות לא מותאמות או לא מאושרות")
    run_id = db.ss_run_add(sid, rid, rep.get("file_name"), u["name"])
    base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    import threading as _th
    _th.Thread(target=ss.run_apply, args=(run_id, sid, rid, wc),
               kwargs={"notify": _ss_notify, "link": f"{base}/?gdstock={run_id}"},
               name=f"ss-run-{run_id}", daemon=True).start()
    return {"run_id": run_id}


@app.get("/api/greenday/stock/runs/{run_id}")
def ss_run_get(run_id: int):
    _gd_owner()
    r = db.ss_run_get(run_id)
    if not r:
        raise HTTPException(404, "הריצה לא נמצאה")
    return r


@app.get("/api/greenday/stock/suppliers/{sid}/runs")
def ss_runs_list(sid: int):
    _gd_owner()
    return {"runs": db.ss_runs(sid, limit=20)}


class ChatPushBind(BaseModel):
    endpoint: str


@app.post("/api/chat/push-bind")
def chat_push_bind(body: ChatPushBind):
    """מקשר את מנוי ההתראות של המכשיר הזה למשתמש המחובר — כדי שתיוג יגיע אליו."""
    u = _chat_user()
    db.wa_push_sub_set_user(body.endpoint, u["id"])
    return {"ok": True}


@app.get("/api/branches")
def branches():
    return [{"id": bid, "name": name} for bid, name in cfg.BRANCHES.items()]


def _enrich(t: dict) -> dict:
    """מוסיף שמות סניף קריאים להעברה (לשימוש כל ה-endpoints)."""
    if t:
        t["from_branch_name"] = cfg.branch_name(t.get("from_branch_id"))
        t["to_branch_name"] = cfg.branch_name(t.get("to_branch_id"))
    return t


@app.get("/api/transfers")
def transfers(branch_id: int):
    # list_in_transit כבר מחזיר את שדות הכותרת (כולל received_units/total_units/status)
    # שהכרטיסים בלוח צריכים — אין צורך ב-get_transfer פר-שורה (שמושך גם items).
    return [_enrich(t) for t in db.list_in_transit(branch_id)]


@app.get("/api/transfers/{op_id}")
def transfer_detail(op_id: str):
    t = db.get_transfer(op_id)
    if not t:
        raise HTTPException(404, "transfer not found")
    return _enrich(t)


class CloseIn(BaseModel):
    reason: Optional[str] = None
    by: Optional[str] = None


@app.post("/api/transfers/{op_id}/close")
def close_transfer(op_id: str, body: CloseIn, x_admin_key: Optional[str] = Header(None)):
    """סגירת קליטה ידנית — פריטים שלא נסרקו נרשמים כחוסר, ההעברה יוצאת מהלוח.
    סיבת 'נשאר בסניף המקור' (received=5, לא חוסר) מותרת **רק לאדמין** — אחרת פרצה
    (עובד סניף יכול להסתיר חוסר אמיתי). לא-אדמין שישלח אותה → תטופל כחוסר רגיל."""
    t = db.get_transfer(op_id)
    if not t:
        raise HTTPException(404, "transfer not found")
    is_admin = _admin_key_ok(x_admin_key)
    return _enrich(db.close_transfer(op_id, body.reason or "", body.by or "", kept_allowed=is_admin))


@app.post("/api/transfers/{op_id}/resolve")
def resolve_transfer(op_id: str, x_admin_key: Optional[str] = Header(None)):
    """תיקון אדמין: כרטיס שנסגר-כחוסר אך המכשיר בפועל תקין/הגיע ליעד → מסמן 'received'
    (יוצא מלוח 'נסגר חוסר'). לשימוש כשמתברר שהפריט במקום (כמו op 14064 בסיטי)."""
    _require_admin(x_admin_key)
    t = db.get_transfer(op_id)
    if not t:
        raise HTTPException(404, "transfer not found")
    return _enrich(db.resolve_transfer_received(op_id, "אדמין"))


class ScanIn(BaseModel):
    branch_id: int
    code: str
    op_id: Optional[str] = None
    employee: Optional[str] = None
    method: Optional[str] = None


def _resolve_main_barcode(code: str) -> str:
    """ברקוד שנסרק → הברקוד הראשי של הפריט ב-NewOrder. לפריט בקופה יכולים להיות
    כמה ברקודים (additionalBarcodes); אם נסרק ברקוד נוסף, ההעברה מכירה רק את הראשי.
    מחזיר את הברקוד הראשי (אם שונה מהנסרק), אחרת '' (לא ברקוד / לא נמצא)."""
    code = (code or "").strip()
    if len(code) < 6 or not code.isdigit():     # ברקודים ספרתיים; סריאלים מטופלים בנפרד
        return ""
    try:
        p = poller.client().find_product_by_barcode(code)
    except Exception as e:  # noqa: BLE001
        logger.warning("find_product_by_barcode failed for %s: %s", code, e)
        return ""
    main = str((p or {}).get("barcode") or "").strip()
    return main if (main and main != code) else ""


@app.post("/api/scan")
def scan(body: ScanIn):
    res = db.receive_scan(body.branch_id, body.code, body.op_id, body.employee, body.method)
    if not res.get("matched"):
        # אולי נסרק ברקוד *נוסף* של הפריט (הקופה תומכת בכמה ברקודים לפריט) — ננסה
        # למצוא את הברקוד הראשי ב-NewOrder ולקלוט לפיו.
        main_bc = _resolve_main_barcode(body.code)
        if main_bc:
            r2 = db.receive_scan(body.branch_id, main_bc, body.op_id, body.employee, body.method)
            if r2.get("matched"):
                logger.info("scan matched via additional barcode %s -> main %s", body.code, main_bc)
                res = r2
    if res.get("matched"):
        # נקלט בסניף הנכון → סוגר חריגת "לא במקום" אם הייתה פתוחה על הסריאל
        try: db.resolve_misroutes(body.code)
        except Exception as e: logger.warning("resolve_misroutes failed: %s", e)  # noqa: BLE001
    else:
        # לא תאם להעברה נכנסת → בדיקה חיה אם המכשיר שייך לסניף אחר
        try:
            mr = misroute.check(body.code, body.branch_id, body.employee or "")
            if mr: res["misroute"] = mr
        except Exception as e:  # noqa: BLE001
            logger.warning("misroute check failed: %s", e)
    res["transfer"] = _enrich(res.get("transfer"))
    return res


class ManualReceiveIn(BaseModel):
    op_id: str
    item_id: int
    employee: Optional[str] = None


@app.post("/api/scan/manual")
def scan_manual(body: ManualReceiveIn):
    """קליטה ידנית של פריט ללא סריאל וללא ברקוד (אין מה לסרוק). הגארד ב-db מוודא שאי
    אפשר לעקוף סריקה של פריט סידורי."""
    res = db.receive_item_manual(body.item_id, body.op_id, body.employee)
    res["transfer"] = _enrich(res.get("transfer"))
    return res


@app.get("/api/stats")
def stats():
    return db.stats()


# ── שידור בקשות העברה למסך הסניף ──
# טייל אחד לכל סניף יעד; בקשות חדשות לאותו יעד מצטרפות לטייל הקיים.
class BroadcastIn(BaseModel):
    branch_id: int
    line_ids: Optional[list[int]] = None     # שידור ממוקד (בקשה ממלאי חי)


@app.post("/api/admin/broadcast")
def admin_broadcast(body: BroadcastIn, x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    """משדר בקשות העברה למסך הקליטה של סניף המקור (תצוגה בלבד)."""
    d = _caller_device(x_admin_key, x_device_token)
    if d is not None:
        # נעילת סניף: מכשיר משדר רק בקשות שמערבות את הסניף שלו (אל/מ).
        # בין שני סניפים אחרים — רק דרך זרימת האישור (plan-action).
        own = _device_branch(d)
        rows = {ln["id"]: ln for ln in db.plan_list()}
        for lid in (body.line_ids or []):
            ln = rows.get(int(lid))
            if not ln or (str(ln.get("to_branch")) != own and str(ln.get("from_branch")) != own):
                raise HTTPException(403, "העברה בין סניפים אחרים — דרך אישור מנהל")
        if not body.line_ids:
            raise HTTPException(403, "שידור כללי — דרך מנהל בלבד")
    rows_before = {ln["id"]: ln for ln in db.plan_list()}
    n = db.plan_mark_broadcast(body.branch_id, body.line_ids)
    # 🔔 DM אישי לעובדים שבמשמרת בסניף המקור (לפי הסידור)
    try:
        import auto_transfer
        if body.line_ids:
            picked = [rows_before.get(int(l)) for l in body.line_ids]
        else:
            picked = [p for p in rows_before.values()
                      if str(p.get("from_branch")) == str(body.branch_id) and not p.get("bcast")]
        picked = [p for p in picked if p]
        if picked:
            lines = "\n".join(
                f"• {p.get('name') or p.get('product_id')} ×{p.get('qty', 1)}"
                f" → {cfg.branch_name(p.get('to_branch'))}" for p in picked[:20])
            auto_transfer.shift_dm_branch(
                body.branch_id,
                f"🔔 <b>בקשת העברה חדשה — {cfg.branch_name(body.branch_id)}</b>\n{lines}"
                f"\n\nנא להכין להעברה.")
    except Exception as e:  # noqa: BLE001
        logger.warning("shift DM (manual broadcast) failed: %s", e)
    return {"ok": True, "lines": n}


@app.get("/api/admin/broadcasts")
def admin_broadcasts(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"branches": db.broadcast_branches()}


@app.get("/api/broadcast")
def get_broadcast(branch_id: int):
    """ציבורי — הבקשות המשודרות לסניף, מקובצות לפי סניף יעד (טייל לכל יעד)."""
    # מעבר גרסה: שידור ישן (טבלת broadcasts) → מסמן את שורות הסניף כ-bcast=1 ומנקה
    legacy = db.broadcast_get(branch_id)
    if legacy:
        db.plan_mark_broadcast(branch_id)
        db.broadcast_clear(branch_id)
    groups = db.broadcast_groups(branch_id)
    all_lines = []
    for g in groups:
        g["to_name"] = cfg.branch_name(g["to_branch"])
        for ln in g["lines"]:
            ln["from_name"] = cfg.branch_name(ln.get("from_branch"))
            ln["to_name"] = cfg.branch_name(ln.get("to_branch"))
        all_lines.extend(g["lines"])
    _enrich_color(all_lines)   # שורות הקבוצות הן אותם dict-ים — מועשרות יחד
    return {"active": bool(groups), "groups": groups,
            "broadcast_at": groups[0]["latest"] if groups else None,
            "from_name": cfg.branch_name(branch_id), "lines": all_lines}


class DismissIn(BaseModel):
    branch_id: int
    to_branch: Optional[int] = None


@app.post("/api/broadcast/dismiss")
def dismiss_broadcast(body: DismissIn):
    """ציבורי — הסניף סוגר טייל של יעד מסוים (או הכל). השורות נשארות בתוכנית."""
    db.broadcast_dismiss_group(body.branch_id, body.to_branch)
    db.broadcast_clear(body.branch_id)   # legacy
    return {"ok": True}


@app.get("/api/admin/overview")
def admin_overview(days: int = 7, x_admin_key: Optional[str] = Header(None)):
    """לוח ניהול אופרציה — כל ההעברות בכל הסניפים: מי לא סרק, מי ממתין, מה נקלט."""
    _require_admin(x_admin_key)
    import alerts  # שימוש חוזר ב-_age_hours
    rows = db.list_all_transfers(include_received_days=days)
    agg = db.transfers_overview_aggregates([t["op_id"] for t in rows])   # שאילתה אחת במקום 4×N
    out = []
    for t in rows:
        age = alerts._age_hours(t)
        t = _enrich(t)
        t["age_hours"] = round(age, 1)
        # סגור (חוסר/ידני) = טופל בידיעה — לא "באיחור" גם אם לא נקלט במלואו
        t["overdue"] = (t["status"] not in ("received", "closed")
                        and age >= cfg.RECEIVE_ESCALATE_HOURS)
        t["missing"] = (t.get("total_units", 0) or 0) - (t.get("received_units", 0) or 0)
        a = agg.get(str(t["op_id"]), {})
        t["receivers"] = a.get("receivers", [])
        t["manual_count"] = a.get("manual_count", 0)
        t["redirected_count"] = a.get("redirected", 0)
        t["missing_count"] = a.get("missing", 0)
        t["items_search"] = a.get("search_text", "")
        out.append(t)
    mis = db.list_open_misroutes()
    for m in mis:
        m["expected_branch_name"] = cfg.branch_name(m.get("expected_branch_id"))
        m["scanned_branch_name"] = cfg.branch_name(m.get("scanned_branch_id"))
    summary = {
        "in_transit": sum(1 for t in out if t["status"] == "in_transit"),
        "partial":    sum(1 for t in out if t["status"] == "partial"),
        "received":   sum(1 for t in out if t["status"] == "received"),
        "overdue":    sum(1 for t in out if t["overdue"]),
        "misroutes":  len(mis),
    }
    return {"summary": summary, "transfers": out, "misroutes": mis}


_manual_poll_at = {"t": 0.0}
_MANUAL_POLL_MIN_SEC = 600      # רשת ביטחון חיצונית — לכל היותר סבב אחד ל-10 דק'


@app.post("/api/poll")
def manual_poll():
    """סבב פולר ידני. ⚠️ מגודר בקצב (26/07): זו נקודת קצה **ציבורית** שמריצה קריאה
    ל-NewOrder, ושתי שכבות keep-alive הפגיזו אותה כל דקה = פולר שני ושלישי שלא נספרו
    (תלונת המכסה של רפי).

    הרצפה כאן היא **הגנת האמת** — היא לא תלויה בשאלה מי קורא, מאיזה חשבון Cloudflare,
    או אם מישהו יחזיר workflow ישן. איסוף ההעברות הוא ממילא באחריות ה-worker שרץ
    24/7 (כל 3 דק'); הקריאה החיצונית היא רק רשת ביטחון למקרה שהוא נפל, ולזה מספיק
    סבב אחד ל-10 דק'.
    """
    import time as _t
    now = _t.time()
    if now - _manual_poll_at["t"] < _MANUAL_POLL_MIN_SEC:
        return {"skipped": "throttled", "age_sec": int(now - _manual_poll_at["t"]),
                "min_interval_sec": _MANUAL_POLL_MIN_SEC}
    _manual_poll_at["t"] = now
    return poller.poll_once()


@app.post("/api/admin/pos/agent-watchdog/run")
def pos_agent_watchdog_run(test: int = 0, x_admin_key: Optional[str] = Header(None)):
    """הרצת השומר לפי בקשה. test=1 שולח את ההתראה גם כשהסוכן מדווח —
    כדי לאמת שהמסלול והטלגרם עובדים, ולא רק להניח שהם עובדים."""
    _require_admin(x_admin_key)
    if test:
        secs = _agent_seen_sec()
        pend = [r for r in (db.pos_removals_list(limit=100) or [])
                if r.get("status") in ("pending", "applying")]
        _tg_admin("🧪 <b>בדיקת שומר סוכן ההורדות</b> — זו הודעת בדיקה, אין תקלה.\n"
                  "כך תיראה ההתראה האמיתית כשהסוכן ישתוק מעל שעה.\n"
                  "מצב עכשיו: דיווח לפני %s שנ׳ · %d הורדות ממתינות."
                  % (secs if secs is not None else "?", len(pend)))
        return {"ok": True, "sent": True, "seen_sec_ago": secs, "pending": len(pend)}
    _pos_agent_watchdog()
    return {"ok": True, "seen_sec_ago": _agent_seen_sec(),
            "alerted": db.setting_get("pos_agent_alerted")}


@app.post("/api/admin/serial-index/ops")
def admin_serial_ops(days: int = 90, branch_id: Optional[int] = None,
                     x_admin_key: Optional[str] = Header(None)):
    """אינדוקס סריאלים מתנועות המלאי — זול ומהיר, לפי בקשה."""
    _require_admin(x_admin_key)
    import serial_sync
    return serial_sync.index_from_operations(days=days, branch_id=branch_id)


@app.post("/api/admin/serial-sync")
def admin_serial_sync(x_admin_key: Optional[str] = Header(None)):
    """הפעלת סבב אינדוקס סריאלים ידנית (רץ ברקע)."""
    _require_admin(x_admin_key)
    scheduler.add_job(_serial_sync_job, "date", id="serial_sync_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True, "index_size": db.serial_index_count()}


@app.get("/api/admin/serial-index")
def admin_serial_index(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"index_size": db.serial_index_count()}


@app.get("/api/admin/rebalance")
def admin_rebalance(x_admin_key: Optional[str] = Header(None)):
    """רשימת המלצות איזון מלאי + זמן הסריקה האחרונה."""
    _require_admin(x_admin_key)
    items = db.rebalance_list()
    for it in items:
        it["needs_names"] = [cfg.branch_name(b) for b in (it.get("needs") or [])]
        it["surplus_names"] = [cfg.branch_name(b) for b in (it.get("surplus") or [])]
    return {"last_scan": db.rebalance_last_scan(), "items": items,
            "branches": [{"id": b, "name": cfg.branch_name(b)} for b in (1, 2, 3, 4)]}


class PlanLine(BaseModel):
    product_id: str
    name: Optional[str] = ""
    from_branch: int
    to_branch: int
    qty: int = 1
    serial: Optional[str] = ""    # בקשה ליחידה סריאלית ספציפית (התאמה אוטומטית מול העברות)


class PlanAdd(BaseModel):
    lines: list[PlanLine]


@app.get("/api/admin/plan")
def admin_plan(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    lines = db.plan_list()
    for ln in lines:
        ln["from_name"] = cfg.branch_name(ln.get("from_branch"))
        ln["to_name"] = cfg.branch_name(ln.get("to_branch"))
    _enrich_color(lines)
    return {"lines": lines, "branches": [{"id": b, "name": cfg.branch_name(b)} for b in (1, 2, 3, 4)]}


@app.post("/api/admin/plan")
def admin_plan_add(body: PlanAdd, x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    d = _caller_device(x_admin_key, x_device_token)
    if d is not None:
        # נעילת סניף: העברות שמערבות את הסניף של המכשיר — חופשי.
        # העברה בין שני סניפים *אחרים* — נשלחת לאישור מנהל בטלגרם ומשודרת עם האישור.
        own = _device_branch(d)
        if not own:
            raise HTTPException(403, "המכשיר לא משויך לסניף — פנה למנהל")
        foreign = [l for l in body.lines
                   if str(l.to_branch) != own and str(l.from_branch) != own]
        if foreign:
            import uuid
            rid = uuid.uuid4().hex[:12]
            db.sales_state_set(f"plnreq:{rid}", json_mod.dumps({
                "status": "pending", "device": d.get("name") or "",
                "lines": [l.model_dump() for l in body.lines],
                "at": datetime.now().isoformat(timespec="seconds")}))
            base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
            ok_url = f"{base}/plan-action?req={rid}&action=approve&sig={_sig(rid, 'plnreq:approve')}"
            no_url = f"{base}/plan-action?req={rid}&action=deny&sig={_sig(rid, 'plnreq:deny')}"
            desc = "\n".join(f"• {l.name or l.product_id} ×{l.qty} — "
                             f"{cfg.branch_name(l.from_branch)} ← {cfg.branch_name(l.to_branch)}"
                             for l in body.lines)
            _tg_admin(f"🔁 <b>בקשת העברה בין סניפים — דרוש אישור</b>\n"
                      f"🖥️ מבקש: <b>{d.get('name') or '?'}</b> (סניף {cfg.branch_name(own)})\n{desc}\nלאשר?",
                      buttons=[{"text": "✅ אשר ושדר", "url": ok_url},
                               {"text": "❌ דחה", "url": no_url}])
            return {"added": 0, "ids": [], "pending": True, "req": rid}
    ids = db.plan_add([l.model_dump() for l in body.lines],
                      created_by=_actor_name(x_admin_key, x_device_token))
    return {"added": len(ids), "ids": ids}


@app.get("/plan-action")
def plan_action(req: str, action: str, sig: str):
    """אישור/דחייה של בקשת העברה בין-סניפית מהטלגרם — באישור: נוספת ומשודרת מיד."""
    if action not in ("approve", "deny") or not _hmac.compare_digest(sig, _sig(req, f"plnreq:{action}")):
        raise HTTPException(403, "bad signature")
    raw = db.sales_state_get(f"plnreq:{req}")
    if not raw:
        raise HTTPException(404, "request not found")
    data = json_mod.loads(raw)
    if data.get("status") == "pending" and action == "approve":
        ids = db.plan_add(data["lines"], created_by=f"באישור מנהל · {data.get('device') or ''}")
        for fb in {int(l["from_branch"]) for l in data["lines"]}:
            db.plan_mark_broadcast(fb, [i for i, l in zip(ids, data["lines"])
                                        if int(l["from_branch"]) == fb])
            # 🔔 DM אישי לעובדים שבמשמרת בסניף המקור (לפי הסידור)
            try:
                import auto_transfer
                fl = [l for l in data["lines"] if int(l["from_branch"]) == fb]
                lines = "\n".join(
                    f"• {l.get('name') or l.get('product_id')} ×{l.get('qty', 1)}"
                    f" → {cfg.branch_name(l.get('to_branch'))}" for l in fl[:20])
                auto_transfer.shift_dm_branch(
                    fb, f"🔔 <b>בקשת העברה חדשה — {cfg.branch_name(fb)}</b>\n{lines}"
                        f"\n\nנא להכין להעברה.")
            except Exception as e:  # noqa: BLE001
                logger.warning("shift DM (approved plan) failed: %s", e)
    data["status"] = "approved" if action == "approve" else "denied"
    db.sales_state_set(f"plnreq:{req}", json_mod.dumps(data))
    msg = "✅ הבקשה אושרה ושודרה לסניף המקור" if action == "approve" else "❌ הבקשה נדחתה"
    from fastapi.responses import HTMLResponse
    return HTMLResponse(f"""<!doctype html><html dir="rtl"><head><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1"></head>
      <body style="font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:90vh;background:#f4f6f8">
      <div style="background:#fff;border-radius:16px;padding:34px 40px;box-shadow:0 8px 30px rgba(0,0,0,.12);text-align:center">
      <div style="font-size:44px">{'✅' if action=='approve' else '❌'}</div>
      <h2 style="margin:10px 0 4px">{msg}</h2></div></body></html>""")


class PlanReplace(BaseModel):
    product_id: str
    lines: list[PlanLine]


@app.post("/api/admin/plan/replace")
def admin_plan_replace(body: PlanReplace, x_admin_key: Optional[str] = Header(None)):
    """מחליף את שורות התוכנית למוצר (עריכה/הסרה). lines ריק = הסרת הבקשה."""
    _require_admin(x_admin_key)
    return {"count": db.plan_replace_product(body.product_id, [l.model_dump() for l in body.lines],
                                             created_by=_actor_name(x_admin_key, None))}


@app.delete("/api/admin/plan/{pid}")
def admin_plan_delete(pid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"deleted": db.plan_delete(pid)}


@app.post("/api/admin/plan/clear")
def admin_plan_clear(from_branch: Optional[int] = None, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.plan_clear(from_branch)
    return {"ok": True}


class RerouteIn(BaseModel):
    line_id: int
    from_branch: int     # סניף-המקור החדש שאליו מעבירים את השידור


@app.post("/api/admin/plan/reroute")
def admin_plan_reroute(body: RerouteIn, x_admin_key: Optional[str] = Header(None)):
    """שינוי שידור של שורת בקשה לסניף מקור אחר. אם הבקשה סריאלית — בודקים בקופה אם
    אותו סריאל **באמת בסניף החדש**: כן → שומרים (בקשה ספציפית, אחריות/פיצ'ר); לא →
    מנקים את הסריאל (בקשה גנרית — הסניף החדש ישלח את שלו)."""
    _require_admin(x_admin_key)
    line = db.plan_get(body.line_id)
    keep = False
    sn = ((line or {}).get("serial") or "").strip()
    if sn:
        try:
            import poller
            units = poller.client().get_product_serials(str(line.get("product_id"))) or []
            keep = any(str(u.get("serial")) == sn and int(u.get("status") or 0) == 1
                       and int(u.get("branchId") or 0) == int(body.from_branch) for u in units)
        except Exception as e:  # noqa: BLE001
            logger.warning("reroute serial check failed: %s", e)
            keep = False
    ok = db.plan_reroute(body.line_id, body.from_branch, clear_serial=not keep)
    return {"ok": ok, "kept_serial": keep}


class PlanNoteIn(BaseModel):
    product_id: str
    note: str = ""
    from_branch: Optional[int] = None
    to_branch: Optional[int] = None
    name: str = ""


@app.post("/api/admin/plan/note")
def admin_plan_note(body: PlanNoteIn, x_admin_key: Optional[str] = Header(None)):
    """הערה חופשית לסניף על פריט (מתחברת לבקשה; מוסיפה אם הפריט עוד לא בבקשה)."""
    _require_admin(x_admin_key)
    return db.plan_set_note(body.product_id, body.note, body.from_branch,
                            body.to_branch, body.name)


@app.post("/api/admin/rebalance-scan")
def admin_rebalance_scan(x_admin_key: Optional[str] = Header(None)):
    """הפעלת סריקת איזון מלאי ידנית (רצה ברקע, ~1-2 דק')."""
    _require_admin(x_admin_key)
    scheduler.add_job(_rebalance_job, "date", id="rebalance_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True, "last_scan": db.rebalance_last_scan()}


class RelabelIn(BaseModel):
    op_id: str
    name: str


@app.get("/api/admin/numeric-receivers")
def admin_numeric_receivers(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return db.numeric_receivers()


@app.post("/api/admin/relabel-receiver")
def admin_relabel_receiver(body: RelabelIn, x_admin_key: Optional[str] = Header(None)):
    """תיקון שם הקולט בהעברה (למשל אם נסרק סריאל לשדה)."""
    _require_admin(x_admin_key)
    return {"updated": db.relabel_receiver(body.op_id, body.name)}


@app.post("/api/admin/misroute/{mid}/resolve")
def admin_resolve_misroute(mid: int, x_admin_key: Optional[str] = Header(None)):
    """סגירת חריגת 'מכשיר לא במקום' ידנית ע"י מנהל."""
    _require_admin(x_admin_key)
    return {"resolved": db.resolve_misroute_by_id(mid)}


# ──────────────────────────────────────────────────────────────
# המלצות הזמנה (Order recommendations) + מאגר מכירות
# ──────────────────────────────────────────────────────────────
@app.get("/api/admin/recommendations")
def admin_recommendations(days: int = 30, branch: Optional[int] = None,
                          target_days: int = 21, x_admin_key: Optional[str] = Header(None)):
    """המלצות הזמנה לתקופה. סינון סוג/ספק/קטגוריה/חיפוש מתבצע בצד הלקוח."""
    _require_admin(x_admin_key)
    import order_recommend
    res = order_recommend.compute(days=days, branch_id=branch, target_days=target_days)
    # אם הקטלוג עוד לא נבנה (עלייה ראשונה/restart) — מפעילים בנייה ברקע, לא חוסמים את הבקשה
    if not res["meta"].get("catalog_ready"):
        scheduler.add_job(_catalog_refresh_job, "date", id="catalog_ondemand",
                          run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    res["in_order"] = sorted(db.order_product_ids())
    res["branches"] = [{"id": b, "name": cfg.branch_name(b)} for b in (1, 2, 3, 4, 5)]
    return res


@app.post("/api/admin/catalog-refresh")
def admin_catalog_refresh(x_admin_key: Optional[str] = Header(None)):
    """רענון קטלוג המוצרים ל-DB ידנית (רץ ברקע)."""
    _require_admin(x_admin_key)
    scheduler.add_job(_catalog_refresh_job, "date", id="catalog_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True, "meta": db.catalog_meta()}


# ──────────────────────────────────────────────────────────────
# 🔎 מלאי חי — חיפוש מוצר (מה-DB) + קריאת מלאי/סריאלים חיה מהקופה
# ──────────────────────────────────────────────────────────────
@app.get("/api/admin/live-search/catalog")
def admin_live_catalog(x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    """קטלוג מצומצם לצמצום תוך-כדי-הקלדה בצד הלקוח (שמות/ברקודים — לא מלאי)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    meta = db.catalog_meta()
    return {"items": db.catalog_light(), "updated_at": meta.get("updated_at"),
            "count": meta.get("count")}


@app.get("/api/admin/live-search/product")
def admin_live_product(q: str, x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    """fallback חי: חיפוש מוצר ישירות ב-NewOrder לפי מק"ט/ברקוד/שם — למוצרים חדשים
    שעדיין לא בקטלוג המקומי (מתרענן כל 6ש'). מחזיר בפורמט catalog_light."""
    _require_admin_or_device(x_admin_key, x_device_token)
    qq = (q or "").strip()
    if len(qq) < 3:
        return {"items": []}
    import poller
    try:
        prods = poller.client().get_products(search=qq) or []
    except Exception as e:  # noqa: BLE001
        return {"items": [], "error": str(e)[:120]}
    out = []
    for p in prods[:25]:
        sup = p.get("supplier") or {}
        bc = (p.get("barcode") or "").strip()
        out.append({"product_id": str(p.get("id")), "name": p.get("name") or "", "barcode": bc,
                    "kind": "serial" if p.get("isSerial") else ("barcode" if bc else "other"),
                    "category": ((p.get("category") or {}).get("name") or "").strip(),
                    "supplier": (sup.get("name") or "").strip() if isinstance(sup, dict) else "",
                    "active": bool(p.get("isActive")), "stock": p.get("currentStock") or 0, "_live": True})
    return {"items": out}


@app.get("/api/admin/live-search/serial")
def admin_live_serial(q: str, x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    """איתור מוצרים לפי מספר סידורי — גם חלקי (מאינדקס סריאל→מוצר; אין ל-NewOrder חיפוש הפוך)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    matches = db.serial_search((q or "").strip(), limit=50)
    # סטטוס דינמי (בהעברה/משוריין) — מוצג גם בחיפוש לפי סריאל, מבחוץ
    dyn = db.serial_dynamic_status([m["serial"] for m in matches])
    for m in matches:
        d = dyn.get(str(m["serial"]))
        m["dyn_kind"] = (d or {}).get("kind")
        m["dyn_branch"] = cfg.branch_name((d or {}).get("to_branch")) if d else ""
    return {"found": bool(matches), "matches": matches}


# ══════════════════════════════════════════════════════════════════════
# 📦 הורדה מהמלאי + בדיקת מחיר (מסך סריקה חכם) — נקלט ב-GreenOS, מוזן לקופה ע"י
#    סוכן RPA. שדה סריקה אחד: סריאל בהעברה → קליטה; אחרת → כרטיס מחיר + הורדה.
# ══════════════════════════════════════════════════════════════════════
CITY_BRANCH_ID = 3        # "מחסן\מרלוג" = סיטי (יעד ברירת המחדל להורדות)

# רק העובדים שמבצעים הורדות בסיטי (אסי, 27/07) — לפי מס' עובד, בסדר התצוגה הרצוי.
# ריק = כל העובדים. לעריכה: הוסף/הסר מזהה. (אורי=8905, יוסי ספגה=111, אודי=8897,
# יעקב.ע=8903, אירה=8894.)
POS_REMOVAL_EMPLOYEE_IDS = ["8905", "111", "8897", "8903", "8894"]

_pos_emp_cache = {"at": 0.0, "data": None}


@app.get("/api/admin/pos/employees")
def pos_employees(x_admin_key: Optional[str] = Header(None),
                  x_device_token: Optional[str] = Header(None)):
    """רשימת עובדים לבחירה בפעולת הורדה (שם + מס' עובד בקופה). cache שעה."""
    _require_admin_or_device(x_admin_key, x_device_token)
    import time as _t
    if _pos_emp_cache["data"] and _t.time() - _pos_emp_cache["at"] < 3600:
        return _pos_emp_cache["data"]
    try:
        raw = poller.client().get_employees() or []
    except Exception as e:  # noqa: BLE001
        return {"employees": [], "error": str(e)[:120]}
    # מסננים "עובדי-סניף" פסאודו (שם = שם סניף) — משאירים בני-אדם אמיתיים
    branch_names = {"סטאר", "גן העיר", "עד הלום", "מחסן\\מרלוג", "אתר", "מרלוג", "סיטי"}
    emps = []
    for e in raw:
        nm = (e.get("name") or "").strip()
        if not nm or nm in branch_names:
            continue
        emps.append({"id": str(e.get("id") or ""), "name": nm,
                     "branch": ((e.get("branchInfo") or {}).get("branchName") or "")})
    if POS_REMOVAL_EMPLOYEE_IDS:
        # רק המורשים, בסדר שהוגדר
        order = {eid: i for i, eid in enumerate(POS_REMOVAL_EMPLOYEE_IDS)}
        emps = sorted((e for e in emps if e["id"] in order), key=lambda x: order[x["id"]])
    else:
        emps.sort(key=lambda x: x["name"])
    out = {"employees": emps}
    _pos_emp_cache.update(at=_t.time(), data=out)
    return out


_price_card_cache: dict = {}
_PRICE_CARD_TTL = 180


def _pos_price_card(pid: str) -> dict:
    """כרטיס מוצר לסריקה: שם, מחיר קופה, מחיר אתר, תמונה, קישור, מלאי לפי סניף.
    מק"ט הקופה == SKU באתר. קורא NewOrder (מחיר+מלאי) + WooCommerce (מחיר+תמונה).

    ⚠️ ממוטמן 3 דקות: מרגע שבדיקת המחיר פתוחה לכל הסניפים, כל סריקה שאינה
    שייכת להעברה יוצרת שתי קריאות ל-NewOrder. בלי מטמון, סניף שסורק ברצף היה
    מחזיר אותנו לבעיית המכסה שנפתרה ב-21/07 (ראה ref_neworder_quota)."""
    import time as _t
    pid = str(pid).strip()
    hit = _price_card_cache.get(pid)
    if hit and (_t.time() - hit[0]) < _PRICE_CARD_TTL:
        import copy as _cp
        return _cp.deepcopy(hit[1])
    card = {"product_id": pid, "name": "", "pos_price": None, "site_price": None,
            "site_regular": None, "image": "", "permalink": "", "is_serial": False,
            "barcode": "", "stock": {}, "pos_known": True}
    # קטלוג מקומי לשם/סוג (מהיר, בלי קריאת רשת)
    cat = (db.catalog_load() or {}).get(pid) or {}
    if cat:
        card["name"] = cat.get("name") or ""
        card["is_serial"] = (cat.get("kind") == "serial")
        card["barcode"] = (cat.get("barcode") or "").strip()
    # מחיר קופה + זיהוי מזהה לא-מוכר
    try:
        prod = poller.client().get_product(pid)
        if prod:
            card["pos_price"] = prod.get("price")
            card["name"] = card["name"] or (prod.get("name") or "")
            card["is_serial"] = card["is_serial"] or bool(prod.get("isSerial"))
        else:
            card["pos_known"] = False
    except Exception as e:  # noqa: BLE001
        logger.warning("pos price card: get_product %s failed: %s", pid, e)
    # מלאי לפי סניף
    try:
        card["stock"] = {int(b): q for b, q in (poller.client().get_product_stock(pid) or {}).items()}
    except Exception as e:  # noqa: BLE001
        logger.warning("pos price card: stock %s failed: %s", pid, e)
    # אתר: מחיר + תמונה + קישור (מק"ט == SKU)
    wc_ok = True
    creds = _wc_creds()
    if creds:
        base, k, s = creds
        try:
            import requests as _rq
            r = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": pid},
                        auth=(k, s), timeout=15)
            arr = r.json() if r.ok else []
            p = arr[0] if isinstance(arr, list) and arr else None
            if p:
                img = (p.get("image") or (p.get("images") or [{}])[0] or {})
                card.update({"name": card["name"] or p.get("name"),
                             "site_price": p.get("price"),
                             "site_regular": p.get("regular_price"),
                             "image": (img or {}).get("src", ""),
                             "permalink": p.get("permalink", "")})
        except Exception as e:  # noqa: BLE001
            logger.warning("pos price card: wc %s failed: %s", pid, e)
            wc_ok = False
    # ⚠️ לא ממטמנים כרטיס שהאתר לא ענה עליו: אחרת כשל רגעי אחד "נתקע" ל-3 דקות
    # וכל הסניפים מקבלים מוצר בלי תמונה ובלי מחיר אתר, גם כשהאתר כבר עונה
    # (נצפה 07/08 — מוצר מחובר עם תמונה באתר הופיע בלי תמונה).
    if wc_ok:
        if len(_price_card_cache) > 200:
            _price_card_cache.clear()
        _price_card_cache[pid] = (_t.time(), card)
    return card


# ── הגנת סידורי: יחידה ששייכת לסניף אחר לא תרד מהמלאי כאן ─────────────
# הסריאל מזוהה לפי המוצר, אבל **היחידה עצמה** יושבת בסניף מסוים בקופה. הורדה
# בסיטי של יחידה שרשומה בסטאר הייתה מורידה את הפריט הלא נכון (או נופלת בקופה).
_serial_live_cache: dict = {}          # {pid: (ts, {serial: {...}})}
_SERIAL_LIVE_TTL = 120


def _serial_live_map(pid: str) -> Optional[dict]:
    """{serial: {branch_id, status}} מהקופה. None = לא ניתן לקרוא (לא חוסמים)."""
    import time as _t
    pid = str(pid)
    hit = _serial_live_cache.get(pid)
    if hit and (_t.time() - hit[0]) < _SERIAL_LIVE_TTL:
        return hit[1]
    try:
        raw = poller.client().get_product_serials(pid) or []
    except Exception as e:  # noqa: BLE001
        logger.warning("serial guard: get_product_serials %s failed: %s", pid, e)
        return None
    out = {}
    for s in raw:
        sn = str(s.get("serial") or "").strip()
        if not sn:
            continue
        try:
            bid = int(s.get("branchId"))
        except (TypeError, ValueError):
            bid = None
        out[sn] = {"branch_id": bid, "status": s.get("status")}
    if len(_serial_live_cache) > 60:
        _serial_live_cache.clear()
    _serial_live_cache[pid] = (_t.time(), out)
    return out


def _serial_branch_check(pid: str, serial: str, branch_id: int) -> dict:
    """האם מותר להוריד את הסריאל הזה **בסניף הזה**.
    ok=False רק כשידוע בוודאות שלא (סניף אחר / לא במלאי). כשל קריאה מהקופה →
    ok=True עם reason='unknown' — לא חוסמים עבודה בסניף בגלל תקלת רשת."""
    serial = str(serial or "").strip()
    out = {"ok": True, "reason": "unknown", "serial": serial,
           "branch_id": None, "branch_name": ""}
    if not serial or not pid:
        return out
    m = _serial_live_map(pid)
    if m is None:
        return out
    rec = m.get(serial)
    if rec is None:
        out.update(ok=False, reason="missing",
                   message="הסידורי %s לא נמצא במלאי החי באף סניף — ייתכן שכבר "
                           "נמכר או הורד." % serial)
        return out
    bid = rec.get("branch_id")
    out.update(branch_id=bid, branch_name=cfg.branch_name(bid) if bid else "")
    if bid and int(bid) != int(branch_id):
        out.update(ok=False, reason="elsewhere",
                   message="הסידורי %s רשום בקופה בסניף %s — לא ניתן להוריד אותו "
                           "מהמלאי כאן. צריך קודם העברה לסניף." %
                           (serial, out["branch_name"] or bid))
        return out
    out.update(reason="ok")
    return out


# שתיקה מעל השיעור הזה = התראה. הסוכן מדפדף כל 5 שניות, אז שעה היא
# שקט חד-משמעי ולא רעש של נפילת רשת רגעית.
POS_AGENT_SILENT_SEC = 3600

_serial_catchup_at: dict = {}


def _looks_like_serial(code: str) -> bool:
    """סריאל/IMEI: ספרות בלבד באורך 10-20, או קוד אלפאנומרי באורך 8-20 בלי
    תווים מיוחדים (סריאל של Samsung/Buds). ⚠️ ברקוד EAN הוא 8/13 ספרות ולכן
    הבדיקה הזאת אינה בלעדית — היא רק מצדיקה **ניסיון** השלמה, והפתרון בפועל
    נקבע לפי מה שנמצא באינדקס אחריה."""
    c = (code or "").strip()
    if not c or len(c) < 8 or len(c) > 20:
        return False
    return c.isalnum()


def _serial_catchup(branch_id: int) -> bool:
    """השלמת אינדקס סריאלים מתנועות המלאי, עם צינון של 90 שניות לכל סניף —
    כדי ששרשרת סריקות של קוד לא-מזוהה לא תייצר קריאות מיותרות לקופה."""
    key = str(branch_id or 0)
    import time as _t
    last = _serial_catchup_at.get(key, 0)
    if _t.time() - last < 90:
        return False
    _serial_catchup_at[key] = _t.time()
    try:
        import serial_sync
        serial_sync.index_from_operations(days=90, branch_id=int(branch_id))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("serial catchup failed: %s", e)
        return False


@app.get("/api/admin/pos/lookup")
def pos_lookup(code: str, branch_id: int = CITY_BRANCH_ID,
               x_admin_key: Optional[str] = Header(None),
               x_device_token: Optional[str] = Header(None)):
    """סריקה חכמה. מחזיר mode:
       • receive   — הקוד תואם פריט בהעברה נכנסת פתוחה (סריאל = חד-משמעי).
       • ambiguous — ברקוד לא-סידורי שתואם גם העברה פתוחה → המשתמש חייב לבחור.
       • product   — לא תואם העברה → כרטיס מחיר (+ אפשר להוסיף להורדה).
       • unknown   — הקוד לא זוהה בקופה/קטלוג בכלל."""
    _require_admin_or_device(x_admin_key, x_device_token)
    code = (code or "").strip()
    if not code:
        raise HTTPException(400, "קוד ריק")

    # 1) האם תואם העברה נכנסת פתוחה לסניף?
    matches = db.pos_open_transfer_match(branch_id, code)
    serial_hit = next((m for m in matches if m.get("is_serial")), None)
    if serial_hit:
        # סריאל בהעברה = חד-משמעי → קליטה
        return {"mode": "receive", "code": code, "branch_id": branch_id,
                "transfer": serial_hit, "matches": matches}

    # 2) פתרון הקוד למק"ט (סריאל→מוצר, או ברקוד/מק"ט מהקטלוג)
    pid = None
    is_serial_code = False
    srec = db.serial_product(code)
    if not srec and _looks_like_serial(code):
        # ⚡ מכשיר שהגיע אחרי הסבב היומי אינו באינדקס. במקום להחזיר
        # "לא נמצא בקופה" (אסי, 10/08) — משלימים מיד מתנועות המלאי של הסניף.
        if _serial_catchup(branch_id):
            srec = db.serial_product(code)
    if srec:
        pid = str(srec.get("product_id"))
        is_serial_code = True
    if not pid:
        catalog = db.catalog_load() or {}
        if code in catalog:                       # הוקלד מק"ט ישירות
            pid = code
        else:
            for k2, v in catalog.items():         # ברקוד → מק"ט
                if (v.get("barcode") or "").strip() == code:
                    pid = k2
                    break

    if matches and not is_serial_code:
        # ברקוד לא-סידורי שתואם העברה פתוחה = דו-משמעי → המשתמש בוחר
        card = _pos_price_card(pid) if pid else None
        return {"mode": "ambiguous", "code": code, "branch_id": branch_id,
                "matches": matches, "product": card}

    if not pid:
        msg = ("הקוד לא זוהה בקופה — בדוק שהמוצר מחובר (מק\"ט/ברקוד)")
        if _looks_like_serial(code):
            msg = ("הסריאל לא נמצא בקופה גם אחרי רענון. ייתכן שהמכשיר טרם נקלט "
                   "בתנועת מלאי, או שהוא שייך לסניף אחר.")
        return {"mode": "unknown", "code": code, "message": msg}

    out = {"mode": "product", "code": code, "branch_id": branch_id,
           "product": _pos_price_card(pid)}
    if is_serial_code:
        # 🛡️ היחידה הסידורית חייבת לשבת בסניף הזה, אחרת אין מה להוריד כאן
        out["serial_check"] = _serial_branch_check(pid, code, branch_id)
    return out


@app.get("/api/admin/pos/serial-probe")
def pos_serial_probe(serial: str, deep: Optional[str] = None,
                     x_admin_key: Optional[str] = Header(None)):
    """כלי מדידה חד-פעמי: מה הקופה מחזירה כשמחפשים סריאל?
    ⚠️ נכתב כדי לא לנחש איזה מסלול API פותר סריאל→מוצר (עקרון "מודדים לפני
    שמשערים" מפרויקט ההורדות). אפשר להסיר אחרי שהמסלול נבחר."""
    _require_admin(x_admin_key)
    sn = str(serial or "").strip()
    _req_deep = deep
    out = {"serial": sn}
    no = poller.client()
    try:
        r = no.get_products(search=sn, page_size=5)
        out["products_search"] = [{"id": p.get("id"), "name": p.get("name")} for p in (r or [])][:5]
    except Exception as e:  # noqa: BLE001
        out["products_search"] = "ERR " + str(e)[:120]
    try:
        r = no.get_products(search=sn, serials_only=True, page_size=5)
        out["products_search_serials_only"] = [{"id": p.get("id"), "name": p.get("name")} for p in (r or [])][:5]
    except Exception as e:  # noqa: BLE001
        out["products_search_serials_only"] = "ERR " + str(e)[:120]
    try:
        r = no.find_product_by_barcode(sn)
        out["by_barcode"] = {"id": r.get("id"), "name": r.get("name")} if r else None
    except Exception as e:  # noqa: BLE001
        out["by_barcode"] = "ERR " + str(e)[:120]
    try:
        r = no._get("/api/Products/serials", {"search": sn, "page_size": 5})
        out["products_serials_route"] = r if not isinstance(r, list) else r[:3]
    except Exception as e:  # noqa: BLE001
        out["products_serials_route"] = "ERR " + str(e)[:120]
    # סריקה עמוקה ברקע (שנה, כל הסניפים) — התשובה נבדקת אחר כך מול האינדקס
    if str(_req_deep or "") == "1":
        def _deep():
            try:
                import serial_sync
                serial_sync.index_from_operations(days=365, branch_id=None)
            except Exception as e:  # noqa: BLE001
                logger.warning("deep serial index failed: %s", e)
        scheduler.add_job(_deep, "date", id="serial_deep",
                          run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
        out["deep"] = "started"
    # האם הסריאל שייך למכשיר בתיקון (Fixes) ולא למלאי?
    try:
        fx = no._get("/api/Fixes", {"search": sn, "page_size": 5})
        if isinstance(fx, list):
            out["fixes"] = [{"fixId": f.get("fixId"), "status": f.get("statusName"),
                             "serial": ((f.get("deviceInfo") or {}).get("serial"))} for f in fx[:3]]
        else:
            out["fixes"] = fx
    except Exception as e:  # noqa: BLE001
        out["fixes"] = "ERR " + str(e)[:120]
    # למה הסריאל חסר באינדקס? הפילטר של הסבב הוא "סידורי + מלאי>0" בקטלוג שלנו
    try:
        cat = db.catalog_load() or {}
        ser = [(pid, c) for pid, c in cat.items() if c.get("kind") == "serial"]
        out["catalog"] = {
            "products": len(cat),
            "serial_products": len(ser),
            "serial_with_stock": sum(1 for _, c in ser if (c.get("stock") or 0) > 0),
            "serial_zero_stock": sum(1 for _, c in ser if not (c.get("stock") or 0)),
        }
        out["index"] = {"size": db.serial_index_count(), "last_sync": db.serial_index_last_sync()}
    except Exception as e:  # noqa: BLE001
        out["catalog"] = "ERR " + str(e)[:120]
    # האם רשימת המוצרים הסידוריים מחזירה את הסריאלים בתוכה? (מסלול אינדוקס מלא)
    try:
        lst = no.get_products(serials_only=True, page_size=5) or []
        out["serial_products_sample"] = [
            {"id": p.get("id"), "name": (p.get("name") or "")[:30],
             "keys": sorted([k for k in p.keys() if "serial" in k.lower()])}
            for p in lst[:3]
        ]
        if lst:
            pid = lst[0].get("id")
            try:
                srs = no.get_product_serials(pid) or []
                out["per_product_serials"] = {"pid": pid, "count": len(srs),
                                              "sample": srs[:2]}
            except Exception as e2:  # noqa: BLE001
                out["per_product_serials"] = "ERR " + str(e2)[:120]
    except Exception as e:  # noqa: BLE001
        out["serial_products_sample"] = "ERR " + str(e)[:120]
    return out


@app.get("/api/admin/pos/stock-fresh")
def pos_stock_fresh(pid: str,
                    x_admin_key: Optional[str] = Header(None),
                    x_device_token: Optional[str] = Header(None)):
    """מלאי לפי סניף — קריאה טרייה לקופה, בלי שום מטמון.

    ⚠️ אימות ההורדה חייב את זה. עד 09/08/2026 האימות קרא מלאי דרך
    `/api/admin/pos/lookup`, ושם כרטיס המוצר (כולל המלאי) ממוטמן 180 שניות.
    הקריאה שאחרי ההזנה החזירה בדיוק את הערך שלפניה, האימות הסיק "לא ירד",
    השרת החזיר את הפעולה לתור — והסוכן הזין את הפריט **שוב** לקופה.
    הורדה #42 (מק"ט 516521, יחידה אחת) ירדה כך 4 פעמים: תעודות 15134-15137."""
    _require_admin_or_device(x_admin_key, x_device_token)
    pid = str(pid or "").strip()
    if not pid:
        raise HTTPException(400, "pid ריק")
    st = poller.client().get_product_stock(pid) or {}
    return {"product_id": pid,
            "stock": {int(b): float(q) for b, q in st.items()}}


@app.get("/api/admin/pos/removal/{rid}/pos-applied")
def pos_removal_pos_applied(rid: int,
                            x_admin_key: Optional[str] = Header(None),
                            x_device_token: Optional[str] = Header(None)):
    """האם ההורדה הזאת כבר נרשמה בקופה בפועל?

    סוכם את הכמות שהורדה לכל מק"ט בתעודות ההורדה (operationType=2) של הסניף
    מרגע יצירת הבקשה. ⛔ בלי הבדיקה הזאת ניסיון חוזר מזין את הפריט שוב — וזה
    בדיוק מה שקרה ב-#42. הבדיקה נקראת רק בניסיון חוזר, ולכן אינה מכבידה על
    מכסת NewOrder (100/דקה)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    r = db.pos_removal_get(rid)
    if not r:
        raise HTTPException(404, "לא נמצא")
    items = r.get("items") or []
    need: dict = {}
    for it in items:
        sku = str(it.get("sku") or "").strip()
        if sku:
            need[sku] = need.get(sku, 0.0) + float(it.get("qty") or 1)
    created = str(r.get("created_at") or "")[:19]
    # חלון חסד של דקה: שעון הקופה והשרת אינם מסונכרנים לשנייה
    if len(created) == 19:
        try:
            from datetime import datetime as _dt, timedelta as _td
            created = (_dt.fromisoformat(created) - _td(minutes=1)).isoformat()
        except ValueError:
            pass
    # ⚠️ מהיום שנוצרה **ועד היום**: גרסה קודמת חיפשה רק ביום היצירה, ולכן
    # הורדה שנוצרה ב-13/08 ובוצעה בקופה ב-18/08 לא נמצאה — והשומר לא עצר
    # ניסיון חוזר שהוריד מלאי בפעם השנייה (18/08/2026).
    _today = datetime.now().strftime("%Y-%m-%d")
    day = created[:10] or _today
    today = _today
    bid = int(r.get("branch_id") or CITY_BRANCH_ID)

    def _is_removal(op):
        return op.get("operationType") == 2

    removed: dict = {}
    docs: list = []
    try:
        ops = poller.client().get_stock_operations(
            branch_id=bid, from_date=day, to_date=today,
            page_size=200, page_num=1, items_for=_is_removal)
    except Exception as e:  # noqa: BLE001
        # בספק — לא אומרים "כבר ירד". עדיף ניסיון נוסף מאשר להשאיר מלאי לא מסונכרן.
        logger.warning("pos-applied %s: %s", rid, e)
        return {"ok": False, "applied": False, "why": "קריאת הקופה נכשלה",
                "need": need, "removed": {}, "docs": []}
    for o in ops:
        if not _is_removal(o):
            continue
        when = str(o.get("createDate") or "")[:19]
        if when and created and when < created:
            continue
        hit = False
        for it in (o.get("stockItems") or []):
            sku = str(it.get("id") or "").strip()
            if sku not in need:
                continue
            removed[sku] = removed.get(sku, 0.0) + abs(float(it.get("quantity") or 0))
            hit = True
        if hit:
            docs.append(str(o.get("documentNumber") or o.get("id") or ""))
    applied = bool(need) and all(removed.get(k, 0.0) >= v - 0.001 for k, v in need.items())
    extra = {k: round(removed.get(k, 0.0) - v, 3) for k, v in need.items()
             if removed.get(k, 0.0) - v > 0.001}
    return {"ok": True, "applied": applied, "need": need, "removed": removed,
            "docs": docs, "over_removed": extra}


class PosRemovalItem(BaseModel):
    sku: str
    name: str = ""
    qty: float = 1
    serial: str = ""
    barcode: str = ""      # לתיעוד: כשאין סידורי, מזהים את הפריט לפי מק"ט+ברקוד


class PosRemovalIn(BaseModel):
    branch_id: int = CITY_BRANCH_ID
    employee_name: str
    employee_no: str = ""
    amount: float = 0
    note: str = ""
    items: list[PosRemovalItem]


@app.post("/api/admin/pos/removal")
def pos_removal_create(body: PosRemovalIn, x_admin_key: Optional[str] = Header(None),
                       x_device_token: Optional[str] = Header(None)):
    """קליטת פעולת הורדה מהמלאי לתור. חובה: עובד + לפחות פריט אחד."""
    _require_admin_or_device(x_admin_key, x_device_token)
    if not (body.employee_name or "").strip():
        raise HTTPException(400, "חובה לבחור עובד")
    if not body.amount or float(body.amount) <= 0:
        raise HTTPException(400, "חובה להזין סכום לפעולה")
    items = [i.model_dump() for i in (body.items or []) if (i.sku or "").strip()]
    if not items:
        raise HTTPException(400, "אין פריטים בפעולה")
    # 🛡️ שכבת אכיפה אחרונה: יחידה סידורית שיושבת בסניף אחר (או שכבר לא במלאי)
    # לא נכנסת לתור בכלל — כדי שהסוכן לא ינסה להוריד אותה שוב ושוב בלי סיכוי.
    seen_serials = set()
    for it in items:
        sn = (it.get("serial") or "").strip()
        if not sn:
            continue
        if sn in seen_serials:
            raise HTTPException(400, "הסידורי %s מופיע פעמיים בפעולה" % sn)
        seen_serials.add(sn)
        chk = _serial_branch_check(it.get("sku"), sn, body.branch_id)
        if not chk.get("ok"):
            raise HTTPException(400, chk.get("message") or "סידורי לא תקין לסניף זה")
    rid = db.pos_removal_add(
        branch_id=body.branch_id, employee_name=body.employee_name,
        employee_no=body.employee_no, amount=body.amount, note=body.note,
        items=items, created_by=_actor_name(x_admin_key, x_device_token))
    return {"id": rid, "status": "pending", "items": len(items)}


# ── מדיניות ניסיון חוזר להורדות ────────────────────────────────────────
# עיקרון: פעולת הורדה שנקלטה בסניף **חייבת** בסוף לרדת בקופה. כשל בהזנה הוא
# עיכוב, לא סיום — הפעולה חוזרת לתור ומנוסה שוב, לנצח, ב-backoff עולה.
# אחרי POS_RETRY_ALERT_AT ניסיונות היא מסומנת "תקועה" ובולטת במסך (וטלגרם).
POS_RETRY_DELAYS = [45, 90, 180, 300, 600]      # ואז 900 ש' קבוע
POS_RETRY_ALERT_AT = 3
POS_APPLYING_STALE_SEC = 900                    # 15 דק' ב-applying = הסוכן קרס


def _pos_retry_delay(attempts: int) -> int:
    i = max(0, int(attempts or 1) - 1)
    return POS_RETRY_DELAYS[i] if i < len(POS_RETRY_DELAYS) else 900


@app.get("/api/admin/pos/removals")
def pos_removals_list(status: Optional[str] = None, limit: int = 100,
                      due: int = 0,
                      x_admin_key: Optional[str] = Header(None),
                      x_device_token: Optional[str] = Header(None)):
    """רשימת פעולות ההורדה בתור (לניטור + לסוכן ה-RPA).
    `due=1` — רק פעולות שהגיע זמן הניסיון החוזר שלהן (הסוכן משתמש בזה).
    בכל קריאה מחזירים לתור פעולות שנתקעו ב-applying (הסוכן קרס באמצע)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    try:
        n = db.pos_removals_requeue_stale(POS_APPLYING_STALE_SEC)
        if n:
            logger.warning("pos removals: %d פעולות תקועות הוחזרו לתור", n)
    except Exception as e:  # noqa: BLE001
        logger.warning("requeue stale removals failed: %s", e)
    rows = db.pos_removals_list(status=status, limit=limit, due_only=bool(due))
    for r in rows:
        r["branch_name"] = cfg.branch_name(r.get("branch_id"))
        r["stuck"] = int(r.get("attempts") or 0) >= POS_RETRY_ALERT_AT and \
            r.get("status") in ("pending", "applying")
    return {"removals": rows}


@app.post("/api/admin/pos/removals/purge")
def pos_removals_purge(keep_done: int = 0, x_admin_key: Optional[str] = Header(None)):
    """ניקוי רשימת ההורדות — התחלה מחדש. (אדמין בלבד, לא מכשירי סניף.)"""
    _require_admin(x_admin_key)
    n = db.pos_removals_purge(keep_done=bool(keep_done))
    logger.warning("pos removals purge: נמחקו %d שורות", n)
    return {"ok": True, "deleted": n}


@app.post("/api/admin/pos/removal/{rid}/cancel")
def pos_removal_cancel(rid: int, x_admin_key: Optional[str] = Header(None),
                       x_device_token: Optional[str] = Header(None)):
    _require_admin_or_device(x_admin_key, x_device_token)
    r = db.pos_removal_get(rid)
    if not r:
        raise HTTPException(404, "לא נמצא")
    if r.get("status") not in ("pending", "error"):
        raise HTTPException(400, f"לא ניתן לבטל פעולה בסטטוס {r.get('status')}")
    db.pos_removal_set_status(rid, "cancelled")
    return {"ok": True, "id": rid, "status": "cancelled"}


# ── עדכונים מהמטה לסניפים ────────────────────────────────────────────
# מחליף הודעות בקבוצת וואטסאפ. מה שקבוצה לא נותנת ובגללו זה קיים:
# מיקוד לסניף, תוקף אוטומטי, ודוח **מי קרא**.
class BranchUpdateIn(BaseModel):
    kind: str = "info"                 # deal / new / note / info
    title: str
    body: str = ""
    image_url: str = ""
    sku: str = ""
    permalink: str = ""
    price_now: Optional[float] = None
    price_old: Optional[float] = None
    branches: list[int] = []           # ריק = כל הסניפים
    starts_at: str = ""
    ends_at: str = ""
    ack: bool = False
    pinned: bool = False
    status: str = "published"


@app.post("/api/admin/branch-updates")
def branch_update_create(body: BranchUpdateIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    if not (body.title or "").strip():
        raise HTTPException(400, "חובה כותרת")
    uid = db.branch_update_add(
        kind=body.kind, title=body.title.strip(), body=body.body.strip(),
        image_url=body.image_url.strip(), sku=body.sku.strip(),
        permalink=body.permalink.strip(), price_now=body.price_now,
        price_old=body.price_old,
        branches=",".join(str(b) for b in (body.branches or [])),
        starts_at=body.starts_at, ends_at=body.ends_at,
        ack=1 if body.ack else 0, pinned=1 if body.pinned else 0,
        status=body.status, created_by="admin")
    return {"ok": True, "id": uid}


@app.get("/api/admin/branch-updates")
def branch_updates_admin(status: Optional[str] = None,
                         x_admin_key: Optional[str] = Header(None)):
    """רשימת העדכונים + דוח קריאה לכל אחד (כמה סניפים מתוך היעד)."""
    _require_admin(x_admin_key)
    rows = db.branch_updates_list(status=status, limit=200)
    reads = db.branch_updates_read_map([r["id"] for r in rows])
    all_ids = [b for b in cfg.BRANCHES if int(b) != 5]      # "אתר" אינו סניף פיזי
    for r in rows:
        target = [int(b) for b in r["branches"]] or all_ids
        got = [b for b in reads.get(r["id"], []) if b in target]
        r["read_branches"] = got
        r["target_branches"] = target
        r["read_count"] = len(got)
        r["target_count"] = len(target)
    return {"updates": rows}


@app.post("/api/admin/branch-updates/{uid}")
def branch_update_edit(uid: int, body: BranchUpdateIn,
                       x_admin_key: Optional[str] = Header(None)):
    """עריכת עדכון קיים. ⚠️ הקריאות **לא** מתאפסות: עדכון מחיר או ניסוח אינו
    הודעה חדשה, ומי שכבר ראה לא צריך לראות אותה שוב כלא-נקראה."""
    _require_admin(x_admin_key)
    if not (body.title or "").strip():
        raise HTTPException(400, "חובה כותרת")
    db.branch_update_set(
        uid, kind=body.kind, title=body.title.strip(), body=body.body.strip(),
        image_url=body.image_url.strip(), sku=body.sku.strip(),
        permalink=body.permalink.strip(), price_now=body.price_now,
        price_old=body.price_old,
        branches=",".join(str(b) for b in (body.branches or [])),
        starts_at=body.starts_at, ends_at=body.ends_at,
        ack=1 if body.ack else 0, pinned=1 if body.pinned else 0,
        status=body.status)
    return {"ok": True, "id": uid}



def _branch_updates_cleanup_job():
    """ניקוי יומי של עדכונים ישנים. ⚠️ בלי זה מצטברים מאות עדכונים — ובעיקר
    התמונות שלהם (blob לכל אחד), וזה מה שתופח בפועל."""
    try:
        ids = db.branch_updates_stale(int(os.getenv("BRANCH_UPDATES_KEEP_DAYS", "90")))
        for uid in ids:
            db.branch_update_delete(uid)
        if ids:
            logger.info("branch updates cleanup: נמחקו %d עדכונים ישנים", len(ids))
    except Exception as e:  # noqa: BLE001
        logger.warning("branch updates cleanup failed: %s", e)


@app.post("/api/admin/branch-updates/{uid}/delete")
def branch_update_delete(uid: int, x_admin_key: Optional[str] = Header(None)):
    """מחיקה מלאה — כולל הקריאות, השאלות והתמונה."""
    _require_admin(x_admin_key)
    img = db.branch_update_delete(uid)
    return {"ok": True, "id": uid, "image_removed": bool(img)}


@app.post("/api/admin/branch-updates/{uid}/archive")
def branch_update_archive(uid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.branch_update_set(uid, status="archived")
    return {"ok": True}


@app.get("/api/branch-updates")
def branch_updates_feed(branch_id: int, x_admin_key: Optional[str] = Header(None),
                        x_device_token: Optional[str] = Header(None)):
    """מה שסניף מסוים אמור לראות עכשיו, כולל אילו כבר נקראו אצלו."""
    _require_admin_or_device(x_admin_key, x_device_token)
    rows = db.branch_updates_for(branch_id)
    reads = db.branch_updates_read_map([r["id"] for r in rows])
    for r in rows:
        r["read"] = int(branch_id) in reads.get(r["id"], [])
    return {"updates": rows, "unread": sum(1 for r in rows if not r["read"])}


class UpdateReadIn(BaseModel):
    branch_id: int
    employee: str = ""
    acked: bool = False


@app.post("/api/branch-updates/{uid}/read")
def branch_update_mark_read(uid: int, body: UpdateReadIn,
                            x_admin_key: Optional[str] = Header(None),
                            x_device_token: Optional[str] = Header(None)):
    _require_admin_or_device(x_admin_key, x_device_token)
    db.branch_update_read(uid, body.branch_id, body.employee, body.acked)
    return {"ok": True}


class UpdateQuestionIn(BaseModel):
    branch_id: int
    employee: str = ""
    text: str


@app.post("/api/branch-updates/{uid}/question")
def branch_update_ask(uid: int, body: UpdateQuestionIn,
                      x_admin_key: Optional[str] = Header(None),
                      x_device_token: Optional[str] = Header(None)):
    """שאלה של סניף על עדכון — נשמרת צמודה לכרטיס.
    ⚠️ שולחת טלגרם מיד: שאלה שיושבת במסך שאף אחד לא פותח גרועה מהודעה בקבוצה,
    כי המוכר מחכה לתשובה מול לקוח."""
    _require_admin_or_device(x_admin_key, x_device_token)
    txt = (body.text or "").strip()
    if not txt:
        raise HTTPException(400, "שאלה ריקה")
    upd = next((u for u in db.branch_updates_list(None, 300) if u["id"] == uid), None)
    qid = db.branch_update_question_add(uid, body.branch_id, body.employee, txt)
    try:
        _tg_admin("❓ שאלה מסניף %s על עדכון \"%s\"\n%s%s" % (
            cfg.branch_name(body.branch_id), (upd or {}).get("title", "?"),
            txt[:400], ("\n— " + body.employee) if body.employee else ""))
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "id": qid}


@app.get("/api/branch-updates/{uid}/questions")
def branch_update_questions(uid: int, x_admin_key: Optional[str] = Header(None),
                            x_device_token: Optional[str] = Header(None)):
    _require_admin_or_device(x_admin_key, x_device_token)
    rows = db.branch_update_questions(uid)
    for r in rows:
        r["branch_name"] = cfg.branch_name(r.get("branch_id"))
    return {"questions": rows}


class UpdateAnswerIn(BaseModel):
    answer: str


@app.post("/api/admin/branch-updates/question/{qid}/answer")
def branch_update_answer(qid: int, body: UpdateAnswerIn,
                         x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.branch_update_question_answer(qid, body.answer, "אדמין")
    return {"ok": True}


@app.get("/api/admin/branch-updates/questions")
def branch_update_all_questions(unanswered: int = 0,
                                x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    rows = db.branch_update_questions(None, bool(unanswered))
    titles = {u["id"]: u["title"] for u in db.branch_updates_list(None, 300)}
    for r in rows:
        r["branch_name"] = cfg.branch_name(r.get("branch_id"))
        r["update_title"] = titles.get(r.get("update_id"), "")
    return {"questions": rows}


class UpdateImageIn(BaseModel):
    data_url: str            # data:image/png;base64,....


@app.post("/api/admin/branch-update-image")
def branch_update_image_up(body: UpdateImageIn, x_admin_key: Optional[str] = Header(None)):
    """מעלה תמונה לעדכון. נשמרת כ-blob ב-DB (אותו מנגנון של גיבוי מדיית וואטסאפ).
    ⚠️ לא לקובץ בדיסק: ה-filesystem ב-Render זמני ונמחק בכל דיפלוי.
    ⚠️ הנתיב **אינו** תחת /branch-updates/: שם הוא נבלע ע"י /{uid} של העריכה,
    והמילה "image" נקראה כמזהה עדכון (422 עם שני שדות — אסי, 07/08)."""
    _require_admin(x_admin_key)
    import base64
    raw = (body.data_url or "").strip()
    if not raw.startswith("data:"):
        raise HTTPException(400, "פורמט תמונה לא נתמך")
    try:
        head, b64 = raw.split(",", 1)
        mime = head.split(";")[0].replace("data:", "") or "image/png"
        data = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "לא ניתן לקרוא את התמונה")
    if len(data) > 4 * 1024 * 1024:
        raise HTTPException(400, "התמונה גדולה מ-4MB — הקטן ונסה שוב")
    key = "upd:%s" % uuid.uuid4().hex[:16]
    db.wa_media_blob_set(key, mime, data)
    return {"url": "/api/branch-updates/image/%s" % key, "bytes": len(data)}


@app.get("/api/branch-updates/image/{key}")
def branch_update_image_get(key: str):
    """הגשת התמונה. ציבורי בכוונה — התמונה מוצגת במכשירי הסניף, והמפתח אקראי."""
    from fastapi.responses import Response
    got = db.wa_media_blob_get(key)
    if not got:
        raise HTTPException(404, "not found")
    mime, data = got
    return Response(content=data, media_type=mime or "image/png",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/updates")
def updates_admin_page():
    p = os.path.join(_static_dir, "updates.html")
    if os.path.exists(p):
        return FileResponse(p, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


@app.get("/removals-guide")
def removals_guide_page():
    """דף הוראות לסניף — להדפסה ולתלייה בקופה. פתוח בכוונה (בלי מפתח):
    הוא נועד להישלח בוואטסאפ לעובדים, ואין בו שום נתון."""
    p = os.path.join(_static_dir, "removals-guide.html")
    if os.path.exists(p):
        return FileResponse(p, media_type="text/html")
    raise HTTPException(404)


@app.get("/removals")
def removals_page():
    p = os.path.join(_static_dir, "removals.html")
    if os.path.exists(p):
        return FileResponse(p, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


# ── ממשק לסוכן ה-RPA (מכונת Windows) ──────────────────────────────────
@app.get("/api/admin/pos/agent-config")
def pos_agent_config(ping: int = 0, locked: int = 0,
                     x_admin_key: Optional[str] = Header(None)):
    """דגלי שליטה לסוכן: enabled (kill-switch) + dry_run (בלי שמירה בקופה).
    ברירת מחדל: מושבת + dry-run — כלום לא רץ/נשמר עד שאסי מפעיל במפורש.
    `ping=1` = הקריאה מגיעה **מהסוכן עצמו** → נרשמת חותמת חיים, כדי שהמסך יבדיל
    בין "מוגדר פעיל" לבין "התוכנית באמת רצה" (פעולה המתינה בתור והסוכן היה כבוי)."""
    _require_admin(x_admin_key)
    if ping:
        from datetime import timezone as _tz9
        db.setting_set("pos_agent_seen", datetime.now(_tz9.utc).isoformat(), "agent")
        # ⚠️ "רץ" ≠ "יכול לעבוד": הדופק הוא בקשת רשת ועובד גם כשמסך המחשב נעול,
        # אבל ההזנה לקופה מבוססת קליק פיזי ולא תרוץ. שומרים בנפרד כדי שהמסך
        # יראה את האמת ולא ירוק מטעה.
        was = db.setting_get("pos_agent_locked") == "1"
        db.setting_set("pos_agent_locked", "1" if locked else "0", "agent")
        _pos_lock_alert(was, bool(locked))
    tuning = {}
    raw = db.setting_get("pos_agent_tuning")
    if raw:
        try:
            tuning = json_mod.loads(raw)
        except Exception:  # noqa: BLE001
            tuning = {}
    return {"enabled": db.setting_get("pos_agent_enabled") == "1",
            "dry_run": db.setting_get("pos_agent_dry_run") != "0",   # ברירת מחדל dry
            "poll_sec": int(db.setting_get("pos_agent_poll_sec") or 25),
            "tuning": tuning, "seen_sec_ago": _agent_seen_sec(),
            "desktop_locked": db.setting_get("pos_agent_locked") == "1"}


_POS_LOCK_ALERT_EVERY = 900        # תזכורת כל רבע שעה כל עוד תקוע


def _pos_lock_alert(was_locked: bool, now_locked: bool):
    """מתריע כשמסך המחשב בקופה נעול **ויש הורדות שממתינות בגללו**.

    ⚠️ לא מתריעים על עצם הנעילה: אסי נועל/פותח את המחשב במהלך היום, וזה היה
    הופך להצפה שמאבדים בה את ההתראה האמיתית. ההתראה יוצאת רק כשיש נזק בפועל —
    פעולה שסניף כבר ביצע ולא יורדת בקופה — ומזכירה כל רבע שעה עד שנפתר."""
    import time as _t
    try:
        if now_locked:
            pend = db.pos_removals_list(status="pending", limit=50)
            if not pend:
                return
            last = db.setting_get("pos_lock_alert_at")
            if last and (_t.time() - float(last)) < _POS_LOCK_ALERT_EVERY:
                return
            db.setting_set("pos_lock_alert_at", str(_t.time()), "system")
            _tg_admin("🔒 מסך המחשב בקופה נעול — %d הורדות ממתינות ולא יורדות "
                      "בקופה.\nהן שמורות ויתבצעו מעצמן ברגע שהמסך ייפתח.\n"
                      "התחבר למחשב כדי לשחרר." % len(pend))
        elif was_locked and db.setting_get("pos_lock_alert_at"):
            db.setting_set("pos_lock_alert_at", "", "system")
            _tg_admin("✅ המסך בקופה נפתח — ההורדות שהמתינו מתבצעות עכשיו.")
    except Exception as e:  # noqa: BLE001
        logger.warning("pos lock alert failed: %s", e)


def _agent_seen_sec():
    """כמה שניות מאז שהסוכן דיווח חיים. None = מעולם."""
    v = db.setting_get("pos_agent_seen")
    if not v:
        return None
    try:
        from datetime import timezone as _tz8
        return int((datetime.now(_tz8.utc) - datetime.fromisoformat(str(v))).total_seconds())
    except Exception:  # noqa: BLE001
        return None


class PosAgentCfgIn(BaseModel):
    enabled: Optional[bool] = None
    dry_run: Optional[bool] = None
    poll_sec: Optional[int] = None
    tuning: Optional[dict] = None       # כיול חי: menu_path, *_rect, branch_city...
    force: bool = False                 # מעבר לחי למרות פעולות ממתינות בתור


@app.post("/api/admin/pos/agent-config")
def pos_agent_config_set(body: PosAgentCfgIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    if body.enabled is not None:
        db.setting_set("pos_agent_enabled", "1" if body.enabled else "0", "admin")
    if body.dry_run is not None:
        # 🛡️ מעבר מיבש לחי עם פעולות ממתינות = הורדה אמיתית של שאריות בדיקה.
        # ⚠️ קרה בפועל (07/08): המתג כובה כשפעולת בדיקה עדיין בתור, והקופה
        # הורידה 3 יחידות אמיתיות. בהרצה יבשה הפעולה **נשארת ממתינה בכוונה**,
        # ולכן כל שארית הופכת להורדה חיה ברגע ההדלקה. חוסמים ודורשים החלטה.
        going_live = (body.dry_run is False
                      and db.setting_get("pos_agent_dry_run") != "0")
        if going_live and not body.force:
            pend = db.pos_removals_list(status="pending", limit=50)
            if pend:
                raise HTTPException(409,
                    "יש %d פעולות ממתינות בתור. מעבר לחי יוריד אותן מהמלאי בפועל. "
                    "בטל אותן קודם, או שלח force=true אם זו הכוונה. (%s)" %
                    (len(pend), ", ".join("#%s" % r["id"] for r in pend[:5])))
        db.setting_set("pos_agent_dry_run", "1" if body.dry_run else "0", "admin")
    if body.poll_sec is not None:
        # רצפה 5ש': הקריאה היא לשרת שלנו בלבד (לא NewOrder), והיא מה שקובע כמה
        # מהר פעולה שנשמרה במסך נתפסת ע"י הסוכן.
        db.setting_set("pos_agent_poll_sec", str(max(5, int(body.poll_sec))), "admin")
    if body.tuning is not None:
        # מיזוג מעל הקיים — אפשר לעדכן שדה בודד (למשל רק add_rect)
        cur = {}
        raw = db.setting_get("pos_agent_tuning")
        if raw:
            try: cur = json_mod.loads(raw)
            except Exception: cur = {}   # noqa: BLE001
        cur.update(body.tuning)
        db.setting_set("pos_agent_tuning", json_mod.dumps(cur, ensure_ascii=False), "admin")
    # ⚠️ keyword מפורש: הפרמטר הראשון של pos_agent_config הוא ping, ולכן העברה
    # מיקומית של המפתח הפילה את השמירה ב-"admin auth required".
    return pos_agent_config(x_admin_key=x_admin_key)


@app.post("/api/admin/pos/removal/{rid}/claim")
def pos_removal_claim(rid: int, x_admin_key: Optional[str] = Header(None),
                      x_device_token: Optional[str] = Header(None)):
    """הסוכן תופס פעולה. 409 = כבר נתפס/בוטל/כבר ירד בקופה.

    🛡️ בניסיון חוזר בודקים **מול הקופה** אם הפעולה כבר נרשמה שם, ורק אז מוסרים
    אותה להזנה. ההגנה יושבת כאן ולא רק בסוכן, כי הסוכן שעל מכונת הקופה מתעדכן
    בהפעלה בלבד — ואסור שגרסה ישנה שלו תוכל להוריד מלאי פעמיים
    (#42, 09/08/2026: יחידה אחת ירדה ב-4 תעודות)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    pre = db.pos_removal_get(rid)
    if pre and int(pre.get("attempts") or 1) > 1:
        try:
            chk = pos_removal_pos_applied(rid, x_admin_key, x_device_token)
        except Exception as e:  # noqa: BLE001
            chk = None
            logger.warning("claim %s: pos-applied failed: %s", rid, e)
        if chk and chk.get("applied"):
            docs = ",".join([d for d in (chk.get("docs") or []) if d])
            db.pos_removal_set_status(rid, "done", pos_doc_no=docs,
                                      error="נמצא בקופה — לא הוזן שוב")
            over = chk.get("over_removed") or {}
            if over:
                try:
                    _tg_admin("⚠️ הורדה #%s ירדה בקופה יותר מפעם אחת: %s\n"
                              "תעודות: %s\nיש להחזיר את העודף למלאי ידנית." %
                              (rid, ", ".join("%s ×%g" % (k, v) for k, v in over.items()),
                               docs or "?"))
                except Exception:  # noqa: BLE001
                    pass
            raise HTTPException(409, "כבר ירד בקופה (תעודות %s)" % (docs or "?"))
    if not db.pos_removal_claim(rid):
        raise HTTPException(409, "כבר לא ממתין (נתפס/בוטל)")
    r = db.pos_removal_get(rid)
    r["branch_name"] = cfg.branch_name(r.get("branch_id"))
    return r


class PosResultIn(BaseModel):
    status: str                    # done / error
    pos_doc_no: str = ""
    error: str = ""


@app.post("/api/admin/pos/removal/{rid}/result")
def pos_removal_result(rid: int, body: PosResultIn,
                       x_admin_key: Optional[str] = Header(None),
                       x_device_token: Optional[str] = Header(None)):
    """הסוכן מדווח תוצאה.
       • done    — הוזן ואומת. סוף.
       • pending — dry-run: לא נשמר בקופה, נשאר בתור.
       • error   — ❗לא סוף: הפעולה **חוזרת אוטומטית לתור** לניסיון נוסף (backoff).
                   פריט שסניף הוריד מהמלאי חייב לרדת גם בקופה — לא נוטשים בשגיאה.
                   רק ביטול ידני של אסי מוציא פעולה מהתור."""
    _require_admin_or_device(x_admin_key, x_device_token)
    r = db.pos_removal_get(rid)
    if not r:
        raise HTTPException(404, "לא נמצא")
    st = (body.status or "").strip()
    if st not in ("done", "error", "pending"):
        raise HTTPException(400, "status חייב להיות done/error/pending")

    if st == "error":
        att = int(r.get("attempts") or 1)
        delay = _pos_retry_delay(att)
        db.pos_removal_retry(rid, error=body.error or "כשל בהזנה", delay_sec=delay)
        if att == POS_RETRY_ALERT_AT:
            try:
                _tg_admin("⚠️ הורדה מהמלאי #%s נכשלה %d פעמים ועדיין לא ירדה בקופה.\n"
                          "%s · ₪%s\nשגיאה: %s\nהמערכת ממשיכה לנסות." %
                          (rid, att, r.get("employee_name") or "",
                           r.get("amount") or "", (body.error or "")[:200]))
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "id": rid, "status": "pending",
                "attempts": att, "retry_in_sec": delay}

    db.pos_removal_set_status(rid, st, pos_doc_no=body.pos_doc_no or None,
                              error=body.error or None)
    return {"ok": True, "id": rid, "status": st}


# micro-cache קצרצר כדי לרכך לחיצות כפולות/כמה מסכי ניהול במקביל — עדיין "חי" לכל דבר
_live_stock_cache: dict = {}
# cache משותף לכל הסניפים — עם כמה סניפים פעילים, ערך גבוה יותר חוסך הצפת
# הטוקן המשותף (100/דקה). 90ש' מספיק טרי למענה ללקוח על "יש במלאי?".
_LIVE_STOCK_TTL_SEC = 90

# "האם הקופה מכירה את המזהה הזה בכלל" — תשובה יציבה (מוצר לא נעלם מהקופה),
# ולכן נשמרת לתמיד בזיכרון התהליך. נשאל רק כשהמלאי אפס בכל הסניפים.
_pos_known_cache: dict = {}


def _pos_product_unknown(pid: str) -> bool:
    """True אם הקופה לא מכירה את המזהה (למשל הועבר מזהה WooCommerce במקום מק"ט).
    ⚠️ /stock מחזיר אפס-לכל-סניף גם למזהה שגוי, ולכן זו הבדיקה היחידה שמבדילה.
    בספק (שגיאת API) מחזירים False — עדיף לא לצעוק 'מזהה שגוי' על תקלת רשת."""
    key = str(pid)
    if key in _pos_known_cache:
        return _pos_known_cache[key]
    try:
        unknown = not poller.client().get_product(key)
    except Exception as e:  # noqa: BLE001
        logger.warning("pos product probe failed for %s: %s", key, e)
        return False
    _pos_known_cache[key] = unknown
    return unknown


def _apply_dynamic(out: dict, pid: str) -> dict:
    """מזריק שכבת שריון/העברה (מ-DB שלנו) על תשובה — תמיד טרי, גם מ-cache.
    כך אישור קליטה/ביטול בקשה מתבטא מיד ולא תקוע ב-cache של הקופה."""
    bstat = db.product_branch_status(pid)
    for b in out.get("branches", []):
        st = bstat.get(b["id"])
        b["dyn_kind"] = (st or {}).get("kind")
        # reserved → יעד ההעברה (היחידה עדיין כאן); transit → מקור (היחידה בדרך לכאן)
        b["dyn_to"] = (cfg.branch_name(st["to_branch"])
                       if st and st.get("to_branch") is not None else "")
        b["dyn_from"] = (cfg.branch_name(st["from_branch"])
                         if st and st.get("from_branch") is not None else "")
        b["dyn_n"] = (st or {}).get("n", 0)
    if "serials" in out and out["serials"]:
        dyn = db.serial_dynamic_status([s.get("serial") for s in out["serials"]])
        for s in out["serials"]:
            d = dyn.get(str(s.get("serial")))
            s["dyn_kind"] = (d or {}).get("kind")
            s["dyn_branch"] = cfg.branch_name(d["to_branch"]) if d else ""
    return out


# ── 🛠️ תיקוני מעבדה — סיכום ללוח הבית ────────────────────────────────────────
_repairs_sum_cache = {"at": 0.0, "data": None}


@app.get("/api/admin/repairs/summary")
def admin_repairs_summary(fresh: int = 0, x_admin_key: Optional[str] = Header(None)):
    """סיכום תיקוני מעבדה, לפי סניף (ספרה ראשונה של fixId = סניף):
    • התקבלו ושוחררו היום (כמות+סכום) • התקבלו היום וטרם שוחררו (כמות)
    • שוחררו היום מהמתנה קודמת (כמות+סכום) • פתוחים במעבדה (כמות+ותיק ביותר)
    • תקועים 7+ ימים • מוכנים (fixedDate) וממתינים לאיסוף • תיקונים חוזרים
    (אותו טלפון תוך 30 יום משחרור קודם) • זמן טיפול ממוצע • הכנסות חודש/חודש-שעבר.
    NewOrder /api/Fixes מסונן לפי creationDate ומוגבל ~100 לתשובה → מושכים
    בפרוסות שבועיות 70 יום אחורה (מכסה חודש קלנדרי קודם מלא). cache 5 דק'."""
    _require_admin(x_admin_key)
    import time as _t
    from datetime import datetime as _dt, timedelta as _td
    # מטמון שעה (היה 5 דק'): כל רענון = **10 קריאות** ל-NewOrder (10 פרוסות שבועיות),
    # והקלף מתרענן לבד כל עוד הקונסולה פתוחה → 840 קריאות/יום בדוח של רפי (26/07).
    # נתוני מעבדה אינם זזים ברזולוציה של דקות; כפתור הרענון (fresh=1) עוקף מיידית.
    if _repairs_sum_cache["data"] and not fresh \
            and _t.time() - _repairs_sum_cache["at"] < 3600:
        return _repairs_sum_cache["data"]
    no = poller.client()
    try:
        from zoneinfo import ZoneInfo
        today = _dt.now(ZoneInfo(cfg.TZ)).date()
    except Exception:  # noqa: BLE001
        today = _dt.now().date()

    def _pd(s):
        s = str(s or "").strip()
        if not s:
            return None
        try:
            return _dt.strptime(s[:10], "%d/%m/%Y").date()
        except Exception:  # noqa: BLE001
            return None

    fixes = {}
    failed_slices = 0
    for i in range(10):                                  # 10 פרוסות של 7 ימים = 70 יום
        frm = today - _td(days=7 * (i + 1) - 1)
        to = today - _td(days=7 * i - (1 if i == 0 else 0))
        try:
            for f in (no.get_fixes(from_date=str(frm), to_date=str(to)) or []):
                if f.get("fixId"):
                    fixes[f["fixId"]] = f
        except Exception as e:  # noqa: BLE001
            failed_slices += 1
            logger.warning("repairs summary slice %s: %s", i, e)
    # פרוסות שנכשלו = דאטה חסר. עדיף מטמון ישן-ושלם מאשר ספירה חלקית שנראית אמיתית.
    if failed_slices and _repairs_sum_cache["data"]:
        logger.warning("repairs summary: %s slices failed — serving stale cache", failed_slices)
        return _repairs_sum_cache["data"]

    def _empty():
        return {"rec_rel": {"count": 0, "sum": 0.0}, "rec_open": {"count": 0},
                "rel_old": {"count": 0, "sum": 0.0},
                "open": {"count": 0, "oldest_days": 0},
                "stuck7": {"count": 0}, "awaiting": {"count": 0},
                "repeat": {"count": 0},
                "turnaround": {"days": 0, "count": 0},
                "month": {"cur": {"sum": 0.0, "count": 0}, "prev": {"sum": 0.0, "count": 0}}}
    out = {str(b): _empty() for b in (1, 2, 3, 4)}
    out["all"] = _empty()
    m_cur = (today.year, today.month)
    m_prev = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)

    def _charge(f):
        return float(f.get("invoiceCharge") or 0) or float(f.get("estimatedCharge") or 0)

    def _bump(bucket, f, created, delivered):
        charge = _charge(f)
        st = str(f.get("statusName") or "")
        cancelled = "בוטל" in st
        if created == today and delivered == today:
            bucket["rec_rel"]["count"] += 1
            bucket["rec_rel"]["sum"] += charge
        elif created == today and not delivered and not cancelled:
            bucket["rec_open"]["count"] += 1
        elif delivered == today and created and created < today:
            bucket["rel_old"]["count"] += 1
            bucket["rel_old"]["sum"] += charge
        if not delivered and not cancelled and created:
            bucket["open"]["count"] += 1
            age = (today - created).days
            if age > bucket["open"]["oldest_days"]:
                bucket["open"]["oldest_days"] = age

    # 🔁 תיקון חוזר: אותו טלפון לקוח פותח תיקון חדש תוך 30 יום משחרור תיקון קודם
    by_phone = {}
    for f in fixes.values():
        ph = str(((f.get("customer") or {}).get("phoneNumber")) or "").strip()
        if ph:
            by_phone.setdefault(ph, []).append(f)

    def _prev_delivered(f, created):
        ph = str(((f.get("customer") or {}).get("phoneNumber")) or "").strip()
        if not ph or not created:
            return None
        best = None
        for g in by_phone.get(ph, []):
            if g.get("fixId") == f.get("fixId"):
                continue
            gd = _pd(g.get("deliveredDate"))
            if gd and 0 <= (created - gd).days <= 30:
                if best is None or gd > best[0]:
                    best = (gd, g)
        return best

    def _row(f, br, days):
        cust = f.get("customer") or {}
        dev = f.get("deviceInfo") or {}

        def _fd(key):                      # "DD/MM/YYYY HH:MM" → "DD/MM/YY"
            d = _pd(f.get(key))
            return d.strftime("%d/%m/%y") if d else ""

        def _txt(key, cap=170):            # תלונה/הערות — שורה אחת נקייה
            return " ".join(str(f.get(key) or "").split())[:cap]
        return {"id": f.get("fixId"), "br": br, "days": days,
                "name": (cust.get("name") or "").strip(),
                "phone": (cust.get("phoneNumber") or "").strip(),
                "model": (dev.get("model") or "").strip(),
                "status": str(f.get("statusName") or "").strip(),
                "charge": _charge(f),
                "created": _fd("creationDate"), "fixed": _fd("fixedDate"),
                "delivered": _fd("deliveredDate"),
                "complain": _txt("customerComplain"),
                "remarks": _txt("fixRemarks")}

    rows = {"stuck": [], "awaiting": [], "repeat": [],
            "rec_rel": [], "rec_open": [], "rel_old": [], "open": []}
    for f in fixes.values():
        created = _pd(f.get("creationDate"))
        delivered = _pd(f.get("deliveredDate"))
        fixed = _pd(f.get("fixedDate"))
        cancelled = "בוטל" in str(f.get("statusName") or "")
        try:
            br = int(str(f.get("fixId"))[0])
        except Exception:  # noqa: BLE001
            br = 0
        rep = _prev_delivered(f, created)
        buckets = ([out[str(br)]] if str(br) in out else []) + [out["all"]]
        for b in buckets:
            _bump(b, f, created, delivered)
            if delivered and created and delivered >= created:
                b["turnaround"]["days"] += (delivered - created).days
                b["turnaround"]["count"] += 1
            if delivered:
                ym = (delivered.year, delivered.month)
                mk = "cur" if ym == m_cur else ("prev" if ym == m_prev else None)
                if mk:
                    b["month"][mk]["sum"] += _charge(f)
                    b["month"][mk]["count"] += 1
            if not delivered and not cancelled:
                if created and (today - created).days > 7:
                    b["stuck7"]["count"] += 1
                if fixed:
                    b["awaiting"]["count"] += 1
            if rep:
                b["repeat"]["count"] += 1
        if not delivered and not cancelled:
            if created and (today - created).days > 7:
                rows["stuck"].append(_row(f, br, (today - created).days))
            if fixed:
                rows["awaiting"].append(_row(f, br, (today - fixed).days))
            if created:
                rows["open"].append(_row(f, br, (today - created).days))
        if rep:
            r = _row(f, br, (created - rep[0]).days)
            r["prev_id"] = rep[1].get("fixId")
            rows["repeat"].append(r)
        # רשימות למדדי "היום" — אותם תנאים בדיוק כמו _bump, כדי שהפירוט יתאם 1:1
        if created == today and delivered == today:
            rows["rec_rel"].append(_row(f, br, 0))
        elif created == today and not delivered and not cancelled:
            rows["rec_open"].append(_row(f, br, 0))
        elif delivered == today and created and created < today:
            rows["rel_old"].append(_row(f, br, (delivered - created).days))

    # בלי קטימה — הרשימה חייבת להתאים 1:1 לספירה בצ'יפ בכל סינון סניף (סדרי גודל: עשרות)
    for k in rows:
        rows[k].sort(key=lambda r: -r["days"])
    for b in out.values():
        t = b["turnaround"]
        b["turnaround"] = {"avg_days": round(t["days"] / t["count"], 1) if t["count"] else None,
                           "count": t["count"]}

    data = {"date": str(today), "branches": out, "rows": rows, "scanned": len(fixes)}
    _repairs_sum_cache["data"] = data
    _repairs_sum_cache["at"] = _t.time()
    return data


@app.get("/api/admin/egress-ip")
def admin_egress_ip(x_admin_key: Optional[str] = Header(None)):
    """כתובת ה-IP היוצאת של השירות (ל-whitelisting אצל ספקים כמו Stellr).
    הערה: ב-Render יש לרוב כמה כתובות outbound קבועות — הרשימה המלאה בדשבורד."""
    _require_admin(x_admin_key)
    import requests as _rq
    out = {}
    for u in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            out[u.split("//")[1].split("/")[0]] = _rq.get(u, timeout=8).text.strip()
        except Exception as e:  # noqa: BLE001
            out[u] = f"err: {e}"
    return out


_repairs_rev_cache: dict = {}


@app.get("/api/admin/repairs/revenue")
def admin_repairs_revenue(branch_id: Optional[str] = None, period: Optional[str] = None,
                          from_date: Optional[str] = None, to_date: Optional[str] = None,
                          x_admin_key: Optional[str] = Header(None)):
    """הכנסות מעבדה לחתך תקופה/סניף — לפרוסת הדונאט בלוח הבית. אותם פרמטרים
    כמו sales/dashboard (period=yesterday / from_date+to_date / ברירת מחדל היום).
    הכנסה נספרת לפי תאריך שחרור (deliveredDate); כדי לתפוס שחרורים של תיקונים
    ותיקים מושכים creationDate עד 70 יום לפני תחילת הטווח. cache 5 דק' לכל חתך."""
    _require_admin(x_admin_key)
    import time as _t
    from datetime import datetime as _dt, timedelta as _td
    try:
        from zoneinfo import ZoneInfo
        today = _dt.now(ZoneInfo(cfg.TZ)).date()
    except Exception:  # noqa: BLE001
        today = _dt.now().date()
    if period == "yesterday":
        frm = to = today - _td(days=1)
    elif from_date and to_date:
        try:
            frm = _dt.strptime(from_date[:10], "%Y-%m-%d").date()
            to = _dt.strptime(to_date[:10], "%Y-%m-%d").date()
        except Exception:  # noqa: BLE001
            frm = to = today
    else:
        frm = to = today
    ck = (str(frm), str(to), str(branch_id or ""))
    hit = _repairs_rev_cache.get(ck)
    if hit and _t.time() - hit[0] < 300:
        return hit[1]

    def _pd(s):
        s = str(s or "").strip()
        if not s:
            return None
        try:
            return _dt.strptime(s[:10], "%d/%m/%Y").date()
        except Exception:  # noqa: BLE001
            return None

    no = poller.client()
    scan_from = frm - _td(days=70)
    fixes = {}
    failed_slices = 0
    cur = scan_from
    while cur <= to:
        nxt = min(cur + _td(days=6), to)
        try:
            for f in (no.get_fixes(from_date=str(cur), to_date=str(nxt)) or []):
                if f.get("fixId"):
                    fixes[f["fixId"]] = f
        except Exception as e:  # noqa: BLE001
            failed_slices += 1
            logger.warning("repairs revenue slice %s: %s", cur, e)
        cur = nxt + _td(days=1)
    # דאטה חלקי לא דורס מטמון שלם — עדיף מספר ישן-ונכון מחלקי-ושגוי
    if failed_slices and hit:
        logger.warning("repairs revenue: %s slices failed — serving stale cache", failed_slices)
        return hit[1]
    s = 0.0
    n = 0
    bb = {str(b): {"sum": 0.0, "count": 0} for b in (1, 2, 3, 4)}
    want = str(branch_id or "").strip()
    for f in fixes.values():
        delivered = _pd(f.get("deliveredDate"))
        if not delivered or delivered < frm or delivered > to:
            continue
        chg = float(f.get("invoiceCharge") or 0) or float(f.get("estimatedCharge") or 0)
        d1 = str(f.get("fixId"))[:1]
        if d1 in bb:                               # פילוח סניפים — תמיד מלא (לא מסונן)
            bb[d1]["sum"] += chg
            bb[d1]["count"] += 1
        if want and d1 != want:
            continue
        s += chg
        n += 1
    for v in bb.values():
        v["sum"] = round(v["sum"], 2)
    data = {"from": str(frm), "to": str(to), "branch_id": want or None,
            "sum": round(s, 2), "count": n, "by_branch": bb}
    if len(_repairs_rev_cache) > 24:
        _repairs_rev_cache.clear()
    _repairs_rev_cache[ck] = (_t.time(), data)
    return data


@app.get("/api/admin/live-stock/{pid}")
def admin_live_stock(pid: str, serials: int = 0, fresh: int = 0,
                     x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    """מלאי חי לפי סניף ישירות מהקופה, ואופציונלית גם היחידות הסריאליות (ספק+אחריות).
    נתוני הקופה ב-cache (90ש'), אבל שכבת השריון/העברה תמיד מחושבת טרי."""
    _require_admin_or_device(x_admin_key, x_device_token)
    import time as _time
    import copy as _copy
    key = (str(pid), bool(serials))
    hit = _live_stock_cache.get(key)
    if hit and not fresh and (_time.time() - hit[0]) < _LIVE_STOCK_TTL_SEC:
        return _apply_dynamic(_copy.deepcopy(hit[1]), pid)
    no = poller.client()
    try:
        stock = no.get_product_stock(pid)
    except Exception as e:  # noqa: BLE001
        logger.warning("live stock failed for %s: %s", pid, e)
        raise HTTPException(502, "לא ניתן לקרוא מהקופה כרגע")
    out = {
        "product_id": str(pid),
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "branches": [{"id": b, "name": cfg.branch_name(b), "qty": stock.get(b, 0) or 0}
                     for b in cfg.BRANCHES],
    }
    # ⚠️ ה-pid כאן הוא **מזהה הקופה** (=המק"ט), לא מזהה WooCommerce. לקופה אין מושג
    # על מזהי WC, ומדובק: /stock מחזיר לשניהם בדיוק אותו דבר — שורה לכל סניף עם 0.
    # כלומר "אפס בכל הסניפים" לא מבדיל בין מוצר שבאמת חסר לבין מזהה שגוי לגמרי
    # (כך נקרא בטעות מוצר שהיה במלאי כ"חסר"). ההבדל היחיד: get_product מחזיר None
    # למזהה לא-מוכר. קוראים לו **רק כשהכול אפס** (ומטמון) כדי לא לבזבז מכסה.
    if not any((b["qty"] or 0) for b in out["branches"]):
        out["unknown_product"] = _pos_product_unknown(pid)
        if out["unknown_product"]:
            out["note"] = ("הקופה לא מכירה מזהה זה — ודא שהעברת מק\"ט (מזהה קופה) "
                           "ולא מזהה WooCommerce. זה **לא** אומר שהמוצר חסר במלאי.")
    if serials:
        try:
            raw = no.get_product_serials(pid) or []
        except Exception as e:  # noqa: BLE001
            logger.warning("live serials failed for %s: %s", pid, e)
            raw = None
        if raw is None:
            out["serials_error"] = True
        else:
            ser = []
            for s in raw:
                try:
                    bid = int(s.get("branchId"))
                except (TypeError, ValueError):
                    bid = None
                sup = s.get("supplier") or {}
                war = s.get("warranty") or {}
                ser.append({
                    "serial": s.get("serial"), "status": s.get("status"),
                    "branch_id": bid, "branch_name": cfg.branch_name(bid) if bid else "",
                    "insert_date": s.get("insertDate") or "",
                    "supplier": (sup.get("name") or "").strip() if isinstance(sup, dict) else "",
                    "warranty": (war.get("name") or "").strip() if isinstance(war, dict) else "",
                    "warranty_months": war.get("duration") if isinstance(war, dict) else None,
                })
            out["serials"] = ser
    _live_stock_cache[key] = (_time.time(), out)   # ה-cache שומר נתוני קופה בלבד
    return _apply_dynamic(_copy.deepcopy(out), pid)


# ── חיבור לאתר (WooCommerce) — אייקון "אתר" בטאב מלאי חי ──────────
# מק"ט בקופה == SKU באתר. found=וריאציה/מוצר מחובר. creds מ-.env (WC_*); בלעדיהם — האייקון מוסתר.
_wc_cache: dict = {}
_WC_TTL_SEC = 900
_wc_full_cache: dict = {}   # תשובת חלונית מלאה (pos+variants) — cache קצר משותף
_WC_FULL_TTL_SEC = 180


def _wc_creds():
    u = os.getenv("WC_STORE_URL", "").rstrip("/")
    k = os.getenv("WC_CONSUMER_KEY", "")
    s = os.getenv("WC_CONSUMER_SECRET", "")
    return (u, k, s) if (u and k and s) else None


# ──────────────────────────────────────────────────────────────
# 💳 blenderPay — תמחור מסלולי הלוואה לקונסולת הסניף
# ──────────────────────────────────────────────────────────────
# מקור האמת הוא תוסף Blender שבאתר: הוא מושך את התמחור מה-API של Blender
# ושומר אותו ב-wp_option `woocommerce_blender_pricing_cache` (24ש׳).
# GreenOS הוא אפליקציה נפרדת (Render) ואין לו את window.gmBpCfg של האתר,
# ולכן הוא קורא את אותו option דרך גשר דביר (`/dvir/v1/debug/options`,
# קריאה-בלבד) ומחזיק מטמון משלו ל-24ש׳ — בדיוק כמו מחזור החיים של Blender.
# ⛔ אבטחה: ה-option של הגדרות השער (`woocommerce_blender_settings`) מכיל
#    מפתח RSA פרטי. אנחנו קוראים ממנו אך ורק שני מספרים (סכום מינימום/מקסימום
#    לעסקה) — שום שדה אחר לא נשמר, לא מוחזר ללקוח ולא נכתב ללוג.
_BP_FALLBACK_OPTS = [{"T": 12, "K": 8.00}, {"T": 18, "K": 8.01}, {"T": 24, "K": 8.00},
                     {"T": 30, "K": 8.01}, {"T": 36, "K": 8.00}]
_BP_MIN_DEFAULT = 1000.0
_bp_cache: dict = {}          # {"at": epoch, "data": {...}}
_BP_TTL_SEC = 24 * 3600


def _bp_wp_options(prefix: str, timeout: int = 20):
    """קריאת wp_options לפי prefix דרך גשר דביר (read-only). dict או None."""
    base = os.getenv("WC_STORE_URL", "").rstrip("/")
    u, p = os.getenv("WP_USERNAME", ""), os.getenv("WP_APP_PASSWORD", "")
    if not (base and u and p):
        return None
    import requests as _rq
    # UA דמוי-דפדפן: Cloudflare SBFM חוסם User-Agent של ספריות מדאטה-סנטר
    r = _rq.get(base + "/wp-json/dvir/v1/debug/options",
                params={"prefix": prefix}, auth=(u, p),
                headers={"User-Agent": "Mozilla/5.0 (compatible; GreenOS/1.0; greenmobile.co.il)"},
                timeout=timeout)
    if r.status_code != 200:
        return None
    return (r.json() or {}).get("options") or {}


def _bp_fetch_pricing() -> dict:
    """מושך opts + סף מינימום/מקסימום מהאתר. תמיד מחזיר מבנה שמיש."""
    out = {"opts": [o.copy() for o in _BP_FALLBACK_OPTS], "min": _BP_MIN_DEFAULT,
           "max": 0.0, "source": "fallback", "stamp": None}
    try:
        opts_raw = _bp_wp_options("woocommerce_blender_pricing_cache")
        cache = (opts_raw or {}).get("woocommerce_blender_pricing_cache") or {}
        offers = cache.get("offerOptions") if isinstance(cache, dict) else None
        parsed = []
        for o in (offers or []):
            try:
                t = int(o.get("T") or 0)
                k = float(o.get("PricePerK"))
            except Exception:
                continue
            if t > 0 and k >= 0:
                parsed.append({"T": t, "K": k})
        if parsed:
            parsed.sort(key=lambda x: x["T"])
            out["opts"] = parsed
            out["source"] = "wp"
            out["stamp"] = cache.get("timeStamp")
    except Exception as e:
        logger.warning("blender pricing fetch failed: %s", type(e).__name__)
    try:
        # ⛔ מהאובייקט הזה נלקחים שני מספרים בלבד — ראה הערת האבטחה למעלה
        st = (_bp_wp_options("woocommerce_blender_settings") or {}).get(
            "woocommerce_blender_settings") or {}
        mn, mx = st.get("min_order_total"), st.get("max_order_total")
        st = None
        if mn is not None and float(mn) > 0:
            out["min"] = float(mn)
        if mx is not None and float(mx) > 0:
            out["max"] = float(mx)
    except Exception as e:
        logger.warning("blender limits fetch failed: %s", type(e).__name__)
    return out


@app.get("/api/blender/pricing")
def blender_pricing(refresh: int = 0,
                    x_admin_key: Optional[str] = Header(None),
                    x_device_token: Optional[str] = Header(None)):
    """{opts,min,max,source} למחשבון התשלומים בטאב blenderPay.
    פתוח למנהל וגם למכשיר סניפי מאושר — הטאב נועד למוכרים בסניפים."""
    import time as _t
    _require_admin_or_device(x_admin_key, x_device_token)
    hit = _bp_cache.get("data")
    if hit and not refresh and (_t.time() - _bp_cache.get("at", 0)) < _BP_TTL_SEC:
        return dict(hit, cached=True)
    data = _bp_fetch_pricing()
    # משיכה שנכשלה לא דורסת מטמון תקין קיים (עדיף נתון אמיתי ישן מגיבוי)
    if data.get("source") == "fallback" and hit and hit.get("source") == "wp":
        return dict(hit, cached=True, stale=True)
    _bp_cache["data"], _bp_cache["at"] = data, _t.time()
    return dict(data, cached=False)


# ── חיפוש למוקאפ: פרוקסי באותו-מקור למנוע החיפוש של האתר ──
# מנוע החיפוש החי הוא FiboSearch Pro (dgwt-wcas). ה-AJAX שלו חסום ב-Cloudflare
# לגישה חוצת-מקור/דאטה-סנטר, ולכן המוקאפ (שמוגש מכאן, אותו מקור) שולף הצעות
# מאותו אינדקס מוצרים דרך WC Store API הציבורי. בעלייה-לאוויר השדה יהפוך
# לווידג'ט [fibosearch] הנייטיב וישתמש במנוע ישירות.
_mock_search_cache: dict = {}
_MOCK_SEARCH_TTL = 120


@app.get("/api/mock/search")
def mock_search(q: str = "", limit: int = 7):
    import time as _t
    import html as _html
    q = (q or "").strip()
    if len(q) < 2:
        return {"q": q, "results": []}
    limit = max(1, min(int(limit or 7), 12))
    ck = f"{q}|{limit}"
    hit = _mock_search_cache.get(ck)
    if hit and (_t.time() - hit[0]) < _MOCK_SEARCH_TTL:
        return hit[1]
    # Cloudflare blocks the public Store API from datacenter IPs (Render), so use
    # the authenticated wc/v3 REST — the same path the rest of this app uses and
    # which CF lets through with the consumer key.
    creds = _wc_creds()
    if not creds:
        return {"q": q, "results": [], "error": "no WC creds"}
    base, ck, cs = creds
    out = []

    def _money(v):
        try:
            return round(float(v))
        except Exception:
            return None

    try:
        import requests as _rq
        r = _rq.get(base + "/wp-json/wc/v3/products",
                    params={"search": q, "per_page": limit, "status": "publish",
                            "catalog_visibility": "visible", "orderby": "popularity"},
                    auth=(ck, cs), timeout=12)
        if r.status_code == 200:
            for p in r.json():
                imgs = p.get("images") or []
                out.append({
                    "id": p.get("id"),
                    "name": _html.unescape(p.get("name") or "").strip(),
                    "price": _money(p.get("price")),
                    "regular": _money(p.get("regular_price")),
                    "on_sale": bool(p.get("on_sale")),
                    "img": (imgs[0].get("src")) if imgs else "",
                    "url": p.get("permalink") or "",
                })
    except Exception as e:
        return {"q": q, "results": [], "error": str(e)[:120]}
    res = {"q": q, "results": out}
    _mock_search_cache[ck] = (_t.time(), res)
    return res


# ── העשרת שורות העברה/שידור בצבע (מ-WooCommerce לפי SKU) ──
# שם המוצר מהקופה (NewOrder) לא תמיד כולל צבע (למשל אביזרים — "Xbox Wireless
# Controller" בלי "לבן"). מושכים את הצבע מהווריאציה ב-WooCommerce לפי SKU
# (מק"ט בקופה == SKU באתר) ומציגים אותו לצד המק"ט, כדי שהסניף ידע מה להעביר.
_sku_color_cache: dict = {}
_SKU_COLOR_TTL = 24 * 3600


# ── מטמון עמיד (22/10/2026) ──────────────────────────────────────────
# המטמונים בזיכרון מתאפסים בכל פריסה ל-Render → גל בקשות ל-WooCommerce אחרי כל עדכון קוד
# (חלק מהעומס שהפיל את ה-PHP). שכבה שנייה ב-DB (sales_ingest_state, מפתח "pc:<ns>:<key>"):
# זיכרון קודם, DB רק בהחטאה. כשל DB → מתנהג כמו קודם (רק זיכרון).
def _pcache_get(ns: str, key):
    try:
        raw = db.sales_state_get(f"pc:{ns}:{key}")
        if not raw:
            return None
        d = json_mod.loads(raw)
        import time as _t
        if _t.time() < float(d.get("exp") or 0):
            return d.get("v")
    except Exception:  # noqa: BLE001
        pass
    return None


def _pcache_set(ns: str, key, value, ttl_sec: float):
    try:
        import time as _t
        db.sales_state_set(f"pc:{ns}:{key}", json_mod.dumps({"exp": _t.time() + ttl_sec, "v": value}, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _variant_color(sku) -> str:
    """צבע הווריאציה ('בחירת צבע') מ-WooCommerce לפי SKU. '' אם אין/לא וריאציה. cache 24ש."""
    sku = str(sku or "").strip()
    if not sku:
        return ""
    import time as _t
    hit = _sku_color_cache.get(sku)
    if hit and (_t.time() - hit[0]) < _SKU_COLOR_TTL:
        return hit[1]
    pv = _pcache_get("color", sku)          # שורד פריסה
    if pv is not None:
        _sku_color_cache[sku] = (_t.time(), pv)
        return pv
    creds = _wc_creds()
    if not creds:
        return ""
    base, k, s = creds
    color = ""
    try:
        import requests as _rq
        r = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": sku},
                    auth=(k, s), timeout=8)
        arr = r.json() if r.ok else []
        p = arr[0] if isinstance(arr, list) and arr else None
        for a in ((p or {}).get("attributes") or []):
            if a.get("name") == "בחירת צבע" and a.get("option"):
                color = a.get("option")
                break
    except Exception as e:  # noqa: BLE001
        logger.warning("variant color lookup failed for %s: %s", sku, e)
        # ⛔ 22/10/2026: בלי cache לכשל, כל רענון לוח (כל כמה שניות × כל מסך × כל סניף) ניסה שוב —
        # האתר האט → הבדיקות נכשלו → נוסו שוב → האתר קרס (~200 בקשות/שעה לכל מק"ט).
        # כשל נשמר ל-10 דק' (TTL קצר מה-24ש של הצלחה).
        _sku_color_cache[sku] = (_t.time() - _SKU_COLOR_TTL + 600, "")
        return ""
    _sku_color_cache[sku] = (_t.time(), color)
    _pcache_set("color", sku, color, _SKU_COLOR_TTL)
    return color


def _enrich_color(lines):
    """מוסיף שדה color לכל שורה (ריק אם אין). לא משנה את השם. fail-soft."""
    for ln in lines or []:
        try:
            if not ln.get("color"):
                ln["color"] = _variant_color(ln.get("product_id"))
        except Exception:  # noqa: BLE001
            ln.setdefault("color", "")
    return lines


@app.get("/api/admin/wc-link/{sku}")
def admin_wc_link(sku: str, pos: int = 0, fallback: int = 0, fresh: int = 0,
                  name: Optional[str] = None,
                  x_admin_key: Optional[str] = Header(None), x_device_token: Optional[str] = Header(None)):
    """איתור הפריט באתר לפי SKU. pos=1 מוסיף מחיר קופה חי (להשוואת מחיר — כלל חובה);
    fallback=1 מנסה למצוא את עמוד המוצר הראשי לפי שם; fresh=1 עוקף את ה-cache
    (פתיחת חלונית — כדי שחיבור מק"ט טרי ייראה מיד)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    if not creds:
        return {"available": False}
    import time as _time
    import requests as _rq
    base, k, s = creds
    # cache של התשובה המלאה (כולל מחיר קופה + וריאציות) — חוסך את קריאות
    # ה-NewOrder/WooCommerce הכבדות בפתיחות חוזרות מכמה סניפים. ~3 דק'.
    _full_key = (sku, bool(pos), bool(fallback))
    if not fresh:
        fhit = _wc_full_cache.get(_full_key)
        if fhit and (_time.time() - fhit[0]) < _WC_FULL_TTL_SEC:
            return dict(fhit[1])
    hit = None if fresh else _wc_cache.get(sku)
    if hit and (_time.time() - hit[0]) < _WC_TTL_SEC:
        out = dict(hit[1])
    else:
        out = {"available": True, "found": False, "sku": sku, "store": base}
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": sku},
                        auth=(k, s), timeout=15)
            items = r.json() if r.ok else []
        except Exception as e:  # noqa: BLE001
            logger.warning("wc lookup failed for %s: %s", sku, e)
            items = []
        p = items[0] if isinstance(items, list) and items else None
        if p:
            img = (p.get("image") or (p.get("images") or [{}])[0] or {})
            out.update({
                "found": True, "type": p.get("type"), "name": p.get("name"),
                "id": p.get("id"), "parent_id": p.get("parent_id"),
                "price": p.get("price"), "regular_price": p.get("regular_price"),
                "sale_price": p.get("sale_price"), "permalink": p.get("permalink"),
                "image": (img or {}).get("src", ""),
                "attributes": [{"name": a.get("name"), "option": a.get("option")}
                               for a in (p.get("attributes") or []) if a.get("option")],
            })
        _wc_cache[sku] = (_time.time(), dict(out))
    if fallback and not out.get("found") and name:
        # ניסיון לעמוד הראשי לפי שם (האייקון נשאר "כבוי", אבל יש לאן לפתוח)
        try:
            q = (name or "").split(" - ")[0].strip()[:60]
            r = _rq.get(base + "/wp-json/wc/v3/products",
                        params={"search": q, "per_page": 1}, auth=(k, s), timeout=15)
            arr = r.json() if r.ok else []
            if arr:
                f = arr[0]
                fimg = (f.get("images") or [{}])[0] or {}
                out["fallback"] = {"name": f.get("name"), "permalink": f.get("permalink"),
                                   "price": f.get("price"), "image": fimg.get("src", "")}
        except Exception as e:  # noqa: BLE001
            logger.warning("wc fallback search failed for %s: %s", sku, e)
    if pos:
        # מחיר קופה חי — תמיד להשוות מחיר קופה↔אתר לפני אזכור מחיר ללקוח
        try:
            prod = poller.client().get_product(sku)
            out["pos_price"] = prod.get("price") if prod else None
        except Exception as e:  # noqa: BLE001
            logger.warning("pos price lookup failed for %s: %s", sku, e)
            out["pos_price"] = None
    if pos and out.get("found") and out.get("type") == "variation":
        # וריאציות-אחיות (רק בפתיחת חלונית): אותו צבע+נפח (זהות המק"ט בקופה),
        # מאפיינים אחרים שמשנים מחיר (אחריות יבואן וכד') → כפתורי החלפה בחלונית
        _IDENT = {"בחירת צבע", "בחירת נפח אחסון"}
        try:
            parent = out.get("parent_id")
            if parent:
                r = _rq.get(base + f"/wp-json/wc/v3/products/{parent}/variations",
                            params={"per_page": 100}, auth=(k, s), timeout=20)
                vars_ = r.json() if r.ok else []
                mine = {a["name"]: a["option"] for a in out.get("attributes", [])}
                ident = {n: v for n, v in mine.items() if n in _IDENT}
                cands = []
                for v in vars_:
                    va = {a.get("name"): a.get("option") for a in (v.get("attributes") or [])}
                    if any(va.get(n) != val for n, val in ident.items()):
                        continue
                    vimg = (v.get("image") or {})
                    cands.append({"id": v.get("id"), "sku": v.get("sku") or "", "price": v.get("price"),
                                  "regular_price": v.get("regular_price"), "sale_price": v.get("sale_price"),
                                  "permalink": v.get("permalink"), "image": vimg.get("src", ""),
                                  "attrs": {n: va.get(n) for n in va if n not in ident and va.get(n)}})
                switch = {}
                for c in cands:
                    for n, vv in c["attrs"].items():
                        switch.setdefault(n, set()).add(vv)
                switch_attrs = [{"name": n, "options": sorted(vals)}
                                for n, vals in switch.items() if len(vals) > 1]
                if switch_attrs and len(cands) > 1:
                    out["variants"] = {"fixed": [{"name": n, "option": v} for n, v in ident.items()],
                                       "switch_attrs": switch_attrs, "options": cands}
        except Exception as e:  # noqa: BLE001
            logger.warning("wc sibling variations failed for %s: %s", sku, e)
    _wc_full_cache[_full_key] = (_time.time(), dict(out))
    return out


@app.get("/api/admin/wc-search")
def admin_wc_search(q: str = "", x_admin_key: Optional[str] = Header(None),
                    x_device_token: Optional[str] = Header(None)):
    """חיפוש מוצרים באתר לפי שם — להצמדת מק"ט קופה לווריאציה/מוצר שאינו מחובר.
    מחזיר רשימה שטוחה: לכל מוצר פשוט שורה אחת, לכל מוצר משתנה שורה לכל וריאציה.
    מסומן sku אם כבר תפוס (כדי שלא נדרוס בטעות)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    q = (q or "").strip()
    if not creds or len(q) < 2:
        return {"results": []}
    base, k, s = creds
    import requests as _rq
    import re as _re

    def _fetch(query):
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products",
                        params={"search": query, "per_page": 12, "status": "publish"},
                        auth=(k, s), timeout=15)
            if not r.ok:
                logger.warning("wc-search %s -> %s %s", query, r.status_code, r.text[:160])
                return []
            j = r.json()
            return j if isinstance(j, list) else []
        except Exception as e:  # noqa: BLE001
            logger.warning("wc-search failed for %s: %s", query, e)
            return []

    def _is_junk_sku(sku):
        """מק"ט משוכפל — שריד משכפול ליסט (WooCommerce מוסיף סיומת -1/-1-1 כשמנסים
        לשמור מק"ט כפול). מק"טי קופה אמיתיים הם מספר נקי בלי מקפים. מק"ט כזה אינו
        חיבור אמיתי — מתייחסים אליו כלא-מחובר, וההתאמה באה מהדגם/צבע/נפח, לא ממנו."""
        return bool(_re.fullmatch(r"\d+(-\d+)+", (sku or "").strip()))

    # שם המוצר בקופה הוא באנגלית וכולל צבע/נפח (למשל "Xiaomi Redmi 15C 128GB Blue"),
    # אבל שם המוצר באתר בעברית והצבע/נפח הם וריאציות — לכן המחרוזת המלאה מחזירה 0.
    # אם החיפוש המלא ריק — מסירים מילות צבע/נפח ואז מקצרים מהסוף עד שנמצא.
    _COLORS = {"black", "white", "blue", "green", "red", "gold", "silver", "gray",
               "grey", "orange", "purple", "pink", "yellow", "titanium", "graphite",
               "cream", "lavender", "mint", "navy", "beige", "rose",
               "שחור", "לבן", "כחול", "ירוק", "אדום", "זהב", "כסף", "כסוף", "אפור",
               "כתום", "סגול", "ורוד", "צהוב", "תכלת", "חום", "קרם", "טיטניום"}
    prods = _fetch(q)
    if not prods:
        toks = q.split()
        # מסירים צבעים וטוקני נפח/RAM (128GB / 256gb / 8GB / 1TB)
        core = [t for t in toks if t.lower() not in _COLORS
                and not _re.fullmatch(r"\d+(gb|tb)", t.lower())]
        if core and core != toks:
            prods = _fetch(" ".join(core))
        # עדיין ריק — מקצרים מילה-מילה מהסוף (ברנד+דגם לרוב בהתחלה)
        while not prods and len(core) > 1:
            core = core[:-1]
            prods = _fetch(" ".join(core))
    out = []
    for p in (prods or []):
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        pname = p.get("name") or ""
        img = ((p.get("images") or [{}])[0] or {}).get("src", "")
        if p.get("type") == "variable":
            try:
                rv = _rq.get(base + f"/wp-json/wc/v3/products/{pid}/variations",
                             params={"per_page": 100}, auth=(k, s), timeout=20)
                vars_ = rv.json() if rv.ok else []
            except Exception as e:  # noqa: BLE001
                logger.warning("wc-search variations failed for %s: %s", pid, e)
                vars_ = []
            for v in (vars_ or []):
                attrs = " / ".join(a.get("option") for a in (v.get("attributes") or [])
                                   if a.get("option"))
                vimg = (v.get("image") or {}).get("src", "") or img
                vsku = v.get("sku") or ""
                out.append({"product_id": pid, "variation_id": v.get("id"),
                            "name": pname, "label": attrs or "וריאציה",
                            "sku": vsku, "junk": _is_junk_sku(vsku),
                            "price": v.get("price"),
                            "image": vimg, "type": "variation"})
        else:
            psku = p.get("sku") or ""
            out.append({"product_id": pid, "variation_id": 0,
                        "name": pname, "label": "", "sku": psku,
                        "junk": _is_junk_sku(psku),
                        "price": p.get("price"), "image": img, "type": "simple"})
    # ── דירוג לפי רלוונטיות (דגם + נפח + צבע) ──
    # WC מחזיר את כל הווריאציות של כל מוצר שמתאים בשם → בלי דירוג זה "מציף" את כל
    # הצבעים/נפחים. מדרגים כל וריאציה מול מילות החיפוש המקוריות: נפח (256gb) וצבע
    # (Porcelain→פורצלן) במשקל גבוה, טוקני דגם (10/pro/xl) נמוך. match=True רק אם
    # גם הנפח וגם הצבע שביקש נמצאים — כדי שלא "יחליף" וריאציה בצבע אחר בטעות.
    _COLOR_HE = {
        "porcelain": "פורצלן", "obsidian": "אובסידיאן", "moonstone": "מונסטון",
        "hazel": "הייזל", "jade": "ג׳ייד", "black": "שחור", "white": "לבן",
        "gray": "אפור", "grey": "אפור", "green": "ירוק", "blue": "כחול",
        "red": "אדום", "pink": "ורוד", "purple": "סגול", "gold": "זהב",
        "silver": "כסף", "cream": "קרם", "lavender": "לבנדר", "mint": "מנטה",
        "titanium": "טיטניום", "graphite": "גרפיט", "navy": "כחול", "orange": "כתום",
        "yellow": "צהוב", "beige": "בז׳", "coral": "אלמוג",
    }
    _TIERS = {"pro", "xl", "ultra", "max", "plus", "fe", "mini", "air", "edge",
              "fold", "flip", "neo", "lite", "prime", "ace", "se"}
    qtl = [t for t in _re.split(r"[\s/,]+", q.lower()) if t]
    q_storage = [t for t in qtl if _re.fullmatch(r"\d+(gb|tb)", t)]
    q_colors = [t for t in qtl if t in _COLOR_HE]
    # מספרי דגם (10/9/15) וטוקני דרגה (pro/xl/ultra) — מבדילים בין Pixel 10 ל-9
    # ובין Pro ל-Pro XL. חובה שיתאימו ל-match, אחרת "החלף" ידביק לדגם הלא-נכון.
    q_models = [t for t in qtl if _re.fullmatch(r"\d{1,3}", t)]
    q_tiers = [t for t in qtl if t in _TIERS]
    for row in out:
        hay = (str(row.get("name", "")) + " " + str(row.get("label", ""))).lower()
        hay_ns = hay.replace(" ", "")
        hay_toks = set(_re.split(r"[\s/,\-]+", hay))
        sc = 0
        st_ok = bool(q_storage) and all(st in hay_ns for st in q_storage)
        for st in q_storage:
            if st in hay_ns:
                sc += 4
        col_ok = False
        for c in q_colors:
            if _COLOR_HE[c] in hay or c in hay:
                sc += 4
                col_ok = True
        # מספר דגם וטוקני דרגה — משקל הגבוה ביותר (מבדילים דגם 10 מ-9, Pro מ-XL),
        # מעל צבע, כדי שהדגם הנכון יעלה למעלה גם כשהצבע המבוקש לא קיים. נדרשים ל-match.
        model_ok = all(m in hay_toks for m in q_models)
        tier_ok = all(t in hay_toks for t in q_tiers)
        for m in q_models:
            if m in hay_toks:
                sc += 6
        for t in q_tiers:
            if t in hay_toks:
                sc += 3
        for t in qtl:
            if t in q_storage or t in q_colors or t in q_models or t in q_tiers or len(t) < 2:
                continue
            if t in hay:
                sc += 1
        row["score"] = sc
        # התאמה מלאה: נפח + צבע + מספר-דגם + דרגה שביקש (אם ביקש) — כולם תואמים
        asked = bool(q_storage or q_colors or q_models or q_tiers)
        row["match"] = bool(asked
                            and (st_ok or not q_storage)
                            and (col_ok or not q_colors)
                            and model_ok and tier_ok)
    out.sort(key=lambda r: r.get("score", 0), reverse=True)
    return JSONResponse({"results": out},
                        headers={"Cache-Control": "no-store"})


class WcConnectIn(BaseModel):
    product_id: int
    variation_id: int = 0
    sku: str
    force: bool = False        # המק"ט תפוס במוצר אחר → לנקות משם ולהעביר לכאן (החלפת חיבור)


@app.post("/api/admin/wc-connect")
def admin_wc_connect(body: WcConnectIn, x_admin_key: Optional[str] = Header(None),
                     x_device_token: Optional[str] = Header(None)):
    """מצמיד מק"ט קופה (NewOrder) לווריאציה/מוצר באתר. variation_id=0 → מוצר פשוט.
    בודק שהמק"ט לא תפוס כבר במקום אחר (SKU חייב להיות ייחודי בכל החנות)."""
    actor = _actor_name(x_admin_key, x_device_token)
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    if not creds:
        raise HTTPException(503, "wc not configured")
    base, k, s = creds
    sku = (body.sku or "").strip()
    if not sku:
        raise HTTPException(400, "missing sku")
    import requests as _rq
    # בדיקת ייחודיות — אם המק"ט כבר תפוס במוצר/וריאציה אחרים, לא דורסים
    try:
        rc = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": sku},
                     auth=(k, s), timeout=15)
        ex = rc.json() if rc.ok else []
        if isinstance(ex, list) and ex:
            e0 = ex[0]
            same = (e0.get("id") == body.variation_id) if body.variation_id \
                else (e0.get("id") == body.product_id)
            if not same:
                if not body.force:
                    return JSONResponse(
                        {"ok": False, "reason": "taken",
                         "by": {"id": e0.get("id"), "name": e0.get("name"),
                                "permalink": e0.get("permalink")}},
                        status_code=409, headers={"Cache-Control": "no-store"})
                # force=החלפת חיבור: מנקים את המק"ט מהמוצר השגוי לפני שמצמידים לחדש
                try:
                    _rq.put(base + f"/wp-json/wc/v3/products/{e0.get('id')}",
                            json={"sku": ""}, auth=(k, s), timeout=20)
                    logger.info("wc-connect force: cleared sku %s from old id %s", sku, e0.get("id"))
                except Exception as e:  # noqa: BLE001
                    logger.warning("wc-connect force clear failed for %s: %s", sku, e)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("wc-connect uniqueness check failed for %s: %s", sku, e)
    # כתיבת ה-SKU
    if body.variation_id:
        url = base + f"/wp-json/wc/v3/products/{body.product_id}/variations/{body.variation_id}"
    else:
        url = base + f"/wp-json/wc/v3/products/{body.product_id}"
    try:
        rp = _rq.put(url, json={"sku": sku}, auth=(k, s), timeout=20)
        if not rp.ok:
            logger.warning("wc-connect PUT %s -> %s %s", url, rp.status_code, rp.text[:200])
            return JSONResponse({"ok": False, "reason": "wc_error",
                                 "detail": rp.text[:200]},
                                status_code=502, headers={"Cache-Control": "no-store"})
        d = rp.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("wc-connect PUT failed for %s: %s", sku, e)
        raise HTTPException(502, "wc write failed")
    # ניקוי cache כדי שהאייקון יידלק מיד בפתיחה הבאה
    _sku_color_cache.pop(sku, None)
    _wc_cache.pop(sku, None)
    for kk in [kx for kx in _wc_full_cache if kx[0] == sku]:
        _wc_full_cache.pop(kk, None)
    logger.info("wc-connect: sku %s -> id %s by %s", sku, d.get("id"), actor or "?")
    return JSONResponse({"ok": True, "id": d.get("id"),
                         "permalink": d.get("permalink"), "name": d.get("name")},
                        headers={"Cache-Control": "no-store"})


class WcDisconnectIn(BaseModel):
    sku: str


@app.post("/api/admin/wc-disconnect")
def admin_wc_disconnect(body: WcDisconnectIn, x_admin_key: Optional[str] = Header(None),
                        x_device_token: Optional[str] = Header(None)):
    """מסיר את הצמדת מק"ט הקופה מהמוצר באתר (מנקה את ה-SKU מהמוצר שמחזיק אותו) —
    לתיקון חיבור שגוי. אחרי זה הפריט יופיע 'לא מחובר' וניתן לחבר נכון."""
    actor = _actor_name(x_admin_key, x_device_token)
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    if not creds:
        raise HTTPException(503, "wc not configured")
    base, k, s = creds
    sku = (body.sku or "").strip()
    if not sku:
        raise HTTPException(400, "missing sku")
    import requests as _rq
    try:
        rc = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": sku}, auth=(k, s), timeout=15)
        ex = rc.json() if rc.ok else []
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"wc lookup failed: {e}")

    def _flush():
        _wc_cache.pop(sku, None)
        _sku_color_cache.pop(sku, None)
        for kk in [kx for kx in _wc_full_cache if kx[0] == sku]:
            _wc_full_cache.pop(kk, None)

    if not (isinstance(ex, list) and ex):
        _flush()
        return JSONResponse({"ok": True, "already": True}, headers={"Cache-Control": "no-store"})
    e0 = ex[0]
    try:
        rp = _rq.put(base + f"/wp-json/wc/v3/products/{e0.get('id')}",
                     json={"sku": ""}, auth=(k, s), timeout=20)
        if not rp.ok:
            return JSONResponse({"ok": False, "detail": rp.text[:200]},
                                status_code=502, headers={"Cache-Control": "no-store"})
    except Exception as e:  # noqa: BLE001
        logger.warning("wc-disconnect PUT failed for %s: %s", sku, e)
        raise HTTPException(502, "wc write failed")
    _flush()
    logger.info("wc-disconnect: sku %s cleared from id %s by %s", sku, e0.get("id"), actor or "?")
    return JSONResponse({"ok": True, "id": e0.get("id"), "name": e0.get("name")},
                        headers={"Cache-Control": "no-store"})


# ── Green Care — ניהול הגנה מורחבת פר-מוצר ──────────────────────────
# חיפוש מוצר-הורה באתר → פאנל הגדרות (הפעלה/טירים/מחיר עם דריסה) → שמירה ל-DB
# ודחיפת meta למוצר ההורה ב-WooCommerce (חל על כל הווריאציות).
def _gc_price_of(p: dict, base, k, s) -> float:
    """מחיר לחישוב הנוסחה: מוצר פשוט = price; משתנה = מחיר הווריאציה המינימלי
    (או שדה price של ההורה כ-fallback)."""
    try:
        pr = float(p.get("price") or 0)
    except (TypeError, ValueError):
        pr = 0.0
    if p.get("type") == "variable":
        try:
            import requests as _rq
            rv = _rq.get(base + f"/wp-json/wc/v3/products/{p.get('id')}/variations",
                         params={"per_page": 100}, auth=(k, s), timeout=20)
            prices = [float(v.get("price")) for v in (rv.json() if rv.ok else [])
                      if v.get("price")]
            if prices:
                pr = min(prices)
        except Exception as e:  # noqa: BLE001
            logger.warning("greencare variation price lookup failed for %s: %s", p.get("id"), e)
    return pr


@app.get("/api/admin/greencare/lookup")
def admin_greencare_lookup(q: str = "", x_admin_key: Optional[str] = Header(None),
                           x_device_token: Optional[str] = Header(None)):
    """חיפוש מוצרי-הורה באתר לפי שם או מק"ט — עד 10 תוצאות. הגדרות Green Care
    חלות על ההורה (כולל כל הווריאציות), לכן מחזירים רק מוצרי הורה (לא וריאציות)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    q = (q or "").strip()
    if not creds or len(q) < 2:
        return {"results": []}
    base, k, s = creds
    import requests as _rq
    prods = []
    # קודם ניסיון לפי מק"ט (מחזיר מוצר בודד), אחר-כך חיפוש טקסט חופשי
    try:
        rs = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": q},
                     auth=(k, s), timeout=15)
        if rs.ok and isinstance(rs.json(), list):
            prods = rs.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("greencare lookup sku %s failed: %s", q, e)
    if not prods:
        try:
            rt = _rq.get(base + "/wp-json/wc/v3/products",
                         params={"search": q, "per_page": 30, "status": "publish"},
                         auth=(k, s), timeout=20)
            prods = rt.json() if rt.ok else []
        except Exception as e:  # noqa: BLE001
            logger.warning("greencare lookup search %s failed: %s", q, e)
            prods = []
        # חיפוש WC סורק גם תיאורים ומחזיר רעש (דיסק-און-קי על "iphone 16"...).
        # מסננים: כל מילות החיפוש חייבות להופיע בשם/מק"ט, וממיינים לפי רלוונטיות.
        toks = [t for t in q.lower().split() if t]
        if toks and isinstance(prods, list):
            def _blob(p):
                return ((p.get("name") or "") + " " + (p.get("sku") or "")).lower()
            strict = [p for p in prods if isinstance(p, dict)
                      and all(t in _blob(p) for t in toks)]
            if strict:
                ql = q.lower()
                strict.sort(key=lambda p: (0 if ql in _blob(p) else 1,
                                           len(p.get("name") or "")))
                prods = strict
    out = []
    for p in (prods or []):
        if not isinstance(p, dict):
            continue
        # וריאציה בודדת שנמצאה לפי מק"ט → מטפסים למוצר ההורה
        pid = p.get("parent_id") or p.get("id") if p.get("type") == "variation" else p.get("id")
        img = ((p.get("images") or [{}])[0] or {}).get("src", "")
        out.append({
            "id": pid, "name": p.get("name") or "", "sku": p.get("sku") or "",
            "price": p.get("price") or "", "type": p.get("type") or "",
            "variations_count": len(p.get("variations") or []), "image": img,
        })
        if len(out) >= 10:
            break
    return {"results": out}


@app.get("/api/admin/greencare/product/{wc_id}")
def admin_greencare_product(wc_id: int, x_admin_key: Optional[str] = Header(None),
                            x_device_token: Optional[str] = Header(None)):
    """מידע מוצר + ברירות-מחדל מהנוסחה + דריסה שמורה + המצב האפקטיבי."""
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    if not creds:
        raise HTTPException(503, "wc not configured")
    base, k, s = creds
    import requests as _rq
    try:
        r = _rq.get(base + f"/wp-json/wc/v3/products/{int(wc_id)}", auth=(k, s), timeout=15)
        if not r.ok:
            raise HTTPException(404, "product not found")
        p = r.json()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("greencare product %s lookup failed: %s", wc_id, e)
        raise HTTPException(502, "wc lookup failed")
    price = _gc_price_of(p, base, k, s)
    override = greencare.get_override(wc_id)
    # כללי זמינות ברירת-מחדל (קטגוריה/מתקפל/אייפון/מחיר) — דריסה שמורה גוברת
    cats = [c.get("name", "") for c in (p.get("categories") or [])] + \
           [c.get("slug", "") for c in (p.get("categories") or [])]
    avail = greencare.default_availability(p.get("name") or "", price, cats)
    effective = greencare.compute_effective(price, override, avail)
    img = ((p.get("images") or [{}])[0] or {}).get("src", "")
    return {
        "id": p.get("id"), "name": p.get("name") or "", "sku": p.get("sku") or "",
        "type": p.get("type") or "", "price": price, "image": img,
        "permalink": p.get("permalink") or "",
        "variations_count": len(p.get("variations") or []),
        "defaults": {"gc": greencare.price_gc_default(price),
                     "gcp": greencare.price_gcp_default(price)},
        "default_availability": avail,
        "override": override or None,
        "effective": effective,
    }


class GreenCareSaveIn(BaseModel):
    wc_id: int
    enabled: bool = True
    tier_gc: bool = True
    tier_gcp: bool = True
    price_gc: Optional[float] = None
    price_gcp: Optional[float] = None


@app.post("/api/admin/greencare/save")
def admin_greencare_save(body: GreenCareSaveIn, x_admin_key: Optional[str] = Header(None),
                         x_device_token: Optional[str] = Header(None)):
    """שומר דריסה ב-DB, מחשב מצב אפקטיבי, ודוחף meta למוצר ההורה ב-WooCommerce.
    כשל בדחיפה לאתר → עדיין נשמר מקומית ומוחזר wc_pushed:false + שגיאה."""
    actor = _actor_name(x_admin_key, x_device_token)
    _require_admin_or_device(x_admin_key, x_device_token)
    creds = _wc_creds()
    if not creds:
        raise HTTPException(503, "wc not configured")
    base, k, s = creds
    import requests as _rq
    # מחיר המוצר לחישוב הנוסחה (מהאתר) — נדרש כדי לחשב מחיר אפקטיבי מדויק
    try:
        r = _rq.get(base + f"/wp-json/wc/v3/products/{body.wc_id}", auth=(k, s), timeout=15)
        p = r.json() if r.ok else {}
    except Exception as e:  # noqa: BLE001
        logger.warning("greencare save price lookup failed for %s: %s", body.wc_id, e)
        p = {}
    price = _gc_price_of(p, base, k, s) if p else 0.0
    greencare.set_override(body.wc_id, body.enabled, body.tier_gc, body.tier_gcp,
                           body.price_gc, body.price_gcp, by=actor)
    override = greencare.get_override(body.wc_id)
    effective = greencare.compute_effective(price, override)
    push = greencare.push_to_wc(body.wc_id, effective)
    logger.info("greencare save: id %s enabled=%s gc=%s gcp=%s pushed=%s by %s",
                body.wc_id, body.enabled, body.tier_gc, body.tier_gcp,
                push.get("ok"), actor or "?")
    return JSONResponse({"ok": True, "effective": effective,
                         "wc_pushed": bool(push.get("ok")),
                         "wc_error": push.get("error", "")},
                        headers={"Cache-Control": "no-store"})


# ── ניהול שירות פר-לקוח בתוך הזמנה (Green Care policy + Trade-In) ───────
# בתוך הזמנה ספציפית: פוליסת Green Care שנרכשה, מעקב מימושים ומגבלות, בדיקת
# השתתפות עצמית חיה (מסך / אובדן מוחלט), ורשומת טרייד-אין. הווידג'טים באתר עוד
# לא חיים → מזהים אוטומטית מפריטי/מטא ההזמנה, ומאפשרים גם צירוף ידני.
_GC_ITEM_MARKERS = ("green care", "greencare", "גרין קר", "גרין-קר")
_TI_ITEM_MARKERS = ("trade-in", "trade in", "tradein", "טרייד", "טרייד-אין", "טרייד אין")


def _svc_wc_order(oid: int) -> dict:
    """מושך הזמנה גולמית מ-WooCommerce (line_items + meta) לצורך זיהוי שירותים."""
    creds = _wc_creds()
    if not creds:
        return {}
    base, k, s = creds
    import requests as _rq
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/orders/{int(oid)}", auth=(k, s), timeout=30)
        return r.json() if r.ok else {}
    except Exception as e:  # noqa: BLE001
        logger.warning("order-services wc fetch %s failed: %s", oid, e)
        return {}


def _parse_storage(txt: str) -> str:
    m = re.search(r"(\d+)\s*(GB|TB|ג'יגה|ג׳יגה|גיגה)", str(txt or ""), re.IGNORECASE)
    if not m:
        return ""
    unit = "TB" if m.group(2).upper().startswith("T") else "GB"
    return f"{m.group(1)} {unit}"


# תשובות מחשבון הטרייד-אין באתר → תווית קריאה. מקור המפתחות: QS ב-gm-services.js
# (התוסף שומר מפתחות בלבד; התוויות כאן, כדי שלא יהיו שני נוסחים שמתפצלים).
_TI_COND_LABELS = {
    "power":  ("הדלקה",  {"yes": "נדלק ומחזיק טעינה", "no": "לא נדלק"}),
    "screen": ("מסך",    {"ok": "תקין", "scratch": "שריטות קלות", "crack": "סדוק / שבור"}),
    "body":   ("גוף",    {"ok": "ללא פגמים", "scratch": "שריטות קלות",
                          "dent": "שקעים ומכות", "backglass": "גב סדוק / שבור"}),
    "func":   ("תפקוד",  {"none": "הכל עובד", "fault": "יש תקלה (מצלמה/רמקול/כפתורים)"}),
}
# תשובות שמשמעותן פגם — לסימון ויזואלי, כדי שהעין תתפוס מיד מה לבדוק בקבלה.
_TI_COND_BAD = {"no", "crack", "dent", "backglass", "fault", "scratch"}


def _ti_condition(cond) -> list:
    """סימוני מצב המכשיר כפי שהלקוח בחר, מוכנים לתצוגה.
    מחזיר [] כשאין — הזמנות שקדמו ל-08/08/2026 לא שמרו את זה כלל."""
    if not isinstance(cond, dict):
        return []
    out = []
    for key, (label, opts) in _TI_COND_LABELS.items():
        val = str(cond.get(key) or "").strip()
        # ⚠️ רק ערכים מוכרים. הערך מגיע במקורו מהדפדפן; ה-PHP מסנן ברשימה
        # לבנה, וכאן שכבה שנייה — כך גם מטא ישן/זר לא מגיע למסך.
        if not val or val not in opts:
            continue
        out.append({"key": key, "label": label,
                    "value": val, "text": opts[val],
                    "bad": val in _TI_COND_BAD})
    return out


def _guess_brand(label: str) -> str:
    """ניחוש מותג משם המוצר לפי מפתחות קטלוג היד-שנייה (Apple/Samsung/Google...)."""
    low = str(label or "").lower()
    aliases = {"Apple": ["apple", "iphone", "אייפון", "אפל"],
               "Samsung": ["samsung", "galaxy", "סמסונג", "גלקסי"],
               "Google": ["google", "pixel", "פיקסל", "גוגל"]}
    for brand, keys in aliases.items():
        if any(a in low for a in keys):
            return brand
    return ""


def _detect_order_services(o: dict) -> dict:
    """מזהה מרכיבי Green Care / טרייד-אין מתוך הזמנת WooCommerce גולמית → prefill."""
    meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
    items = o.get("line_items") or []
    billing = o.get("billing") or {}
    cust_name = f"{billing.get('first_name', '')} {billing.get('last_name', '')}".strip()
    cust_phone = billing.get("phone", "") or ""
    purchase_date = o.get("date_paid") or o.get("date_created") or ""

    def _is_svc(nm):
        return any(mk in str(nm).lower() for mk in _GC_ITEM_MARKERS + _TI_ITEM_MARKERS)

    # מוצר עוגן = הפריט הפיזי היקר ביותר שאינו שירות (המכשיר שמבוטח / שנקנה)
    main = None
    for li in items:
        if _is_svc(li.get("name")):
            continue
        try:
            tot = float(li.get("total") or 0)
        except (TypeError, ValueError):
            tot = 0.0
        if main is None or tot > main[0]:
            main = (tot, li)
    main_li = main[1] if main else (items[0] if items else {})
    device_label = (main_li or {}).get("name") or ""
    wc_product_id = (main_li or {}).get("product_id") or 0

    # ── Green Care ──
    gc_item = next((li for li in items
                    if any(mk in str(li.get("name")).lower() for mk in _GC_ITEM_MARKERS)), None)
    gc_meta = any(str(kk).startswith("_gm_greencare_") for kk in meta)
    gc_detected = bool(gc_item or gc_meta)
    gc_plan = (meta.get("_gm_greencare_plan") or "").strip().lower()
    if gc_plan not in ("gc", "gcp"):
        nm = str((gc_item or {}).get("name") or "")
        gc_plan = "gcp" if ("plus" in nm.lower() or "פלוס" in nm) else "gc"
    gc_price = 0.0
    for src in (meta.get("_gm_greencare_price"), (gc_item or {}).get("total")):
        try:
            if src not in (None, ""):
                gc_price = float(src)
                break
        except (TypeError, ValueError):
            continue

    # ── טרייד-אין ──
    ti_item = next((li for li in items
                    if any(mk in str(li.get("name")).lower() for mk in _TI_ITEM_MARKERS)), None)
    ti_meta = any(str(kk).startswith("_gm_tradein_") for kk in meta)
    ti_detected = bool(ti_item or ti_meta)
    # ⚠️ המחשבון באתר שומר את מה שהלקוח בדק וקיבל כהצעה תחת `_gm_tradein_intent`
    # (JSON: device / credit / product_id) — וזה היה **לא נקרא כאן כלל**. התוצאה:
    # `model` נפל לשם המכשיר ה**נרכש**, ה-storage הראה את ה-RAM שלו, וההצעה
    # הוצגה כ-0. כלומר לא רק שהפירוט לא הופיע במסך — הנתון עצמו היה מטעה
    # (הזמנה 50121: S25 Ultra 256GB ב-1,760₪ הוצג כ-vivo X300 ב-0₪; אסי, 06/08).
    ti_intent = {}
    _raw_intent = meta.get("_gm_tradein_intent")
    if _raw_intent:
        try:
            ti_intent = (json_mod.loads(_raw_intent) if isinstance(_raw_intent, str)
                         else dict(_raw_intent or {}))
        except Exception:  # noqa: BLE001
            ti_intent = {}
    ti_device = str(ti_intent.get("device") or "").strip()
    # מקור האמת: מטא מפורש → כוונת המחשבון → שורת פריט טרייד-אין. **לעולם לא**
    # שם המכשיר הנרכש: זה מכשיר אחר לגמרי והצגתו כאן היא הטעיה.
    ti_model = (meta.get("_gm_tradein_model") or ti_device
                or (ti_item.get("name") if ti_item else "") or "")
    ti_brand = meta.get("_gm_tradein_brand") or _guess_brand(ti_model)
    ti_storage = meta.get("_gm_tradein_storage") or _parse_storage(ti_model)
    try:
        ti_est = float(meta.get("_gm_tradein_value") or ti_intent.get("credit") or 0)
    except (TypeError, ValueError):
        ti_est = 0.0

    device_price = float(main[0]) if main else 0.0  # device line total — the
    # base for the total-loss deductible (NOT the Green Care premium).
    return {
        "customer_name": cust_name, "customer_phone": cust_phone,
        "purchase_date": purchase_date,
        "device_label": device_label, "wc_product_id": wc_product_id,
        "device_price": device_price,
        "greencare": {"detected": gc_detected, "plan": gc_plan, "price": gc_price},
        "tradein": {"detected": ti_detected, "brand": ti_brand, "model": ti_model,
                    "storage": ti_storage, "est_value": ti_est,
                    # מה שהלקוח בדק בפועל במחשבון — לתצוגה בכרטיס ההזמנה
                    "quoted_device": ti_device, "quoted_credit": ti_est,
                    "quoted_product_id": ti_intent.get("product_id") or None,
                    "from_calculator": bool(ti_device),
                    # מה שהלקוח סימן במחשבון (מ-08/08/2026 ואילך). בהזמנות
                    # ישנות זה יהיה ריק — הנתון לא נשמר אז ואי אפשר לשחזרו.
                    "quoted_storage": str(ti_intent.get("storage") or "").strip(),
                    "quoted_at": str(ti_intent.get("quoted_at") or "").strip(),
                    "condition": _ti_condition(ti_intent.get("cond"))},
    }


def _policy_view(policy: dict) -> dict:
    """פוליסה + חישוב שימוש + השתתפויות עצמיות עדכניות (מסך/אובדן) לתצוגה."""
    if not policy:
        return {}
    claims = db.gc_claims_list(policy["id"])
    usage = greencare.usage_summary(policy, claims)
    ded = {}
    try:
        ded["screen"] = greencare.screen_deductible(policy.get("device_label") or "",
                                                     pricelist=_repair_prices())
    except Exception as e:  # noqa: BLE001
        logger.warning("screen deductible calc failed: %s", e)
        ded["screen"] = {"matched": "", "repair_price": 0, "deductible": 0, "models": []}
    # אובדן מוחלט — רק ל-gcp; שווי יד-שנייה של המכשיר המבוטח + מדרגת ההשתתפות שנשמרה
    if policy.get("plan") == "gcp":
        lbl = policy.get("device_label") or ""
        val = greencare.tl_valuation(_guess_brand(lbl), lbl, _parse_storage(lbl))
        ded["total_loss"] = {"secondhand_value": val.get("value", 0),
                             "matched": val.get("matched", False),
                             "deductible": policy.get("tl_deductible") or 0}
    return {
        "policy": {**policy,
                   "plan_label": greencare.PLAN_LABELS.get(policy.get("plan"), policy.get("plan")),
                   "plan_subtitle": greencare.PLAN_SUBTITLES.get(policy.get("plan"), ""),
                   "status_now": greencare.policy_status_now(policy)},
        "claims": claims, "usage": usage, "deductibles": ded,
    }


@app.get("/api/admin/order-services/{order_id}")
def admin_order_services(order_id: int, x_admin_key: Optional[str] = Header(None)):
    """מצב השירותים של הזמנה: פוליסת Green Care (+שימוש+השתתפויות), טרייד-אין,
    וזיהוי-אוטומטי מפריטי ההזמנה ל-prefill/צירוף."""
    _require_admin(x_admin_key)
    o = _svc_wc_order(order_id)
    detected = _detect_order_services(o) if o else {}
    policy = db.gc_policy_by_order(order_id)
    tradein = db.tradein_by_order(order_id)
    return JSONResponse({
        "order_id": order_id,
        "greencare": _policy_view(policy),
        "tradein": {"record": tradein or None},
        "detected": detected,
    }, headers={"Cache-Control": "no-store"})


class OSGreenCareCreateIn(BaseModel):
    order_id: int
    plan: str = "gc"
    price_paid: float = 0          # Green Care premium the customer paid
    device_price: float = 0        # device price — base for the TL deductible
    device_label: str = ""
    wc_product_id: Optional[int] = None
    customer_name: str = ""
    customer_phone: str = ""
    purchase_date: str = ""
    tl_deductible: Optional[float] = None


@app.post("/api/admin/order-services/greencare/create")
def admin_os_gc_create(body: OSGreenCareCreateIn, x_admin_key: Optional[str] = Header(None)):
    """יוצר פוליסת Green Care ללקוח בהזמנה. תאריכים נגזרים מהמסלול + תאריך הרכישה."""
    actor = _actor_name(x_admin_key, None)
    _require_admin(x_admin_key)
    plan = body.plan if body.plan in ("gc", "gcp") else "gc"
    start, end = greencare.policy_dates(plan, body.purchase_date or None)
    tl_ded = body.tl_deductible
    if tl_ded is None:
        # Total-loss deductible is ~10% of the DEVICE price (Asi: fixed tiers by
        # device price), NOT the Green Care premium. Resolve the device price
        # AUTHORITATIVELY server-side from the order (don't depend on the client
        # sending it — a cached frontend would omit it and fall back wrongly).
        dev_price = float(body.device_price or 0)
        if dev_price <= 0:
            o = _svc_wc_order(body.order_id)
            det = _detect_order_services(o) if o else {}
            dev_price = float(det.get("device_price") or 0)
        tl_ded = greencare.default_tl_deductible(dev_price or body.price_paid)
    pid = db.gc_policy_create(
        order_id=body.order_id, customer_name=body.customer_name,
        customer_phone=body.customer_phone, wc_product_id=body.wc_product_id,
        device_label=body.device_label, plan=plan, price_paid=body.price_paid,
        tl_deductible=tl_ded, start_date=start, end_date=end, created_by=actor)
    logger.info("order-services: gc policy %s created for order %s plan=%s by %s",
                pid, body.order_id, plan, actor or "?")
    return JSONResponse({"ok": True, **_policy_view(db.gc_policy_get(pid))},
                        headers={"Cache-Control": "no-store"})


class OSClaimIn(BaseModel):
    policy_id: int
    claim_type: str
    note: str = ""
    deductible: Optional[float] = None
    claim_date: str = ""


@app.post("/api/admin/order-services/greencare/claim")
def admin_os_gc_claim(body: OSClaimIn, x_admin_key: Optional[str] = Header(None)):
    """רושם מימוש — עם אכיפת מגבלות התוכנית (שברים 4, מסך פעם, אובדן gcp שנה2)."""
    actor = _actor_name(x_admin_key, None)
    _require_admin(x_admin_key)
    policy = db.gc_policy_get(body.policy_id)
    if not policy:
        raise HTTPException(404, "פוליסה לא נמצאה")
    claims = db.gc_claims_list(body.policy_id)
    ok, err = greencare.validate_claim(policy, claims, body.claim_type)
    if not ok:
        return JSONResponse({"ok": False, "error": err}, status_code=400,
                            headers={"Cache-Control": "no-store"})
    ded = float(body.deductible or 0)
    db.gc_claim_add(body.policy_id, body.claim_type, body.claim_date or db.now_iso(),
                    body.note, ded, created_by=actor)
    logger.info("order-services: claim %s on policy %s ded=%s by %s",
                body.claim_type, body.policy_id, ded, actor or "?")
    return JSONResponse({"ok": True, **_policy_view(db.gc_policy_get(body.policy_id))},
                        headers={"Cache-Control": "no-store"})


class OSStatusIn(BaseModel):
    policy_id: int
    status: str   # 'cancelled' / 'active'


@app.post("/api/admin/order-services/greencare/status")
def admin_os_gc_status(body: OSStatusIn, x_admin_key: Optional[str] = Header(None)):
    """ביטול / הפעלה מחדש של פוליסה."""
    _require_admin(x_admin_key)
    if body.status not in ("cancelled", "active"):
        raise HTTPException(400, "סטטוס לא חוקי")
    if not db.gc_policy_get(body.policy_id):
        raise HTTPException(404, "פוליסה לא נמצאה")
    db.gc_policy_set_status(body.policy_id, body.status)
    return JSONResponse({"ok": True, **_policy_view(db.gc_policy_get(body.policy_id))},
                        headers={"Cache-Control": "no-store"})


# ── Green Care בסניף: סריקת סריאל → זיהוי מוצר → תמחור → יצירת פוליסה ─────
# הנציג סורק את הסריאל של המכשיר הנמכר, המערכת מזהה את המוצר (serial_index),
# מושכת את התמחור האפקטיבי המנוהל בעמוד ה-Green Care הניהולי (נוסחה + דריסות
# על מוצר-ההורה באתר), ויוצרת פוליסה על הסריאל. הגבייה נסגרת בקופה — הנציג
# מוסיף את פריט הפוליסה במחיר שהמערכת מציגה.
# פריטי הפוליסה בקופה (אסי יצר 11/07/2026, קטגוריית "ביטוחים GreenCare"):
_GC_POS_ITEMS = {
    "gc":  {"id": "520534", "name": "פוליסה - Green Care בסיסי"},
    "gcp": {"id": "520535", "name": "פוליסה - + Green Care מורחב"},
}
def _gc_wc_by_id(base, k, s, wc_id) -> dict:
    import requests as _rq
    try:
        r = _rq.get(base + f"/wp-json/wc/v3/products/{int(wc_id)}", auth=(k, s), timeout=15)
        return r.json() if r.ok else {}
    except Exception as e:  # noqa: BLE001
        logger.warning("branch gc wc product %s failed: %s", wc_id, e)
        return {}


def _gc_wc_guess(base, k, s, name: str) -> tuple:
    """ניחוש מוצר-הורה באתר לפי שם מוצר קופה — התאמה מדורגת לפי טוקנים.
    שמות הקופה כוללים לרוב נפח/צבע שאין בכותרת ההורה, לכן מנסים חיפוש מלא
    ואז מצטמצמים. מחזיר (best או None, suggestions עד 3 לבחירת הנציג)."""
    import requests as _rq
    toks = [t for t in str(name or "").lower().replace("-", " ").split() if len(t) > 1]
    if not toks:
        return None, []

    def _search(q):
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products",
                        params={"search": q, "per_page": 20, "status": "publish"},
                        auth=(k, s), timeout=20)
            out = r.json() if r.ok else []
            return out if isinstance(out, list) else []
        except Exception as e:  # noqa: BLE001
            logger.warning("branch gc wc search '%s' failed: %s", q, e)
            return []

    prods = _search(" ".join(toks))
    if not prods and len(toks) > 3:
        prods = _search(" ".join(toks[:3]))
    if not prods and len(toks) > 2:
        prods = _search(" ".join(toks[:2]))
    scored = []
    for p in prods:
        if not isinstance(p, dict) or p.get("type") == "variation":
            continue
        blob = ((p.get("name") or "") + " " + (p.get("sku") or "")).lower()
        score = sum(1 for t in toks if t in blob) / len(toks)
        scored.append((score, p))
    scored.sort(key=lambda x: (-x[0], len(x[1].get("name") or "")))
    sugg = [{"id": p.get("id"), "name": p.get("name") or "", "price": p.get("price") or ""}
            for _, p in scored[:3]]
    best = scored[0][1] if scored and scored[0][0] >= 0.6 else None
    return best, sugg


@app.get("/api/branch/greencare/lookup")
def branch_gc_lookup(code: str = "", pos_id: str = "", wc_id: int = 0, price: float = 0,
                     x_admin_key: Optional[str] = Header(None),
                     x_device_token: Optional[str] = Header(None)):
    """ווידג'ט Green Care בסניף: סריאל/IMEI → מוצר (קופה+אתר) + תמחור פוליסות
    אפקטיבי + פוליסות קיימות על הסריאל. pos_id — חיפוש לפי מס' פריט בקופה
    (לקוח מתעניין, אין עדיין סריאל ביד); wc_id — בחירת נציג מתוך ההצעות;
    price — מחיר מכשיר ידני כשאין התאמת אתר."""
    _require_admin_or_device(x_admin_key, x_device_token)
    code = (code or "").strip()
    pos_id = (pos_id or "").strip()
    serial, row, nop, policies = "", None, {}, []
    if pos_id:
        # מצב מס' פריט: מזהים ישירות מהקופה, בלי סריאל ובלי בדיקת פוליסות
        try:
            import poller
            nop = poller.client().get_product(pos_id) or {}
        except Exception as e:  # noqa: BLE001
            logger.warning("branch gc neworder product %s failed: %s", pos_id, e)
        if not nop.get("id"):
            return JSONResponse({"found": False, "serial": "", "policies": []},
                                headers={"Cache-Control": "no-store"})
        pos_name = str(nop.get("name") or "")
        # הנציג הקליד את מס' פריט-הפוליסה עצמו במקום מכשיר — הכוונה ידידותית
        if pos_id in (i["id"] for i in _GC_POS_ITEMS.values()):
            return JSONResponse({"found": False, "serial": "", "policies": [],
                                 "is_policy_item": True},
                                headers={"Cache-Control": "no-store"})
    else:
        if len(code) < 4:
            raise HTTPException(400, "קוד קצר מדי")
        serial = code
        row = db.serial_product(code)
        policies = [_policy_view(p) for p in db.gc_policy_by_serial(code)]
        if not row and not policies:
            return JSONResponse({"found": False, "serial": code, "policies": []},
                                headers={"Cache-Control": "no-store"})
        pos_name = (row or {}).get("product_name") or ""
        pos_id = (row or {}).get("product_id")
    creds = _wc_creds()
    wcp, sugg = None, []
    if creds:
        base, k, s = creds
        if wc_id:
            wcp = _gc_wc_by_id(base, k, s, wc_id) or None
        elif pos_id:
            # קודם קישור מק"ט (ברקוד קופה = SKU אתר), אחר-כך ניחוש לפי שם
            if not nop:
                try:
                    import poller
                    nop = poller.client().get_product(pos_id) or {}
                except Exception as e:  # noqa: BLE001
                    logger.warning("branch gc neworder product %s failed: %s", pos_id, e)
            bc = str(nop.get("barcode") or "").strip()
            if bc:
                import requests as _rq
                try:
                    rs = _rq.get(base + "/wp-json/wc/v3/products", params={"sku": bc},
                                 auth=(k, s), timeout=15)
                    hits = rs.json() if rs.ok else []
                    if isinstance(hits, list) and hits:
                        h = hits[0]
                        hid = h.get("parent_id") if (h.get("type") == "variation"
                                                     and h.get("parent_id")) else h.get("id")
                        wcp = _gc_wc_by_id(base, k, s, hid) or None
                except Exception as e:  # noqa: BLE001
                    logger.warning("branch gc sku match %s failed: %s", bc, e)
            if not wcp and pos_name:
                wcp, sugg = _gc_wc_guess(base, k, s, pos_name)
    label = (wcp or {}).get("name") or pos_name
    device_price = float(price or 0)
    price_source = "manual" if device_price > 0 else ""
    if device_price <= 0 and wcp and creds:
        device_price = _gc_price_of(wcp, *creds)
        price_source = "wc" if device_price > 0 else ""
    if device_price <= 0:
        try:
            device_price = float(nop.get("price") or 0)
            price_source = "pos" if device_price > 0 else ""
        except (TypeError, ValueError):
            pass
    pricing = None
    if device_price > 0:
        if wcp:
            cats = [c.get("name", "") for c in (wcp.get("categories") or [])] + \
                   [c.get("slug", "") for c in (wcp.get("categories") or [])]
        else:
            cats = ["סמארטפון"]  # מכירת מכשיר בסניף — קטגוריית מכשירים
        avail = greencare.default_availability(label, device_price, cats)
        override = greencare.get_override(wcp.get("id")) if wcp else {}
        eff = greencare.compute_effective(device_price, override, avail)
        pricing = {**eff, "device_price": device_price, "price_source": price_source,
                   "reasons": avail.get("reasons") or []}
    extras = {"tl_deductible": greencare.default_tl_deductible(device_price)
              if device_price > 0 else 0}
    try:
        extras["screen"] = greencare.screen_deductible(label, pricelist=_repair_prices())
    except Exception as e:  # noqa: BLE001
        logger.warning("branch gc screen deductible failed: %s", e)
        extras["screen"] = {}
    return JSONResponse({
        "found": True, "serial": serial,
        "product": ({"pos_id": pos_id, "name": pos_name} if pos_name else None),
        "wc": ({"id": wcp.get("id"), "name": wcp.get("name") or "",
                "sku": wcp.get("sku") or "",
                "image": ((wcp.get("images") or [{}])[0] or {}).get("src", "")} if wcp else None),
        "suggestions": sugg, "pricing": pricing, "extras": extras, "policies": policies,
    }, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/greencare/policies")
def admin_gc_policies(q: str = "", x_admin_key: Optional[str] = Header(None)):
    """אזור ניהול הפוליסות: כל הפוליסות במקום אחד — גם מהאתר (order_id) וגם
    מהסניפים (serial). q — סינון חופשי על סריאל/לקוח/טלפון/מכשיר/מס' הזמנה."""
    _require_admin(x_admin_key)
    rows = db.gc_policies_list(limit=500)
    ql = (q or "").strip().lower()
    if ql:
        def _hit(p):
            blob = " ".join(str(p.get(f) or "") for f in
                            ("serial", "customer_name", "customer_phone",
                             "device_label", "order_id", "id", "created_by")).lower()
            return ql in blob
        rows = [p for p in rows if _hit(p)]
    claims_map = db.gc_claims_for_policies([p["id"] for p in rows])
    items = []
    for p in rows:
        claims = claims_map.get(int(p["id"]), [])
        items.append({
            **p,
            "plan_label": greencare.PLAN_LABELS.get(p.get("plan"), p.get("plan")),
            "status_now": greencare.policy_status_now(p),
            "source": "site" if p.get("order_id") else "branch",
            "usage": greencare.usage_summary(p, claims),
            "claims_count": len(claims),
        })
    counts = {"total": len(items),
              "active": sum(1 for i in items if i["status_now"] == "active"),
              "site": sum(1 for i in items if i["source"] == "site"),
              "branch": sum(1 for i in items if i["source"] == "branch")}
    return JSONResponse({"items": items, "counts": counts},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/admin/greencare/policy/{policy_id}")
def admin_gc_policy_detail(policy_id: int, x_admin_key: Optional[str] = Header(None)):
    """פרטי פוליסה מלאים לתצוגת אזור הניהול: לקוח, תאריך רכישה, חשבונית,
    יוצר, מימושים והשתתפויות עדכניות."""
    _require_admin(x_admin_key)
    p = db.gc_policy_get(policy_id)
    if not p:
        raise HTTPException(404, "פוליסה לא נמצאה")
    v = _policy_view(p)
    v["policy"]["purchase_date"] = greencare.purchase_date_of(p)
    v["policy"]["source"] = "site" if p.get("order_id") else "branch"
    return JSONResponse(v, headers={"Cache-Control": "no-store"})


class GCPolicyInvoiceIn(BaseModel):
    policy_id: int
    invoice_ref: str = ""


@app.post("/api/admin/greencare/policy/invoice")
def admin_gc_policy_invoice(body: GCPolicyInvoiceIn,
                            x_admin_key: Optional[str] = Header(None)):
    """שמירת/עדכון מס' חשבונית (קופה או אתר) על פוליסה."""
    actor = _actor_name(x_admin_key, None)
    _require_admin(x_admin_key)
    if not db.gc_policy_get(body.policy_id):
        raise HTTPException(404, "פוליסה לא נמצאה")
    db.gc_policy_set_invoice(body.policy_id, body.invoice_ref)
    logger.info("greencare: invoice_ref '%s' set on policy %s by %s",
                (body.invoice_ref or "").strip(), body.policy_id, actor or "?")
    return JSONResponse({"ok": True, **_policy_view(db.gc_policy_get(body.policy_id))},
                        headers={"Cache-Control": "no-store"})


class GCPolicySerialIn(BaseModel):
    policy_id: int
    serial: str = ""
    force: bool = False


def _imei_luhn_ok(d: str) -> bool:
    tot = 0
    for i, ch in enumerate(reversed(d)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        tot += n
    return tot % 10 == 0


@app.post("/api/admin/greencare/policy/serial")
def admin_gc_policy_serial(body: GCPolicySerialIn,
                           x_admin_key: Optional[str] = Header(None)):
    """שמירת IMEI/סידורי על פוליסה (פוליסת אתר נוצרת בלי סידורי — מוזן אחרי ליקוט).
    מאפשר זיהוי הפוליסה בסריקה בסניף (gc_policy_by_serial). בלם כפילות: סידורי שכבר
    רשום על פוליסה פעילה אחרת → 409 (אלא אם force)."""
    actor = _actor_name(x_admin_key, None)
    _require_admin(x_admin_key)
    pol = db.gc_policy_get(body.policy_id)
    if not pol:
        raise HTTPException(404, "פוליסה לא נמצאה")
    raw = (body.serial or "").strip()
    ser = re.sub(r"[\s\-/]", "", raw).upper()
    warn = ""
    if ser:
        if not re.fullmatch(r"[0-9A-Z]{6,20}", ser):
            raise HTTPException(400, "IMEI/סידורי לא תקין — ספרות/אותיות בלבד, 6–20 תווים")
        if ser.isdigit() and len(ser) == 15 and not _imei_luhn_ok(ser):
            warn = "ספרת הביקורת של ה-IMEI לא תקינה — כדאי לבדוק שאין טעות הקלדה"
        if not body.force:
            dup = [x for x in db.gc_policy_by_serial(ser)
                   if int(x.get("id") or 0) != int(pol["id"]) and (x.get("status") or "") != "cancelled"]
            if dup:
                d = dup[0]
                where = f"הזמנה {d.get('order_id')}" if d.get("order_id") else "סניף"
                raise HTTPException(409, f"ה-IMEI כבר רשום על פוליסה פעילה אחרת (#{d.get('id')} · {where})")
    db.gc_policy_set_serial(body.policy_id, ser)
    logger.info("greencare: serial '%s' set on policy %s by %s", ser, body.policy_id, actor or "?")
    return JSONResponse({"ok": True, "serial": ser, "warning": warn,
                         **_policy_view(db.gc_policy_get(body.policy_id))},
                        headers={"Cache-Control": "no-store"})


class GCPolicyDeleteIn(BaseModel):
    policy_id: int


@app.post("/api/admin/greencare/policy/delete")
def admin_gc_policy_delete(body: GCPolicyDeleteIn,
                           x_admin_key: Optional[str] = Header(None)):
    """מחיקה לצמיתות — רק לפוליסה מבוטלת (ביטול קודם = בלם בטיחות)."""
    actor = _actor_name(x_admin_key, None)
    _require_admin(x_admin_key)
    p = db.gc_policy_get(body.policy_id)
    if not p:
        raise HTTPException(404, "פוליסה לא נמצאה")
    if p.get("status") != "cancelled":
        raise HTTPException(400, "מחיקה אפשרית רק לפוליסה מבוטלת — בטל אותה קודם")
    db.gc_policy_delete(body.policy_id)
    logger.info("greencare: policy %s DELETED (was cancelled, serial=%s order=%s) by %s",
                body.policy_id, p.get("serial") or "-", p.get("order_id") or "-", actor or "?")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


class BranchGCCreateIn(BaseModel):
    serial: str
    plan: str = "gcp"
    device_label: str = ""
    wc_product_id: Optional[int] = None
    price_paid: float = 0
    device_price: float = 0
    customer_name: str = ""
    customer_phone: str = ""


@app.post("/api/branch/greencare/policy/create")
def branch_gc_create(body: BranchGCCreateIn,
                     x_admin_key: Optional[str] = Header(None),
                     x_device_token: Optional[str] = Header(None)):
    """יצירת פוליסה בסניף על מספר סידורי (בלי הזמנת אתר). המחיר שנשמר הוא
    מה שהנציג גובה בקופה בפריט greencare / greencare plus."""
    actor = _actor_name(x_admin_key, x_device_token)
    _require_admin_or_device(x_admin_key, x_device_token)
    serial = (body.serial or "").strip()
    if len(serial) < 4:
        raise HTTPException(400, "מספר סידורי חסר")
    plan = body.plan if body.plan in ("gc", "gcp") else "gcp"
    if float(body.price_paid or 0) <= 0:
        raise HTTPException(400, "מחיר פוליסה חסר")
    live = [p for p in db.gc_policy_by_serial(serial)
            if p.get("status") == "active"
            and greencare.policy_status_now(p) in ("active", "pending")]
    if live:
        return JSONResponse({"ok": False,
                             "error": f"כבר קיימת פוליסה בתוקף (#{live[0]['id']}) על הסריאל הזה",
                             **_policy_view(live[0])}, status_code=409,
                            headers={"Cache-Control": "no-store"})
    start, end = greencare.policy_dates(plan, None)  # רכישה = היום (מכירה בסניף)
    tl_ded = greencare.default_tl_deductible(
        float(body.device_price or 0) or float(body.price_paid or 0))
    pid = db.gc_policy_create(
        order_id=None, customer_name=body.customer_name,
        customer_phone=body.customer_phone, wc_product_id=body.wc_product_id,
        device_label=body.device_label, plan=plan, price_paid=body.price_paid,
        tl_deductible=tl_ded, start_date=start, end_date=end,
        created_by=actor, serial=serial)
    logger.info("branch greencare: policy %s created on serial %s plan=%s by %s",
                pid, serial, plan, actor or "?")
    item = _GC_POS_ITEMS.get(plan) or {}
    return JSONResponse({"ok": True,
                         "pos_item": item.get("name") or plan,
                         "pos_item_id": item.get("id") or "",
                         **_policy_view(db.gc_policy_get(pid))},
                        headers={"Cache-Control": "no-store"})


class OSTradeinCreateIn(BaseModel):
    order_id: int
    brand: str = ""
    model: str = ""
    storage: str = ""
    est_value: float = 0
    notes: str = ""


@app.post("/api/admin/order-services/tradein/create")
def admin_os_tradein_create(body: OSTradeinCreateIn, x_admin_key: Optional[str] = Header(None)):
    """יוצר רשומת טרייד-אין (סטטוס התחלתי: ממתין לאיסוף)."""
    actor = _actor_name(x_admin_key, None)
    _require_admin(x_admin_key)
    rid = db.tradein_create(order_id=body.order_id, brand=body.brand, model=body.model,
                            storage=body.storage, est_value=body.est_value,
                            notes=body.notes, created_by=actor)
    logger.info("order-services: tradein %s created for order %s by %s",
                rid, body.order_id, actor or "?")
    return JSONResponse({"ok": True, "record": db.tradein_get(rid)},
                        headers={"Cache-Control": "no-store"})


class OSTradeinStatusIn(BaseModel):
    record_id: int
    status: str
    final_value: Optional[float] = None
    note: str = ""


_TRADEIN_STATUSES = ("pending_pickup", "received", "inspected", "credited", "returned")


@app.post("/api/admin/order-services/tradein/status")
def admin_os_tradein_status(body: OSTradeinStatusIn, x_admin_key: Optional[str] = Header(None)):
    """מקדם סטטוס טרייד-אין: ממתין לאיסוף → התקבל → נבדק → זוכה / הוחזר ללקוח."""
    _require_admin(x_admin_key)
    if body.status not in _TRADEIN_STATUSES:
        raise HTTPException(400, "סטטוס טרייד-אין לא חוקי")
    if not db.tradein_get(body.record_id):
        raise HTTPException(404, "רשומת טרייד-אין לא נמצאה")
    rec = db.tradein_set_status(body.record_id, body.status,
                                final_value=body.final_value, note=body.note or None)
    return JSONResponse({"ok": True, "record": rec}, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/order-services/deductible")
def admin_os_deductible(model: str = "", brand: str = "", storage: str = "",
                        policy_id: Optional[int] = None,
                        x_admin_key: Optional[str] = Header(None)):
    """חישוב חי של השתתפות עצמית: מסך (50% ממחיר תיקון עדכני) + אובדן מוחלט
    (שווי יד-שנייה + מדרגת ההשתתפות שנשמרה בפוליסה, ל-gcp בלבד)."""
    _require_admin(x_admin_key)
    out = {"screen": greencare.screen_deductible(model or "", pricelist=_repair_prices())}
    policy = db.gc_policy_get(policy_id) if policy_id else {}
    if policy.get("plan") == "gcp" or (not policy and brand):
        val = greencare.tl_valuation(brand or _guess_brand(model), model, storage)
        out["total_loss"] = {"secondhand_value": val.get("value", 0),
                             "matched": val.get("matched", False),
                             "deductible": (policy.get("tl_deductible") or 0) if policy else 0,
                             "brands": val.get("brands", []),
                             "models": val.get("models", []),
                             "storages": val.get("storages", [])}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/tradein/catalog")
def admin_tradein_catalog(x_admin_key: Optional[str] = Header(None),
                          x_device_token: Optional[str] = Header(None)):
    """קטלוג היד-שנייה המלא (KSP, מסונכרן שבועית) — לבורר הדגמים במחשבון
    הטרייד-אין שבדיאלוג ההזמנה. מבנה: {brand:{model:{storage:[A,B,C,D]}}}."""
    _require_admin_or_device(x_admin_key, x_device_token)
    return JSONResponse({"catalog": greencare._load_secondhand()},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/admin/tradein/battery-price")
def admin_tradein_battery_price(model: str = "",
                                x_admin_key: Optional[str] = Header(None),
                                x_device_token: Optional[str] = Header(None)):
    """מחיר החלפת סוללה לדגם מתוך מחירון התיקונים (החי, cache 30 דק') —
    לניכוי בריאות-סוללה במחשבון הטרייד-אין הפנימי (Apple בלבד בצד ה-UI)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    data = _repair_prices()
    devices = data.get("devices") or {}
    key, display = greencare._best_repair_match(model, devices)
    if not key:
        return {"found": False, "reason": "model"}
    price = greencare._battery_price_from_repairs(devices[key].get("repairs") or {})
    if not price:
        return {"found": False, "reason": "battery", "matched": display}
    return {"found": True, "price": price, "matched": display}


# ── מתגי שירות גלובליים (טרייד-אין / Green Care) ──
# מקור-האמת ל-on/off של הווידג'טים באתר החי. ברירת מחדל: כבוי (בטוח —
# התוסף עולה כבוי ומדליקים כאן ידנית). האתר קורא את /api/public/service-flags.
def _service_flag(key: str) -> bool:
    return str(db.setting_get(key, "0")) == "1"


@app.get("/api/public/tradein/catalog")
def public_tradein_catalog():
    """מחירון הטרייד-אין — ציבורי, נקרא ע"י תוסף greenmobile-core בצד השרת.

    ⚠️ 22/09/2026 — למה זה קיים: המחשבון באתר טען קובץ סטטי שנארז בתוך התוסף
    (assets/tradein-catalog.json). הסריקה השבועית של KSP כתבה לקבצים אחרים
    לגמרי, ולכן האתר הגיש מחירים מ-9 ביולי בזמן שהסריקה רצה כל שבוע לריק —
    והפער הצטבר ל-189 מחירים שבהם הצענו מעל KSP (7,593₪).
    השורש היה ארכיטקטורה עם שלב ידני: עדכון מחיר דרש התקנת תוסף מחדש.

    עכשיו: הסריקה → commit ל-repo של transfers → פריסה ל-Render → כאן.
    אפס שלבים ידניים. מבנה: {brand:{model:{storage:[A,B,C,D]}}}
    A=כמו חדש · B=תקין · C=סדוק · D=תקול
    """
    cat = greencare._load_secondhand()
    return JSONResponse(
        {"catalog": cat,
         "brands": {b: len(m) for b, m in cat.items() if isinstance(m, dict)}},
        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/public/service-flags")
def public_service_flags():
    """דגלי הפעלת שירותים — ציבורי, נקרא ע"י תוסף greenmobile-core באתר
    (עם cache של 5 דק'). כיבוי כאן = הסתרת הווידג'טים באתר."""
    return JSONResponse(
        {"tradein": _service_flag("svc_tradein_live"),
         "greencare": _service_flag("svc_greencare_live")},
        headers={"Cache-Control": "public, max-age=60"})


@app.get("/api/admin/service-flags")
def admin_service_flags(x_admin_key: Optional[str] = Header(None),
                        x_device_token: Optional[str] = Header(None)):
    _require_admin_or_device(x_admin_key, x_device_token)
    return JSONResponse(
        {"tradein": _service_flag("svc_tradein_live"),
         "greencare": _service_flag("svc_greencare_live"),
         "tradein_at": db.setting_get("svc_tradein_live_at"),
         "greencare_at": db.setting_get("svc_greencare_live_at")},
        headers={"Cache-Control": "no-store"})


class ServiceFlagIn(BaseModel):
    service: str          # 'tradein' | 'greencare'
    enabled: bool


@app.post("/api/admin/service-flags")
def admin_service_flags_set(body: ServiceFlagIn,
                            x_admin_key: Optional[str] = Header(None),
                            x_device_token: Optional[str] = Header(None)):
    """הדלקה/כיבוי גלובלי של שירות. שומר את ההגדרות פר-מוצר — רק מכבה/מדליק
    את התצוגה באתר. (כיבוי לא מוחק דריסות/פוליסות.)"""
    actor = _actor_name(x_admin_key, x_device_token)
    _require_admin_or_device(x_admin_key, x_device_token)
    if body.service not in ("tradein", "greencare"):
        raise HTTPException(400, "unknown service")
    key = f"svc_{body.service}_live"
    db.setting_set(key, "1" if body.enabled else "0", actor)
    db.setting_set(key + "_at", db.now_iso(), actor)   # ⚠️ היה now_iso() לא מוגדר → 500
    logger.info("service-flag %s -> %s by %s", body.service, body.enabled, actor)
    return {"ok": True, "service": body.service, "enabled": body.enabled}


# ── אבטחת מכשירים (device allowlist) ───────────────────────────────
# כל דפדפן מזדהה ב-X-Device-Token. מכשיר חדש = ממתין לאישור אסי בטלגרם
# (כפתורי אשר/דחה כקישורים חתומים). מכשיר קיים עם סניף שמור = אישור אוטומטי.
# אכיפה ב-middleware על endpoints של נתוני סניפים; מופעלת עם DEVICE_ENFORCE=1.
import hashlib
import hmac as _hmac

DEVICE_ENFORCE = os.getenv("DEVICE_ENFORCE", "").strip() in ("1", "true", "yes")
TG_BOT = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_ADMIN_CHAT = os.getenv("TELEGRAM_ADMIN_CHAT", "448181407").strip()
_GATED = ("/api/transfers", "/api/scan", "/api/broadcast", "/api/stats")


def _sig(token: str, action: str) -> str:
    secret = os.getenv("SENTINEL_KEY", "") or cfg.ADMIN_PASSWORD or "gm"
    return _hmac.new(secret.encode(), f"{token}:{action}".encode(), hashlib.sha256).hexdigest()[:24]


def _tg_admin(text: str, buttons=None):
    if not TG_BOT or not TG_ADMIN_CHAT:
        logger.warning("telegram not configured — skipping device alert")
        return
    payload = {"chat_id": TG_ADMIN_CHAT, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [buttons]}
    try:
        import requests as _rq
        _rq.post(f"https://api.telegram.org/bot{TG_BOT}/sendMessage", json=payload, timeout=15)
    except Exception as e:  # noqa: BLE001
        logger.warning("telegram send failed: %s", e)


# ── 🔔 בוט המשמרות (@Greenm_alert_bot) — רישום עובדים + DM על שידור העברה ──
SHIFT_BOT = os.getenv("SHIFT_BOT_TOKEN", "").strip()
# שמות העובדים (מהסידור) — מוצגים ככפתורים ברישום להתאמה מדויקת לסידור. ניתן לעדכן ב-env.
_SHIFT_NAMES = [n.strip() for n in os.getenv("SHIFT_EMPLOYEE_NAMES",
                "יעקב א,יעקב ע,אירה,רוני,קטיה,שחר,יוסי,אורי,שלמה,שמואל").split(",") if n.strip()]


def _shift_send(chat_id, text, reply_markup=None):
    if not (SHIFT_BOT and chat_id):
        return
    # 🔒 חסימת אבטחה: telegram_id ברשימה החסומה (חשבון שנפרץ) — לא שולחים כלום
    try:
        if str(chat_id).strip() in db.tg_blocklist():
            logger.warning("shift-bot send BLOCKED to %s (tg_blocklist)", chat_id)
            return
    except Exception:  # noqa: BLE001
        pass
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        import requests as _rq
        _rq.post(f"https://api.telegram.org/bot{SHIFT_BOT}/sendMessage", json=payload, timeout=15)
    except Exception as e:  # noqa: BLE001
        logger.warning("shift bot send failed: %s", e)


class TgBlock(BaseModel):
    name: str = ""          # שם עובד כפי שרשום ב-shift_employees (למשל "אירה")
    telegram_id: str = ""   # או חסימה ישירה לפי id


@app.post("/api/admin/tg/block")
def admin_tg_block(body: TgBlock, x_admin_key: Optional[str] = Header(None)):
    """🔒 חסימת חשבון טלגרם (עובד שנפרץ): מוסיף ל-tg_blocklist + מוחק את הרישום —
    שום DM לא יישלח אליו והוא לא יוכל להירשם מחדש דרך הבוט."""
    _require_admin(x_admin_key)
    ids = set()
    if body.telegram_id.strip():
        ids.add(body.telegram_id.strip())
    if body.name.strip():
        for e in db.shift_employees_all():
            if (e.get("name") or "").strip() == body.name.strip() and e.get("telegram_id"):
                ids.add(str(e["telegram_id"]))
    if not ids:
        raise HTTPException(404, "לא נמצא עובד/telegram_id לחסימה")
    removed = 0
    for tid in ids:
        db.tg_block_add(tid)
        removed += db.shift_employee_delete(telegram_id=tid)
    logger.warning("tg block applied: ids=%s removed_regs=%d (name=%r)", ids, removed, body.name)
    return {"ok": True, "blocked_ids": sorted(ids), "registrations_removed": removed,
            "blocklist": sorted(db.tg_blocklist())}


@app.get("/api/admin/tg/block")
def admin_tg_block_list(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"blocklist": sorted(db.tg_blocklist()),
            "registered": db.shift_employees_all()}


@app.post("/api/shift-bot/webhook")
async def shift_bot_webhook(request: Request):
    """webhook של בוט המשמרות: /start → כפתורי שמות; בחירת שם → רישום ה-telegram_id."""
    try:
        upd = await request.json()
    except Exception:  # noqa: BLE001
        return {"ok": True}
    def _shift_register(name, tg, chat_id):
        name = (name or "").strip()[:60]
        # 🔒 telegram_id חסום (חשבון שנפרץ) לא יכול להירשם מחדש ולחדש קבלת מידע
        try:
            if str(tg).strip() in db.tg_blocklist():
                logger.warning("shift register BLOCKED for %s (%s) — tg_blocklist", name, tg)
                # ויסות התראה: החשבון הפרוץ מנסה שוב ושוב → מתריעים לאסי לכל היותר
                # פעם ב-6 שעות פר-id, שלא נציף אותו (הוא ביקש שיפסיק — 16/07).
                try:
                    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                    k = f"tgblock_alert:{str(tg).strip()}"
                    last = db.sales_state_get(k)
                    fire = True
                    if last:
                        fire = (_dt.now(_tz.utc) - _dt.fromisoformat(last)) > _td(hours=6)
                    if fire:
                        _tg_admin(f"🔒 חשבון חסום מנסה להירשם לבוט: {name} ({tg}) — נדחה "
                                  "(המערכת חוסמת; לא נדרשת פעולה). מושתק ל-6 שעות.")
                        db.sales_state_set(k, _dt.now(_tz.utc).isoformat())
                except Exception:  # noqa: BLE001
                    pass
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            db.shift_employee_register(name, tg)
        except Exception as e:  # noqa: BLE001
            logger.warning("shift register failed: %s", e)
        _shift_send(chat_id, f"✅ נרשמת בהצלחה, <b>{name}</b>!\nמעכשיו תקבל/י כאן התראה "
                             "אישית ברגע שתשודר בקשת העברה לסניף שבו את/ה במשמרת 🔔")
        try:
            _tg_admin(f"🔔 עובד נרשם להתראות משמרות: {name}")
        except Exception:  # noqa: BLE001
            pass

    msg = upd.get("message") or {}
    text = str(msg.get("text") or "")
    chat_id = (msg.get("chat") or {}).get("id")
    from_id = (msg.get("from") or {}).get("id")
    # לכידת chat_id של קבוצת ההתראות — כשהבוט מתווסף לקבוצה או מקבל בה אות
    cm = upd.get("my_chat_member") or {}
    gchat = (msg.get("chat") or cm.get("chat") or {})
    if gchat.get("type") in ("group", "supergroup"):
        gid = gchat.get("id")
        if gid and str(db.sales_state_get("shift_group_chat") or "") != str(gid):
            db.sales_state_set("shift_group_chat", str(gid))
            try:
                _tg_admin(f"✅ קבוצת ההתראות חוברה: <b>{gchat.get('title') or ''}</b> "
                          f"(id {gid}). הכפתור 'שגר לקבוצה' פעיל כעת.")
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}
    if text.startswith("/start"):
        kb = {"inline_keyboard": [[{"text": n, "callback_data": f"reg:{n}"}] for n in _SHIFT_NAMES]
              + [[{"text": "🔍 השם שלי לא ברשימה", "callback_data": "reg_other"}]]}
        _shift_send(chat_id, "👋 ברוכים הבאים למערכת ההתראות של גרין מובייל.\n"
                             "בחר/י את השם שלך כדי לקבל התראת העברה אישית כשאת/ה במשמרת:", kb)
        return {"ok": True}
    # הקלדת שם חופשי אחרי "לא ברשימה"
    if text and from_id and db.sales_state_get(f"shift_await:{from_id}"):
        db.sales_state_set(f"shift_await:{from_id}", "")
        _shift_register(text, from_id, chat_id)
        return {"ok": True}
    cb = upd.get("callback_query")
    if cb:
        data = str(cb.get("data") or "")
        tg = (cb.get("from") or {}).get("id")
        cb_chat = (cb.get("message") or {}).get("chat", {}).get("id")
        try:
            import requests as _rq
            _rq.post(f"https://api.telegram.org/bot{SHIFT_BOT}/answerCallbackQuery",
                     json={"callback_query_id": cb.get("id")}, timeout=10)
        except Exception:  # noqa: BLE001
            pass
        if data == "reg_other":
            db.sales_state_set(f"shift_await:{tg}", "1")
            _shift_send(cb_chat, "כתוב/י כאן את שמך המלא (כמו שמופיע בסידור) ואני ארשום אותך:")
        elif data.startswith("reg:"):
            _shift_register(data[4:], tg, cb_chat)
    return {"ok": True}


def _ua_human(ua: str) -> str:
    ua = ua or ""
    os_n = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else
            "Android" if "Android" in ua else "Mac" if "Macintosh" in ua else
            "Windows" if "Windows" in ua else "Linux" if "Linux" in ua else "?")
    br = ("Edge" if "Edg/" in ua else "Samsung" if "SamsungBrowser" in ua else
          "Chrome" if "Chrome/" in ua else "Safari" if "Safari/" in ua else
          "Firefox" if "Firefox/" in ua else "?")
    return f"{os_n} · {br}"


def _client_ip(request) -> str:
    """כתובת הלקוח האמיתית.

    🔒 24/11/26: עד היום נלקח הערך **הראשון** ב-X-Forwarded-For — שהלקוח עצמו שולט בו
    (נבדק: XFF=67.159.48.148 קיבל 403 של רשימת החסומים). כל החסימות/מגבלות לפי IP היו
    עקיפות, ואפשר היה להציג בקשת מכשיר "מ-IP של סניף". השירות יושב מאחורי Cloudflare:
    `CF-Connecting-IP` נקבע ע"י Cloudflare, וניסיון לשלוח אותו מבחוץ נחסם (403) — אמין.
    בלי הכותרת (קריאה פנימית ברשת של Render) → כתובת החיבור עצמו. ⛔ לא לחזור ל-XFF."""
    ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if ip:
        return ip
    return request.client.host if request.client else ""


_ADMIN_FAILS: dict = {}   # ip → [count, first_ts] — הגנת ניחוש סיסמת ניהול (22/11/26)
_ADMIN_FAIL_MAX, _ADMIN_FAIL_WIN = 12, 3600
# תוקף 22/11/26 — חסימה מלאה (כל הבקשות)
_BANNED_IPS = {"67.159.48.148", "67.159.48.149", "208.87.242.97", "134.195.101.120",
               "134.195.101.180", "108.181.24.43", "207.32.218.91", "18.181.82.9",
               "103.62.49.162", "114.37.228.166"}
_BANNED_PREFIXES = ("67.159.48.",)

# ── 🔒 חסימה אוטומטית על גל דחיות (24/11/26) ──
# כל 401/403/422 (ו-404 תחת /api/) נספר לפי IP. 40 דחיות ב-10 דקות → חסימה מלאה.
# חסימה חוזרת מחמירה: שעה → 6 שעות → 24 שעות → 7 ימים. נשמר ב-DB (app_settings
# `ip_bans`) — לא מתאפס בפריסה. IP "טוב" (מכשיר מאושר / כניסה מאומתת שהצליחה)
# לא נחסם אוטומטית — רק מתריעים — כדי שסוכן עם מפתח ישן לא ינעל סניף שלם.
_REJ_MAX, _REJ_WIN = 40, 600
_BAN_STEPS = (3600, 6 * 3600, 24 * 3600, 7 * 24 * 3600)
_REJ: dict = {}          # ip → [ts,...] בחלון
_REJ_PATHS: dict = {}    # ip → {path: n} (לדיווח)
_IP_BANS: dict = {}      # ip → {"until", "strikes", "at", "reason"}
_GOOD_IPS: dict = {}     # ip → ts אחרון של בקשה מאומתת שהצליחה
_SEC_STATE = {"loaded": False, "wave_ts": [], "wave_alert": 0.0, "good_alert": {}}
_WAVE_MAX, _WAVE_WIN = 150, 600


def _sec_load():
    if _SEC_STATE["loaded"]:
        return
    _SEC_STATE["loaded"] = True
    try:
        raw = db.setting_get("ip_bans") or "{}"
        _IP_BANS.update({k: v for k, v in json_mod.loads(raw).items() if isinstance(v, dict)})
    except Exception as e:  # noqa: BLE001
        logger.warning("ip_bans load failed: %s", e)
    try:
        import time as _tm
        now = _tm.time()
        for d in db.device_list():
            if d.get("status") == "approved" and d.get("ip"):
                _GOOD_IPS.setdefault(d["ip"], now)
    except Exception as e:  # noqa: BLE001
        logger.warning("good-ip seed failed: %s", e)


def _sec_save():
    try:
        import time as _tm
        now = _tm.time()
        keep = {k: v for k, v in _IP_BANS.items()
                if v.get("until", 0) > now or now - v.get("at", 0) < 30 * 86400}
        db.setting_set("ip_bans", json_mod.dumps(keep), "security")
    except Exception as e:  # noqa: BLE001
        logger.warning("ip_bans save failed: %s", e)


def _ip_banned(ip: str, now: float) -> bool:
    if ip in _BANNED_IPS or any(ip.startswith(p) for p in _BANNED_PREFIXES):
        return True
    b = _IP_BANS.get(ip)
    return bool(b and b.get("until", 0) > now)


def _is_rejection(status: int, path: str) -> bool:
    return status in (401, 403, 422) or (status == 404 and path.startswith("/api/"))


def _mark_good(request, status: int, ip: str, now: float):
    """בקשה שהוכיחה זהות והצליחה → IP מוכר (לא ייחסם אוטומטית)."""
    if status >= 400:
        return
    h = request.headers
    p = request.url.path
    if (cfg.ADMIN_PASSWORD and h.get("x-admin-key") == cfg.ADMIN_PASSWORD) \
            or (h.get("x-user-token") and p.startswith("/api/admin/")) \
            or (h.get("x-device-token") and any(p.startswith(g) for g in _GATED)):
        _GOOD_IPS[ip] = now


def _sec_count(request, status: int, ip: str, now: float):
    """סופר דחייה; מחזיר (הודעת טלגרם, כפתורים) לשליחה, או (None, None)."""
    p = re.sub(r"/\d+", "/N", request.url.path)
    lst = _REJ.setdefault(ip, [])
    lst[:] = [t for t in lst if now - t < _REJ_WIN] + [now]
    pc = _REJ_PATHS.setdefault(ip, {})
    pc[p] = pc.get(p, 0) + 1
    if len(_REJ_PATHS) > 5000:
        _REJ_PATHS.clear()
    msg, btns = None, None
    if len(lst) >= _REJ_MAX:
        top = ", ".join(f"{k} ×{v}" for k, v in sorted(pc.items(), key=lambda kv: -kv[1])[:4])
        if ip in _GOOD_IPS:
            # IP מוכר (סניף/סוכן) — לא חוסמים, מתריעים פעם בשעה
            if now - _SEC_STATE["good_alert"].get(ip, 0) > 3600:
                _SEC_STATE["good_alert"][ip] = now
                msg = (f"⚠️ <b>הרבה דחיות מ-IP מוכר</b> (סניף/סוכן — לא נחסם)\n"
                       f"IP <code>{ip}</code> · {len(lst)} ב-10 דק'\n{top}")
        else:
            prev = _IP_BANS.get(ip) or {}
            strikes = int(prev.get("strikes", 0)) + 1
            ttl = _BAN_STEPS[min(strikes, len(_BAN_STEPS)) - 1]
            _IP_BANS[ip] = {"until": now + ttl, "strikes": strikes, "at": now, "reason": top[:300]}
            _SEC_STATE["dirty"] = True
            hrs = ttl // 3600
            msg = (f"🚫 <b>IP נחסם אוטומטית ל-{hrs if hrs < 24 else hrs // 24} "
                   f"{'שעות' if hrs < 24 else 'ימים'}</b> (חסימה #{strikes})\n"
                   f"IP <code>{ip}</code> · {len(lst)} דחיות ב-10 דק'\n{top}")
            base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
            btns = [{"text": "🔓 שחרר (אם זה עובד שלנו)",
                     "url": f"{base}/ip-action?ip={ip}&sig={_sig(ip, 'ip:unban')}"}]
        lst.clear()
        pc.clear()
    # גל מבוזר (כמה כתובות יחד) — התראה אחת לשעה
    w = _SEC_STATE["wave_ts"]
    w[:] = [t for t in w if now - t < _WAVE_WIN] + [now]
    if msg is None and len(w) >= _WAVE_MAX and now - _SEC_STATE["wave_alert"] > 3600:
        _SEC_STATE["wave_alert"] = now
        ips = sorted(((k, len([t for t in v if now - t < _WAVE_WIN])) for k, v in _REJ.items()),
                     key=lambda kv: -kv[1])[:5]
        msg = (f"🌊 <b>גל דחיות</b> — {len(w)} ב-10 דק' ממספר כתובות\n"
               + "\n".join(f"<code>{k}</code> ×{n}" for k, n in ips if n))
    return msg, btns


async def _admin_bruteforce_gate(request, call_next):
    """חסימות IP: רשימה קבועה + חסימה אוטומטית על גל דחיות + ניחוש מפתח ניהול."""
    import time as _tm
    from starlette.concurrency import run_in_threadpool as _rtp
    if not _SEC_STATE["loaded"]:
        await _rtp(_sec_load)
    ip = _client_ip(request)
    now = _tm.time()
    internal = not request.headers.get("cf-connecting-ip")   # קריאה פנימית ברשת Render
    rec = _ADMIN_FAILS.get(ip)
    if rec and now - rec[1] > _ADMIN_FAIL_WIN:
        _ADMIN_FAILS.pop(ip, None)
        rec = None
    if rec and rec[0] >= _ADMIN_FAIL_MAX:
        return JSONResponse({"detail": "too many attempts"}, status_code=429)
    if not internal and _ip_banned(ip, now):
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    akey = request.headers.get("x-admin-key", "")
    if akey and cfg.ADMIN_PASSWORD and akey != cfg.ADMIN_PASSWORD:
        r = _ADMIN_FAILS.setdefault(ip, [0, now])
        r[0] += 1
        if r[0] == _ADMIN_FAIL_MAX:
            try:
                _tg_admin(f"🚫 <b>IP נחסם לשעה</b> — {_ADMIN_FAIL_MAX} ניסיונות מפתח ניהול שגוי\nIP <code>{ip}</code>")
            except Exception:  # noqa: BLE001
                pass
    resp = await call_next(request)
    if request.url.path == "/api/admin/login" and resp.status_code == 401:
        r = _ADMIN_FAILS.setdefault(ip, [0, now])
        r[0] += 1
    if not internal:
        try:
            _mark_good(request, resp.status_code, ip, now)
            if _is_rejection(resp.status_code, request.url.path):
                msg, btns = _sec_count(request, resp.status_code, ip, now)
                if _SEC_STATE.pop("dirty", False):
                    await _rtp(_sec_save)
                if msg:
                    await _rtp(_tg_admin, msg, btns)
        except Exception as e:  # noqa: BLE001
            logger.warning("sec counter failed: %s", e)
    return resp


@app.get("/api/admin/ip-bans")
def ip_bans_list(x_admin_key: Optional[str] = Header(None)):
    """חסימות IP פעילות + כתובות עם הכי הרבה דחיות כרגע."""
    _require_owner(x_admin_key)
    import time as _tm
    now = _tm.time()
    active = [{"ip": k, "until": datetime.fromtimestamp(v["until"]).isoformat(timespec="minutes"),
               "strikes": v.get("strikes"), "reason": v.get("reason")}
              for k, v in _IP_BANS.items() if v.get("until", 0) > now]
    hot = sorted(((k, len([t for t in v if now - t < _REJ_WIN])) for k, v in _REJ.items()),
                 key=lambda kv: -kv[1])[:10]
    return {"active": active, "static": sorted(_BANNED_IPS), "static_prefixes": list(_BANNED_PREFIXES),
            "hot": [{"ip": k, "rejections_10m": n} for k, n in hot if n],
            "good_ips": len(_GOOD_IPS)}


class IpUnbanIn(BaseModel):
    ip: str


def _ip_unban(ip: str):
    b = _IP_BANS.get(ip)
    if not b:
        raise HTTPException(404, "ה-IP לא חסום אוטומטית (רשימה קבועה משתנה רק בקוד)")
    b["until"] = 0
    _REJ.pop(ip, None)
    _sec_save()
    return {"ok": True, "ip": ip}


@app.post("/api/admin/ip-bans/unban")
def ip_bans_unban(body: IpUnbanIn, x_admin_key: Optional[str] = Header(None)):
    _require_owner(x_admin_key)
    return _ip_unban((body.ip or "").strip())


@app.get("/ip-action")
def ip_action(ip: str, sig: str):
    """כפתור השחרור מהטלגרם — חתום HMAC (כמו /branch-action)."""
    if not _hmac.compare_digest(sig or "", _sig(ip, "ip:unban")):
        raise HTTPException(403, "bad signature")
    _ip_unban(ip)
    try:
        _tg_admin(f"🔓 IP <code>{ip}</code> שוחרר מחסימה (מכפתור הטלגרם)")
    except Exception:  # noqa: BLE001
        pass
    return HTMLResponse("<meta name=viewport content='width=device-width'><div dir=rtl "
                        "style='font:20px sans-serif;text-align:center;margin-top:60px'>🔓 ה-IP שוחרר</div>")


@app.middleware("http")
async def _device_gate(request, call_next):
    p = request.url.path
    if DEVICE_ENFORCE and any(p.startswith(g) for g in _GATED):
        akey = request.headers.get("x-admin-key", "")
        tok = request.headers.get("x-device-token", "")
        if cfg.ADMIN_PASSWORD and akey == cfg.ADMIN_PASSWORD:
            pass
        elif request.headers.get("x-user-token"):
            pass   # משתמש: _user_auth_mw מאמת את האסימון ואוכף מכשיר מאושר לעובדים
        else:
            d = db.device_get(tok) if tok else None
            if not d or d.get("status") != "approved":
                return JSONResponse({"detail": "device not approved", "code": "device"}, status_code=401)
            # נעילת סניף: מכשיר מאושר עובד רק מול הסניף הנעול שלו
            bid = request.query_params.get("branch_id")
            if bid:
                locked = _device_branch(d)
                if locked and str(bid) != locked:
                    return JSONResponse({"detail": "המכשיר נעול לסניף אחר — החלפת סניף דורשת אישור מנהל",
                                         "code": "branch-locked"}, status_code=401)
            try:
                db.device_touch(tok, bid)
            except Exception:  # noqa: BLE001
                pass
    return await call_next(request)


# 🔒 נרשם אחרי _device_gate → השכבה החיצונית ביותר: חוסמים לפני כל דבר אחר, וסופרים גם
# את ה-401 ש-_device_gate מחזיר למכשיר לא מאושר.
app.middleware("http")(_admin_bruteforce_gate)

class DeviceRegIn(BaseModel):
    token: str
    name: Optional[str] = ""
    had_branch: Optional[bool] = False
    branch_id: Optional[str] = ""


_DEV_REG_RATE: dict = {}


@app.post("/api/device/register")
def device_register(body: DeviceRegIn, request: Request):
    tok = (body.token or "").strip()
    if not tok or len(tok) < 16:
        raise HTTPException(400, "bad token")
    existing = db.device_get(tok)
    if existing:
        return {"status": existing["status"]}
    ua = request.headers.get("user-agent", "")
    ip = _client_ip(request)
    import time as _tmr
    _rr = _DEV_REG_RATE.setdefault(ip, [])
    _rr[:] = [t for t in _rr if _tmr.time() - t < 3600] + [_tmr.time()]
    if len(_rr) > 3:   # ספאם בקשות גישה מאותו IP — לא מציפים את הטלגרם (22/11/26)
        raise HTTPException(429, "יותר מדי בקשות — נסה מאוחר יותר")
    base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    if False and body.had_branch:
        # ⛔ בוטל 22/11/26 (פריצה): had_branch נשלט ע"י הלקוח — כל אחד אישר לעצמו מכשיר.
        # כל מכשיר חדש עובר אישור ידני בטלגרם, בלי חריגים.
        db.device_register(tok, body.name or "מכשיר קיים", ua, ip,
                           body.branch_id, "approved", auto=True)
        bn = cfg.branch_name(body.branch_id) if body.branch_id else "?"
        _tg_admin(f"🖥️ <b>מכשיר קיים אושר אוטומטית</b>\n"
                  f"סניף: <b>{bn}</b> · {_ua_human(ua)} · IP {ip}\n"
                  f"<i>דפדפן שכבר היה מחובר לפני הפעלת האבטחה</i>")
        return {"status": "approved"}
    name = (body.name or "").strip()
    if len(name) < 2:
        raise HTTPException(400, "נדרש שם מבקש")
    db.device_register(tok, name[:60], ua, ip, body.branch_id, "pending")
    _short = hashlib.sha256(tok.encode()).hexdigest()[:16]
    db.sales_state_set(f"devreq:{_short}", tok)
    try:
        _known = {d.get("ip") for d in db.device_list()
                  if d.get("status") == "approved" and d.get("ip")}
    except Exception:  # noqa: BLE001
        _known = set()
    _ipflag = ("✅ IP של מכשיר מאושר קיים" if ip in _known else
               "⚠️ <b>IP לא מוכר — כנראה לא סניף. לא לאשר בלי לוודא!</b>")
    _tg_admin(f"🔐 <b>מכשיר חדש מבקש גישה למערכת</b>\n"
              f"{_ipflag}\n"
              f"👤 מבקש: <b>{name}</b>\n"
              f"💻 {_ua_human(ua)}\n🌐 IP: <code>{ip}</code>\n"
              f"לאשר כניסה?",
              buttons=([{"text": "✅ אשר", "callback_data": f"dev:ok:{_short}"},
                        {"text": "❌ דחה", "callback_data": f"dev:no:{_short}"}] if ip in _known else
                       [{"text": "❌ דחה", "callback_data": f"dev:no:{_short}"},
                        {"text": "⚠️ אשר (IP לא מוכר)", "callback_data": f"dev:ask:{_short}"}]))
    return {"status": "pending"}


@app.get("/api/device/status")
def device_status(token: str):
    d = db.device_get(token)
    return {"status": (d or {}).get("status", "unknown")}


# ── נעילת סניף: החלפת סניף במכשיר סניפי דורשת אישור מנהל בטלגרם ──
class BranchChangeIn(BaseModel):
    token: str
    to_branch: str


@app.post("/api/device/branch-change")
def device_branch_change(body: BranchChangeIn, request: Request):
    d = db.device_get((body.token or "").strip())
    if not d or d.get("status") != "approved":
        raise HTTPException(401, "מכשיר לא מאושר")
    to = str(body.to_branch or "").strip()
    if to not in {str(b) for b in cfg.BRANCHES}:
        raise HTTPException(400, "סניף לא מוכר")
    if _device_branch(d) == to:
        return {"status": "approved"}
    db.sales_state_set(f"brchg:{d['token']}", json_mod.dumps(
        {"to": to, "status": "pending", "at": datetime.now().isoformat(timespec="seconds")}))
    base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    ok_url = f"{base}/branch-action?token={d['token']}&to={to}&action=approve&sig={_sig(d['token'], f'brchg:{to}:approve')}"
    no_url = f"{base}/branch-action?token={d['token']}&to={to}&action=deny&sig={_sig(d['token'], f'brchg:{to}:deny')}"
    _tg_admin(f"🔁 <b>בקשת החלפת סניף</b>\n"
              f"🖥️ מכשיר: <b>{d.get('name') or '?'}</b> · {_ua_human(d.get('ua') or '')}\n"
              f"מסניף <b>{cfg.branch_name(_device_branch(d)) or '?'}</b> ← לסניף <b>{cfg.branch_name(to)}</b>\n"
              f"לאשר?",
              buttons=[{"text": "✅ אשר", "url": ok_url},
                       {"text": "❌ דחה", "url": no_url}])
    return {"status": "pending"}


@app.get("/api/device/branch-status")
def device_branch_status(token: str):
    raw = db.sales_state_get(f"brchg:{token}")
    if not raw:
        return {"status": "none"}
    return json_mod.loads(raw)


@app.get("/branch-action")
def branch_action(token: str, to: str, action: str, sig: str):
    """קישור האישור/דחייה מהטלגרם — חתום HMAC, נפתח בדפדפן של אסי."""
    if action not in ("approve", "deny") or not _hmac.compare_digest(sig, _sig(token, f"brchg:{to}:{action}")):
        raise HTTPException(403, "bad signature")
    d = db.device_get(token)
    if not d:
        raise HTTPException(404, "device not found")
    if action == "approve":
        db.device_set_locked(token, to)
    db.sales_state_set(f"brchg:{token}", json_mod.dumps(
        {"to": to, "status": "approved" if action == "approve" else "denied",
         "at": datetime.now().isoformat(timespec="seconds")}))
    msg = (f"✅ המכשיר הועבר לסניף {cfg.branch_name(to)}" if action == "approve"
           else "❌ הבקשה נדחתה — המכשיר נשאר בסניף הנוכחי")
    from fastapi.responses import HTMLResponse
    return HTMLResponse(f"""<!doctype html><html dir="rtl"><head><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1"></head>
      <body style="font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:90vh;background:#f4f6f8">
      <div style="background:#fff;border-radius:16px;padding:34px 40px;box-shadow:0 8px 30px rgba(0,0,0,.12);text-align:center">
      <div style="font-size:44px">{'✅' if action=='approve' else '❌'}</div>
      <h2 style="margin:10px 0 4px">{msg}</h2>
      <div style="color:#777">{(d.get('name') or '')} · {_ua_human(d.get('ua') or '')}</div>
      </div></body></html>""")


@app.get("/device-action")
def device_action(token: str, action: str, sig: str):
    """קישור האישור/דחייה מהטלגרם — חתום HMAC, נפתח בדפדפן של אסי."""
    if action not in ("approve", "deny") or not _hmac.compare_digest(sig, _sig(token, action)):
        raise HTTPException(403, "bad signature")
    d = db.device_get(token)
    if not d:
        raise HTTPException(404, "device not found")
    if d.get("status") != "pending":
        # ⛔ 22/11/26: קישור ישן לא משנה החלטה שכבר התקבלה (לחיצת "אשר" בטעות אחרי דחייה)
        action = "approve" if d.get("status") == "approved" else "deny"
        msg = "ℹ️ הבקשה כבר טופלה — " + ("מאושר" if action == "approve" else "נדחתה") + ". לא בוצע שינוי."
    else:
        db.device_set_status(token, "approved" if action == "approve" else "denied")
        msg = "✅ המכשיר אושר — אפשר לסגור את החלון" if action == "approve" else "❌ הבקשה נדחתה"
    from fastapi.responses import HTMLResponse
    return HTMLResponse(f"""<!doctype html><html dir="rtl"><head><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1"></head>
      <body style="font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:90vh;background:#f4f6f8">
      <div style="background:#fff;border-radius:16px;padding:34px 40px;box-shadow:0 8px 30px rgba(0,0,0,.12);text-align:center">
      <div style="font-size:44px">{'✅' if action=='approve' else '❌'}</div>
      <h2 style="margin:10px 0 4px">{msg}</h2>
      <div style="color:#777">{(d.get('name') or '')} · {_ua_human(d.get('ua') or '')}</div>
      </div></body></html>""")


@app.get("/api/admin/devices")
def admin_devices(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    out = db.device_list()
    for d in out:
        d["ua_human"] = _ua_human(d.get("ua") or "")
        d["branch_name"] = cfg.branch_name(d.get("branch_hint")) if d.get("branch_hint") else ""
    return {"devices": out, "enforce": DEVICE_ENFORCE}


class DeviceSetIn(BaseModel):
    token: str
    status: str


@app.post("/api/admin/devices/set")
def admin_device_set(body: DeviceSetIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    if body.status not in ("approved", "denied"):
        raise HTTPException(400, "bad status")
    return {"ok": db.device_set_status(body.token, body.status)}


class DeviceRenameIn(BaseModel):
    token: str
    name: str


@app.post("/api/admin/devices/rename")
def admin_device_rename(body: DeviceRenameIn, x_admin_key: Optional[str] = Header(None)):
    """שם ברור לעמדת סניף (למשל 'סטאר עמדה 2') — מופיע ב'נוצרה ע\"י'.
    מתפשט גם לרישומים היסטוריים (פוליסות/מימושים/תוכנית העברות)."""
    _require_admin(x_admin_key)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    d = db.device_get(body.token)
    if not d:
        raise HTTPException(404, "device not found")
    bh = (d.get("branch_hint") or "").strip()
    old_nm = (d.get("name") or "").strip()
    old_actor = f"{old_nm} ({bh})" if old_nm and bh else (old_nm or bh)
    new_actor = f"{name} ({bh})" if bh else name
    ok = db.device_set_name(body.token, name)
    hist = db.actor_rename(old_actor, new_actor) if (ok and old_actor and old_actor != new_actor) else {}
    return {"ok": ok, "history_updated": hist}


# ── Ops Hub: סטטוס Sentinel (דביר) ─────────────────────────────────
# ה-Sentinel (GitHub Actions, שעתי) דוחף לכאן JSON בסוף כל ריצה; ה-hub מציג.
from fastapi import Request  # noqa: E402


@app.post("/api/sentinel/report")
async def sentinel_report(request: Request, x_sentinel_key: Optional[str] = Header(None)):
    key = os.getenv("SENTINEL_KEY", "").strip()
    if not key or (x_sentinel_key or "") != key:
        raise HTTPException(401, "bad sentinel key")
    import json as _json
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "bad payload")
    body["received_at"] = datetime.now().isoformat(timespec="seconds")
    db.sales_state_set("sentinel_report", _json.dumps(body, ensure_ascii=False))
    return {"ok": True}


@app.get("/api/admin/sentinel")
def admin_sentinel(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import json as _json
    raw = db.sales_state_get("sentinel_report")
    if not raw:
        return {"available": False}
    try:
        rep = _json.loads(raw)
    except Exception:  # noqa: BLE001
        return {"available": False}
    stale = _is_stale(rep.get("received_at"), hours=2.5)   # ריצה שעתית — מעל שעתיים וחצי = לא מדווח
    return {"available": True, "stale": stale, "report": rep, "poller": _poller_health()}


def _poller_health() -> dict:
    """בריאות פולר ההעברות — מצורף לסטטוס Sentinel (watchdog נפרד ב-worker מתריע
    גם בטלגרם). job_dead=ה-job עצמו לא רץ; neworder_down=רץ אך NewOrder נפול."""
    from datetime import datetime as _dt, timezone as _tz

    def _age(k):
        v = db.sales_state_get(k)
        try:
            return int((_dt.now(_tz.utc) - _dt.fromisoformat(str(v))).total_seconds()) if v else None
        except Exception:  # noqa: BLE001
            return None
    ra, oa = _age("poll_last_run"), _age("poll_last_ok")
    # הקצב האפקטיבי לרגע זה (בלילה איטי בכוונה) — אחרת "NewOrder נפול" מתריע שווא
    iv = cfg.poll_interval_now()
    dead = (ra is None) or (ra > max(300, iv * 6))
    return {"job_dead": dead, "run_age_sec": ra, "ok_age_sec": oa,
            "fail_streak": int(db.sales_state_get("poll_fail_streak", 0) or 0),
            "neworder_down": bool(not dead and (oa is None or oa > iv * 6))}


# ── GreenOS: הטמעת אפליקציות native (reverse proxy, לא iframe) ──────
# גישה דרך cookie חתום שנקבע אחרי אימות אדמין/מכשיר (ניווט דפדפן לא נושא הדרים).
from fastapi import Response as _Resp  # noqa: E402


def _embed_cookie_val() -> str:
    secret = os.getenv("SENTINEL_KEY", "") or cfg.ADMIN_PASSWORD or "gm"
    # v2 (22/11/26): רוטציה אחרי פריצה — עוגיות שהונפקו לתוקף נפסלות
    return _hmac.new(secret.encode(), b"embed-v2-221126", hashlib.sha256).hexdigest()[:24]


@app.post("/api/embed/session")
def embed_session(x_admin_key: Optional[str] = Header(None),
                  x_device_token: Optional[str] = Header(None)):
    """פותח session להטמעות — אדמין או מכשיר מאושר. מחזיר cookie."""
    _require_admin_or_device(x_admin_key, x_device_token)
    resp = JSONResponse({"ok": True})
    resp.set_cookie("gos_embed", _embed_cookie_val(), max_age=43200,
                    httponly=True, samesite="lax")
    return resp


@app.api_route("/embed/{key}", methods=["GET", "POST", "PATCH", "DELETE"])
@app.api_route("/embed/{key}/{path:path}", methods=["GET", "POST", "PATCH", "DELETE"])
async def embed_proxy_route(key: str, request: Request, path: str = ""):
    import embed_proxy
    if not embed_proxy.app_for(key):
        raise HTTPException(404, "unknown embed")
    if request.cookies.get("gos_embed") != _embed_cookie_val():
        from fastapi.responses import HTMLResponse as _H
        return _H('<!doctype html><html dir="rtl"><body style="font-family:system-ui;text-align:center;padding-top:80px">'
                  '<h2>🔒 גישה דרך GreenOS בלבד</h2><p><a href="/">חזרה ל-GreenOS</a></p></body></html>',
                  status_code=401)
    body = await request.body()
    status, content, ct, headers = embed_proxy.proxy(
        key, path, request.method, str(request.url.query),
        body, request.headers.get("content-type", ""))
    return _Resp(content=content, status_code=status, media_type=ct or None,
                 headers={k: v for k, v in headers.items() if k.lower() not in ("content-type",)})


# ── מערכת תוספות להזמנה (אביזרים בעמוד המוצר) ───────────────────────
# אסי, 30/07/2026: "יצירת מוצר בדרך הסטנדרטית בעמוד מוצר רגיל מאוד קשה — זה
# משהו שצריך לבנות בתוך GreenOS. העלאת תמונה, שם, מחיר מקסימום, מחיר מבצע,
# ודרך לבחור באיזה מוצרים או קטגוריות שיופיע."
# הדפדפן מדבר רק מול GreenOS; הפרוקסי מחזיק את פרטי ה-WP (אין סוד בדפדפן).
_ADDON_ROUTES = {"list", "save", "delete", "chips", "chips-save", "targets", "preview", "attach",
                 # v0.6.0 — מוצר קיים מהקטלוג ככרטיסיה (אסי, 09/08)
                 "catalog-search", "catalog-register", "catalog-unregister",
                 # v0.8.0 — "כלול עם המכשיר" + מחיר מיוחד לפי מכשיר (אסי, 26/11)
                 "prodset",
                 # v0.8.1 — סדר צ׳יפים ידני למוצר (גרירה) (אסי, 03/12)
                 "chip-order"}


def _wp_call(method: str, route: str, params=None, json_body=None, timeout: int = 90):
    """קריאה מאומתת ל-wp-json. ⚠️ UA דמוי-דפדפן — CF SBFM חוסם UA של ספריות."""
    base = os.getenv("WC_STORE_URL", "").rstrip("/")
    u, pw = os.getenv("WP_USERNAME", ""), os.getenv("WP_APP_PASSWORD", "")
    if not (base and u and pw):
        raise HTTPException(500, "WP credentials missing")
    import requests as _rq
    r = _rq.request(method, f"{base}/wp-json/{route}", params=params, json=json_body,
                    auth=(u, pw),
                    headers={"User-Agent": "Mozilla/5.0 (compatible; GreenOS/1.0; greenmobile.co.il)"},
                    timeout=timeout)
    try:
        body = r.json()
    except Exception:
        body = {"raw": r.text[:600]}
    if r.status_code >= 400:
        raise HTTPException(r.status_code, body)
    return body


def _addon_clean_image(b64: str, canvas: int = 640, fill: float = 0.96) -> str:
    """הסרת רקע + מסגור חכם לתמונת תוספת. מקבל data-URI ומחזיר PNG שקוף.

    אסי, 30/07/2026: "מנגנון שאני מעלה או מדביק תמונה... יודע לנקות להם את הרקע,
    לעשות את הרקע שקוף, להתאים כל תמונה בכל גודל שיראה בכרטיסיה גדול יותר ויפה
    ונקי... אני לא רוצה לראות מסגרת מרובעת סביב התמונה."

    ⚠️ **מציפים מהשוליים פנימה** ולא "כל פיקסל בהיר" — אחרת חלקים לבנים של המוצר
    עצמו (כיסוי שקוף, מגן מסך) היו מקבלים חורים. זו אותה לוגיקה שעבדה בבאנרים
    כשה-AI-cutout אכל מסגרות בהירות.
    ⛔ אין כאן מודל AI: זה flood-fill דטרמיניסטי, רץ במילישניות, בלי מודל להוריד.
    אם הרקע אינו אחיד (צילום lifestyle) — מזהים ומשאירים את התמונה כמו שהיא,
    כי חיתוך שגוי גרוע מרקע לבן.
    """
    import base64 as _b64, io as _io
    from collections import deque
    try:
        from PIL import Image
    except Exception:
        return b64                      # Pillow חסר — מעבירים כמו שהוא

    m = re.match(r"^data:image/([A-Za-z0-9.+-]+);base64,(.*)$", b64 or "", re.S)
    raw = _b64.b64decode(m.group(2) if m else (b64 or ""), validate=False)
    if len(raw) < 512:
        return b64
    try:
        im = Image.open(_io.BytesIO(raw)).convert("RGBA")
    except Exception:
        return b64
    # תמונות ענק — מקטינים לפני העיבוד (מהירות + זיכרון)
    if max(im.size) > 1400:
        im.thumbnail((1400, 1400), Image.LANCZOS)
    w, h = im.size
    px = im.load()

    # ⚠️ **דגימת פינות ולא כל היקף התמונה** (תוקן 30/07 על תמונה אמיתית של אסי).
    # שתי גרסאות קודמות נפלו כאן: ממוצע+spread (מוצר שנוגע בשוליים הקפיץ spread
    # ל-150), ואז חציון+85% מכל ההיקף — אבל בצילום חתוך-צמוד המוצר תופס את
    # השוליים, ובתמונה של אסי רק 74.7% מההיקף היו רקע ⇒ נדחתה **בשקט**. התוצאה
    # נראתה תקינה רק כי JPEG על רקע לבן נראה נקי על כרטיסיה לבנה.
    # הפינות הן כמעט תמיד רקע: באותה תמונה 89.8% מהן היו (255,255,255).
    import statistics as _st
    k = max(4, min(w, h) // 14)
    corners = []
    for ox, oy in ((0, 0), (w - k, 0), (0, h - k), (w - k, h - k)):
        for x in range(ox, ox + k, max(1, k // 8)):
            for y in range(oy, oy + k, max(1, k // 8)):
                corners.append(px[x, y][:3])
    if not corners:
        return b64
    ref = tuple(int(_st.median([c[i] for c in corners])) for i in range(3))
    near_ref = sum(1 for c in corners if all(abs(c[i] - ref[i]) <= 26 for i in range(3))) / len(corners)
    if min(ref) < 195 or near_ref < 0.75:
        return b64                      # פינות כהות/עשירות ⇒ צילום lifestyle, לא נוגעים

    # ⚠️ **סובלנות צרה בכוונה.** ניסיון עם רצפה רחבה (bg-62) כדי להעלים גם צל
    # אכל את גוף המטען הלבן בתמונת מוצר אמיתית — מוצר לבן על רקע לבן הוא המקרה
    # שהורג flood-fill. לכן מסירים רק מה שהוא **כמעט בדיוק** צבע הרקע:
    #   · צל רך והילה בהירה נשארים — אבל הם בלתי-נראים על כרטיסיה לבנה.
    #   · ⛔ שום פיקסל של מוצר לא נאכל. זו העדפה מודעת: עדיף צל שנשאר מאשר
    #     מוצר שנחתך. חיתוך אמיתי (מט AI) הוא שינוי כבד — לא נכנס לכאן.
    FLOOR = min(ref) - 14
    def near(c):
        r, g, b = c[0], c[1], c[2]
        return (max(r, g, b) - min(r, g, b)) <= 12 and min(r, g, b) >= FLOOR

    # flood-fill מכל פיקסלי השוליים פנימה
    seen = bytearray(w * h)
    q = deque()
    for x in range(w):
        for y in (0, h - 1):
            i = y * w + x
            if not seen[i] and near(px[x, y]): seen[i] = 1; q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            i = y * w + x
            if not seen[i] and near(px[x, y]): seen[i] = 1; q.append((x, y))
    while q:
        x, y = q.popleft()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < w and 0 <= ny < h:
                i = ny * w + nx
                if not seen[i] and near(px[nx, ny]):
                    seen[i] = 1; q.append((nx, ny))

    # ⚠️ גם אם כמעט לא הוסר רקע — **ממשיכים** לחיתוך ולמסגור. זה מה שמעלים את
    # תחושת "המסגרת המרובעת": התמונה נחתכת לתוכן וממורכזת באותו נפח בכל כרטיסיה.
    for y in range(h):
        base = y * w
        for x in range(w):
            if seen[base + x]:
                r, g, b, _ = px[x, y]
                px[x, y] = (r, g, b, 0)

    # ריכוך שפה של 1px כדי שלא ייראו שיניים
    from PIL import ImageFilter
    a = im.getchannel("A").filter(ImageFilter.GaussianBlur(0.6))
    im.putalpha(a)

    box = im.getbbox()
    if not box or (box[2] - box[0]) < 8 or (box[3] - box[1]) < 8:
        # אין אלפא שימושית — חותכים לפי הבדל מצבע הרקע (שוליים לבנים נעלמים)
        from PIL import ImageChops
        flat = Image.new("RGB", (w, h), ref)
        diff = ImageChops.difference(im.convert("RGB"), flat).convert("L").point(lambda v: 255 if v > 18 else 0)
        box = diff.getbbox()
    if not box:
        return b64
    im = im.crop(box)

    # מסגור אחיד: הצד הארוך = fill מהקנבס, ממורכז, שאר השטח שקוף ⇒ כל תמונה
    # בכל גודל נראית באותו נפח בכרטיסיה, בלי מסגרת ובלי "צף קטן בפינה".
    # ⚠️ fill=0.96 ולא 0.88 (אסי: "קטן קצת לעומת מה שהיה"): התמונה הלא-מעובדת
    # מילאה את התיבה עד הקצה, ו-12% שוליים שקופים הקטינו אותה בהשוואה. הריווח
    # מהקצה בא ממילא מה-padding של הכרטיסיה, לא צריך אותו גם בקנבס.
    target = int(canvas * fill)
    iw, ih = im.size
    sc = min(target / iw, target / ih)
    im = im.resize((max(1, int(iw * sc)), max(1, int(ih * sc))), Image.LANCZOS)
    out = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    out.paste(im, ((canvas - im.width) // 2, (canvas - im.height) // 2), im)

    buf = _io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode()


@app.get("/api/addons/imgcheck")
def addons_imgcheck():
    """אבחון ציבורי (בלי נתונים): האם צינור עיבוד התמונות זמין בפועל על Render.
    ⚠️ נדרש כי `_addon_clean_image` **נכשל בשקט** אם Pillow חסר — הוא מחזיר את
    התמונה כמו שהיא, וקשה להבחין בכך: תמונה על רקע לבן נראית נקייה על כרטיסיה
    לבנה גם בלי עיבוד. בלי הבדיקה הזו לא ניתן לדעת אם הצינור רץ בכלל."""
    try:
        from PIL import Image, __version__ as pv   # noqa: F401
        ok, ver, err = True, pv, None
    except Exception as e:
        ok, ver, err = False, None, str(e)[:120]
    return {"pillow": ok, "version": ver, "error": err}


@app.get("/addons")
def addons_page():
    p = os.path.join(_static_dir, "addons.html")
    if os.path.exists(p):
        return FileResponse(p, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


@app.get("/api/admin/addons/{route}")
def addons_get(route: str, request: Request, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    if route not in _ADDON_ROUTES:
        raise HTTPException(404)
    return _wp_call("GET", f"gm-addons/v1/{route}", params=dict(request.query_params))


@app.post("/api/admin/addons/{route}")
async def addons_post(route: str, request: Request, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    if route not in _ADDON_ROUTES:
        raise HTTPException(404)
    body = await request.json()
    # ניקוי רקע + מסגור חכם לפני ההעלאה ל-WP (ראה _addon_clean_image)
    if route == "save" and body.get("image_b64"):
        try:
            body["image_b64"] = _addon_clean_image(body["image_b64"])
        except Exception as e:            # עיבוד לא חייב להפיל שמירה
            print(f"[addons] image clean failed: {e}")
    # תמונות base64 גדולות — טיימאאוט נדיב, ההעלאה עוברת דרכנו ל-WP
    return _wp_call("POST", f"gm-addons/v1/{route}", json_body=body, timeout=180)


# ══════════════════════════════════════════════════════════════════════════
# 📋 הרשמה מוקדמת להשקה — רשימת נרשמים + ייצוא (אסי, 14/10/2026)
# הזרימה עצמה ב-wa_bot._preorder_*; כאן הניהול: רשימה, סטטוס, פילוח, CSV.
# ══════════════════════════════════════════════════════════════════════════

def notify_preorder_signup(camp: dict, phone: str, summary: str):
    """ליד חם שסיים את ההרשמה → טלגרם לאסי. לא מחכים לדוח היומי."""
    name = ""
    try:
        name = (db.wa_contact_get(phone) or {}).get("name") or ""
    except Exception:  # noqa: BLE001
        pass
    who = f"{name} ({phone})" if name else phone
    _tg_admin(f"📋 <b>הרשמה מוקדמת · {camp.get('title') or camp.get('slug')}</b>\n"
              f"{who}\n{summary or '—'}")


@app.get("/preorder")
def preorder_page():
    p = os.path.join(_static_dir, "preorder.html")
    if os.path.exists(p):
        return FileResponse(p, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


@app.get("/api/admin/preorder/campaigns")
def preorder_campaigns(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"campaigns": db.preorder_campaigns_list()}


@app.post("/api/admin/preorder/campaign")
async def preorder_campaign_save(request: Request, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    b = await request.json()
    slug = (b.get("slug") or "").strip()
    if not slug:
        raise HTTPException(400, "slug required")
    cid = db.preorder_campaign_save(
        slug, title=b.get("title") or slug, active=b.get("active", True),
        keywords=b.get("keywords") or "", intro=b.get("intro") or "",
        steps=b.get("steps") or [], outro=b.get("outro") or "", note=b.get("note") or "",
        # ריק = הקמפיין במצב רישום בלבד; מלא = ההשקה במלאי ופניות עוברות לאדם
        inquiry_reply=b.get("inquiry_reply") or "")
    return {"ok": True, "id": cid}


@app.get("/api/admin/preorder/signups")
def preorder_signups(campaign: str = "", status: str = "", q: str = "",
                     x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    rows = db.preorder_signups_list(campaign=campaign, status=status, q=q)
    return {"signups": rows,
            "stats": db.preorder_stats(campaign) if campaign else {}}


@app.post("/api/admin/preorder/signup/{sid}")
async def preorder_signup_update(sid: int, request: Request,
                                 x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    b = await request.json()
    kw = {k: b[k] for k in ("status", "note", "name") if k in b}
    if b.get("status") == "contacted":
        kw["contacted_at"] = db.now_iso()
        kw["contacted_by"] = _actor_name(x_admin_key, None)
    db.preorder_signup_set(sid, **kw)
    return {"ok": True}


@app.delete("/api/admin/preorder/signup/{sid}")
def preorder_signup_delete(sid: int, x_admin_key: Optional[str] = Header(None)):
    """מחיקת נרשם (שורת בדיקה/ספאם). מתעד מי מחק ומה היה בשורה."""
    _require_admin(x_admin_key)
    rows = [r for r in db.preorder_signups_list(limit=10000) if int(r["id"]) == int(sid)]
    if not rows:
        raise HTTPException(404, "signup not found")
    r = rows[0]
    ok = db.preorder_signup_delete(sid)
    logger.info("preorder signup deleted by %s: id=%s phone=%s %s",
                _actor_name(x_admin_key, None), sid, r.get("phone"), r.get("summary"))
    return {"ok": ok, "deleted": {"id": sid, "phone": r.get("phone"),
                                  "name": r.get("name"), "summary": r.get("summary")}}


@app.get("/api/admin/preorder/export.csv")
def preorder_export(campaign: str = "", status: str = "",
                    x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    camp = db.preorder_campaign_get(campaign) if campaign else None
    steps = [st for st in ((camp or {}).get("steps") or []) if st.get("id")]
    head = ["נרשם ב", "טלפון", "שם"] + [st.get("q_short") or st["id"] for st in steps] \
        + ["סטטוס", "מקור", "הערה"]
    out = ["\ufeff" + ",".join(head)]          # BOM — שאקסל בעברית לא ישבור קידוד

    def esc(v):
        v = "" if v is None else str(v)
        return '"%s"' % v.replace('"', '""') if any(c in v for c in ',"\n') else v

    for r in db.preorder_signups_list(campaign=campaign, status=status, limit=10000):
        ans = r.get("answers") or {}
        vals = []
        for st in steps:
            v = ans.get(st["id"], "")
            vals.append(next((o[1] for o in (st.get("opts") or [])
                              if str(o[0]) == str(v) and len(o) > 1), v))
        out.append(",".join(esc(x) for x in (
            [str(r.get("created_at") or "")[:16], r.get("phone"), r.get("name")]
            + vals + [r.get("status"), r.get("source"), r.get("note")])))
    fn = f"preorder-{campaign or 'all'}.csv"
    return Response("\n".join(out), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


# ── Ops Hub: דף ניהול צ'קים (מתארח אצלנו, proxy במקום טוקן חשוף) ───
@app.get("/checks")
def checks_page():
    p = os.path.join(_static_dir, "checks.html")
    if os.path.exists(p):
        return FileResponse(p)
    raise HTTPException(404)


@app.post("/api/checks/gql")
async def checks_gql(request: Request, x_admin_key: Optional[str] = Header(None),
                     x_checks_key: Optional[str] = Header(None)):
    """GraphQL passthrough לבורד הצ'קים — אדמין, או מפתח צ'קים ייעודי (לבעלים,
    גישה לצ'קים בלבד בלי שום כניסה ל-GreenOS)."""
    checks_pw = os.getenv("CHECKS_PASSWORD", "").strip()
    admin_ok = _admin_key_ok(x_admin_key)
    checks_ok = bool(checks_pw) and (x_checks_key or "") == checks_pw
    if not (admin_ok or checks_ok or _current_user() is not None):
        raise HTTPException(401, "checks auth required")
    import monday_proxy
    if not monday_proxy.available():
        raise HTTPException(400, "MONDAY_API_TOKEN לא מוגדר")
    body = await request.json()
    q = (body or {}).get("query", "")
    if not q:
        raise HTTPException(400, "missing query")
    import requests as _rq
    r = _rq.post("https://api.monday.com/v2", json={"query": q},
                 headers={"Authorization": os.getenv("MONDAY_API_TOKEN", ""),
                          "API-Version": "2024-10"}, timeout=40)
    return JSONResponse(r.json(), status_code=r.status_code)


_CK_IMG_CACHE: dict = {}   # asset_id → (bytes, ts) — צילומי צ'ק מוקטנים


@app.get("/api/checks/img/{asset_id}")
def checks_img(asset_id: int, rot: int = 0, x_admin_key: Optional[str] = Header(None),
               x_checks_key: Optional[str] = Header(None)):
    """צילום צ'ק מוקטן להדפסה — דרך השרת.

    ⚠️ 13/10/2026: כל צילום הוא תמונת טלפון מלאה (~2.8MB). הורדה ישירה מ-S3 של
    מאנדיי לרשת של אסי לקחה 94 שניות לצ'ק אחד, ותור של 4 צ'קים נתקע על "טוען
    צילומים". השרת יושב בפרנקפורט ליד ה-S3 (eu-central-1), מוריד מהר, מקטין
    ל-1400px JPEG ומחזיר ~200KB. מטמון בזיכרון — צילום צ'ק לא משתנה."""
    checks_pw = os.getenv("CHECKS_PASSWORD", "").strip()
    admin_ok = _admin_key_ok(x_admin_key)
    checks_ok = bool(checks_pw) and (x_checks_key or "") == checks_pw
    if not (admin_ok or checks_ok or _current_user() is not None):
        raise HTTPException(401, "checks auth required")
    import time as _t
    ck = (asset_id, 1 if rot else 0)
    hit = _CK_IMG_CACHE.get(ck)
    if hit and _t.time() - hit[1] < 6 * 3600:
        return Response(hit[0], media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
    import requests as _rq
    token = os.getenv("MONDAY_API_TOKEN", "")
    if not token:
        raise HTTPException(400, "MONDAY_API_TOKEN לא מוגדר")
    q = {"query": "{ assets(ids: [%d]) { public_url } }" % int(asset_id)}
    r = _rq.post("https://api.monday.com/v2", json=q,
                 headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    url = (((r.json().get("data") or {}).get("assets") or [{}])[0] or {}).get("public_url")
    if not url:
        raise HTTPException(404, "הצילום לא נמצא")
    raw = _rq.get(url, timeout=60)
    if not raw.ok:
        raise HTTPException(502, "הורדת הצילום נכשלה")
    from PIL import Image, ImageOps
    import io as _io
    im = ImageOps.exif_transpose(Image.open(_io.BytesIO(raw.content)))   # צילומי טלפון — לסובב לפי EXIF
    im = im.convert("RGB")
    im.thumbnail((1400, 1400))
    if rot:
        # "2 בדף": צילום לאורך מסובב לרוחב — ממלא משבצת רחבה (פי ~2 בגודל)
        im = im.rotate(90, expand=True)
    buf = _io.BytesIO()
    im.save(buf, "JPEG", quality=82, optimize=True)
    data = buf.getvalue()
    if len(_CK_IMG_CACHE) > 300:
        _CK_IMG_CACHE.clear()
    _CK_IMG_CACHE[ck] = (data, _t.time())
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ── סריקת צ'ק (22/10/2026, אסי): צילום → Claude מפענח מספר/לפקודת/סכום/תאריך/בנק → ממלא את הטופס ──
def _checks_auth(x_admin_key, x_checks_key):
    checks_pw = os.getenv("CHECKS_PASSWORD", "").strip()
    if not (_admin_key_ok(x_admin_key) or (bool(checks_pw) and (x_checks_key or "") == checks_pw)
            or _current_user() is not None):
        raise HTTPException(401, "checks auth required")
    u = _current_user()
    return u["name"] if u else "צ'קים"


_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "readable": {"type": "boolean"},
        "check_number": {"type": "string"},
        "payee": {"type": "string"},
        "supplier_match": {"type": "string"},
        "amount": {"type": "number"},
        "amount_words": {"type": "string"},
        "amounts_agree": {"type": "boolean"},
        "date": {"type": "string"},
        "bank": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "notes": {"type": "string"},
    },
    "required": ["readable", "check_number", "payee", "supplier_match", "amount", "amount_words", "amounts_agree",
                 "date", "bank", "confidence", "notes"],
    "additionalProperties": False,
}

_CHECK_PROMPT = """זה צילום של צ'ק ישראלי שחברת Green Mobile (ארט מובייל) כתבה לספק. חלץ:
- check_number: מספר הצ'ק (מודפס בפינה העליונה ו/או בשורת המספרים התחתונה; רק מספר הצ'ק, לא חשבון/סניף).
- payee: למי — כפי שכתוב בשורת "לפקודת" (בכתב יד).
- supplier_match: הספק מהרשימה למטה שמתאים ל-payee (שם זהה או קרוב/קיצור/איות אחר). אם אין התאמה סבירה — "".
- amount: הסכום בספרות (מספר, בלי ₪ ופסיקים). amount_words: הסכום במילים כפי שכתוב (אם יש).
  amounts_agree: האם הסכום במילים תואם לספרות (true אם אין מילים).
- date: התאריך שעל הצ'ק עצמו (ליד "תאריך / DATE" בצ'ק — תאריך הפירעון) בפורמט YYYY-MM-DD. תאריכים בישראל נכתבים יום/חודש/שנה.
  ⚠️ בצילום יש לפעמים גם את הספח (החלק העליון עם "לכבוד", "פרטים", "סה"כ") — התאריך שבספח הוא יום הכתיבה, לא הפירעון; אל תשתמש בו.
  הסכום ב"סה"כ" של הספח כן עוזר לאמת את הסכום בצ'ק.
- bank: הבנק לפי הלוגו/השם המודפס ולפי קוד הבנק בשורת המספרים התחתונה (2 הספרות הראשונות במספר הסניף):
  31 = הבנק הבינלאומי, 10 = בנק לאומי, 12 = בנק הפועלים, 20 = מזרחי טפחות, 11 = דיסקונט. ⚠️ "הבינלאומי" ≠ "לאומי".
- confidence: low אם כתב היד לא ברור באחד השדות החשובים (סכום / תאריך / לפקודת).
- notes: הערה קצרה בעברית על מה שלא ודאי. readable=false אם זה לא צ'ק או שאי אפשר לקרוא.
אל תנחש — שדה שלא נקרא השאר ריק (מספר 0).

ספקים קיימים:
{suppliers}"""

# הסדר חשוב: "בינלאומי" לפני "לאומי" (22/10: "הבינלאומי" זוהה כלאומי כי "לאומי" מוכל בו)
_CHECK_BANKS = [("בינלאומי", "הבנק הבינלאומי"), ("international", "הבנק הבינלאומי"), ("פועלים", "בנק פועלים"),
                ("hapoalim", "בנק פועלים"), ("מזרחי", "בנק מזרחי"), ("mizrahi", "בנק מזרחי"), ("לאומי", "בנק לאומי"), ("leumi", "בנק לאומי")]


def _check_bank_option(bank: str) -> str:
    b = (bank or "").lower()
    return next((v for k, v in _CHECK_BANKS if k in b), "")


def _check_prep(data: bytes) -> bytes:
    """צילום טלפון 4032×3024 (2.4MB) → 1600px JPEG: אותו דיוק (נבדק על 5 צ'קים אמיתיים 22/10), פי 3 מהר יותר."""
    import io
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    im.thumbnail((1600, 1600), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def _norm_payee(s: str) -> str:
    s = re.sub(r'["\'״׳`.,()\-–]', " ", (s or "").lower())
    s = re.sub(r"\b(בע\s?מ|בעמ|ltd|limited|inc|חברת|בע״מ)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _payee_aliases() -> dict:
    try:
        return json_mod.loads(db.setting_get("check_payee_alias") or "{}")
    except Exception:  # noqa: BLE001
        return {}


def _check_scan(data: bytes, mime: str, suppliers, expected_number: str = "") -> dict:
    """פענוח חזק (22/10, אסי: "יש שכותבים לא קריא, ושמות שונים מהרשמי"):
    שתי קריאות בלתי תלויות במקביל (1600px, effort נמוך — מהיר); אי-הסכמה → קריאה מכריעה מעמיקה; מה שלא הוכרע → conflicts + ביטחון נמוך.
    שם בצ'ק → ספק במערכת: כינויים שנלמדו מצ'קים קודמים קודמים למודל."""
    import base64, time, concurrent.futures as cf, supplier_invoice as SI
    data, mime = SI._sniff(data, mime)
    if mime == "application/pdf":
        raise HTTPException(400, "צריך תמונה של הצ'ק")
    aliases = _payee_aliases()
    sup = "\n".join(f"- {x}" for x in (suppliers or [])[:400]) or "(אין)"
    learned = "\n".join(f"- \"{k}\" → {v}" for k, v in list(aliases.items())[:200])
    prompt = _CHECK_PROMPT.replace("{suppliers}", sup) + (
        f"\n\nשמות שכבר נלמדו (כפי שנכתבו על צ'קים קודמים → הספק במערכת):\n{learned}" if learned else "") + (
        f"\n\nמספר הצ'ק הצפוי ברצף (האחרון שהוזן + 1): {expected_number} — רק לעזרה בקריאה; אם כתוב אחר, החזר את מה שכתוב." if expected_number else "") + (
        "\n\nהיגיון: השנה בתאריך היא כנראה השנה הנוכחית או הבאה; אם כתב היד של ספרה מסוים לא ברור — העדף את הקריאה שמתאימה לסכום במילים.")
    try:
        img = ("image/jpeg", _check_prep(data))
    except Exception as e:  # noqa: BLE001
        logger.warning("check prep failed: %s", e)
        img = (mime, data)
    blk = {"type": "image", "source": {"type": "base64", "media_type": img[0], "data": base64.standard_b64encode(img[1]).decode()}}

    def read(effort, extra=""):
        return SI._ask([blk, {"type": "text", "text": prompt + extra}], _CHECK_SCHEMA, effort=effort)

    def norm(k, v):
        return re.sub(r"\D", "", str(v or "")) if k == "check_number" else (round(float(v or 0), 2) if k == "amount" else str(v or "").strip())
    t0 = time.time()
    ex = cf.ThreadPoolExecutor(3)
    try:
        # שתי קריאות בלתי תלויות במקביל (effort נמוך = 5-7 שניות; גבוה היה 13-100)
        futs = [ex.submit(read, "low") for _ in range(2)]
        done, _ = cf.wait(futs, timeout=20)
        if not done:
            done, _ = cf.wait(futs, return_when=cf.FIRST_COMPLETED)
        reads = []
        for f in futs:
            if f in done:
                try:
                    reads.append(f.result())
                except Exception as e:  # noqa: BLE001
                    logger.warning("check read failed: %s", e)
        if not reads:
            raise RuntimeError("שתי הקריאות נכשלו")
        r = dict(reads[0])
        conflicts = {}
        if len(reads) > 1:
            b = reads[1]
            for k in ("check_number", "amount", "date", "supplier_match"):
                va, vb = norm(k, r.get(k)), norm(k, b.get(k))
                if va and vb and va != vb:
                    conflicts[k] = [r.get(k), b.get(k)]
                elif not va and vb:
                    r[k] = b.get(k)   # קריאה אחת הצליחה במקום שהשנייה לא
            if not r.get("payee") and b.get("payee"):
                r["payee"] = b["payee"]
            if not r.get("bank") and b.get("bank"):
                r["bank"] = b["bank"]
            if not b.get("amounts_agree", True):
                r["amounts_agree"] = False
            if conflicts and b.get("notes"):
                r["notes"] = " · ".join(dict.fromkeys(x for x in [r.get("notes"), b.get("notes")] if x))[:400]
        if conflicts:
            # מכריע: קריאה שלישית מעמיקה רק כשיש אי-הסכמה (עד 25 שניות; אחרת — בחירה למשתמש)
            hint = "\n\nשתי קריאות קודמות לא הסכימו: " + "; ".join(f"{k}: {a} או {b}" for k, (a, b) in conflicts.items()) + \
                   ". בדוק בזהירות במיוחד את השדות האלה (גם מול הסכום במילים ו'סה\"כ' בספח)."
            tf = ex.submit(read, "medium", hint)
            try:
                c = tf.result(timeout=25)
                for k in list(conflicts):
                    vc = norm(k, c.get(k))
                    if vc and vc in (norm(k, conflicts[k][0]), norm(k, conflicts[k][1])):
                        r[k] = c.get(k)
                        r.setdefault("resolved", []).append(k)
                        del conflicts[k]
            except Exception as e:  # noqa: BLE001
                logger.info("check tie-break skipped: %s", e)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    logger.info("check scan %.1fs reads=%d conflicts=%s", time.time() - t0, len(reads), list(conflicts))
    al = aliases.get(_norm_payee(r.get("payee")))
    if al and al in (suppliers or []):
        r["supplier_match"], r["alias_used"] = al, True
        conflicts.pop("supplier_match", None)
    if r.get("supplier_match") and r["supplier_match"] not in (suppliers or []):
        r["supplier_match"] = ""
    r["bank_option"] = _check_bank_option(r.get("bank"))
    r["conflicts"] = conflicts
    if conflicts.keys() & {"amount", "date", "supplier_match"} or r.get("amounts_agree") is False:
        r["confidence"] = "low"
    return r


class CheckLearnIn(BaseModel):
    payee: str
    supplier: str


@app.post("/api/checks/scan-learn")
def checks_scan_learn(body: CheckLearnIn, x_admin_key: Optional[str] = Header(None), x_checks_key: Optional[str] = Header(None)):
    """אחרי שמירת צ'ק שנסרק: "השם שנכתב על הצ'ק" → "הספק שנבחר בפועל" — לסריקות הבאות."""
    _checks_auth(x_admin_key, x_checks_key)
    k, v = _norm_payee(body.payee), (body.supplier or "").strip()
    if not k or not v or len(k) > 80 or len(v) > 80:
        return {"ok": False}
    al = _payee_aliases()
    if al.get(k) != v:
        al[k] = v
        db.setting_set("check_payee_alias", json_mod.dumps(al, ensure_ascii=False), "checks")
    return {"ok": True, "aliases": len(al)}


@app.post("/api/checks/scan")
async def checks_scan(request: Request, x_admin_key: Optional[str] = Header(None), x_checks_key: Optional[str] = Header(None)):
    """multipart: file (+ suppliers = JSON list) — או JSON {attach_key, suppliers} לתמונה שהגיעה מהטלפון (QR)."""
    _checks_auth(x_admin_key, x_checks_key)
    from starlette.concurrency import run_in_threadpool
    if (request.headers.get("content-type") or "").startswith("application/json"):
        j = await request.json()
        key = str(j.get("attach_key") or "")
        if not re.fullmatch(r"chat:[0-9a-f]{32}", key):
            raise HTTPException(400, "קובץ לא תקין")
        got = db.wa_media_blob_get(key)
        if not got:
            raise HTTPException(404, "הקובץ לא נמצא")
        mime, data, sups, expn = got[0], got[1], j.get("suppliers") or [], str(j.get("expected_number") or "")
    else:
        form = await request.form()
        up = form.get("file")
        if up is None or isinstance(up, str):
            raise HTTPException(400, "לא נבחרה תמונה")
        data, mime = await up.read(), up.content_type or ""
        try:
            sups = json_mod.loads(form.get("suppliers") or "[]")
        except Exception:  # noqa: BLE001
            sups = []
        expn = str(form.get("expected_number") or "")
    if not data or len(data) > _CHAT_MAX_FILE:
        raise HTTPException(400, "קובץ ריק או גדול מדי")
    try:
        return {"ok": True, "check": await run_in_threadpool(_check_scan, data, mime, [str(x) for x in sups], re.sub(r"\D", "", expn)[:12])}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("check scan failed: %s", e)
        raise HTTPException(502, f"הפענוח נכשל: {e}")


@app.post("/api/checks/handoff")
def checks_handoff_create(request: Request, x_admin_key: Optional[str] = Header(None), x_checks_key: Optional[str] = Header(None)):
    """QR לצילום הצ'ק בטלפון (מהמחשב). אותו מנגנון כמו חשבונית ספק — קוד חד-פעמי, 15 דק'."""
    by = _checks_auth(x_admin_key, x_checks_key)
    import secrets, time as _t, io, segno
    tok = secrets.token_hex(16)
    db.setting_set("snap:" + tok, json_mod.dumps({"ts": _t.time(), "uid": "checks", "by": by, "kind": "check", "files": []}), by)
    base = (os.getenv("APP_BASE_URL") or str(request.base_url)).rstrip("/")
    url = f"{base}/snap/{tok}"
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", scale=6, border=2, dark="#111")
    return {"token": tok, "url": url, "qr_svg": buf.getvalue().decode()}


@app.get("/api/checks/handoff/{tok}")
def checks_handoff_status(tok: str, x_admin_key: Optional[str] = Header(None), x_checks_key: Optional[str] = Header(None)):
    _checks_auth(x_admin_key, x_checks_key)
    d = _snap_get(tok)
    if not d or d.get("kind") != "check":
        return {"state": "expired"}
    import wa
    files = [{**f, "url": f"/api/chat/file/{f['attach_key'].split(':', 1)[1]}?t={wa.media_token(f['attach_key'])}"}
             for f in d.get("files") or []]
    return {"state": "done" if files else "waiting", "files": files}


@app.post("/api/checks/upload")
async def checks_upload(request: Request, x_admin_key: Optional[str] = Header(None),
                        x_checks_key: Optional[str] = Header(None)):
    """העלאת צילום צ'ק לעמודת הקבצים במאנדיי — דרך השרת (הטוקן בצד השרת בלבד).
    מחליף את ההעלאה הישנה לוורקר Cloudflare שהפסיקה לעבוד אחרי המיגרציה
    (הקליינט שלח token=undefined). מקבל multipart: item_id + file."""
    checks_pw = os.getenv("CHECKS_PASSWORD", "").strip()
    admin_ok = _admin_key_ok(x_admin_key)
    checks_ok = bool(checks_pw) and (x_checks_key or "") == checks_pw
    if not (admin_ok or checks_ok or _current_user() is not None):
        raise HTTPException(401, "checks auth required")
    token = os.getenv("MONDAY_API_TOKEN", "")
    if not token:
        raise HTTPException(400, "MONDAY_API_TOKEN לא מוגדר")
    form = await request.form()
    item_id = (form.get("item_id") or "").strip()
    column_id = (form.get("column_id") or "files__1").strip()
    up = form.get("file")
    if not item_id or up is None or not hasattr(up, "read"):
        raise HTTPException(400, "חסר item_id או קובץ")
    try:
        item_id_int = int(item_id)
    except ValueError:
        raise HTTPException(400, "item_id לא תקין")
    file_bytes = await up.read()
    filename = getattr(up, "filename", None) or "check.jpg"
    content_type = getattr(up, "content_type", None) or "image/jpeg"
    mutation = (f'mutation ($file: File!) {{ add_file_to_column('
                f'item_id: {item_id_int}, column_id: "{column_id}", file: $file) {{ id }} }}')
    import requests as _rq
    try:
        r = _rq.post("https://api.monday.com/v2/file",
                     headers={"Authorization": token, "API-Version": "2024-10"},
                     data={"query": mutation},
                     files={"variables[file]": (filename, file_bytes, content_type)},
                     timeout=90)
    except Exception as e:  # noqa: BLE001
        logger.warning("checks upload to monday failed: %s", e)
        raise HTTPException(502, "העלאת הקובץ למאנדיי נכשלה")
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        logger.warning("checks upload non-json (%s): %s", r.status_code, r.text[:200])
        raise HTTPException(502, f"מאנדיי החזיר תשובה לא תקינה ({r.status_code})")
    return JSONResponse(j, status_code=r.status_code)


# ── 🗓️ סידור עבודה — אפליקציה נפרדת, גישה חיצונית ממוקדת (דפוס הצ'קים) ──
# מסדר/ת העבודה נכנס/ת עם SCHEDULE_PASSWORD (header X-Schedule-Key) לחלק הזה בלבד.
_SHIFT_DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]
_SHIFT_BRANCH_IDS = [int(x) for x in os.getenv("SHIFT_BRANCH_IDS", "1,2,3,4").split(",")
                     if x.strip().isdigit()]
# סניף 3 = חנות "סיטי" בפועל (בקונפיג רשום "מחסן\\מרלוג") — override לתצוגת הסידור בלבד
_SCHED_BRANCH_LABEL = {3: "סיטי"}


def _sched_bname(bid) -> str:
    try:
        return _SCHED_BRANCH_LABEL.get(int(bid or 0)) or cfg.branch_name(bid)
    except Exception:  # noqa: BLE001
        return cfg.branch_name(bid)


def _require_schedule(x_admin_key, x_schedule_key):
    sched_pw = os.getenv("SCHEDULE_PASSWORD", "").strip()
    admin_ok = _admin_key_ok(x_admin_key)
    sched_ok = bool(sched_pw) and (x_schedule_key or "") == sched_pw
    if not (admin_ok or sched_ok):
        raise HTTPException(401, "schedule auth required")


@app.get("/api/branch/today-shift")
def branch_today_shift(branch_id: int, x_admin_key: Optional[str] = Header(None),
                       x_device_token: Optional[str] = Header(None)):
    """מי עובד **היום** בסניף הזה. משמש את כרטיס הסידור הקבוע במסך הקליטה.
    ⚠️ נקודת קצה נפרדת ולא /api/schedule/data: זו דורשת מפתח סידור שלמכשירי
    הסניף אין, והכרטיס צריך לעבוד מכל מכשיר בסניף."""
    _require_admin_or_device(x_admin_key, x_device_token)
    today = _il_today()          # ⚠️ מחזיר date, לא מחרוזת
    wk = _week_start_of(today)
    # ראשון=0 (כמו _SHIFT_DAYS). ⚠️ לא strptime על התוצאה — היא כבר date,
    # וה-try/except הבליע את השגיאה והחזיר תמיד "ראשון" עם משמרות של יום א'.
    dow = (today.weekday() + 1) % 7
    all_rows = [r for r in db.shift_roster_for_week(wk) if int(r.get("dow") or 0) == dow]
    # ⚠️ **כל הסניפים**, לא רק המחובר: הסניף צריך לדעת מי עובד היום גם במקומות
    # האחרים — למי להתקשר, לאן להפנות לקוח, ומי סגור (אסי, 07/08).
    branches = []
    for b in _SHIFT_BRANCH_IDS:
        rows = [{"employee": r.get("employee") or "", "hours": r.get("hours") or ""}
                for r in all_rows if int(r.get("branch_id") or 0) == int(b)]
        branches.append({"id": b, "name": _sched_bname(b), "shifts": rows,
                         "closed": not rows, "me": int(b) == int(branch_id)})
    mine = next((b for b in branches if b["me"]), None)
    # טווח השבוע מוצג בכרטיס כדי שהסניף יראה שזה **השבוע הנכון** ולא ישן
    return {"date": today, "dow": dow, "day_name": _SHIFT_DAYS[dow],
            "week": wk, "week_range": _fmt_week_range(wk),
            "date_short": "%02d/%02d" % (today.day, today.month),
            "branches": branches,
            "shifts": (mine or {}).get("shifts", []),
            "closed": bool((mine or {}).get("closed", True)),
            "branch_name": cfg.branch_name(branch_id)}


@app.get("/api/branch/schedule-link")
def branch_schedule_link(week: str = "", x_admin_key: Optional[str] = Header(None),
                         x_device_token: Optional[str] = Header(None)):
    """קישור חתום לעמוד הצפייה המעוצב של הסידור — למכשירי סניף.
    ⛔ לא /schedule: זו מערכת **עריכת** הסידור, ואין שום סיבה שסניף ייכנס אליה.
    /schedule/view הוא עמוד קריאה בלבד (אותו אחד שנשלח בטלגרם)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    wk = (week or "").strip() or _week_start_of(_il_today())
    return {"url": "/schedule/view?week=%s&sig=%s" % (wk, _schedule_view_sig(wk, "")),
            "week": wk}


@app.get("/schedule")
def schedule_page():
    p = os.path.join(_static_dir, "schedule.html")
    if os.path.exists(p):
        return FileResponse(p)
    raise HTTPException(404)


def _il_today():
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    except Exception:  # noqa: BLE001
        return datetime.utcnow().date()


def _week_start_of(d) -> str:
    from datetime import timedelta
    return (d - timedelta(days=(d.weekday() + 1) % 7)).isoformat()


def _hours_minutes(h) -> int:
    """משך בדקות מתוך 'HH:MM-HH:MM'. ערך מוחלט — חסין לסדר הפוך (משמרת יום)."""
    try:
        a, b = str(h or "").split("-")
        ah, am = [int(x) for x in a.strip().split(":")]
        bh, bm = [int(x) for x in b.strip().split(":")]
        return abs((bh * 60 + bm) - (ah * 60 + am))
    except Exception:  # noqa: BLE001
        return 0


def _order_hours(h) -> str:
    """מסדר 'a-b' כך שהשעה המוקדמת ראשונה (התחלה→סיום). חסין לקלט הפוך."""
    p = str(h or "").split("-")
    if len(p) != 2:
        return str(h or "")
    a, b = p[0].strip(), p[1].strip()
    if not a or not b:
        return f"{a}-{b}"

    def _m(s):
        try:
            hh, mm = s.split(":"); return int(hh) * 60 + int(mm)
        except Exception:  # noqa: BLE001
            return 0
    return f"{a}-{b}" if _m(a) <= _m(b) else f"{b}-{a}"


def _schedule_employees() -> list:
    seen = set(); employees = []
    for e in db.shift_employees_all():
        n = (e.get("name") or "").strip()
        if n and n not in seen:
            seen.add(n); employees.append(n)
    return employees


@app.get("/api/schedule/data")
def schedule_data(week: Optional[str] = None, x_admin_key: Optional[str] = Header(None),
                  x_schedule_key: Optional[str] = Header(None)):
    _require_schedule(x_admin_key, x_schedule_key)
    wk = (week or "").strip() or _week_start_of(_il_today())
    return {
        "branches": [{"id": b, "name": _sched_bname(b)} for b in _SHIFT_BRANCH_IDS],
        "days": _SHIFT_DAYS,
        "employees": _schedule_employees(),
        "week": wk,
        "this_week": _week_start_of(_il_today()),
        "weeks": db.shift_roster_weeks(),
        "roster": db.shift_roster_for_week(wk),
    }


@app.post("/api/schedule/save")
async def schedule_save(request: Request, x_admin_key: Optional[str] = Header(None),
                        x_schedule_key: Optional[str] = Header(None)):
    _require_schedule(x_admin_key, x_schedule_key)
    body = await request.json()
    wk = ((body or {}).get("week") or "").strip() or _week_start_of(_il_today())
    rows = (body or {}).get("rows") or []
    n = db.shift_roster_replace(wk, rows)
    return {"ok": True, "saved": n, "week": wk}


@app.get("/api/schedule/summary")
def schedule_summary(date_from: str, date_to: str, x_admin_key: Optional[str] = Header(None),
                     x_schedule_key: Optional[str] = Header(None)):
    """סיכום פר עובד על טווח שבועות: מס' משמרות, סה""כ שעות, פירוט סניפים."""
    _require_schedule(x_admin_key, x_schedule_key)
    agg = {}
    weeks = set()
    for r in db.shift_roster_range(date_from, date_to):
        weeks.add(r.get("week_start"))
        emp = r.get("employee") or ""
        a = agg.setdefault(emp, {"employee": emp, "shifts": 0, "minutes": 0, "branches": {}})
        a["shifts"] += 1
        a["minutes"] += _hours_minutes(r.get("hours"))
        bn = _sched_bname(r.get("branch_id"))
        a["branches"][bn] = a["branches"].get(bn, 0) + 1
    out = sorted(agg.values(), key=lambda x: (-x["shifts"], x["employee"]))
    return {"from": date_from, "to": date_to, "weeks": len(weeks), "summary": out}


def _fmt_week_range(wk) -> str:
    from datetime import date, timedelta
    try:
        d = date.fromisoformat(wk); sat = d + timedelta(days=6)
        return f"{d.day:02d}/{d.month:02d}–{sat.day:02d}/{sat.month:02d}"
    except Exception:  # noqa: BLE001
        return str(wk)


def _format_week_employee(emp, wk, rows) -> str:
    rows = sorted(rows, key=lambda r: int(r.get("dow") or 0))
    out = [f"🗓️ <b>הסידור שלך</b> · שבוע {_fmt_week_range(wk)}", ""]
    if not rows:
        out.append("אין לך משמרות מתוכננות השבוע.")
    for r in rows:
        hrs = _order_hours(r.get("hours"))
        hrs = f" · 🕐 \u200e{hrs}" if hrs else ""
        out.append(f"📍 <b>{_SHIFT_DAYS[int(r['dow'])]}</b> — {_sched_bname(r['branch_id'])}{hrs}")
    return "\n".join(out)


def _format_week_all(wk, rows) -> str:
    out = [f"🗓️ <b>סידור עבודה</b> · שבוע {_fmt_week_range(wk)}", ""]
    for dow in range(7):
        drows = [r for r in rows if int(r.get("dow") or 0) == dow]
        if not drows:
            continue
        out.append(f"<b>📅 {_SHIFT_DAYS[dow]}</b>")
        bybr = {}
        for r in drows:
            bybr.setdefault(r["branch_id"], []).append(r)
        for bid, rs in bybr.items():
            who = ", ".join((f"{r['employee']} (\u200e{_order_hours(r.get('hours'))})" if (r.get('hours') or '').strip()
                             else r['employee']) for r in rs)
            out.append(f"  📍 {_sched_bname(bid)}: {who}")
        out.append("")
    return "\n".join(out).strip()


_SCHED_BCOL = {1: "#3b82f6", 2: "#a855f7", 3: "#14b8a6", 4: "#f59e0b", 5: "#64748b"}
_SCHED_CSS = (
    "body{margin:0;background:#eef2f7;color:#1a2230;font-family:-apple-system,BlinkMacSystemFont,"
    "'Segoe UI',Rubik,Arial,sans-serif}.wrap{max-width:680px;margin:0 auto;padding:22px 16px 40px}"
    ".brand{font-weight:800;font-size:15px;color:#159c44;margin-bottom:6px}h1{font-size:22px;margin:0 0 2px}"
    ".sub{color:#64748b;font-size:14px;margin-bottom:18px}.daycard{background:#fff;border:1px solid #e2e8f0;"
    "border-radius:16px;margin-bottom:14px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.05)}"
    ".dhead{background:#e8f7ee;color:#0f7a37;font-weight:800;font-size:16px;padding:11px 16px}"
    ".erow{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 16px;"
    "border-bottom:1px solid #f4f6f9}.erow:last-child{border-bottom:0}.who{font-weight:600;font-size:15px}"
    ".drow{display:flex;align-items:center;justify-content:space-between;gap:10px;background:#fff;"
    "border:1px solid #e2e8f0;border-radius:14px;padding:13px 16px;margin-bottom:10px}"
    ".day{font-weight:700;font-size:16px}.chip{display:inline-block;border:1.5px solid;border-radius:10px;"
    "padding:5px 11px;font-size:13.5px;font-weight:700;white-space:nowrap}"
    ".empty{text-align:center;color:#64748b;padding:40px;font-size:16px}"
    ".foot{text-align:center;color:#94a3b8;font-size:12px;margin-top:24px}")


def _schedule_view_sig(week, emp) -> str:
    return _sig(f"{week}|{emp}", "schedview")


def _render_schedule_html(week, emp) -> str:
    import html as _html
    rows = db.shift_roster_for_week(week)
    if emp:
        rows = [r for r in rows if (r.get("employee") or "") == emp]
    rng = _fmt_week_range(week)

    def chip(bid, hrs):
        col = _SCHED_BCOL.get(int(bid or 0), "#64748b")
        hh = f' · 🕐 <bdi dir="ltr">{_html.escape(hrs)}</bdi>' if hrs else ""
        return (f'<span class="chip" style="border-color:{col};color:{col};background:{col}1f">'
                f'{_html.escape(_sched_bname(bid))}{hh}</span>')

    body = []
    if emp:
        title = f"הסידור שלך · {emp}"
        er = sorted(rows, key=lambda r: int(r.get("dow") or 0))
        if not er:
            body.append('<div class="empty">אין משמרות מתוכננות השבוע 🌴</div>')
        for r in er:
            body.append(f'<div class="drow"><div class="day">{_SHIFT_DAYS[int(r["dow"])]}</div>'
                        f'<div>{chip(r["branch_id"], _order_hours(r.get("hours")))}</div></div>')
    else:
        title = "סידור עבודה שבועי"
        for dow in range(7):
            drows = [r for r in rows if int(r.get("dow") or 0) == dow]
            if not drows:
                continue
            drows.sort(key=lambda r: (int(r.get("branch_id") or 0), r.get("employee") or ""))
            items = "".join(
                f'<div class="erow"><span class="who">{_html.escape(r.get("employee") or "")}</span>'
                f'{chip(r["branch_id"], _order_hours(r.get("hours")))}</div>' for r in drows)
            body.append(f'<div class="daycard"><div class="dhead">{_SHIFT_DAYS[dow]}</div>{items}</div>')
        if not body:
            body.append('<div class="empty">אין סידור לשבוע זה.</div>')

    return ('<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{_html.escape(title)}</title><style>{_SCHED_CSS}</style></head>'
            '<body><div class="wrap"><div class="brand">🟢 גרין מובייל</div>'
            f'<h1>{_html.escape(title)}</h1><div class="sub">שבוע {rng}</div>'
            f'{"".join(body)}<div class="foot">GreenOS · סידור עבודה</div></div></body></html>')


@app.get("/api/schedule/view-link")
def schedule_view_link(week: str, emp: str = "", x_admin_key: Optional[str] = Header(None),
                       x_schedule_key: Optional[str] = Header(None)):
    """לינק ציבורי חתום לעמוד הצפייה (לתצוגה מקדימה מהממשק)."""
    _require_schedule(x_admin_key, x_schedule_key)
    base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    from urllib.parse import quote
    q = f"week={week}&sig={_schedule_view_sig(week, emp)}" if not emp else \
        f"week={week}&emp={quote(emp)}&sig={_schedule_view_sig(week, emp)}"
    return {"url": f"{base}/schedule/view?{q}"}


@app.get("/schedule/view")
def schedule_view(week: str, sig: str, emp: str = ""):
    """עמוד צפייה ציבורי מעוצב (לינק חתום) — לשיגור לעובד/לקבוצה."""
    if not _hmac.compare_digest(sig, _schedule_view_sig(week, emp)):
        raise HTTPException(403, "bad signature")
    from fastapi.responses import HTMLResponse
    return HTMLResponse(_render_schedule_html(week, emp))


@app.get("/api/schedule/registered")
def schedule_registered(x_admin_key: Optional[str] = Header(None),
                        x_schedule_key: Optional[str] = Header(None)):
    """העובדים הרשומים בבוט + ה-username/שם המלא שלהם בטלגרם (לזיהוי/הוספה לקבוצה)."""
    _require_schedule(x_admin_key, x_schedule_key)
    tok = os.getenv("SHIFT_BOT_TOKEN", "").strip()
    import requests as _rq
    out = []
    for e in db.shift_employees_all():
        tid = e.get("telegram_id"); username = ""; full = ""
        if tok and tid:
            try:
                j = _rq.get(f"https://api.telegram.org/bot{tok}/getChat",
                            params={"chat_id": tid}, timeout=10).json()
                if j.get("ok"):
                    res = j["result"]
                    username = res.get("username") or ""
                    full = " ".join(x for x in [res.get("first_name"), res.get("last_name")] if x)
            except Exception:  # noqa: BLE001
                pass
        out.append({"name": e.get("name"), "telegram_id": tid,
                    "username": username, "full_name": full})
    return {"employees": out}


@app.post("/api/schedule/dispatch")
async def schedule_dispatch(request: Request, x_admin_key: Optional[str] = Header(None),
                            x_schedule_key: Optional[str] = Header(None)):
    """שיגור הסידור: mode=employee (DM אישי לכל עובד את שלו / לעובד בודד) או
    mode=group (סידור מלא לקבוצת ההתראות בטלגרם)."""
    _require_schedule(x_admin_key, x_schedule_key)
    body = await request.json()
    wk = ((body or {}).get("week") or "").strip() or _week_start_of(_il_today())
    mode = (body or {}).get("mode") or "employee"
    only = ((body or {}).get("employee") or "").strip()
    rows = db.shift_roster_for_week(wk)
    base = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    from urllib.parse import quote
    import auto_transfer
    if mode == "group":
        chat = os.getenv("SHIFT_GROUP_CHAT", "").strip() or (db.sales_state_get("shift_group_chat") or "").strip()
        if not chat:
            raise HTTPException(400, "קבוצת ההתראות עוד לא חוברה — הוסיפו את הבוט @Greenm_alert_bot "
                                     "לקבוצה (או שלחו בקבוצה /start@Greenm_alert_bot) ונסו שוב")
        link = f"{base}/schedule/view?week={wk}&sig={_schedule_view_sig(wk, '')}"
        txt = (f"🗓️ <b>סידור עבודה שבועי</b>\nשבוע {_fmt_week_range(wk)}\n\n"
               "לצפייה בסידור המלא והמעוצב — לחצו על הכפתור 👇")
        kb = {"inline_keyboard": [[{"text": "📋 פתח את הסידור", "url": link}]]}
        tok = os.getenv("SHIFT_BOT_TOKEN", "").strip()
        if not tok:
            raise HTTPException(500, "SHIFT_BOT_TOKEN לא מוגדר")
        import requests as _rq

        def _send(cid):
            try:
                r = _rq.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                             json={"chat_id": cid, "text": txt, "parse_mode": "HTML",
                                   "disable_web_page_preview": True, "reply_markup": kb}, timeout=12)
                j = {}
                try:
                    j = r.json()
                except Exception:  # noqa: BLE001
                    pass
                return r.status_code == 200 and j.get("ok"), j
            except Exception as e:  # noqa: BLE001
                return False, {"description": str(e)}

        ok, j = _send(chat)
        # ריפוי-עצמי: קבוצה ששודרגה ל-supergroup מקבלת chat_id חדש; הישן נכשל עם
        # migrate_to_chat_id. מעדכנים את המזהה השמור ושולחים שוב לחדש.
        if not ok:
            mig = ((j.get("parameters") or {}).get("migrate_to_chat_id"))
            if mig:
                db.sales_state_set("shift_group_chat", str(mig))
                logger.info("shift group migrated %s -> %s, retrying", chat, mig)
                chat = str(mig)
                ok, j = _send(chat)
        detail = "" if ok else (j.get("description") or "שגיאה לא ידועה")
        if not ok:
            logger.warning("shift group dispatch failed chat=%s: %s", chat, detail)
        return {"ok": bool(ok), "mode": "group", "chat": str(chat), "detail": detail}
    byemp = {}
    for r in rows:
        byemp.setdefault(r["employee"], []).append(r)
    targets = [only] if only else list(byemp.keys())
    sent = 0; delivered = []; missing = []; failed = []
    for emp in targets:
        ids = db.shift_telegram_ids_for_names([emp])
        if not ids:
            missing.append(emp); continue            # לא רשום בבוט → לא יקבל
        link = f"{base}/schedule/view?week={wk}&emp={quote(emp)}&sig={_schedule_view_sig(wk, emp)}"
        txt = (f"🗓️ <b>הסידור שלך</b> · {emp}\nשבוע {_fmt_week_range(wk)}\n\n"
               "לצפייה בסידור המעוצב — לחצו על הכפתור 👇")
        kb = {"inline_keyboard": [[{"text": "📋 הסידור שלי", "url": link}]]}
        okemp = False
        for cid in ids:
            if auto_transfer.shift_send_chat(cid, txt, kb):
                sent += 1; okemp = True
        (delivered if okemp else failed).append(emp)   # רשום אך נכשל = לא הפעיל/חסם את הבוט
    return {"ok": True, "mode": "employee", "sent": sent,
            "delivered": delivered, "missing": missing, "failed": failed}


# ── Ops Hub: משימות סוכנים (Monday proxy — הטוקן בצד השרת בלבד) ────
@app.get("/api/admin/tasks")
def admin_tasks(force: int = 0, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import monday_proxy
    if not monday_proxy.available():
        return {"available": False}
    try:
        return monday_proxy.fetch_tasks(force=bool(force))
    except Exception as e:  # noqa: BLE001
        logger.warning("monday tasks fetch failed: %s", e)
        raise HTTPException(502, "שגיאה בקריאת מאנדיי")


class TaskStatusIn(BaseModel):
    label: str


@app.post("/api/admin/tasks/{item_id}/status")
def admin_task_status(item_id: int, body: TaskStatusIn,
                      x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import monday_proxy
    if not monday_proxy.available():
        raise HTTPException(400, "MONDAY_API_TOKEN לא מוגדר")
    try:
        return monday_proxy.set_status(item_id, body.label)
    except Exception as e:  # noqa: BLE001
        logger.warning("monday status update failed: %s", e)
        raise HTTPException(502, "שגיאה בעדכון מאנדיי")


# ── הורדות מלאי מרלוג ──────────────────────────────────────────────
@app.get("/api/admin/removals")
def admin_removals(days: int = 30, from_date: Optional[str] = None, to_date: Optional[str] = None,
                   x_admin_key: Optional[str] = Header(None)):
    """רשימת הורדות מלאי מרלוג. או לפי `days`, או טווח `from_date`/`to_date` (YYYY-MM-DD)."""
    _require_admin(x_admin_key)
    from datetime import date as _date, timedelta as _td
    if from_date:
        rows = db.removals_list(from_date, to_date or _date.today().isoformat())
    else:
        since = (_date.today() - _td(days=int(days or 30))).isoformat()
        rows = db.removals_list(since)
    # סכום אפקטיבי לכל שורה: **הידני שהוזן אצלנו גובר** (תיקון לסכום שגוי בהערה), אחרת מההערה.
    for r in rows:
        note_amt = db._parse_removal_amount(r.get("note"))
        manual = db.removal_amount_get(r.get("op_id"))
        r["amount"] = manual or note_amt
        r["amount_manual"] = bool(manual)
        r["note_amount"] = note_amt
    return {"rows": rows, "summary": db.removals_summary(),
            "branch_name": cfg.branch_name(3)}


class RemovalAmountIn(BaseModel):
    op_id: str
    amount: float


@app.post("/api/admin/removals/amount")
def admin_removal_amount(body: RemovalAmountIn, x_admin_key: Optional[str] = Header(None)):
    """שמירת סכום ידני להורדת-מלאי (op) — למקרה שהעובד שכח לרשום בהערה. נשמר אצלנו בלבד
    (לא בקופה), ומשמש בטבלת ההורדות ובדשבורד. amount=0 מנקה."""
    _require_admin(x_admin_key)
    op = (body.op_id or "").strip()
    if not op:
        raise HTTPException(400, "missing op_id")
    db.removal_amount_set(op, body.amount)
    return {"ok": True, "op_id": op, "amount": round(float(body.amount or 0), 2)}


@app.get("/api/admin/removals-status")
def admin_removals_status(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"summary": db.removals_summary(),
            "last_run": db.sales_state_get("removals_last_run"),
            "backfill_last_run": db.sales_state_get("removals_backfill_last_run")}


@app.get("/api/admin/poll-health")
def admin_poll_health(x_admin_key: Optional[str] = Header(None)):
    """בריאות פולר ההעברות — ל-watchdog חיצוני (Sentinel). `run_age_sec` = כמה זמן
    עבר מאז ש-_poll_job רץ (הצלחה/כשל); אם זה גדול → ה-job עצמו מת. `ok_age_sec` =
    מאז poll מוצלח אחרון; גדול אבל run טרי → NewOrder נפול (לא ה-job)."""
    _require_admin(x_admin_key)
    from datetime import datetime as _dt, timezone as _tz

    def _age(key):
        v = db.sales_state_get(key)
        if not v:
            return None
        try:
            return int((_dt.now(_tz.utc) - _dt.fromisoformat(str(v))).total_seconds())
        except Exception:  # noqa: BLE001
            return None
    run_age = _age("poll_last_run")
    ok_age = _age("poll_last_ok")
    interval = cfg.POLL_INTERVAL_SEC
    # ה-job נחשב "מת" אם לא רץ יותר מ-6 אינטרוולים (גמיש לפספוס מזדמן)
    job_dead = (run_age is None) or (run_age > max(300, interval * 6))
    return {
        "ok": not job_dead,
        "job_dead": job_dead,                      # ⚠️ ה-job עצמו לא רץ (כמו next_run_time=None)
        "run_age_sec": run_age, "ok_age_sec": ok_age,
        "fail_streak": int(db.sales_state_get("poll_fail_streak", 0) or 0),
        "interval_sec": interval,
        "neworder_down": bool(run_age is not None and run_age <= interval * 6
                              and (ok_age is None or ok_age > interval * 6)),
    }


@app.post("/api/admin/removals-ingest")
def admin_removals_ingest(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    scheduler.add_job(_removals_ingest_job, "date", id="removals_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True}


@app.post("/api/admin/removals-backfill")
def admin_removals_backfill(days: int = 90, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    scheduler.add_job(lambda: _removals_backfill_job(days), "date", id="removals_backfill_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True, "days": days}


@app.get("/api/admin/sales-status")
def admin_sales_status(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"summary": db.sales_summary(),
            "last_run": db.sales_state_get("last_run"),
            "last_date": db.sales_state_get("last_date"),
            "backfill_last_run": db.sales_state_get("backfill_last_run")}


@app.get("/api/admin/invoices-today")
def admin_invoices_today(x_admin_key: Optional[str] = Header(None)):
    """חשבוניות איציק להיום, מקובצות לפי סניף — proxy לשירות invoice-manager (חוצה-אפליקציה)."""
    _require_admin(x_admin_key)
    import requests as _rq
    today = db._il_today().strftime("%Y-%m-%d")
    try:
        r = _rq.get("https://invoice-manager-tfqj.onrender.com/api/invoices",
                    params={"date_from": today, "date_to": today, "per_page": 100}, timeout=15)
        if not r.ok:
            return {"by_branch": {}, "count": 0, "total": 0, "ok": False}
        invs = (r.json() or {}).get("invoices", [])
    except Exception:  # noqa: BLE001
        return {"by_branch": {}, "count": 0, "total": 0, "ok": False}
    by_branch = {}
    for iv in invs:
        b = iv.get("branch") or ("סניף " + str(iv.get("branch_id"))) or "—"
        d = by_branch.setdefault(str(b), {"count": 0, "total": 0.0})
        d["count"] += 1
        d["total"] += float(iv.get("total") or 0)
    for d in by_branch.values():
        d["total"] = round(d["total"])
    return {"by_branch": by_branch, "count": len(invs),
            "total": round(sum(float(i.get("total") or 0) for i in invs)), "ok": True}


@app.get("/api/admin/sales/dashboard")
def admin_sales_dashboard(branch_id: Optional[str] = None, period: Optional[str] = None,
                          from_date: Optional[str] = None, to_date: Optional[str] = None,
                          x_admin_key: Optional[str] = Header(None)):
    """מכירות ללוח הבית: סך-לפי-סניף + סיכום + קטגוריות + אחרונות + 14-יום (sparkline).
    period='yesterday' / from_date+to_date → טווח (ברירת מחדל: היום, שעון IL).
    branch_id → מסנן קטגוריות/אחרונות/שבועי לסניף (by_branch תמיד כל הסניפים)."""
    _require_admin(x_admin_key)
    out = db.sales_dashboard(branch_id, from_date, to_date, period)
    out["branch_names"] = {str(b): cfg.branch_name(b) for b in out.get("by_branch", {}).keys()}
    return out


@app.post("/api/admin/sales-ingest")
def admin_sales_ingest(x_admin_key: Optional[str] = Header(None)):
    """הפעלת איסוף מכירות מצטבר ידנית (רץ ברקע)."""
    _require_admin(x_admin_key)
    scheduler.add_job(_sales_ingest_job, "date", id="sales_ingest_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True}


@app.post("/api/admin/shift-dm-test")
def shift_dm_test(branch_id: int, send: int = 0, x_admin_key: Optional[str] = Header(None)):
    """בדיקת התראת-משמרת בלי שידור אמיתי. dry-run (send=0): מי במשמרת *עכשיו* בסניף
    + ה-chat_ids שלהם + אם הסניף 'פתוח' לפי שעות. send=1: שולח DM בדיקה בפועל דרך
    המסלול האמיתי (shift_dm_branch) — אם מישהו במשמרת עכשיו יקבל מיד, אחרת יידחה."""
    _require_admin(x_admin_key)
    import auto_transfer
    try:
        ids = auto_transfer._shift_ids_on_now(int(branch_id))
    except Exception as e:  # noqa: BLE001
        ids = []
        logger.warning("shift-dm-test ids failed: %s", e)
    out = {"branch_id": branch_id, "branch": cfg.branch_name(branch_id),
           "on_shift_now_ids": ids, "count": len(ids),
           "branch_open_now": auto_transfer._branch_open_now()}
    if send and str(send) not in ("0", ""):
        out["sent"] = auto_transfer.shift_dm_branch(
            int(branch_id),
            "🔔 בדיקת התראות משמרת — אם קיבלת את ההודעה הזו, ההתראות עובדות. (בדיקה מאסי)")
        out["note"] = ("נשלח מיד למי שבמשמרת עכשיו" if out["sent"]
                       else "אף אחד לא במשמרת כרגע — נדחה לבוקר הפתיחה (או אין chat_id)")
    return out


@app.post("/api/admin/sold-reconcile")
def admin_sold_reconcile(x_admin_key: Optional[str] = Header(None)):
    """הפעלה ידנית: סגירת כרטיסי קליטה למכשירים שנמכרו לפני קליטה (+התראות)."""
    _require_admin(x_admin_key)
    rows = db.reconcile_sold_transfer_items()
    promoted = db.promote_resolved_closed_transfers()
    booms = db.reconcile_boomerang_transfers()
    promoted += db.promote_fully_resolved_transfers()
    for b in booms:
        try:
            origin = cfg.branch_name(b.get("origin_branch_id"))
            via = cfg.branch_name(b.get("via_branch_id"))
            _tg_admin(f"🔁 <b>בומרנג העברה — נפתר</b>\n{b.get('name')} "
                      f"(סריאלי <code>{b.get('serial')}</code>)\nיצא <b>{origin}</b>→<b>{via}</b> "
                      f"וחזר בלי שנקלט. שתי ההעברות נסגרו, המכשיר זמין ב<b>{origin}</b>.")
        except Exception:  # noqa: BLE001
            pass
    for r in rows:
        try:
            to_name = cfg.branch_name(r.get("to_branch_id"))
            sold_name = cfg.branch_name(r.get("sold_branch_id"))
            if r.get("same_branch"):
                head, where = ("📦✅ <b>מכשיר נמכר לפני קליטה</b>",
                               f"נמכר בסניף היעד (<b>{to_name}</b>) לפני קליטה.")
            else:
                head, where = ("📦↪️ <b>מכשיר נמכר בסניף שונה מהיעד</b>",
                               f"היעד היה <b>{to_name}</b>, אך נמכר ב<b>{sold_name}</b>.")
            cleared = ("כרטיס הקליטה נסגר ונוקה." if r.get("transfer_closed")
                       else "הפריט סומן כנמכר ונוקה.")
            _tg_admin(f"{head}\n{r.get('name')} (סריאלי <code>{r.get('serial')}</code>)\n{where}\n{cleared}")
        except Exception:  # noqa: BLE001
            pass
    plan_cleared = db.reconcile_sold_plan_items()
    for p in plan_cleared:
        try:
            _tg_admin(f"🧹 <b>בקשת שידור נוקתה — המכשיר {p.get('via')}</b>\n"
                      f"{p.get('name')} (סריאלי <code>{p.get('serial')}</code>) — "
                      f"<b>{cfg.branch_name(p.get('from_branch'))}</b>→<b>{cfg.branch_name(p.get('to_branch'))}</b>.")
        except Exception:  # noqa: BLE001
            pass
    return {"closed": len(rows), "promoted": promoted, "items": rows,
            "boomerangs": len(booms), "boomerang_items": booms,
            "plan_cleared": len(plan_cleared), "plan_items": plan_cleared}


@app.get("/api/admin/sales/by-serial")
def admin_sales_by_serial(serial: str, x_admin_key: Optional[str] = Header(None)):
    """אבחון: כל שורות המכירה לסריאל + פרטי ההעברה הפתוחה שלו (למה ריפוי לא תפס)."""
    _require_admin(x_admin_key)
    return {"serial": serial, "sales": db.sales_by_serial(serial),
            "transfer_items": db.transfer_items_by_serial(serial)}


@app.post("/api/admin/sales-backfill")
def admin_sales_backfill(days: int = 90, max_new_docs: int = 1500,
                         x_admin_key: Optional[str] = Header(None)):
    """איסוף היסטורי לאחור (חלק אחד, resumable). רץ ברקע, מווסת."""
    _require_admin(x_admin_key)
    scheduler.add_job(lambda: _sales_backfill_job(days, max_new_docs), "date",
                      id="sales_backfill_manual",
                      run_date=datetime.now() + timedelta(seconds=1), replace_existing=True)
    return {"started": True, "days": days, "max_new_docs": max_new_docs}


# טיוטת הזמנה (order_plan) — רשימה שטוחה
class OrderLine(BaseModel):
    product_id: str
    name: Optional[str] = ""
    qty: int = 1
    supplier: Optional[str] = ""
    category: Optional[str] = ""
    kind: Optional[str] = ""


class OrderAdd(BaseModel):
    lines: list[OrderLine]


class OrderReplace(BaseModel):
    product_id: str
    lines: list[OrderLine]


@app.get("/api/admin/order-plan")
def admin_order_plan(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"lines": db.order_list(), "count": db.order_count()}


@app.post("/api/admin/order-plan")
def admin_order_add(body: OrderAdd, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"added": db.order_add([l.model_dump() for l in body.lines])}


@app.post("/api/admin/order-plan/replace")
def admin_order_replace(body: OrderReplace, x_admin_key: Optional[str] = Header(None)):
    """מחליף את שורת ההזמנה למוצר (עריכה/הסרה). lines ריק = הסרה."""
    _require_admin(x_admin_key)
    return {"count": db.order_replace_product(body.product_id, [l.model_dump() for l in body.lines])}


@app.delete("/api/admin/order-plan/{rid}")
def admin_order_delete(rid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"deleted": db.order_delete(rid)}


@app.post("/api/admin/order-plan/clear")
def admin_order_clear(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.order_clear()
    return {"ok": True}


# ──────────────────────────────────────────────────────────────
# 💬 WhatsApp (ConnectOp) — טאב הוואטסאפ של GreenOS. אדמין בלבד.
# ──────────────────────────────────────────────────────────────
class WaSend(BaseModel):
    phone: str
    text: str
    reply_to: str = ""       # wamid של הודעה לציטוט (reply) — נשלח דרך Meta ישיר
    reply_preview: str = ""


class WaTemplate(BaseModel):
    phone: str
    name: str = ""
    body: str


class WaFlag(BaseModel):
    phone: str
    value: bool = True


def _wa_guard(fn, *args, **kwargs):
    import wa
    try:
        return fn(*args, **kwargs)
    except wa.WaError as e:
        raise HTTPException(502, str(e))


def _wa_read_native() -> bool:
    """האם להציג שיחות מהחנות שלנו (wa_msg) במקום מקונקטופ. True אם: env
    WA_READ_NATIVE=1, או מצב cutover='live' (אז הכל native ממילא), או דגל ריצה
    wa_read_native=1 (הצצה ידנית לשיחות הבוט גם במצב בדיקה). הפיך מיידית."""
    if os.getenv("WA_READ_NATIVE", "0").strip().lower() in ("1", "true", "yes", "on"):
        return True
    try:
        import wa_bot
        if wa_bot.cutover_mode() == "live":
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        return (db.sales_state_get("wa_read_native") or "0").strip().lower() in ("1", "true", "on")
    except Exception:  # noqa: BLE001
        return False


@app.get("/api/admin/wa/conversations")
def wa_conversations(archived: int = 0, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    if _wa_read_native():
        convs = wa.list_conversations_native()
        if not archived:
            convs = [c for c in convs if not c.get("archived")]
        return {"conversations": convs, "source": "native"}
    return {"conversations": _wa_guard(wa.list_conversations,
                                       include_archived=bool(archived))}


@app.get("/api/admin/wa/thread/{phone}")
def wa_thread(phone: str, limit: int = 60, since: int = 0, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    if _wa_read_native():
        return wa.get_thread_native(phone, limit=min(limit, 200), since=max(0, int(since or 0)))
    return _wa_guard(wa.get_thread, phone, limit=min(limit, 200))


@app.get("/api/admin/wa/msg-search")
def wa_msg_search(q: str = "", phone: str = "", x_admin_key: Optional[str] = Header(None)):
    """חיפוש מלל בתוך ההודעות (26/10, אסי: "לקוחה טענה שהבטיחו לה מחיר — היה צריך לגלול") —
    בכל השיחות (phone ריק) או בשיחה אחת. מחזיר קטע סביב ההתאמה לתצוגה."""
    _require_admin(x_admin_key)
    rows = db.wa_msg_search(q, re.sub(r"\D", "", phone or ""), limit=80 if phone else 40)
    toks = db.wa_search_tokens(q)
    out = []
    for r in rows:
        txt = (r.get("text") or "").replace("\n", " ")
        low = txt.lower().replace("״", '"').replace(",", "")
        i = min([j for j in (low.find(w) for w in toks) if j >= 0] or [0])
        a0 = max(0, i - 40)
        out.append({"phone": r["phone"], "id": r.get("wamid"), "ts": r.get("ts") or 0, "direction": r.get("direction"),
                    "snippet": ("…" if a0 else "") + txt[a0:a0 + 140] + ("…" if len(txt) > a0 + 140 else "")})
    return {"results": out}


@app.get("/api/admin/wa/search-evidence")
def wa_search_evidence(since: int = 0, kw: str = "", limit: int = 500,
                       x_admin_key: Optional[str] = Header(None)):
    """חיפוש ראיות בהודעות נכנסות (אירוע התיוג): לפי זמן + מילות מפתח. קריאה-בלבד."""
    _require_admin(x_admin_key)
    default = ("מורן,טרסוב,פנגו,פישינג,עוקצ,רמאי,נוכל,השמצ,תיוג,סרטון,טיקטוק,ריל,"
               "משפיענית,מפרסמת,פרסמת,הונאה,הכפש,morantarasov,מורן טרסוב")
    kws = [k.strip() for k in (kw or default).split(",") if k.strip()]
    rows = db.wa_search_inbound(since, kws, limit)
    return {"count": len(rows), "since": since, "keywords": kws, "rows": rows}


def _bot_handoff_on(phone):
    """מענה אנושי → השתלטות אוטומטית: מסמן את השיחה 'agent' (הבוט משתתק) ומרענן
    חותמת. כך עצם השליחה הידנית מוציאה את הלקוח מהבוט, בלי ללחוץ כפתור."""
    try:
        from datetime import datetime, timezone
        prev = (db.bot_session_get(phone).get("data") or {}).get("note")
        # human=True → השיחה בטיפול אדם בפועל; הבוט יישאר שקט גם מחוץ לשעות (wa_bot)
        db.bot_session_set(str(phone), "agent",
                           {"note": prev or "מענה אנושי", "human": True,
                            "ts": datetime.now(timezone.utc).isoformat()})
    except Exception:  # noqa: BLE001
        pass


@app.post("/api/admin/wa/send")
def wa_send(body: WaSend, x_admin_key: Optional[str] = Header(None)):
    """מענה אנושי; אם מחוץ לחלון 24ש — מחזיר needs_template (לא שולח).
    עם reply_to — מענה מצוטט (reply אמיתי) דרך Meta ישיר.
    מענה ידני → הבוט מושתק אוטומטית לשיחה (השתלטות)."""
    _require_admin(x_admin_key)
    import wa
    _bot_handoff_on(body.phone)
    try:  # 🎓 מענה ידני = חומר למידה לאלה — הג'וב ירים את השיחה כשתירגע
        import time as _t
        db.sales_state_set(f"learn_pending:{_il_phone(body.phone)}", str(int(_t.time())))
    except Exception:  # noqa: BLE001
        pass
    if body.reply_to and wa.meta_direct_ready():
        return _wa_guard(wa.send_reply_quoted, body.phone, body.text,
                         body.reply_to, body.reply_preview)
    return _wa_guard(wa.send_reply, body.phone, body.text)


@app.post("/api/admin/wa/test-order-confirm")
def wa_test_order_confirm(phone: str, order: str, name: str = "בדיקה",
                          x_admin_key: Optional[str] = Header(None)):
    """בדיקה חד-פעמית: שולח את template 'הזמנה התקבלה' (order_update_1) למספר נתון,
    עם כפתור סטטוס דינמי לאותו order. ללא קשר לדגל WA_SEND_ORDER_CONFIRM."""
    _require_admin(x_admin_key)
    import wa
    wamid = wa.send_order_confirm(phone, name, order)
    return {"ok": True, "wamid": wamid, "phone": phone, "order": order}


@app.post("/api/admin/wa/test-status")
def wa_test_status(phone: str, order: str, name: str = "בדיקה",
                   template: str = "order_update_distribution",
                   x_admin_key: Optional[str] = Header(None)):
    """בדיקה: שולח template עדכון-סטטוס (ברירת מחדל order_update_distribution — עם
    כפתור 'קיבלתי את ההזמנה'). ללא קשר לדגל WA_SEND_STATUS_AUTO."""
    _require_admin(x_admin_key)
    import wa
    wamid = wa.send_status_template(phone, name, order, template)
    return {"ok": True, "wamid": wamid, "phone": phone, "order": order, "template": template}


@app.post("/api/admin/wa/test-review")
def wa_test_review(phone: str, order: str, name: str = "בדיקה",
                   x_admin_key: Optional[str] = Header(None)):
    """בדיקה: שולח את template חוות-הדעת (order_delivered_review_request). ללא דגל."""
    _require_admin(x_admin_key)
    import wa
    wamid = wa.send_review_template(phone, name, order)
    return {"ok": True, "wamid": wamid, "phone": phone, "order": order}


_CUTOVER_LABELS = {"off": "מצב בדיקה (רק whitelist → native, השאר קונקטופ)",
                   "live": "🟢 CUTOVER פעיל — כל הלקוחות לבוט ה-native",
                   "halt": "🔴 חירום — כל הלקוחות חזרה לקונקטופ"}


@app.get("/api/admin/wa/cutover")
def wa_cutover_get(x_admin_key: Optional[str] = Header(None)):
    """מצב ה-cutover הנוכחי (off/live/halt) + האם הטאב מציג שיחות native."""
    _require_admin(x_admin_key)
    mode = (db.sales_state_get("wa_cutover") or "off").strip().lower()
    return {"mode": mode, "label": _CUTOVER_LABELS.get(mode, mode),
            "read_native": _wa_read_native()}


@app.post("/api/wc/order-webhook")
async def wc_order_webhook(request: Request):
    """webhook מ-WooCommerce על יצירת הזמנה → שולח 'הזמנה התקבלה' **מיידית** ללקוח
    (במקום להמתין לסריקה כל 5 דק'). מאומת בחתימת WC; מאחורי אותו דגל ודדופ של
    הסריקה, אז אין כפילות. ping של WC (בלי number) — מתעלמים."""
    raw = await request.body()
    secret = (db.sales_state_get("wc_webhook_secret") or os.getenv("WC_WEBHOOK_SECRET", "")).strip()
    if secret:
        import base64
        import hashlib
        import hmac as _hmac
        sig = request.headers.get("x-wc-webhook-signature", "")
        expected = base64.b64encode(_hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
        if not _hmac.compare_digest(expected, sig or ""):
            raise HTTPException(401, "bad signature")
    try:
        order = json_mod.loads(raw)
    except Exception:  # noqa: BLE001
        return {"ok": True, "skip": "no-json"}
    if not isinstance(order, dict) or not order.get("number"):
        return {"ok": True, "skip": "ping-or-not-order"}
    # עדכון סטטוס מיידי — לכל שינוי סטטוס (בהפצה/מוכן לאיסוף/נק' מסירה), מגודר+דדופ
    try:
        _notify_order_status(order)
    except Exception as e:  # noqa: BLE001
        logger.warning("wc webhook status-notify failed: %s", e)
    # אישור 'הזמנה התקבלה' — רק הזמנות ששולמו (AUTO_TR_STATUSES, ברירת מחדל processing)
    paid = [s.strip() for s in os.getenv("AUTO_TR_STATUSES", "processing").split(",") if s.strip()]
    if order.get("status") in paid:
        try:
            import auto_transfer
            auto_transfer._send_order_confirm(order)   # מיידי (מאחורי דגל + דדופ)
        except Exception as e:  # noqa: BLE001
            logger.warning("wc order webhook confirm failed: %s", e)
    return {"ok": True, "order": order.get("number"), "status": order.get("status")}


@app.post("/api/admin/wa/active")
def wa_admin_active(x_admin_key: Optional[str] = Header(None)):
    """heartbeat: האדמין פעיל במערכת כרגע → push לטלפון מדוכא (כמו אפליקציה אמיתית)."""
    _require_admin(x_admin_key)
    import time as _t
    db.sales_state_set("admin_active_ts", str(_t.time()))
    return {"ok": True}


@app.post("/api/admin/wa/read-native")
def wa_read_native_set(on: int = 1, x_admin_key: Optional[str] = Header(None)):
    """מתג ידני: האם הטאב יציג שיחות מהבוט ה-native (wa_msg) במקום מקונקטופ.
    שימושי לניטור שיחות הבוט במצב בדיקה (במצב live זה אוטומטי)."""
    _require_admin(x_admin_key)
    db.sales_state_set("wa_read_native", "1" if on else "0")
    return {"ok": True, "read_native": _wa_read_native()}


@app.get("/api/admin/wa/bot-state/{phone}")
def wa_bot_state(phone: str, x_admin_key: Optional[str] = Header(None)):
    """מצב הבוט ללקוח — בעיקר אם הוא ב-handoff לנציג (הבוט שותק)."""
    _require_admin(x_admin_key)
    s = db.bot_session_get(phone)
    return {"phone": phone, "state": s.get("state"),
            "handoff": s.get("state") == "agent"}


@app.post("/api/admin/wa/bot-release")
def wa_bot_release(phone: str, x_admin_key: Optional[str] = Header(None)):
    """משחרר לקוח מ-handoff-לנציג בחזרה לבוט (מנקה את מצב 'agent' — הבוט יענה שוב)."""
    _require_admin(x_admin_key)
    db.bot_session_clear(phone)
    return {"ok": True, "phone": phone, "handoff": False}


@app.post("/api/admin/wa/bot-handoff")
def wa_bot_handoff(phone: str, on: int = 1, x_admin_key: Optional[str] = Header(None)):
    """מתג ידני: on=1 → משתיק את הבוט לשיחה (אדם משתלט); on=0 → מחזיר לבוט.
    כך אפשר להשתלט/לשחרר כל שיחה מהקונסולה, לא רק כשהלקוח לוחץ 'נציג'."""
    _require_admin(x_admin_key)
    if on:
        from datetime import datetime, timezone
        db.bot_session_set(phone, "agent",
                           {"note": "ידני (קונסולה)", "human": True,
                            "ts": datetime.now(timezone.utc).isoformat()})
    else:
        db.bot_session_clear(phone)
    s = db.bot_session_get(phone)
    return {"ok": True, "phone": phone, "handoff": s.get("state") == "agent"}


@app.post("/api/admin/wa/cutover")
def wa_cutover_set(mode: str, x_admin_key: Optional[str] = Header(None)):
    """החלפת מצב ה-cutover **מיידית** (נשמר ב-DB, בלי redeploy):
    live = כל הלקוחות לבוט ה-native (ה-cutoff); halt = חירום, הכל לקונקטופ;
    off = חזרה למצב בדיקה (רק whitelist native). מתריע לטלגרם בכל החלפה."""
    _require_admin(x_admin_key)
    mode = (mode or "").strip().lower()
    if mode not in ("off", "live", "halt"):
        raise HTTPException(400, "mode must be off | live | halt")
    prev = (db.sales_state_get("wa_cutover") or "off").strip().lower()
    db.sales_state_set("wa_cutover", mode)
    try:
        _tg_admin(f"🔀 <b>WA cutover</b>: {prev} → <b>{mode}</b>\n{_CUTOVER_LABELS.get(mode, mode)}")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "mode": mode, "prev": prev, "label": _CUTOVER_LABELS.get(mode, mode)}


@app.post("/api/admin/wa/send-template")
def wa_send_template(body: WaTemplate, x_admin_key: Optional[str] = Header(None)):
    """שליחה מחוץ לחלון: template מאושר new_message (שם, גוף בשורה אחת)."""
    _require_admin(x_admin_key)
    import wa
    return _wa_guard(wa.send_template, body.phone, body.name, body.body)


def _parse_schedule_at(at: str) -> int:
    """'HH:MM' → epoch של המופע הבא (היום, ואם עבר → מחר), שעון ישראל. גם
    'YYYY-MM-DD HH:MM' / ISO נתמכים."""
    from datetime import datetime as _dt, timedelta as _td
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cfg.TZ)
    except Exception:  # noqa: BLE001
        tz = None
    now = _dt.now(tz) if tz else _dt.now()
    s = str(at or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        tgt = now.replace(hour=min(int(m.group(1)), 23), minute=min(int(m.group(2)), 59),
                          second=0, microsecond=0)
        if tgt <= now:
            tgt = tgt + _td(days=1)
        return int(tgt.timestamp())
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = _dt.strptime(s, fmt)
            if tz:
                dt = dt.replace(tzinfo=tz)
            return int(dt.timestamp())
        except ValueError:
            continue
    raise HTTPException(400, "פורמט זמן לא תקין — השתמש ב-HH:MM או YYYY-MM-DD HH:MM")


@app.post("/api/admin/wa/schedule")
def wa_schedule(body: dict, x_admin_key: Optional[str] = Header(None),
                x_bridge_key: Optional[str] = Header(None)):
    """תזמון שליחת הודעה ללקוח לשעה עתידית (אלה משתמשת בזה כשאסי מבקש 'תזמני מענה
    ל-HH:MM'). body: {phone, text, at:'HH:MM'|datetime, name?}. worker שולח בזמן.
    מקבל מפתח אדמין **או** מפתח גשר (אלה על uri-bridge שאין לו ADMIN_PASSWORD)."""
    _require_admin_or_bridge(x_admin_key, x_bridge_key)
    phone = re.sub(r"\D", "", str(body.get("phone") or ""))
    if phone.startswith("0"):
        phone = "972" + phone[1:]
    text = str(body.get("text") or "").strip()
    if len(phone) < 11 or not text:
        raise HTTPException(400, "חסר טלפון תקין או טקסט")
    send_at = _parse_schedule_at(body.get("at"))
    _u = _current_user()   # תוזמן מהקונסולה ע"י משתמש מחובר → שמו; אחרת כמו קודם (אלה)
    sid = db.scheduled_send_add(phone, text, send_at, (_u or {}).get("name") or str(body.get("name") or "אלה"))
    from datetime import datetime as _dt3
    try:
        from zoneinfo import ZoneInfo as _ZI3
        when = _dt3.fromtimestamp(send_at, _ZI3(cfg.TZ)).strftime("%d/%m %H:%M")
    except Exception:  # noqa: BLE001
        when = _dt3.fromtimestamp(send_at).strftime("%d/%m %H:%M")
    try:
        _tg_admin(f"⏰ <b>מענה מתוזמן נקבע</b>\n{phone} · {when}\n{text[:220]}\n(מזהה {sid})")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "id": sid, "send_at": send_at, "when": when}


@app.get("/api/admin/wa/scheduled")
def wa_scheduled_list(x_admin_key: Optional[str] = Header(None),
                      x_bridge_key: Optional[str] = Header(None)):
    """רשימת מענים מתוזמנים שממתינים."""
    _require_admin_or_bridge(x_admin_key, x_bridge_key)
    return {"scheduled": db.scheduled_sends_pending()}


@app.delete("/api/admin/wa/scheduled/{sid}")
def wa_scheduled_cancel(sid: int, x_admin_key: Optional[str] = Header(None),
                        x_bridge_key: Optional[str] = Header(None)):
    """ביטול מענה מתוזמן שטרם נשלח."""
    _require_admin_or_bridge(x_admin_key, x_bridge_key)
    return {"cancelled": bool(db.scheduled_send_cancel(sid))}


@app.get("/api/admin/wa/flow-analysis")
def wa_flow_analysis(x_admin_key: Optional[str] = Header(None)):
    """ניתוח כל ההיסטוריה — לבניית הבוט ה-native על בסיס נתונים אמיתיים."""
    _require_admin(x_admin_key)
    return JSONResponse(db.wa_flow_stats(), headers={"Cache-Control": "no-store"})


@app.get("/api/admin/wa/flow-sample")
def wa_flow_sample(limit: int = 30, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return JSONResponse({"threads": db.wa_sample_threads(limit=limit)},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/admin/wa/archive-old")
def wa_archive_old(keep: int = 10, x_admin_key: Optional[str] = Header(None)):
    """מעביר לארכיון את כל השיחות חוץ מ-keep האחרונות של היום (שעון ישראל).
    אם יש פחות מ-keep שיחות היום — שומר את כל מה שיש היום."""
    _require_admin(x_admin_key)
    import wa
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(cfg.TZ)
    now = datetime.now(tz)
    today_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    convs = wa.list_conversations_native()           # ממוין לפי last_msg_ts יורד
    today = [c for c in convs if int(c.get("ts") or 0) >= today_start]
    keep_phones = [c["phone"] for c in today[:max(0, keep)]]
    res = db.wa_archive_all_except(keep_phones)
    logger.info("wa archive-old: kept %d (today), archived %d", res["kept"], res["archived"])
    return {"ok": True, "kept_phones": keep_phones, **res}


@app.post("/api/admin/wa/archive")
def wa_archive(body: WaFlag, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    return _wa_guard(wa.archive, body.phone, body.value)


@app.post("/api/admin/wa/human")
def wa_human(body: WaFlag, x_admin_key: Optional[str] = Header(None)):
    """מתג אנושי/בוט. ⚠️ עלול לשבור את ה-UI של ConnectOp אם פתוח במקביל."""
    _require_admin(x_admin_key)
    import wa
    return _wa_guard(wa.set_human, body.phone, body.value)


class WaTag(BaseModel):
    phone: str
    tag_id: str
    add: bool = True


class WaNote(BaseModel):
    phone: str
    text: str
    author: str = ""


@app.get("/api/admin/wa/contact/{phone}")
def wa_contact(phone: str, x_admin_key: Optional[str] = Header(None)):
    """כרטיס פונה: פרטי ConnectOp + תגיות + הזמנות אתר + הערות/מעקב שלנו."""
    _require_admin(x_admin_key)
    import wa
    return _wa_guard(wa.contact_card, phone)


@app.get("/api/admin/wa/search")
def wa_search(q: str = "", x_admin_key: Optional[str] = Header(None)):
    """חיפוש בכל אנשי הקשר (שם/טלפון/אימייל) — מעבר ל-200 השיחות האחרונות."""
    _require_admin(x_admin_key)
    import wa
    return {"conversations": _wa_guard(wa.search_conversations, q)}


@app.get("/api/admin/wa/media/{phone}")
def wa_media_gallery(phone: str, x_admin_key: Optional[str] = Header(None)):
    """גלריית מדיה מרוכזת: מהשיחה + מדיה שמורה שהועלתה ידנית (לפאנל פרטי פונה)."""
    _require_admin(x_admin_key)
    import wa
    saved = []
    for s in db.wa_saved_media_list(phone):
        key = f"sv:{s['id']}"
        saved.append({"id": s["id"], "type": (s.get("mime") or "").split("/")[0] or "file",
                      "url": f"/api/wa/media?wamid={key}&t={wa.media_token(key)}",
                      "caption": s.get("caption") or "", "author": s.get("author") or "",
                      "ts": s.get("created_at") or ""})
    return {"media": _wa_guard(wa.media_list, phone), "saved": saved}


@app.post("/api/admin/wa/media-save")
async def wa_media_save(request: Request, x_admin_key: Optional[str] = Header(None)):
    """שמירת קובץ לתיוק תחת הלקוח — בלי שליחה בוואטסאפ (מדיה שמורה)."""
    _require_admin(x_admin_key)
    form = await request.form()
    phone = str(form.get("phone") or "")
    caption = str(form.get("caption") or "")
    up = form.get("file")
    if not phone or up is None or isinstance(up, str):
        raise HTTPException(400, "phone + file required")
    content = await up.read()
    if not content:
        raise HTTPException(400, "קובץ ריק")
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(413, "קובץ גדול מדי (מקסימום 25MB)")
    mime = up.content_type or "application/octet-stream"
    sid = db.wa_saved_media_add(phone, mime, caption or (up.filename or ""), "GreenOS", content)
    return {"ok": True, "id": sid}


@app.delete("/api/admin/wa/media-save/{sid}")
def wa_media_save_del(sid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"deleted": db.wa_saved_media_delete(sid)}


@app.get("/api/admin/wa/tags")
def wa_tags(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    return {"tags": _wa_guard(wa.account_tags)}


@app.post("/api/admin/wa/tag")
def wa_tag(body: WaTag, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    return _wa_guard(wa.set_tag, body.phone, body.tag_id, body.add)


@app.post("/api/admin/wa/note")
def wa_note_add(body: WaNote, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    nid = db.wa_note_add(body.phone, body.text.strip(), body.author)
    return {"ok": True, "id": nid}


@app.delete("/api/admin/wa/note/{nid}")
def wa_note_del(nid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"deleted": db.wa_note_delete(nid)}


@app.post("/api/admin/wa/star")
def wa_star(body: WaFlag, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.wa_star_set(body.phone, body.value)
    return {"ok": True}


# ── שליחת קובץ (📎) — מעלה ל-WP media ושולח ללקוח ──
@app.post("/api/admin/wa/send-file")
async def wa_send_file(request: Request, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    form = await request.form()
    phone = str(form.get("phone") or "")
    caption = str(form.get("caption") or "")
    up = form.get("file")
    if not phone or up is None or isinstance(up, str):
        raise HTTPException(400, "phone + file required")
    content = await up.read()
    import wa
    _bot_handoff_on(phone)                 # שליחת קובץ ידנית → השתלטות (הבוט משתתק)
    return _wa_guard(wa.send_media, phone, up.filename or "file",
                     content, up.content_type or "", caption)


# ── תמונת פרופיל ידנית פר-לקוח (מטא לא חושפת תמונה אמיתית; נשמר אצלנו) ──
@app.post("/api/admin/wa/contact-pic/{phone}")
async def wa_contact_pic_upload(phone: str, request: Request, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    form = await request.form()
    up = form.get("file")
    if up is None or isinstance(up, str):
        raise HTTPException(400, "file required")
    content = await up.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(400, "תמונה גדולה מדי (מקס׳ 5MB)")
    mime = getattr(up, "content_type", "") or "image/jpeg"
    if not mime.startswith("image/"):
        raise HTTPException(400, "אפשר להעלות תמונה בלבד")
    db.wa_media_blob_set(f"cpic:{phone}", mime, content)
    import wa
    return {"ok": True, "pic": f"/api/admin/wa/contact-pic/{phone}?t={wa.media_token('cpic:' + phone)}"}


@app.get("/api/admin/wa/contact-pic/{phone}")
def wa_contact_pic_serve(phone: str, t: Optional[str] = None, x_admin_key: Optional[str] = Header(None)):
    import wa
    if not (t and wa.media_token(f"cpic:{phone}") == t):
        _require_admin(x_admin_key)
    blob = db.wa_media_blob_get(f"cpic:{phone}")
    if not blob:
        raise HTTPException(404, "אין תמונה")
    from fastapi.responses import Response
    return Response(blob[1], media_type=blob[0] or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.delete("/api/admin/wa/contact-pic/{phone}")
def wa_contact_pic_delete(phone: str, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.wa_media_blob_del(f"cpic:{phone}")
    return {"ok": True}


class TransferWaIn(BaseModel):
    phone: str
    from_name: str = ""
    lines: list = []


def _render_transfer_list_html(fname: str, lines: list) -> str:
    """עמוד ציבורי יפה של רשימת הליקוט (נשלח כקישור לעובד — תצוגה מלאה בכל מכשיר)."""
    import html as _h
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    lines = sorted(lines or [], key=lambda l: (l.get("to_branch") or 0, str(l.get("name") or "")))
    date = _dt.now(ZoneInfo(cfg.TZ)).strftime("%d.%m.%Y")
    total = sum(int(l.get("qty") or 0) for l in lines)
    to_names = list(dict.fromkeys([l.get("to_name") for l in lines if l.get("to_name")]))
    to_lbl = to_names[0] if len(to_names) == 1 else f"{len(to_names)} סניפים"

    def esc(s):
        return _h.escape(str(s if s is not None else ""))
    rows = ""
    for l in lines:
        clr = (f' <span style="display:inline-block;font-size:12px;font-weight:700;padding:1px 9px;'
               f'border-radius:999px;background:#eef2ff;color:#3730a3;margin-inline-start:6px">🎨 {esc(l.get("color"))}</span>'
               if l.get("color") else "")
        rows += (f'<tr><td class="nm">{esc(l.get("name"))}{clr}</td>'
                 f'<td class="sku">{esc(l.get("product_id"))}</td>'
                 f'<td class="q">{esc(l.get("qty"))}</td>'
                 f'<td class="to">{esc(l.get("to_name"))}</td></tr>')
        if (l.get("note") or "").strip():
            rows += (f'<tr><td colspan="4" style="background:#fff7ed;color:#9a3412;'
                     f'font-weight:700;font-size:14px;padding:9px 16px;border-bottom:1px solid #eef1f6">'
                     f'📝 {esc(l.get("note"))}</td></tr>')
    to_html = (f' <span style="color:#2563eb;font-weight:700">← ל{esc(to_lbl)}</span>' if to_names else "")
    return f"""<!doctype html><html dir="rtl" lang="he"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>בקשת העברה — {esc(fname)}</title>
<style>
 *{{box-sizing:border-box}} body{{margin:0;background:#eef1f6;font-family:-apple-system,Segoe UI,Roboto,Arial,"Heebo",sans-serif;padding:18px;color:#18222f}}
 .card{{max-width:680px;margin:0 auto;background:#fff;border-radius:18px;overflow:hidden;box-shadow:0 6px 30px rgba(0,0,0,.12)}}
 .top{{background:#2563eb;color:#fff;padding:18px 22px;display:flex;align-items:center;justify-content:space-between}}
 .top .logo{{font-size:20px;font-weight:800}} .top .ttl{{font-size:15px;opacity:.95}}
 .meta{{display:flex;justify-content:space-between;align-items:center;padding:16px 22px;font-size:17px;border-bottom:2px solid #eef1f6}}
 .meta b{{font-size:20px}} .meta .date{{color:#5e6b7d;font-size:15px}}
 table{{width:100%;border-collapse:collapse}}
 th,td{{padding:13px 16px;text-align:right;border-bottom:1px solid #eef1f6;font-size:15px}}
 th{{background:#f5f7fb;color:#5e6b7d;font-size:13px;font-weight:700}}
 td.nm{{font-weight:600}} td.sku{{font-family:monospace;direction:ltr;text-align:right;color:#5e6b7d;font-size:13px}}
 td.q{{font-weight:800;font-size:18px;text-align:center}} td.to{{font-weight:700;color:#2563eb}}
 tbody tr:nth-child(even){{background:#fafbfd}}
 .total{{padding:14px 22px;font-weight:700;background:#f5f7fb;text-align:center}}
 .foot{{padding:10px;text-align:center;color:#9aa6b6;font-size:12px}}
</style></head><body>
<div class="card">
  <div class="top"><div class="logo">📦 Green Mobile</div><div class="ttl">בקשת העברת מלאי</div></div>
  <div class="meta"><div>מסניף <b>{esc(fname)}</b>{to_html}</div><div class="date">{date}</div></div>
  <table><thead><tr><th>מוצר</th><th>מק״ט</th><th>כמות</th><th>לסניף</th></tr></thead><tbody>{rows}</tbody></table>
  <div class="total">סה״כ {len(lines)} שורות · {total} יחידות</div>
  <div class="foot">קליטת העברות — Green Mobile</div>
</div></body></html>"""


@app.get("/tl/{tid}")
def transfer_list_page(tid: str):
    """עמוד ציבורי של רשימת ליקוט (לפי token). נשלח לעובד כקישור."""
    import json as _json
    raw = db.sales_state_get(f"tlist:{tid}")
    if not raw:
        raise HTTPException(404, "הרשימה לא נמצאה או פגה תוקף")
    try:
        data = _json.loads(raw)
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "שגיאה בטעינת הרשימה")
    from fastapi.responses import HTMLResponse
    return HTMLResponse(_render_transfer_list_html(data.get("from_name", ""), data.get("lines", [])))


# ── דייג'סט בוקר יומי (סקירת היום): סטטיסטיקות תפעול + קישור לעמוד מעוצב ──
_DIGEST_ACK_TOK = {"תודה", "רבה", "הבנתי", "מעולה", "אוקיי", "אוקי", "סבבה", "מצוין",
                   "מצויין", "יופי", "ברור", "אחלה", "מושלם", "נהדר", "תודהה", "סחתיין",
                   "ok", "okay", "thanks", "thank", "you", "great", "perfect", "👍", "🙏", "🙏🏼"}


def _digest_is_ack(text: str) -> bool:
    """הודעת סגירה/תודה (לא 'ממתין לנציג') — מכילה מילת תודה/אישור והיא קצרה, או רק
    אימוג'י/סימנים. תופס 'תודה', '👍', 'Thank you', 'תודה אסי' — שיחות שכבר נענו."""
    import re as _re
    s = _re.sub(r"[!.,?\s‎‏‫‬]+", " ", (text or "")).strip()
    if not s:
        return True
    words = s.split()
    return len(words) <= 4 and any(w in _DIGEST_ACK_TOK for w in words)


_CHECKING_PHRASES = ("בודק עבורך", "בודקת עבורך", "כמה רגעים, בודק", "כמה רגעים בודק")
_FRUSTR_WORDS = ("הלו", "מישהו", "תענו", "כבר אמרתי", "כבר כתבתי", "מה קורה",
                 "אתם שם", "אתם פה", "בבקשה תענו", "מי שם", "אין מענה")


def _failed_conversations() -> list:
    """שיחות שדורשות בדיקה — 3 סיגנלים, לפי עדיפות:
    🔴 dropped  — הבוט הבטיח 'בודק עבורך' וההודעה הזו האחרונה >10 דק' בלי מענה (כמו Rotem).
    🟠 frustrated — הלקוח כתב מילות תסכול ועדיין ממתין.
    🟠 waiting  — שיחה במצב נציג שממתינה למענה אנושי (לא הודעת תודה)."""
    import time as _t
    now = _t.time()
    out = []
    try:
        import wa as _wa
        for c in _wa.list_conversations_native(limit=400):
            if c.get("archived"):
                continue
            last = c.get("last_msg") or ""
            ts = c.get("ts") or 0
            ph, nm = c.get("phone"), c.get("name")
            if (not c.get("unread")) and ts and (now - ts > 600) \
                    and any(p in last for p in _CHECKING_PHRASES):
                out.append({"phone": ph, "name": nm, "type": "dropped", "last": last[:50], "ts": ts})
            elif c.get("unread") and any(w in last for w in _FRUSTR_WORDS):
                out.append({"phone": ph, "name": nm, "type": "frustrated", "last": last[:50]})
            elif c.get("unread") and c.get("handoff") and not _digest_is_ack(last):
                out.append({"phone": ph, "name": nm, "type": "waiting", "last": last[:50]})
    except Exception:  # noqa: BLE001
        pass
    # מסדרים לפי חומרה: dropped → frustrated → waiting
    order = {"dropped": 0, "frustrated": 1, "waiting": 2}
    out.sort(key=lambda x: order.get(x["type"], 9))
    return out


@app.get("/api/admin/wa/failed-sends")
def admin_wa_failed_sends(days: int = 7, x_admin_key: Optional[str] = Header(None)):
    """הודעות שנכשלו במסירה ממטא + סיבה (code · title). err ריק = נכשל לפני שהוספנו לכידת סיבה."""
    _require_admin(x_admin_key)
    rows = db.wa_failed_sends(days)
    return {"count": len(rows), "items": rows}


@app.get("/api/admin/wa/failures")
def admin_wa_failures(x_admin_key: Optional[str] = Header(None)):
    """שיחות שדורשות בדיקה (כשלים): dropped/frustrated/waiting."""
    _require_admin(x_admin_key)
    f = _failed_conversations()
    by = {}
    for x in f:
        by[x["type"]] = by.get(x["type"], 0) + 1
    return {"count": len(f), "by_type": by, "items": f}


def _digest_token() -> str:
    t = db.sales_state_get("digest_token")
    if not t:
        import secrets as _s
        t = _s.token_urlsafe(12)
        db.sales_state_set("digest_token", t)
    return t


def _digest_data() -> dict:
    """אוסף את מספרי הסקירה היומית מכל המקורות (עמיד לכשלים — None/[] אם מקור נופל)."""
    import json as _j
    out = {}
    try:
        import alerts as _al
        rows = db.list_all_transfers(include_received_days=2)
        pend = [t for t in rows if t.get("status") not in ("received", "closed")]
        overdue = sum(1 for t in pend if _al._age_hours(t) >= cfg.RECEIVE_ESCALATE_HOURS)
        out["transfers"] = {"overdue": overdue, "pending": len(pend)}
    except Exception:  # noqa: BLE001
        out["transfers"] = {"overdue": "?", "pending": "?"}
    try:
        # קריטי = פריטים **סריאליים** (מכשירים) שלא מאוזנים — לא אביזרים זולים
        out["rebalance"] = sum(1 for it in db.rebalance_list() if it.get("kind") == "serial")
    except Exception:  # noqa: BLE001
        out["rebalance"] = "?"
    try:
        oos = _j.loads(db.sales_state_get("order_oos_list") or "[]")
        unm = _j.loads(db.sales_state_get("order_unmatched_list") or "[]")
        out["orders"] = {"oos": len(oos), "unmatched": len(unm)}
        out["oos_detail"] = [{"number": x.get("number"), "item": x.get("item"),
                              "partial": bool(x.get("partial"))} for x in oos[:30]]
    except Exception:  # noqa: BLE001
        out["orders"] = {"oos": "?", "unmatched": "?"}
    try:
        # רק שיחות שבמצב **נציג** (ביקשו אדם) **וגם** ממתינות למענה (ההודעה האחרונה
        # מהלקוח). תהליכי בוט/סטטוס/תיקון נחשבים נענו — לא נספרים.
        import wa as _wa
        agent = {str(p) for p in db.bot_handoff_phones(48)}
        waiting = [c for c in _wa.list_conversations_native(limit=400)
                   if c.get("unread") and str(c.get("phone")) in agent
                   and not _digest_is_ack(c.get("last_text") or c.get("last_msg") or "")]
        out["wa_unanswered"] = len(waiting)
        out["wa_waiting"] = [{"phone": c.get("phone"), "name": c.get("name") or "",
                              "last": (c.get("last_text") or c.get("last_msg") or "")[:45]}
                             for c in waiting[:25]]
    except Exception:  # noqa: BLE001
        out["wa_unanswered"] = "?"
    try:
        from zoneinfo import ZoneInfo as _ZI
        today = datetime.now(_ZI(cfg.TZ)).strftime("%Y-%m-%d")
        tok = os.getenv("STOCK_WATCHER_TOKEN", "").strip()
        swurl = os.getenv("STOCK_WATCHER_URL", "https://uri-stock-watcher.onrender.com").rstrip("/")
        rems = []
        if tok:
            import requests as _rq
            r = _rq.get(f"{swurl}/reminders", headers={"Authorization": f"Bearer {tok}"}, timeout=12)
            for it in (r.json().get("items") or []):
                if str(it.get("due_at_il", "")).startswith(today):
                    rems.append(it)
        out["reminders"] = rems
    except Exception:  # noqa: BLE001
        out["reminders"] = []
    return out


def _render_digest_html(d: dict) -> str:
    import html as _h
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    now = _dt.now(_ZI(cfg.TZ))
    days = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]
    date_lbl = f"{days[now.weekday()]} · {now.strftime('%d.%m.%Y')}"

    def esc(s):
        return _h.escape(str(s if s is not None else ""))

    def chip(txt, kind):
        bg = {"red": "#fcebeb", "amber": "#faeeda", "green": "#eaf3de",
              "blue": "#e6f1fb"}[kind]
        cl = {"red": "#a32d2d", "amber": "#854f0b", "green": "#3b6d11",
              "blue": "#185fa5"}[kind]
        return (f'<span style="background:{bg};color:{cl};font-size:13px;font-weight:700;'
                f'padding:3px 11px;border-radius:999px;white-space:nowrap">{esc(txt)}</span>')

    def row(icon, label, chips):
        return (f'<div style="display:flex;align-items:center;justify-content:space-between;'
                f'padding:14px 20px;border-bottom:1px solid #eef1f6;gap:10px">'
                f'<span style="display:flex;align-items:center;gap:10px;font-size:16px;font-weight:600">'
                f'<span style="font-size:19px">{icon}</span>{esc(label)}</span>'
                f'<span style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-start">{chips}</span></div>')

    tr = d.get("transfers") or {}
    od = (tr.get("overdue") or 0)
    rows_html = row("📦", "העברות",
                    chip(f"{tr.get('overdue', 0)} באיחור", "red" if od else "green")
                    + chip(f"{tr.get('pending', 0)} לקליטה", "amber"))
    rb = d.get("rebalance", 0)
    rows_html += row("⚖️", "איזון מלאי", chip(f"{rb} מכשירים לאיזון", "amber" if rb else "green"))
    od2 = d.get("orders") or {}
    rows_html += row("🛒", "הזמנות אתר",
                     chip(f"{od2.get('oos', 0)} חסר בספק", "red" if (od2.get('oos') or 0) else "green")
                     + chip(f"{od2.get('unmatched', 0)} ללא מק\"ט", "amber" if (od2.get('unmatched') or 0) else "green"))
    wa = d.get("wa_unanswered", 0)
    wlist = d.get("wa_waiting") or []
    wa_chip = chip(f"{wa} ממתינים לנציג", "amber" if (wa and wa != '?') else "green")
    if wlist:
        items = "".join(
            f'<div style="padding:9px 20px;border-top:1px solid #f1f4f8;font-size:14px">'
            f'<b>{esc(c.get("name") or c.get("phone"))}</b>'
            f'<span style="color:#5e6b7d"> · {esc(c.get("last") or "")}</span></div>'
            for c in wlist)
        rows_html += (
            '<details style="border-bottom:1px solid #eef1f6"><summary style="display:flex;'
            'align-items:center;justify-content:space-between;padding:14px 20px;gap:10px;cursor:pointer">'
            '<span style="display:flex;align-items:center;gap:8px;font-size:16px;font-weight:600">'
            '<span style="font-size:19px">💬</span>וואטסאפ'
            '<span style="color:#9aa5b1;font-size:12px">▾ הצג</span></span>'
            f'{wa_chip}</summary><div style="background:#fafbfc">{items}</div></details>')
    else:
        rows_html += row("💬", "וואטסאפ", wa_chip)

    rems = d.get("reminders") or []
    rem_html = ""
    if rems:
        items = "".join(
            f'<div style="padding:11px 20px;border-bottom:1px solid #eef1f6;font-size:15px">'
            f'<b style="color:#1d4ed8">{esc((r.get("due_at_il") or "")[-5:])}</b> · '
            f'{esc(r.get("context") or "תזכורת")}'
            + (f' · <span style="color:#5e6b7d">{esc(r.get("customer_name"))}</span>'
               if r.get("customer_name") and r.get("customer_name") != "NA" else "")
            + '</div>'
            for r in rems)
        rem_html = ('<div style="font-size:13px;font-weight:700;color:#5e6b7d;padding:14px 20px 6px">'
                    f'⏰ תזכורות אישיות להיום ({len(rems)})</div>' + items)

    return f"""<!doctype html><html dir="rtl" lang="he"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>סקירת היום — Green Mobile</title>
<style>
 *{{box-sizing:border-box}} body{{margin:0;background:#eef1f6;font-family:-apple-system,Segoe UI,Roboto,Arial,"Heebo",sans-serif;padding:18px;color:#18222f}}
 .card{{max-width:560px;margin:0 auto;background:#fff;border-radius:18px;overflow:hidden;box-shadow:0 6px 30px rgba(0,0,0,.12)}}
 .top{{background:#1d4ed8;color:#fff;padding:18px 22px;display:flex;align-items:center;justify-content:space-between}}
 .top .ttl{{font-size:18px;font-weight:800}} .top .date{{color:#bfdbfe;font-size:14px}}
 summary{{list-style:none}} summary::-webkit-details-marker{{display:none}}
</style></head><body>
<div class="card">
  <div class="top"><span class="ttl">☀️ בוקר טוב · סקירת היום</span><span class="date">{esc(date_lbl)}</span></div>
  <div>{rows_html}</div>
  {rem_html}
  <div style="padding:14px 20px;text-align:center;color:#9aa5b1;font-size:12px;border-top:1px solid #eef1f6">Green Mobile · GreenOS</div>
</div></body></html>"""


@app.get("/digest/{token}")
def digest_page(token: str):
    if token != _digest_token():
        raise HTTPException(404, "not found")
    from fastapi.responses import HTMLResponse
    return HTMLResponse(_render_digest_html(_digest_data()))


@app.get("/api/admin/digest")
def admin_digest(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"data": _digest_data(), "url": f"/digest/{_digest_token()}"}


def _removals_adoption(days: int = 1) -> dict:
    """כמה מההורדות שנרשמו בקופה נעשו דרך GreenOS, וכמה מסביב למערכת.

    ⚠️ למה זה נמדד: 16-24/08/2026 נרשמו בקופה 35 תעודות הורדה, מתוכן **2**
    דרך GreenOS — כלומר הצינור עבד ואף אחד לא השתמש בו, ואיש לא ידע.
    אימוץ שלא נמדד לא קורה, והמעקב הזה הוא מה שיגיד אם ההדרכה תפסה."""
    from datetime import date, timedelta
    try:
        since = (date.today() - timedelta(days=max(0, days - 1))).isoformat()
        rows = db.removals_list(since) or []
        ops = {str(r.get("op_id")) for r in rows if r.get("op_id")}
        docs = {str(x.get("pos_doc_no")) for x in (db.pos_removals_list(limit=200) or [])
                if x.get("pos_doc_no")}
        via = len([o for o in ops if o in docs])
        return {"total": len(ops), "via_greenos": via, "manual": len(ops) - via}
    except Exception as e:  # noqa: BLE001
        logger.warning("removals adoption failed: %s", e)
        return {}


def _morning_digest_job():
    """דייג'סט בוקר לטלגרם — כותרות + קישור לעמוד המעוצב (09:45 שעון ישראל)."""
    try:
        d = _digest_data()
        base = (os.getenv("PUBLIC_BASE_URL") or os.getenv("URI_BRIDGE_BASE")
                or "https://gm-transfers.onrender.com").rstrip("/")
        url = f"{base}/digest/{_digest_token()}"
        tr = d.get("transfers") or {}
        od = d.get("orders") or {}
        msg = ["☀️ <b>בוקר טוב · סקירת היום</b>", "",
               f"📦 העברות: {tr.get('overdue', 0)} באיחור · {tr.get('pending', 0)} לקליטה",
               f"⚖️ איזון מלאי: {d.get('rebalance', 0)} מכשירים לאיזון",
               f"🛒 הזמנות אתר: {od.get('oos', 0)} חסר בספק · {od.get('unmatched', 0)} ללא מק\"ט",
               f"💬 וואטסאפ: {d.get('wa_unanswered', 0)} ממתינים לנציג"]
        ad = _removals_adoption(days=1)
        if ad.get("total"):
            msg.append("📉 הורדות מלאי אתמול: %d בקופה · %d דרך GreenOS%s"
                       % (ad["total"], ad["via_greenos"],
                          (" · ⚠️ %d ידניות" % ad["manual"]) if ad.get("manual") else " ✓"))
        rems = d.get("reminders") or []
        if rems:
            msg.append(f"⏰ תזכורות להיום: {len(rems)}")
        msg.append(f"\n🔗 {url}")
        import alerts as _al
        chat = os.getenv("TELEGRAM_TASKS_CHAT_ID") or os.getenv("TELEGRAM_ADMIN_CHAT", "448181407")
        _al._send(chat, "\n".join(msg))
        logger.info("morning digest sent")
    except Exception as e:  # noqa: BLE001
        logger.warning("morning digest job failed: %s", e)


@app.post("/api/admin/digest/send-now")
def admin_digest_send_now(x_admin_key: Optional[str] = Header(None)):
    """שליחת הדייג'סט עכשיו (לבדיקה)."""
    _require_admin(x_admin_key)
    _morning_digest_job()
    return {"sent": True, "url": f"/digest/{_digest_token()}"}


@app.post("/api/admin/dvir-tasks/run")
def admin_dvir_tasks_run(job: str = "number", x_admin_key: Optional[str] = Header(None)):
    """הרצה ידנית של מספור משימות / סיכום יומי (לבדיקה). job=number|summary."""
    _require_admin(x_admin_key)
    import dvir_tasks
    if job == "summary":
        return {"job": "summary", "open_tasks": dvir_tasks.run_summary()}
    return {"job": "number", "numbered": dvir_tasks.run_numberer()}


@app.post("/api/transfer/send-wa")
def transfer_send_wa(body: TransferWaIn, x_admin_key: Optional[str] = Header(None),
                     x_device_token: Optional[str] = Header(None)):
    """שולח לעובד הודעת וואטסאפ קצרה עם **קישור** לעמוד רשימת הליקוט המעוצב. ההודעה
    קצרה — נכנסת גם בתבנית מאושרת (אם העובד מחוץ לחלון 24ש), כך שתמיד מגיעה."""
    _require_admin_or_device(x_admin_key, x_device_token)
    import wa
    import json as _json
    import secrets as _secrets
    phone = _il_phone(body.phone)
    if len(phone) < 11:
        raise HTTPException(400, "מספר טלפון לא תקין")
    lines = body.lines or []
    if not lines:
        raise HTTPException(400, "רשימה ריקה")
    tid = _secrets.token_urlsafe(9)
    db.sales_state_set(f"tlist:{tid}", _json.dumps({"from_name": body.from_name, "lines": lines},
                                                   ensure_ascii=False))
    base = (os.getenv("PUBLIC_BASE_URL") or os.getenv("URI_BRIDGE_BASE")
            or "https://gm-transfers.onrender.com").rstrip("/")
    url = f"{base}/tl/{tid}"
    to_names = list(dict.fromkeys([l.get("to_name") for l in lines if l.get("to_name")]))
    to_lbl = to_names[0] if len(to_names) == 1 else f"{len(to_names)} סניפים"
    total = sum(int(l.get("qty") or 0) for l in lines)
    msg = (f"📦 בקשת העברת מלאי לליקוט\nמסניף {body.from_name} ← ל{to_lbl}\n"
           f"{len(lines)} שורות · {total} יחידות\n\n👈 לרשימה המלאה:\n{url}")
    # ⚠️ wa.send_text לא בודק חלון 24ש: Meta מקבל טקסט חופשי מחוץ לחלון (מחזיר wamid)
    # ואז מכשיל אותו אסינכרונית (131047) — לכן ה-except לתבנית לא נתפס וההודעה לא
    # נמסרת. בודקים את החלון *מראש*: מחוץ לחלון → ישר תבנית מאושרת (תמיד מגיעה).
    try:
        _win = wa._window_for(phone)
    except Exception:  # noqa: BLE001
        _win = None
    in_window = bool(_win and _win.get("in_window"))   # לא ידוע → תבנית (בטוח; העובד בד"כ מחוץ לחלון)
    if in_window:
        try:
            wa.send_text(phone, msg)
            return {"sent": True, "via": "text", "url": url}
        except wa.WaError as e:
            logger.info("transfer send-wa text failed (%s), trying template: %s", phone, e)
    try:
        wa.send_template(phone, "צוות גרין מובייל", msg)
        return {"sent": True, "via": "template", "url": url}
    except wa.WaError as e2:
        logger.warning("transfer send-wa template failed (%s): %s", phone, e2)
        return {"sent": False, "error": str(e2)[:150]}


# ── תשובות מוכנות (⚡ canned replies) — מנוהלות ב-GreenOS ──
class WaCanned(BaseModel):
    title: str
    text: str


@app.get("/api/admin/wa/canned")
def wa_canned(x_admin_key: Optional[str] = Header(None)):
    """שלנו (ניתנות לעריכה) + התשובות השמורות של ConnectOp (read-only)."""
    _require_admin(x_admin_key)
    import wa
    try:
        connectop = wa.saved_replies()
    except Exception:  # noqa: BLE001
        connectop = []
    return {"items": db.wa_canned_list(), "connectop": connectop}


@app.get("/api/admin/wa/templates")
def wa_templates_list(x_admin_key: Optional[str] = Header(None)):
    """תבניות WhatsApp מאושרות-מטא (לשליחה מחוץ לחלון 24ש)."""
    _require_admin(x_admin_key)
    import wa
    return {"templates": _wa_guard(wa.wa_templates)}


class WaTplSend(BaseModel):
    phone: str
    template_id: str
    params: list = []


@app.post("/api/admin/wa/send-wa-template")
def wa_send_wa_template(body: WaTplSend, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa
    return _wa_guard(wa.send_wa_template, body.phone, body.template_id, body.params)


@app.post("/api/admin/wa/canned")
def wa_canned_add(body: WaCanned, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    db.wa_canned_add(body.title.strip(), body.text.strip())
    return {"items": db.wa_canned_list()}


@app.delete("/api/admin/wa/canned/{cid}")
def wa_canned_del(cid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"deleted": db.wa_canned_delete(cid)}


# ── ✨ אורי בתוך הוואטסאפ — תור משימות לגשר על המק של אסי (חיוב Max, לא API) ──
URI_BRIDGE_KEY = os.getenv("URI_BRIDGE_KEY", "")


def _require_bridge(x_bridge_key: Optional[str]):
    if not URI_BRIDGE_KEY or (x_bridge_key or "") != URI_BRIDGE_KEY:
        raise HTTPException(401, "bridge key required")


class UriAsk(BaseModel):
    phone: str
    question: str


class UriAnswer(BaseModel):
    id: int
    answer: str
    status: str = "done"
    reason: str = ""     # ⛔ סיבת הכשל — לאבחון בלבד, לעולם לא ללקוח


@app.post("/api/admin/wa/uri/ask")
def uri_ask(body: UriAsk, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    q = body.question.strip()
    if not q:
        raise HTTPException(400, "empty question")
    jid = db.uri_job_add(body.phone, q)
    return {"id": jid}


@app.get("/api/admin/wa/uri/job/{jid}")
def uri_job(jid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    j = db.uri_job_get(jid)
    if not j:
        raise HTTPException(404, "job not found")
    return {"status": j["status"], "answer": j.get("answer")}


@app.get("/api/admin/wa/uri/history")
def uri_history(phone: str = "", x_admin_key: Optional[str] = Header(None)):
    """היסטוריית השיחה עם אורי לשיחה (טלפון) — להמשכיות בין מכשירים.
    מחזיר רשימת jobs שנענו (question+answer+status) מהישן לחדש; הצד-לקוח
    מפענח [DRAFT] כמו ב-poll הרגיל ובונה את חוט השיחה."""
    _require_admin(x_admin_key)
    rows = db.uri_history(phone)
    return JSONResponse({"jobs": rows}, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/uri/failures")
def uri_failures(hours: int = 24, x_admin_key: Optional[str] = Header(None)):
    """כמה פעמים אלה נכשלה בחלון נתון, ואילו שאלות נפלו. קריאה בלבד."""
    _require_admin(x_admin_key)
    return db.uri_job_stats(hours)


@app.get("/api/admin/wa/uri/status")
def uri_status(x_admin_key: Optional[str] = Header(None)):
    """האם גשר אורי (שירות uri-bridge ב-Render) חי. heartbeat נשלח גם ע"י thread נפרד
    בגשר (כל 60ש) ולא רק בעת משיכת jobs — כך job ארוך (3 דק') לא יגרום ל'לא מחובר' שקרי."""
    _require_admin(x_admin_key)
    last = db.sales_state_get("uri_bridge_ping")
    alive = False
    if last:
        try:
            t = datetime.fromisoformat(str(last))
            alive = (datetime.now(t.tzinfo) - t).total_seconds() < 150
        except Exception:  # noqa: BLE001
            pass
    return {"alive": alive, "last_ping": last}


@app.get("/api/uri-bridge/jobs")
def bridge_jobs(x_bridge_key: Optional[str] = Header(None)):
    _require_bridge(x_bridge_key)
    db.sales_state_set("uri_bridge_ping", db.now_iso())
    db.uri_jobs_requeue_stuck()
    return {"jobs": db.uri_jobs_pending()}


# ── בריף בוקר יומי (רץ על גשר uri-bridge ב-Render, מייל לאסי 07:00) ──────────
@app.get("/api/uri-bridge/brief-context")
def bridge_brief_context(x_bridge_key: Optional[str] = Header(None)):
    """הקשר לבריף הבוקר: מתי נשלח לאחרונה + kick ידני + מצב העברות מ-GreenOS —
    כך שהגשר לא צריך מפתח אדמין."""
    _require_bridge(x_bridge_key)
    plan = db.plan_list()
    oldest = min((ln.get("created_at") or "" for ln in plan), default="")
    return {
        "last_sent": db.sales_state_get("daily_brief_sent") or "",
        "last_result": db.sales_state_get("daily_brief_last") or "",
        "kick": bool(db.sales_state_get("daily_brief_kick")),
        "transfers": db.stats(),
        "plan_pending": {"count": len(plan), "oldest": oldest,
                         "items": [{"name": ln.get("name") or ln.get("product_id"),
                                    "from": cfg.branch_name(ln.get("from_branch")),
                                    "to": cfg.branch_name(ln.get("to_branch")),
                                    "created_at": ln.get("created_at")} for ln in plan[:8]]},
    }


class BriefStatus(BaseModel):
    sent_date: str      # YYYY-MM-DD (שעון ישראל)
    result: str = ""    # זנב פלט הריצה — תצפית מרחוק על הצלחה/כשל


@app.post("/api/uri-bridge/brief-status")
def bridge_brief_status(body: BriefStatus, x_bridge_key: Optional[str] = Header(None)):
    _require_bridge(x_bridge_key)
    db.sales_state_set("daily_brief_sent", body.sent_date.strip()[:10])
    db.sales_state_set("daily_brief_kick", "")
    if body.result:
        db.sales_state_set("daily_brief_last", body.result.strip()[:1500])
    return {"ok": True}


@app.post("/api/admin/brief/send-now")
def admin_brief_kick(x_admin_key: Optional[str] = Header(None)):
    """הפעלת בריף בוקר מיידית (בדיקות / 'שלח לי עכשיו') — הגשר קולט תוך ~5 דק'."""
    _require_admin(x_admin_key)
    db.sales_state_set("daily_brief_kick", "1")
    return {"ok": True, "note": "הגשר ירים את הבריף בסבב הבא (עד ~5 דק')"}


@app.post("/api/uri-bridge/ping")
def bridge_ping(x_bridge_key: Optional[str] = Header(None)):
    """heartbeat קליל — נקרא ע"י thread נפרד בגשר כל 60ש, כך שהמצב 'חי' נשמר גם בזמן
    job ארוך שחוסם את לולאת ה-jobs."""
    _require_bridge(x_bridge_key)
    db.sales_state_set("uri_bridge_ping", db.now_iso())
    return {"ok": True}


@app.get("/api/uri-bridge/thread/{phone}")
def bridge_thread(phone: str, limit: int = 8, x_bridge_key: Optional[str] = Header(None)):
    """הקשר השיחה מהחנות הנייטיב (wa_msg) — כולל את הודעות הבוט/אורי עצמן (שנשלחות
    דרך מטא ולכן חסרות בקונקטופ). זה מה שנותן לאורי המשכיות לשאלות שהוא עצמו שאל."""
    _require_bridge(x_bridge_key)
    import wa
    try:
        msgs = (wa.get_thread_native(phone, limit=max(2, min(int(limit or 8), 20)))
                or {}).get("messages", [])
    except Exception:  # noqa: BLE001
        msgs = []
    lines = []
    for m in (msgs or [])[-int(limit or 8):]:
        t = (m.get("text") or "").strip()
        if not t:
            continue
        who = "לקוח" if m.get("direction") == "in" else "אורי (אנחנו)"
        lines.append(f"{who}: {t}")
    return {"thread": "\n".join(lines)}


@app.get("/api/uri-bridge/search")
def bridge_search(q: str = "", limit: int = 8, x_bridge_key: Optional[str] = Header(None)):
    """חיפוש מוצרים לאורי (מסלול הבוט המהיר) — כך שלא יהיה תלוי רק במועמדים שהוזרקו.
    מחזיר שם/מחיר/מלאי/קישור, מדורג כמו מנוע החיפוש של הבוט."""
    _require_bridge(x_bridge_key)
    sr = bot_smart_search(q or "", limit=max(1, min(int(limit or 8), 12)))  # אותו מוח כמו הבוט
    res = sr.get("results") or []
    return {"results": [{"id": r.get("id"), "name": r.get("name"),
                         "price_from": r.get("price"),   # מחיר בסיס; לוריאציות ראה /variations
                         "type": r.get("type"),
                         "in_stock": r.get("stock_status") == "instock",
                         "url": r.get("permalink")} for r in res],
            "meta": sr.get("meta") or {}}


# ⛔ סניף 1 (גן העיר) נסגר 29/10/2026 — יחידות שנשארו שם אינן זמינות ללקוח (כמו 'אתר')
_BRIDGE_BRANCH_LABEL = {2: "סטאר", 3: "סיטי", 4: "עד הלום"}


@app.get("/api/uri-bridge/stock/{sku}")
def bridge_live_stock(sku: str, site: Optional[str] = None, x_bridge_key: Optional[str] = Header(None)):
    """מלאי **חי מהקופה** לפי מק"ט — החוליה שחסרה לאלה.

    ⚠️ למה זה קיים (אסי, 19/08/2026): לקוח שאל על Galaxy S24 256GB, אלה ענתה
    "זמין כרגע בצבע שחור ב-1,869₪", ואסי בדק מלאי חי — **לא היה במלאי**.
    הסיבה: /search ו-/variations מחזירים `in_stock` מ-`stock_status` של
    **האתר**, ולמסלול הבוט לא הייתה שום דרך לבדוק בקופה. הכלל "לבדוק בקופה
    לפני שאומרים זמין" היה בפלייבוק פעמיים — ואי אפשר היה לקיים אותו.

    ⛔ 0 בכל הסניפים אינו בהכרח "אזל" (ספק לפי הזמנה), ולכן לא מסיקים כאן —
    מחזירים מספרים ומשאירים את ההחלטה לניסוח שבפרומפט.
    """
    _require_bridge(x_bridge_key)
    sku = (sku or "").strip()
    if not sku:
        raise HTTPException(400, "חסר מק\"ט")
    try:
        st = poller.client().get_product_stock(sku) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("bridge live stock %s: %s", sku, e)
        return {"sku": sku, "ok": False, "error": "הקופה לא זמינה כרגע", "verdict": _stock_verdict(None, site)}
    # ⚠️ (אודי, 21/10) שמות ללקוח — לא שמות הקופה: סניף 3 רשום בקופה "מחסן\מרלוג" והוא בפועל
    # חנות **סיטי**; אלה לא הזכירה אותו כי השם נראה כמו מחסן. בלי כמויות ללקוח — רק "יחידה
    # אחרונה" כשנשארה אחת (המספר עצמו לא נמסר לאלה בכלל, כדי שלא תצטט אותו).
    # ⛔ סניף 5 "אתר" אינו סניף: יחידה שם כבר הועברה לטובת הזמנה (משוריינת) — לא מלאי פנוי (אסי, 21/10)
    qtys = {b: int(st.get(b, 0) or 0) for b in cfg.BRANCHES if int(b) in _BRIDGE_BRANCH_LABEL}
    total = sum(q for q in qtys.values() if q > 0)
    # "יחידה אחרונה" = אחרונה **בכל המלאי** (1 בסטאר + 1 בסיטי ≠ אחרונה)
    out = {"sku": sku, "ok": True, "in_stock": total > 0, "last_unit": total == 1,
           "branches": [_BRIDGE_BRANCH_LABEL.get(b, cfg.branch_name(b)) for b, q in qtys.items() if q > 0]}
    if total <= 0:
        # ⚠️ אפס בכל הסניפים יכול להיות גם מק"ט שהקופה לא מכירה — ההבחנה קריטית
        out["unknown_product"] = bool(_pos_product_unknown(sku))
    out["verdict"] = _stock_verdict(total, site)
    return out


def _stock_verdict(pos_total, site) -> str:
    """מה אלה עונה ללקוח (אודי, 21/10) — קופה × אתר:
    קופה+אתר → available · קופה בלבד → available_handoff (נציג יוודא) ·
    אתר בלבד / קופה לא זמינה או לא מחוברת → site_only_handoff · אף אחד → unavailable.
    site לא נמסר → מכריעה הקופה בלבד."""
    site_in = None if site in (None, "") else str(site).strip().lower() in ("1", "true", "yes", "instock")
    if pos_total and pos_total > 0:
        return "available_handoff" if site_in is False else "available"
    return "site_only_handoff" if site_in else "unavailable"


@app.get("/api/uri-bridge/variations/{product_id}")
def bridge_variations(product_id: int, x_bridge_key: Optional[str] = Header(None)):
    """וריאציות מוצר לאורי (נפח/צבע/מחיר/מלאי) — לשאלות ספציפיות כמו '256GB עד 700'.
    חשוב: מחיר משתנה בין וריאציות; אסור לקבוע 'אין' לפי מחיר הבסיס בלבד."""
    _require_bridge(x_bridge_key)
    vs = bot_get_variations(product_id) or []
    return {"variations": [{"storage": v.get("storage"), "color": v.get("color"),
                            "price": v.get("price"),
                            "in_stock": v.get("stock") == "instock",
                            "sku": v.get("sku") or "",          # להרשמת stock-watch לצבע שאזל
                            "url": v.get("permalink") or ""}   # קישור ישיר לוריאציה (slug צבע)
                           for v in vs]}


class UriCostIn(BaseModel):
    cost: float
    fast: bool = True


@app.post("/api/uri-bridge/cost")
def bridge_cost(body: UriCostIn, x_bridge_key: Optional[str] = Header(None)):
    """מד-עלות אורי: צובר את ה-total_cost_usd (API-שקול) של כל ריצה, לפי יום (שעון IL).
    מאפשר לדעת עלות חודשית אמיתית לפני מעבר ל-API."""
    _require_bridge(x_bridge_key)
    day = _il_today().isoformat()
    try:
        c = float(db.sales_state_get(f"uri_cost:{day}") or 0) + float(body.cost or 0)
        db.sales_state_set(f"uri_cost:{day}", str(round(c, 6)))
        n = int(db.sales_state_get(f"uri_cost_runs:{day}") or 0) + 1
        db.sales_state_set(f"uri_cost_runs:{day}", str(n))
        if not body.fast:   # ספירת ריצות כבדות (פאנל/Opus) בנפרד — להבנת הפילוח
            nh = int(db.sales_state_get(f"uri_cost_heavy:{day}") or 0) + 1
            db.sales_state_set(f"uri_cost_heavy:{day}", str(nh))
    except Exception as e:  # noqa: BLE001
        logger.warning("uri cost accrue failed: %s", e)
    return {"ok": True}


@app.get("/api/admin/uri-cost")
def admin_uri_cost(days: int = 7, x_admin_key: Optional[str] = Header(None)):
    """סיכום מד-עלות אורי: היום, פירוט ימים, סך, וחיזוי חודשי לפי ממוצע יומי נמדד."""
    _require_admin(x_admin_key)
    from datetime import timedelta
    today = _il_today()
    rows = []
    total = 0.0
    runs = 0
    for i in range(max(1, int(days))):
        d = (today - timedelta(days=i)).isoformat()
        c = float(db.sales_state_get(f"uri_cost:{d}") or 0)
        r = int(db.sales_state_get(f"uri_cost_runs:{d}") or 0)
        rows.append({"day": d, "cost": round(c, 4), "runs": r})
        total += c
        runs += r
    # חיזוי לפי ממוצע **ימים שכבר נמדדו** (לא כולל ימים עם 0 ריצות — מדידה חלקית)
    measured = [x for x in rows if x["runs"] > 0]
    avg = (sum(x["cost"] for x in measured) / len(measured)) if measured else 0.0
    return {"today": rows[0]["cost"] if rows else 0, "today_runs": rows[0]["runs"] if rows else 0,
            "days": rows, "total": round(total, 4), "runs": runs,
            "measured_days": len(measured), "avg_day": round(avg, 4),
            "projected_monthly": round(avg * 30, 2)}


@app.get("/api/uri-bridge/repair")
def bridge_repair(q: str = "", x_bridge_key: Optional[str] = Header(None)):
    """הצעת-מחיר תיקון מעבדה לאורי (מהמחירון בגיליון). q=דגם+מהות (למשל 'מסך iphone 16 pro').
    מחזיר {found, text}. found=false → אין מחיר לדגם/מהות, להפנות לנציג."""
    _require_bridge(x_bridge_key)
    return _repair_quote_text(q)


_ATTR_TERMS_CACHE = {"at": 0.0, "data": None}
_FILTER_GENERIC = {"אוזניות", "טלפון", "סלולרי", "סלולארי", "מסך", "סוללה", "מצלמה",
                   "סמארטפון", "מכשיר", "עם", "תוך", "אוזן", "שעון", "חכם", "אלחוטיות",
                   "אלחוטי", "כבל", "מטען", "wireless", "phone", "screen", "battery"}


def _wc_attr_terms():
    """כל ערכי-התכונות (terms) מכל ה-attributes, cache שעה — לסינון לפי תכונה."""
    import time as _t
    if _ATTR_TERMS_CACHE["data"] is not None and (_t.time() - _ATTR_TERMS_CACHE["at"] < 3600):
        return _ATTR_TERMS_CACHE["data"]
    base, k, s = _wc_creds()
    import requests as _rq
    out = []
    try:
        ra = _rq.get(f"{base}/wp-json/wc/v3/products/attributes",
                     params={"per_page": 100}, auth=(k, s), timeout=25)
        for a in (ra.json() if ra.ok else []):
            for t in _wc_terms_of(a["id"]):
                if (t.get("count") or 0) > 0:
                    out.append({"attr": a.get("slug"), "id": t.get("id"),
                                "name": t.get("name") or "", "slug": t.get("slug") or ""})
    except Exception as e:  # noqa: BLE001
        logger.warning("attr terms fetch failed: %s", e)
    # ⛔ 22/10/2026: קודם נשמר רק בהצלחה מלאה — כשל אחד מתוך ~60 קריאות → הכול שוב בהודעה הבאה
    # של לקוח (~234 קריאות/שעה). עכשיו נשמר תמיד: מלא → שעה, חלקי/ריק → 10 דק'.
    _ATTR_TERMS_CACHE.update(at=_t.time() - (0 if out else 3000), data=out)
    return out


_TERMS_BY_ATTR: dict = {}


def _wc_terms_of(aid) -> list:
    """terms של תכונה אחת (WC), cache משותף שעה; כשל → רשימה ריקה ל-10 דק'. משמש את אלה (סינון+וריאציות)."""
    import time as _t
    import requests as _rq
    hit = _TERMS_BY_ATTR.get(aid)
    if hit and _t.time() < hit[0]:
        return hit[1]
    pv = _pcache_get("terms", aid)          # שורד פריסה
    if isinstance(pv, list):
        _TERMS_BY_ATTR[aid] = (_t.time() + 600, pv)
        return pv
    base, k, s = _wc_creds()
    try:
        rt = _rq.get(f"{base}/wp-json/wc/v3/products/attributes/{aid}/terms",
                     params={"per_page": 100}, auth=(k, s), timeout=20)
        terms = rt.json() if rt.ok else None
    except Exception:  # noqa: BLE001
        terms = None
    if not isinstance(terms, list):
        _TERMS_BY_ATTR[aid] = (_t.time() + 600, [])
        return []
    _TERMS_BY_ATTR[aid] = (_t.time() + 3600, terms)
    _pcache_set("terms", aid, [{k_: t.get(k_) for k_ in ("id", "name", "slug", "count")} for t in terms], 3600)
    return terms


@app.get("/api/uri-bridge/filter")
def bridge_filter(q: str = "", max_price: int = 0, min_price: int = 0,
                  x_bridge_key: Optional[str] = Header(None)):
    """סינון מוצרים לפי **תכונה + מחיר** (לא רק מילה בשם). מזהה את התכונה מהשאלה
    (ANC/'ביטול רעשים'/RGB...) מול ערכי-התכונות של WC, ומחזיר את כל המתאימים בטווח
    המחיר. לשאלות 'X עם תכונה Y עד Z₪' — זה הכלי הנכון, לא search."""
    _require_bridge(x_bridge_key)
    import re as _re2
    base, k, s = _wc_creds()
    import requests as _rq
    ql = (q or "").lower()
    if not max_price:
        mm = _re2.search(r"(?:עד|מתחת\s*ל-?|under|below|<)\s*[₪]?\s*(\d{2,5})", ql)
        if mm:
            max_price = int(mm.group(1))
    qwords = {w for w in _re2.split(r"[\s/,\-]+", ql) if len(w) >= 3 and w not in _FILTER_GENERIC}
    best, best_score = None, 0
    for t in _wc_attr_terms():
        nwords = {w for w in _re2.split(r"[\s/,\-]+", (t["name"] or "").lower())
                  if len(w) >= 3 and w not in _FILTER_GENERIC}
        score = len(qwords & nwords)
        if t["slug"] and t["slug"].lower() in qwords:
            score += 2                       # התאמת slug אנגלי (anc)
        if score > best_score:
            best, best_score = t, score
    params = {"per_page": 40, "status": "publish", "orderby": "price", "order": "asc"}
    if max_price:
        params["max_price"] = max_price
    if min_price:
        params["min_price"] = min_price
    if best and best_score > 0:
        params["attribute"], params["attribute_term"] = best["attr"], best["id"]
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/products", params=params, auth=(k, s), timeout=30)
        res = [p for p in (r.json() if r.ok else [])
               if p.get("catalog_visibility") != "hidden" and p.get("type") not in ("external", "grouped")]
    except Exception:  # noqa: BLE001
        res = []
    # קישור לרשימה המסוננת באתר (עמוד הקטגוריה החדש תומך ב-?fv=<ערך> מ-16/07) —
    # כדי שאלה תשלח קישור אמיתי ולא תמציא פרמטרים (pa_features=... שבור, כשל אריאל).
    # ממופה רק לתכונות-אוזניות; תכונות אחרות — בלי list_url (עדיף כלום מקישור שגוי).
    _HEADPHONES_CAT = ("https://greenmobile.co.il/product-category/"
                       "%d7%90%d7%95%d7%96%d7%a0%d7%99%d7%95%d7%aa-%d7%95%d7%a8%d7%9e%d7%a7%d7%95%d7%9c%d7%99%d7%9d/")
    _FV_CATS = {"pa_more_features": _HEADPHONES_CAT, "pa_earphones-use": _HEADPHONES_CAT,
                "pa_headphones-type": _HEADPHONES_CAT, "pa_headphones-connect": _HEADPHONES_CAT}
    list_url = None
    if best and best_score > 0 and best.get("attr") in _FV_CATS:
        import urllib.parse as _up2
        list_url = _FV_CATS[best["attr"]] + "?fv=" + _up2.quote(best["name"])
    return {"feature": (best["name"] if best and best_score > 0 else None),
            "max_price": max_price or None, "count": len(res), "list_url": list_url,
            "results": [{"name": p.get("name"), "price": p.get("price"),
                         "in_stock": p.get("stock_status") == "instock",
                         "url": p.get("permalink")} for p in res[:25]]}


# 🚫 נימוק פנימי שדלף לתשובה ללקוח (01/11/2026, Rashed): "ה-verdict הוא
# `site_only_handoff` — האתר מציג במלאי אך הקופה לא מחוברת. לפי הנחיות: …" נשלח
# כפסקה ראשונה לפני התשובה. מסננים כל פסקה שמכילה מונח פנימי; התשובה האנושית נשארת.
_INTERNAL_LEAK_RE = re.compile(
    r"verdict|site_only_handoff|available_handoff|\bunavailable\b|\bin_stock\b|\blast_unit\b"
    r"|\bsku\b|X-Bridge-Key|uri-bridge|\bcurl\b|\bendpoint\b|\bAPI\b|לפי (ה)?הנחיות"
    r"|`[A-Za-z_][A-Za-z0-9_]*`", re.I)


def _scrub_internal(ans: str):
    """מחזיר (תשובה נקייה, פסקאות שהוסרו). פיצול לפי שורה ריקה — קישורים לא נפגעים."""
    keep, dropped = [], []
    for para in re.split(r"\n\s*\n", ans or ""):
        if not para.strip():
            continue
        txt = re.sub(r"https?://\S+", "", para)      # מונח בתוך URL (slug) אינו דליפה
        (dropped if _INTERNAL_LEAK_RE.search(txt) else keep).append(para.strip())
    return "\n\n".join(keep).strip(), dropped


@app.post("/api/uri-bridge/answer")
def bridge_answer(body: UriAnswer, x_bridge_key: Optional[str] = Header(None)):
    _require_bridge(x_bridge_key)
    db.uri_job_answer(body.id, body.answer, body.status)
    # ⚠️ 19/08/2026: 49% מהמשימות נכשלו ולא ידענו **למה** — רשמנו רק שנכשל.
    # הסיבה נשמרת בנפרד מהתשובה כדי שלא תדלוף ללקוח.
    if body.status == "error" and (body.reason or "").strip():
        try:
            db.sales_state_set(f"urierr:{body.id}", (body.reason or "")[:400])
        except Exception:  # noqa: BLE001
            pass
    # משימת בוט (source='bot') → שולחים את תשובת אורי אוטומטית ללקוח בוואטסאפ
    try:
        job = db.uri_job_get(body.id)
        # 💬 תיקון/משוב מאסי בצ'אט הפאנל של אלה: היא מסמנת [LESSON] → נכנס כטיוטה
        # לתור האישורים בתפריט 💡 (אותו מסלול כמו הלמידה). התשובה עצמה נשארת בצ'אט.
        if job and (job.get("source") or "panel") == "panel" and body.status == "done" \
                and "[LESSON]" in (body.answer or ""):
            import re as _re
            m = _re.search(r"\[LESSON\]\s*(.+)", body.answer or "")
            if m:
                db.kbp_add("lesson", job.get("phone") or "", "",
                           m.group(1).strip().split("\n")[0][:500])
        if job and job.get("source") == "bot" and body.status == "done":
            # 🤐 גארד נגד דריסת נציג חי: תשובות אורי אסינכרוניות (תור ~20-60ש) ועלולות
            # להגיע אחרי שנציג כבר השתלט וענה ידנית. אם human handoff פעיל — לא שולחים
            # ללקוח; שומרים כהערה פנימית כדי שאסי יראה מה אורי היה עונה.
            _sess = db.bot_session_get(job["phone"])
            # ⚠️ אותו כלל תפוגה כמו בצד הקליטה (wa_bot._agent_handoff_active, 12ש'):
            # בלי התפוגה כאן נוצר מצב עקום — הבוט חוזר לענות אחרי 12ש' ("בודקת עבורך"),
            # אבל התשובה של אלה נחסמה לנצח כי הדגל human מעולם לא פג (צחי, 15/07).
            # נציג פעיל באמת (ענה ב-12ש' האחרונות; כל מענה ידני מרענן חותמת) → עדיין שקט.
            import wa_bot as _wb_guard
            if (_sess.get("state") == "agent" and (_sess.get("data") or {}).get("human")
                    and _wb_guard._agent_handoff_active(_sess)):
                try:
                    db.wa_note_add(job["phone"],
                                   "(אלה נחסמה — נציג חי) " + (body.answer or "").strip()[:380],
                                   "אלה ✨")
                except Exception:  # noqa: BLE001
                    pass
                logger.info("uri bot-answer SUPPRESSED (human handoff active) %s job %s",
                            job["phone"], body.id)
                return {"ok": True, "suppressed": "human"}
            import re as _re
            ans = body.answer or ""
            m = _re.search(r"\[DRAFT\]\s*([\s\S]*?)\s*\[/DRAFT\]", ans)
            ans = (m.group(1) if m else _re.sub(r"\[/?DRAFT\]", "", ans)).strip()
            # למידה: שורות [NOTE] נשמרות בכרטיס הלקוח (ℹ️) ו**מוסרות** לפני השליחה ללקוח
            _notes = _re.findall(r"\[NOTE\]\s*(.+)", ans)
            if _notes:
                ans = _re.sub(r"\s*\[NOTE\].*", "", ans).strip()
                for _n in _notes[:2]:
                    try:
                        db.wa_note_add(job["phone"], _n.strip()[:400], "אלה ✨")
                    except Exception:  # noqa: BLE001
                        pass
            # [HANDOFF]: אורי מבקש להעביר לנציג אמיתי → מסירים את הסימן, ואחרי השליחה
            # מפעילים העברה אמיתית (משתיק את הבוט + מתריע לצוות) — לא רק "מילים".
            _handoff = "[HANDOFF]" in ans
            if _handoff:
                ans = ans.replace("[HANDOFF]", "").strip()
            # 🔗 / טקסט צמוד ל-URL בהקשר RTL שובר את הלחיצוּת בוואטסאפ — מנקים:
            # מסירים 🔗 שלפני קישור, ומכריחים כל URL לשורה נקייה משלו.
            ans = _re.sub(r"[ \t]*🔗️?[ \t]*(?=https?://)", "", ans)
            ans = _re.sub(r"(?<=\S)[ \t]+(https?://\S+)", r"\n\1", ans)
            # קיצור קישורי greenmobile עם slug עברי → gm- (כלל: עברי מקצרים; אנגלי נשאר)
            try:
                import wa_bot as _wb

                def _shorten(_m):
                    u, tail = _m.group(0), ""
                    while u and u[-1] in ".,;:!?)]⁩":
                        tail, u = u[-1] + tail, u[:-1]
                    return _wb._short_link(u) + tail
                ans = _re.sub(r"https?://greenmobile\.co\.il/\S+", _shorten, ans)
            except Exception:  # noqa: BLE001
                pass
            ans, _leaked = _scrub_internal(ans)
            if _leaked:
                logger.warning("uri bot-answer: dropped %d internal paragraph(s) (job %s): %r",
                               len(_leaked), body.id, _leaked[0][:200])
                if not ans:                    # כל התשובה הייתה פנימית → לא שולחים, לנציג
                    _handoff = True
                    try:
                        db.wa_note_add(job["phone"], "(אלה — תשובה פנימית נחסמה) "
                                       + " ".join(_leaked)[:380], "אלה ✨")
                    except Exception:  # noqa: BLE001
                        pass
            if ans:
                import wa
                wa.send_text(job["phone"], ans)
                logger.info("uri bot-answer sent to %s (job %s)", job["phone"], body.id)
            if _handoff:                       # העברה אמיתית: משתיק את הבוט + מתריע
                try:
                    from datetime import datetime as _dt, timezone as _tz
                    db.bot_session_set(job["phone"], "agent",
                                       {"note": "אורי העביר לנציג",
                                        "ts": _dt.now(_tz.utc).isoformat()})
                    _tg_admin(f"👤 <b>אורי העביר לנציג</b>\n{job['phone']}"
                              f"\n🤖 הבוט הושתק לשיחה הזו — טפל/י ידנית בקונסולה.")
                    logger.info("uri HANDOFF → agent for %s (job %s)", job["phone"], body.id)
                except Exception as e:  # noqa: BLE001
                    logger.warning("uri handoff trigger failed (job %s): %s", body.id, e)
    except Exception as e:  # noqa: BLE001
        logger.warning("uri bot auto-send failed (job %s): %s", body.id, e)
    return {"ok": True}


@app.get("/api/uri-bridge/context/{phone}")
def bridge_context(phone: str, x_bridge_key: Optional[str] = Header(None)):
    """הקשר מוכן לאורי: הערות GreenOS (הזיכרון המצטבר על הלקוח) + הזמנות אתר —
    מוזרק ל-prompt כדי לחסוך סבבי בדיקות (מהירות) ולשמר למידה."""
    _require_bridge(x_bridge_key)
    import wa
    try:
        orders = wa._wc_orders_by_phone(phone) or []
    except Exception:  # noqa: BLE001
        orders = []
    return {"notes": db.wa_notes_list(phone), "orders": orders,
            "star": phone in db.wa_stars()}


@app.get("/api/uri-bridge/playbook")
def bridge_playbook(x_bridge_key: Optional[str] = Header(None)):
    """פלייבוק שירותי חי לאלה — לקחים שנצברים מהעבודה (דביט 3000₪, eSIM וכו').
    מוזרק לפרומפט בשני המסלולים (בוט + פאנל). עדכון = שורה ב-DB, בלי deploy."""
    _require_bridge(x_bridge_key)
    rows = db.kb_list()
    text = "\n".join(f"- {r.get('lesson')}" for r in rows if (r.get("lesson") or "").strip())
    return {"text": text, "count": len(rows)}


@app.get("/api/admin/ella/lessons")
def admin_ella_lessons(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"rows": db.kb_list()}


class EllaLesson(BaseModel):
    lesson: str


@app.post("/api/admin/ella/lessons")
def admin_ella_lesson_add(body: EllaLesson, x_admin_key: Optional[str] = Header(None)):
    """הוספת לקח לפלייבוק של אלה ('כשלקוח שואל X — תעני Y'). נכנס מיד לכל תשובה."""
    _require_admin(x_admin_key)
    txt = (body.lesson or "").strip()
    if len(txt) < 5:
        raise HTTPException(400, "לקח קצר מדי")
    kb_id = db.kb_add(txt, by=_actor_name(x_admin_key, None))
    return {"ok": True, "id": kb_id}


@app.delete("/api/admin/ella/lessons/{kb_id}")
def admin_ella_lesson_del(kb_id: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    n = db.kb_delete(kb_id)
    if not n:
        raise HTTPException(404, "לא נמצא")
    return {"ok": True}


# ── 🪑 בית לקוח: סנכרון תג לפי מלאי קופה (כיסאות/מוצרים כבדים) ──────────────
_HEAVY_CLASS_ID = 2850          # קלאס משלוח "משלוח כבד"
_BEIT_LAKOACH_TAG = 3630        # תג "בית לקוח" — הפצה ישירה מהיבואן (בלי איסוף)
_PHYS_BRANCHES = {1, 2, 3, 4}   # סניפים פיזיים (5=אתר)


def _hamilton_sync_job():
    """🔄 מחיר+מלאי מול אתר המילטון (Anker/eufy, בהמשך mi-il) לכל מוצר עם
    meta _supplier=hamilton. ראו hamilton_sync.py. טלגרם רק כשמשהו השתנה."""
    try:
        import hamilton_sync
        no = poller.client()

        def _pos_qty(sku):
            st = no.get_product_stock(sku) or {}
            return sum((st.get(b) or 0) for b in _PHYS_BRANCHES)
        res = hamilton_sync.run(alert=_tg_admin, pos_stock=_pos_qty)
        db.sales_state_set("hamilton_last_run", datetime.now().isoformat(timespec="seconds"))
        if res.get("changed") or res.get("warnings"):
            logger.info("hamilton_sync: %s", res)
        if any(("אזל" in c or "חזר למלאי" in c or "בקופה" in c) for c in res.get("changed") or []):
            _catalog_mark_dirty()   # שינוי מלאי לא עובר בסניפט המחיר → עמודי הקטגוריה האפויים לא ידעו
        return res
    except Exception as e:  # noqa: BLE001
        logger.warning("hamilton_sync failed: %s", e)
        return {"ok": False, "error": str(e)}


def _beit_lakoach_sync_job():
    """התג "בית לקוח" = אין מלאי פיזי → הפצת-יבואן בלבד (הסניפט באתר מסתיר איסוף).
    הכשל שהיה: שכחו לתייג כשאזל (47880). הג'וב סוגר את הלולאה לשני הכיוונים:
    כיסא כבד בלי מלאי קופה (סניפים 1-4) → מתייג; חזר מלאי (בד"כ גן העיר) → מסיר
    את התג ואיסוף עצמי חוזר. טלגרם על כל שינוי."""
    import requests as _rq
    try:
        base, k, s = _wc_creds()
        no = poller.client()
    except Exception:  # noqa: BLE001
        return
    try:
        page = 1
        prods = []
        while True:
            r = _rq.get(f"{base}/wp-json/wc/v3/products",
                        params={"shipping_class": _HEAVY_CLASS_ID, "per_page": 100,
                                "page": page, "status": "publish"},
                        auth=(k, s), timeout=45)
            if not r.ok:
                return
            batch = r.json() or []
            prods += batch
            if len(batch) < 100:
                break
            page += 1
        for p in prods:
            try:
                pid = p.get("id")
                name = str(p.get("name") or "")
                tags = [t["id"] for t in (p.get("tags") or [])]
                tagged = _BEIT_LAKOACH_TAG in tags
                is_chair = any(w in name for w in ("כיסא", "כסא", "מושב"))
                if not (is_chair or tagged):     # לא-כיסא ולא-מתויג — לא נוגעים (החלטת אסי)
                    continue
                skus = []
                if p.get("type") == "variable":
                    rv = _rq.get(f"{base}/wp-json/wc/v3/products/{pid}/variations",
                                 params={"per_page": 50}, auth=(k, s), timeout=40)
                    skus = [v.get("sku") for v in (rv.json() if rv.ok else []) if v.get("sku")]
                elif p.get("sku"):
                    skus = [p.get("sku")]
                if not skus:
                    continue                     # אין חיבור לקופה — לא מנחשים
                qty = 0.0
                known = False
                for sk in skus:
                    try:
                        st = no.get_product_stock(sk) or {}
                        qty += sum((st.get(b) or 0) for b in _PHYS_BRANCHES)
                        known = True
                    except Exception:  # noqa: BLE001
                        continue
                if not known:
                    continue
                if qty <= 0 and not tagged:
                    _rq.put(f"{base}/wp-json/wc/v3/products/{pid}", auth=(k, s),
                            json={"tags": [{"id": t} for t in tags] + [{"id": _BEIT_LAKOACH_TAG}]},
                            timeout=40)
                    _tg_admin(f"🪑🏷️ <b>בית לקוח</b>\n{name[:60]} אזל מהמלאי הפיזי → "
                              "תויג אוטומטית 'בית לקוח' (איסוף עצמי הוסתר, הפצת-יבואן בלבד).")
                    logger.info("beit-lakoach: tagged %s (%s)", pid, name[:40])
                elif qty > 0 and tagged:
                    _rq.put(f"{base}/wp-json/wc/v3/products/{pid}", auth=(k, s),
                            json={"tags": [{"id": t} for t in tags if t != _BEIT_LAKOACH_TAG]},
                            timeout=40)
                    _tg_admin(f"🪑✂️ <b>בית לקוח</b>\n{name[:60]} חזר למלאי פיזי "
                              f"({int(qty)} יח׳, בד\"כ גן העיר) → התג הוסר, איסוף עצמי זמין שוב.")
                    logger.info("beit-lakoach: untagged %s (%s)", pid, name[:40])
            except Exception as e:  # noqa: BLE001
                logger.warning("beit-lakoach product %s: %s", p.get("id"), e)
    except Exception as e:  # noqa: BLE001
        logger.warning("beit-lakoach sync error: %s", e)


# ── 🎓 למידה-מהשיחות: אלה קוראת שיחות שאסי ענה בהן, מציעה לקח או שואלת ──────
def _ella_learn_job():
    """מרים שיחות שסומנו learn_pending (מענה ידני מהקונסולה) אחרי שנרגעו (שעה),
    ותוחם ל-5 לכל ריצה. כל שיחה → משימת 'learn' לאלה בגשר."""
    import time as _t
    try:
        picked = 0
        for k, v in db.sales_state_prefix("learn_pending:"):
            if picked >= 5:
                break
            if not (v or "").strip():
                continue
            phone = k.split(":", 1)[1]
            try:
                ts = int(v)
            except Exception:  # noqa: BLE001
                ts = 0
            if _t.time() - ts < 3600:      # השיחה עוד חמה — נחכה שתירגע
                continue
            db.sales_state_set(k, "")      # נצרך
            last = int(db.sales_state_get(f"learned:{phone}") or 0)
            if ts <= last:
                continue
            db.sales_state_set(f"learned:{phone}", str(ts))
            db.uri_job_add(phone, "[LEARN]", source="learn")
            picked += 1
            logger.info("ella learn queued for %s", phone)
    except Exception as e:  # noqa: BLE001
        logger.warning("ella learn job error: %s", e)


_ELLA_KB_WARN_CHARS = int(os.getenv("ELLA_KB_WARN_CHARS", "70000"))
# ⚠️ 0.85 היה מחמיר מדי: בריצה יבשה על 288 לקחים הוא איחד **אפס**, בזמן
# ששני לקחים כמעט זהים מילה במילה נמדדו 0.82. 0.75 תופס אותם ועדיין רחוק
# מזוגות שרק עוסקים באותו נושא (הגבוה הבא היה 0.60).
_ELLA_DUP_RATIO = 0.75          # מעליו — מאחדים לבד
_ELLA_DUP_SUGGEST = 0.55        # בין השניים — רק מדווחים, אסי מחליט
_ELLA_DUP_MAX = 5               # תקרת מחיקות לריצה — גדר מפני באג, לא אופטימיזציה


def _ella_words(text: str) -> set:
    import re as _re
    return {w for w in _re.sub(r"[^\w֐-׿ ]", " ", text or "").split() if len(w) > 2}


def _ella_consolidate_job():
    """מאחד לקחים כפולים בפלייבוק ומתריע כשהוא גדל מדי.

    ⚠️ למה (אסי, 16/08/2026): הפלייבוק הוא רשימה שטוחה שרק גדלה — 228 לקחים,
    53,765 תווים, ~9 חדשים ביום, והוא נכנס לכל הודעה של כל לקוח. מעבר לעלות,
    הסכנה האמיתית היא דילול: כשיש מאות כללים, הקריטיים מאבדים משקל מול
    השוליים. בלי איחוד, "יותר למידה" הופך בשלב מסוים ל"תשובות גרועות יותר".

    ⛔ מוחק רק כפילות כמעט-מוחלטת (85%), עד 5 לריצה, ותמיד מדווח בטלגרם את
    הטקסט שהוסר — כדי שמחיקה שגויה תהיה הפיכה. כל השאר רק מדווח.
    """
    try:
        rows = db.kb_list() or []
    except Exception as e:  # noqa: BLE001
        logger.warning("ella consolidate: %s", e)
        return
    if len(rows) < 20:
        return
    items = [(int(r.get("id") or 0), str(r.get("lesson") or "")) for r in rows]
    items = [(i, t) for i, t in items if t.strip()]
    removed, suggest = [], []
    kept = []                       # (id, טקסט, מילים) — הראשון שנשמר מנצח
    for kid, txt in items:
        w = _ella_words(txt)
        if not w:
            continue
        hit, near = None, None
        for kid2, txt2, w2 in kept:
            r = len(w & w2) / max(len(w | w2), 1)
            if r >= _ELLA_DUP_RATIO:
                hit = (kid2, txt2)
                break
            if r >= _ELLA_DUP_SUGGEST and not near:
                near = (round(r, 2), kid2, txt2)
        if near and not hit and len(suggest) < 4:
            suggest.append((near[0], kid, txt, near[1], near[2]))
        if hit and len(removed) < _ELLA_DUP_MAX:
            # שומרים את הארוך יותר — בדרך כלל הוא המנוסח והמלא מבין השניים
            if len(txt) > len(hit[1]):
                kept = [(a, b, c) for a, b, c in kept if a != hit[0]]
                kept.append((kid, txt, w))
                removed.append((hit[0], hit[1]))
                db.kb_delete(hit[0])
            else:
                removed.append((kid, txt))
                db.kb_delete(kid)
        elif not hit:
            kept.append((kid, txt, w))
    total = sum(len(t) for _, t in items)
    msg = []
    if removed:
        msg.append(f"🧹 <b>אלה — איחוד פלייבוק</b>\nאוחדו {len(removed)} לקחים כפולים:")
        for _kid, t in removed:
            msg.append("• " + t[:150])
    if suggest:
        # ⛔ אלה לא נמחקים לבד — חופפים חלקית, וזו החלטה של אסי
        msg.append("\n🔍 <b>דומים — כדאי מבט</b> (לא נגעתי):")
        for r, a, ta, b, tb in suggest:
            msg.append(f"• {int(r*100)}% · #{a} מול #{b}\n   {ta[:90]}\n   {tb[:90]}")
    if total > _ELLA_KB_WARN_CHARS:
        msg.append(f"\n⚠️ <b>הפלייבוק גדול</b> — {len(items)} לקחים, {total:,} תווים. "
                   f"הוא נכנס לכל הודעה לכל לקוח. שווה מעבר ידני על הישנים.")
    if msg:
        try:
            _tg_admin("\n".join(msg)[:3500])
        except Exception:  # noqa: BLE001
            pass
    logger.info("ella consolidate: %d lessons, %d chars, %d merged",
                len(items), total, len(removed))


# ⚠️ כלים ושירותים שיצאו משימוש. לקח שעדיין **מנחה** להשתמש בהם שולח את
# אלה לעשות דבר שגוי מול לקוח — זה מה שקרה עם TinyURL (לקח #45, 16/08/2026):
# הקוד עבר למקצר שלנו חודשים קודם, והפלייבוק המשיך להנחות אחרת.
_ELLA_RETIRED = (
    ("tinyurl", "המקצר שלנו — greenmobile.co.il/s/XXXXXX, אוטומטי בשליחה"),
    ("connectop", "שליחה native דרך GreenOS"),
    ("chatrace", "שליחה native דרך GreenOS"),
)
_ELLA_FORBID_MARKS = ("⛔", "לא משתמש", "אין להשתמש", "אסור", "לא לשלוח", "במקום")
_ELLA_DRIFT_RE = r"\d{2,4}\s*(?:₪|ש[\"״]ח)|₪\s*\d{2,4}|\b\d{1,2}:\d{2}\b"


def _ella_forbids(text: str, term: str) -> bool:
    """האם הלקח מזכיר את המונח כדי **לאסור** אותו. בלי זה, לקח מתקן
    ('⛔ לא משתמשים ב-TinyURL') היה מסומן כמיושן — כלומר הגלאי היה מסמן
    דווקא את התיקון. נבדק בחלון של 60 תווים סביב האזכור."""
    low = (text or "").lower()
    i = low.find(term.lower())
    if i < 0:
        return False
    win = text[max(0, i - 60): i + 60]
    return any(m in win for m in _ELLA_FORBID_MARKS)


def _ella_stale_job():
    """מאתר ידע שהתיישן בפלייבוק — ⛔ מדווח בלבד, לעולם לא מוחק.

    ⚠️ למה זה נפרד מהאיחוד (אסי, 16/08/2026): האיחוד משווה לקחים זה לזה,
    ולכן הוא עיוור לידע שהיה נכון והמציאות עקפה אותו. כפילות עולה טוקנים;
    ידע מיושן שולח ללקוח קישור מת או מחיר שגוי. זה הנזק הגדול מהשניים.

    ⛔ התיישנות דורשת שיפוט אנושי — מכאן דיווח ולא מחיקה.
    """
    import re as _re
    try:
        rows = db.kb_list() or []
    except Exception as e:  # noqa: BLE001
        logger.warning("ella stale: %s", e)
        return
    retired, drift = [], []
    for r in rows:
        kid, txt = int(r.get("id") or 0), str(r.get("lesson") or "")
        low = txt.lower()
        for term, repl in _ELLA_RETIRED:
            if term in low and not _ella_forbids(txt, term):
                retired.append((kid, term, repl, txt))
        if _re.search(_ELLA_DRIFT_RE, txt):
            drift.append((kid, txt))
    msg = []
    if retired:
        msg.append("⛔ <b>אלה — לקח שמנחה להשתמש בכלי שיצא משימוש</b>")
        for kid, term, repl, txt in retired[:5]:
            msg.append(f"• #{kid} מזכיר <b>{term}</b> (היום: {repl})\n   {txt[:130]}")
    if drift:
        msg.append(f"\n💰 <b>סקירת מספרים</b> — {len(drift)} לקחים נושאים סכום או שעה. "
                   "אלה מתיישנים בשקט כשמחיר או מדיניות משתנים:")
        for kid, txt in drift[:8]:
            msg.append(f"• #{kid} {txt[:110]}")
    if msg:
        try:
            _tg_admin("\n".join(msg)[:3800])
        except Exception:  # noqa: BLE001
            pass
    logger.info("ella stale: %d retired, %d with numbers", len(retired), len(drift))


class LearnResult(BaseModel):
    id: int = 0
    phone: str = ""
    raw: str = ""
    ok: bool = True


# ⚠️ מילים שמסמנות שיקול דעת עסקי — לא נכנס לפלייבוק בלי אסי (11-16/08/2026).
# הרקע: 62 לקחים נערמו בתור אישור בקצב ~9 ליום, ואלה לא למדה כלום עד שאסי לחץ.
# עובדות (מגבלת בנק, מפרט, נוהל) נכנסות לבד; כל מה שנוגע לכסף או להתחייבות
# ללקוח ממתין לו. ⛔ הרשימה היא רשת ביטחון מעל התיוג של אלה, לא במקומו —
# אם היא סימנה FACT אבל הטקסט מזכיר הנחה, זה עדיין הולך אליו.
# ⚠️ שורשים ולא מילים מלאות — בעברית "התחייב" לא נמצא בתוך "מתחייבים",
# והבדיקה תפסה בדיוק את זה. לכן "תחייב" (מכסה התחייב/מתחייב/להתחייב/מתחייבים).
_ELLA_ASI_WORDS = (
    "הנחה", "הנחת", "הנחות", "פיצוי", "זיכוי", "החזר כספי", "מחיר", "₪", "שקל",
    "מבצע", "פרומו", "תחייב", "מתנה", "מתנות", "בחינם", "ללא עלות",
    "וותר", "ויתור", "אשראי", "לקזז", "תשלומים", "עמלה", "בונוס",
)


def _ella_needs_asi(kindtag: str, lesson: str) -> bool:
    """האם הלקח דורש אישור אסי. ⛔ ברירת המחדל היא כן — בלי תיוג ברור
    ובלי טקסט של ממש, הלקח ממתין. עדיף תור ארוך מלקח שגוי על כסף."""
    if kindtag != "FACT":
        return True
    txt = (lesson or "").strip()
    if len(txt) < 25:          # לקח קצר מדי מכדי לעמוד בפני עצמו
        return True
    low = txt.lower()
    return any(w in low for w in _ELLA_ASI_WORDS)


@app.post("/api/uri-bridge/learn-result")
def bridge_learn_result(body: LearnResult, x_bridge_key: Optional[str] = Header(None)):
    """תוצאת ניתוח-למידה מאלה: [LESSON] → טיוטת לקח לאישור אסי; [ASK] → שאלה לאסי;
    [SKIP] → כלום. שום דבר לא נכנס לפלייבוק בלי אישור אנושי."""
    _require_bridge(x_bridge_key)
    import re as _re
    raw = (body.raw or "").strip()
    added = []
    m = _re.search(r"\[LESSON(?::(FACT|CALL))?\]\s*(.+)", raw, _re.S)
    if m:
        kindtag = (m.group(1) or "").upper()
        lesson = m.group(2).strip().split("\n")[0][:500]
        if _ella_needs_asi(kindtag, lesson):
            db.kbp_add("lesson", body.phone, "", lesson)
            added.append("lesson")
        else:
            db.kb_add(lesson, by="אלה (עובדה)")
            added.append("auto")
            logger.info("ella auto-learned: %r", lesson[:80])
    elif (m := _re.search(r"\[ASK\]\s*(.+)", raw, _re.S)):
        blob = m.group(1).strip()
        case, q = "", blob.split("\n")[0][:400]
        mm = _re.search(r"מקרה:\s*(.+?)\s*\|\s*שאלה:\s*(.+)", blob, _re.S)
        if mm:
            case = mm.group(1).strip()[:300]
            q = mm.group(2).strip().split("\n")[0][:400]
        db.kbp_add("question", body.phone, case, q)
        added.append("question")
    if added and added[0] != "auto":
        # ⛔ על למידה עצמית (auto) לא מתריעים — כל הנקודה היא שאסי לא ייגע בה.
        try:
            _tg_admin("🎓 <b>אלה למדה משיחה</b>\n"
                      + ("הציעה לקח חדש" if added[0] == "lesson" else "יש לה שאלה אליך")
                      + " — ממתין לך בתפריט 💡 למד את אלה.")
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "added": added}


@app.get("/api/admin/ella/pending")
def admin_ella_pending(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"rows": db.kbp_list()}


class EllaPendingIn(BaseModel):
    text: str = ""


@app.post("/api/admin/ella/pending/{pid}/approve")
def admin_ella_pending_approve(pid: int, body: EllaPendingIn,
                               x_admin_key: Optional[str] = Header(None)):
    """אישור טיוטת לקח (אפשר עם עריכה) → נכנס לפלייבוק."""
    _require_admin(x_admin_key)
    row = db.kbp_get(pid)
    if not row:
        raise HTTPException(404, "לא נמצא")
    lesson = (body.text or "").strip() or (row.get("text") or "").strip()
    if len(lesson) < 5:
        raise HTTPException(400, "לקח ריק")
    db.kb_add(lesson, by="אלה (למידה) + אישור אסי")
    db.kbp_delete(pid)
    return {"ok": True}


@app.post("/api/admin/ella/pending/{pid}/answer")
def admin_ella_pending_answer(pid: int, body: EllaPendingIn,
                              x_admin_key: Optional[str] = Header(None)):
    """תשובת אסי לשאלת-למידה של אלה → הופכת ללקח בפלייבוק (מקרה — תשובה)."""
    _require_admin(x_admin_key)
    row = db.kbp_get(pid)
    if not row:
        raise HTTPException(404, "לא נמצא")
    ans = (body.text or "").strip()
    if len(ans) < 3:
        raise HTTPException(400, "תשובה קצרה מדי")
    case = (row.get("case_txt") or "").strip()
    lesson = (f"{case} — {ans}" if case else ans)[:600]
    db.kb_add(lesson, by="אסי (תשובה לשאלת אלה)")
    db.kbp_delete(pid)
    return {"ok": True, "lesson": lesson}


@app.delete("/api/admin/ella/pending/{pid}")
def admin_ella_pending_del(pid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    n = db.kbp_delete(pid)
    if not n:
        raise HTTPException(404, "לא נמצא")
    return {"ok": True}

@app.get("/api/uri-bridge/order")
def bridge_order(phone: str = "", number: str = "", name: str = "",
                 x_bridge_key: Optional[str] = Header(None)):
    """בדיקת הזמנה לאורי (read-only): לפי טלפון / מספר הזמנה / שם לקוח. מחזיר
    status/items/total/date — כדי שאורי יענה מנתונים אמיתיים ולא ינחש סטטוס/תאריך."""
    _require_bridge(x_bridge_key)
    import wa
    if phone and not number and not name:
        return {"orders": wa._wc_orders_by_phone(phone) or []}
    import os as _os
    import requests as _rq
    base = _os.getenv("WC_STORE_URL", "").rstrip("/")
    auth = (_os.getenv("WC_CONSUMER_KEY", ""), _os.getenv("WC_CONSUMER_SECRET", ""))
    term = (number or name).strip()
    if not base or not auth[0] or not term:
        return {"orders": []}
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                    params={"search": term, "per_page": 5}, auth=auth, timeout=25)
        rows = r.json() if r.ok else []
        if number:  # התאמה מדויקת למספר ההזמנה כשאפשר
            exact = [o for o in rows if str(o.get("number")) == str(number)
                     or str(o.get("id")) == str(number)]
            rows = exact or rows
        out = [{"id": o.get("id"), "number": o.get("number"), "status": o.get("status"),
                "total": o.get("total"), "currency": o.get("currency_symbol") or "₪",
                "date": (o.get("date_created") or "")[:16].replace("T", " "),
                "items": [i.get("name") for i in (o.get("line_items") or [])][:4],
                "customer": " ".join(filter(None, [(o.get("billing") or {}).get("first_name"),
                                                   (o.get("billing") or {}).get("last_name")]))}
               for o in rows[:5]]
        return {"orders": out}
    except Exception:  # noqa: BLE001
        return {"orders": []}


class BridgeNote(BaseModel):
    phone: str
    text: str


@app.post("/api/uri-bridge/note")
def bridge_note(body: BridgeNote, x_bridge_key: Optional[str] = Header(None)):
    """אורי לומד: שומר תובנה על הלקוח כהערה ב-GreenOS (מופיעה בפאנל ℹ️)."""
    _require_bridge(x_bridge_key)
    nid = db.wa_note_add(body.phone, body.text.strip()[:400], "אלה ✨")
    return {"ok": True, "id": nid}


# ── 🛒 הזמנה חיה מתוך הוואטסאפ: WooCommerce order + קישור תשלום PayPlus ──
PAYPLUS_BASE = "https://restapi.payplus.co.il/api/v1.0"
_PP_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")


def _payplus_headers():
    return {"api-key": os.getenv("PAYPLUS_API_KEY", ""),
            "secret-key": os.getenv("PAYPLUS_SECRET_KEY", ""),
            "Content-Type": "application/json", "User-Agent": _PP_UA}


def _payplus_link(amount: float, order_number: str, customer: dict, payments: int = 1) -> dict:
    """יוצר קישור דף תשלום PayPlus עבור ההזמנה. דורש env PAYPLUS_PAGE_UID.
    מחזיר {"link":..., "pru": page_request_uid} — ה-pru משמש לאימות IPN ולבדיקת סטטוס."""
    import requests as _rq
    page_uid = os.getenv("PAYPLUS_PAGE_UID", "").strip()
    if not (page_uid and os.getenv("PAYPLUS_API_KEY")):
        raise HTTPException(400, "PayPlus עוד לא מוגדר (PAYPLUS_PAGE_UID חסר)")
    base_url = (cfg.APP_BASE_URL or "https://gm-transfers.onrender.com").rstrip("/")
    body = {
        "payment_page_uid": page_uid,
        "charge_method": 1,                      # חיוב מיידי
        "amount": round(float(amount), 2),
        "currency_code": "ILS",
        "sendEmailApproval": True,
        "send_failure_callback": False,
        "more_info": f"GreenOS order {order_number}",
        "more_info_2": "GreenOS",
        # אכיפת 3D Secure על כל עסקה (קישור/חיוב טלפוני) — הוראת אסי 12/06.
        # הערה: גם כשה-3DS רץ, המנפיק רשאי לאשר frictionless (בלי קוד SMS) בסכומים קטנים.
        "secure3d": {"activate": True},
        # תוקף הקישור בדקות — בלי זה PayPlus נופל להגדרת הדף (ולעיתים 30 דק' בלבד,
        # קישור שנשלח בוואטסאפ מת לפני שהלקוח פותח — בתאל 48933, 15/07). שבוע.
        "expiry_datetime": os.getenv("PAYPLUS_LINK_EXPIRY_MIN", "10080"),
        "payments": max(1, int(payments or 1)),
        "payments_selected": max(1, int(payments or 1)),   # התשלומים שנבחרו בטופס — מסומנים מראש בדף
        # חזרה אלינו בסיום (נטען בתוך iframe ב-GreenOS) + callback שרת-לשרת
        "refURL_success": f"{base_url}/pay-done?ok=1",
        "refURL_failure": f"{base_url}/pay-done?ok=0",
        "refURL_cancel": f"{base_url}/pay-done?ok=0",
        "refURL_callback": f"{base_url}/api/payplus/ipn",
        "customer": {
            "customer_name": (customer.get("name") or "").strip()[:60] or "לקוח",
            "email": customer.get("email") or "",
            "phone": customer.get("phone") or "",
        },
    }
    r = _rq.post(f"{PAYPLUS_BASE}/PaymentPages/generateLink",
                 headers=_payplus_headers(), json=body, timeout=40)
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        j = {}
    data = j.get("data") or {}
    link = data.get("payment_page_link") or data.get("link") or ""
    if r.status_code != 200 or not link:
        logger.warning("payplus link failed %s: %s", r.status_code, r.text[:300])
        raise HTTPException(502, f"PayPlus דחה את הבקשה ({r.status_code}): {str(j)[:150]}")
    pru = data.get("page_request_uid") or link.rstrip("/").rsplit("/", 1)[-1]
    # utm_source — כך עמודת "מקור" בדשבורד PayPlus תציג GreenOS במקום "לא ידוע"
    link += ("&" if "?" in link else "?") + "utm_source=GreenOS&utm_medium=greenos"
    return {"link": link, "pru": pru}



def _pp_tx_by_amount(pru: str, amount: float) -> Optional[dict]:
    """רשת ביטחון ל-IPN: מחפש בדוח העסקאות של PayPlus עסקה בסכום המבוקש.

    ⚠️ למה זה קיים: `PaymentPages/ipn` נשען על כך שהבקשה נרשמה ונענתה, ובקישור
    עצמאי (standalone) הוא החזיר `paid:false` בזמן שהתשלום **כן** נקלט —
    ההפרש ₪172 על הזמנה 49439 (אסי, 30/07/2026). כל מעקב אוטומטי שנשען על
    התשובה הזאת היה מפספס תשלומים. דוח העסקאות הוא מקור האמת.

    ⚠️ ההתאמה לפי סכום בחלון של 48 שעות ולא לפי pru — הדוח אינו מחזיר את ה-pru.
    לכן מוחזר ה-uuid בלבד, כדי שהקורא יוכל לאמת מול הדוח ולא כדי לזהות לקוח."""
    import datetime as _dt
    import requests as _rq
    ag = int(round(float(amount or 0) * 100))
    if ag <= 0:
        return None
    today = _dt.date.today()
    try:
        d = _rq.post(f"{PAYPLUS_BASE}/TransactionReports/TransactionsHistory",
                     headers=_payplus_headers(), timeout=45,
                     json={"terminal_uid": os.getenv("PAYPLUS_TERMINAL_UID", ""),
                           "filter": {"fromDate": (today - _dt.timedelta(days=1)).strftime("%Y-%m-%d"),
                                      "untilDate": (today + _dt.timedelta(days=1)).strftime("%Y-%m-%d")},
                           "skip": 0, "take": 500}).json()
    except Exception as e:  # noqa: BLE001
        logger.warning("payplus tx-by-amount failed: %s", e)
        return None
    for t in (d.get("transactions") or []):
        if str(t.get("uncancelled_amount") or "") == str(ag):
            return {"transaction_uid": t.get("uuid"), "number": t.get("number"),
                    "created_at": t.get("created_at"), "amount": float(amount),
                    "source": "report"}
    return None


def _payplus_ipn_check(pru: str) -> Optional[dict]:
    """אימות שרת-לשרת מול PayPlus: מה מצב הבקשה pru? מחזיר את ה-data אם שולם בהצלחה."""
    import requests as _rq
    if not pru:
        return None
    try:
        r = _rq.post(f"{PAYPLUS_BASE}/PaymentPages/ipn",
                     headers=_payplus_headers(),
                     json={"payment_request_uid": pru, "related_transaction": False},
                     timeout=30)
        j = r.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("payplus ipn check error: %s", e)
        return None
    res = j.get("results") or {}
    data = j.get("data") or {}
    if r.status_code == 200 and res.get("status") == "success" and str(
            data.get("status_code") or "") in ("000", "0"):
        return data
    return None


def _pp_tx_fields(d: dict) -> dict:
    """מנרמל פרטי עסקה משני המבנים של PayPlus (callback שטוח / IPN-API מקונן)."""
    tx = d.get("transaction") or {}
    card = ((d.get("data") or {}).get("card_information")
            or d.get("card_information") or {})
    g = lambda *keys: next((str(src.get(k)) for src in (d, tx, card)
                            for k in keys if src.get(k) not in (None, "")), "")
    return {
        "tx": g("transaction_uid", "uid"),
        "number": g("transaction_number", "number"),
        "approval": g("approval_num", "approval_number"),
        "voucher": g("voucher_num", "voucher_number"),
        "four_digits": g("four_digits"),
        "id_number": g("identification_number"),   # ת.ז בעל הכרטיס (חובה בכל עסקה)
        "brand": g("brand_name"),
        "payments": g("number_of_payments", "payments"),
        "amount": g("amount"),
        "date": g("date", "transaction_date"),
        "method": g("method", "payment_method"),
        "status_code": g("status_code"),
        "pru": g("page_request_uid", "payment_page_request_uid", "payment_request_uid"),
        "more_info": g("more_info"),
    }


def _pp_mark_paid(order_id: int, f: dict) -> bool:
    """מעדכן הזמנת WC לשולם: סטטוס 'בטיפול' + פרטי העסקה בשדות meta. אידמפוטנטי."""
    import requests as _rq
    creds = _wc_creds()
    if not creds:
        return False
    base, k, s = creds
    try:
        cur = _rq.get(f"{base}/wp-json/wc/v3/orders/{order_id}", auth=(k, s), timeout=30)
        if not cur.ok:
            return False
        o = cur.json()
        already = any(m.get("key") == "greenos_payplus_tx" and m.get("value")
                      for m in (o.get("meta_data") or []))
        if already and o.get("status") in ("processing", "completed"):
            return True  # כבר עודכן (IPN כפול / poll מקביל)
        meta = [{"key": f"greenos_payplus_{mk}", "value": str(f.get(fk) or "")}
                for mk, fk in (("tx", "tx"), ("approval", "approval"),
                               ("voucher", "voucher"), ("4digits", "four_digits"),
                               ("idnum", "id_number"),
                               ("brand", "brand"), ("payments", "payments"),
                               ("amount", "amount"), ("date", "date"))]
        r = _rq.put(f"{base}/wp-json/wc/v3/orders/{order_id}",
                    json={"status": "processing", "set_paid": True,
                          "transaction_id": f.get("tx") or "",
                          "payment_method": "payplus",
                          "payment_method_title": "כרטיס אשראי (PayPlus)",
                          "meta_data": meta},
                    auth=(k, s), timeout=30)
        if r.ok:
            try:  # הערה פנימית על ההזמנה — נראית למוקדנים ב-WC
                _rq.post(f"{base}/wp-json/wc/v3/orders/{order_id}/notes",
                         json={"note": (f"GreenOS · PayPlus: התשלום אושר ✓ "
                                        f"עסקה {f.get('tx') or '?'} · אישור {f.get('approval') or '?'} · "
                                        f"{f.get('brand') or ''} ****{f.get('four_digits') or ''} · "
                                        f"{f.get('payments') or 1} תשלומים")},
                         auth=(k, s), timeout=20)
            except Exception:  # noqa: BLE001
                pass
            logger.info("order %s marked paid (tx %s)", order_id, f.get("tx"))
            try:  # שולם → סריקת העברה-לאתר מיידית, בלי לחכות לג'וב של 5 הדק'
                scheduler.add_job(_auto_transfer_job, "date",
                                  id=f"auto_tr_now_{order_id}", replace_existing=True)
            except Exception:  # noqa: BLE001
                pass
            return True
        logger.warning("order paid-update failed %s: %s", r.status_code, r.text[:200])
    except Exception as e:  # noqa: BLE001
        logger.warning("mark-paid error for order %s: %s", order_id, e)
    return False


# ── טריאז' הונאות להזמנות קוד דיגיטלי ───────────────────────────────────────
# מושך את נתוני העסקה החיים מ-PayPlus (3DS, כרטיס זר) שאינם ב-meta של WC,
# ומשקלל אותם עם עקביות-שם / ערך / כמות / velocity לציון 🟢/🟡/🔴 + נימוקים.
# הכל קריאה-בלבד; לעולם לא מבצע פעולה — רק מספק חיווי לאדם.

# ⚠️ מדויק בכוונה: לא "xbox"/"playstation"/"steam" לבד — אחרת אביזרי גיימינג פיזיים
# ("בקר טיסה ל-Xbox", "אוזניות PlayStation") נתפסים כקוד דיגיטלי (באג 48600, 10/07).
# מקור-האמת האמיתי הוא מיפוי Stellr (_is_digital בודק אותו קודם); אלה רק גיבוי-שם.
_DIGITAL_MARKERS = ("קוד דיגיטלי", "קוד טעינה", "gift card", "גיפט קארד", "כרטיס מתנה",
                    "ארנק דיגיטלי", "game pass", "xbox live", "xbox gift", "psn",
                    "playstation gift", "steam wallet", "voucher דיגיטלי")


def _order_is_digital(li) -> bool:
    """פריט = קוד דיגיטלי? מקור אמת: ממופה ל-Stellr (מדויק, לא תופס אביזרים פיזיים);
    גיבוי: מילות-מפתח מדויקות בשם. משמש טריאז' + הנפקה."""
    key_v = f"{li.get('product_id')}:{li.get('variation_id') or 0}"
    if db.stellr_map_get(key_v) or db.stellr_map_get(str(li.get("product_id"))):
        return True
    nm = str(li.get("name") or "").lower()
    return any(m.lower() in nm for m in _DIGITAL_MARKERS)


def _pp_view_tx(tuid: str) -> Optional[dict]:
    """נתוני עסקה מלאים מ-PayPlus לפי transaction_uid (מה ש-WC לא חושף:
    secure3D + card_foreign). מחזיר את data[0] או None."""
    import requests as _rq
    if not tuid:
        return None
    try:
        r = _rq.post(f"{PAYPLUS_BASE}/Transactions/view",
                     headers=_payplus_headers(),
                     json={"transaction_uid": tuid}, timeout=30)
        j = r.json()
        if (j.get("results") or {}).get("status") == "success":
            data = j.get("data") or []
            return data[0] if data else None
    except Exception as e:  # noqa: BLE001
        logger.warning("payplus view tx error: %s", e)
    return None


def _pp_card_bin(tuid: str, order_iso: str = "") -> str:
    """BIN (6 ספרות ראשונות של הכרטיס) לעסקה — מ-TransactionReports/TransactionsHistory
    בחלון תאריכים סביב ההזמנה (Transactions/view לא נותן BIN, ופילטר transaction_uid
    לא אמין). מטמון קבוע לכל tuid (גם ריק, למניעת חזרה)."""
    tuid = (tuid or "").strip()
    if not tuid:
        return ""
    ck = f"ppbin:{tuid}"
    try:
        cached = db.sales_state_get(ck)
        if cached:
            return cached
    except Exception:  # noqa: BLE001
        pass
    import requests as _rq
    import datetime as _dt
    # חלון ±2 ימים סביב ההזמנה (ברירת מחדל: 4 ימים אחרונים)
    try:
        base_d = _dt.datetime.fromisoformat((order_iso or "").replace("Z", "")[:19]) \
            if order_iso else _dt.datetime.utcnow()
    except Exception:  # noqa: BLE001
        base_d = _dt.datetime.utcnow()
    frm = (base_d - _dt.timedelta(days=2)).strftime("%Y-%m-%d")
    to = (base_d + _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    bin6 = ""
    try:
        # ⚠️ הפורמט הנכון של TransactionReports: filter:{fromDate,untilDate}+skip/take —
        # לא from_date/page (שמוחזר עליהם count=0 בשקט; נראה כמו rate-limit אבל זה פורמט)
        for skip in range(0, 1500, 500):
            r = _rq.post(f"{PAYPLUS_BASE}/TransactionReports/TransactionsHistory",
                         headers=_payplus_headers(),
                         json={"terminal_uid": os.getenv("PAYPLUS_TERMINAL_UID", ""),
                               "filter": {"fromDate": frm, "untilDate": to},
                               "skip": skip, "take": 500}, timeout=40)
            j = r.json()
            txs = j.get("transactions") or []
            hit = next((t for t in txs if t.get("uuid") == tuid), None)
            if hit:
                bin6 = str((hit.get("information") or {}).get("card_bin") or "")
                break
            if len(txs) < 500:
                break
    except Exception as e:  # noqa: BLE001
        logger.warning("payplus bin fetch error: %s", e)
    try:
        db.sales_state_set(ck, bin6)
    except Exception:  # noqa: BLE001
        pass
    return bin6


def _bin_lookup(bin6: str) -> dict:
    """מודיעין BIN (binlist חינם): סוג כרטיס (prepaid/debit/credit) + מדינה + בנק + מותג.
    מטמון קבוע לכל BIN (לא משתנה) → חוסך בקשות ורייט-לימיט."""
    import json as _json
    bin6 = "".join(ch for ch in str(bin6 or "") if ch.isdigit())[:8]
    if len(bin6) < 6:
        return {}
    ck = f"bin:{bin6}"
    try:
        cached = db.sales_state_get(ck)
        if cached:
            return _json.loads(cached)
    except Exception:  # noqa: BLE001
        pass
    import requests as _rq
    out = {}
    try:
        r = _rq.get(f"https://lookup.binlist.net/{bin6}",
                    headers={"Accept-Version": "3"}, timeout=12)
        if r.status_code == 200:
            j = r.json()
            out = {"scheme": j.get("scheme"), "type": j.get("type"),
                   "brand": j.get("brand"),
                   "country": (j.get("country") or {}).get("alpha2"),
                   "country_name": (j.get("country") or {}).get("name"),
                   "bank": (j.get("bank") or {}).get("name")}
            try:
                db.sales_state_set(ck, _json.dumps(out, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        logger.warning("bin lookup error: %s", e)
    return out


def _norm_name(s: str) -> str:
    """נרמול שם להשוואה: פריקת ישויות HTML, הסרת פיסוק, lower, איחוד רווחים."""
    import html as _html
    import re as _re
    s = _html.unescape(str(s or ""))
    s = _re.sub(r"[^\w֐-׿]+", " ", s)   # אותיות/ספרות/עברית בלבד
    return " ".join(s.lower().split())


# תעתיק עברית↔לטינית לזיהוי "אותו שם בשני כתבים" (יעקב↔Yakov, וקנין↔Vaknin).
# ממפה אות עברית לעיצור לטיני ומצמצם לשלד-עיצורים (בלי תנועות), עם שקילויות b=v/p=f/k=c.
_HEB2LAT = {
    'א': '', 'ב': 'b', 'ג': 'g', 'ד': 'd', 'ה': '', 'ו': 'v', 'ז': 'z',
    'ח': 'h', 'ט': 't', 'י': 'y', 'כ': 'k', 'ך': 'k', 'ל': 'l', 'מ': 'm',
    'ם': 'm', 'נ': 'n', 'ן': 'n', 'ס': 's', 'ע': '', 'פ': 'p', 'ף': 'p',
    'צ': 'z', 'ץ': 'z', 'ק': 'k', 'ר': 'r', 'ש': 's', 'ת': 't',
}
_NAME_EQUIV = str.maketrans({'v': 'b', 'w': 'b', 'q': 'k', 'c': 'k', 'f': 'p'})


def _name_skel(tok: str) -> str:
    """שלד-עיצורים של טוקן: עברית→לטינית, שקילויות, הסרת תנועות/חלשים, כיווץ כפולים."""
    import re as _re
    if any('֐' <= ch <= '׿' for ch in tok):
        tok = "".join(_HEB2LAT.get(ch, ch) for ch in tok)
    s = _re.sub(r"[^a-z]", "", tok.lower()).translate(_NAME_EQUIV)
    s = _re.sub(r"[aeiouyhw]", "", s)
    return _re.sub(r"(.)\1+", r"\1", s)


def _name_skels(name: str) -> set:
    return {sk for t in _norm_name(name).split() if len(sk := _name_skel(t)) >= 2}


def _names_consistent(a: str, b: str) -> bool:
    """עקבי אם: טוקן משותף באותו כתב, או הכלה, או שלד-עיצורים משותף (חוצה-כתב)."""
    na, nb = _norm_name(a), _norm_name(b)
    if not na or not nb:
        return True   # חסר מידע — לא מסמנים כחוסר-עקביות
    if na in nb or nb in na:
        return True
    ta = {t for t in na.split() if len(t) >= 2}
    tb = {t for t in nb.split() if len(t) >= 2}
    if ta & tb:
        return True
    # נסיגת תעתיק: שלד-עיצורים משותף (יעקב↔Yakov). ≥3 עיצורים, או התאמת-הכלה.
    sa, sb = _name_skels(a), _name_skels(b)
    for x in sa:
        for y in sb:
            if x == y or (len(x) >= 3 and x in y) or (len(y) >= 3 and y in x):
                return True
    return False


def _email_name_match(email: str, name: str) -> bool:
    """האם שם הלקוח מופיע בחלק המקומי של המייל (חוצה-כתב, שלד-עיצורים) — סימן
    לגיטימיות חזק כש-IPQS לא מכיר את המייל. תואם: מגד מסאעד↔magudmsaed2907,
    peri↔peri.gold, דניס↔denis.krokos. לא תואם: מחמוד אסעד↔crex.wow.69.
    ההתאמה = שיתוף רצף של ≥3 עיצורים (תופס קיצורי-שם, דוחה צירוף-מקרה)."""
    import re as _re
    local = _re.sub(r"[^a-z]", "", (email or "").split("@", 1)[0].lower())
    loc = _name_skel(local)
    if len(loc) < 3:
        return False
    loc_grams = {loc[i:i + 3] for i in range(len(loc) - 2)}
    for sk in _name_skels(name):
        if len(sk) < 3:
            continue
        if any(sk[i:i + 3] in loc_grams for i in range(len(sk) - 2)):
            return True
    return False


# דומיינים של מייל חד-פעמי/זבל (סימן חזק להונאה בקודים דיגיטליים)
import re as _re_fraud
_re_pickup = _re_fraud.compile(r"נקודת\s*מסירה|איסוף\s*עצמי|מסירה\s*עצמית|pickup", _re_fraud.I)

_DISPOSABLE_DOMAINS = {
    # ⚠️ 18/08/2026: הקרדיט ב-IPQS נגמר ולא מתחדש, ואיתו נפל זיהוי המייל
    # החד-פעמי. הרשימה הזו הייתה 24 דומיינים בלבד — כל בודק-הונאה עוקף אותה.
    # הורחבה, ומעליה יושב Kickbox (חינם, בלי מפתח) ב-_disposable_email.
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "yopmail.com", "trashmail.com", "getnada.com", "sharklasers.com",
    "maildrop.cc", "dispostable.com", "fakeinbox.com", "mohmal.com", "emailondeck.com",
    "throwawaymail.com", "mintemail.com", "tempinbox.com", "33mail.com", "spamgourmet.com",
    "guerrillamail.info", "grr.la", "moakt.com", "tempr.email", "burnermail.io",
    "temp-mail.io", "tempmailo.com", "mailnesia.com", "spam4.me", "byom.de",
    "mytemp.email", "tmpmail.org", "tmpeml.com", "1secmail.com", "1secmail.org",
    "emailfake.com", "fakemail.net", "inboxkitten.com", "mailpoof.com", "linshiyouxiang.net",
    "minuteinbox.com", "mailcatch.com", "anonbox.net", "trbvm.com", "cs.email",
    "vjuum.com", "laafd.com", "txcct.com", "xkx.me", "yomail.info",
    "disbox.net", "dropmail.me", "harakirimail.com", "mail-temp.com", "mailbox52.ga",
    "nowmymail.com", "tempail.com", "tempmailer.com", "wegwerfmail.de", "trashmail.de",
}


def _disposable_email(email: str) -> bool:
    """האם המייל חד-פעמי. רשימה מקומית תחילה, ואז Kickbox (חינם, בלי מפתח).

    ⚠️ למה (אסי, 18/08/2026): IPQS נגמר לו הקרדיט וזה היה מקור הזיהוי. Kickbox
    פתוח, ללא הרשמה וללא מכסה מתועדת — ונבדק מול mailinator/guerrillamail.

    ⛔ נכשל-פתוח: תקלת רשת מחזירה False ולא חוסמת לקוח לגיטימי. הרשימה
    המקומית עובדת גם כשאין רשת, ולכן היא נבדקת ראשונה.
    """
    dom = (email or "").split("@")[-1].strip().lower()
    if not dom or "." not in dom:
        return False
    if dom in _DISPOSABLE_DOMAINS:
        return True
    ck = f"disp:{dom}"
    try:
        cached = db.sales_state_get(ck)
        if cached in ("1", "0"):
            return cached == "1"
    except Exception:  # noqa: BLE001
        pass
    try:
        import requests as _rq
        import urllib.parse as _u          # ⛔ מקומי — אין _up ברמת המודול
        r = _rq.get(f"https://open.kickbox.com/v1/disposable/{_u.quote(email)}", timeout=8)
        val = bool((r.json() or {}).get("disposable")) if r.status_code == 200 else False
    except Exception as e:  # noqa: BLE001
        logger.info("kickbox disposable %s: %s", dom, e)
        return False                      # ⛔ לא חוסמים על תקלת רשת
    try:
        db.sales_state_set(ck, "1" if val else "0")
    except Exception:  # noqa: BLE001
        pass
    return val


# ── מספור טלפון ישראלי ──────────────────────────────────────────────
# ⚠️ החלפה ל-IPQS phone (18/08/2026). ב-98% מ-100 הזמנות אמיתיות שנבדקו
# הלקוח הגיע במספר סלולרי; 07X הוא טווח וירטואלי/VoIP. לכן זיהוי "מספר
# וירטואלי" בישראל הוא **כלל קידומת ודאי**, לא ניחוש של ספק חיצוני —
# מדויק יותר מ-IPQS, בלי קריאת רשת, בלי קרדיטים ובלי השהיה.
_IL_MOBILE = {"050", "052", "053", "054", "055", "057", "058", "059"}
_IL_VIRTUAL = {"072", "073", "074", "076", "077", "078"}
_IL_LANDLINE = {"02", "03", "04", "08", "09"}


def _il_phone_kind(raw) -> str:
    """mobile / virtual / landline / unknown לפי קידומת ישראלית."""
    d = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if d.startswith("972"):
        d = "0" + d[3:]
    if len(d) < 9:
        return "unknown"
    if d[:3] in _IL_MOBILE:
        return "mobile"
    if d[:3] in _IL_VIRTUAL:
        return "virtual"
    if d[:2] in _IL_LANDLINE:
        return "landline"
    return "unknown"


def _proxycheck(ip: str) -> dict:
    """סיווג IP מ-proxycheck: VPN / TOR / Business + ציון סיכון + שם המפעיל.

    ⚠️ למה זה נוסף (אסי, 18/08/2026): ip-api מחזיר hosting=true גם ל-IP של
    גוגל/AWS, ואצלנו זה hard_fraud +3 — כלומר לקוח שגלש דרך שירות ענן לגיטימי
    נצבע אדום. proxycheck מבחין: 8.8.8.8 = Business risk 0, NordVPN = VPN
    risk 73, TOR = risk 100. חינם וללא מפתח.

    ⛔ נכשל-פתוח: תקלה מחזירה {} והמנוע ממשיך על ip-api בלבד.
    """
    ip = (ip or "").strip()
    if not ip:
        return {}
    import json as _json
    ck = f"pxc:{ip}"
    try:
        raw = db.sales_state_get(ck)
        if raw:
            return _json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    try:
        import requests as _rq
        r = _rq.get(f"https://proxycheck.io/v2/{ip}", params={"vpn": 1, "risk": 1}, timeout=10)
        j = r.json() or {}
        if str(j.get("status")) != "ok":
            return {}
        d = j.get(ip) or {}
        out = {"proxy": str(d.get("proxy") or "no") == "yes",
               "type": str(d.get("type") or ""),
               "risk": int(d.get("risk") or 0),
               "operator": str(((d.get("operator") or {}) or {}).get("name") or "")}
    except Exception as e:  # noqa: BLE001
        logger.info("proxycheck %s: %s", ip, e)
        return {}
    try:
        db.sales_state_set(ck, _json.dumps(out, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    return out


def _email_has_mx(email: str) -> bool:
    """האם דומיין המייל יכול בכלל לקבל דואר (MX דרך DNS-over-HTTPS).

    ⚠️ בהזמנת קוד דיגיטלי זה כפול-חשוב: בלי MX **הקוד לא יכול להגיע** —
    זו גם נורת הונאה וגם תקלה תפעולית שעדיף לתפוס לפני ההנפקה.
    חינם, בלי מפתח, בלי מכסה. ⛔ נכשל-פתוח: תקלה מחזירה True.
    """
    dom = (email or "").split("@")[-1].strip().lower()
    if not dom or "." not in dom:
        return True
    ck = f"mx:{dom}"
    try:
        cached = db.sales_state_get(ck)
        if cached in ("1", "0"):
            return cached == "1"
    except Exception:  # noqa: BLE001
        pass
    try:
        import requests as _rq
        r = _rq.get("https://dns.google/resolve", params={"name": dom, "type": "MX"}, timeout=8)
        val = bool((r.json() or {}).get("Answer"))
    except Exception as e:  # noqa: BLE001
        logger.info("mx %s: %s", dom, e)
        return True                       # ⛔ לא חוסמים על תקלת DNS
    try:
        db.sales_state_set(ck, "1" if val else "0")
    except Exception:  # noqa: BLE001
        pass
    return val


def _pos_known_customer(phone) -> bool:
    """האם הטלפון מוכר לנו כלקוח בקופה (קנה פיזית בסניף בעבר).

    ⚠️ למה (אסי, 18/08/2026): עם נפילת IPQS איבדנו את "גיל המייל" — לגיטימייזר
    שהוריד סיכון מלקוחות טובים. בלעדיו המנוע מחמיר יותר וייצר יותר "כתום".
    לקוח שקנה אצלנו בסניף פיזית הוא אות לגיטימיות **חזק יותר** מגיל מייל
    גלובלי — ואף ספק חיצוני לא יכול לתת אותו לנו.

    ⛔ נכשל-פתוח: תקלת רשת/מכסה מחזירה False (לא מוריד סיכון), לעולם לא מעלה.
    """
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if d.startswith("972"):
        d = "0" + d[3:]
    if len(d) < 9:
        return False
    ck = f"posknown:{d}"
    try:
        cached = db.sales_state_get(ck)
        if cached in ("1", "0"):
            return cached == "1"
    except Exception:  # noqa: BLE001
        pass
    try:
        import poller
        rows = poller.client().get_customers(search=d) or []
        val = bool(rows)
    except Exception as e:  # noqa: BLE001
        logger.info("pos known customer %s: %s", d[-4:], e)
        return False
    try:
        db.sales_state_set(ck, "1" if val else "0")
    except Exception:  # noqa: BLE001
        pass
    return val
    if d[:3] in _IL_MOBILE:
        return "mobile"
    if d[:3] in _IL_VIRTUAL:
        return "virtual"
    if d[:2] in _IL_LANDLINE:
        return "landline"
    return "unknown"


def _ip_geo(ip: str) -> dict:
    """גיאו + זיהוי VPN/פרוקסי/דאטה-סנטר ל-IP (ip-api חינם), מטמון קבוע ב-sales_state."""
    ip = (ip or "").strip()
    if not ip:
        return {}
    import json as _json
    key = f"ipgeo:{ip}"
    try:
        raw = db.sales_state_get(key)
        if raw:
            return _json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    import requests as _rq
    out = {}
    try:
        r = _rq.get(f"http://ip-api.com/json/{ip}",
                    params={"fields": "status,country,countryCode,proxy,hosting,mobile,isp"},
                    timeout=10)
        j = r.json()
        if j.get("status") == "success":
            out = {"cc": j.get("countryCode"), "country": j.get("country"),
                   "proxy": bool(j.get("proxy")), "hosting": bool(j.get("hosting")),
                   "mobile": bool(j.get("mobile")), "isp": j.get("isp")}
            try:
                db.sales_state_set(key, _json.dumps(out, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        logger.warning("ip geo error: %s", e)
    return out


def _ipqs_get(kind: str, value: str) -> dict:
    """קריאת IPQS (phone/email) עם מטמון קבוע — קריטי לחיסכון בקרדיטים (חינם=1000/חודש).
    פעיל רק כש-IPQS_API_KEY מוגדר; אחרת מחזיר {} והמנוע ממשיך כרגיל."""
    key = os.getenv("IPQS_API_KEY", "").strip()
    value = (value or "").strip()
    if not (key and value):
        return {}
    import json as _json
    ck = f"ipqs2_{kind}:{value.lower()}"   # v2 — כולל generic/catch_all (רענון חד-פעמי)
    try:
        raw = db.sales_state_get(ck)
        if raw:
            return _json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    import requests as _rq
    import urllib.parse as _up
    out = {}
    try:
        url = f"https://ipqualityscore.com/api/json/{kind}/{key}/{_up.quote(value)}"
        params = {"country[]": "IL"} if kind == "phone" else {}
        r = _rq.get(url, params=params, timeout=15)
        j = r.json()
        if j.get("success"):
            if kind == "phone":
                out = {"valid": j.get("valid"), "voip": j.get("VOIP"),
                       "active": j.get("active"), "fraud_score": j.get("fraud_score"),
                       "recent_abuse": j.get("recent_abuse"), "line_type": j.get("line_type"),
                       "carrier": j.get("carrier"), "leaked": j.get("leaked"),
                       "risky": j.get("risky"), "prepaid": j.get("prepaid")}
            else:
                out = {"valid": j.get("valid"), "disposable": j.get("disposable"),
                       "fraud_score": j.get("fraud_score"), "recent_abuse": j.get("recent_abuse"),
                       "honeypot": j.get("honeypot"), "leaked": j.get("leaked"),
                       "first_seen": (j.get("first_seen") or {}).get("human"),
                       "first_seen_days": (j.get("first_seen") or {}).get("days"),
                       "deliverability": j.get("deliverability"),
                       "suspect": j.get("suspect"),
                       "generic": j.get("generic"), "catch_all": j.get("catch_all"),
                       "spam_trap": str(j.get("spam_trap_score") or "none")}
            try:
                db.sales_state_set(ck, _json.dumps(out, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
        else:
            logger.warning("ipqs %s not success: %s", kind, str(j.get("message"))[:120])
    except Exception as e:  # noqa: BLE001
        logger.warning("ipqs %s error: %s", kind, e)
    return out


_KNOWN_MAIL_DOMAINS = (
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.co.il", "outlook.com",
    "yahoo.com", "icloud.com", "walla.com", "walla.co.il", "protonmail.com", "proton.me",
)


def _edit_distance_le1(a: str, b: str) -> bool:
    """האם a ו-b נבדלים בשגיאת הקלדה אחת: החלפה, הוספה, מחיקה, או היפוך
    שני תווים סמוכים (gmial↔gmail) — ההיפוך הוא שגיאת ההקלדה הנפוצה ביותר
    ובמרחק לוינשטיין רגיל הוא נספר כשתיים."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
        if len(diff) == 1:                         # החלפה
            return True
        if len(diff) == 2 and diff[1] == diff[0] + 1:   # היפוך סמוכים
            i, j = diff
            return a[i] == b[j] and a[j] == b[i]
        return False
    if la > lb:                                    # מחיקה מ-a
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def _fix_domain_typo(dom: str) -> str:
    """דומיין שנבדל בתו אחד מספק מוכר → הספק המוכר (gmail.cim → gmail.com).

    ⛔ מוגבל לרשימת ספקים מוכרים בכוונה: שני דומיינים *אמיתיים* שנבדלים בתו
    אחד קיימים, ואיחוד עיוור שלהם היה מטשטש זהויות שונות באמת."""
    if not dom or dom in _KNOWN_MAIL_DOMAINS:
        return dom
    for known in _KNOWN_MAIL_DOMAINS:
        if _edit_distance_le1(dom, known):
            return known
    return dom


def _canon_email(email: str) -> str:
    """נרמול מייל לזיהוי כפילות-זהות: הסרת +תגית, ולג'ימייל גם הסרת נקודות
    (a.b+x@gmail = ab@gmail) — טריק נפוץ ליצירת 'מיילים שונים' שהם אותה תיבה."""
    e = (email or "").strip().lower()
    if "@" not in e:
        return e
    local, dom = e.rsplit("@", 1)
    local = local.split("+", 1)[0]
    # ⚠️ 20/09/2026 (הזמנה 51895): לקוח חוזר עם 3 הזמנות שסופקו נצבע אדום כי
    # בהזמנה אחת הוא הקליד idocemex@gmail.cim במקום .com. הגרף ספר "2 מיילים"
    # על אותו כרטיס והדליק hard_fraud לצמיתות. שגיאת הקלדה של תו אחד בדומיין
    # מוכר = אותה תיבה, לא זהות שנייה.
    dom = _fix_domain_typo(dom)
    if dom in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        dom = "gmail.com"
    return f"{local}@{dom}"


def _wa_signal(phone: str, order_name: str, order_ts: float = 0) -> dict:
    """סיגנל WhatsApp מ-DB שלנו + pushname. reachability נחשב legitimizer רק אם הלקוח
    היה מוכר **לפני** ההזמנה (הודעה נכנסת ראשונה ≤ מועד ההזמנה). קשר שנוצר רק *אחרי*
    ההזמנה (רדף אחרי הקוד) אינו reachability — גם רמאי עושה זאת. ⚠️ שם ניתן לזייף."""
    out = {"known": False, "contacted_after": False, "after_hours": None,
           "wa_name": None, "name_match": None, "last_in_days": None,
           "first_in_days": None}
    try:
        import time as _t
        now = _t.time()
        p = _il_phone(phone)
        c = db.wa_contact_get(p)
        first_in = db.wa_first_inbound_ts(p)
        if c:
            out["wa_name"] = c.get("name") or None
            lin = c.get("last_in_ts") or 0
            if lin:
                out["last_in_days"] = int((now - float(lin)) / 86400)
            if out["wa_name"] and order_name:
                out["name_match"] = _names_consistent(order_name, out["wa_name"])
        if first_in:
            out["first_in_days"] = int((now - float(first_in)) / 86400)
            if not order_ts:                          # אין תאריך — נסיגה להתנהגות הישנה
                out["known"] = True
            elif first_in <= order_ts:                # פנייה אמיתית *לפני* ההזמנה (בלי חלון קדימה)
                out["known"] = True                   # ⚠️ בלי grace — אחרת תשובה לאישור-הזמנה
            else:                                     # האוטומטי (דקות אחרי) נספרת בטעות כ"לפני"
                out["contacted_after"] = True
                out["after_hours"] = round((float(first_in) - order_ts) / 3600, 1)
    except Exception:  # noqa: BLE001
        pass
    return out


def _repeat_customer(email: str, exclude_id) -> int:
    """כמה הזמנות *שהושלמו* בעבר לאותו מייל — עוגן-ירוק חזק (לקוח חוזר נקי)."""
    if not email:
        return 0
    try:
        base, k, s = _wc_creds()
        import requests as _rq
        r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                    params={"search": email, "per_page": 20, "status": "completed"},
                    auth=(k, s), timeout=25)
        if r.ok:
            ce = _canon_email(email)
            return sum(1 for x in r.json() if str(x.get("id")) != str(exclude_id)
                       and _canon_email((x.get("billing") or {}).get("email") or "") == ce)
    except Exception:  # noqa: BLE001
        pass
    return 0


def _fraud_graph_build(orders: list) -> dict:
    """אינדקס גרף-זהות מ-N הזמנות אחרונות: כרטיס/IP → זהויות (שם+מייל+מספר).
    משמש לזיהוי 'אותו כרטיס/IP על פני שמות ומיילים שונים' = בדיקת-כרטיסים/כנופייה."""
    cards, ips = {}, {}
    for o in orders:
        meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
        b = o.get("billing") or {}
        num = str(o.get("number"))
        name = _norm_name(f"{b.get('first_name','')} {b.get('last_name','')}")
        email = _canon_email(b.get("email") or "")
        ip = str(o.get("customer_ip_address") or "")
        c4 = str(meta.get("payplus_four_digits") or "")
        brand = str(meta.get("payplus_brand_name") or "")
        ent = [num, name, email]
        if c4:
            cards.setdefault(f"{c4}|{brand}", []).append(ent)
        if ip:
            ips.setdefault(ip, []).append(ent)
    cards = {k: v[:12] for k, v in cards.items()}
    ips = {k: v[:12] for k, v in ips.items()}
    return {"cards": cards, "ips": ips}


def _fraud_graph_map() -> dict:
    import json as _json
    try:
        raw = db.sales_state_get("fraud_graph")
        g = _json.loads(raw) if raw else {}
        return g if isinstance(g, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _distinct_identities(entries: list, self_num: str):
    """מתוך רשימת [num,name,email] — כמה שמות/מיילים *שונים* (כולל ההזמנה הנוכחית)."""
    names = {e[1] for e in entries if e[1]}
    emails = {e[2] for e in entries if e[2]}
    others = [e for e in entries if e[0] != self_num]
    return names, emails, others


def _fraud_triage(o: dict, meta: dict, graph: Optional[dict] = None,
                  force: bool = False) -> Optional[dict]:
    """טריאז' הונאות מבוסס-סיגנלים-קשים-לזיוף. None אם אין פריט קוד דיגיטלי (אלא אם
    force=True — סריקה לפי-דרישה גם למוצר פיזי, עם סיגנלי כתובת/נקודת-מסירה).
    רשת(IP/VPN/geo) · גרף שכפול-כרטיס/IP · שלמות תשלום(3DS) · מייל חד-פעמי · ערך/כמות.
    שם = סימן שולי בלבד (מי שיש לו אשראי גנוב יודע את שם בעל הכרטיס). חיווי-בלבד."""
    items = o.get("line_items") or []
    digital = [li for li in items if _order_is_digital(li)]
    is_digital_order = bool(digital)
    if not is_digital_order and not force:
        return None

    # ── Blender Pay: חברת מימון חיצונית — הבדיקות והסיכון אצלם, משלמים לנו אחרי
    # אישור. אין מה לאמת מצידנו (ולא שורפים IPQS/PayPlus על זה). (אסי, 02/07)
    pm = (str(o.get("payment_method") or "") + " "
          + str(o.get("payment_method_title") or "")).lower()
    if "blender" in pm:
        _paid_b = bool(o.get("date_paid"))
        return {
            "level": "green" if _paid_b else "gray",
            "protected": True, "hard_fraud": False, "risk": 0,
            "headline": ("Blender Pay — מימון חיצוני: הבדיקות והסיכון אצל Blender"
                         + ("" if _paid_b else " (העסקה טרם אושרה/שולמה)")),
            "action": ("אין צורך באימות מצידנו — Blender מאשרים ומשלמים לנו אחרי הבדיקות שלהם"
                       if _paid_b else
                       "ניסיון Blender שלא הושלם — אם יאושר, Blender נושאים בסיכון; אין פעולה"),
            "reasons": ["ℹ️ תשלום דרך Blender Pay (הוראת קבע/מימון) — האימות והסיכון "
                        "בצד Blender, לא אצלנו"],
            "signals": {"paid": _paid_b, "method": "Blender Pay",
                        "is_digital": is_digital_order,
                        "total": float(o.get("total") or 0)},
        }

    if graph is None:
        graph = _fraud_graph_map()

    b = o.get("billing") or {}
    num = str(o.get("number"))
    billing_name = f"{b.get('first_name','')} {b.get('last_name','')}".strip()
    pay_name = str(meta.get("payplus_customer_name") or "").strip()
    email = str(b.get("email") or "")
    dom = email.split("@")[-1].lower() if "@" in email else ""
    ip = str(o.get("customer_ip_address") or "")
    device = str(meta.get("_wc_order_attribution_device_type") or "")
    try:
        total = float(o.get("total") or 0)
    except Exception:  # noqa: BLE001
        total = 0.0
    code_qty = sum(int(li.get("quantity") or 0) for li in digital)

    # ── עסקה חיה מ-PayPlus (3DS + כרטיס זר) ──
    # הזמנת אתר: מפתחות payplus_* (התוסף). הזמנת GreenOS (קישור תשלום): greenos_payplus_*
    tuid = str(meta.get("payplus_transaction_uid")
               or meta.get("greenos_payplus_tx") or "")
    # GreenOS ישן: יש רק pru (בלי tx) — ממירים דרך אימות IPN (במטמון pputx:<pru>)
    if not tuid:
        pru = str(meta.get("greenos_payplus_pru") or "")
        if pru:
            try:
                tuid = db.sales_state_get(f"pputx:{pru}") or ""
            except Exception:  # noqa: BLE001
                tuid = ""
            if not tuid:
                ipn = _payplus_ipn_check(pru)
                if ipn:
                    tuid = str(_pp_tx_fields(ipn).get("tx") or "")
                    if tuid:
                        try:
                            db.sales_state_set(f"pputx:{pru}", tuid)
                        except Exception:  # noqa: BLE001
                            pass
    method = (str(meta.get("payplus_method") or meta.get("payplus_clearing_name") or "")).strip()
    c4 = str(meta.get("payplus_four_digits") or meta.get("greenos_payplus_4digits") or "")
    brand = str(meta.get("payplus_brand_name") or meta.get("greenos_payplus_brand") or "")
    card_issuer = str(meta.get("payplus_issuer_name") or "")
    s3d = None
    foreign = None
    view = _pp_view_tx(tuid) if tuid else None
    if view:
        tr = view.get("transaction") or {}
        ci = (view.get("data") or {}).get("card_information") or {}
        s3d = bool((tr.get("secure3D") or {}).get("status"))
        fv = str(ci.get("card_foreign") or "0")
        foreign = fv not in ("0", "", "None")
        c4 = c4 or str(ci.get("four_digits") or "")
        brand = brand or str(ci.get("brand_name") or "")
        card_issuer = card_issuer or str(ci.get("issuer_name") or ci.get("clearing_name") or "")
        if not method:   # GreenOS לא שומר method — גוזרים מהסולק בעסקה החיה
            cn = str(ci.get("clearing_name") or "")
            method = "Bit" if "bit" in cn.lower() else "credit-card"
    if not method and tuid:
        method = str(o.get("payment_method_title") or "credit-card")
    # שולם גם בלי עסקת PayPlus מזוהה (חיוב ידני/היסטורי) — לפי date_paid של WC
    paid = bool(tuid) or bool(o.get("date_paid"))
    paid_no_tx = paid and not tuid

    # ── מודיעין BIN (6 ספרות → binlist): סוג כרטיס (נטען!) + מדינה + בנק ──
    card_bin = _pp_card_bin(
        tuid, str(o.get("date_created_gmt") or o.get("date_created") or "")) if tuid else ""
    binf = _bin_lookup(card_bin) if card_bin else {}
    card_type = str(binf.get("type") or "")          # credit / debit / prepaid
    bin_country = binf.get("country")                # קוד מדינה אמין יותר מ-card_foreign
    if bin_country and bin_country != "IL":          # BIN חושף כרטיס זר גם כש-card_foreign פספס
        foreign = True
    elif bin_country == "IL":                        # BIN ישראלי גובר על דגל card_foreign שגוי
        foreign = False                              # (47322: הפועלים-IL סומן 'זר' ע"י PayPlus)

    is_card = bool(method) and ("card" in method.lower() or "אשראי" in method
                                or method.lower() in ("credit-card", "credit card"))
    is_wallet = any(w in method.lower() for w in ("bit", "google", "apple", "wallet"))
    protected = bool(is_card and s3d)   # מוגן מצ'ארג'בק רק אשראי+3DS בפועל
    # ⚠️ שם בעל הכרטיס האמיתי ידוע רק ל-Bit/ארנק (payplus_customer_name = בעל החשבון).
    # לאשראי payplus_customer_name הוא השם שהוזן בצ'קאאוט — לא בעל הכרטיס. לכן השוואת-שם
    # (name_mismatch/third_party) תקפה רק ל-Bit/ארנק; לאשראי חובה להצליב מול צילום הכרטיס.
    card_owner_known = bool(is_wallet)

    risk = 0
    reasons = []
    hard_fraud = False   # אינדיקציית-הונאה אמיתית (לא רק סיכון-כספי) — גוברת על "מוגן"
    if paid_no_tx:
        reasons.append("ℹ️ ההזמנה שולמה אך אין עסקת PayPlus מזוהה בנתונים "
                       "(חיוב ידני/היסטורי) — אין נתוני 3DS/כרטיס לבדיקה")
    # אימות Turnstile נכשל בצ'קאאוט (fail-open): רוב המקרים = רשת/דפדפן של לקוח לגיטימי,
    # לכן מידע בלבד (0 סיכון). מוצג כדי שנוכל ללמוד את הדפוס ולהצליב עם דגלים אחרים.
    if str(meta.get("_gm_turnstile_failed") or "") == "1":
        _tsr = str(meta.get("_gm_turnstile_fail_reason") or "").strip()
        reasons.append("ℹ️ אימות Turnstile לא הושלם בצ'קאאוט (הזמנה עברה fail-open) — "
                       "לרוב רשת/דפדפן חוסמים, לא חשד כשלעצמו"
                       + (f" · {_tsr[:120]}" if _tsr else ""))

    # ── 1) רשת: VPN/פרוקסי/דאטה-סנטר + מדינת IP (הכי קשה לזיוף) ──
    geo = _ip_geo(ip) if ip else {}
    ip_cc = geo.get("cc")
    # iCloud Private Relay: אפל מנתבת ספארי דרך Cloudflare/Akamai — ip-api מסמן
    # proxy/hosting למרות שזה פיצ'ר פרטיות ברירת-מחדל של אייפון, לא VPN שנבחר
    # (כיול 47935: לקוח נקי לגמרי קיבל אדום רק בגלל זה). IL + ספק רילי ידוע → מידע בלבד.
    _isp = str(geo.get("isp") or "").lower()
    _relay = bool((geo.get("proxy") or geo.get("hosting")) and ip_cc == "IL"
                  and any(k in _isp for k in ("cloudflare", "akamai", "icloud", "apple")))
    if _relay:
        reasons.append("ℹ️ גלישה דרך iCloud Private Relay של Apple — פיצ'ר פרטיות רגיל "
                       "באייפון (לא VPN חשוד)")
    # ⚠️ ip-api מסמן proxy/hosting גם לספקים לגיטימיים. proxycheck מבחין בין
    # ספק תקין לבין VPN/TOR — בלעדיו לקוח נקי נצבע אדום.
    #
    # ⚠️ 18/09/2026 (הזמנה 51871): החידוד הזה היה מחובר רק לענף hosting, בעוד
    # ענף proxy הדליק hard_fraud על סמך ip-api לבדו. התוצאה: כל ספק אזורי קטן
    # שמשתמש ב-CGNAT נצבע אדום. במקרה שנתפס — 3samnet (AS200742), ספק רשום
    # ב-RIPE שמשרת את מזרח ירושלים: ip-api אמר proxy=true, proxycheck אמר
    # Business/סיכון 0/מכשיר אחד על הכתובת. לקוח תקין לגמרי נחסם.
    _pxc = _proxycheck(ip) if ip else {}
    _pxc_clean = bool(_pxc and not _pxc.get("proxy") and _pxc.get("risk", 100) <= 20)
    if geo.get("proxy") and not _relay:
        if _pxc_clean:
            reasons.append(
                f"ℹ️ ip-api סימן את ה-IP כפרוקסי, אך proxycheck מזהה ספק תקין "
                f"({_isp or _pxc.get('operator') or '?'} · {_pxc.get('type') or '?'} · "
                f"ציון סיכון {_pxc.get('risk')}) — לא נחשב דגל")
        else:
            risk += 3; hard_fraud = True
            reasons.append("ההזמנה בוצעה דרך VPN/פרוקסי")
    if _pxc.get("type") == "TOR":
        risk += 4; hard_fraud = True
        reasons.append("גלישה דרך רשת TOR — הסתרת זהות מכוונת")
    elif _pxc.get("proxy") and _pxc.get("type") == "VPN":
        risk += 3; hard_fraud = True
        _op = _pxc.get("operator")
        reasons.append(f"ההזמנה בוצעה דרך VPN{' (' + _op + ')' if _op else ''} "
                       f"— ציון סיכון {_pxc.get('risk')}")
    elif geo.get("hosting") and not _relay:
        if _pxc_clean:
            reasons.append(f"ℹ️ IP של ספק ענן ({_isp or _pxc.get('type')}) אך אינו VPN/פרוקסי "
                           f"(ציון סיכון {_pxc.get('risk')}) — לא נחשב דגל")
        else:
            risk += 3; hard_fraud = True
            reasons.append("IP של שרת/דאטה-סנטר (לא גולש רגיל)")
    if ip_cc and ip_cc != "IL":
        risk += 2
        reasons.append(f"IP ממדינה זרה ({ip_cc})")
    # כרטיס זר + IP זר = צירוף עקבי-הונאה; כרטיס זר לבד (IP ישראלי) = חלש יותר
    if foreign and ip_cc and ip_cc != "IL":
        risk += 2; hard_fraud = True
        reasons.append(f"כרטיס זר ({bin_country or '?'}) + IP זר ({ip_cc}) — צירוף עקבי-הונאה")
    elif foreign:
        risk += 1
        reasons.append(f"כרטיס זר ({bin_country or 'card_foreign'}) — IP ישראלי (יכול להיות תושב/עולה)")
    # כרטיס נטען/prepaid — אנונימי, קשה לקשור לבעלים (וקטור 46847/45571)
    if card_type == "prepaid":
        risk += 2
        reasons.append(f"כרטיס נטען/prepaid ({binf.get('brand') or ''}{' · '+binf.get('bank') if binf.get('bank') else ''}) "
                       "— אנונימי, קשה לקשור לבעל ההזמנה")

    # ── 2) גרף: אותו כרטיס/IP על פני זהויות שונות = בדיקת-כרטיסים ──
    if c4:
        ck = f"{c4}|{brand}"
        ents = (graph.get("cards") or {}).get(ck, [])
        names, emails_s, others = _distinct_identities(ents, num)
        # ⚠️ חובה _canon_email — הגרף שומר מיילים מנורמלים (ג'ימייל בלי נקודות);
        # הוספת המייל הגולמי יצרה "2 מיילים" מדומים לכל ג'ימייל עם נקודה (באג 47994/48013)
        names.add(_norm_name(billing_name)); emails_s.add(_canon_email(email))
        # ⚠️ 20/09/2026: קארדינג מוגדר ב*שמות* שונים על אותו כרטיס. שם זהה עם
        # כמה מיילים הוא לרוב אותו אדם (מייל פרטי/עבודה, או שגיאת הקלדה) —
        # לא סיבה ל-hard_fraud. ריבוי שמות ממשיך להדליק במלוא העוצמה.
        if others and len(names) == 1 and len(emails_s) >= 2:
            risk += 1
            reasons.append(f"ℹ️ אותו כרטיס (****{c4}) עם {len(emails_s)} כתובות מייל "
                           f"אך שם זהה ({next(iter(names))}) — לרוב אותו אדם, לא קארדינג")
        elif others and (len(names) >= 2 or len(emails_s) >= 2):
            risk += 4; hard_fraud = True
            reasons.append(f"אותו כרטיס (****{c4}) שימש ליותר מזהות אחת "
                           f"({len(names)} שמות / {len(emails_s)} מיילים)")
    ip_orders = None
    ip_identities = None
    if ip:
        ents = (graph.get("ips") or {}).get(ip, [])
        names, emails_s, others = _distinct_identities(ents, num)
        names.add(_norm_name(billing_name)); emails_s.add(_canon_email(email))
        # ⚠️ הנתון עצמו מוצג תמיד, לא רק כשהוא חשוד: "כמה הזמנות מה-IP הזה" היה
        # הסימן החזק ביותר בטריאז 49342, ולא היה מוצג כלל (אסי, 28/07/2026).
        # IP יחיד עם הזמנה אחת הוא ראיה **מרגיעה**, ובלעדיו הבודק עובד בעיוורון.
        # ⚠️ רשומות הגרף **כוללות כבר** את ההזמנה הנוכחית (ראה _distinct_identities),
        # ולכן +1 ספר אותה פעמיים והציג "2 הזמנות" על IP עם הזמנה אחת — סימן
        # מדאיג-שווא בדיוק במקום שאמור להרגיע (28/07/2026).
        _nums = {e[0] for e in ents if e and e[0]}
        _nums.add(num)
        ip_orders = len(_nums)
        ip_identities = len(emails_s)
        # IP משותף רגיש ל-CGNAT סלולרי → דורש גם שמות וגם מיילים שונים, ולא סלולרי
        if others and len(names) >= 2 and len(emails_s) >= 2 and not geo.get("mobile"):
            risk += 2
            reasons.append(f"אותו IP שימש {len(emails_s)} מיילים / {len(names)} שמות שונים")
        elif ip_orders == 1:
            reasons.append("✅ הזמנה יחידה מה-IP הזה — אין דפוס של ריבוי חשבונות (קארדינג)")

    # ── 3) מייל: חד-פעמי (רשימה סטטית + IPQS) + ציון סיכון + abuse + גיל ──
    ipqs_email = _ipqs_get("email", email)
    email_established = False
    fs_human = ""
    # ⚠️ IPQS מת (קרדיט נגמר 18/08/2026) — הזיהוי עבר לרשימה המורחבת + Kickbox.
    disposable = _disposable_email(email) or bool(ipqs_email.get("disposable"))
    if disposable:
        risk += 3; hard_fraud = True
        reasons.append("כתובת מייל חד-פעמית")
    # ⛔ בלי MX הקוד הדיגיטלי פשוט לא יכול להגיע — נורת הונאה וגם תקלה תפעולית
    if email and not _email_has_mx(email):
        risk += 2; hard_fraud = True
        reasons.append("לדומיין המייל אין רשומת MX — הכתובת אינה יכולה לקבל דואר, "
                       "והקוד לא יגיע אליה")
    email_real_abuse = False
    email_role = False
    if ipqs_email:
        efs = ipqs_email.get("fraud_score") or 0
        _fs_h0 = str(ipqs_email.get("first_seen") or "")
        _fsd0 = ipqs_email.get("first_seen_days")
        _estab0 = ("year" in _fs_h0) or (isinstance(_fsd0, int) and _fsd0 >= 365)
        # IPQS "מנחש" כשאינו מכיר את המייל (first_seen "now") — הציון היוריסטי, לא מבוסס
        # היסטוריה. במקרה כזה נשענים על סיגנל שאנחנו מחשבים: האם שם הלקוח בתוך המייל.
        _ipqs_unknown_email = ("now" in _fs_h0.lower())
        _email_name_ok = _email_name_match(email, billing_name)
        # honeypot/spam-trap = כתובות שקיימות רק ללכידת abuse → אות חזק אמיתי (hard).
        _strong_abuse = bool(ipqs_email.get("honeypot")
                             or str(ipqs_email.get("spam_trap") or "none") not in ("none", ""))
        # recent_abuse *לבד* על מייל ותיק (שנים) עם ציון נמוך = רעש מדליפת-מידע/רשימת-
        # תפוצה, לא הונאה של הלקוח (כיול 48411: gmail בן 10 שנים, ציון 0, recent_abuse=1
        # → אדום שגוי). ה-fraud_score של IPQS כבר שוקלל — אם הוא נמוך, IPQS עצמו רגוע.
        _recent_ab = bool(ipqs_email.get("recent_abuse"))
        _weak_recent = _recent_ab and not _strong_abuse and _estab0 and efs < 50
        # abuse אמיתי (honeypot/spam-trap, או recent_abuse שאינו רעש) = חזק. לעומת "ציון
        # גבוה" מ-generic/catch_all (office@, דומיין עסקי) = false-positive שכיח, לא הונאה.
        email_real_abuse = _strong_abuse or (_recent_ab and not _weak_recent)
        email_role = bool(ipqs_email.get("generic") or ipqs_email.get("catch_all"))
        if email_real_abuse:
            risk += 2; hard_fraud = True
            reasons.append("המייל סומן ב-IPQS כפעילות זדונית/מלכודת-ספאם (recent abuse)")
        elif _weak_recent:
            reasons.append("ℹ️ המייל הופיע פעם ברשימת abuse של IPQS, אך הוא ותיק (שנים) "
                           "וציון הסיכון שלו נמוך — כנראה רעש מדליפה/רשימת תפוצה, לא הונאה")
        elif efs >= 85 and not email_role and _ipqs_unknown_email:
            # IPQS לא מכיר את המייל → הציון ניחוש. מכריע לפי קוהרנטיות מייל↔שם:
            if _email_name_ok:
                reasons.append(f"✅ IPQS נותן ציון {efs} למייל שאינו מוכר לו (ניחוש היוריסטי), "
                               "אך המייל תואם לשם הלקוח — זהות עקבית, לא חשד")
            else:
                risk += 1
                reasons.append(f"ציון מייל גבוה ב-IPQS ({efs}) על מייל לא-מוכר, "
                               "והמייל אינו תואם לשם הלקוח — זהירות")
        elif efs >= 85 and not email_role:
            risk += 2
            reasons.append(f"ציון סיכון מייל גבוה ב-IPQS ({efs}) — לא מייל עסקי/גנרי")
        elif email_role and efs >= 75:
            reasons.append("ℹ️ מייל עסקי/גנרי (office@ / דומיין catch-all) — IPQS נותן ציון "
                           "גבוה, אך זו תבנית עסקית שכיחה, לא בהכרח הונאה")
        fsd = ipqs_email.get("first_seen_days")
        fs_human = str(ipqs_email.get("first_seen") or "")
        # מייל טרי (שעות/ימים/עד חודש) = חשוד; מייל ותיק (שנים) = זהות מבוססת (אם אין abuse)
        email_fresh = (isinstance(fsd, int) and 0 <= fsd <= 30) or \
            any(w in fs_human for w in ("hour", "minute", "day"))
        email_established = (("year" in fs_human) or (isinstance(fsd, int) and fsd >= 365)) \
            and not email_real_abuse
        # "just now"/"from now" = IPQS פגש את המייל לראשונה בבדיקה שלנו — לא מוכר לו.
        # כיסוי IPQS למיילים ישראליים חלקי → זו הערת-מידע בלבד, לא ניקוד (לקח מ-47488:
        # סימן בודד כזה העביר הזמנה מוגנת-3DS נקייה לצהוב). ניקוד רק כש-IPQS *מכיר*
        # את המייל ויודע שנוצר לאחרונה בפועל.
        ipqs_unknown = ("now" in fs_human.lower())
        # efs>=85 כבר טופל למעלה (עם הכרעת קוהרנטיות שם) — לא לכפול את הערת ה"לא-מוכר"
        if ipqs_unknown and not disposable and efs < 85:
            reasons.append("ℹ️ המייל לא מוכר ל-IPQS (ייתכן חדש/נדיר) — מידע בלבד, לא חשד")
        elif email_fresh and not disposable:
            risk += 1
            reasons.append(f"מייל חדש מאוד (נראה לראשונה: {fs_human or f'{fsd} ימים'})")

    # ── 3.5) טלפון: VoIP/מספר וירטואלי + ציון + abuse (IPQS) ──
    # ── כלל הקידומת הישראלי — עצמאי, ודאי, ובלי קריאת רשת. מחליף את
    # זיהוי ה-VoIP של IPQS באותו משקל בדיוק (hard_fraud, +3).
    _ph_kind = _il_phone_kind(b.get("phone") or "")
    if _ph_kind == "virtual" and is_digital_order:
        risk += 3; hard_fraud = True
        reasons.append("מספר וירטואלי/VoIP (קידומת 07X, לא סלולרי) — דגל חזק לקוד דיגיטלי")
    elif _ph_kind == "virtual":
        risk += 1
        reasons.append("מספר וירטואלי/VoIP (קידומת 07X) — לא סלולרי")
    elif _ph_kind == "landline" and is_digital_order:
        reasons.append("ℹ️ מספר קווי בהזמנת קוד דיגיטלי — לא שכיח, אך אינו סימן הונאה")

    ipqs_phone = _ipqs_get("phone", _il_phone(b.get("phone") or ""))
    if ipqs_phone:
        if ipqs_phone.get("voip"):
            risk += 3; hard_fraud = True
            reasons.append("מספר VoIP/וירטואלי (לא סלולרי אמיתי) — דגל חזק לקוד דיגיטלי")
        pfs = ipqs_phone.get("fraud_score") or 0
        if ipqs_phone.get("recent_abuse"):
            risk += 2; hard_fraud = True
            reasons.append("המספר סומן ב-IPQS כפעילות זדונית לאחרונה")
        elif pfs >= 85:
            risk += 2
            reasons.append(f"ציון סיכון טלפון גבוה ב-IPQS ({pfs})")
        if ipqs_phone.get("active") is False:
            risk += 1
            reasons.append("קו הטלפון לא פעיל")

    # ── 4) ערך + כמות קודים — משוקלל רק לקוד דיגיטלי (סחיר/בלתי-הפיך; ₪ גבוה=חשוד).
    # למוצר פיזי סכום גבוה הוא נורמלי לחנות טלפונים ואינו סיגנל הונאה.
    if is_digital_order:
        if total >= 1000:
            risk += 2; reasons.append(f"סכום גבוה (₪{int(total)})")
        elif total >= 500:
            risk += 1; reasons.append(f"סכום בינוני-גבוה (₪{int(total)})")
        if code_qty >= 3:
            risk += 2; reasons.append(f"{code_qty} קודים דיגיטליים בהזמנה")
        elif code_qty == 2:
            risk += 1; reasons.append("2 קודים דיגיטליים בהזמנה")

    # ── 4b) סיגנלים למוצר פיזי: איסוף = הערה שגרתית (ודא ת"ז), לא ניקוד;
    # חיוב≠משלוח = אנומליה אמיתית (+1). ─────────────────────────────────────
    sh = o.get("shipping") or {}
    ship_titles = " ".join(str(sl.get("method_title") or "")
                           for sl in (o.get("shipping_lines") or []))
    pickup = (not is_digital_order) and bool(
        _re_pickup.search(ship_titles) or str(_ship_tag(o, meta)).startswith(("tlv", "pickup")))
    if pickup:
        reasons.append("ℹ️ איסוף מנקודת מסירה — ודא ת\"ז ע\"ש בעל ההזמנה במסירה "
                       "(שגרתי, לא חשד כשלעצמו)")
    b_addr = _norm_name(f"{b.get('address_1','')} {b.get('city','')}")
    s_addr = _norm_name(f"{sh.get('address_1','')} {sh.get('city','')}")
    addr_mismatch = bool((not is_digital_order) and not pickup and b_addr and s_addr
                         and b_addr != s_addr)
    if addr_mismatch:
        risk += 1
        reasons.append("כתובת החיוב שונה מכתובת המשלוח")

    # ── 5) שם החיוב מול בעל הכרטיס — רק כשידוע בעל הכרטיס (Bit/ארנק). מנוקד בסעיף 6 ──
    name_mismatch = bool(card_owner_known and pay_name and billing_name
                         and not _names_consistent(billing_name, pay_name))
    if is_card and not card_owner_known:
        reasons.append("ℹ️ שם בעל הכרטיס אינו זמין בנתונים (אשראי — 'שם המשלם' הוא מה "
                       "שהוזן בצ'קאאוט, לא בעל הכרטיס). אמת מול צילום הכרטיס: שם + 4 ספרות")

    # ── 6) לגיטימיזרים (מורידים risk רך; לעולם לא גוברים על hard_fraud) ──
    prior_clean = _repeat_customer(email, o.get("id"))
    if prior_clean >= 3:
        risk = max(0, risk - 3)
        reasons.append(f"✅ לקוח חוזר — {prior_clean} הזמנות שהושלמו בעבר")
    elif prior_clean == 2:
        risk = max(0, risk - 2)
        reasons.append("✅ לקוח חוזר — 2 הזמנות שהושלמו בעבר")
    elif prior_clean == 1:
        risk = max(0, risk - 1)
        reasons.append("✅ הזמנה תקינה אחת בעבר — לקוח מוכר")
    # לקוח שקנה פיזית בסניף — לגיטימייזר משלנו, מחליף את "גיל המייל" של IPQS
    if prior_clean == 0 and _pos_known_customer(b.get("phone") or ""):
        risk = max(0, risk - 2)
        reasons.append("✅ הטלפון מוכר לנו מהקופה — הלקוח קנה בסניף בעבר")
    if email_established:   # מייל ותיק (שנים) = זהות מבוססת (פרודן משתמש במייל טרי)
        risk = max(0, risk - 1)
        reasons.append(f"✅ מייל מבוסס — קיים {fs_human} (זהות ותיקה, לא טרייה)")
    order_ts = 0
    try:
        import datetime as _dt
        oiso = str(o.get("date_created_gmt") or o.get("date_created") or "").replace("Z", "")
        if oiso:
            order_ts = _dt.datetime.fromisoformat(oiso).replace(
                tzinfo=_dt.timezone.utc).timestamp()
    except Exception:  # noqa: BLE001
        pass
    wa = _wa_signal(b.get("phone") or "", billing_name, order_ts)
    # קשר *לפני* ההזמנה אינו מפחית סיכון: קל לזייף ("יש במלאי?") ואינו מעיד על לגיטימיות
    # (45571 — לקוח שכתב לפני ההזמנה והתברר כהונאה). הלגיטימייזר האמיתי = prior_clean.
    if wa["contacted_after"] and is_digital_order:
        # רק לקוד דיגיטלי (מיידי), ורק פנייה *מאוחרת* חשודה (46847: אחרי יומיים).
        # פנייה תוך שעות = התנהגות קונה אמיתי שרודף אחרי הקוד (47431: "כמה זמן ייקח?"
        # אחרי 10 דק') — לא עונש. למוצר פיזי בדיקת-סטטוס מאוחרת נורמלית ממילא.
        ah = wa.get("after_hours")
        if ah is not None and ah >= 24:
            risk += 1
            reasons.append(f"⚠️ הלקוח יצר קשר בוואטסאפ לראשונה רק ~{int(ah//24)} ימים אחרי "
                           "ההזמנה — חשוד לקוד דיגיטלי (קונה אמיתי שלא קיבל קוד יקר פונה מיד)")
        else:
            # ⚠️ לא להניח "רודף אחרי הקוד" — הפנייה יכולה להיות תיקון פרטים/תלונה/מידע
            # (48416: הלקוח כתב "טעיתי במייל"). רק להדגיש שיש הודעות ולהפנות לקריאה.
            reasons.append("ℹ️ הלקוח שלח הודעות בוואטסאפ אחרי ההזמנה — כדאי לקרוא את השיחה "
                           "(תיקון פרטים / שאלה / רדיפה אחרי הקוד)")

    # ── 7) כרטיס צד-שלישי: המזמין קוהרנטי (חיוב≈WhatsApp) אבל הכרטיס של מישהו אחר.
    # סיגנל חזק יותר מ"שם לא תואם" גנרי: שני מקורות בלתי-תלויים מאשרים את זהות
    # המזמין, והיא שונה מבעל הכרטיס = פרופיל צ'ארג'בק ("לא ביצעתי").
    third_party_card = False
    if card_owner_known and pay_name and billing_name and wa.get("wa_name"):
        buyer_coherent = _names_consistent(billing_name, wa["wa_name"])
        card_is_other = (not _names_consistent(billing_name, pay_name)
                         and not _names_consistent(wa["wa_name"], pay_name))
        third_party_card = bool(buyer_coherent and card_is_other)
    if third_party_card:
        risk += 2
        reasons.append(f"כרטיס צד-שלישי: המזמין (חיוב+WhatsApp='{billing_name}') שונה "
                       f"מבעל הכרטיס ('{pay_name}') — אמת שבעל הכרטיס אישר את החיוב")
    elif name_mismatch:
        risk += 1
        reasons.append(f"שם החיוב ('{billing_name}') שונה משם המשלם ('{pay_name}') — סימן חלש")

    # אימות "הטלפון תואם לכרטיס": 3DS = המנפיק שלח OTP לטלפון/אפליקציה הרשומים של בעל
    # הכרטיס, וההוא אישר → זו האינדיקציה הלגיטימית היחידה ש"בעל הכרטיס = מי שמשלם".
    # ⚠️ חייב להיות מוגדר **לפני** בלוקי ההחלטה למטה — הוא היה מוגדר אחריהם
    # וגרם ל-NameError שהפיל את כל הטריאז' ל-500 (אסי תפס, 3/09/2026).
    wallet_pay = any(w in (str(o.get("payment_method_title") or "").lower())
                     for w in ("אפל פיי", "גוגל פיי", "apple pay", "google pay"))
    cardholder_verified = bool(s3d)
    if cardholder_verified and not is_digital_order:
        reasons.append("✅ 3DS: בעל הכרטיס אישר דרך OTP לטלפון הרשום אצל המנפיק "
                       "(אינדיקציית 'טלפון תואם לכרטיס')")
    elif cardholder_verified and is_digital_order and wallet_pay:
        reasons.append("✅ 3DS + ארנק: האימות נעשה על המכשיר של בעל הכרטיס, "
                       "ולא בערוץ שניתן לשקף")
    elif cardholder_verified and is_digital_order:
        # ⚠️ פישינג בזמן אמת (AiTM) — 48717, 12/07: הקורבן הזין פרטי אשראי באתר מזויף
        # (למשל "פנגו · חוב חניה 12₪"), הנוכל שיקף אותם *בזמן אמת* לצ'קאאוט שלנו, וה-OTP
        # שהמנפיק שלח לקורבן אושר על ידו בחושבו שזה על החיוב הקטן. התוצאה: 3DS תקין על
        # כרטיס אמיתי — אבל ההזמנה הונאה. לכן ב-קוד דיגיטלי 3DS *אינו* מנקה חשד.
        reasons.append("⚠️ 3DS עבר — אך בקוד דיגיטלי זה **לא** מאמת שההזמנה לגיטימית: "
                       "בהתקפת פישינג בזמן אמת (AiTM) הנוכל משקף פרטי כרטיס של קורבן "
                       "לצ'קאאוט שלנו, והקורבן מאשר את ה-OTP בחושבו שזה חיוב אחר. אל תנפיק "
                       "על סמך 3DS בלבד — אמת שהמזמין הוא בעל הכרטיס בערוץ שלא ניתן לשקף.")

    # ── רמה סופית ──
    if not paid:
        # ניסיון שלא-שולם/נכשל: כישלון תשלום כשלעצמו אינו הונאה. מציגים את קריאת-הזהות
        # כדי להבחין "לקוח אמיתי שנכשל" מ-"card-testing" (זהות עם דגלים קשים).
        level = "gray"
        if hard_fraud:
            headline = "טרם שולם — ⚠️ אך הזהות מראה אינדיקציית-הונאה (ייתכן ניסיון card-testing)"
        elif risk >= 2:
            headline = "טרם שולם — בזהות יש כמה דגלים; בדוק אם ניסיון חוזר/card-testing"
        else:
            headline = "טרם שולם — הזהות נראית נקייה (כנראה תקלת תשלום של לקוח אמיתי)"
    else:
        base_level = "green" if risk == 0 else ("yellow" if risk <= 3 else "red")
        if paid_no_tx:
            level = base_level
            headline = "שולם — ללא פרטי עסקת PayPlus (חיוב ידני/היסטורי); אין נתוני 3DS/כרטיס"
        elif protected and not hard_fraud:
            # מוצר פיזי: 3DS מגן מצ'ארג'בק והמוצר ניתן-לעיכוב → אפשר לרכך אדום→צהוב.
            # קוד דיגיטלי: ההפסד אינו צ'ארג'בק אלא הקוד הבלתי-הפיך שנמומש מיד, ו-AiTM
            # מייצר 3DS תקין על כרטיס קורבן → 3DS *אינו* מרכך את הרמה לקוד דיגיטלי.
            if is_digital_order and wallet_pay:
                # ⛔ ההחמרה לקוד דיגיטלי נועדה נגד AiTM — שאינו אפשרי בארנק.
                # לכן ארנק מקבל את אותו ריכוך כמו מוצר פיזי.
                level = "yellow" if base_level == "red" else base_level
                headline = ("ארנק (Apple/Google Pay) — אומת ביומטרית על המכשיר של בעל "
                            "הכרטיס; AiTM אינו אפשרי כאן")
            elif is_digital_order:
                level = base_level
                headline = ("אשראי+3DS — 3DS אינו שולל הונאת פישינג (AiTM) בקוד דיגיטלי; "
                            "אמת שהמזמין הוא בעל הכרטיס לפני הנפקה")
            else:
                level = "yellow" if base_level == "red" else base_level
                headline = "אשראי + 3DS — מוגן מצ'ארג'בק"
        elif protected and hard_fraud:
            level = "red"
            headline = "אשראי+3DS מוגן מצ'ארג'בק — אבל יש אינדיקציית-הונאה קשה (לא להיות צינור)"
        else:
            level = base_level
            headline = ("Bit/ארנק — אימות באפליקציה (לא 3DS של הכרטיס); אנחנו נושאים בסיכון"
                        if is_wallet else "אשראי ללא 3DS — אנחנו נושאים בסיכון")

    # תזכורת מלכודת-הצילום (מהזמנה 46847): צילום כרטיס/ת"ז לא מאמת בעלות אלא אם
    # 4 הספרות בצילום = הכרטיס שחויב, והכרטיס נושא שם (לא נטען/אנונימי).
    # ⚠️ חריג Apple/Google Pay (לקח 47879): המספר שאנחנו רואים הוא DPAN — token
    # וירטואלי שהארנק מייצר; הוא *לעולם לא* יתאים לכרטיס הפיזי בצילום. שם ההשוואה
    # הנכונה: שם + אותו בנק/מנפיק, או 'מספר חשבון המכשיר' ב-Wallet.
    if wallet_pay and paid:
        reasons.append("ℹ️ שולם דרך Apple/Google Pay — 4 הספרות אצלנו הן מספר וירטואלי "
                       "(token); צילום הכרטיס הפיזי לא אמור להתאים להן")
        # ⚠️ ארנק הוא ראיה חזקה בהרבה מהזנת כרטיס, ובמיוחד מול AiTM (אסי, 1/09/2026):
        # 1) הוספת הכרטיס לארנק דרשה אימות מול המנפיק — שער חד-פעמי שהנוכל חייב לעבור.
        # 2) התשלום עצמו דורש ביומטריה/קוד **על המכשיר** (Face ID / טביעה / קוד).
        # 3) ⛔ **אי אפשר לשקף ארנק בפישינג בזמן אמת**: אין OTP להעביר — ההצפנה
        #    נוצרת ב-secure element של המכשיר. כלומר בדיוק התרחיש שמדאיג אותנו
        #    בקוד דיגיטלי אינו אפשרי כאן.
        # הסיכון שנשאר צר: מכשיר גנוב פתוח / קוד נעילה ידוע (הונאה משפחתית).
        reasons.append("✅ תשלום בארנק (Apple/Google Pay): הכרטיס אומת מול המנפיק בעת "
                       "ההוספה, והתשלום דרש ביומטריה/קוד על המכשיר. ⛔ פישינג בזמן אמת "
                       "(AiTM) **אינו אפשרי** בארנק — אין OTP לשקף. ראיה חזקה משמעותית "
                       "מהזנת כרטיס ידנית")
    if not c4:
        card_check = ""
    elif wallet_pay:
        card_check = (f" ⚠️ שולם ב-Apple/Google Pay: ‏****{c4} הוא token וירטואלי — "
                      "אל תשווה אותו לצילום הכרטיס הפיזי (לעולם לא יתאים)! אימות נכון: "
                      "שם על הכרטיס + אותו בנק/מנפיק"
                      + (f" ({card_issuer})" if card_issuer else "")
                      + ", או צילום 'מספר חשבון המכשיר' מתוך ה-Wallet (הוא זה שיתאים).")
    else:
        card_check = (f" ⚠️ אם הלקוח שולח צילום כרטיס — ודא ש-4 הספרות = הכרטיס שחויב "
                      f"(****{c4}{' · '+card_issuer if card_issuer else ''}) ושהכרטיס נושא שם "
                      f"(כרטיס נטען/אנונימי אינו מאמת זהות).")
    _obj = "הקוד" if is_digital_order else "ההזמנה"
    _pickup_hint = (" באיסוף — ודא ת\"ז ע\"ש בעל ההזמנה." if pickup else "")
    action = {
        "green": f"נתונים נקיים — אפשר לספק את {_obj}",
        "yellow": f"בדיקה ידנית לפני שחרור {_obj} (אימות זהות).{_pickup_hint}" + card_check,
        "red": f"לא לספק את {_obj} לפני אימות זהות מלא ובעלות על הכרטיס; שקול ביטול/החזר." + card_check,
        "gray": ("⚠️ ניסיון שלא הושלם עם זהות חשודה — עקוב אחר ניסיונות חוזרים (card-testing)"
                 if hard_fraud else
                 "כישלון תשלום אינו הונאה כשלעצמו — הזהות נקייה, כנראה תקלת תשלום; אין פעולה"),
    }[level]

    return {
        "level": level,
        "protected": protected,
        "hard_fraud": hard_fraud,
        "risk": risk,
        "headline": headline,
        "action": action,
        "reasons": reasons,
        "signals": {
            "paid": paid,
            "method": method or None,
            "secure3D": s3d,
            "card_foreign": foreign,
            # קוד האישור מגיע **מהמנפיק** ולכן הוא הראיה היחידה שאינה הד של מה
            # שהמזמין הקליד אצלנו (שם/ת"ז מוקלדים — ראה 49342).
            "approval_num": (str(meta.get("payplus_approval_num") or "").strip() or None),
            "ip_orders": ip_orders,
            "ip_identities": ip_identities,
            "card_last4": c4 or None,
            "card_issuer": card_issuer or None,
            "card_bin": card_bin or None,
            "card_type": card_type or None,
            "wallet_pay": wallet_pay,
            "bin_country": bin_country,
            "bin_bank": binf.get("bank"),
            "bin_brand": binf.get("brand"),
            "ip": ip or None,
            "ip_country": ip_cc,
            "ip_vpn": bool(geo.get("proxy") or geo.get("hosting")) if geo else None,
            "ip_isp": geo.get("isp"),
            "device": device or None,
            "email": email or None,
            "disposable_email": disposable,
            "ipqs_active": bool(os.getenv("IPQS_API_KEY")),
            "ipqs_email_checked": bool(ipqs_email),
            "ipqs_email_valid": ipqs_email.get("valid") if ipqs_email else None,
            "ipqs_email_score": ipqs_email.get("fraud_score") if ipqs_email else None,
            "ipqs_email_deliverability": ipqs_email.get("deliverability") if ipqs_email else None,
            "ipqs_email_first_seen": (ipqs_email.get("first_seen") or None) if ipqs_email else None,
            "ipqs_email_established": email_established,
            "ipqs_email_real_abuse": email_real_abuse,
            "ipqs_email_role": email_role,
            "ipqs_phone_checked": bool(ipqs_phone),
            "ipqs_phone_valid": ipqs_phone.get("valid") if ipqs_phone else None,
            "ipqs_phone_voip": ipqs_phone.get("voip") if ipqs_phone else None,
            "ipqs_phone_line_type": ipqs_phone.get("line_type") if ipqs_phone else None,
            "ipqs_phone_carrier": ipqs_phone.get("carrier") if ipqs_phone else None,
            "ipqs_phone_score": ipqs_phone.get("fraud_score") if ipqs_phone else None,
            "ipqs_phone_active": ipqs_phone.get("active") if ipqs_phone else None,
            "billing_name": billing_name,
            "pay_name": pay_name or None,
            "name_mismatch": name_mismatch,
            "third_party_card": third_party_card,
            "card_owner_known": card_owner_known,
            "cardholder_verified": cardholder_verified,
            "prior_clean": prior_clean,
            "wa_known": wa["known"],
            "wa_contacted_after": wa["contacted_after"],
            "wa_after_hours": wa.get("after_hours"),
            "wa_name": wa["wa_name"],
            "wa_name_match": wa["name_match"],
            "wa_last_in_days": wa["last_in_days"],
            "wa_first_in_days": wa["first_in_days"],
            "total": total,
            "code_qty": code_qty,
            "is_digital": is_digital_order,
            "pickup": pickup,
            "addr_mismatch": addr_mismatch,
            "shipping_method": ship_titles or None,
            "digital_items": [str(li.get("name") or "")
                              for li in (digital or items)],
        },
    }


@app.get("/api/admin/fraud/triage")
def admin_fraud_triage(order: str = "", force: int = 0,
                       x_admin_key: Optional[str] = Header(None)):
    """טריאז' הונאות לפי מספר הזמנה. קוד דיגיטלי → תמיד; מוצר פיזי → רק עם force=1
    (סריקה לפי-דרישה). קריאה-בלבד."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    num = str(order).strip().lstrip("#")
    if not num:
        raise HTTPException(400, "חסר מספר הזמנה")
    r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                params={"search": num, "per_page": 5}, auth=(k, s), timeout=40)
    o = next((x for x in (r.json() if r.ok else []) if str(x.get("number")) == num), None)
    if not o:
        raise HTTPException(404, "הזמנה לא נמצאה")
    meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
    tri = _fraud_triage(o, meta, force=bool(force))
    if tri is None:
        return {"order": num, "digital": False,
                "note": "אין בהזמנה פריט קוד דיגיטלי — לחץ 'בדוק' לסריקה לפי-דרישה."}
    tri.update({"order": num, "digital": tri.get("signals", {}).get("is_digital", True),
                "status": o.get("status")})
    _fraud_cache_set(num, tri.get("level"))
    _fraud_log_write(num, tri, o.get("status") or "")
    try:
        tri["outcome"] = db.fraud_log_get(num).get("outcome")
    except Exception:  # noqa: BLE001
        pass
    return tri


@app.get("/api/admin/fraud/log")
def admin_fraud_log(limit: int = 200, level: str = "", outcome: str = "",
                    x_admin_key: Optional[str] = Header(None)):
    """לוג הטריאז' + אגרגציה לכיול (דיוק ירוק/צהוב/אדום מול תיוג אנושי)."""
    _require_admin(x_admin_key)
    import json as _json
    rows = db.fraud_log_list(limit=limit, level=level, outcome=outcome)
    for r in rows:
        try:
            r["reasons"] = _json.loads(r.get("reasons") or "[]")
        except Exception:  # noqa: BLE001
            r["reasons"] = []
        r.pop("signals", None)   # לא צריך את כל הסיגנלים ברשימה
        r["protected"] = bool(r.get("protected"))
    return {"rows": rows, "stats": db.fraud_log_stats()}


class FraudOutcome(BaseModel):
    order: str
    outcome: str = ""   # fraud / legit / chargeback / '' (ניקוי)


@app.post("/api/admin/fraud/log/outcome")
def admin_fraud_outcome(body: FraudOutcome, x_admin_key: Optional[str] = Header(None)):
    """תיוג אנושי של תוצאת הזמנה (ground-truth) — הבסיס לכיול ולהכשרת אוטומציה."""
    _require_admin(x_admin_key)
    valid = {"fraud", "legit", "chargeback", ""}
    oc = (body.outcome or "").strip()
    if oc not in valid:
        raise HTTPException(400, "outcome לא חוקי (fraud/legit/chargeback/ריק)")
    n = db.fraud_log_set_outcome(str(body.order).strip().lstrip("#"), oc,
                                 by=_actor_name(x_admin_key, None))
    if not n:
        raise HTTPException(404, "ההזמנה לא נמצאה בלוג (פתח אותה פעם אחת כדי לתעד)")
    return {"ok": True, "order": body.order, "outcome": oc}


def _order_has_digital(items) -> bool:
    return any(_order_is_digital(li) for li in (items or []))


# ═══════════════ 🎫 Stellr — הנפקת קודים דיגיטליים ═══════════════
def _stellr_fetch_order(num: str):
    """הזמנת WC לפי מספר (אותו נתיב כמו הטריאז')."""
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                params={"search": num, "per_page": 5}, auth=(k, s), timeout=40)
    return next((x for x in (r.json() if r.ok else [])
                 if str(x.get("number")) == num), None)


def _stellr_issue_order(num: str, dry: bool, actor: str, force: bool = False) -> dict:
    """הנפקת קודים להזמנה — הליבה המשותפת לכפתור הידני ולג'וב האוטומטי.
    בטיחות: מתג ראשי, תשלום מאומת, ורדיקט ירוק (אלא אם force ידני), תקרות ערך
    וכמות, מיפוי מלא לפני הנפקה ראשונה, line_ref ייחודי נגד כפל, עצירה בשגיאה."""
    num = str(num).strip().lstrip("#")
    if not stellr.enabled():
        return {"ok": False, "error": "Stellr כבוי (STELLR_ENABLED/מפתח חסרים)"}
    o = _stellr_fetch_order(num)
    if not o:
        return {"ok": False, "error": "הזמנה לא נמצאה"}
    items = o.get("line_items") or []
    digital = [li for li in items if _order_is_digital(li)]
    if not digital:
        return {"ok": False, "error": "אין בהזמנה פריט קוד דיגיטלי"}
    meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
    paid = bool(o.get("date_paid") or meta.get("greenos_payplus_tx")
                or o.get("status") in ("processing", "completed"))
    if not paid:
        return {"ok": False, "error": "ההזמנה לא שולמה — אין הנפקה"}
    level = (db.fraud_log_get(num) or {}).get("level")
    if level != "green" and not force:
        return {"ok": False, "error": f"ורדיקט הטריאז' אינו ירוק ({level or 'לא נסרק'}) — "
                                      "הנפקה ידנית בלבד עם force"}
    # מיפוי מלא לפני הנפקה ראשונה — לא מנפיקים חלקית
    plan, unmapped, total_qty = [], [], 0
    for li in digital:
        key_v = f"{li.get('product_id')}:{li.get('variation_id') or 0}"
        m = db.stellr_map_get(key_v) or db.stellr_map_get(str(li.get("product_id")))
        if not m or not m.get("active"):
            unmapped.append(str(li.get("name") or li.get("product_id")))
            continue
        if float(m.get("value") or 0) > stellr.MAX_VALUE:
            return {"ok": False, "error": f"ערך {m.get('value')} מעל תקרת "
                                          f"STELLR_MAX_VALUE={stellr.MAX_VALUE}"}
        qty = int(li.get("quantity") or 1)
        total_qty += qty
        for i in range(qty):
            plan.append({"line_ref": f"gm-{num}-{li.get('id')}-{i}",
                         "wc_name": str(li.get("name") or ""),
                         "product_ref": m["product_ref"],
                         "value": float(m.get("value") or 0)})
    if unmapped:
        return {"ok": False, "error": "פריטים ללא מיפוי Stellr: " + ", ".join(unmapped),
                "unmapped": unmapped}
    if total_qty > stellr.MAX_QTY and not force:
        return {"ok": False, "error": f"{total_qty} קודים מעל תקרת STELLR_MAX_QTY={stellr.MAX_QTY}"}
    issued, skipped, errors = [], 0, []
    for p in plan:
        if db.stellr_code_exists(p["line_ref"]):
            skipped += 1
            continue
        if dry:
            db.stellr_code_add(num, p["line_ref"], p["wc_name"], p["product_ref"],
                               p["value"], stellr.CURRENCY, "dry", "dry")
            issued.append({**p, "dry": True})
            continue
        mode_v = "auto" if actor == "auto" else "manual"
        # תפיסה לפני הפנייה לספק — ריצה מקבילה/לחיצה שנייה תיעצר כאן ולא תנפיק שוב.
        cid = db.stellr_code_reserve(num, p["line_ref"], p["wc_name"], p["product_ref"],
                                     p["value"], stellr.CURRENCY, mode_v,
                                     branch="אתר", actor=actor)
        if cid is None:
            skipped += 1
            continue
        res = stellr.activate(p["product_ref"], p["value"], p["line_ref"])
        if res.get("ok"):
            db.stellr_code_update(cid, status="issued", tx_id=res.get("tx_id", ""),
                                  pan=res.get("pan", ""), pin=res.get("pin", ""))
            issued.append({**p, "id": cid, "tx_id": res.get("tx_id")})
        else:
            # שגיאה (504/507/אחר) — עוצרים מיד, לא ממשיכים להנפיק
            db.stellr_code_update(cid, status="error",
                                  error=f"HTTP {res.get('http')}: {res.get('error')}")
            errors.append(f"{p['wc_name']}: HTTP {res.get('http')}"
                          + (" ⛔ תקועה אצל הספק — לא להנפיק שוב" if res.get("orphan") else ""))
            break
    # שליחה אוטומטית ללקוח מיד אחרי ההנפקה (אסי, 09/07): הודעה נקייה לכל קוד לטלפון
    # שבהזמנה (תבנית gm_code_delivery — עוברת גם מחוץ לחלון 24ש). כשל שליחה אינו מפיל
    # את ההנפקה — הקוד שמור וניתן לשלוח שוב מעמוד הקודים.
    sent_n, cust_phone = 0, ""
    if issued and not dry:
        import re as _re2
        import time as _t2
        cust_phone = _re2.sub(r"\D", "", str((o.get("billing") or {}).get("phone") or ""))
        if cust_phone.startswith("0"):
            cust_phone = "972" + cust_phone[1:]
        if len(cust_phone) >= 11:
            import wa
            for c in db.stellr_codes_for_order(num):
                if c.get("status") != "issued":
                    continue
                _code, _pin = _stellr_display(c.get("pan"), c.get("pin"))
                try:
                    r = wa.send_code(cust_phone, c.get("wc_name") or "קוד דיגיטלי",
                                     _code + (f" · PIN: {_pin}" if _pin else ""))
                    if r.get("sent"):
                        db.stellr_code_update(c["id"], status="sent",
                                              sent_at=int(_t2.time()), phone=cust_phone)
                        sent_n += 1
                except Exception as e:  # noqa: BLE001
                    logger.warning("stellr order %s: auto-send failed: %s", num, e)
        try:
            _send_note = (f" · נשלחו {sent_n} ללקוח 💬" if sent_n else
                          " · ⚠️ לא נשלח ללקוח (אין טלפון/שליחה נכשלה) — שלח מעמוד הקודים")
            _tg_admin(f"🎫 <b>Stellr — הונפקו {len(issued)} קודים</b>\n"
                      f"הזמנה #{num} · {actor}{_send_note} · "
                      f"{'UAT' if stellr.is_uat() else 'PRODUCTION'}")
        except Exception:  # noqa: BLE001
            pass
    if errors:
        try:
            _tg_admin(f"🎫⚠️ <b>Stellr — שגיאת הנפקה</b>\nהזמנה #{num}: {'; '.join(errors)}\n"
                      "ההנפקה נעצרה — טיפול ידני.")
        except Exception:  # noqa: BLE001
            pass
    return {"ok": not errors, "order": num, "dry": dry, "issued": len(issued),
            "sent": sent_n, "phone": cust_phone,
            "skipped_existing": skipped, "errors": errors,
            "codes": db.stellr_codes_for_order(num)}


def _stellr_auto_job():
    """אוטומציה לירוק מוחלט: הזמנות קוד ששולמו + ורדיקט ירוק + טרם הונפקו.
    STELLR_AUTO=dry → רק רושם מה היה מונפק (שלב ההוכחה); on → מנפיק בפועל."""
    mode = stellr.auto_mode()
    if mode == "off" or not stellr.enabled():
        return
    import time as _t
    for r in db.fraud_log_list(limit=40, level="green"):
        num = r.get("order_number")
        if _t.time() - (r.get("triaged_at") or 0) > 3 * 86400:
            continue                      # ירוקים טריים בלבד
        if db.stellr_codes_for_order(num):
            continue                      # כבר טופל (הונפק/dry/שגיאה)
        try:
            res = _stellr_issue_order(num, dry=(mode == "dry"), actor="auto")
        except Exception as e:  # noqa: BLE001
            logger.warning("stellr auto %s: %s", num, e)
            continue
        if res.get("dry") and res.get("issued"):
            try:
                _tg_admin(f"🎫💡 <b>Stellr dry-run</b>\nהזמנה #{num} — האוטומציה הייתה "
                          f"מנפיקה {res['issued']} קודים (ירוק מוחלט). לא הונפק בפועל.")
            except Exception:  # noqa: BLE001
                pass


def _scheduled_sends_job():
    """שולח מענים מתוזמנים שהגיע זמנם (אלה תיזמנה בפאנל). מנסה טקסט רגיל; מחוץ לחלון
    24ש → תבנית new_message מאושרת (עוברת תמיד). GET/שליחה בלבד לפי הזמן שנקבע."""
    import time as _t
    import wa
    for s in db.scheduled_sends_due(_t.time()):
        ok = False
        actx = _perms.ACTOR.set({"kind": "scheduled",
                                 "name": "מתוזמן · " + (s.get("created_by") or "אלה")})
        try:
            wa.send_text(s["phone"], s["text"])
            ok = True
        except Exception:  # noqa: BLE001 — מחוץ לחלון 24ש → תבנית
            try:
                wa.send_template(s["phone"], "", s["text"])
                ok = True
            except Exception as e:  # noqa: BLE001
                logger.warning("scheduled send %s failed: %s", s.get("id"), e)
        finally:
            _perms.ACTOR.reset(actx)
        db.scheduled_send_mark(s["id"], "sent" if ok else "failed")
        try:
            _tg_admin(f"⏰{'✓' if ok else '⚠️'} <b>מענה מתוזמן {'נשלח' if ok else 'נכשל'}</b>\n"
                      f"{s['phone']}\n{str(s['text'])[:200]}")
        except Exception:  # noqa: BLE001
            pass


_DROPPED_INTERIM = "מתנצלים על ההמתנה 🙏 נציג שלנו יחזור אליך בהקדם האפשרי."


def _uri_dropped_recover_job():
    """🛟 רשת-ביטחון לשיחות שנתקעו על 'בודקת עבורך' (אלה הבטיחה ולא ענתה >10 דק').
    כשמשימת אורי/אלה מתה בשקט (error/תקיעה/ריצוד שירות) הלקוח היה נשאר תלוי — כאן:
    מענה-ביניים ללקוח + השתקת הבוט (העברה לנציג) + התראת טלגרם, פעם אחת לכל drop.
    נשען על הזיהוי הקיים ב-_failed_conversations (type='dropped'). קאפ 5 לסבב."""
    import wa
    try:
        dropped = [c for c in _failed_conversations() if c.get("type") == "dropped"]
    except Exception as e:  # noqa: BLE001
        logger.warning("dropped-recover: list failed: %s", e)
        return
    handled = 0
    for c in dropped:
        if handled >= 5:                       # קאפ להתפרצות — השאר בסבב הבא (3 דק')
            break
        phone, name, ts = c.get("phone"), c.get("name") or "", c.get("ts") or 0
        if not phone:
            continue
        # דדופ: אותה חותמת = אותה הודעת 'בודקת עבורך' → כבר טופל. drop חדש (ts חדש) יטופל שוב.
        if db.sales_state_get(f"dropped_recovered:{phone}") == str(ts):
            continue
        # נציג אנושי כבר על השיחה (ענה בפועל ב-12ש' האחרונות) → לא נוגעים, רק מסמנים.
        # אותה תפוגה כמו wa_bot/answer — דגל human ישן לא חוסם את רשת-הביטחון.
        sess = db.bot_session_get(phone)
        import wa_bot as _wb_sn
        human_live = (sess.get("state") == "agent" and (sess.get("data") or {}).get("human")
                      and _wb_sn._agent_handoff_active(sess))
        if not human_live:
            try:                               # 1) מענה-ביניים (הלקוח כתב לפני דקות → חלון 24ש)
                wa.send_text(phone, _DROPPED_INTERIM)
            except Exception as e:  # noqa: BLE001
                logger.warning("dropped-recover: send to %s failed: %s", phone, e)
            try:                               # 2) השתקת בוט + העברה לנציג (בלי human — נציג עוד לא ענה)
                from datetime import datetime as _dt, timezone as _tz
                db.bot_session_set(phone, "agent",
                                   {"note": "רשת-ביטחון: אלה נתקעה, הועבר לנציג",
                                    "ts": _dt.now(_tz.utc).isoformat()})
            except Exception:  # noqa: BLE001
                pass
            try:                               # 3) הערה בכרטיס + התראת צוות
                db.wa_note_add(phone, "רשת-ביטחון: אלה לא ענתה על 'בודקת עבורך' — "
                                      "נשלח מענה ביניים והועבר לנציג.", "מערכת")
            except Exception:  # noqa: BLE001
                pass
            try:
                _tg_admin(f"⚠️ <b>שיחה נתקעה על 'בודקת עבורך'</b>\n{name} {phone}\n"
                          f"נשלח ללקוח מענה ביניים + הועבר לנציג. טפלו ידנית בקונסולה.")
            except Exception:  # noqa: BLE001
                pass
        db.sales_state_set(f"dropped_recovered:{phone}", str(ts))
        handled += 1
    if handled:
        logger.info("dropped-recover: handled %s stuck conversation(s)", handled)


def _stellr_watch_job():
    """Watcher ל-allowlist של Stellr: בודק (GET בלבד — לא נוגע במצב) אם הקטלוג חי.
    ברגע שהם מאשרים את ה-IP → מוצרים חוזרים → התראת טלגרם ועצירה (דגל). אם עד מחר
    בצהריים עדיין 403 → תזכורת חד-פעמית לשלוח מייל נדנוד. פעיל רק בפרודקשן עם relay."""
    if not (stellr.API_KEY and stellr.STELLR_RELAY_URL) or stellr.is_uat():
        return
    if db.sales_state_get("stellr_allowlisted", "") == "1":
        return                                   # כבר עלה — לא בודקים יותר
    try:
        products = stellr.catalog(fresh=True)    # GET read-only
    except Exception:  # noqa: BLE001
        products = None
    if products:                                 # 🎉 אושר!
        db.sales_state_set("stellr_allowlisted", "1")
        try:
            _tg_admin(f"🎉 <b>Stellr — ה-IP אושר!</b>\nהקטלוג חי ({len(products)} מוצרים). "
                      f"עכשיו: מיפוי productRefs אמיתיים → canary → go-live. פאבל.")
        except Exception:  # noqa: BLE001
            pass
        return
    # עדיין 403 — תזכורת נדנוד חד-פעמית מ-09/07 12:00 שעון ישראל (=09:00 UTC)
    from datetime import datetime, timezone
    nudge_due = datetime(2026, 7, 9, 9, 0, tzinfo=timezone.utc)
    if datetime.now(timezone.utc) >= nudge_due and db.sales_state_get("stellr_nudge_done", "") != "1":
        db.sales_state_set("stellr_nudge_done", "1")
        try:
            _tg_admin("⏰ <b>Stellr עדיין לא אישרו את ה-IP</b> (185.60.168.165) ולא ענו.\n"
                      "הגיע הזמן למייל נדנוד — כדאי עם CC ל-Daniel ו-Willem.")
        except Exception:  # noqa: BLE001
            pass


_WPCRON_FAILS = {"n": 0}


def _wp_cron_job():
    """מריץ את המשימות המתוזמנות של וורדפרס מבחוץ, כל 5 דקות.

    ⚠️ למה זה קיים (אסי, 11/08/2026): המשימות המתוזמנות של וורדפרס לא רצו מאז
    17/05 — 132 משימות באיחור של 2,334 שעות. המנקות שביניהן (jetpack_clean_nonces,
    delete_expired_transients) עמדו בתור, ולכן הצטברו כ-112,000 שורות זבל בטבלת
    ההגדרות: 50,260 nonces של Jetpack ו-31,075 טרנזיינטים פגי תוקף. הטבלה נקראת
    בכל בקשה, והאתר נחנק בהדרגה — /wp-json/ הגיע ל-8 שניות. ריצת קרון אחת החזירה
    אותו ל-0.15 שניות.

    הפינג הזה הוא הקבוע: הוא לא תלוי בתעבורה לאתר, לא בחברת האחסון, ולא במנגנון
    הפנימי של וורדפרס שכשל. ⛔ סוכן משתמש חייב להיראות כמו וורדפרס — Cloudflare
    מחזיר 403 לסוכן דפדפני על wp-cron.php.
    """
    if os.getenv("WP_CRON_PING", "1").strip() in ("0", "false", "no"):
        return
    base = os.getenv("WC_STORE_URL", "https://greenmobile.co.il").rstrip("/")
    import time as _t
    # ⛔ בלי ערך אחרי doing_wp_cron. עם ערך, וורדפרס משווה אותו לנעילה השמורה
    # אצלו, לא מוצא התאמה ויוצא מיד — 200 תוך 0.06 שניות בלי להריץ כלום.
    # בלי ערך הוא תופס נעילה חדשה ובאמת עובד. (נמדד 12/08/2026: עם ערך 0
    # משימות נוקזו, בלי ערך מיד ירד המונה.)
    url = f"{base}/wp-cron.php?doing_wp_cron"
    try:
        import requests as _rq
        # מפלס גיבוי אחרי הפעלה מחדש: אם התור ארוך הריצה נמשכת, ולכן timeout נדיב.
        r = _rq.get(url, timeout=120, headers={"User-Agent": f"WordPress/6.9; {base}"})
        ok = r.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("wp-cron ping: %s", e)
        ok = False
    if ok:
        if _WPCRON_FAILS["n"] >= 3:
            try:
                _tg_admin("🕐✅ <b>קרון וורדפרס חזר</b>\nהמשימות המתוזמנות רצות שוב.")
            except Exception:  # noqa: BLE001
                pass
        _WPCRON_FAILS["n"] = 0
        db.sales_state_set("wp_cron_last_ok", str(int(_t.time())))
        return
    _WPCRON_FAILS["n"] += 1
    # מתריעים פעם אחת בכניסה לכשל — לא בכל מחזור.
    if _WPCRON_FAILS["n"] == 3:
        try:
            _tg_admin("🕐⚠️ <b>קרון וורדפרס לא נענה</b>\n3 ניסיונות ברצף נכשלו.\n"
                      "⛔ בלי זה הזבל בטבלת ההגדרות מצטבר והאתר מאט בהדרגה.")
        except Exception:  # noqa: BLE001
            pass


def _stellr_orphan_job():
    """סוגר עסקאות שנתקעו: הנפקה שיצאה ולא חזרה, או 403 'המזהה כבר קיים'.

    ⚠️ 10/08/2026, קבלה 20057462: הנפקת סוני ₪300 יצאה פעמיים, השנייה חטפה 403,
    ולא נשאר קוד ולא דרך לדעת מה קרה לראשונה — בזמן שלקוחה עמדה בחנות. הספק
    שולף לפי המזהה שלנו, אז אפשר לסגור את זה לבד במקום לנחש.

    ⛔ קריאה בלבד. לעולם לא מנפיק. שורת pending היא נעילה מכוונת — עדיף סניף
    חסום מאשר קוד כפול, ולכן משחררים אותה רק כשהספק אמר במפורש 404.
    """
    if not stellr.enabled() or stellr.is_uat():
        return
    import time as _t
    now = int(_t.time())
    for c in db.stellr_codes_list(60):
        st = str(c.get("status") or "")
        err = str(c.get("error") or "").lower()
        stuck = st == "pending" or (st == "error" and "already exists" in err)
        if not stuck or c.get("pan"):
            continue
        age = now - int(c.get("created_at") or now)
        if age < 180 or age > 172800:        # לתת להנפקה תקינה לחזור; לוותר אחרי יומיים
            continue
        rec = stellr.recover(str(c.get("line_ref") or ""))
        if rec.get("ok") and rec.get("pan"):
            db.stellr_code_update(int(c["id"]), status="issued", tx_id=rec.get("tx_id", ""),
                                  pan=rec.get("pan", ""), pin=rec.get("pin", ""), error="")
            try:
                _tg_admin(f"🎫✅ <b>קוד תקוע חולץ</b>\n{c.get('wc_name')} · "
                          f"{c.get('order_number')}\nניתן לשלוח מעמוד הקודים.")
            except Exception:  # noqa: BLE001
                pass
        elif rec.get("exists") is False and st == "pending":
            # 404 מפורש = לא נוצרה עסקה, אין קוד ואין חיוב. מוחקים כדי לשחרר את
            # ה-UNIQUE — עדכון סטטוס לבדו לא היה משחרר, והקבלה הייתה נשארת חסומה.
            db.stellr_code_delete(int(c["id"]))
            try:
                _tg_admin(f"🎫🔓 <b>הנפקה תקועה שוחררה</b>\n{c.get('wc_name')} · "
                          f"{c.get('order_number')}\nהספק אישר שלא נוצרה עסקה — ניתן להנפיק מחדש.")
            except Exception:  # noqa: BLE001
                pass


@app.get("/api/admin/stellr/status")
def admin_stellr_status(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    out = stellr.status()
    out["map"] = db.stellr_map_list()
    return out


@app.get("/api/admin/stellr/catalog")
def admin_stellr_catalog(fresh: int = 0, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    if not stellr.API_KEY:
        raise HTTPException(400, "STELLR_API_KEY לא מוגדר")
    try:
        products = stellr.catalog(fresh=bool(fresh))
    except Exception as e:  # noqa: BLE001
        # 403 = ה-IP עדיין לא ב-allowlist של Stellr (relay מגיע אך נדחה) — לא 500 מבהיל
        msg = str(e)
        hint = ("ה-IP (185.60.168.165) עדיין לא ב-allowlist של Stellr — ממתין לאישורם"
                if "403" in msg or "Forbidden" in msg else msg)
        return {"is_uat": stellr.is_uat(), "ok": False, "error": hint, "raw": msg[:300],
                "relay": bool(stellr.STELLR_RELAY_URL)}
    return {"is_uat": stellr.is_uat(), "ok": True, "count": len(products or []),
            "products": products}



@app.get("/api/admin/stellr/tx-by-ref")
def admin_stellr_tx_by_ref(ref: str, x_admin_key: Optional[str] = Header(None)):
    """שליפת עסקה אצל סטלר לפי ה-ref שלנו — חילוץ קוד שהונפק אצלם אך לא
    נשמר אצלנו.

    ⚠️ למה זה קיים (10/08/2026): הנפקה בסניף סטאר הצליחה אצל סטלר אך נכשלה
    אצלנו אחריה, ולכן ניסיון חוזר קיבל 403 "A transaction with the supplied
    ref already exists" — הלקוחה בחנות, הקוד קיים, ואין לנו דרך להגיע אליו.
    ⛔ קריאה בלבד: לא מנפיק ולא מחייב. מנסה כמה צורות שאילתה כי הצורה
    הנתמכת אינה מתועדת אצלנו."""
    _require_admin(x_admin_key)
    ref = (ref or "").strip()
    if not ref:
        raise HTTPException(400, "חסר ref")
    out = []
    for path in (f"/transaction/{ref}", f"/transaction?ref={ref}",
                 f"/transactions?ref={ref}", f"/transaction/ref/{ref}"):
        try:
            r = stellr._request("GET", path, timeout=25)
            body = r.text[:1500]
            out.append({"path": path, "http": r.status_code, "body": body})
            if r.status_code in (200, 201):
                break
        except Exception as e:  # noqa: BLE001
            out.append({"path": path, "error": str(e)[:200]})
    return {"ref": ref, "attempts": out}

@app.post("/api/admin/stellr/map")
def admin_stellr_map_set(payload: dict, x_admin_key: Optional[str] = Header(None)):
    """מיפוי מוצר WC → Stellr. body: {wc_key, wc_name, product_ref, value, active}
    wc_key = product_id או 'product_id:variation_id'."""
    _require_admin(x_admin_key)
    if not payload.get("wc_key") or not payload.get("product_ref"):
        raise HTTPException(400, "חסר wc_key / product_ref")
    db.stellr_map_upsert(payload["wc_key"], payload.get("wc_name", ""),
                         payload["product_ref"], payload.get("value", 0),
                         payload.get("active", 1))
    return {"ok": True, "map": db.stellr_map_list()}


@app.delete("/api/admin/stellr/map/{wc_key}")
def admin_stellr_map_del(wc_key: str, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"ok": True, "deleted": db.stellr_map_delete(wc_key)}


@app.get("/api/admin/stellr/codes")
def admin_stellr_codes(order: str = "", limit: int = 200,
                       x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    rows = (db.stellr_codes_for_order(str(order).strip().lstrip("#"))
            if order else db.stellr_codes_list(min(int(limit or 200), 1000)))
    # נרמול תצוגה: אצל Xbox ה-pan הוא UUID עסקה והקוד ב-pin — מציגים את הקוד האמיתי
    for r in rows:
        r["pan"], r["pin"] = _stellr_display(r.get("pan"), r.get("pin"))
    return {"rows": rows}


@app.delete("/api/admin/stellr/codes/{cid}")
def admin_stellr_code_delete(cid: int, x_admin_key: Optional[str] = Header(None)):
    """מחיקת רשומת קוד — לניקוי רשומות בדיקה/שגויות בלבד (הקוד עצמו אצל הספק לא מתבטל)."""
    _require_admin(x_admin_key)
    return {"deleted": db.stellr_code_delete(cid)}


@app.post("/api/admin/stellr/codes/manual")
def admin_stellr_code_manual(payload: dict, x_admin_key: Optional[str] = Header(None)):
    """רישום ידני של קוד שהונפק מחוץ למערכת (למשל canary מסקריפט) — לתיעוד ושחזור.
    body: {wc_name, value, pan, pin, tx_id, phone, branch, actor, status}."""
    _require_admin(x_admin_key)
    _need("codes.issue")
    import time as _t
    cid = db.stellr_code_add(
        str(payload.get("order") or f"manual-{int(_t.time())}"),
        f"manual-{int(_t.time() * 1000)}",
        str(payload.get("wc_name") or "קוד ידני"), str(payload.get("product_ref") or ""),
        float(payload.get("value") or 0), stellr.CURRENCY, "manual",
        str(payload.get("status") or "issued"),
        tx_id=str(payload.get("tx_id") or ""), pan=str(payload.get("pan") or ""),
        pin=str(payload.get("pin") or ""), branch=str(payload.get("branch") or ""),
        actor=str(payload.get("actor") or ""), phone=str(payload.get("phone") or ""))
    return {"ok": True, "id": cid}


@app.post("/api/admin/stellr/resend")
def admin_stellr_resend(payload: dict, x_admin_key: Optional[str] = Header(None)):
    """שחזור מעמוד ניהול הקודים: שולח שוב בוואטסאפ או מחזיר להדפסה — לעולם לא מנפיק חדש.
    body: {id, mode: 'wa'|'print', phone (ל-wa; ברירת מחדל הטלפון השמור)}."""
    _require_admin(x_admin_key)
    import re as _re
    import time as _t
    row = db.stellr_code_get(int(payload.get("id") or 0))
    if not row or row.get("status") not in ("issued", "sent"):
        raise HTTPException(404, "קוד לא נמצא (או שלא הונפק בהצלחה)")
    code, pin = _stellr_display(row.get("pan"), row.get("pin"))
    mode = str(payload.get("mode") or "print")
    if mode == "wa":
        phone = _re.sub(r"\D", "", str(payload.get("phone") or row.get("phone") or ""))
        if phone.startswith("0"):
            phone = "972" + phone[1:]
        if len(phone) < 11:
            raise HTTPException(400, "מספר טלפון לא תקין לשליחה")
        import wa
        code_str = code + (f" · PIN: {pin}" if pin else "")
        r = wa.send_code(phone, row.get("wc_name") or "קוד דיגיטלי", code_str)
        db.stellr_code_update(row["id"], status="sent", sent_at=int(_t.time()), phone=phone)
        return {"ok": True, "sent": bool(r.get("sent")), "phone": phone}
    return {"ok": True, "codes": [{"name": row.get("wc_name"), "value": row.get("value"),
                                   "pan": code, "pin": pin}],
            "bill": str(row.get("order_number") or "")}


def _stellr_display(pan: str, pin: str):
    """הקוד למימוש בתצוגה ללקוח: אצל חלק מהמוצרים (Xbox) Stellr מחזיר ב-pan את מזהה
    העסקה (UUID) והקוד האמיתי למימוש נמצא ב-pin (canary 09/07: 'קוד' הציג UUID ובלבל).
    UUID אינו קוד מימוש — מזהים ומציגים את ה-pin כקוד, בלי ה-UUID."""
    import re as _re
    p, q = (pan or "").strip(), (pin or "").strip()
    if q and _re.search(r"[A-Za-z]", q):          # pin = קוד-מימוש אלפאנומרי → זה הקוד
        return q, ""
    if q and _re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                           r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", p):   # pan=UUID → הקוד ב-pin
        return q, ""
    return p, q


@app.post("/api/admin/stellr/issue")
def admin_stellr_issue(payload: dict, x_admin_key: Optional[str] = Header(None)):
    """הנפקה ידנית מהקונסולה. body: {order, dry: 0/1, force: 0/1}."""
    _require_admin(x_admin_key)
    _need("codes.issue")
    num = str(payload.get("order") or "").strip().lstrip("#")
    if not num:
        raise HTTPException(400, "חסר מספר הזמנה")
    return _stellr_issue_order(num, dry=bool(payload.get("dry")),
                               actor=_actor_name(x_admin_key, None),
                               force=bool(payload.get("force")))


def _stellr_pos_find_doc(no, branch, bill):
    """איתור קבלה טרייה (יומיים) לפי מספר קבלה/מסמך בסניף. מחזיר (doc, now)."""
    from datetime import datetime as _dt, timedelta as _td
    try:
        from zoneinfo import ZoneInfo
        now = _dt.now(ZoneInfo(cfg.TZ)).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        now = _dt.now()
    bill = str(bill).strip().lstrip("#")
    # מספר הקבלה מודפס עם קידומת סניף ("02-055413") ולעיתים אפסים מובילים. ב-NewOrder
    # מספר הקבלה יושב דווקא ב-documentNumber (55413) ומספר התנועה ב-billNumber (20056041)
    # — לכן מנרמלים את הקלט ואת שני השדות (הסרת קידומת-סניף + אפסים מובילים) כדי שאפשר
    # יהיה להנפיק לפי מספר הקבלה *או* מספר התנועה, כמו שסוכם. (באג: קודם documentNumber
    # הושווה ללא lstrip → "055413" לא התאים ל-"55413" והנפקה לפי מספר קבלה נכשלה.)
    billn = bill.split("-")[-1].lstrip("0")
    docs = no.get_documents(branch_id=int(branch),
                            from_date=(now - _td(days=1)).strftime("%d/%m/%Y"),
                            to_date=now.strftime("%d/%m/%Y"), page_size=200) or []
    for d in docs:
        dn = str(d.get("documentNumber") or "").lstrip("0")
        bn = str(d.get("billNumber") or "").lstrip("0")
        if billn and (bn == billn or dn == billn):
            return d, now
    return None, now


@app.post("/api/board/stellr/issue")
def board_stellr_issue(payload: dict, x_admin_key: Optional[str] = Header(None),
                       x_device_token: Optional[str] = Header(None)):
    """🎫 הנפקת קוד בקופה — לעובדי הסניפים, בלי גישה ל-Stellr:
    body: {bill, mode: 'wa'|'print', phone (חובה ל-wa), resend: 0/1, branch_id (admin בלבד)}.
    שרשרת אימות: מכשיר מאושר → הקבלה קיימת בסניף שלו וטרייה (24ש) → שולמה במלואה →
    יש פריט קוד ממופה (pos:<מקט>) → לא הונפק כבר (line_ref) → תקרות. שחזור (resend)
    מחזיר/שולח את הקוד הקיים — לעולם לא מנפיק חדש."""
    import re as _re
    # גייט go-live: עובד סניף לא מנפיק עד STELLR_POS_LIVE=1 (גם בעקיפת פרונט). מנהל עוקף.
    _is_admin = _admin_key_ok(x_admin_key)
    if not _is_admin and os.environ.get("STELLR_POS_LIVE", "0") != "1":
        raise HTTPException(403, "הנפקת קודים עדיין בבנייה — פנה לאסי")
    dev = _caller_device(x_admin_key, x_device_token)
    branch = _device_branch(dev) if dev else str(payload.get("branch_id") or "")
    if not str(branch).strip():
        raise HTTPException(400, "המכשיר לא משויך לסניף — פנה לאסי")
    branch = str(branch).strip()
    if not stellr.enabled():
        raise HTTPException(400, "מודול הקודים כבוי כרגע")
    bill = str(payload.get("bill") or "").strip()
    mode = str(payload.get("mode") or "print")
    phone = _re.sub(r"\D", "", str(payload.get("phone") or ""))
    if not bill:
        raise HTTPException(400, "חסר מספר קבלה")
    if mode == "wa" and len(phone) < 9:
        raise HTTPException(400, "מספר טלפון לא תקין לשליחה")
    no = poller.client()
    doc, now = _stellr_pos_find_doc(no, branch, bill)
    if not doc:
        raise HTTPException(404, f"קבלה {bill} לא נמצאה בסניף ביומיים האחרונים — ודא מספר קבלה")
    okey = f"pos-{branch}-{doc.get('billNumber') or doc.get('documentNumber')}"
    existing = [c for c in db.stellr_codes_for_order(okey)
                if c.get("status") in ("issued", "sent")]
    recovered = bool(existing)
    if payload.get("resend") and not existing:
        raise HTTPException(404, "לא נמצא קוד שהונפק לקבלה הזו — שחזור אף פעם לא מנפיק קוד חדש")
    if not existing:
        from datetime import datetime as _dt
        try:
            age_h = (now - _dt.fromisoformat(str(doc.get("createDate"))[:19])).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            age_h = 0
        if age_h > 24:
            raise HTTPException(400, "הקבלה ישנה מדי (מעל 24 שעות) — לשחזור קוד ישן פנה לאסי")
        paid = sum(float(v or 0) for v in (doc.get("paidValues") or {}).values())
        total = float(doc.get("totalBill") or 0)
        if total <= 0 or paid + 0.01 < total:
            raise HTTPException(400, "הקבלה לא שולמה במלואה")
        lines = no._get("/api/Documents/line-items", {"invoiceId": doc.get("id")}) or []
        plan = []
        for li in lines:
            m = db.stellr_map_get(f"pos:{li.get('id')}")
            if not m or not m.get("active"):
                continue
            _stellr_branch_guard(_stellr_brand_of(m.get("product_ref"),
                                                  m.get("wc_name") or li.get("name")), _is_admin)
            if float(m.get("value") or 0) > stellr.MAX_VALUE:
                raise HTTPException(400, "ערך הקוד מעל התקרה המותרת — פנה לאסי")
            for i in range(int(float(li.get("quantity") or 1))):
                plan.append({"line_ref": f"pos-{doc.get('id')}-{li.get('id')}-{i}",
                             "wc_name": str(li.get("name") or ""),
                             "product_ref": m["product_ref"],
                             "value": float(m.get("value") or 0)})
        if not plan:
            raise HTTPException(400, "לא נמצא בקבלה פריט קוד דיגיטלי (ייתכן שהפריט לא ממופה — פנה לאסי)")
        if len(plan) > stellr.MAX_QTY:
            raise HTTPException(400, f"יותר מ-{stellr.MAX_QTY} קודים בקבלה אחת — פנה לאסי")
        cap = int(os.environ.get("STELLR_POS_DAILY_CAP", "30"))
        if db.stellr_pos_count_today(branch) + len(plan) > cap:
            raise HTTPException(429, "הסניף הגיע לתקרת ההנפקות היומית — פנה לאסי")
        for p in plan:
            # תפיסה לפני הפנייה לספק — לחיצה שנייה בזמן ההמתנה תיעצר כאן ולא תנפיק שוב.
            cid = db.stellr_code_reserve(okey, p["line_ref"], p["wc_name"], p["product_ref"],
                                         p["value"], stellr.CURRENCY, "pos", branch=branch,
                                         actor=str(doc.get("employee") or ""), phone=phone)
            if cid is None:
                continue
            res = stellr.activate(p["product_ref"], p["value"], p["line_ref"])
            if not res.get("ok"):
                db.stellr_code_update(cid, status="error",
                                      error=f"HTTP {res.get('http')}: {res.get('error')}")
                orphan = bool(res.get("orphan"))
                try:
                    _tg_admin(f"🎫⚠️ <b>קופה — הנפקה נכשלה</b>\nסניף {cfg.branch_name(int(branch))} · "
                              f"קבלה {bill}\nHTTP {res.get('http')}: {str(res.get('error'))[:120]}"
                              + ("\n⛔ העסקה קיימת אצל הספק ולא נפתרה — <b>לא להנפיק שוב</b>"
                                 if orphan else ""))
                except Exception:  # noqa: BLE001
                    pass
                raise HTTPException(502, "העסקה נתקעה אצל הספק — ⛔ לא להנפיק שוב מקבלה זו, פנו לאסי"
                                    if orphan else
                                    "ההנפקה נכשלה מול הספק — נסו שוב בעוד רגע או פנו לאסי")
            db.stellr_code_update(cid, status="issued", tx_id=res.get("tx_id", ""),
                                  pan=res.get("pan", ""), pin=res.get("pin", ""))
        existing = [c for c in db.stellr_codes_for_order(okey)
                    if c.get("status") in ("issued", "sent")]
    cust = doc.get("customer") or {}
    sent = False
    if mode == "wa":
        import wa
        import time as _t
        sent_n = 0
        for c in existing:   # הודעה נקייה נפרדת לכל קוד — לא מערבבים קודים בשורה אחת
            _code, _pin = _stellr_display(c["pan"], c.get("pin"))
            code_str = _code + (f" · PIN: {_pin}" if _pin else "")
            try:
                wa.send_code(phone, c["wc_name"], code_str)
                db.stellr_code_update(c["id"], status="sent", sent_at=int(_t.time()))
                sent_n += 1
            except Exception as e:  # noqa: BLE001
                logger.warning("stellr pos wa send failed: %s", e)
        sent = sent_n == len(existing) and sent_n > 0
    try:
        _tg_admin(f"🎫 <b>קופה — {'שחזור' if recovered else 'הנפקת'} קוד</b>\n"
                  f"סניף <b>{cfg.branch_name(int(branch))}</b> · קבלה {bill} · "
                  f"{len(existing)} קודים · {'וואטסאפ ל-' + phone if mode == 'wa' else 'הדפסה'}"
                  f"{' · ⚠️ שליחה נכשלה' if mode == 'wa' and not sent else ''}"
                  f"{' · UAT' if stellr.is_uat() else ''}")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "recovered": recovered, "sent": sent, "is_uat": stellr.is_uat(),
            "bill": bill, "customer": cust.get("name") or "",
            "codes": [dict(zip(("pan", "pin"), _stellr_display(c["pan"], c.get("pin"))),
                          name=c["wc_name"], value=c["value"]) for c in existing]}


@app.post("/api/admin/wa/template/create-code")
def admin_wa_create_code_template(x_admin_key: Optional[str] = Header(None)):
    """יצירת תבנית gm_digital_code ב-Meta (Utility, he) — הודעת קוד מרובת-שורות.
    ה-WABA id נלכד אוטומטית מה-webhook (sales_state: wa_waba_id). idempotent."""
    _require_admin(x_admin_key)
    import requests as _rq
    waba = str(db.sales_state_get("wa_waba_id") or "")
    if not waba:
        raise HTTPException(400, "WABA id טרם נלכד — שלח/קבל הודעת וואטסאפ אחת ונסה שוב")
    tok = os.getenv("META_WA_TOKEN", "").strip()
    if not tok:
        raise HTTPException(400, "META_WA_TOKEN לא מוגדר")
    # ניסוח "מסירת רכישה" מובהק — "הקוד שלך" לבד מסווג בטעות כ-OTP (INCORRECT_CATEGORY).
    # allow_category_change: אם המסווג של מטא מתעקש — שיבחר קטגוריה בעצמו ולא ידחה.
    body = ("שלום! תודה על הרכישה ב-Green Mobile 🎁\n\n"
            "פרטי המוצר הדיגיטלי שרכשת:\n{{1}}\n\n"
            "שובר המימוש שלך:\n{{2}}\n\n"
            "השובר אישי וחד-פעמי — מומלץ לשמור את ההודעה. לכל שאלה פשוט השיבו כאן 💚")
    r = _rq.post(f"https://graph.facebook.com/v23.0/{waba}/message_templates",
                 headers={"Authorization": f"Bearer {tok}"},
                 json={"name": "gm_code_delivery", "language": "he", "category": "UTILITY",
                       "allow_category_change": True,
                       "components": [{"type": "BODY", "text": body,
                                       "example": {"body_text": [["Sony PlayStation ₪200",
                                                                  "ABCD-1234-EFGH-5678"]]}}]},
                 timeout=30)
    j = r.json()
    if r.ok:
        return {"ok": True, "waba": waba, "id": j.get("id"), "status": j.get("status")}
    err = (j.get("error") or {})
    if "already exists" in str(err.get("error_user_msg") or err.get("message") or "").lower():
        return {"ok": True, "waba": waba, "note": "התבנית כבר קיימת"}
    raise HTTPException(502, f"Meta סירבה: {err.get('error_user_msg') or err.get('message')}")


# ── קופה ידנית (סיטי): בורר מותג+סכום → בקשת אישור בטלגרם → הנפקה ──
def _stellr_manual_branches() -> set:
    return {b.strip() for b in os.environ.get("STELLR_MANUAL_BRANCHES", "3").split(",") if b.strip()}



# ══ חסימת מותג ברמת הסניפים ═══════════════════════════════════════
# ⚠️ אסי (10/08/2026): סטלר העלו משמעותית את מחיר קודי ה-Xbox. חוסמים
# הנפקה **בסניפים בלבד** (קופה + בקשה ידנית מסיטי). מסלול ההזמנות באתר
# נשאר פתוח — שם אסי מחליט פרטנית אם ללחוץ "הנפק".
#
# ⛔ זמני במכוון: הדגל יושב ב-sales_state ולא רק ב-env, כדי שההסרה תהיה
# מיידית מהקונסולה בלי פריסה. ברירת המחדל נלקחת מ-env אם אין ערך שמור.
def _stellr_blocked_brands() -> set:
    try:
        raw = db.sales_state_get("stellr_block_brands")
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        raw = os.environ.get("STELLR_BRANCH_BLOCK_BRANDS", "")
    return {b.strip().lower() for b in str(raw or "").split(",") if b.strip()}


def _stellr_brand_of(product_ref: str = "", name: str = "") -> str:
    """מותג מתוך רשומת מיפוי. ⚠️ קידומת ה-EAN היא הסימן האמין (885370 =
    Microsoft/Xbox, 7290 = ישראלי/PSN); השם הוא רשת ביטחון בלבד."""
    r = str(product_ref or "")
    if r.startswith("885370"):
        return "xbox"
    if r.startswith("7290"):
        return "sony"
    n = str(name or "").lower()
    if "xbox" in n or "קסבוקס" in n:
        return "xbox"
    if "sony" in n or "playstation" in n or "סוני" in n:
        return "sony"
    return ""


_BRAND_HE = {"xbox": "Xbox", "sony": "PlayStation"}


def _stellr_branch_guard(brand: str, is_admin: bool = False):
    """עוצר הנפקת-סניף למותג חסום. מנהל עוקף — מוצא-מילוט בלי פריסה."""
    if is_admin or not brand:
        return
    if brand in _stellr_blocked_brands():
        raise HTTPException(403,
                            f"הנפקת קודי {_BRAND_HE.get(brand, brand)} מושהית זמנית "
                            "בסניפים — יש לפנות להנהלה")


def _stellr_denoms() -> dict:
    """עריכים (מותג→סכומים) מתוך stellr_map עם מפתחות den:<brand>:<value>."""
    out = {}
    for m in db.stellr_map_list():
        k = str(m.get("wc_key") or "")
        if not k.startswith("den:") or not m.get("active"):
            continue
        try:
            _, brand, val = k.split(":", 2)
            out.setdefault(brand, []).append(float(val))
        except Exception:  # noqa: BLE001
            continue
    # מותג חסום לא מוצג לעובד כלל — עדיף שלא יראה כפתור מאשר שילחץ ויידחה
    blocked = _stellr_blocked_brands()
    return {b: sorted(v) for b, v in out.items() if b not in blocked}



@app.post("/api/admin/stellr/block-brands")
def admin_stellr_block_brands(brands: str = "", x_admin_key: Optional[str] = Header(None)):
    """חסימת מותג להנפקה **בסניפים בלבד**. brands="xbox" לחסימה,
    brands="" לשחרור. מסלול ההזמנות באתר לעולם אינו מושפע."""
    _require_admin(x_admin_key)
    val = ",".join(sorted({b.strip().lower() for b in (brands or "").split(",") if b.strip()}))
    db.sales_state_set("stellr_block_brands", val)
    logger.info("stellr: branch block brands = %r", val)
    return {"ok": True, "blocked": sorted(_stellr_blocked_brands()),
            "note": "חל על קופה ובקשות סניף בלבד — הזמנות אתר פתוחות"}


@app.get("/api/admin/plan-fulfilled")
def admin_plan_fulfilled(order: str = "", x_admin_key: Optional[str] = Header(None)):
    """אבחון קריאה-בלבד לקישור הזמנה↔העברה: מה נרשם, ומה עוד ממתין בבקשות."""
    _require_admin(x_admin_key)
    import re as _re4
    out = {"order": order}
    with db._conn() as c:
        cur = c.cursor()
        cur.execute(db._q("SELECT COUNT(*) AS n FROM plan_fulfilled"))
        out["total_rows"] = int(cur.fetchone()["n"])
        cur.execute(db._q("SELECT * FROM plan_fulfilled ORDER BY id DESC LIMIT 10"))
        out["latest"] = [dict(r) for r in cur.fetchall()]
    if order:
        out["for_order"] = db.plan_fulfilled_for_order(order)
        out["pending_requests"] = [
            {k: ln.get(k) for k in ("id", "product_id", "from_branch", "to_branch", "qty", "serial", "bcast")}
            for ln in db.plan_list()
            if _re4.search(rf"הזמנת אתר #{_re4.escape(order)}(?!\d)", ln.get("created_by") or "")]
    return out


@app.get("/api/admin/stellr/block-brands")
def admin_stellr_block_brands_get(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"blocked": sorted(_stellr_blocked_brands()),
            "denoms_visible_to_branch": _stellr_denoms()}

@app.get("/api/board/stellr/denoms")
def board_stellr_denoms(x_admin_key: Optional[str] = Header(None),
                        x_device_token: Optional[str] = Header(None)):
    dev = _caller_device(x_admin_key, x_device_token)
    branch = _device_branch(dev) if dev else ""
    # pos_live = גייט go-live מפורש להנפקת קופה (לא תלוי ב-UAT/prod). עד שממפים refs
    # אמיתיים ועושים canary — עובדי סניפים רואים "בבנייה" (עם בדיקת הדפסה). מנהל עוקף.
    return {"manual_branches": sorted(_stellr_manual_branches()),
            "branch": branch, "denoms": _stellr_denoms(),
            "enabled": stellr.enabled(), "is_uat": stellr.is_uat(),
            "pos_live": os.environ.get("STELLR_POS_LIVE", "0") == "1"}


@app.post("/api/board/stellr/request")
def board_stellr_request(payload: dict, x_admin_key: Optional[str] = Header(None),
                         x_device_token: Optional[str] = Header(None)):
    """בקשת הנפקה מקופה ידנית: {items:[{brand,value}...], phone, mode, employee}.
    לא מנפיק כלום — יוצר בקשה וממתין לאישור אסי בטלגרם (כפתורי אשר/דחה)."""
    import json as _json
    import re as _re
    # גייט go-live: עובד סניף לא יוצר בקשות הנפקה עד STELLR_POS_LIVE=1. מנהל עוקף.
    _is_admin = _admin_key_ok(x_admin_key)
    if not _is_admin and os.environ.get("STELLR_POS_LIVE", "0") != "1":
        raise HTTPException(403, "הנפקת קודים עדיין בבנייה — פנה לאסי")
    dev = _caller_device(x_admin_key, x_device_token)
    branch = _device_branch(dev) if dev else str(payload.get("branch_id") or "")
    if not str(branch).strip():
        raise HTTPException(400, "המכשיר לא משויך לסניף — פנה לאסי")
    branch = str(branch).strip()
    if not stellr.enabled():
        raise HTTPException(400, "מודול הקודים כבוי כרגע")
    mode = str(payload.get("mode") or "print")
    phone = _re.sub(r"\D", "", str(payload.get("phone") or ""))
    if mode == "wa" and len(phone) < 9:
        raise HTTPException(400, "מספר טלפון לא תקין לשליחה")
    denoms = _stellr_denoms()
    items = payload.get("items") or []
    if not items:
        raise HTTPException(400, "לא נבחרו קודים")
    if len(items) > stellr.MAX_QTY:
        raise HTTPException(400, f"עד {stellr.MAX_QTY} קודים לבקשה")
    clean = []
    for it in items:
        brand = str(it.get("brand") or "")
        val = float(it.get("value") or 0)
        _stellr_branch_guard(str(brand).lower(), _is_admin)
        if brand not in denoms or val not in denoms[brand]:
            raise HTTPException(400, f"סכום לא מוכר: {brand} {val}")
        clean.append({"brand": brand, "value": val})
    cap = int(os.environ.get("STELLR_POS_DAILY_CAP", "30"))
    if db.stellr_pos_count_today(branch) + len(clean) > cap:
        raise HTTPException(429, "הסניף הגיע לתקרת ההנפקות היומית — פנה לאסי")
    emp = str(payload.get("employee") or "")[:40]
    rid = db.stellr_req_add(branch, _json.dumps(clean, ensure_ascii=False), phone, mode, emp)
    bname = {"sony": "Sony PlayStation", "xbox": "Xbox"}
    lines = " + ".join(f"{bname.get(c['brand'], c['brand'])} ₪{int(c['value'])}" for c in clean)
    total = sum(c["value"] for c in clean)
    _tg_admin(f"🎫 <b>בקשת הנפקת קוד — קופה ידנית</b>\n"
              f"סניף <b>{cfg.branch_name(int(branch))}</b>{' · ' + emp if emp else ''}\n"
              f"{lines} · סה\"כ <b>₪{int(total)}</b>\n"
              f"מסירה: {'וואטסאפ ל-' + phone if mode == 'wa' else '🖨 הדפסה בעמדה'}"
              f"{' · UAT' if stellr.is_uat() else ''}",
              buttons=[{"text": "✅ אשר והנפק", "callback_data": f"stlr:ok:{rid}"},
                       {"text": "❌ דחה", "callback_data": f"stlr:no:{rid}"}])
    return {"ok": True, "id": rid, "status": "pending"}


def _stellr_req_issue(req: dict) -> dict:
    """הנפקה בפועל אחרי אישור — נקרא מה-webhook של טלגרם."""
    import json as _json
    import time as _t
    rid = req["id"]
    branch = req["branch"]
    items = _json.loads(req.get("items") or "[]")
    okey = f"req-{branch}-{rid}"
    issued = []
    for i, it in enumerate(items):
        ref_row = db.stellr_map_get(f"den:{it['brand']}:{int(it['value'])}") \
            or db.stellr_map_get(f"den:{it['brand']}:{it['value']}")
        if not ref_row:
            db.stellr_req_set(rid, "error", f"אין מיפוי den:{it['brand']}:{it['value']}")
            return {"ok": False, "error": "אין מיפוי"}
        line_ref = f"req-{rid}-{i}"
        if db.stellr_code_exists(line_ref):
            continue
        res = stellr.activate(ref_row["product_ref"], it["value"], line_ref)
        label = ("Sony PlayStation" if it["brand"] == "sony" else "Xbox") + f" ₪{int(it['value'])}"
        if not res.get("ok"):
            db.stellr_code_add(okey, line_ref, label, ref_row["product_ref"], it["value"],
                               stellr.CURRENCY, "pos-req", "error",
                               error=f"HTTP {res.get('http')}: {res.get('error')}")
            db.stellr_req_set(rid, "error", f"HTTP {res.get('http')}")
            return {"ok": False, "error": f"HTTP {res.get('http')}"}
        db.stellr_code_add(okey, line_ref, label, ref_row["product_ref"], it["value"],
                           stellr.CURRENCY, "pos-req", "issued",
                           tx_id=res.get("tx_id", ""), pan=res.get("pan", ""),
                           pin=res.get("pin", ""), branch=str(branch),
                           actor=str(req.get("employee") or ""), phone=str(req.get("phone") or ""))
        issued.append(line_ref)
    sent = False
    if req.get("mode") == "wa" and req.get("phone"):
        import wa
        codes = [c for c in db.stellr_codes_for_order(okey) if c.get("status") == "issued"]
        sent_n = 0
        for c in codes:      # הודעה נקייה נפרדת לכל קוד
            _code, _pin = _stellr_display(c["pan"], c.get("pin"))
            code_str = _code + (f" · PIN: {_pin}" if _pin else "")
            try:
                wa.send_code(req["phone"], c["wc_name"], code_str)
                db.stellr_code_update(c["id"], status="sent", sent_at=int(_t.time()))
                sent_n += 1
            except Exception as e:  # noqa: BLE001
                logger.warning("stellr req wa send failed: %s", e)
        sent = sent_n == len(codes) and sent_n > 0
    db.stellr_req_set(rid, "issued")
    return {"ok": True, "issued": len(issued), "sent": sent}


@app.get("/api/board/stellr/request/{rid}")
def board_stellr_request_status(rid: int, x_admin_key: Optional[str] = Header(None),
                                x_device_token: Optional[str] = Header(None)):
    """פולינג מהעמדה: סטטוס הבקשה; כשאושרה והונפקה — גם הקודים (להדפסה)."""
    dev = _caller_device(x_admin_key, x_device_token)
    req = db.stellr_req_get(rid)
    if not req:
        raise HTTPException(404, "בקשה לא נמצאה")
    if dev and _device_branch(dev) != str(req.get("branch")):
        raise HTTPException(403, "הבקשה שייכת לסניף אחר")
    out = {"id": rid, "status": req.get("status"), "mode": req.get("mode"),
           "is_uat": stellr.is_uat()}
    if req.get("status") == "issued":
        okey = f"req-{req['branch']}-{rid}"
        codes = [c for c in db.stellr_codes_for_order(okey)
                 if c.get("status") in ("issued", "sent")]
        out["sent"] = any(c.get("status") == "sent" for c in codes)
        out["codes"] = [dict(zip(("pan", "pin"), _stellr_display(c["pan"], c.get("pin"))),
                             name=c["wc_name"], value=c["value"]) for c in codes]
        out["bill"] = f"בקשה {rid}"
    return out


# ── 🎫 שחזור קוד בקופה ידנית (סיטי) — מחזיר את אותו קוד, אף פעם לא מנפיק חדש.
# דורש אישור אסי בטלגרם (22/11/26, אחרי הפריצה: שחזור בלי אישור = משיכת קודים).
def _stlr_rec_get(rec_id: str) -> dict:
    import json as _json
    raw = db.sales_state_get(f"stlrrec:{rec_id}")
    return _json.loads(raw) if raw else {}


def _stlr_rec_set(rec_id: str, data: dict):
    import json as _json
    db.sales_state_set(f"stlrrec:{rec_id}", _json.dumps(data, ensure_ascii=False))


def _stlr_req_codes(req: dict) -> list:
    okey = f"req-{req['branch']}-{req['id']}"
    return [c for c in db.stellr_codes_for_order(okey) if c.get("status") in ("issued", "sent")]


@app.get("/api/board/stellr/recent")
def board_stellr_recent(x_admin_key: Optional[str] = Header(None),
                        x_device_token: Optional[str] = Header(None), branch_id: str = ""):
    """רשימת בקשות שהונפקו בסניף ב-24 שעות — בלי הקודים עצמם (סכום/שעה/4 ספרות טלפון)."""
    import json as _json
    import time as _t
    dev = _caller_device(x_admin_key, x_device_token)
    branch = _device_branch(dev) if dev else str(branch_id or "")
    if not branch:
        raise HTTPException(400, "המכשיר לא משויך לסניף")
    out = []
    for r in db.stellr_req_recent(branch, int(_t.time()) - 86400):
        try:
            items = _json.loads(r.get("items") or "[]")
        except Exception:  # noqa: BLE001
            items = []
        ph = re.sub(r"\D", "", str(r.get("phone") or ""))
        out.append({"id": r["id"], "created_at": r.get("created_at"),
                    "items": [{"brand": i.get("brand"), "value": i.get("value")} for i in items],
                    "total": sum(float(i.get("value") or 0) for i in items),
                    "phone4": ph[-4:] if ph else "", "employee": r.get("requested_by") or ""})
    return {"rows": out}


@app.post("/api/board/stellr/recover")
def board_stellr_recover(payload: dict, x_admin_key: Optional[str] = Header(None),
                         x_device_token: Optional[str] = Header(None)):
    """בקשת שחזור: {rid, mode: print|wa, phone}. יוצר בקשה ממתינה לאישור אסי בטלגרם."""
    import json as _json
    import secrets as _sec
    import time as _t
    dev = _caller_device(x_admin_key, x_device_token)
    branch = _device_branch(dev) if dev else str(payload.get("branch_id") or "")
    req = db.stellr_req_get(int(payload.get("rid") or 0))
    if not req or str(req.get("branch")) != str(branch):
        raise HTTPException(404, "הבקשה לא נמצאה בסניף הזה")
    if req.get("status") != "issued" or not _stlr_req_codes(req):
        raise HTTPException(400, "לבקשה הזו לא הונפק קוד — אין מה לשחזר")
    if int(_t.time()) - int(req.get("created_at") or 0) > 86400:
        raise HTTPException(400, "שחזור אפשרי עד 24 שעות — לשחזור ישן פנו לאסי")
    mode = "wa" if payload.get("mode") == "wa" else "print"
    phone = re.sub(r"\D", "", str(payload.get("phone") or ""))
    if mode == "wa" and len(phone) < 9:
        raise HTTPException(400, "מספר טלפון לא תקין לשליחה")
    rec_id = _sec.token_hex(6)
    _stlr_rec_set(rec_id, {"rid": req["id"], "branch": str(branch), "mode": mode, "phone": phone,
                           "status": "pending", "at": int(_t.time()),
                           "employee": str(payload.get("employee") or "")[:40]})
    try:
        items = _json.loads(req.get("items") or "[]")
    except Exception:  # noqa: BLE001
        items = []
    bname = {"sony": "Sony PlayStation", "xbox": "Xbox"}
    lines = " + ".join(f"{bname.get(i.get('brand'), i.get('brand'))} ₪{int(float(i.get('value') or 0))}"
                       for i in items)
    from datetime import datetime as _dtm
    when = _dtm.fromtimestamp(int(req.get("created_at") or 0)).strftime("%H:%M %d/%m")
    orig_ph = re.sub(r"\D", "", str(req.get("phone") or ""))
    _tg_admin(f"🔁 <b>בקשת שחזור קוד — קופה ידנית</b>\n"
              f"סניף <b>{cfg.branch_name(int(branch))}</b>"
              f"{' · ' + str(payload.get('employee'))[:40] if payload.get('employee') else ''}\n"
              f"בקשה #{req['id']} מ-{when}: {lines}\n"
              f"{'טלפון מקורי …' + orig_ph[-4:] if orig_ph else 'במקור: הדפסה'}\n"
              f"מסירה עכשיו: {'וואטסאפ ל-' + phone if mode == 'wa' else '🖨 הדפסה בעמדה'}\n"
              f"<i>אותו קוד שכבר הונפק — לא מנפיק חדש</i>",
              buttons=[{"text": "✅ אשר שחזור", "callback_data": f"strec:ok:{rec_id}"},
                       {"text": "❌ דחה", "callback_data": f"strec:no:{rec_id}"}])
    return {"ok": True, "id": rec_id, "status": "pending"}


@app.get("/api/board/stellr/recover/{rec_id}")
def board_stellr_recover_status(rec_id: str, x_admin_key: Optional[str] = Header(None),
                                x_device_token: Optional[str] = Header(None)):
    dev = _caller_device(x_admin_key, x_device_token)
    rec = _stlr_rec_get(rec_id)
    if not rec:
        raise HTTPException(404, "בקשה לא נמצאה")
    if dev and _device_branch(dev) != str(rec.get("branch")):
        raise HTTPException(403, "הבקשה שייכת לסניף אחר")
    out = {"id": rec_id, "status": rec.get("status"), "mode": rec.get("mode"),
           "sent": bool(rec.get("sent")), "is_uat": stellr.is_uat()}
    if rec.get("status") == "approved" and rec.get("mode") == "print":
        req = db.stellr_req_get(int(rec["rid"]))
        codes = _stlr_req_codes(req) if req else []
        out["codes"] = [dict(zip(("pan", "pin"), _stellr_display(c["pan"], c.get("pin"))),
                             name=c["wc_name"], value=c["value"]) for c in codes]
        out["bill"] = f"בקשה {rec['rid']} (שחזור)"
    return out


def _tg_recover_callback(cb: dict, data: str):
    import requests as _rq
    import time as _t
    try:
        _rq.post(f"https://api.telegram.org/bot{TG_BOT}/answerCallbackQuery",
                 json={"callback_query_id": cb.get("id")}, timeout=10)
    except Exception:  # noqa: BLE001
        pass
    msg = cb.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    if str(chat or "") != str(TG_ADMIN_CHAT):
        return {"ok": True}

    def _edit(suffix):
        try:
            _rq.post(f"https://api.telegram.org/bot{TG_BOT}/editMessageText",
                     json={"chat_id": chat, "message_id": msg.get("message_id"),
                           "text": (msg.get("text") or "") + "\n\n" + suffix}, timeout=15)
        except Exception:  # noqa: BLE001
            pass
    try:
        _, act, rec_id = data.split(":", 2)
    except ValueError:
        return {"ok": True}
    rec = _stlr_rec_get(rec_id)
    if not rec or rec.get("status") != "pending":
        _edit("ℹ️ הבקשה כבר טופלה או לא נמצאה")
        return {"ok": True}
    if int(_t.time()) - int(rec.get("at") or 0) > 1800:
        rec["status"] = "expired"; _stlr_rec_set(rec_id, rec)
        _edit("⌛ פג תוקף (מעל 30 דק׳) — העובד יגיש שוב")
        return {"ok": True}
    if act != "ok":
        rec["status"] = "denied"; _stlr_rec_set(rec_id, rec)
        _edit("❌ נדחה")
        return {"ok": True}
    rec["status"] = "approved"
    if rec.get("mode") == "wa":
        import wa
        req = db.stellr_req_get(int(rec["rid"]))
        n = 0
        for c in (_stlr_req_codes(req) if req else []):
            _code, _pin = _stellr_display(c["pan"], c.get("pin"))
            try:
                wa.send_code(rec["phone"], c["wc_name"], _code + (f" · PIN: {_pin}" if _pin else ""))
                n += 1
            except Exception as e:  # noqa: BLE001
                logger.warning("stellr recover wa send failed: %s", e)
        rec["sent"] = n > 0
        _stlr_rec_set(rec_id, rec)
        _edit(f"✅ אושר — {n} קודים נשלחו שוב בוואטסאפ" if n else "⚠️ אושר אך השליחה נכשלה")
    else:
        _stlr_rec_set(rec_id, rec)
        _edit("✅ אושר — הקוד מודפס בעמדה")
    return {"ok": True}


def _tg_webhook_secret() -> str:
    import hashlib
    return hashlib.sha256(("gmtg:" + TG_BOT).encode()).hexdigest()[:32]


def _tg_register_webhook():
    """רישום webhook לבוט האדמין (idempotent) — לכפתורי אישור/דחייה."""
    if not TG_BOT:
        return
    try:
        import requests as _rq
        url = os.environ.get("PUBLIC_BASE_URL", "https://gm-transfers.onrender.com").rstrip("/")
        # ⚠️ הבוט משותף עם invoice-manager (איציק)! חובה message ב-allowed_updates
        # (סיבת-דחייה לחשבונית = הודעת reply) — ואנחנו ראוטר: מה שלא שלנו מועבר לאיציק.
        _rq.post(f"https://api.telegram.org/bot{TG_BOT}/setWebhook",
                 json={"url": f"{url}/api/tg/webhook",
                       "secret_token": _tg_webhook_secret(),
                       "allowed_updates": ["callback_query", "message"]}, timeout=15)
        logger.info("tg admin webhook registered (router mode)")
    except Exception as e:  # noqa: BLE001
        logger.warning("tg webhook register failed: %s", e)


def _tg_forward_to_invoice(raw: bytes):
    """הבוט משותף — כל עדכון שאינו שלנו (stlr:) מועבר ל-invoice-manager של איציק,
    שהיה בעל ה-webhook המקורי (אישור/דחיית חשבוניות + סיבת דחייה בהודעה)."""
    import requests as _rq
    url = os.environ.get("INVOICE_TG_WEBHOOK",
                         "https://invoice-manager-tfqj.onrender.com/api/telegram-webhook")
    try:
        _rq.post(url, data=raw, headers={"Content-Type": "application/json"}, timeout=25)
    except Exception as e:  # noqa: BLE001
        logger.warning("tg forward to invoice-manager failed: %s", e)


def _tg_device_callback(cb: dict, data: str):
    """אישור/דחיית מכשיר מכפתורי טלגרם — אחרי לחיצה הכפתורים נעלמים (22/11/26).
    IP לא מוכר: 'אשר' הוא שלב ביניים שמבקש אישור שני מפורש."""
    import requests as _rq
    try:
        _rq.post(f"https://api.telegram.org/bot{TG_BOT}/answerCallbackQuery",
                 json={"callback_query_id": cb.get("id")}, timeout=10)
    except Exception:  # noqa: BLE001
        pass
    msg = cb.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    if str(chat or "") != str(TG_ADMIN_CHAT):
        return {"ok": True}
    base_text = (msg.get("text") or "").split("\n\n⚠️ לאשר באמת?")[0]

    def _edit(suffix, buttons=None):
        body = {"chat_id": chat, "message_id": msg.get("message_id"),
                "text": base_text + "\n\n" + suffix}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": [buttons]}
        try:
            _rq.post(f"https://api.telegram.org/bot{TG_BOT}/editMessageText", json=body, timeout=15)
        except Exception:  # noqa: BLE001
            pass
    try:
        _, act, short = data.split(":", 2)
    except ValueError:
        return {"ok": True}
    tok = db.sales_state_get(f"devreq:{short}") or ""
    d = db.device_get(tok) if tok else None
    if not d:
        _edit("⚠️ הבקשה לא נמצאה")
        return {"ok": True}
    if d.get("status") != "pending":
        _edit("ℹ️ כבר טופל: " + ("✅ מאושר" if d.get("status") == "approved" else "❌ נדחה"))
        return {"ok": True}
    if act == "ask":
        _edit("⚠️ לאשר באמת? ה-IP לא שייך לאף סניף מוכר.",
              [{"text": "❌ דחה", "callback_data": f"dev:no:{short}"},
               {"text": "כן, אני בטוח — אשר", "callback_data": f"dev:ok:{short}"}])
        return {"ok": True}
    if act == "ok":
        db.device_set_status(tok, "approved")
        _edit("✅ אושר")
    else:
        db.device_set_status(tok, "denied")
        _edit("❌ נדחה")
    return {"ok": True}


@app.post("/api/tg/webhook")
async def tg_admin_webhook(request: Request, background: BackgroundTasks):
    """webhook של הבוט המשותף — ראוטר: כפתורי stlr: (הנפקות קופה) מטופלים כאן,
    כל השאר (חשבוניות איציק וכו') מועבר ל-invoice-manager."""
    if request.headers.get("x-telegram-bot-api-secret-token", "") != _tg_webhook_secret():
        raise HTTPException(403, "bad secret")
    raw = await request.body()
    try:
        import json as _json
        upd = _json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {"ok": True}
    cb = upd.get("callback_query") or {}
    data = str(cb.get("data") or "")
    if data.startswith("dev:"):
        return _tg_device_callback(cb, data)
    if data.startswith("strec:"):
        return _tg_recover_callback(cb, data)
    if not data.startswith("stlr:"):
        background.add_task(_tg_forward_to_invoice, raw)
        return {"ok": True}
    import requests as _rq
    try:
        _rq.post(f"https://api.telegram.org/bot{TG_BOT}/answerCallbackQuery",
                 json={"callback_query_id": cb.get("id")}, timeout=10)
    except Exception:  # noqa: BLE001
        pass
    # רק מהצ'אט של אסי
    if str((cb.get("message") or {}).get("chat", {}).get("id") or "") != str(TG_ADMIN_CHAT):
        return {"ok": True}
    try:
        _, act, rid = data.split(":", 2)
        req = db.stellr_req_get(int(rid))
    except Exception:  # noqa: BLE001
        return {"ok": True}
    msg = cb.get("message") or {}

    def _edit(suffix):
        try:
            _rq.post(f"https://api.telegram.org/bot{TG_BOT}/editMessageText",
                     json={"chat_id": msg.get("chat", {}).get("id"),
                           "message_id": msg.get("message_id"),
                           "text": (msg.get("text") or "") + "\n\n" + suffix,
                           "parse_mode": "HTML"}, timeout=15)
        except Exception:  # noqa: BLE001
            pass
    if not req or req.get("status") != "pending":
        _edit("⚠️ הבקשה כבר טופלה או לא נמצאה")
        return {"ok": True}
    import time as _t
    if int(_t.time()) - int(req.get("created_at") or 0) > 1800:
        db.stellr_req_set(req["id"], "expired")
        _edit("⌛ הבקשה פגה (מעל 30 דק׳) — הנציג יגיש חדשה")
        return {"ok": True}
    if act == "no":
        db.stellr_req_set(req["id"], "denied")
        _edit("❌ <b>נדחה</b> — הנציג רואה את הדחייה בעמדה")
        return {"ok": True}
    res = _stellr_req_issue(req)
    if res.get("ok"):
        _edit(f"✅ <b>אושר והונפק</b> ({res.get('issued', 0)} קודים)"
              + (" · נשלח בוואטסאפ" if res.get("sent") else " · ממתין להדפסה בעמדה"))
    else:
        _edit(f"⚠️ אושר אך ההנפקה נכשלה: {res.get('error')}")
    return {"ok": True}


@app.post("/api/admin/stellr/test-activate")
def admin_stellr_test(payload: dict, x_admin_key: Optional[str] = Header(None)):
    """בדיקת צינור מול UAT בלבד (חסום בפרודקשן): הפעלה ישירה של productRef."""
    _require_admin(x_admin_key)
    if not stellr.is_uat():
        raise HTTPException(400, "בדיקה ישירה מותרת רק מול UAT")
    if not stellr.API_KEY:
        raise HTTPException(400, "STELLR_API_KEY לא מוגדר")
    import time as _t
    res = stellr.activate(str(payload.get("product_ref") or ""),
                          float(payload.get("value") or 0),
                          f"gm-test-{int(_t.time())}",
                          currency=str(payload.get("currency") or ""))
    if res.get("ok"):  # בתשובת בדיקה מחזירים רק סימון שהקוד התקבל, לא את הקוד עצמו
        res["pan"] = ("***" + res["pan"][-4:]) if res.get("pan") else ""
        res["pin"] = "***" if res.get("pin") else ""
    return res


def _fraud_cache_set(number, level):
    """שומר את רמת הטריאז' האחרונה להזמנה — למרקר ברשימה בלי קריאת PayPlus לכל שורה."""
    import json as _json
    try:
        raw = db.sales_state_get("fraud_levels")
        m = _json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        m = {}
    if not isinstance(m, dict):
        m = {}
    m[str(number)] = level
    if len(m) > 500:                       # cap — dict שומר סדר הכנסה
        for kk in list(m.keys())[:len(m) - 500]:
            m.pop(kk, None)
    try:
        db.sales_state_set("fraud_levels", _json.dumps(m, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _fraud_cache_map() -> dict:
    import json as _json
    try:
        raw = db.sales_state_get("fraud_levels")
        m = _json.loads(raw) if raw else {}
        return m if isinstance(m, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _fraud_log_write(order_number, tri, wc_status=""):
    """רושם את הוורדיקט ללוג הטריאז' (לכיול והכשרת אוטומציה). לא נוגע ב-outcome."""
    if not tri:
        return
    import json as _json
    import time as _t
    try:
        s = dict(tri.get("signals") or {})
        s["_headline"] = tri.get("headline")   # מוטמע כדי לשחזר את הבאנר המלא מהמטמון
        s["_action"] = tri.get("action")
        db.fraud_log_upsert(
            order_number, tri.get("level"), tri.get("risk"), tri.get("protected"),
            s.get("method"), s.get("total"),
            _json.dumps(tri.get("reasons") or [], ensure_ascii=False),
            _json.dumps(s, ensure_ascii=False), int(_t.time()), wc_status or "")
    except Exception:  # noqa: BLE001
        pass


def _fraud_triage_job():
    """רקע: בונה אינדקס גרף-זהות מ-100 הזמנות אחרונות, ואז מחשב+מטמן רמת טריאז'
    לכל הזמנת קוד דיגיטלי (הגרף מאפשר זיהוי שכפול-כרטיס/IP על פני זהויות)."""
    import requests as _rq
    import json as _json
    try:
        base, k, s = _wc_creds()
    except Exception:  # noqa: BLE001
        return
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                    params={"per_page": 100, "orderby": "date", "order": "desc"},
                    auth=(k, s), timeout=60)
        if not r.ok:
            return
        orders = r.json()
        graph = _fraud_graph_build(orders)
        try:
            db.sales_state_set("fraud_graph", _json.dumps(graph, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        n = 0
        for o in orders:
            if not _order_has_digital(o.get("line_items") or []):
                continue
            meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
            try:
                tri = _fraud_triage(o, meta, graph)
            except Exception:  # noqa: BLE001
                tri = None
            if tri:
                _fraud_cache_set(o.get("number"), tri.get("level"))
                _fraud_log_write(o.get("number"), tri, o.get("status") or "")
                n += 1
        if n:
            logger.info("fraud triage job: graph %d cards / %d ips, cached %d digital orders",
                        len(graph.get("cards", {})), len(graph.get("ips", {})), n)
    except Exception as e:  # noqa: BLE001
        logger.warning("fraud triage job error: %s", e)


@app.post("/api/payplus/ipn")
async def payplus_ipn(request: Request):
    """Callback שרת-לשרת מ-PayPlus בסיום תשלום (refURL_callback).
    מאומת מול ה-IPN API של PayPlus לפני עדכון ההזמנה — לא סומכים על גוף הבקשה לבדו."""
    import json as _json
    try:
        raw = await request.body()
        try:
            payload = _json.loads(raw.decode("utf-8", "ignore") or "{}")
        except Exception:  # noqa: BLE001
            payload = dict((await request.form()) or {})
    except Exception:  # noqa: BLE001
        payload = {}
    if not payload:
        payload = dict(request.query_params)
    f = _pp_tx_fields(payload)
    pru = f.get("pru") or ""
    logger.info("payplus ipn: pru=%s status=%s tx=%s", pru, f.get("status_code"), f.get("tx"))
    # אימות אמיתי מול PayPlus (לא מסתמכים על payload שכל אחד יכול לשלוח)
    verified = _payplus_ipn_check(pru)
    if not verified:
        logger.warning("payplus ipn NOT verified (pru=%s) — ignoring", pru)
        return {"ok": False, "verified": False}
    vf = _pp_tx_fields(verified)
    for k2, v in vf.items():  # ערכים מהאימות גוברים על ה-payload
        if v:
            f[k2] = v
    order_id = db.sales_state_get(f"payplus_pru:{pru}")
    if not order_id:
        logger.warning("payplus ipn: no order mapping for pru %s (more_info=%s)", pru, f.get("more_info"))
        return {"ok": False, "order": None}
    if str(order_id).startswith("orderx:"):   # קישור נוסף להזמנה — לא משנה סטטוס
        _order_xpay_paid(int(str(order_id).split(":", 1)[1]), pru, f)
        return {"ok": True, "order": None, "extra": True}
    if not str(order_id).isdigit():   # קישור כללי (standalone) — אין הזמנת WC לעדכן
        db.pay_link_mark_paid(pru, f.get("tx"), f.get("approval"), f.get("four_digits"), f.get("brand"))
        logger.info("payplus ipn: standalone payment confirmed (pru %s, tx %s)", pru, f.get("tx"))
        return {"ok": True, "order": None, "standalone": True}
    ok = _pp_mark_paid(int(order_id), f)
    return {"ok": ok, "order": int(order_id)}


# ── טאב הזמנות: חלון מלא להזמנות WooCommerce (קריאה/עריכה דרך REST של האתר) ──
# הנתונים יושבים ב-WC בלבד — אנחנו פרוקסי דק, עמוד-עמוד, בלי אחסון אצלנו.

@app.get("/api/admin/orders/latest")
def admin_orders_latest(x_admin_key: Optional[str] = Header(None)):
    """הזמנות אחרונות (קלות משקל) — להתראת 'הזמנה חדשה' ולספירת באדג'.
    רק סטטוסי כניסה אמיתיים (processing/pending/on-hold) — לא טיוטות checkout-draft."""
    _require_admin(x_admin_key)
    # ⛔ 22/10/2026: כל מסך פתוח (מחשב/אייפון/סניפים) סקר את זה ישירות מול WC — ~685 קריאות/שעה
    # לשאילתת הזמנות כבדה, חלק מהעומס שהפיל את ה-PHP. cache משותף 60 ש' לכל הלקוחות.
    import time as _t
    hit = _ORDERS_LATEST_CACHE.get("v")
    if hit and _t.time() - hit[0] < 60:
        res = hit[1]
    else:
        res = _admin_orders_latest_fetch()
        _ORDERS_LATEST_CACHE["v"] = (_t.time(), res)
    # ⚠️ no-store — אסור לקאש ב-edge (אחרת זיהוי "הזמנה חדשה" מקבל תגובה ישנה); ה-cache הוא אצלנו, 60 ש'
    return JSONResponse(res, headers={"Cache-Control": "no-store, max-age=0"})


_ORDERS_LATEST_CACHE: dict = {}


_ORDERS_RAW_CACHE: dict = {}


def _orders_latest_raw():
    """10 הזמנות processing אחרונות (raw מ-WC) — **מקור יחיד משותף** להתראת המסך
    (/api/admin/orders/latest) ול-push לאייפון (wa_push). cache 50 ש'.
    ⛔ 22/10/2026: שני הסוקרים שאלו את WC אותה שאלה בנפרד (~115 קריאות/שעה כבדות).
    כשל לא נשמר כתוצאה — אבל גם לא נוסה שוב לפני 50 ש'."""
    import time as _t
    import requests as _rq
    hit = _ORDERS_RAW_CACHE.get("v")
    if hit and _t.time() - hit[0] < 50:
        return hit[1]
    creds = _wc_creds()
    orders = None
    if creds:
        base, k, s = creds
        try:
            r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                        params={"per_page": 10, "orderby": "date", "order": "desc",
                                # רק processing = שולם בפועל; ממתין-לתשלום לא מתריע (הוראת אסי 13/06)
                                "status": "processing"},
                        auth=(k, s), timeout=30)
            orders = r.json() if r.ok else None
        except Exception:  # noqa: BLE001
            orders = None
    if not isinstance(orders, list):
        prev = (hit or (0, None))[1]
        _ORDERS_RAW_CACHE["v"] = (_t.time(), prev)   # מגישים את האחרון הטוב (או None) עד הניסיון הבא
        return prev
    _ORDERS_RAW_CACHE["v"] = (_t.time(), orders)
    return orders


_PP_TX_KEYS = {"payplus_transaction_uid", "payplus_response", "payplus_number",
               "payplus_approval_num", "greenos_payplus_tx", "greenos_payplus_approval"}


def _nopay_suspect(o: dict, now=None) -> bool:
    """הזמנת אתר "בטיפול" בתשלום PayPlus — בלי שום עקבה של עסקה, 3+ דקות אחרי "שולם".

    🔴 24/11/26 (הזמנה 54856): checkout חוזר על הזמנה שבוטלה בהשהיית מלאי סומן "שולם"
    ע"י WooCommerce בלי לפנות ל-PayPlus (באג needs_payment לפי סטטוס). סניפט WP 54870
    סוגר את הנתיב; זו רשת הביטחון למקרה שנתיב אחר יתגלה. 3 דקות = זמן ל-callback של
    PayPlus לכתוב את פרטי העסקה בהזמנה לגיטימית. created_via=checkout בלבד — הזמנות
    GreenOS (rest-api) משולמות בקישור/בקופה ונבדקות אחרת."""
    try:
        if o.get("status") != "processing" or o.get("created_via") != "checkout":
            return False
        if not str(o.get("payment_method") or "").startswith("payplus"):
            return False
        if float(o.get("total") or 0) <= 0 or str(o.get("transaction_id") or "").strip():
            return False
        if _PP_TX_KEYS & {m.get("key") for m in (o.get("meta_data") or [])}:
            return False
        paid = o.get("date_paid") or o.get("date_created")
        now = now or datetime.now()
        return bool(paid) and (now - datetime.fromisoformat(str(paid)[:19])).total_seconds() >= 180
    except Exception:  # noqa: BLE001
        return False


def _nopay_guard_job():
    import requests as _rq
    raw = _orders_latest_raw() or []
    for o in raw:
        if not _nopay_suspect(o):
            continue
        oid = o.get("id")
        key = f"nopay_guard:{oid}"
        if db.sales_state_get(key):
            continue
        db.sales_state_set(key, datetime.now().isoformat(timespec="seconds"))
        held = False
        creds = _wc_creds()
        if creds:
            base, k, s = creds
            try:
                _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s), timeout=30, json={
                    "note": "🔴 GreenOS: ההזמנה סומנה 'שולם' אבל אין שום עסקה ב-PayPlus (מספר עסקה/אישור). "
                            "הועברה לבהמתנה — ⛔ לא למסור/לשלוח עד שמוודאים תשלום ב-PayPlus."})
                r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45,
                            json={"status": "on-hold"})
                held = r.ok
            except Exception as e:  # noqa: BLE001
                logger.warning("nopay guard hold failed %s: %s", oid, e)
        b = o.get("billing") or {}
        items = ", ".join((li.get("name") or "")[:40] for li in (o.get("line_items") or [])[:3])
        _tg_admin(f"🔴 <b>הזמנה 'שולמה' בלי עסקת PayPlus</b> — #{oid}\n"
                  f"₪{o.get('total')} · {items}\n"
                  f"{b.get('first_name', '')} {b.get('last_name', '')} · {b.get('email', '')} · {b.get('phone', '')}\n"
                  f"IP <code>{o.get('customer_ip_address') or '?'}</code>\n"
                  + ("✅ הועברה ל<b>בהמתנה</b> אוטומטית" if held else "⚠️ <b>לא הצלחתי להעביר לבהמתנה — לעצור ידנית!</b>")
                  + "\n⛔ לא למסור עד שמוודאים תשלום ב-PayPlus")



def _paid_cancelled_suspect(o: dict) -> bool:
    """ההפך מ-_nopay_suspect: הזמנה **מבוטלת** שיש לה תשלום **מאושר** ב-PayPlus.

    🔴 09/12/26 (הזמנה 55289, ₪1,999): WC ביטל ב-19:17:25 בתום השהיית מלאי, והלקוח סיים
    לשלם ב-19:17:26. ה-callback של PayPlus כתב את פרטי העסקה אבל לא העביר ל"בטיפול"
    (needs_payment=false על מבוטלת) — הכסף נגבה וההזמנה נשארה מבוטלת בשקט.
    date_paid ריק = מעולם לא סומנה שולם (ביטול ידני של הזמנה ששולמה → date_paid מלא, לא מתריע)."""
    try:
        if o.get("status") != "cancelled" or o.get("created_via") != "checkout":
            return False
        if not str(o.get("payment_method") or "").startswith("payplus") or o.get("date_paid"):
            return False
        md = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
        return md.get("payplus_status") == "approved" or str(md.get("payplus_status_code")) == "000"
    except Exception:  # noqa: BLE001
        return False


def _paid_cancelled_guard_job():
    import requests as _rq
    creds = _wc_creds()
    if not creds:
        return
    base, k, s = creds
    since = (datetime.utcnow() - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/orders", auth=(k, s), timeout=45,
                    params={"status": "cancelled", "per_page": 50, "modified_after": since,
                            "dates_are_gmt": "true"})
        orders = r.json() if r.ok else []
    except Exception as e:  # noqa: BLE001
        logger.warning("paid-cancelled guard fetch failed: %s", e)
        return
    for o in orders if isinstance(orders, list) else []:
        if not _paid_cancelled_suspect(o):
            continue
        oid = o.get("id")
        key = f"paid_cancelled_guard:{oid}"
        if db.sales_state_get(key):
            continue
        db.sales_state_set(key, datetime.now().isoformat(timespec="seconds"))
        try:
            _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s), timeout=30, json={
                "note": "🔴 GreenOS: ההזמנה מבוטלת אבל ב-PayPlus יש עסקה מאושרת — הלקוח שילם. "
                        "כנראה בוטלה בתום השהיית המלאי רגע לפני התשלום. לבדוק ולהחזיר ל'בטיפול'."})
        except Exception as e:  # noqa: BLE001
            logger.warning("paid-cancelled note failed %s: %s", oid, e)
        b = o.get("billing") or {}
        items = ", ".join((li.get("name") or "")[:40] for li in (o.get("line_items") or [])[:3])
        _tg_admin(f"🔴 <b>הזמנה מבוטלת — אבל הלקוח שילם ב-PayPlus</b> — #{oid}\n"
                  f"₪{o.get('total')} · {items}\n"
                  f"{b.get('first_name', '')} {b.get('last_name', '')} · {b.get('phone', '')}\n"
                  "כנראה בוטלה בתום השהיית המלאי רגע לפני התשלום → להחזיר ל<b>בטיפול</b>")

def _admin_orders_latest_fetch():
    raw = _orders_latest_raw()
    if raw is None:
        return {"orders": []}
    out = []
    for o in raw[:8]:
        items = o.get("line_items") or []
        nm = (items[0].get("name") or "") if items else ""
        out.append({"id": o.get("id"), "number": o.get("number"),
                    "item": nm[:50],
                    "items_n": sum(int(li.get("quantity") or 1) for li in items),
                    "total": o.get("total"), "status": o.get("status"),
                    "date": o.get("date_created")})
    return {"orders": out}



# ══ מטמון מסך ההזמנות ═════════════════════════════════════════════
# ⚠️ למה: כל בקשת REST לוורדפרס עולה 3-6 שניות (נמדד מתוך השרת; ה-DB שלנו
# 3ms). הלקוחות באתר לא מושפעים — Cloudflare מגיש להם עמודים ממטמון — אבל
# GreenOS הוא היחיד שמשתמש ב-REST, ולכן כל לחיצה על מסך ההזמנות המתינה
# 6 שניות (אסי, 10/08/2026).
#
# הפתרון נמצא **כולו בצד שלנו**: משרה ברקע מרעננת, והמסך מוגש מהמטמון.
# ⛔ אין שינוי כלשהו באתר, בתוסף או בהגדרה — ולכן אין דרך שזה יפגע בו.
# כשל ברענון → ממשיכים להגיש את הנתון האחרון הטוב במקום להיכשל.
_ORD_CACHE: dict = {}
_ORD_TTL = 20          # שניות. תואם לקצב הרענון של המסך (15ש) — אין אובדן טריות בפועל
_ORD_MAX = 24          # תקרת מפתחות, שלא ינפח זיכרון על חיפושים חד-פעמיים


def _ord_key(page, status, search, after, before, express):
    return "|".join(str(x) for x in (page, status, search, after, before, express))


def _ord_cache_get(key):
    import time as _t
    e = _ORD_CACHE.get(key)
    if not e:
        return None, None
    return e["data"], round(_t.time() - e["at"])


def _ord_cache_put(key, data):
    import time as _t
    if len(_ORD_CACHE) >= _ORD_MAX:      # מפנים את הישן ביותר
        old = min(_ORD_CACHE, key=lambda k: _ORD_CACHE[k]["at"])
        _ORD_CACHE.pop(old, None)
    _ORD_CACHE[key] = {"at": _t.time(), "data": data}


def _orders_prefetch_job():
    """מחמם מראש את התצוגה הראשית, כדי שהלחיצה של אסי תמצא מטמון חם."""
    try:
        _orders_payload(1, "", "", "", "", 0)
    except Exception as e:  # noqa: BLE001
        logger.warning("orders prefetch failed: %s", e)


@app.get("/api/admin/orders")
def admin_orders_list(page: int = 1, status: str = "", search: str = "",
                      after: str = "", before: str = "", express: int = 0,
                      fresh: int = 0, x_admin_key: Optional[str] = Header(None)):
    """מסך ההזמנות. מוגש ממטמון-צד-שרת (ראה _ORD_CACHE); fresh=1 עוקף אותו
    ומושך נתון טרי — הכפתור "רענן" במסך."""
    _require_admin(x_admin_key)
    key = _ord_key(page, status, search, after, before, express)
    if not fresh:
        data, age = _ord_cache_get(key)
        if data is not None and age is not None and age <= _ORD_TTL:
            return JSONResponse({**data, "cached_age_sec": age},
                                headers={"Cache-Control": "no-store, max-age=0"})
    try:
        data = _orders_payload(page, status, search, after, before, express)
    except Exception:
        # ⚠️ וורדפרס נפל/איטי — עדיף נתון אחרון טוב מאשר מסך שגיאה
        data, age = _ord_cache_get(key)
        if data is None:
            raise
        return JSONResponse({**data, "cached_age_sec": age, "stale": True},
                            headers={"Cache-Control": "no-store, max-age=0"})
    return JSONResponse({**data, "cached_age_sec": 0},
                        headers={"Cache-Control": "no-store, max-age=0"})


def _orders_payload(page, status, search, after, before, express):
    """השליפה עצמה מוורדפרס + ההעשרה. תוצאתה נשמרת במטמון."""
    import requests as _rq
    creds = _wc_creds()
    if not creds:
        raise HTTPException(502, "חיבור WooCommerce לא מוגדר")
    base, k, s = creds
    params = {"per_page": 25, "page": max(1, page), "orderby": "date", "order": "desc"}
    if express:               # אקספרס יכול להיות בכל סטטוס → מושכים 100 אחרונות ומסננים בהמשך
        params["per_page"] = 100
    elif status.strip():
        params["status"] = status.strip()
    # YYYY-MM-DD מהיומן → יום מלא; ISO עם 'T' (מהדשבורד, "באיחור 48ש") → מועבר מדויק כמו-שהוא
    if after.strip():
        params["after"] = after.strip() if "T" in after else f"{after.strip()}T00:00:00"
    if before.strip():
        params["before"] = before.strip() if "T" in before else f"{before.strip()}T23:59:59"
    if search.strip():
        q = search.strip()
        # טלפון — מחפשים לפי הליבה בלי קידומת (תופס 05X וגם 972X)
        digits = "".join(ch for ch in q if ch.isdigit())
        if digits and len(digits) >= 7 and len(digits) >= len(q) - 3:
            import re as _re
            q = _re.sub(r"^(?:972|0)", "", digits)
        params["search"] = q
    r = _rq.get(f"{base}/wp-json/wc/v3/orders", params=params, auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(502, f"קריאת הזמנות נכשלה ({r.status_code})")
    # אילו הזמנות עם בקשת העברה משודרת (אוטו) — לפי created_by בתוכנית ההעברות.
    # מצרפים את **כל** הסניפים+כמויות (הזמנה רב-יחידתית מתפצלת בין סניפים).
    import re as _re
    bcast_map = _build_bcast_map(db.plan_list())
    # הזמנות שסומנו 'חסר בכל הסניפים' (auto_transfer) — להצגת אייקון OOS
    oos_set = set()
    partial_set = set()
    unmatched_set = set()
    return_set = set()
    try:
        import json as _json
        raw = db.sales_state_get("order_oos_list")
        for x in (_json.loads(raw) if raw else []):
            oos_set.add(str(x.get("number")))
            if x.get("partial"):
                partial_set.add(str(x.get("number")))
        rawu = db.sales_state_get("order_unmatched_list")
        for x in (_json.loads(rawu) if rawu else []):
            unmatched_set.add(str(x.get("number")))
        rawr = db.sales_state_get("order_return_list")
        for x in (_json.loads(rawr) if rawr else []):
            return_set.add(str(x.get("number")))
    except Exception:  # noqa: BLE001
        pass
    # מוצרים דיגיטליים (גיפט קארד/קוד, is_stock=False) לא יציגו OOS — סינון בתצוגה
    # (גם מנקה סימונים ישנים שנוצרו לפני התיקון). מפת is_stock מהקטלוג המקומי.
    _cat = db.catalog_load() if oos_set else {}
    _fmap = _fraud_cache_map()
    # ⚠️ N+1: `handled` נשלף בעבר לכל הזמנה בנפרד — 25 נסיעות ל-Neon בכל
    # טעינת מסך (אסי, 05/08/2026). שאילתה אחת מראש, אותה תוצאה בדיוק.
    _orders = r.json()
    _seen = db.sales_state_get_many([f"auto_tr_seen:{o.get('id')}" for o in _orders])
    out = []
    for o in _orders:
        meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
        items = o.get("line_items") or []
        _digital = _order_has_digital(items)
        out.append({
            "digital": _digital,                                   # הזמנת קוד דיגיטלי
            "fraud_level": _fmap.get(str(o.get("number"))) if _digital else None,
            "src": _order_source(meta),
            "ship_tag": _ship_tag(o, meta),
            "img": ((items[0].get("image") or {}).get("src") or "") if items else "",
            "imgs": list(dict.fromkeys(  # תמונות פריטים ייחודיות (לסטאק בהזמנה רב-מוצרית), עד 4
                (li.get("image") or {}).get("src") or "" for li in items
                if (li.get("image") or {}).get("src")))[:4],
            "bcast": bcast_map.get(str(o.get("number"))),
            "oos": (str(o.get("number")) in oos_set) and any(
                (_cat.get(_li_sku(li), {}).get("is_stock", True))
                for li in items if _li_sku(li) in _cat),
            "nosku": str(o.get("number")) in unmatched_set,   # פריט פיזי ללא מק"ט — טיפול ידני
            "partial": str(o.get("number")) in partial_set,   # חלק שודר וחלק חסר — שודר חלקי
            "return_open": str(o.get("number")) in return_set,   # נפתחה החזרה (איסוף מהלקוח)
            "handled": bool(_seen.get(f"auto_tr_seen:{o.get('id')}")),  # כבר עבר auto_transfer
            "id": o.get("id"), "number": o.get("number"), "status": o.get("status"),
            "date": o.get("date_created"), "total": o.get("total"),
            "currency": o.get("currency_symbol") or "₪",
            "name": f"{o['billing'].get('first_name','')} {o['billing'].get('last_name','')}".strip(),
            "phone": o["billing"].get("phone") or "",
            "city": o["billing"].get("city") or "",
            "items_n": sum(int(li.get("quantity") or 1) for li in items),
            "items": ", ".join((li.get("name") or "")[:100] for li in items[:3]),
            "payment": o.get("payment_method_title") or "",
            "shipping": ", ".join((sl.get("method_title") or "") for sl in (o.get("shipping_lines") or [])),
            "greenos": bool(meta.get("greenos_source")),
            "cargo": bool(meta.get("cslfw_shipping")),
            "cargo_status": _cargo_status(meta, (o.get("billing") or {}).get("email") or ""),
            "importer_delivery": bool(meta.get("greenos_importer_delivery")),
            "importer_stock": meta.get("greenos_importer_stock") or "",
        })
    if express:               # רק הזמנות אקספרס (מכל הסטטוסים, מתוך 100 האחרונות)
        out = [o for o in out if (o.get("ship_tag") or "").startswith("express")]
    # no-store — אסור לקאש ב-edge: אחרת סימוני שודר/חסר/חלקי מתעדכנים באיחור
    # (אותו לקח כמו /orders/latest — שורת שידור חדשה לא נראתה אחרי רענונים)
    payload = {"orders": out, "page": page,
               "pages": 1 if express else int(r.headers.get("X-WP-TotalPages") or 1),
               "total": len(out) if express else int(r.headers.get("X-WP-Total") or len(out)),
               "statuses": _wc_statuses(base, k, s)}
    _ord_cache_put(_ord_key(page, status, search, after, before, express), payload)
    return payload


_wc_statuses_cache = {"at": 0.0, "map": {}}


def _wc_statuses(base, k, s) -> dict:
    """מפת הסטטוסים האמיתית של האתר (כולל מותאמים: shipping-stage וכו'), cache שעה."""
    import time as _t
    import requests as _rq
    if _wc_statuses_cache["map"] and _t.time() - _wc_statuses_cache["at"] < 3600:
        return _wc_statuses_cache["map"]
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/reports/orders/totals", auth=(k, s), timeout=30)
        if r.ok:
            _wc_statuses_cache["map"] = {st["slug"]: st["name"] for st in r.json()}
            _wc_statuses_cache["at"] = _t.time()
    except Exception as e:  # noqa: BLE001
        logger.warning("statuses fetch failed: %s", e)
    return _wc_statuses_cache["map"]


def _build_bcast_map(plan_lines):
    """מס׳ הזמנה → מצב שידור מצרפי לכל הסניפים+כמויות (פיצול רב-יחידתי בין סניפים).
    {onum: {status: live/closed, branch: <ראשון — תאימות>, branches: [{name,qty,status}]}}"""
    import re as _re
    agg = {}
    for ln in (plan_lines or []):
        m2 = _re.search(r"הזמנת אתר #(\d+)", ln.get("created_by") or "")
        if not m2:
            continue
        onum = m2.group(1)
        bname = cfg.branch_name(ln.get("from_branch"))
        live = int(ln.get("bcast") or 0) == 1
        be = agg.setdefault(onum, {}).setdefault(bname, {"qty": 0, "live": False})
        be["qty"] += int(ln.get("qty") or 1)
        if live:
            be["live"] = True
    out = {}
    for onum, branches in agg.items():
        blist = [{"name": bn, "qty": v["qty"], "status": "live" if v["live"] else "closed"}
                 for bn, v in branches.items()]
        blist.sort(key=lambda b: 0 if b["status"] == "live" else 1)
        out[onum] = {"status": "live" if any(b["status"] == "live" for b in blist) else "closed",
                     "branch": blist[0]["name"] if blist else "", "branches": blist}
    return out


def _cargo_status(meta: dict, email: str = ""):
    """תג סטטוס המשלוח מ-Cargo (meta cslfw_shipping): {tracking, text, num, line,
    track_url}. כמה משלוחים → האחרון לפי created_at. None אם אין משלוח.
    track_url = דף מעקב Cargo ללקוח (trackingId + אימייל הלקוח), להעתקה/שליחה."""
    cs = (meta or {}).get("cslfw_shipping")
    if not isinstance(cs, dict) or not cs:
        return None
    items = [(sid, sh) for sid, sh in cs.items() if isinstance(sh, dict)]
    if not items:
        return None
    items.sort(key=lambda x: str(x[1].get("created_at") or ""))
    sid, sh = items[-1]
    st = sh.get("status") or {}
    from urllib.parse import quote
    track_url = f"https://dashboard.cargo.co.il/tracking-page?trackingId={quote(str(sid))}"
    if email:
        track_url += f"&customerField={quote(str(email))}"
    return {"tracking": str(sid), "text": str(st.get("text") or "").strip(),
            "num": st.get("number"), "line": str(sh.get("line_number") or "").strip(),
            "driver": str(sh.get("driver_name") or "").strip(),
            "created_at": str(sh.get("created_at") or "").strip(),
            "track_url": track_url}


def _ship_tag(o: dict, meta: dict = None) -> str:
    """תג עדין לתצוגה חיצונית — רק כשזה מעניין: אקספרס / נק׳ מסירה ת״א / איסוף
    (כולל הסניף שנבחר, מהסניפט שלנו ב-meta ‏_gm_pickup_branch). משלוח רגיל = בלי תג."""
    meta = meta or {}
    titles = " ".join((sl.get("method_title") or "") for sl in (o.get("shipping_lines") or []))
    if o.get("status") == "tlv-pickup" or "נקודת מסירה" in titles:
        return "tlv|נק׳ מסירה ת״א"
    if "איסוף" in titles:
        br = str(meta.get("_gm_pickup_branch") or "").split(" - ")[0].replace("סניף", "").strip()
        return f"pickup|איסוף · {br}" if br else "pickup|איסוף עצמי"
    if "אותו היום" in titles or "אקספרס" in titles:
        return "express|אקספרס"
    return ""


def _li_attrs(li: dict) -> list:
    """מאפייני הוריאציה + תוספים (Product Add-Ons) משורת ההזמנה — בלי מפתחות פנימיים.
    ⚠️ התקרה הייתה 50 תווים וחתכה תוספים (ראש מטען 20W +₪129.27 = 52 תווים), כך שמלקט
    לא ראה אותם (הזמנה 46875). הועלתה ל-150 + דילוג על תווית-קבוצה כפולה (k==v)."""
    out = []
    for m in (li.get("meta_data") or []):
        k = str(m.get("display_key") or m.get("key") or "")
        v = m.get("display_value") if m.get("display_value") is not None else m.get("value")
        if k.startswith("_") or not isinstance(v, (str, int, float)):
            continue
        vs = str(v).strip()
        if not vs or vs == k.strip():        # תווית-קבוצה ריקה/כפולה (כותרת Add-Ons) — דלג
            continue
        if len(vs) <= 150:
            out.append({"k": k.replace("בחירת ", ""), "v": vs})
        if len(out) >= 12:
            break
    return out


def _order_source(meta: dict) -> str:
    """תג מקור ההזמנה — מ-Order Attribution של WC (גוגל אורגני/Ads/זאפ/ישיר/GreenOS)."""
    if meta.get("greenos_source"):
        return "GreenOS"
    st = (meta.get("_wc_order_attribution_source_type") or "").lower()
    src = (meta.get("_wc_order_attribution_utm_source") or "").lower()
    med = (meta.get("_wc_order_attribution_utm_medium") or "").lower()
    if "google" in src:
        return "Google Ads" if med in ("cpc", "ppc", "paid") else "Google אורגני"
    if src:
        return src.replace("www.", "")
    if st == "typein":
        return "ישיר"
    if st == "admin":
        return "ידני (אדמין)"
    if st == "referral":
        ref = (meta.get("_wc_order_attribution_referrer") or "")
        try:
            from urllib.parse import urlparse
            return urlparse(ref).netloc.replace("www.", "") or "הפניה"
        except Exception:  # noqa: BLE001
            return "הפניה"
    return st or ""


@app.get("/api/admin/orders/{oid}")
def admin_order_detail(oid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
    notes = []
    try:
        rn = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s), timeout=30)
        if rn.ok:
            notes = [{"note": n.get("note"), "date": n.get("date_created"),
                      "customer": bool(n.get("customer_note")), "author": n.get("author") or ""}
                     for n in rn.json()[:15]]
    except Exception:  # noqa: BLE001
        pass
    # פרטי תשלום PayPlus — מהתוסף באתר (payplus_*) עם נסיגה ל-meta של GreenOS
    # ⚠️ 03/12/26: תוסף PayPlus כותב את השדות השטוחים (אישור/ת.ז.) רק כשהלקוח חוזר לאתר
    # אחרי התשלום. כשהחזרה נכשלת (504/סגירת חלון/Apple Pay) נשמרת רק תשובת ה-callback —
    # הנתונים שם, אז נופלים אליהם.
    def _pp_resp(*keys):
        for src in ("payplus_callback_response", "payplus_response"):
            v = meta.get(src)
            if isinstance(v, str):
                try:
                    v = json_mod.loads(v)
                except Exception:  # noqa: BLE001
                    v = None
            stack = [v] if isinstance(v, (dict, list)) else []
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    for kk in keys:
                        val = cur.get(kk)
                        if val not in (None, "", [], {}) and not isinstance(val, (dict, list)):
                            return str(val)
                    stack.extend(x for x in cur.values() if isinstance(x, (dict, list)))
                elif isinstance(cur, list):
                    stack.extend(x for x in cur if isinstance(x, (dict, list)))
        return ""
    pay = {
        "approval": (meta.get("payplus_approval_num") or meta.get("greenos_payplus_approval")
                     or _pp_resp("approval_number", "approval_num") or ""),
        "four_digits": meta.get("payplus_four_digits") or meta.get("greenos_payplus_4digits") or "",
        "id_number": (meta.get("payplus_identification_number") or meta.get("greenos_payplus_idnum")
                      or _pp_resp("identification_number") or ""),
        "payments": meta.get("payplus_number_of_payments") or meta.get("greenos_payplus_payments") or "",
        "brand": meta.get("payplus_brand_name") or meta.get("greenos_payplus_brand") or "",
        "method": meta.get("payplus_method") or "",
        "clearing": meta.get("payplus_clearing_name") or "",
        "status_desc": meta.get("payplus_status_description") or "",
    }
    # בקשת העברה משודרת לאתר — כל הסניפים+כמויות (פיצול רב-יחידתי בין סניפים)
    bcast = None
    try:
        bcast = _build_bcast_map(db.plan_list()).get(str(o.get("number")))
    except Exception:  # noqa: BLE001
        pass
    # 05/10/2026: בקשת ההעברה נמחקת ברגע שהסניף מבצע אותה בקופה, ואז התג "שודרה"
    # נעלם בלי להשאיר עקבות. כאן — ההעברות שבוצעו בפועל להזמנה ומצב הקליטה שלהן.
    transfer_in = []
    try:
        for f in db.plan_fulfilled_for_order(o.get("number")):
            transfer_in.append({
                "op_id": f.get("op_id"), "name": f.get("name"), "qty": f.get("qty"),
                "from": cfg.branch_name(f.get("from_branch")),
                "to": cfg.branch_name(f.get("to_branch")),
                "status": f.get("status") or "in_transit",
                "received_units": f.get("received_units"), "total_units": f.get("total_units"),
                "at": f.get("created_at"), "received_at": f.get("received_at")})
    except Exception:  # noqa: BLE001
        pass
    oos = False
    partial = False
    nosku = False
    return_open = False
    try:
        import json as _json2
        raw = db.sales_state_get("order_oos_list")
        for x in (_json2.loads(raw) if raw else []):
            if str(x.get("number")) == str(o.get("number")):
                oos = True
                partial = bool(x.get("partial"))
                break
        rawu = db.sales_state_get("order_unmatched_list")
        nosku = any(str(x.get("number")) == str(o.get("number"))
                    for x in (_json2.loads(rawu) if rawu else []))
        rawr = db.sales_state_get("order_return_list")
        return_open = any(str(x.get("number")) == str(o.get("number"))
                          for x in (_json2.loads(rawr) if rawr else []))
    except Exception:  # noqa: BLE001
        pass
    fraud = None
    fraud_scannable = False
    try:
        fraud = _fraud_triage(o, meta)   # None אם אין פריט קוד דיגיטלי (לא force)
        if fraud:
            _fraud_cache_set(o.get("number"), fraud.get("level"))
            _fraud_log_write(o.get("number"), fraud, o.get("status") or "")
            try:   # לצרף את התיוג האנושי הקיים (אם כבר סומן) לתצוגה
                fraud["outcome"] = db.fraud_log_get(o.get("number")).get("outcome")
            except Exception:  # noqa: BLE001
                pass
        else:
            # מוצר פיזי ששולם → סריקה לפי-דרישה (מגן אפור בקונסולה).
            # רשימה שלילית: כל סטטוס חוץ מטרם-שולם/בוטל — כולל סטטוסים מותאמים
            # (נמסרה/נק' ת"א/מוכנה וכו', שנפלו קודם בין הכיסאות ברשימה החיובית)
            not_paid_status = o.get("status") in ("pending", "cancelled", "failed",
                                                  "refunded", "trash", "checkout-draft")
            fraud_scannable = bool((o.get("line_items") or [])
                                   and (not not_paid_status or o.get("date_paid")))
            if fraud_scannable:   # אם כבר נסרק בעבר — משחזרים את הבאנר המלא מהמטמון (בלי סריקה מחדש)
                _row = db.fraud_log_get(o.get("number"))
                if _row and _row.get("reasons"):
                    import json as _jr
                    try:
                        _sig = _jr.loads(_row.get("signals") or "{}")
                    except Exception:  # noqa: BLE001
                        _sig = {}
                    _hl = _sig.pop("_headline", "") or (
                        "אשראי + 3DS — מוגן מצ'ארג'בק" if _row.get("protected") else "טריאז' הזמנה")
                    _ac = _sig.pop("_action", "")
                    try:
                        _reasons = _jr.loads(_row.get("reasons") or "[]")
                    except Exception:  # noqa: BLE001
                        _reasons = []
                    fraud = {"level": _row.get("level"), "protected": bool(_row.get("protected")),
                             "risk": _row.get("risk"), "headline": _hl, "action": _ac,
                             "reasons": _reasons, "signals": _sig,
                             "outcome": _row.get("outcome"), "cached": True}
    except Exception:  # noqa: BLE001
        pass
    return {
        "src": _order_source(meta),
        "fraud_scannable": fraud_scannable,
        "ship_tag": _ship_tag(o, meta),
        "bcast": bcast,
        "transfer_in": transfer_in,
        "fraud": fraud,
        "oos": oos,
        "partial": partial,
        "nosku": nosku,
        "return_open": return_open,
        "pay": pay if any(pay.values()) else None,
        "id": o.get("id"), "number": o.get("number"), "status": o.get("status"),
        "date": o.get("date_created"), "date_paid": o.get("date_paid"),
        "total": o.get("total"), "shipping_total": o.get("shipping_total"),
        "discount": o.get("discount_total"), "currency": o.get("currency_symbol") or "₪",
        "payment": o.get("payment_method_title") or "", "tx": o.get("transaction_id") or "",
        "billing": o.get("billing") or {}, "shipping": o.get("shipping") or {},
        "customer_note": o.get("customer_note") or "",
        "items": [{"name": li.get("name"), "qty": li.get("quantity"),
                   "total": li.get("total"), "sku": _li_sku(li),
                   "img": (li.get("image") or {}).get("src") or "",
                   "line_id": li.get("id"),
                   "imp": next((str(x.get("value")) for x in (li.get("meta_data") or [])
                                if x.get("key") == "_gm_importer_stock"), ""),
                   "attrs": _li_attrs(li)}
                  for li in (o.get("line_items") or [])],
        "swap": _order_swap_ctx(o),
        "shipping_lines": [sl.get("method_title") for sl in (o.get("shipping_lines") or [])],
        "greenos": {kk: vv for kk, vv in meta.items() if str(kk).startswith("greenos")},
        "cargo": meta.get("cslfw_shipping") or None,
        "cargo_status": _cargo_status(meta, (o.get("billing") or {}).get("email") or ""),
        "importer_delivery": bool(meta.get("greenos_importer_delivery")),
        "importer_stock": meta.get("greenos_importer_stock") or "",
        "notes": notes,
        "admin_url": f"{base}/wp-admin/post.php?post={oid}&action=edit",
    }


@app.post("/api/admin/orders/{oid}/importer-delivery")
def admin_order_importer_delivery(oid: int, on: int = 1,
                                  x_admin_key: Optional[str] = Header(None)):
    """סימון/ביטול 'הפצה ישירה מהיבואן לבית הלקוח' (dropship — למשל כיסאות שאין
    במלאי). תג מובחן לצד הסטטוס, כמו תג ה-Cargo. on=1 מסמן, on=0 מבטל."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                json={"meta_data": [{"key": "greenos_importer_delivery",
                                     "value": "1" if on else ""}]},
                auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(502, f"עדכון נכשל ({r.status_code})")
    try:
        note = ("🚚 סומן: הפצה ישירה מהיבואן לבית הלקוח — דרך GreenOS" if on
                else "🚚 בוטל סימון הפצת יבואן — דרך GreenOS")
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s),
                 json={"note": note, "customer_note": False}, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "importer_delivery": bool(on)}


@app.post("/api/admin/orders/{oid}/return")
def admin_order_return(oid: int, close: int = 0,
                       x_admin_key: Optional[str] = Header(None)):
    """פתיחת/סגירת החזרה (איסוף מהלקוח). פתיחה: הערה + דגל 'החזרה' + פרטי לקוח
    לביצוע בדשבורד Cargo (אופציה ב׳). close=1: מסיר את הדגל ומתעד שנסגרה."""
    _require_admin(x_admin_key)
    import requests as _rq
    import json as _json
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    b = o.get("billing") or {}
    sh = o.get("shipping") or {}
    num = str(o.get("number"))
    note = ("↩️ החזרה נסגרה — דרך GreenOS" if close
            else "↩️ נפתחה החזרה (איסוף מהלקוח) — דרך GreenOS")
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s),
                 json={"note": note, "customer_note": False}, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    try:   # דגל 'החזרה': הוספה/הסרה
        raw = db.sales_state_get("order_return_list")
        lst = _json.loads(raw) if raw else []
        lst = [x for x in lst if str(x.get("number")) != num]   # תמיד מסירים קודם
        if not close:
            lst.insert(0, {"number": num})
        db.sales_state_set("order_return_list", _json.dumps(lst[:200], ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    if close:
        return {"ok": True, "closed": True}
    src = sh if (sh.get("address_1") or sh.get("city")) else b
    addr = ", ".join(x for x in [src.get("address_1"), src.get("address_2"),
                                 src.get("city")] if x).strip(", ")
    return {"ok": True, "customer": {
        "name": f"{(src.get('first_name') or b.get('first_name') or '')} {(src.get('last_name') or b.get('last_name') or '')}".strip(),
        "phone": b.get("phone") or "", "address": addr, "email": b.get("email") or ""}}


# ══ 🎟️ קופוני הנחה ═══════════════════════════════════════════════════
# ⚠️ אסי (25/08/2026): לקוח בוואטסאפ מבקש הנחה, ואין דרך מהירה לתת לו קוד
# שיעבוד באתר. הדרישה: אחוז או סכום, שם לקוח + סיבה, חד-פעמי או רב-פעמי,
# הגבלה ללקוח — ו"יצירה סופר קלה". נוצר ישירות כקופון WooCommerce, כך
# שהלקוח מזין אותו בקופה כרגיל.
#
# ⛔ בלי אותיות/ספרות מתבלבלות (0/O, 1/I/L) — הקוד מוקרא בטלפון ומוקלד ידנית.
_COUPON_ALPHABET = "ACDEFGHJKMNPQRTUVWXY2346789"


def _coupon_code(kind: str, amount: float) -> str:
    import random as _r
    tag = f"{int(amount)}{'P' if kind == 'percent' else 'S'}"
    rnd = "".join(_r.choice(_COUPON_ALPHABET) for _ in range(4))
    return f"GM{tag}-{rnd}"


class CouponIn(BaseModel):
    kind: str = "percent"        # percent | fixed
    amount: float = 0
    customer_name: str = ""
    reason: str = ""
    email: str = ""              # אם נמסר — הקופון ננעל למייל הזה
    phone: str = ""              # לרישום בלבד
    once: bool = True            # חד-פעמי
    usage_limit: int = 0         # 0 = ללא הגבלה (רלוונטי רק כשonce=False)
    per_user: int = 1
    days: int = 30               # תוקף; 0 = ללא תפוגה
    min_amount: float = 0


@app.post("/api/admin/coupons")
def admin_coupon_create(body: CouponIn, x_admin_key: Optional[str] = Header(None)):
    """יוצר קופון הנחה ב-WooCommerce ומחזיר את הקוד. ⛔ סכום חייב להיות חיובי,
    ואחוז מוגבל ל-100 — קופון שגוי הוא כסף שיוצא."""
    _require_admin(x_admin_key)
    _need("coupons.create")
    import requests as _rq
    kind = "percent" if (body.kind or "").lower().startswith("per") else "fixed_cart"
    amt = round(float(body.amount or 0), 2)
    if amt <= 0:
        raise HTTPException(400, "סכום ההנחה חייב להיות גדול מאפס")
    if kind == "percent" and amt > 100:
        raise HTTPException(400, "אחוז הנחה לא יכול לעלות על 100")
    who = (body.customer_name or "").strip()
    why = (body.reason or "").strip()
    desc = " · ".join(x for x in [who, why, (body.phone or "").strip()] if x) or "קופון ידני"
    payload = {
        "code": _coupon_code("percent" if kind == "percent" else "fixed", amt),
        "discount_type": kind,
        "amount": f"{amt:.2f}",
        "description": desc,
        "individual_use": True,                 # ⛔ לא מצטבר עם קופון אחר
        "usage_limit": 1 if body.once else (int(body.usage_limit or 0) or None),
        "usage_limit_per_user": max(1, int(body.per_user or 1)),
    }
    if body.min_amount and float(body.min_amount) > 0:
        payload["minimum_amount"] = f"{float(body.min_amount):.2f}"
    if (body.email or "").strip():
        payload["email_restrictions"] = [(body.email or "").strip()]
    # ⚠️ טלפון כ-meta ייעודי ולא רק בתיאור — הסינון "הקופונים של הלקוח הזה"
    # חייב מפתח ודאי, לא חיפוש טקסט בתיאור חופשי.
    ph = _il_phone((body.phone or "").strip()) if (body.phone or "").strip() else ""
    if ph:
        payload["meta_data"] = [{"key": "_gm_phone", "value": ph}]
    if int(body.days or 0) > 0:
        from datetime import timedelta as _td
        payload["date_expires"] = (datetime.now() + _td(days=int(body.days))).strftime("%Y-%m-%dT23:59:59")
    base, k, sec = _wc_creds()
    r = _rq.post(f"{base}/wp-json/wc/v3/coupons", json=payload, auth=(k, sec), timeout=45)
    if not r.ok:
        logger.warning("coupon create failed: %s %s", r.status_code, r.text[:200])
        raise HTTPException(502, f"יצירת הקופון נכשלה: {r.text[:120]}")
    c = r.json()
    return {"ok": True, "id": c.get("id"), "code": c.get("code"),
            "amount": c.get("amount"), "discount_type": c.get("discount_type"),
            "expires": c.get("date_expires"), "description": c.get("description")}


@app.get("/api/admin/coupons")
def admin_coupons_list(limit: int = 30, phone: str = "",
                       x_admin_key: Optional[str] = Header(None)):
    """קופונים אחרונים + כמה פעמים מומשו. phone → רק של אותו לקוח.

    ⛔ הסינון לפי meta _gm_phone ולא לפי התיאור: התיאור הוא טקסט חופשי
    שאסי כותב, ואי אפשר לבנות עליו סינון."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, sec = _wc_creds()
    want = _il_phone(phone.strip()) if (phone or "").strip() else ""
    # כשמסננים לפי לקוח מושכים רחב יותר — הקופון שלו יכול להיות ישן
    per = 100 if want else max(1, min(int(limit or 30), 100))
    r = _rq.get(f"{base}/wp-json/wc/v3/coupons",
                params={"per_page": per, "orderby": "date", "order": "desc"},
                auth=(k, sec), timeout=45)
    if not r.ok:
        raise HTTPException(502, "שליפת הקופונים נכשלה")
    rows = []
    for c in (r.json() or []):
        meta = {m.get("key"): m.get("value") for m in (c.get("meta_data") or [])}
        cph = str(meta.get("_gm_phone") or "")
        if want and cph != want:
            continue
        used = int(c.get("usage_count") or 0)
        lim = c.get("usage_limit")
        exp = str(c.get("date_expires") or "")
        rows.append({"id": c.get("id"), "code": str(c.get("code") or "").upper(),
                     "amount": c.get("amount"), "discount_type": c.get("discount_type"),
                     "description": c.get("description"), "phone": cph,
                     "used": used, "limit": lim, "expires": exp,
                     # מצב מחושב — כדי שהמסך לא יצטרך להסיק
                     "spent": bool(lim and used >= int(lim)),
                     "expired": bool(exp and exp[:10] < datetime.now().strftime("%Y-%m-%d")),
                     # ⛔ תפוגה שקדמה ליצירה = ביטול ידני, לא קופון שפג מעצמו.
                     # ההבחנה חשובה: "בוטל" אומר שמישהו החליט, "פג תוקף" זה זמן.
                     "cancelled": bool(exp and str(c.get("date_created") or "")
                                       and exp[:10] < str(c.get("date_created"))[:10]),
                     "created": str(c.get("date_created") or "")[:10]})
        if not want and len(rows) >= int(limit or 30):
            break
    return {"rows": rows}


@app.post("/api/admin/coupons/{cid}/cancel")
def admin_coupon_cancel(cid: int, x_admin_key: Optional[str] = Header(None)):
    """מבטל קופון בלי למחוק אותו — מקדים את התפוגה לאתמול.

    ⚠️ למה זה נפרד ממחיקה (אסי, 25/08/2026): מחיקה מוחקת גם את ההיסטוריה —
    מי קיבל, על מה, וכמה מומש. ביטול משאיר את הרישום ורק מפסיק את התוקף,
    וזה מה שצריך כשלקוח מנצל לרעה או כשהקופון ניתן בטעות.
    ⛔ ל-WooCommerce אין דגל "מבוטל" לקופון — תפוגה בעבר היא הדרך הנתמכת.
    """
    _require_admin(x_admin_key)
    _need("coupons.create")
    import requests as _rq
    from datetime import timedelta as _td
    base, k, sec = _wc_creds()
    past = (datetime.now() - _td(days=1)).strftime("%Y-%m-%dT23:59:59")
    r = _rq.put(f"{base}/wp-json/wc/v3/coupons/{cid}",
                json={"date_expires": past}, auth=(k, sec), timeout=45)
    if not r.ok:
        raise HTTPException(502, "ביטול הקופון נכשל")
    return {"ok": True, "expires": (r.json() or {}).get("date_expires")}


@app.delete("/api/admin/coupons/{cid}")
def admin_coupon_delete(cid: int, x_admin_key: Optional[str] = Header(None)):
    """מחיקת קופון (force) — לביטול קוד שנוצר בטעות."""
    _require_admin(x_admin_key)
    _need("coupons.create")
    import requests as _rq
    base, k, sec = _wc_creds()
    r = _rq.delete(f"{base}/wp-json/wc/v3/coupons/{cid}", params={"force": True},
                   auth=(k, sec), timeout=45)
    return {"ok": r.ok}


@app.post("/api/admin/orders/{oid}/pay-link")
def admin_order_pay_link(oid: int, payments: int = 1,
                         x_admin_key: Optional[str] = Header(None)):
    """מחדש קישור תשלום PayPlus להזמנה קיימת (למשל כשקישור קודם פג תוקף).
    יוצר דף תשלום חדש, מעדכן את מטא ההזמנה ואת מיפוי ה-IPN, ומחזיר link+pru."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    if o.get("status") not in ("pending", "on-hold", "failed"):
        raise HTTPException(400, f"ההזמנה בסטטוס '{o.get('status')}' — לא ממתינה לתשלום")
    b = o.get("billing") or {}
    pp = _payplus_link(float(o.get("total") or 0), str(o.get("number")),
                       {"name": f"{b.get('first_name','')} {b.get('last_name','')}".strip(),
                        "email": b.get("email") or "", "phone": b.get("phone") or ""},
                       payments=payments)
    db.sales_state_set(f"payplus_pru:{pp['pru']}", str(o["id"]))
    try:
        _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                json={"meta_data": [{"key": "greenos_payplus_link", "value": pp["link"]},
                                    {"key": "greenos_payplus_pru", "value": pp["pru"]}]},
                auth=(k, s), timeout=30)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "order_id": o["id"], "number": o.get("number"),
            "total": o.get("total"), "pay_link": pp["link"], "pru": pp["pru"]}



# ══════════════════════════════════════════════════════════════════════
# 🔀 החלפת מוצר בתוך הזמנה + קישורי תשלום נוספים (פיצול לכמה כרטיסים)
# אסי 10/11/2026: "באישור לקוח משנים לו צבע/מוצר שאין במלאי לדומה" — החלפה לפי
# מק"ט (עם בחירת סידורי) או לפי סידורי, שידור מחדש של הפריט החדש בלבד, ותוספת
# מחיר שנגבית בקישור אחד או יותר. החזר על הפרש שלילי = ידני (רק מוצג).
# זה תמיד לפני הוצאת חשבונית, לכן אין טיפול בחשבונית.
# ══════════════════════════════════════════════════════════════════════
_SWAP_LOCKED = {"completed", "cancelled", "refunded", "trash", "checkout-draft"}
_UNPAID_ST = {"pending", "on-hold", "failed"}


def _order_unpaid(o: dict) -> bool:
    """לא שולמה: ממתינה/בהמתנה/נכשלה — או בוטלה אוטומטית בלי תשלום (מסגרת הזמן של
    WC הסתיימה). בהזמנה כזו מותר קישור תשלום, ותשלום מלא מחזיר אותה ל'בטיפול'."""
    st = o.get("status")
    return st in _UNPAID_ST or (st == "cancelled" and not o.get("date_paid"))


def _li_sku(li: dict) -> str:
    """מק"ט הקופה של שורה (כולל `_gm_pos_sku` של החלפה למוצר לא-מחובר)."""
    import auto_transfer
    return auto_transfer.li_pos_sku(li)


_EN_HE_COLOR = {"black": "שחור", "white": "לבן", "gold": "זהב", "blue": "כחול", "green": "ירוק",
                "silver": "כסף", "brown": "חום", "purple": "סגול", "pink": "ורוד", "red": "אדום",
                "gray": "אפור", "grey": "אפור", "orange": "כתום", "yellow": "צהוב", "titanium": "טיטניום"}


def _wc_line_options(product_id: int, pos_name: str) -> list:
    """וריאציות של המוצר שבשורת ההזמנה — לבחירת המוצר באתר כשהמק"ט החדש לא מחובר.
    ממוינות לפי התאמה לשם בקופה (צבע באנגלית→עברית, נפח), עם הצעה מובילה."""
    import requests as _rq
    base, k, s = _wc_creds()
    p = _rq.get(f"{base}/wp-json/wc/v3/products/{int(product_id)}",
                params={"_fields": "id,type,name,price,sku,status"}, auth=(k, s), timeout=25)
    pj = p.json() if p.ok else {}
    if not pj.get("id"):
        return []
    if pj.get("type") != "variable":
        return [{"id": pj["id"], "parent_id": 0, "label": pj.get("name") or "", "price": pj.get("price"),
                 "sku": pj.get("sku") or "", "score": 0}]
    r = _rq.get(f"{base}/wp-json/wc/v3/products/{pj['id']}/variations",
                params={"_fields": "id,sku,price,attributes,status", "per_page": 100}, auth=(k, s), timeout=25)
    nm = (pos_name or "").lower()
    want = {he for en, he in _EN_HE_COLOR.items() if re.search(rf"\b{en}\b", nm)}
    want |= {(n + u).upper() for n, u in re.findall(r"(?<![a-z0-9])(\d+)\s*(tb|gb)\b", nm)}
    want |= {he for he in set(_EN_HE_COLOR.values()) if he in (pos_name or "")}
    out = []
    for v in (r.json() if r.ok else []):
        opts = [str(a.get("option") or "") for a in (v.get("attributes") or [])]
        score = sum(1 for o in opts if o in want or o.upper().replace(" ", "") in want)
        out.append({"id": v["id"], "parent_id": pj["id"], "label": " · ".join(o for o in opts if o),
                     "price": v.get("price"), "sku": v.get("sku") or "", "score": score,
                     "status": v.get("status")})
    out.sort(key=lambda x: -x["score"])
    return out


def _wc_by_sku_swap(sku: str) -> Optional[dict]:
    """מוצר/וריאציה באתר לפי SKU מדויק (products?sku= מחזיר גם וריאציות). (שם נפרד — היה דורס את _wc_by_sku של בדיקת המלאי)"""
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/products",
                params={"sku": sku, "_fields": "id,parent_id,type,name,price,sku,status,image,images"},
                auth=(k, s), timeout=25)
    arr = r.json() if r.ok else []
    return next((p for p in (arr if isinstance(arr, list) else [])
                 if str(p.get("sku") or "").strip() == sku), None)


def _swap_state(oid, key) -> list:
    import json as _j
    try:
        raw = db.sales_state_get(f"{key}:{oid}")
        return _j.loads(raw) if raw else []
    except Exception:  # noqa: BLE001
        return []


def _swap_state_set(oid, key, lst):
    import json as _j
    db.sales_state_set(f"{key}:{oid}", _j.dumps(lst[-40:], ensure_ascii=False))


def _order_xpay(oid) -> list:
    """קישורי התשלום הנוספים של ההזמנה + הסטטוס העדכני מטבלת pay_links."""
    out = []
    for x in _swap_state(oid, "order_xpay"):
        rec = db.pay_link_get(x.get("pru") or "") or {}
        out.append({**x, "status": rec.get("status") or "pending",
                    "approval": rec.get("approval") or "", "four_digits": rec.get("four_digits") or "",
                    "brand": rec.get("brand") or "", "paid_at": rec.get("paid_at") or ""})
    return out


def _order_swap_ctx(o: dict) -> dict:
    """היסטוריית החלפות + קישורים נוספים + כמה עוד לגבות (ברירת מחדל לטופס)."""
    oid = o.get("id")
    swaps = _swap_state(oid, "order_swaps")
    xpay = [x for x in _order_xpay(oid) if x.get("status") != "void"]
    net = round(sum(float(s.get("diff") or 0) for s in swaps), 2)
    asked = round(sum(float(x.get("amount") or 0) for x in xpay), 2)
    paid = round(sum(float(x.get("amount") or 0) for x in xpay if x.get("status") == "paid"), 2)
    if _order_unpaid(o):                   # ההזמנה עוד לא שולמה — כל הסכום פתוח לגבייה
        due = float(o.get("total") or 0) - asked
    else:
        due = net - asked
    return {"swaps": swaps, "extra_pay": xpay, "swap_net": net,
            "extra_due": round(max(0.0, due), 2), "extra_paid": paid,
            "refund_owed": round(max(0.0, -net), 2)}


def _pos_item_live(sku: str) -> dict:
    """מוצר קופה שעוד לא נכנס לעותק הקטלוג (נפתח היום — הקטלוג מתרענן במחזור).
    אסי 23/11/26: מק"ט 521030 חדש לא נמצא בחיפוש ההחלפה. מחזיר רשומה בפורמט catalog_load או {}."""
    sku = (sku or "").strip()
    if not re.fullmatch(r"\d{3,9}", sku):
        return {}
    try:
        p = poller.client().get_product(sku) or {}
    except Exception as e:  # noqa: BLE001
        logger.info("pos live lookup %s: %s", sku, e)
        return {}
    if not p or str(p.get("id") or "") != sku:
        return {}
    bc = (p.get("barcode") or "").strip()
    return {"name": p.get("name") or "", "stock": p.get("currentStock") or 0,
            "kind": "serial" if p.get("isSerial") else ("barcode" if bc else "other"),
            "barcode": bc, "active": bool(p.get("isActive"))}


@app.get("/api/admin/orders/{oid}/swap/search")
def admin_order_swap_search(oid: int, q: str, x_admin_key: Optional[str] = Header(None)):
    """חיפוש מוצר חלופי: לפי סידורי (אינדקס סריאל→מוצר) ו/או לפי מק"ט/שם בקטלוג הקופה."""
    _require_admin(x_admin_key)
    qq = (q or "").strip()
    if len(qq) < 2:
        return {"serials": [], "products": []}
    serials = []
    if len(qq) >= 5 and not re.search(r"\s", qq):
        try:
            serials = db.serial_search(qq, limit=8)
        except Exception:  # noqa: BLE001
            serials = []
    cat = db.catalog_load() or {}
    words = [w.lower() for w in qq.split() if w]
    prods = []
    if qq not in cat:                       # מוצר חדש שעוד לא בעותק הקטלוג → ישירות מהקופה
        live = _pos_item_live(qq)
        if live:
            cat = dict(cat)
            cat[qq] = live
    if qq in cat:                           # מק"ט מדויק קודם
        prods.append({"sku": qq, "name": cat[qq].get("name") or "", "kind": cat[qq].get("kind"),
                      "stock": cat[qq].get("stock") or 0})
    for sku, it in cat.items():
        if len(prods) >= 15:
            break
        if sku == qq:
            continue
        hay = f"{sku} {it.get('name') or ''} {it.get('barcode') or ''}".lower()
        if all(w in hay for w in words):
            prods.append({"sku": sku, "name": it.get("name") or "", "kind": it.get("kind"),
                          "stock": it.get("stock") or 0})
    prods.sort(key=lambda p: (p["sku"] != qq, -(p.get("stock") or 0)))
    return {"serials": serials, "products": prods}


@app.get("/api/admin/orders/{oid}/swap/sku")
def admin_order_swap_sku(oid: int, sku: str, line_id: int = 0, x_admin_key: Optional[str] = Header(None)):
    """פרטי מוצר חלופי: מחיר+תמונה מהאתר, מלאי לפי סניף והסידוריים הזמינים בכל סניף."""
    _require_admin(x_admin_key)
    sku = (sku or "").strip()
    if not sku:
        raise HTTPException(400, "חסר מק״ט")
    cat = (db.catalog_load() or {}).get(sku) or _pos_item_live(sku)
    out = {"sku": sku, "name": cat.get("name") or "", "is_serial": cat.get("kind") == "serial",
           "wc": None, "stock": {}, "serials": [], "branches": {}}
    try:
        wp = _wc_by_sku_swap(sku)
        if wp:
            img = wp.get("image") or ((wp.get("images") or [None])[0]) or {}
            out["wc"] = {"id": wp.get("id"), "parent_id": wp.get("parent_id") or 0,
                         "name": wp.get("name"), "price": wp.get("price"),
                         "status": wp.get("status"), "img": (img or {}).get("src") or ""}
            out["name"] = out["name"] or wp.get("name") or ""
    except Exception as e:  # noqa: BLE001
        logger.warning("swap sku: wc lookup %s failed: %s", sku, e)
    try:
        out["stock"] = {int(b): int(q or 0) for b, q in (poller.client().get_product_stock(sku) or {}).items()}
    except Exception as e:  # noqa: BLE001
        logger.warning("swap sku: stock %s failed: %s", sku, e)
    if out["is_serial"]:
        try:
            units = [u for u in (poller.client().get_product_serials(sku) or [])
                     if int(u.get("status") or 0) == 1 and u.get("serial")]
            dyn = db.serial_dynamic_status([str(u["serial"]) for u in units])
            for u in sorted(units, key=lambda u: (int(u.get("branchId") or 0), str(u.get("insertDate") or ""))):
                d = dyn.get(str(u["serial"])) or {}
                out["serials"].append({"serial": str(u["serial"]), "branch": int(u.get("branchId") or 0),
                                       "branch_name": cfg.branch_name(u.get("branchId")),
                                       "since": str(u.get("insertDate") or "")[:10],
                                       "dyn": d.get("kind") or "",
                                       "dyn_to": cfg.branch_name(d.get("to_branch")) if d else ""})
        except Exception as e:  # noqa: BLE001
            logger.warning("swap sku: serials %s failed: %s", sku, e)
    out["branches"] = {b: cfg.branch_name(b) for b in (1, 2, 3, 4, 5)}
    out["wc_options"] = []
    if not out["wc"] and line_id:
        # המק"ט לא מחובר לאתר: מציעים את הווריאציות של המוצר שכבר בשורה (למשל צבע אחר
        # של אותו דגם) — המוצר באתר לתצוגה בהזמנה, מק"ט הקופה לשידור לסניף בלבד.
        try:
            import requests as _rq
            base, k, s = _wc_creds()
            r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", params={"_fields": "line_items"},
                        auth=(k, s), timeout=25)
            li = next((x for x in ((r.json() if r.ok else {}).get("line_items") or [])
                       if int(x.get("id") or 0) == int(line_id)), None)
            if li and li.get("product_id"):
                out["wc_options"] = _wc_line_options(int(li["product_id"]), out["name"])
        except Exception as e:  # noqa: BLE001
            logger.warning("swap sku: wc options %s failed: %s", sku, e)
    return out


class OrderSwapIn(BaseModel):
    line_id: int
    sku: str
    serial: str = ""
    price: Optional[float] = None      # מחיר ליחידה; None = מחיר האתר
    rebroadcast: bool = True
    wc_id: int = 0                     # מוצר/וריאציה באתר לשורה, כשהמק"ט לא מחובר לאתר
    display_name: str = ""             # שם השורה בהזמנה כשהמוצר באתר לא תואם למק"ט (PS5 Digital→Blu-ray)


def _swap_rebroadcast(o: dict, old_sku: str, old_name: str, new_sku: str, new_name: str,
                      serial: str, pin_branch: Optional[int]) -> dict:
    """משדר מחדש **רק** את הפריט שהוחלף: מוחק בקשות ממתינות של הפריט הישן, מנקה
    התראות משמרת שנדחו עליו, ומשדר את החדש (עם הסידורי שנבחר, אם נבחר)."""
    import auto_transfer
    onum = str(o.get("number"))
    out = {"cleared": 0, "created": [], "warnings": []}
    catalog = db.catalog_load()
    if not catalog:
        out["warnings"].append("קטלוג הקופה לא טעון — לא שודר. נסה 'שדר מחדש' בעוד דקה")
        return out
    for ln in db.plan_list():
        cb = ln.get("created_by") or ""
        if (re.search(rf"הזמנת אתר #{onum}(?!\d)", cb) and not cb.startswith("השלמה")
                and str(ln.get("product_id")) == old_sku):
            try:
                db.plan_delete(ln.get("id"))
                out["cleared"] += 1
            except Exception:  # noqa: BLE001
                pass
    try:
        stale = [a["id"] for a in db.shift_alerts_pending()
                 if re.search(rf"#{onum}(?!\d)", a.get("text") or "")
                 and (old_sku in (a.get("text") or "") or (old_name and old_name[:25] in (a.get("text") or "")))]
        if stale:
            db.shift_alerts_clear(stale)
    except Exception as e:  # noqa: BLE001
        logger.warning("swap: purge shift alerts %s failed: %s", onum, e)
    try:
        done = [f for f in db.plan_fulfilled_for_order(onum) if str(f.get("product_id")) == old_sku]
        if done and old_sku != new_sku:
            f = done[-1]
            out["warnings"].append(f"הפריט הקודם כבר הועבר בפועל ({cfg.branch_name(f.get('from_branch'))}→"
                                   f"{cfg.branch_name(f.get('to_branch'))}) — צריך לטפל בו ידנית")
    except Exception:  # noqa: BLE001
        pass
    if pin_branch == auto_transfer.SITE_BRANCH:
        out["warnings"].append("היחידה שנבחרה כבר נמצאת באתר — לא נשלחה בקשת העברה")
        return out
    created = auto_transfer._handle_order(o, catalog, pins={new_sku: serial} if serial else None,
                                          only_skus={new_sku})
    out["created"] = created
    li_qty = sum(int(li.get("quantity") or 1) for li in (o.get("line_items") or [])
                 if _li_sku(li) == new_sku)
    got = sum(int(c.get("qty") or 0) for c in created if not c.get("balance"))
    cat_it = catalog.get(new_sku) or {}
    tracked = new_sku in catalog and cat_it.get("is_stock") is not False
    try:
        import json as _j
        raw = db.sales_state_get("order_oos_list")
        ent = next((x for x in (_j.loads(raw) if raw else []) if str(x.get("number")) == onum), None)
        if tracked and got < li_qty:
            auto_transfer._mark_oos(onum, new_name, partial=bool(got))
            out["warnings"].append("אין מספיק מלאי לפריט החדש בסניפים — ההזמנה סומנה כחסרה")
        elif ent and (ent.get("item") or "") in (old_name, cat_it.get("name"),
                                                  (catalog.get(old_sku) or {}).get("name")):
            auto_transfer._unmark_oos(onum)   # החוסר היה של הפריט שהוחלף
    except Exception as e:  # noqa: BLE001
        logger.warning("swap oos flags %s: %s", onum, e)
    if created:
        try:
            auto_transfer._alert_created(o, created)
        except Exception as e:  # noqa: BLE001
            logger.warning("swap rebroadcast alert %s: %s", onum, e)
    if not any(not _li_sku(x) for x in (o.get("line_items") or [])):
        auto_transfer._unmark_unmatched(onum)   # אין יותר שורה בלי מק"ט קופה
    db.sales_state_set(f"auto_tr_seen:{o.get('id')}", "swap")
    return out


@app.post("/api/admin/orders/{oid}/swap-item")
def admin_order_swap_item(oid: int, body: OrderSwapIn, x_admin_key: Optional[str] = Header(None),
                          x_device_token: Optional[str] = Header(None)):
    """מחליף שורת מוצר בהזמנה במוצר אחר (או בסידורי אחר של אותו מוצר), בלי לגעת בסטטוס.
    משמר את תוספי Product Add-Ons של השורה, כותב הערה פנימית, ומשדר מחדש את הפריט החדש."""
    _require_admin(x_admin_key)
    import requests as _rq
    actor = _actor_name(x_admin_key, x_device_token) or "GreenOS"
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    if o.get("status") in _SWAP_LOCKED:
        raise HTTPException(400, f"אי אפשר להחליף מוצר בהזמנה בסטטוס '{o.get('status')}'")
    li = next((x for x in (o.get("line_items") or []) if int(x.get("id") or 0) == body.line_id), None)
    if not li:
        raise HTTPException(404, "שורת המוצר לא נמצאה בהזמנה (אולי כבר הוחלפה — רענן)")
    new_sku = (body.sku or "").strip()
    serial = (body.serial or "").strip()
    old_sku = _li_sku(li)
    if not new_sku:
        raise HTTPException(400, "חסר מק״ט למוצר החדש")
    if new_sku == old_sku and not serial:
        raise HTTPException(400, "זה אותו מוצר — בחר מוצר אחר או סידורי ספציפי")
    wp = _wc_by_sku_swap(new_sku)
    if not wp and body.wc_id:
        wr = _rq.get(f"{base}/wp-json/wc/v3/products/{int(body.wc_id)}",
                     params={"_fields": "id,parent_id,type,name,price,sku,status"}, auth=(k, s), timeout=25)
        wp = wr.json() if wr.ok and (wr.json() or {}).get("id") else None
        if wp and wp.get("type") == "variable":
            raise HTTPException(400, "בחר וריאציה ספציפית (צבע/נפח), לא את מוצר האב")
    if not wp:
        raise HTTPException(404, f"המק״ט {new_sku} לא מחובר למוצר באתר — בחר איזה מוצר באתר יופיע בהזמנה")
    pos_override = str(wp.get("sku") or "").strip() != new_sku   # מוצר באתר בלי המק"ט הזה
    pin_branch = None
    if serial:
        try:
            units = poller.client().get_product_serials(new_sku) or []
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"בדיקת הסידורי בקופה נכשלה: {str(e)[:80]}")
        u = next((u for u in units if str(u.get("serial")) == serial and int(u.get("status") or 0) == 1), None)
        if not u:
            raise HTTPException(400, f"הסידורי {serial} לא זמין במלאי של מק״ט {new_sku} (נמכר / לא קיים)")
        pin_branch = int(u.get("branchId") or 0) or None
    qty = max(1, int(li.get("quantity") or 1))
    unit = float(body.price) if body.price is not None else float(wp.get("price") or 0)
    if unit < 0:
        raise HTTPException(400, "מחיר לא תקין")
    old_total = round(float(li.get("total") or 0), 2)
    new_total = round(unit * qty, 2)
    is_var = wp.get("type") == "variation"
    keep_meta = [{"key": m.get("key"), "value": m.get("value")}
                 for m in (li.get("meta_data") or [])
                 if re.search(r"#\d{2,}", str(m.get("key") or "")) and not str(m.get("key")).startswith("_")]
    new_li = {"product_id": int(wp.get("parent_id") if is_var else wp.get("id")),
              "quantity": qty, "subtotal": f"{new_total:.2f}", "total": f"{new_total:.2f}",
              "meta_data": keep_meta + [{"key": "_gm_swapped_from", "value": old_sku}]
              + ([{"key": "_gm_serial", "value": serial}] if serial else [])
              + ([{"key": "_gm_pos_sku", "value": new_sku}] if pos_override else [])}
    if is_var:
        new_li["variation_id"] = int(wp.get("id"))
    disp = re.sub(r"\s+", " ", (body.display_name or "")).strip()[:190]
    if disp and pos_override:
        # WC REST מחייב מוצר לשורה, אבל השם נשמר כמו שנשלח — הלקוח רואה את המוצר האמיתי
        new_li["name"] = disp
        new_li["meta_data"].append({"key": "_gm_display_override", "value": "1"})
    # quantity=0 על השורה הקיימת = הסרה (WC REST); ⚠️ בלי 'status' — לא נוגעים בסטטוס
    payload = {"line_items": [{"id": int(li["id"]), "quantity": 0}, new_li]}
    pr = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}", json=payload, auth=(k, s), timeout=45)
    if not pr.ok:
        logger.warning("swap-item failed %s: %s %s", oid, pr.status_code, pr.text[:300])
        raise HTTPException(502, f"עדכון ההזמנה באתר נכשל ({pr.status_code})")
    nj = pr.json()
    if any(int(x.get("id") or 0) == int(li["id"]) for x in (nj.get("line_items") or [])):
        logger.warning("swap-item %s: old line %s still present after PUT", oid, li["id"])
    _before = {int(x.get("id") or 0) for x in (o.get("line_items") or [])}
    nl = next((x for x in reversed(nj.get("line_items") or [])
               if int(x.get("id") or 0) not in _before), {})
    new_name = nl.get("name") or wp.get("name") or new_sku
    diff = round(new_total - old_total, 2)
    rec = {"at": db.now_iso(), "by": actor, "old_sku": old_sku, "old_name": li.get("name") or "",
           "new_sku": new_sku, "new_name": new_name, "serial": serial, "qty": qty,
           "old_total": old_total, "new_total": new_total, "diff": diff,
           "old_line": int(li["id"]), "new_line": int(nl.get("id") or 0)}
    swaps = _swap_state(oid, "order_swaps")
    swaps.append(rec)
    _swap_state_set(oid, "order_swaps", swaps)
    dtxt = (f"תוספת לגבייה ₪{diff:,.0f}" if diff > 0 else
            f"מגיע ללקוח החזר ₪{-diff:,.0f} (ידני)" if diff < 0 else "ללא הפרש מחיר")
    note = (f"🔀 הוחלף מוצר באישור הלקוח: {li.get('name')} ({old_sku}) ← במקומו: {new_name} ({new_sku})"
            + (f" · סידורי {serial}" if serial else "")
            + f" · ₪{old_total:,.0f}→₪{new_total:,.0f} · {dtxt} · ע״י {actor} (GreenOS)")
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": note, "customer_note": False}, auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    rb = None
    if body.rebroadcast and nj.get("status") not in _UNPAID_ST:
        try:
            rb = _swap_rebroadcast(nj, old_sku, li.get("name") or "", new_sku, new_name, serial, pin_branch)
        except Exception as e:  # noqa: BLE001
            logger.warning("swap rebroadcast %s failed: %s", oid, e)
            rb = {"created": [], "warnings": [f"השידור מחדש נכשל: {str(e)[:80]} — נסה 'שדר מחדש'"]}
    logger.info("order %s: swapped %s -> %s (serial=%s, diff=%s) by %s", nj.get("number"),
                old_sku, new_sku, serial or "-", diff, actor)
    return {"ok": True, "swap": rec, "order_total": nj.get("total"),
            "addons_kept": len(keep_meta), "rebroadcast": rb,
            "ctx": _order_swap_ctx(nj)}


class OrderRepriceIn(BaseModel):
    line_id: int
    price: float                       # מחיר ליחידה החדש


@app.post("/api/admin/orders/{oid}/reprice-item")
def admin_order_reprice_item(oid: int, body: OrderRepriceIn, x_admin_key: Optional[str] = Header(None),
                             x_device_token: Optional[str] = Header(None)):
    """עדכון מחיר של שורה בהזמנה (אסי 23/11/26: אחרי החלפה ששכחו לעדכן בה מחיר).
    לא נוגע בסטטוס. ההפרש נרשם בהיסטוריית ההחלפות → 'פתוח לגבייה' / 'מגיע החזר' מתעדכנים."""
    _require_admin(x_admin_key)
    import requests as _rq
    actor = _actor_name(x_admin_key, x_device_token) or "GreenOS"
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    if o.get("status") in _SWAP_LOCKED:
        raise HTTPException(400, f"אי אפשר לשנות מחיר בהזמנה בסטטוס '{o.get('status')}'")
    li = next((x for x in (o.get("line_items") or []) if int(x.get("id") or 0) == body.line_id), None)
    if not li:
        raise HTTPException(404, "שורת המוצר לא נמצאה בהזמנה — רענן")
    unit = float(body.price)
    if not (0 <= unit <= 200000):
        raise HTTPException(400, "מחיר לא תקין")
    qty = max(1, int(li.get("quantity") or 1))
    old_total = round(float(li.get("total") or 0), 2)
    new_total = round(unit * qty, 2)
    if abs(new_total - old_total) < 0.005:
        raise HTTPException(400, "זה כבר המחיר של השורה")
    pr = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                 json={"line_items": [{"id": int(li["id"]), "subtotal": f"{new_total:.2f}",
                                       "total": f"{new_total:.2f}"}]},
                 auth=(k, s), timeout=45)
    if not pr.ok:
        logger.warning("reprice-item failed %s: %s %s", oid, pr.status_code, pr.text[:300])
        raise HTTPException(502, f"עדכון ההזמנה באתר נכשל ({pr.status_code})")
    nj = pr.json()
    nl = next((x for x in (nj.get("line_items") or []) if int(x.get("id") or 0) == int(li["id"])), {})
    got = round(float(nl.get("total") or 0), 2)
    if abs(got - new_total) > 0.01:
        logger.warning("reprice-item %s: line total %s != %s after PUT", oid, got, new_total)
    sku = _li_sku(li)
    diff = round(new_total - old_total, 2)
    rec = {"kind": "reprice", "at": db.now_iso(), "by": actor, "old_sku": sku, "old_name": li.get("name") or "",
           "new_sku": sku, "new_name": li.get("name") or "", "serial": "", "qty": qty,
           "old_total": old_total, "new_total": new_total, "diff": diff,
           "old_line": int(li["id"]), "new_line": int(li["id"])}
    swaps = _swap_state(oid, "order_swaps")
    swaps.append(rec)
    _swap_state_set(oid, "order_swaps", swaps)
    dtxt = (f"תוספת לגבייה ₪{diff:,.0f}" if diff > 0 else f"מגיע ללקוח החזר ₪{-diff:,.0f} (ידני)")
    note = (f"✏️ עודכן מחיר: {li.get('name')} ({sku}) ×{qty} · ₪{old_total:,.0f}→₪{new_total:,.0f} · {dtxt}"
            f" · ע״י {actor} (GreenOS)")
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": note, "customer_note": False}, auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    logger.info("order %s: repriced line %s %s->%s by %s", nj.get("number"), li["id"], old_total, new_total, actor)
    return {"ok": True, "swap": rec, "order_total": nj.get("total"), "ctx": _order_swap_ctx(nj)}


class OrderRemoveIn(BaseModel):
    line_id: int


@app.post("/api/admin/orders/{oid}/remove-item")
def admin_order_remove_item(oid: int, body: OrderRemoveIn, x_admin_key: Optional[str] = Header(None),
                            x_device_token: Optional[str] = Header(None)):
    """מסיר שורת מוצר מההזמנה (למשל מטען שהלקוח ויתר עליו), בלי לגעת בסטטוס.
    מבטל בקשות העברה ממתינות של הפריט, מנקה את דגל החוסר אם הוא היה שלו, ורושם
    החזר שמגיע ללקוח (ידני). שורה אחרונה לא מוסרים — מבטלים את ההזמנה."""
    _require_admin(x_admin_key)
    import requests as _rq
    import auto_transfer
    actor = _actor_name(x_admin_key, x_device_token) or "GreenOS"
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    if o.get("status") in _SWAP_LOCKED:
        raise HTTPException(400, f"אי אפשר להסיר מוצר מהזמנה בסטטוס '{o.get('status')}'")
    lines = o.get("line_items") or []
    li = next((x for x in lines if int(x.get("id") or 0) == body.line_id), None)
    if not li:
        raise HTTPException(404, "שורת המוצר לא נמצאה בהזמנה (אולי כבר הוסרה — רענן)")
    if len(lines) <= 1:
        raise HTTPException(400, "זה המוצר היחיד בהזמנה — במקום להסיר, בטל את ההזמנה")
    pr = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                 json={"line_items": [{"id": int(li["id"]), "quantity": 0}]}, auth=(k, s), timeout=45)
    if not pr.ok:
        logger.warning("remove-item failed %s: %s %s", oid, pr.status_code, pr.text[:300])
        raise HTTPException(502, f"עדכון ההזמנה באתר נכשל ({pr.status_code})")
    nj = pr.json()
    old_sku = _li_sku(li)
    old_name = li.get("name") or ""
    old_total = round(float(li.get("total") or 0), 2)
    qty = max(1, int(li.get("quantity") or 1))
    rec = {"kind": "remove", "at": db.now_iso(), "by": actor, "old_sku": old_sku, "old_name": old_name,
           "new_sku": "", "new_name": "", "serial": "", "qty": qty,
           "old_total": old_total, "new_total": 0.0, "diff": -old_total, "old_line": int(li["id"]), "new_line": 0}
    swaps = _swap_state(oid, "order_swaps")
    swaps.append(rec)
    _swap_state_set(oid, "order_swaps", swaps)
    unpaid = o.get("status") in _UNPAID_ST
    note = (f"➖ הוסר מוצר מההזמנה באישור הלקוח: {old_name} ({old_sku}) ×{qty} · ₪{old_total:,.0f}"
            + ("" if unpaid or old_total <= 0 else f" · מגיע ללקוח החזר ₪{old_total:,.0f} (ידני)")
            + f" · ע״י {actor} (GreenOS)")
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": note, "customer_note": False}, auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    warnings = []
    cleared = 0
    onum = str(o.get("number"))
    if old_sku:
        for ln in db.plan_list():
            cb = ln.get("created_by") or ""
            if (re.search(rf"הזמנת אתר #{onum}(?!\d)", cb) and not cb.startswith("השלמה")
                    and str(ln.get("product_id")) == old_sku):
                try:
                    db.plan_delete(ln.get("id"))
                    cleared += 1
                except Exception:  # noqa: BLE001
                    pass
        try:
            stale = [a["id"] for a in db.shift_alerts_pending()
                     if re.search(rf"#{onum}(?!\d)", a.get("text") or "")
                     and (old_sku in (a.get("text") or "") or (old_name and old_name[:25] in (a.get("text") or "")))]
            if stale:
                db.shift_alerts_clear(stale)
        except Exception as e:  # noqa: BLE001
            logger.warning("remove: purge shift alerts %s failed: %s", onum, e)
        try:
            done = [f for f in db.plan_fulfilled_for_order(onum) if str(f.get("product_id")) == old_sku]
            if done:
                f = done[-1]
                warnings.append(f"הפריט כבר הועבר בפועל ({cfg.branch_name(f.get('from_branch'))}→"
                                f"{cfg.branch_name(f.get('to_branch'))}) — להחזיר אותו למלאי ידנית")
        except Exception:  # noqa: BLE001
            pass
        try:
            import json as _j
            raw = db.sales_state_get("order_oos_list")
            ent = next((x for x in (_j.loads(raw) if raw else []) if str(x.get("number")) == onum), None)
            cat_name = ((db.catalog_load() or {}).get(old_sku) or {}).get("name")
            if ent and (ent.get("item") or "") in (old_name, cat_name):
                auto_transfer._unmark_oos(onum)   # החוסר היה של הפריט שהוסר
        except Exception as e:  # noqa: BLE001
            logger.warning("remove oos flags %s: %s", onum, e)
    if not any(not _li_sku(x) for x in (nj.get("line_items") or [])):
        auto_transfer._unmark_unmatched(onum)
    logger.info("order %s: removed line %s (%s) by %s", onum, li["id"], old_sku, actor)
    return {"ok": True, "removed": rec, "order_total": nj.get("total"), "cleared": cleared,
            "warnings": warnings, "ctx": _order_swap_ctx(nj)}


class XPayPart(BaseModel):
    amount: float
    payments: int = 1


class XPayIn(BaseModel):
    parts: list[XPayPart]
    desc: str = ""


@app.post("/api/admin/orders/{oid}/extra-pay")
def admin_order_extra_pay(oid: int, body: XPayIn, x_admin_key: Optional[str] = Header(None),
                          x_device_token: Optional[str] = Header(None)):
    """קישור תשלום אחד או יותר להזמנה (תוספת אחרי החלפה / פיצול לכמה כרטיסים).
    ⚠️ ממופה ל-'orderx:' ולא למספר ההזמנה — תשלום כזה **לא** משנה את סטטוס ההזמנה
    (אלא אם ההזמנה טרם שולמה וסך הקישורים ששולמו מכסה את כולה)."""
    _require_admin(x_admin_key)
    import requests as _rq
    parts = [p for p in (body.parts or []) if float(p.amount or 0) > 0]
    if not parts:
        raise HTTPException(400, "אין סכום לגבייה")
    if len(parts) > 6:
        raise HTTPException(400, "עד 6 קישורים בבת אחת")
    actor = _actor_name(x_admin_key, x_device_token) or "GreenOS"
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                params={"_fields": "id,number,status,total,billing,date_paid"}, auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    if o.get("status") in _SWAP_LOCKED and not _order_unpaid(o):
        raise HTTPException(400, f"ההזמנה בסטטוס '{o.get('status')}'")
    b = o.get("billing") or {}
    cust = {"name": f"{b.get('first_name','')} {b.get('last_name','')}".strip(),
            "email": b.get("email") or "", "phone": b.get("phone") or ""}
    desc = (body.desc or "").strip() or ("תשלום להזמנה" if _order_unpaid(o) else "תוספת להזמנה")
    lst = _swap_state(oid, "order_xpay")
    made = []
    n = len(parts)
    for i, p in enumerate(parts, 1):
        amt = round(float(p.amount), 2)
        tag = f"{desc} #{o.get('number')}" + (f" ({i}/{n})" if n > 1 else "")
        pp = _payplus_link(amt, f"{o.get('number')}-x{len(lst) + 1}", cust, payments=p.payments)
        db.sales_state_set(f"payplus_pru:{pp['pru']}", f"orderx:{oid}")
        db.pay_link_add(pp["pru"], tag, amt, cust["name"], cust["phone"])
        x = {"pru": pp["pru"], "link": pp["link"], "amount": amt, "payments": max(1, int(p.payments or 1)),
             "desc": tag, "at": db.now_iso(), "by": actor}
        lst.append(x)
        made.append(x)
    _swap_state_set(oid, "order_xpay", lst)
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": "💳 נוצרו קישורי תשלום נוספים: " + " · ".join(
                     f"₪{x['amount']:,.0f}" + (f" ב-{x['payments']} תשלומים" if x['payments'] > 1 else "")
                     for x in made) + f" · ע״י {actor} (GreenOS)", "customer_note": False},
                 auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "links": made, "number": o.get("number")}


@app.post("/api/admin/orders/{oid}/extra-pay/{pru}/void")
def admin_order_extra_pay_void(oid: int, pru: str, x_admin_key: Optional[str] = Header(None)):
    """מסמן קישור נוסף שלא שולם כמבוטל (לא נספר יותר בגבייה). הקישור ב-PayPlus פג לבד."""
    _require_admin(x_admin_key)
    lst = _swap_state(oid, "order_xpay")
    if not any(x.get("pru") == pru for x in lst):
        raise HTTPException(404, "הקישור לא שייך להזמנה")
    if (db.pay_link_get(pru) or {}).get("status") == "paid":
        raise HTTPException(400, "הקישור כבר שולם — אי אפשר לבטל")
    db.pay_link_void(pru)
    return {"ok": True}


def _order_xpay_paid(oid: int, pru: str, f: dict) -> None:
    """תשלום על קישור נוסף אושר: רושם בטבלה, כותב הערה בהזמנה (פעם אחת), ואם ההזמנה
    עוד לא שולמה וסך הקישורים ששולמו מכסה אותה — מסמן אותה כשולמה."""
    import requests as _rq
    first = db.pay_link_mark_paid(pru, f.get("tx"), f.get("approval"), f.get("four_digits"), f.get("brand"))
    if not first:
        return                          # כבר טופל (IPN כפול / polling מקביל)
    creds = _wc_creds()
    if not creds:
        return
    base, k, s = creds
    amt = float((db.pay_link_get(pru) or {}).get("amount") or 0)
    try:   # ת.ז בעל הכרטיס — לא נשמרת ב-pay_links, נשמרת על רשומת הקישור בהזמנה
        lst = _swap_state(oid, "order_xpay")
        for x in lst:
            if x.get("pru") == pru:
                x["id_number"] = f.get("id_number") or ""
        _swap_state_set(oid, "order_xpay", lst)
    except Exception:  # noqa: BLE001
        pass
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": (f"GreenOS · PayPlus: תשלום נוסף ₪{amt:,.0f} אושר ✓ "
                                f"עסקה {f.get('tx') or '?'} · אישור {f.get('approval') or '?'} · "
                                f"{f.get('brand') or ''} ****{f.get('four_digits') or ''}"
                                + (f" · ת.ז {f.get('id_number')}" if f.get('id_number') else ""))},
                 auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                    params={"_fields": "id,status,total,date_paid"}, auth=(k, s), timeout=30)
        o = r.json() if r.ok else {}
        if o and _order_unpaid(o):
            paid = sum(float(x.get("amount") or 0) for x in _order_xpay(oid) if x.get("status") == "paid")
            if paid + 0.5 >= float(o.get("total") or 0):
                _pp_mark_paid(int(oid), f)
    except Exception as e:  # noqa: BLE001
        logger.warning("xpay settle check %s failed: %s", oid, e)


@app.post("/api/admin/orders/{oid}/extra-pay/{pru}/send")
def admin_order_extra_pay_send(oid: int, pru: str, x_admin_key: Optional[str] = Header(None)):
    """שולח ללקוח בוואטסאפ קישור נוסף (תבנית תשלום עם כפתור; נסיגה לטקסט/תבנית)."""
    _require_admin(x_admin_key)
    import requests as _rq
    x = next((x for x in _swap_state(oid, "order_xpay") if x.get("pru") == pru), None)
    if not x:
        raise HTTPException(404, "הקישור לא שייך להזמנה")
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                params={"_fields": "id,number,billing"}, auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    b = o.get("billing") or {}
    amt = f"{float(x.get('amount') or 0):,.0f}"
    text = (f"היי {b.get('first_name') or ''}, מצורף קישור לתשלום ₪{amt} עבור הזמנה "
            f"#{o.get('number')}:\n{x.get('link')}").strip()
    return wa_send_guaranteed(WaSendSure(phone=b.get("phone") or "", text=text,
                                         name=b.get("first_name") or "",
                                         order_number=str(o.get("number")), total=amt, pru=pru),
                              x_admin_key)


@app.post("/api/admin/orders/{oid}/resend-confirm")
def admin_order_resend_confirm(oid: int, x_admin_key: Optional[str] = Header(None),
                               x_device_token: Optional[str] = Header(None)):
    """שולח שוב ללקוח את מייל אישור ההזמנה של WooCommerce — עם הפריטים המעודכנים."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                params={"_fields": "id,number,status,billing"}, auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    email = ((o.get("billing") or {}).get("email") or "").strip()
    if not email:
        raise HTTPException(400, "אין כתובת מייל בהזמנה")
    tpl = "customer_invoice" if o.get("status") in _UNPAID_ST else "customer_processing_order"
    sr = _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/actions/send_email",
                  json={"template_id": tpl}, auth=(k, s), timeout=45)
    if not sr.ok:
        logger.warning("resend-confirm %s failed: %s %s", oid, sr.status_code, sr.text[:300])
        raise HTTPException(502, f"שליחת המייל נכשלה ({sr.status_code})")
    actor = _actor_name(x_admin_key, x_device_token) or "GreenOS"
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": f"📧 אישור ההזמנה המעודכן נשלח שוב ללקוח ({email}) · ע״י {actor} (GreenOS)",
                       "customer_note": False}, auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "email": email, "template": tpl}


@app.post("/api/admin/orders/backfill-delivered")
def admin_backfill_delivered(limit: int = 120, dry: int = 1,
                             x_admin_key: Optional[str] = Header(None)):
    """נוטע את דגל ord_delivered בהזמנות שכבר עברו מסירה — עצירת מעגל הסטטוסים
    בהזמנות שנתקעו בו לפני התיקון (30/07/2026).

    ⚠️ **לא משנה שום סטטוס.** כל שינוי סטטוס שולח מייל ללקוח, וההזמנות האלה
    כבר קיבלו "ההזמנה הושלמה" יותר מפעם אחת. הדגל לבדו מונע את הקידום הבא,
    וההזמנה מתייצבת מעצמה. dry=1 (ברירת מחדל) רק מדווח."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders", auth=(k, s), timeout=60,
                params={"per_page": min(int(limit), 100), "orderby": "date", "order": "desc",
                        "_fields": "id,number,status"})
    if not r.ok:
        raise HTTPException(502, "שליפת ההזמנות נכשלה")
    marked, skipped = [], 0
    for o in (r.json() or []):
        oid, onum, st = o.get("id"), o.get("number"), o.get("status") or ""
        if db.sales_state_get(f"ord_delivered:{oid}"):
            skipped += 1
            continue
        # ⛔ לא לסמן לפי 'completed'. אצל Green Mobile NewOrder קובע אותו בהנפקת
        # חשבונית — **לפני** שנשלח משהו. הרצה יבשה סימנה 70 הזמנות, ובהן
        # קודי-דיגיטל שמעולם לא נמסרו פיזית; הדגל היה מונע מהן להתקדם להפצה
        # לעולם, כלומר הופך את התיקון לבאג חדש (30/07/2026).
        # העדות היחידה הקבילה: ההזמנה **הגיעה אי-פעם ל'נמסרה'**.
        ever = (st == "delivered")
        if not ever:
            try:
                nn = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s), timeout=30)
                txt = " ".join((x.get("note") or "") for x in (nn.json() or [])) if nn.ok else ""
                ever = "למצב ההזמנה נמסרה" in txt
            except Exception:  # noqa: BLE001
                pass
        if not ever:
            continue
        if not dry:
            db.sales_state_set(f"ord_delivered:{oid}", "1")
        marked.append({"number": onum, "status": st})
    return {"ok": True, "dry": bool(dry), "marked": len(marked),
            "already": skipped, "orders": marked}

@app.post("/api/admin/orders/{oid}/mark-broadcast")
def admin_order_mark_broadcast(oid: int, x_admin_key: Optional[str] = Header(None)):
    """סימון 'שודר ידנית' — להזמנה שאסי שידר בעצמו מחוץ ל-GreenOS.

    ⚠️ הפער שזה סוגר: הריפוי-העצמי (`_rescan_flagged`) משדר לבד כל הזמנה מדוגלת
    (חסר-מלאי / ללא-מק"ט) שאין לה שורת-תוכנית או דגל שידור. הזמנה ששודרה ידנית
    לא מייצרת אף אחד מהשניים — ולכן ברגע שהחסימה נפתרת (חובר מק"ט / הוחלף פריט)
    היא משודרת שוב אוטומטית, והסניף מקבל בקשה כפולה. כאן מסמנים במפורש 'שודר',
    ומנקים את דגלי החוסר/ללא-מק"ט שכבר לא רלוונטיים.
    """
    _require_admin(x_admin_key)
    import requests as _rq
    import auto_transfer
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    number = str(o.get("number") or oid)
    db.sales_state_set(f"auto_tr_bcast:{number}", "1")
    try:
        auto_transfer._unmark_unmatched(number)
        auto_transfer._unmark_oos(number)
    except Exception as e:  # noqa: BLE001
        logger.warning("mark-broadcast: flag clear failed for %s: %s", number, e)
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": "סומן ב-GreenOS כ'שודר ידנית' — השידור האוטומטי לא ייגע בהזמנה.",
                       "customer_note": False}, auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "order_id": oid, "number": number, "marked": True}


@app.post("/api/admin/orders/{oid}/auto-transfer")
def admin_order_auto_transfer(oid: int, force: int = 0,
                              x_admin_key: Optional[str] = Header(None)):
    """מריץ מחדש את auto_transfer על הזמנה בודדת — לשימוש אחרי הצמדת/תיקון SKU
    למוצר שהיה מנותק. משדר/מסמן לפי מלאי. force=1: מנקה שידור קיים ומשדר מחדש
    (לתיקון שיריון של צבע שגוי). בלי force — לא יוצר כפילות אם כבר שודר."""
    _require_admin(x_admin_key)
    import requests as _rq
    import auto_transfer
    import re as _re3
    base, k, s = _wc_creds()
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    catalog = db.catalog_load()
    if not catalog:
        raise HTTPException(503, "קטלוג לא טעון — נסה שוב בעוד דקה")
    onum = str(o.get("number"))
    existing = [ln for ln in db.plan_list()
                if _re3.search(rf"הזמנת אתר #{onum}(?!\d)", ln.get("created_by") or "")]
    # ⚠️ אידמפוטנטיות: plan_list מחזיר רק שורות *ממתינות*; שורה ששודרה כבר עוזבת אותו,
    # ולכן קריאה חוזרת בלי force הייתה משדרת שוב (באג 48411: קריאת-בדיקה שלי שידרה יחידות
    # נוספות). הדגל העמיד auto_tr_bcast מציין ששודר — לא לשדר שוב אלא עם force מפורש.
    already_bcast = bool(db.sales_state_get(f"auto_tr_bcast:{onum}"))
    if (existing or already_bcast) and not force:
        return {"ok": True, "already": True, "lines": len(existing),
                "note": "כבר שודר — השתמש ב-force=1 לשידור מחדש"}
    cleared = 0
    if force and existing:
        for ln in existing:
            try:
                db.plan_delete(ln.get("id"))
                cleared += 1
            except Exception:  # noqa: BLE001
                pass
        # ⚠️ לנקות גם התראות-משמרת *שנדחו לבוקר* עבור ההזמנה — אחרת הבקשה הישנה
        # (למשל צבע שהוחלף) נשלחת לעובד ליד החדשה ב-09:15 (באג 48411: יעקב קיבל
        # שחור ישן + כחול חדש). התור מזוהה לפי מספר ההזמנה בטקסט ההתראה.
        try:
            stale = [a["id"] for a in db.shift_alerts_pending()
                     if _re3.search(rf"#{onum}(?!\d)", a.get("text") or "")]
            if stale:
                db.shift_alerts_clear(stale)
                logger.info("purged %d deferred shift alerts for order %s", len(stale), onum)
        except Exception as e:  # noqa: BLE001
            logger.warning("purge deferred shift alerts for %s failed: %s", onum, e)
    created = auto_transfer._handle_order(o, catalog)
    # שידור ידני ("שדר מחדש") — מפעיל גם את ההתראות (טלגרם אדמין + צ'אט סניף + **DM
    # אישי למשמרת**), בדיוק כמו המסלול האוטומטי. עד עכשיו זה קרא רק ל-_handle_order
    # ולכן עובד במשמרת (שלמה/גן העיר) לא קיבל DM על שידור יזום (אסי, #47395).
    try:
        auto_transfer._alert_created(o, created)
    except Exception as e:  # noqa: BLE001
        logger.warning("manual rebroadcast alert failed for %s: %s", oid, e)
    db.sales_state_set(f"auto_tr_seen:{o.get('id')}", "rebroadcast")
    return {"ok": True, "created": created, "cleared": cleared,
            "items": [li.get("sku") for li in (o.get("line_items") or [])]}


class OrderStatusIn(BaseModel):
    status: str


@app.post("/api/admin/orders/{oid}/cancel-silent")
def admin_order_cancel_silent(oid: int, reason: str = "",
                              x_admin_key: Optional[str] = Header(None)):
    """מבטל הזמנה **בלי לשלוח ללקוח הודעת ביטול**.

    ⚠️ למה זה קיים (אסי, 1/09/2026): לקוחה ניסתה לשלם שלוש פעמים והצליחה
    בשלישית. כדי למחוק את שתי הכושלות צריך קודם לסמן אותן "בוטל" — וזה
    שולח לה שתי הודעות "הזמנתך בוטלה בשל חוסר במלאי וכרטיסך זוכה". היא
    הייתה חושבת שדווקא ההזמנה המוצלחת בוטלה.

    ⛔ ההשתקה נעשית ע"י סימון מפתח הדדופ **לפני** שינוי הסטטוס — אותו מפתח
    שמונע כפילות מול ה-webhook. כך אין מסלול שליחה שני שיכול לפספס.
    ⛔ הביטול הרגיל (עם הודעה) נשאר כפי שהוא — הוא הנכון לחוסר במלאי אמיתי.
    """
    _require_admin(x_admin_key)
    _need("orders.cancel")
    import requests as _rq
    base, k, s = _wc_creds()
    r0 = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=45)
    if not r0.ok:
        raise HTTPException(404, "ההזמנה לא נמצאה")
    o = r0.json() or {}
    num = str(o.get("number") or oid)
    if o.get("status") == "cancelled":
        return {"ok": True, "already": True, "number": num}
    # 1) משתיקים לפני הכול — גם ה-job וגם ה-webhook קוראים את המפתח הזה
    db.sales_state_set(f"status_sent:{num}:cancelled", "1")
    db.sales_state_set(f"order_last_status:{num}", "cancelled")
    # 2) הערה להזמנה — כדי שיהיה ברור בעוד חודש למה בוטלה בלי הודעה
    note = ("בוטלה ללא הודעה ללקוח" + (f" — {reason.strip()}" if (reason or "").strip()
                                        else " (כפילות/ניסיון תשלום שלא הושלם)"))
    try:
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": note, "customer_note": False}, auth=(k, s), timeout=30)
    except Exception:  # noqa: BLE001
        pass
    r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                json={"status": "cancelled"}, auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(502, "שינוי הסטטוס נכשל")
    logger.info("order %s cancelled silently (%s)", num, reason or "duplicate")
    _mark_manual_status(num, "cancelled")
    return {"ok": True, "number": num, "status": "cancelled", "notified": False}


@app.post("/api/admin/orders/{oid}/status")
def admin_order_status(oid: int, body: OrderStatusIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    # אימות מול רשימת הסטטוסים האמיתית של האתר (כולל מותאמים: shipping-stage,
    # order-ready, delivered, send-cargo...) ולא רשימה קשיחה. ליבה כ-fallback.
    core = {"pending", "processing", "on-hold", "completed", "cancelled", "refunded", "failed"}
    valid = set(_wc_statuses(base, k, s).keys()) | core
    st = (body.status or "").strip()
    st = st[3:] if st.startswith("wc-") else st   # תמיכה גם אם נשלח עם תחילית wc-
    if st in {"cancelled", "refunded"}:
        _need("orders.cancel")
    if st not in valid:
        raise HTTPException(400, f"סטטוס לא מוכר: {st}")
    r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}", json={"status": st},
                auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(502, f"עדכון הסטטוס נכשל ({r.status_code}: {r.text[:150]})")
    o = r.json()
    _mark_manual_status(oid, st)      # אדם קבע — האוטומציה לא תתקן אחריו
    # התראה ללקוח מיידית על שינוי הסטטוס (בהפצה/מוכן לאיסוף/נק' מסירה/ביטול) — לא
    # מסתמכים על ה-webhook/job (הזמנה עלולה ליפול מ-50 האחרונות). force=True + דדופ
    # פר-סטטוס מונע כפילות אם ה-webhook גם יירה.
    try:
        _notify_order_status(o, force=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("immediate status-notify failed for %s: %s", oid, e)
    return {"ok": True, "status": o.get("status")}


@app.get("/api/zap/report")
def zap_report(cat: int = 0):
    """נתוני זאפ לעמוד הדוח. ציבורי-לקריאה בכוונה — הדוח מתארח כקובץ סטטי
    ואין לו מפתח; מוחזרים רק מחירים שממילא גלויים לכל אחד בזאפ."""
    import json as _j
    import zap_scan
    cat = int(cat or zap_scan.DEFAULT_CAT)
    if cat not in zap_scan.ZAP_CATS:
        cat = zap_scan.DEFAULT_CAT
    pkey = zap_scan._prog_key(cat)
    snap = zap_scan.latest(cat)
    prog = db.sales_state_get(pkey) or ""
    # ⚠️ סריקה שמתה (restart/deploy באמצע) משאירה את הדגל דלוק לנצח. פעימת לב
    # ישנה מ-6 דקות = הת'רד כבר לא חי; מנקים ומדווחים, במקום להציג "רצה"
    # ולהשאיר את כפתור הסריקה מושבת (אסי, 27/07/2026).
    stalled = False
    if prog:
        try:
            beat = _j.loads(prog).get("beat")
            if beat and (datetime.now() - datetime.fromisoformat(beat)).total_seconds() > 360:
                db.sales_state_set(pkey, "")
                prog, stalled = "", True
        except Exception:  # noqa: BLE001
            pass
    # סריקה בעיצומה: מציגים את התוצאה החלקית במקום נתון ישן ומטעה
    if prog:
        part = db.sales_state_get(zap_scan._snap_key(cat, "partial"))
        if part:
            try:
                p = _j.loads(part)
                if not snap or len(p.get("rows", [])) > len(snap.get("rows", [])):
                    snap = p
            except Exception:  # noqa: BLE001
                pass
    cats = [{"id": c, "label": v["label"]} for c, v in zap_scan.ZAP_CATS.items()]
    if not snap:
        # ⚠️ בתחום חדש אין עדיין תמונה, אבל הסריקה **כן** רצה — ובלי לצרף את
        # ההתקדמות המסך הציג "אין עדיין סריקה" והכפתור נראה כאילו לא עשה
        # כלום. שלב בניית הרשימה לבדו לוקח דקות (אסי, 28/07/2026).
        empty = {"ok": False, "cat": cat, "cats": cats,
                 "reason": f"אין עדיין סריקה לתחום «{zap_scan.cat_cfg(cat)['label']}» — "
                           "לחץ «סרוק עכשיו»"}
        if prog:
            try:
                empty["progress"] = _j.loads(prog)
                empty["reason"] = "הסריקה הראשונה לתחום רצה — התוצאות יופיעו תוך כדי"
            except Exception:  # noqa: BLE001
                pass
        return empty
    out = {"ok": True, "cat": cat, "cats": cats,
           "date": snap.get("date"), "summary": snap.get("summary"),
           "rows": snap.get("rows", []), "history": zap_scan.history(30, cat),
           "stalled": stalled}
    if prog:
        try:
            out["progress"] = _j.loads(prog)
        except Exception:  # noqa: BLE001
            pass
    return out


class ZapPriceIn(BaseModel):
    sku: str = ""
    price: float
    sync_shadow: bool = True
    pid: Optional[int] = None   # שורות הפיד בלי מק"ט — הזהות היא מזהה המוצר


@app.post("/api/admin/zap/price")
def zap_set_price(body: ZapPriceIn, x_admin_key: Optional[str] = Header(None)):
    """עדכון מחיר האתר מתוך דוח זאפ + סנכרון מוצר הצל. ⚠️ לא נוגע בקופה —
    השינוי נרשם כ'ממתין לקופה' עד סימון ידני (ראה zap_price.py)."""
    _require_admin(x_admin_key)
    import zap_price
    if float(body.price) <= 0:
        raise HTTPException(400, "מחיר חייב להיות חיובי")
    if not (body.sku.strip() or body.pid):
        raise HTTPException(400, "צריך מק״ט או מזהה מוצר")
    return zap_price.set_price(body.sku.strip(), float(body.price), body.sync_shadow, body.pid)


@app.post("/api/admin/zap/sync-shadow")
def zap_sync_shadow(sku: str = "", pid: Optional[int] = None,
                    x_admin_key: Optional[str] = Header(None)):
    """מיישר את מוצרי הצל של זאפ למחיר הנוכחי של הווריאציה, בלי לשנות מחיר."""
    _require_admin(x_admin_key)
    import zap_price
    return zap_price.sync_shadow_only(sku.strip(), pid)


@app.get("/api/admin/zap/shadow-state")
def zap_shadow_state(sku: str = "", pid: Optional[int] = None,
                     x_admin_key: Optional[str] = Header(None)):
    """מחיר הצל מול מחיר האתר — לוודא שמה שזאפ רואה זה מה שההורה מציג."""
    _require_admin(x_admin_key)
    import zap_price
    return zap_price.shadow_state(sku.strip(), pid)


@app.get("/api/admin/zap/selftest")
def zap_selftest(x_admin_key: Optional[str] = Header(None)):
    """רגרסיה של מנוע ההתאמה — גם בדיקת תקינות וגם סמן פריסה.
    ⚠️ פעמיים הרצתי סריקה על קוד ישן כי ניחשתי כמה זמן לוקח deploy ל-Render;
    כאן רואים בוודאות שהגרסה החדשה עלתה, בלי POST ובלי לשנות מצב."""
    _require_admin(x_admin_key)
    import zap_scan
    cases = [
        ("סמארטפון מתקפל Motorola Razr Fold 512GB RAM 16GB מסך 8.1״",
         "טלפון סלולרי Motorola Razr Fold 512GB 16GB RAM מוטורולה", True),
        ("סמארטפון Samsung Galaxy S26 12GB Ram",
         "טלפון סלולרי Samsung Galaxy S26 SM-S942B/DS 256GB 12GB RAM סמסונג", True),
        ("סמארטפון Infinix HOT 60 Pro+ 8GB 256GB",
         "טלפון סלולרי Infinix Hot 60 Pro Plus 256GB 8GB RAM", True),
        ("סמארטפון מהיר, מעוצב ובעל ביצועים עוצמתיים - Samsung Galaxy A17 5G",
         "טלפון סלולרי Samsung Galaxy A17 SM-A175F/DS 128GB 4GB RAM סמסונג", True),
        # אלה חייבים להישאר דחויים — הגארד נגד מיפוי שגוי
        ("סמארטפון Xiaomi Redmi A7 Pro 128GB מסך 6.9″ 120Hz",
         "טלפון סלולרי Apple iPhone 17 256GB אפל", False),
        ("סמארטפון Xiaomi Redmi Note 15 Pro+ 5G 512GB 12GB RAM",
         "טלפון סלולרי Xiaomi Redmi Note 15 Pro 5G 512GB 12GB RAM שיאומי", False),
        ("טלפון סלולרי OPPO Find X9 Ultra 512GB 12GB RAM",
         "טלפון סלולרי OPPO Find X9 Ultra 512GB 16GB RAM אופו", False),
    ]
    acc = [("סמארטפון Xiaomi Redmi A7 Pro 128GB מסך 6.9″ 120Hz וסוללה 6000mAh", False),
           ("סוללה חלופית ל-iPhone 15", True),
           ("כיסוי סיליקון ל-Galaxy S26", True)]
    # ניקוי שאילתה — הצד שנושא את המותג הוא הצד עם הדגם
    qs = [("סמארטפון מתקפל Google Pixel 10 Pro Fold 256GB אפור מונסטון - מציאון",
           "Google Pixel 10 Pro Fold 256GB"),
          ("סמארטפון עם מסך Super AMOLED, מצלמה מתקדמת, סוללה עוצמתית וביצועים חכמים - Samsung Galaxy A07",
           "Samsung Galaxy A07"),
          ("סמארטפון Xiaomi Redmi A7 Pro 128GB מסך 6.9″ 120Hz וסוללה 6000mAh",
           "Xiaomi Redmi A7 Pro 128GB")]
    out, bad = [], 0
    for nm, want_q in qs:
        got_q = zap_scan._clean_query(nm)
        if got_q != want_q:
            bad += 1
        out.append({"query": "clean: " + got_q, "want": want_q, "got": got_q,
                    "ok": got_q == want_q})
    for nm, want_acc in acc:
        got = zap_scan._is_accessory(nm)
        if got != want_acc:
            bad += 1
        out.append({"query": "accessory? " + nm[:40], "want": want_acc,
                    "got": got, "ok": got == want_acc})
    for ours, zap, want in cases:
        q = zap_scan._clean_query(ours)
        got = zap_scan._match_ok(q, zap)
        if got != want:
            bad += 1
        out.append({"query": q, "want": want, "got": got, "ok": got == want})
    # ⚠️ "12GB+256GB+Gaming Kit" — לקיחת ההתאמה הראשונה קראה 12GB, ולכן שני
    # נפחים שונים נראו זהים והמוצר סווג בטעות כנפח-יחיד.
    import zap_price as _zp
    for opt, want_cap in (("12GB+256GB+Gaming Kit", "00256gb"),
                          ("12GB+512GB+Gaming Kit", "00512gb"),
                          ("1TB", "01024gb")):
        got_cap = _zp._cap_from_attrs([{"name": "נפח", "option": opt}])
        if got_cap != want_cap:
            bad += 1
        out.append({"query": f"cap({opt})", "want": want_cap, "got": got_cap,
                    "ok": got_cap == want_cap})
    # ⚠️ דפי שירות נושאים את שם הדגם המלא ולכן מקבלים ציון חפיפה גבוה —
    # "החלפת סוללה Apple iPhone 16 Plus" נבחר כדגם ההשוואה של האייפון.
    for t, want_ok in [("החלפת סוללה Apple iPhone 16 Plus אפל", False),
                       ("מכונת כביסה Samsung WW7ST4043CE", False),
                       ("טלפון סלולרי Apple iPhone 17 Pro Max 256GB אפל", True)]:
        got = zap_scan._is_phone_page(t)
        if got != want_ok:
            bad += 1
        out.append({"query": "phone-page: " + t[:34], "want": want_ok,
                    "got": got, "ok": got == want_ok})
    # ⚠️ בין מועמדים שכולם עוברים — בוחרים את הטוב ביותר. "Dream Edition"
    # ו-"GT 8 Pro" הרגיל שניהם עוברים, והמוצר שלנו הושווה לדף הלא נכון.
    ed = [("Realme GT 8 Pro 5G Aston Martin Dream Edition 512GB 16GB RAM",
           "טלפון סלולרי Realme GT 8 Pro Dream Edition 512GB 16GB RAM",
           "טלפון סלולרי Realme GT 8 Pro 512GB 16GB RAM")]
    for ours, better, worse in ed:
        got = zap_scan._score(ours, better) > zap_scan._score(ours, worse)
        if not got:
            bad += 1
        out.append({"query": "best-match: Dream Edition", "want": True,
                    "got": got, "ok": got})
    # ⚠️ create_shadow קיבל `name` בגוף אך לא בחתימה — NameError בכל לחיצה על
    # "צור מוצר צל", והממשק הציג "שגיאת רשת" (אסי, 28/07/2026). בדיקת חתימה
    # תופסת בדיוק את הפער הזה בין מי שקורא למי שמקבל.
    import inspect as _insp
    for _fn, _need in (("create_shadow", {"sku", "pid", "name", "cap"}),
                       ("sync_shadow_only", {"sku", "pid"}),
                       ("shadow_state", {"sku", "pid"}),
                       ("set_price", {"sku", "price", "pid"}),
                       ("zap_visibility", {"product_id", "hidden", "sku"}),
                       ("rename", {"pid", "name"}),
                       ("act_log", {"pid", "kind", "detail", "at"})):
        _sig = set(_insp.signature(getattr(_zp, _fn)).parameters)
        _ok_sig = _need <= _sig
        if not _ok_sig:
            bad += 1
        out.append({"query": f"sig {_fn}", "want": sorted(_need),
                    "got": sorted(_sig), "ok": _ok_sig})
    # ⚠️ מק"ט ריק אסור שיחזיר מוצר: WooCommerce מתעלם מ-?sku= ריק ומחזיר את כל
    # הקטלוג, ו"הסתר מזאפ" הסתיר את המוצר הראשון ברשימה (27/07/2026).
    for bad_sku in ("", "   "):
        got = _zp.find_by_sku(bad_sku)
        if got is not None:
            bad += 1
        out.append({"query": f"find_by_sku({bad_sku!r}) → None", "want": None,
                    "got": got, "ok": got is None})
    # ── תחום האוזניות (1963) ─────────────────────────────────────────
    # ⚠️ מנוע ההתאמה נבנה לטלפונים: "אוזניות" הייתה מילה **פוסלת**, ו-
    # _model_tokens לא תופס 770NC/1000XM5 ולכן אישר Tune 770NC מול 670NC
    # (אסי, 28/07/2026). המקרים האלה שומרים על שני התחומים בבת אחת.
    aud = [("אוזניות JBL Tune 770NC", "אוזניות JBL Tune 770NC Bluetooth", True),
           ("אוזניות JBL Tune 770NC", "אוזניות JBL Tune 670NC", False),
           ("אוזניות Sony WH-1000XM5", "אוזניות Sony WH-1000XM6", False),
           ("אוזניות Bose QuietComfort Ultra", "אוזניות Bose QuietComfort 45", False),
           ("אוזניות Apple AirPods Pro 3", "אוזניות Apple AirPods Pro 2", False),
           ("אוזניות JBL Tune 770NC", "כיסוי לאוזניות JBL Tune 770NC", False),
           ("אוזניות JBL Tune 770NC", "טלפון סלולרי Xiaomi 17 512GB", False)]
    for ours, zt, want_ok in aud:
        got = zap_scan._match_ok(zap_scan._clean_query(ours), zt, 1963)
        if got != want_ok:
            bad += 1
        out.append({"query": f"audio: {ours[:22]} | {zt[:26]}", "want": want_ok,
                    "got": got, "ok": got == want_ok})
    # "אוזניות" פוסלת בתחום המכשירים ומחייבת בתחום האוזניות — אותה מילה,
    # שתי משמעויות. הרגרסיה הזאת היא כל ההבדל בין תשתית לטלאי.
    for nm, c, want_ok in (("אוזניות JBL Tune 770NC", 1934, True),
                           ("אוזניות JBL Tune 770NC", 1963, False),
                           ("כיסוי לאוזניות Sony", 1963, True)):
        got = zap_scan._is_accessory(nm, c)
        if got != want_ok:
            bad += 1
        out.append({"query": f"acc[{c}]: {nm[:26]}", "want": want_ok,
                    "got": got, "ok": got == want_ok})
    # מפתחות התמונה — תחום המכשירים **חייב** להישאר על המפתח ההיסטורי,
    # אחרת הסריקה של היום נעלמת מהמסך במעבר לרב-תחומיות.
    for c, sfx, want_key in ((1934, "latest", "zap_snap:latest"),
                             (1963, "latest", "zap_snap:1963:latest")):
        got = zap_scan._snap_key(c, sfx)
        if got != want_key:
            bad += 1
        out.append({"query": f"snapkey({c})", "want": want_key, "got": got,
                    "ok": got == want_key})
    # ⚠️ זאפ שותל מק"ט יצרן בכותרת ("CA-9011377-EU", "SM-R420"), והפער
    # דיווח "חסר ca, eu, sm" — עצה חסרת טעם שהטביעה את הפערים האמיתיים
    # (אסי, 28/07/2026). מה שנשאר הוא מה שבאמת מזהה דגם, כמו מותג חסר.
    for ours, zt, c, want_gap in (
            # ⚠️ עודכן 28/07/2026: קודם ציפינו כאן ל-[] כי מק"טי יצרן סוננו
            # כרעש. באוזניות המק"ט הוא **המזהה** שזאפ משייך לפיו, ולכן הוא
            # מדווח — אבל כיחידה שלמה ("CA-9011377-EU") ולא כרסיסים ca/eu.
            ("אוזניות גיימינג - Corsair HS35 V2 Multiplatform",
             "אוזניות חוטיות Corsair HS35 v2 Multiplatform CA-9011377-EU קורסייר", 1963,
             ["מק״ט CA-9011377-EU"]),
            ("אוזניות - Samsung Galaxy Buds3 FE",
             "אוזניות Samsung Galaxy Buds3 FE SM-R420 True Wireless סמסונג", 1963,
             ["מק״ט SM-R420"]),
            ("אוזניות Open Ear Soundcore V40i IP55",
             "אוזניות אלחוטיות Anker Soundcore V40i Open Ear", 1963, ["anker"]),
            ("Xiaomi Redmi Note 15 256GB",
             "טלפון סלולרי Xiaomi Redmi Note 15 4G 256GB 8GB RAM", 1934, ["4g", "8GB RAM"]),
            ("Samsung Galaxy S26 Ultra 512GB",
             "טלפון סלולרי Samsung Galaxy S26 Ultra 5G 512GB 12GB RAM", 1934,
             ["5g", "12GB RAM"])):
        got_gap = zap_scan._title_gap(ours, zt, c)
        _ok_gap = got_gap == want_gap
        if not _ok_gap:
            bad += 1
        out.append({"query": f"gap[{c}]: {ours[:26]}", "want": want_gap,
                    "got": got_gap, "ok": _ok_gap})
    # ⚠️ מפת מלאי הקופה נשלפה בעבר מקטגוריה 3 בלבד (טלפונים), ובתחום
    # האוזניות כל 161 השורות הראו 0 יחידות — נראה כאילו אנחנו משדרים לזאפ
    # מוצרים שאזלו (אסי, 28/07/2026). בקופה חמש קטגוריות אודיו.
    _src = _insp.getsource(zap_scan._pos_stock)
    _ok_pos = "category=" not in _src
    if not _ok_pos:
        bad += 1
    out.append({"query": "pos_stock ללא סינון קטגוריה", "want": True,
                "got": _ok_pos, "ok": _ok_pos})
    # ⚠️ הסתרה המונית נוגעת ב-150 מוצרים בבת אחת; חתימה שגויה כאן היא
    # 150 טעויות, לא אחת (אסי, 28/07/2026 — איפוס תחום האוזניות).
    _sigb = set(_insp.signature(_zp.zap_visibility_bulk).parameters)
    _ok_b = {"pids", "hidden"} <= _sigb
    if not _ok_b:
        bad += 1
    out.append({"query": "sig zap_visibility_bulk", "want": ["hidden", "pids"],
                "got": sorted(_sigb), "ok": _ok_b})
    # ⛔ רשימה ריקה אסור שתסתיר כלום — batch ריק מול WooCommerce הוא בדיוק
    # סוג התקלה ששותקת ומגלים אותה בפיד יומיים אחרי.
    _e = _zp.zap_visibility_bulk([], True)
    _ok_e = not _e.get("ok") and not _e.get("changed")
    if not _ok_e:
        bad += 1
    out.append({"query": "bulk([]) לא משנה כלום", "want": True, "got": _ok_e, "ok": _ok_e})
    # ⚠️ סמסונג כותבת "Galaxy Buds 3 Pro" באתר ו-"Galaxy Buds3 Pro" בזאפ.
    # שלושת הדגמים הנמכרים ביותר באוזניות סומנו "אין דגם בזאפ" בגלל רווח
    # אחד, ומולם — Buds4 Pro הותאם ל-Buds4 הרגיל, כי אסימוני הספרות זהים
    # והמהדורה לא נבדקה (אסי, 28/07/2026).
    for ours, zt, want_ok in (
            ("אוזניות Samsung Galaxy Buds 3 Pro",
             "אוזניות Samsung Galaxy Buds3 Pro SM-R630 True Wireless סמסונג", True),
            ("אוזניות Samsung Galaxy Buds 3 Pro",
             "אוזניות Samsung Galaxy Buds3 SM-R530 Bluetooth סמסונג", False),
            ("אוזניות Samsung Galaxy Buds 3",
             "אוזניות Samsung Galaxy Buds3 SM-R530 Bluetooth סמסונג", True),
            ("אוזניות Samsung Galaxy Buds 3",
             "אוזניות Samsung Galaxy Buds3 FE SM-R420 True Wireless סמסונג", False),
            ("אוזניות Samsung Galaxy Buds 4 Pro TWS",
             "אוזניות Samsung Galaxy Buds4 Pro SM-R640 True Wireless", True),
            ("אוזניות Samsung Galaxy Buds 4 Pro TWS",
             "אוזניות אלחוטיות Samsung Galaxy Buds4 SM-R540 סמסונג", False)):
        got = zap_scan._match_ok(zap_scan._audio_query(ours), zt, 1963)
        if got != want_ok:
            bad += 1
        out.append({"query": f"buds: {ours[:24]} | {zt[:30]}", "want": want_ok,
                    "got": got, "ok": got == want_ok})
    # החיפוש עצמו זקוק לצורה המודבקת: "Buds 3" מחזיר בזאפ טלפונים בלבד.
    _g = zap_scan._audio_glue("Samsung Galaxy Buds 3 Pro")
    _ok_g = _g == "Samsung Galaxy Buds3 Pro"
    if not _ok_g:
        bad += 1
    out.append({"query": "audio_glue", "want": "Samsung Galaxy Buds3 Pro",
                "got": _g, "ok": _ok_g})
    # ⚠️ סיומת-גרסה באות בודדת: "FreeClip 2 S" מול "FreeClip 2". האות
    # נופלת מהטוקניזציה, ולכן הדגם ה**שגוי** קיבל ציון גבוה מהנכון —
    # היינו היחידים על 1268460 והכלי הצביע על 1268459 (אסי, 28/07/2026).
    # אלה שני מוצרים אמיתיים; ה-2S מגיע לחנות, וצריך לתפוס את הדף שלו.
    for ours, zt, want_ok in (
            ("HUAWEI FreeClip 2 - אוזניות Open Ear",
             "אוזניות Huawei FreeClip 2 Bluetooth וואווי", True),
            ("HUAWEI FreeClip 2 - אוזניות Open Ear",
             "אוזניות אלחוטיות Huawei FreeClip 2 S וואווי", False),
            ("HUAWEI FreeClip 2S - אוזניות Open Ear",
             "אוזניות אלחוטיות Huawei FreeClip 2 S וואווי", True),
            ("HUAWEI FreeClip 2S - אוזניות Open Ear",
             "אוזניות Huawei FreeClip 2 Bluetooth וואווי", False),
            ("אוזניות אלחוטיות Samsung Galaxy Buds Core SM-R410",
             "אוזניות אלחוטיות Samsung Galaxy Buds Core SM-R410 סמסונג", True)):
        got = zap_scan._match_ok(zap_scan._audio_query(ours), zt, 1963)
        if got != want_ok:
            bad += 1
        out.append({"query": f"suffix: {ours[:22]} | {zt[:30]}", "want": want_ok,
                    "got": got, "ok": got == want_ok})
    # ⚠️ המלאי בשורה מסכם את **כל הצבעים** של אותה תצורה (דף השוואה אחד
    # מכסה את כולם), אבל השורה מציגה מק"ט אחד — ואסי שאל בצדק אם ה-17 של
    # JBL Wave Beam 2 הוא כל הצבעים או רק אותו פריט: 4 שחור + 8 לבן +
    # 5 ירוק (28/07/2026). הפירוט חייב להגיע מהשרת, אחרת אין מה לפרק.
    # ⛔ בדיקה על **הפלט**, לא על קוד המקור. הגרסה הראשונה בדקה שהמחרוזת
    # "sku_stock" מופיעה ב-build_targets — והיא עברה, בזמן ש-analyse (שבונה
    # מילון עם רשימת שדות מפורשת) מחק את השדה שלב אחר כך והפאנל נשאר ריק.
    # כל שדה חדש חייב להיבדק דרך הצינור המלא (אסי, 28/07/2026).
    _demo = {"sku": "A", "name": "x", "brand": "b", "stock": 3, "product_id": 1,
             "sku_stock": [{"sku": "A", "stock": 2, "label": "שחור"},
                           {"sku": "B", "stock": 1, "label": "לבן"}]}
    _out_row = zap_scan.analyse(_demo, 1963)
    _got_sk = _out_row.get("sku_stock") or []
    _ok_sk = len(_got_sk) == 2 and _got_sk[0].get("label") == "שחור"
    if not _ok_sk:
        bad += 1
    out.append({"query": "sku_stock שורד את analyse", "want": 2,
                "got": len(_got_sk), "ok": _ok_sk})
    # ⚠️ כותרת ייעודית לזאפ — הדרך לתקן שיוך בלי לגעת בשם שהלקוח רואה.
    _sigt = set(_insp.signature(_zp.zap_title).parameters)
    _ok_t = {"pid", "name"} <= _sigt
    if not _ok_t:
        bad += 1
    out.append({"query": "sig zap_title", "want": ["name", "pid"],
                "got": sorted(_sigt), "ok": _ok_t})
    # ⚠️ מק"ט יצרן הוא רעש בכותרות טלפונים, אבל **המזהה** באוזניות סמסונג
    # ואפל: הפיד שולח "Galaxy Buds 3 Pro" וזאפ מכיר "Buds3 Pro SM-R630",
    # ופער הכותרת דיווח "אין פער" כי סיננו את המק"ט (אסי, 28/07/2026).
    for ours, zt, c, want_has in (
            ("אוזניות Samsung Galaxy Buds 3 Pro עם סינון רעשים",
             "אוזניות Samsung Galaxy Buds3 Pro SM-R630 True Wireless סמסונג", 1963, True),
            ("אוזניות Samsung Galaxy Buds3 Pro SM-R630",
             "אוזניות Samsung Galaxy Buds3 Pro SM-R630 True Wireless סמסונג", 1963, False),
            # ⛔ ובטלפונים — הפוך: המק"ט רעש, ואין לדחוף אותו לכותרת שהלקוח רואה
            ("Samsung Galaxy A57 5G 256GB 8GB RAM",
             "טלפון סלולרי Samsung Galaxy A57 SM-A576B/DS 256GB 8GB RAM סמסונג", 1934, False),
            # "Buds3" אינו מק"ט; אם ייחשב כזה הוא "יימצא" אצלנו ויכסה על SM-R630
            ("אוזניות אלחוטיות Samsung Galaxy Buds 3",
             "אוזניות Samsung Galaxy Buds3 SM-R530 Bluetooth סמסונג", 1963, True)):
        _gap = zap_scan._title_gap(ours, zt, c)
        _has = bool(_gap)
        if _has != want_has:
            bad += 1
        out.append({"query": f"partno-gap: {ours[:30]}", "want": want_has,
                    "got": _gap, "ok": _has == want_has})
    # ⚠️ שני דיווחי-הצלחה שלא תאמו את המציאות (אסי, 30/07/2026): send_reply
    # החזיר sent:true בלי message_id, ו-pay/status החזיר paid:false על תשלום
    # שנקלט. שניהם נבדקים כאן דרך **הפלט**, לא דרך קוד המקור.
    import inspect as _in2
    import wa as _wamod
    _ok_wamid = "message_id" in _in2.getsource(_wamod.send_reply)
    if not _ok_wamid:
        bad += 1
    out.append({"query": "send_reply מחזיר message_id", "want": True,
                "got": _ok_wamid, "ok": _ok_wamid})
    _ok_get = hasattr(db, "pay_link_get")
    if not _ok_get:
        bad += 1
    out.append({"query": "db.pay_link_get קיים", "want": True, "got": _ok_get, "ok": _ok_get})
    _ok_fb = "_pp_tx_by_amount" in _in2.getsource(pay_standalone_status)
    if not _ok_fb:
        bad += 1
    out.append({"query": "pay/status נופל לדוח PayPlus", "want": True,
                "got": _ok_fb, "ok": _ok_fb})
    # ⚠️ מעגל הסטטוסים: "הושלם" אחרי מסירה חייב להיות סופי, ושינוי ידני גובר.
    _src_adv = _in2.getsource(_advance_to_shipping)
    for _needle, _lbl in (("ord_delivered:", "הושלם-אחרי-מסירה סופי"),
                          ("_manual_recent", "שינוי ידני גובר")):
        _ok_l = _needle in _src_adv
        if not _ok_l:
            bad += 1
        out.append({"query": f"advance: {_lbl}", "want": True, "got": _ok_l, "ok": _ok_l})
    # ⚠️ N+1 במסך ההזמנות: `handled` נשלף לכל הזמנה בנפרד = 25 שאילתות
    # בכל טעינה. הבדיקה על **הפלט** — שאילתת אצווה מחזירה בדיוק את מה
    # שהשליפות הבודדות החזירו (אסי, 05/08/2026).
    _k1, _k2 = "zap_selftest_probe_a", "zap_selftest_probe_b"
    db.sales_state_set(_k1, "1")
    _many = db.sales_state_get_many([_k1, _k2, ""])
    _ok_many = (_many.get(_k1) == "1" and _k2 not in _many and len(_many) == 1
                and db.sales_state_get_many([]) == {})
    if not _ok_many:
        bad += 1
    out.append({"query": "sales_state_get_many זהה לשליפה בודדת", "want": True,
                "got": _ok_many, "ok": _ok_many})
    # ⚠️ עודכן 10/08/2026: גוף השליפה עבר ל-_orders_payload כשנוסף המטמון.
    # הבדיקה עקבה אחרי הפונקציה הישנה והתריעה שווא — הצבעה ליעד הנכון.
    _src_ol = _in2.getsource(_orders_payload)
    _ok_n1 = "sales_state_get_many" in _src_ol and "db.sales_state_get(f\"auto_tr_seen" not in _src_ol
    if not _ok_n1:
        bad += 1
    out.append({"query": "מסך ההזמנות בלי N+1", "want": True, "got": _ok_n1, "ok": _ok_n1})
    # ⚠️ מטמון מסך ההזמנות — כל השינוי בצד שלנו, בלי לגעת באתר. הבדיקה על
    # **הפלט**: מפתח זהה מחזיר את אותו אובייקט, ו-TTL תואם לקצב המסך.
    _ok_k = (_ord_key(1, "", "", "", "", 0) == _ord_key(1, "", "", "", "", 0)
             and _ord_key(1, "a", "", "", "", 0) != _ord_key(1, "b", "", "", "", 0))
    if not _ok_k:
        bad += 1
    out.append({"query": "מפתח מטמון ההזמנות יציב וייחודי", "want": True,
                "got": _ok_k, "ok": _ok_k})
    _probe = {"orders": [{"number": "X"}], "page": 1}
    _ord_cache_put("selftest", _probe)
    _got, _age = _ord_cache_get("selftest")
    _ok_c = (_got == _probe and isinstance(_age, int) and _age <= 2)
    if not _ok_c:
        bad += 1
    out.append({"query": "מטמון מחזיר את אותו נתון + גיל", "want": True,
                "got": _ok_c, "ok": _ok_c})
    _ORD_CACHE.pop("selftest", None)
    # ⛔ תקרת מפתחות — שלא ינפח זיכרון על חיפושים חד-פעמיים
    _ok_cap = _ORD_MAX <= 50 and _ORD_TTL <= 60
    if not _ok_cap:
        bad += 1
    out.append({"query": "גבולות המטמון שפויים", "want": True, "got": _ok_cap, "ok": _ok_cap})
    # ⚠️ חסימת Xbox בסניפים (אסי, 10/08/2026 — סטלר העלו מחיר). הבדיקה
    # מוודאת שהחסימה חלה על סניפים ו**לא** על מסלול ההזמנות באתר.
    _prev_blk = db.sales_state_get("stellr_block_brands")
    db.sales_state_set("stellr_block_brands", "xbox")
    _ok_blk = "xbox" in _stellr_blocked_brands() and "sony" not in _stellr_blocked_brands()
    _hid = _stellr_denoms()
    _ok_hid = "xbox" not in _hid and "sony" in _hid
    _ok_brand = (_stellr_brand_of("885370847031") == "xbox"
                 and _stellr_brand_of("729011854470") == "sony")
    _raised = False
    try:
        _stellr_branch_guard("xbox", False)
    except HTTPException:
        _raised = True
    _ok_pass = True
    try:
        _stellr_branch_guard("sony", False)      # סוני חייב לעבור
        _stellr_branch_guard("xbox", True)       # מנהל עוקף
    except HTTPException:
        _ok_pass = False
    # ⛔ מסלול ההזמנות לא נוגע בשומר בכלל
    _ok_orders = "_stellr_branch_guard" not in _in2.getsource(_stellr_issue_order)
    db.sales_state_set("stellr_block_brands", _prev_blk if _prev_blk is not None else "")
    for _lbl, _v in (("דגל החסימה נקרא", _ok_blk), ("המותג נסתר מהסניף", _ok_hid),
                     ("זיהוי מותג לפי EAN", _ok_brand), ("חסום נדחה", _raised),
                     ("סוני/מנהל עוברים", _ok_pass), ("הזמנות אתר לא מושפעות", _ok_orders)):
        if not _v:
            bad += 1
        out.append({"query": f"stellr: {_lbl}", "want": True, "got": _v, "ok": _v})
    # ⚠️ הגרסה שרצה בשרת בפועל. בלי זה ניחשתי ארבע פעמים כמה זמן לוקח deploy
    # ל-Render, הרצתי סריקות ואימותים על קוד ישן, והסקתי מסקנות שגויות.
    sha = (os.getenv("RENDER_GIT_COMMIT") or "")[:7]
    return {"ok": bad == 0, "commit": sha, "passed": len(out) - bad, "total": len(out),
            "has_feed_skus": hasattr(zap_scan, "_feed_skus"), "cases": out}


class ZapRenameIn(BaseModel):
    pid: int
    name: str
    # ברירת המחדל: לשנות רק את מה שנשלח לזאפ. שם המוצר באתר גלוי ללקוחות
    # ואינו קשור לשיוך — מוצר צל קיים כולו בשביל הפיד.
    feed_only: bool = True


@app.post("/api/admin/zap/rename")
def zap_rename(body: ZapRenameIn, x_admin_key: Optional[str] = Header(None)):
    """יישור הכותרת לכותרת דגם ההשוואה — הפעולה שסוגרת פער כותרת.
    ⚠️ כברירת מחדל משנה **רק את הכותרת שנשלחת בפיד** ולא את שם המוצר באתר."""
    _require_admin(x_admin_key)
    import zap_price
    return zap_price.rename(body.pid, body.name, feed_only=body.feed_only)


@app.get("/api/admin/zap/plan")
def zap_plan(pid: int, cat: int = 0, x_admin_key: Optional[str] = Header(None)):
    """מה בדיוק צריך כדי שהמוצר יופיע בוודאות בדף ההשוואה — לכל נפח בנפרד.
    ⚠️ שינוי אצלנו מתגלגל לזאפ תוך 6-24 שעות, ולכן ניחוש עולה יום. כאן
    בודקים מראש מול דפי הדגם עצמם ומחזירים את הכותרת המדויקת הדרושה."""
    _require_admin(x_admin_key)
    import zap_scan
    return zap_scan.plan(pid, cat or None)


@app.get("/api/admin/zap/shadows")
def zap_shadows(x_admin_key: Optional[str] = Header(None)):
    """כל מוצרי הצל בשליפה אחת, ממופים לפי מזהה מוצר-האב — כדי שעמודת
    "מחיר צל" תיפתר לכל הטבלה בבת אחת ולא בקליק איטי לכל שורה."""
    _require_admin(x_admin_key)
    import zap_price
    m = zap_price.shadow_map()
    return {"ok": True, "parents": len(m),
            "shadows": sum(len(v) for v in m.values()), "map": m}


@app.post("/api/admin/zap/create-shadow")
def zap_create_shadow(sku: str = "", pid: Optional[int] = None, name: str = "",
                      cap: str = "", x_admin_key: Optional[str] = Header(None)):
    """יצירת מוצר צל לזאפ לווריאציה (חמשת השלבים המתועדים).
    `name` — כותרת דגם ההשוואה מהמרשם; זו הדרך היחידה להבטיח שיוך."""
    _require_admin(x_admin_key)
    import zap_price
    return zap_price.create_shadow(sku.strip(), pid, name.strip(), cap.strip())


@app.post("/api/admin/zap/visibility")
def zap_visibility_set(product_id: int = 0, pid: int = 0, hidden: int = 1, sku: str = "",
                       x_admin_key: Optional[str] = Header(None)):
    """הצג/הסתר מוצר בפיד זאפ — אותו צ׳קבוקס שבעריכת המוצר.
    ⚠️ הממשק שולח `pid` (כמו שאר פעולות הזאפ) והפרמטר כאן נקרא product_id,
    ולכן המזהה נבלע בשקט ונשארנו עם מק״ט ריק. שני השמות מתקבלים."""
    _require_admin(x_admin_key)
    import zap_price
    target = product_id or pid
    if not target and not sku.strip():
        raise HTTPException(400, "צריך מק״ט או מזהה מוצר")
    return zap_price.zap_visibility(target, bool(hidden), sku)



class ZapBulkVisIn(BaseModel):
    pids: list[int] = []
    hidden: bool = True
    cat: int = 0
    keep: list[int] = []     # "הסתר את כל התחום חוץ מאלה"


@app.post("/api/admin/zap/visibility-bulk")
def zap_visibility_bulk(body: ZapBulkVisIn, x_admin_key: Optional[str] = Header(None)):
    """הסתרה/חשיפה המונית. או רשימת pids מפורשת, או cat+keep = "כל התחום
    חוץ מאלה" — האיפוס שאסי ביקש לאוזניות (28/07/2026). ⚠️ המקור הוא
    **תמונת הסריקה** של אותו תחום, כדי שלא נסתיר מוצר שהכלי לא מכיר."""
    _require_admin(x_admin_key)
    import zap_price
    import zap_scan
    pids = [int(p) for p in (body.pids or [])]
    if not pids and body.cat:
        # ⚠️ המקור הוא **הקטלוג**, לא שורות הסריקה: שורה = דגם בזאפ, וכמה
        # מוצרים שחולקים דגם מתמזגים לשורה אחת שנושאת מזהה אחד בלבד.
        # בנייה משורות הסריקה השאירה 7 מוצרים גלויים באיפוס האוזניות
        # (אסי, 28/07/2026) — הפיד הראה 16 במקום 10.
        keep = {int(k) for k in (body.keep or [])}
        cat_pids = {int(p["id"]) for p in (zap_scan._catalog(body.cat) or [])
                    if str(p.get("id", "")).isdigit()}
        try:                       # גם מה שבפיד ואינו בקטלוג (מוצרי צל)
            cat_pids |= {int(f["num"]) for f in (zap_price.feed(body.cat) or [])
                         if str(f.get("num", "")).isdigit()}
        except Exception as e:  # noqa: BLE001
            logger.warning("zap bulk: feed failed: %s", e)
        pids = sorted(cat_pids - keep)
        if not pids:
            return {"ok": False, "error": "לא נמצאו מוצרים בקטגוריה"}
    return zap_price.zap_visibility_bulk(pids, body.hidden)


class ZapTitleIn(BaseModel):
    pid: int
    name: str = ""


@app.post("/api/admin/zap/zap-title")
def zap_set_zap_title(body: ZapTitleIn, x_admin_key: Optional[str] = Header(None)):
    """כותרת ייעודית לזאפ בלי לשנות את שם המוצר בחנות."""
    _require_admin(x_admin_key)
    import zap_price
    return zap_price.zap_title(body.pid, body.name)

@app.get("/api/admin/zap/feed")
def zap_feed(cat: int = 1934, x_admin_key: Optional[str] = Header(None)):
    """הפיד החי שנשלח לזאפ — מקור-האמת למה שזאפ בכלל רואה."""
    _require_admin(x_admin_key)
    import zap_price
    rows = zap_price.feed(cat)
    return {"ok": bool(rows), "count": len(rows), "rows": rows,
            **({} if rows else {"reason": "אין ZAP_FEED_KEY או שהפיד לא נגיש"})}


@app.get("/api/zap/acts")
def zap_acts():
    """פעולות שבוצעו אצלנו וממתינות לסריקה הבאה של זאפ (6-24 שעות).
    קריאה ציבורית כמו הדוח — הקונסולה מציגה אותן כחיווי בשורה."""
    import zap_price
    return {"ok": True, "acts": zap_price.acts()}


@app.post("/api/admin/zap/act-log")
def zap_act_log(pid: int, kind: str = "title", detail: str = "", at: str = "",
                x_admin_key: Optional[str] = Header(None)):
    """רישום פעולה שבוצעה **ידנית** (למשל שינוי כותרת ישירות בוורדפרס), כדי
    שהחיווי "ממתין לשיוך זאפ" יופיע גם עליה. `at` בפורמט ISO; ריק = עכשיו."""
    _require_admin(x_admin_key)
    import zap_price
    zap_price.act_log(pid, kind, detail, at)
    return {"ok": True, "pid": pid, "kind": kind, "at": at or "now"}


@app.post("/api/admin/zap/act-clear")
def zap_act_clear(pid: int, x_admin_key: Optional[str] = Header(None)):
    """הסרת החיווי — כשכבר אין טעם לחכות או שהשיוך הושלם."""
    _require_admin(x_admin_key)
    import zap_price
    zap_price.act_clear(pid)
    return {"ok": True, "pid": pid}


@app.get("/api/zap/pending")
def zap_pending_list():
    """שינויי מחיר שנעשו מהדוח וטרם עודכנו בקופה. ציבורי-לקריאה כמו הדוח."""
    import zap_price
    return {"ok": True, "rows": zap_price.pending()}


@app.post("/api/admin/zap/pending-done")
def zap_pending_done(sku: str = "", key: str = "",
                     x_admin_key: Optional[str] = Header(None)):
    """סימון ששינוי המחיר עודכן גם בקופה — מסיר את החיווי.
    `key` = מזהה הרשומה (מזהה הווריאציה); `sku` נתמך לאחור."""
    _require_admin(x_admin_key)
    import zap_price
    k = (key or sku).strip()
    if not k:
        raise HTTPException(400, "חסר מזהה רשומה")
    zap_price.clear_pending(k)
    return {"ok": True, "key": k}


@app.post("/api/admin/zap/scan-now")
def zap_scan_now(limit: int = 0, reset: int = 0, force: int = 0, cat: int = 0,
                 reset_failed: int = 0,
                 x_admin_key: Optional[str] = Header(None)):
    """מפעיל סריקה. ⚠️ סריקה מלאה (~250 דגמים) נמשכת 6-8 דקות — הרבה מעבר
    לתקרת הזמן של הפרוקסי של Render (502). לכן היא נזרקת ל-scheduler ומחזירים
    מיד; המעקב דרך GET /api/zap/report. limit>0 קטן רץ סינכרוני לבדיקה."""
    _require_admin(x_admin_key)
    import zap_scan
    cat = int(cat or zap_scan.DEFAULT_CAT)
    if cat not in zap_scan.ZAP_CATS:
        return {"ok": False, "error": f"תחום לא מוכר: {cat}"}
    # ⚠️ שתי סריקות במקביל כותבות לאותו מפתח התקדמות, והמונה קופץ אחורה
    # (17 → 11). הן גם מכפילות את העומס על זאפ ומסכנות חסימה (אסי,
    # 27/07/2026). פעימת לב טרייה = סריקה חיה; force=1 עוקף במודע.
    if not force:
        try:
            cur = db.sales_state_get(zap_scan._prog_key(cat)) or ""
            if cur:
                import json as _jj
                d0 = _jj.loads(cur)
                beat = d0.get("beat")
                fresh = (not beat or (datetime.now()
                         - datetime.fromisoformat(beat)).total_seconds() < 360)
                if fresh:
                    return {"ok": False, "running": True,
                            "progress": d0,
                            "error": f"סריקה כבר רצה ({d0.get('done')}/{d0.get('total')}) — "
                                     "המתן לסיומה"}
        except Exception:  # noqa: BLE001
            pass
    if reset:
        n = zap_scan.reset_mapping()
        logger.info("zap: mapping cache reset (%d keys)", n)
    elif reset_failed:
        # אחרי שיפור בשאילתת החיפוש: רק מי שנכשל ('0') מקבל הזדמנות שנייה.
        n = zap_scan.reset_mapping(only_failed=True)
        logger.info("zap: failed-mapping cache reset (%d keys)", n)
    if limit and limit <= 25:
        return zap_scan.run(cat, limit=limit).get("summary")
    # ⚠️ לא דרך ה-scheduler: הוא מוגדר לשעון ישראל ו-datetime.now() על Render הוא
    # UTC — כלומר run_date נופל 3 שעות אחורה, נחשב misfire ומושמט בשקט. ת'רד
    # פשוט הוא גם הנכון כאן, כי זו משימה חד-פעמית ארוכה ולא מחזור מתוזמן.
    import threading
    threading.Thread(target=_zap_scan_job, args=(cat,), name="zap-scan", daemon=True).start()
    return {"ok": True, "started": True, "cat": cat,
            "note": "הסריקה רצה ברקע. ההתקדמות מתעדכנת ב-/api/zap/report"}


class BulkStatusIn(BaseModel):
    ids: list[int]
    status: str


@app.post("/api/admin/orders/bulk-status")
def admin_orders_bulk_status(body: BulkStatusIn, x_admin_key: Optional[str] = Header(None)):
    """שינוי סטטוס לקבוצת הזמנות (בחירה מרובה במסך ההזמנות).

    מאמת את הסטטוס **פעם אחת** ואז רץ הזמנה-הזמנה — כשל בהזמנה אחת לא מפיל
    את השאר, ומוחזר דיווח מלא כדי שהמסך יראה בדיוק מה עבר ומה לא.
    ההתראה ללקוח נשלחת פר-הזמנה בדיוק כמו בעדכון בודד (אותו `_notify_order_status`).
    """
    _require_admin(x_admin_key)
    import requests as _rq
    ids = list(dict.fromkeys(int(i) for i in (body.ids or [])))   # ייחודי, בסדר המקורי
    if not ids:
        raise HTTPException(400, "לא נבחרו הזמנות")
    if len(ids) > 100:
        raise HTTPException(400, "עד 100 הזמנות בפעולה אחת")
    st = _normalize_status(body.status)
    if st in {"cancelled", "refunded"}:
        _need("orders.cancel")
    base, k, s = _wc_creds()
    ok, failed = [], []
    for oid in ids:
        try:
            r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}", json={"status": st},
                        auth=(k, s), timeout=45)
            if not r.ok:
                failed.append({"id": oid, "error": f"{r.status_code}: {r.text[:120]}"})
                continue
            ok.append(oid)
            try:
                _notify_order_status(r.json(), force=True)
            except Exception as e:  # noqa: BLE001
                logger.warning("bulk status-notify failed for %s: %s", oid, e)
        except Exception as e:  # noqa: BLE001
            logger.warning("bulk status failed for %s: %s", oid, e)
            failed.append({"id": oid, "error": str(e)[:120]})
    return {"ok": True, "status": st, "updated": len(ok), "failed": failed,
            "ids": ok}


def _normalize_status(st: str) -> str:
    """מאמת סטטוס מול רשימת הסטטוסים האמיתית של האתר (כולל מותאמים)."""
    base, k, s = _wc_creds()
    core = {"pending", "processing", "on-hold", "completed", "cancelled", "refunded", "failed"}
    valid = set(_wc_statuses(base, k, s).keys()) | core
    st = (st or "").strip()
    st = st[3:] if st.startswith("wc-") else st
    if st not in valid:
        raise HTTPException(400, f"סטטוס לא מוכר: {st}")
    return st


class StatusScheduleIn(BaseModel):
    status: str
    run_at: str                     # ISO; אם בלי אזור-זמן — מניחים שעון ישראל


@app.post("/api/admin/orders/{oid}/status/schedule")
def admin_order_status_schedule(oid: int, body: StatusScheduleIn,
                                x_admin_key: Optional[str] = Header(None)):
    """תזמון שינוי סטטוס הזמנה לזמן עתידי — רץ בשרת (תמיד פעיל), שורד הפעלות מחדש.
    run_at: ISO. אם נשלח בלי offset — מתפרש כשעון ישראל (cfg.TZ)."""
    _require_admin(x_admin_key)
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    st = _normalize_status(body.status)
    if st in {"cancelled", "refunded"}:
        _need("orders.cancel")
    tz = ZoneInfo(cfg.TZ)
    try:
        dt = _dt.fromisoformat((body.run_at or "").strip())
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "run_at לא תקין (נדרש ISO, למשל 2026-06-15T16:00)")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    run_at = dt.astimezone(tz).isoformat()
    label = _wc_statuses(*_wc_creds()).get(st, st)
    onum = ""
    try:
        base, k, s = _wc_creds()
        rr = _rq_mod().get(f"{base}/wp-json/wc/v3/orders/{oid}",
                           params={"_fields": "number"}, auth=(k, s), timeout=20)
        if rr.ok:
            onum = str(rr.json().get("number") or "")
    except Exception:  # noqa: BLE001
        pass
    sid = db.sched_status_add(oid, st, run_at, order_number=onum,
                              status_label=label, created_by="קונסולת ניהול")
    logger.info("scheduled status #%s: order %s -> %s at %s", sid, oid, st, run_at)
    return {"ok": True, "id": sid, "order_id": oid, "status": st,
            "status_label": label, "run_at": run_at}



@app.get("/api/admin/diag")
def admin_diag(x_admin_key: Optional[str] = Header(None)):
    """מדידת ביצועים **מתוך השרת** — בלי השהיית הרשת של הלקוח.

    ⚠️ למה זה נחוץ: כשמודדים מהמחשב של אסי, כל מספר כולל את זמן ההלוך-חזור
    של הקו שלו. ב-05/08/2026 הקו הביתי הראה 400ms והסתיר את השאלה האמיתית —
    האם השרת עצמו איטי. כאן כל הזמנים נמדדים בתוך המופע: DB, WooCommerce,
    ומצב התהליך. קריאה בלבד."""
    _require_admin(x_admin_key)
    import time as _t
    import requests as _rq
    out = {"at": datetime.now().isoformat(timespec="seconds")}

    def _ms(fn):
        t0 = _t.perf_counter()
        try:
            fn()
            return round((_t.perf_counter() - t0) * 1000)
        except Exception as e:  # noqa: BLE001
            return f"שגיאה: {str(e)[:60]}"

    out["db_ms"] = [_ms(lambda: db.sales_state_get("poll_last_run")) for _ in range(3)]
    base, k, s_ = _wc_creds()
    # ⚠️ 8/09/2026: _ms מדד זמן בלבד ולא בדק את קוד התשובה — 403 מהיר נספר
    # כ"מהיר ותקין". מסך ההזמנות הציג "האתר לא מגיב" ופתיחת הזמנה החזירה 500,
    # בזמן ש-diag דיווח 282ms כאילו הכול תקין. מודדים גם סטטוס וגוף.
    def _wc_probe():
        t0 = _t.perf_counter()
        try:
            rr = _rq.get(f"{base}/wp-json/wc/v3/orders", auth=(k, s_),
                         params={"per_page": 1, "_fields": "id"}, timeout=60)
            ms = round((_t.perf_counter() - t0) * 1000)
            ct = (rr.headers.get("content-type") or "")
            if rr.status_code == 200 and "json" in ct.lower():
                return ms
            hdr = {k2: v[:70] for k2, v in rr.headers.items()
                   if k2.lower() not in ("set-cookie", "date", "content-length")}
            return {"ms": ms, "http": rr.status_code, "hdr": hdr,
                    "body": (rr.text or "")[:900]}
        except Exception as e:  # noqa: BLE001
            return {"ms": round((_t.perf_counter() - t0) * 1000), "error": str(e)[:160]}

    out["wc_ms"] = [_wc_probe() for _ in range(3)]
    # חסימה אחרונה שנתפסה — מי חסם, מתי, ומה הוא החזיר
    try:
        _blk = db.sales_state_get(_WC_BLOCK_KEY)
        if _blk:
            out["wc_block"] = json_mod.loads(_blk)
        _hist = json_mod.loads(db.sales_state_get(_WC_BLOCK_LOG_KEY) or "[]")
        if _hist:
            out["wc_block_log"] = _hist[-10:]
    except Exception:  # noqa: BLE001
        pass
    try:
        import os as _os
        import resource as _res
        import threading as _th
        ru = _res.getrusage(_res.RUSAGE_SELF)
        out["process"] = {
            "threads": _th.active_count(),
            "rss_mb": round(ru.ru_maxrss / (1024 * 1024 if _os.uname().sysname == "Darwin" else 1024)),
            "cpu_user_s": round(ru.ru_utime), "cpu_sys_s": round(ru.ru_stime),
        }
        with open("/proc/uptime") as f:      # גיל המופע — מזהה restart/cold start
            out["process"]["host_uptime_s"] = int(float(f.read().split()[0]))
    except Exception:  # noqa: BLE001
        pass
    try:
        jobs = scheduler.get_jobs()
        out["jobs"] = {"n": len(jobs),
                       "next": sorted(str(j.next_run_time)[:19] for j in jobs if j.next_run_time)[:3]}
    except Exception:  # noqa: BLE001
        pass
    out["commit"] = (os.getenv("RENDER_GIT_COMMIT") or "")[:7]
    # הפולר רץ ב-worker נפרד — הגרסה שלו יכולה לפגר אחרי ה-web
    try:
        _wc = str(db.sales_state_get("worker_commit") or "")
        out["worker_commit"], out["worker_started"] = (_wc.split("|", 1) + [""])[:2] if _wc else ("?", "")
        out["greenday_synced_at"] = int(db.setting_get("greenday_synced_at") or 0)
        out["greenday_full_synced_at"] = int(db.setting_get("greenday_full_synced_at") or 0)
        out["greenday_products"] = len(db.gd_products_list())
    except Exception:  # noqa: BLE001
        pass
    out["region"] = os.getenv("RENDER_REGION") or os.getenv("RENDER_SERVICE_REGION") or ""
    # 🕐 גיל הריצה האחרונה של קרון וורדפרס — כשזה מזדקן, האתר מתחיל להאט
    try:
        import time as _t
        last = int(db.sales_state_get("wp_cron_last_ok", "0") or 0)
        out["wp_cron_age_s"] = int(_t.time()) - last if last else None
    except Exception:  # noqa: BLE001
        pass
    return out

@app.get("/api/admin/scheduled-status")
def admin_scheduled_status_list(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return JSONResponse({"pending": db.sched_status_pending()},
                        headers={"Cache-Control": "no-store"})


@app.delete("/api/admin/scheduled-status/{sid}")
def admin_scheduled_status_cancel(sid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    n = db.sched_status_cancel(sid)
    return {"ok": True, "canceled": n}


def _rq_mod():
    import requests as _rq
    return _rq


def bot_get_variations(product_id) -> list:
    """וריאציות מוצר לבוט: [{id, price, color, storage, stock}]. ריק = מוצר פשוט."""
    creds = _wc_creds()
    if not creds:
        return []
    base, k, s = creds
    import requests as _rq
    try:
        r = _rq.get(base + f"/wp-json/wc/v3/products/{int(product_id)}/variations",
                    params={"per_page": 100}, auth=(k, s), timeout=20)
        vs = r.json() if r.ok else []
    except Exception as e:  # noqa: BLE001
        logger.warning("bot_get_variations failed for %s: %s", product_id, e)
        return []
    # מפת slug→שם-תצוגה לכל תכונה (ה-option בוריאציה הוא לעיתים slug, כמו 'esim-only')
    term_disp = {}
    for a in ((vs[0].get("attributes") if vs else []) or []):
        nm, aid = a.get("name"), a.get("id")
        if not (nm and aid) or nm in term_disp:
            continue
        term_disp[nm] = {}
        for t in _wc_terms_of(aid):   # cache משותף (22/10/2026)
            term_disp[nm][t.get("slug")] = t.get("name")
            term_disp[nm][t.get("name")] = t.get("name")

    def _disp(nm, opt):
        return term_disp.get(nm, {}).get(opt, opt)

    out = []
    for v in (vs or []):
        attr_order = [a.get("name") for a in (v.get("attributes") or []) if a.get("option")]
        attrs = {a.get("name"): a.get("option") for a in (v.get("attributes") or []) if a.get("option")}
        attrs_disp = {nm: _disp(nm, opt) for nm, opt in attrs.items()}
        out.append({"id": v.get("id"), "price": v.get("price"),
                    "color": attrs.get("בחירת צבע") or "",
                    "storage": attrs.get("בחירת נפח אחסון") or attrs.get("נפח אחסון") or "",
                    "attrs": attrs, "attrs_disp": attrs_disp,   # ערך לחיפוש + שם לתצוגה
                    "attr_order": attr_order,
                    "stock": v.get("stock_status"),
                    "sku": v.get("sku") or "",   # = neworder_id ברוב המקרים (להרשמת stock-watch)
                    "permalink": v.get("permalink") or ""})  # מכיל את ה-attributes ל-add-to-cart
    return out


def bot_repair_status(phone: str = "", fix_id=None) -> list:
    """סטטוס תיקוני מעבדה ללקוח — מ-NewOrder /api/Fixes. זיהוי לפי טלפון הלקוח
    (customer.phoneNumber) או מספר תיקון (fixId). מחזיר רשימת תיקונים תואמים."""
    import poller
    cli = poller.client()
    # ⚠️ /api/Fixes בלי branchId מחזיר רק סניף אחד (ה-100 עם ה-fixId הגבוה). הספרה
    # הראשונה ב-fixId = הסניף (1=גן העיר,2=סטאר,3=סיטי,4=עד הלום), אז שואלים את כל
    # הסניפים וממזגים — אחרת תיקונים מסניפים אחרים (כמו 216417 בסניף 2) לא נמצאים.
    fixes = []
    branches = (1, 2, 3, 4, 5)
    if fix_id is not None and str(fix_id) and str(fix_id)[0].isdigit():
        b0 = int(str(fix_id)[0])             # אופטימיזציה: לפי מספר → קודם הסניף שלו
        if b0 in branches:
            branches = (b0,) + tuple(b for b in branches if b != b0)
    for br in branches:
        try:
            res = cli.get_fixes(status=-1, branch_id=br)
            fixes.extend(res if isinstance(res, list)
                         else (res.get("data") or res.get("fixes") or []))
        except Exception as e:  # noqa: BLE001
            logger.warning("get_fixes branch %s failed: %s", br, e)
        if fix_id is not None and any(str(f.get("fixId")) == str(fix_id)
                                      for f in fixes if isinstance(f, dict)):
            break                            # נמצא לפי מספר → לא צריך להמשיך לסניפים

    def _norm(p):
        d = "".join(ch for ch in str(p or "") if ch.isdigit())
        return d[-9:] if len(d) >= 9 else d
    target = _norm(phone)
    out = []
    for f in (fixes or []):
        if not isinstance(f, dict):
            continue
        cust = f.get("customer") or {}
        if fix_id is not None:
            if str(f.get("fixId")) != str(fix_id):
                continue
        elif not (target and _norm(cust.get("phoneNumber")) == target):
            continue
        dev = f.get("deviceInfo") or {}
        _model = (dev.get("model") or "").strip()
        _color = (dev.get("color") or "").strip()
        _device = _model if (not _color or _color in _model) else f"{_model} {_color}".strip()
        out.append({
            "fixId": f.get("fixId"), "status": (f.get("statusName") or "").strip(),
            "device": _device,
            "created": f.get("creationDate"), "fixed": f.get("fixedDate"),
            "delivered": f.get("deliveredDate"), "name": (cust.get("name") or "").strip(),
            "estimated": f.get("estimatedCharge"), "invoice": f.get("invoiceCharge"),
        })
    out.sort(key=lambda r: r.get("fixId") or 0, reverse=True)   # אחרון קודם
    return out


_REPAIR_CACHE = {"at": 0.0, "data": None}
_REPAIR_HE = {"אייפון": "iphone", "גלקסי": "galaxy", "סמסונג": "samsung",
              "אייפד": "ipad", "וואטש": "watch", "שעון": "watch", "פרו": "pro",
              "מקס": "max", "מאקס": "max", "מיני": "mini", "פלוס": "plus",
              "אולטרה": "ultra", "פלוו": "plus", "שיאומי": "xiaomi", "שאומי": "xiaomi",
              "רדמי": "redmi", " רדמי": "redmi", "פוקו": "poco", "נוט": "note",
              "נוט ": "note "}
# מילות מותג/יצרן — לא חובה שיופיעו במפתח הדגם (הרבה שורות בגיליון בלי קידומת מותג)
_REPAIR_BRAND_W = {"iphone", "ipad", "galaxy", "samsung", "xiaomi", "redmi",
                   "poco", "pocophone", "apple", "mi"}


def _repair_prices():
    """מחירון תיקונים מהגיליון המפורסם (CSV), cache 30 דק'."""
    import time as _t
    if _REPAIR_CACHE["data"] is not None and (_t.time() - _REPAIR_CACHE["at"] < 1800):
        return _REPAIR_CACHE["data"]
    try:
        import repair_prices
        data = repair_prices.fetch_and_parse()
        if data.get("devices"):
            _REPAIR_CACHE.update(at=_t.time(), data=data)
    except Exception as e:  # noqa: BLE001
        logger.warning("repair prices fetch failed: %s", e)
    return _REPAIR_CACHE["data"] or {"devices": {}, "services": []}


# ⚠️ משפחות מותג לזיהוי הצלבה שגויה במחירון התיקונים. המפתחות בגיליון לא
# תמיד נושאים את שם המותג ("note 14"), ולכן ההתאמה מסירה אותו — אבל בלי
# הגבלה למשפחה, שאילתת אייפון נוחתת על דגם שיאומי.
_REPAIR_FAMILIES = {
    "apple": ("iphone", "ipad", "apple"),
    "xiaomi": ("xiaomi", "redmi", "poco", "pocophone", "note", "mi"),
    "samsung": ("samsung", "galaxy"),
}


def _norm_plus(t) -> str:
    """מאחד + / plus / פלוס לצורה אחת. הגיליון לא עקבי בין השורות."""
    import re as _re
    return _re.sub(r"\s+", " ", str(t or "").lower().replace("+", " plus ")).strip()


def _repair_family(words) -> str:
    """משפחת המותג של רשימת מילים. ריק = לא ידוע (לא חוסם)."""
    for w in words:
        for fam, toks in _REPAIR_FAMILIES.items():
            if w in toks:
                return fam
    return ""


def bot_repair_quote(query: str) -> list:
    """מחיר תיקון לפי דגם. מחזיר רשימת דגמים תואמים ({display, repairs}) —
    התאמה אחת = הצג; כמה = בקש בחירה; ריק = לא נמצא."""
    import re as _re
    data = _repair_prices()
    devices = data.get("devices") or {}
    if not devices:
        return []
    q = (query or "").lower()
    for he, en in _REPAIR_HE.items():
        q = q.replace(he, en)
    # ⚠️ הגיליון עצמו לא עקבי: שורה 44 = "iphone 14 +" (רווח לפני הפלוס),
    # שורה 52 = "iphone 16 plus", ויש גם "iphone 6+" דבוק. בלי נרמול,
    # שאילתת "iphone 14 plus" לא מצאה דגם שקיים במחירון (אסי, 19/08/2026).
    q = _norm_plus(q)
    _stop = ("של", "תיקון", "תיקונים", "מחיר", "כמה", "עולה", "רגיל", "רגילה", "פשוט",
             "בסיסי", "basic", "standard", "דגם", "ה",
             # מילות פעולה/מילוי בניסוח טבעי ("מחיר להחלפת מסך לגלקסי A34")
             "החלפת", "החלפה", "החליף", "תקן", "צריך", "צריכה", "צריכים", "רוצה", "אפשר",
             "את", "עבור", "הזמין", "לי",
             # ברכות + פועלי-תיקון בהודעה טבעית ("היי מתקנים אייפון 8 צריך מסך וסוללה",
             # למידת אלה 08/07 — בלי אלה הדגם לא נמצא כי כל מילה חייבת להופיע בדגם)
             "היי", "שלום", "מתקנים", "מתקן", "מתקנת", "לתקן", "שבור", "שבורה", "שבורים",
             "נשבר", "סדוק", "התקלקל", "מקולקל", "דפוק", "וגם", "גם", "יש", "לכם", "שלכם",
             "אני", "מחפש", "תוכלו", "בבקשה", "וצריך")
    def _depref(w):              # תחילית 'ל' דבוקה: לgalaxy→galaxy, להחלפת→החלפת
        return _re.sub(r"^ל(?=.{2})", "", w)
    qwords = [w for w in (_depref(w) for w in _re.split(r"[\s/]+", q)) if w and w not in _stop]
    # מילות מהות-תיקון (מסך/סוללה/שקע...) אינן חלק מהדגם — מסירים, כדי שהדגם יימצא
    # גם כשהלקוח כתב 'מסך וגב אייפון 14' (כמה תיקונים + דגם יחד) בשלב הדגם.
    _parts = {w.lower() for syns in _REPAIR_PART_SYN.values() for w in syns}
    _parts |= {k.lower() for k in _REPAIR_PART_SYN}

    def _is_part(w):                          # גם עם ו' חיבור ('וגב' → 'גב')
        return w in _parts or (w.startswith("ו") and len(w) > 2 and w[1:] in _parts)
    qwords = [w for w in qwords if not _is_part(w)]
    if not qwords:
        return []
    q_norm = " ".join(qwords)
    # מפתחות מנורמלים → המפתח המקורי (הראשון מנצח; "iphone 6+" ו-"iphone 6 plus"
    # מתלכדים לאותו ערך, וזה בדיוק הרצוי).
    nkeys = {}
    for k in devices:
        nkeys.setdefault(_norm_plus(k), k)
    if q_norm in nkeys:                      # התאמה מדויקת = הדגם הבסיסי (לא הפרו)
        return [devices[nkeys[q_norm]]]

    def _match(words):
        return sorted((nk for nk in nkeys if words and all(w in nk for w in words)),
                      key=len)
    keys = _match(qwords)
    if not keys:                             # נפילה: הרבה שורות בגיליון בלי קידומת מותג
        core = [w for w in qwords if w not in _REPAIR_BRAND_W]   # ("note 12" בלי "xiaomi")
        if core and core != qwords:
            keys = _match(core)
            # ⛔ הנפילה מסירה את שם המותג, ולכן היא עלולה לחצות מותגים: השאילתה
            # "iphone 14 plus" (שאינו במחירון) נפלה ל-["14","plus"] והחזירה
            # "note 14 pro plus 5g" של שיאומי — לקוח אייפון קיבל מחיר של שיאומי
            # (אלה דיווחה, 19/08/2026). מסננים דגמים ממשפחת מותג אחרת.
            fam = _repair_family(qwords)
            if fam:
                keys = [k for k in keys if _repair_family(k.split()) in (fam, "")]
    return [devices[nkeys[k]] for k in keys[:9] if k in nkeys]


_REPAIR_PART_SYN = {
    "מסך": ["מסך", "צג", "תצוגה", "זכוכית", "מסכ", "screen", "glass", "טאץ", "טצ"],
    "סוללה": ["סוללה", "בטריה", "battery", "נגמרת", "מתרוקנת", "לא מחזיק", "מתנפח"],
    "שקע": ["שקע", "טעינה", "נטען", "כבל", "charging", "port", "מחבר", "לא נכנס"],
    "גב": ["גב", "כיסוי אחורי", "back", "מכסה אחורי", "זכוכית אחורית"],
    "מצלמה אחורית": ["מצלמה אחורית", "מצלמה ראשית", "rear", "מצלמה מאחור", "מצלמה"],
    "מצלמה קדמית": ["מצלמה קדמית", "סלפי", "selfie", "מצלמה קדמ", "מצלמה"],
    "מסגרת קומפלט": ["מסגרת", "קומפלט", "frame", "שלדה"],
    "עדשות": ["עדשה", "עדשות", "זכוכית מצלמה", "lens"],
    "אפכרסת": ["אפרכסת", "אפכרסת", "רמקול שיחה", "לא שומע בשיחה", "earpiece", "אוזנית"],
    "כפתור בית": ["כפתור בית", "הום", "home", "טביעת אצבע"],
    "הדלקה": ["הדלקה", "לא נדלק", "כפתור הפעלה", "power", "לא עולה"],
    "ווליום": ["ווליום", "עוצמה", "כפתור עוצמה", "volume", "וליום"],
    "צלצלן": ["צלצלן", "רמקול תחתון", "רמקול", "buzzer", "ringer", "לא שומעים"],
}


def bot_repair_match_part(device: dict, query: str) -> list:
    """מהות התיקון שהלקוח כתב → סוגי התיקון התקפים (מתוך כלל הסוגים המוכרים, לא רק
    אלה שיש להם מחיר לדגם — כדי להבחין בין 'לא מוכר' ל'אין מחיר לדגם')."""
    q = (query or "").lower()
    matched = []
    for rep, syns in _REPAIR_PART_SYN.items():
        if rep.lower() in q or any(s.lower() in q for s in syns):
            matched.append(rep)
    return matched


def _repair_quote_text(q: str) -> dict:
    """הצעת-מחיר תיקון כטקסט מוכן (לכלי של אורי). מחזיר {found, text, ambiguous}."""
    cands = bot_repair_quote(q)
    if not cands:
        return {"found": False, "text": ""}
    if len(cands) > 1:
        names = " · ".join(c.get("display", "") for c in cands[:6])
        return {"found": True, "ambiguous": True,
                "text": f"נמצאו כמה דגמים תואמים: {names}. לאיזה דגם בדיוק?"}
    dev = cands[0]
    parts = bot_repair_match_part(dev, q) or list((dev.get("repairs") or {}).keys())
    _tier_lbl = {"אולד": "חילופי OLED", "oled": "חילופי OLED"}
    lines = [f"🔧 {dev.get('display', '')} — הצעת מחיר:"]
    any_price = False
    for rep in parts:
        tiers = (dev.get("repairs") or {}).get(rep) or []
        priced = sorted([t for t in tiers if t.get("price")], key=lambda t: t["price"])
        if not priced:
            continue
        any_price = True
        lines.append(f"{rep}:")
        for t in priced:
            label = _tier_lbl.get((t.get("tier") or "").lower(), t.get("tier") or "מחיר")
            lines.append(f"• {label} — ₪{int(t['price']):,}")
    if not any_price:
        return {"found": False, "text": ""}
    lines.append("⚠️ הערכה לפי התיאור; המחיר הסופי נקבע אחרי בדיקת מעבדה.")
    return {"found": True, "text": "\n".join(lines)}


def bot_create_order(product_id, variation_id, price, name, phone) -> dict:
    """יוצר הזמנת WC (pending) + קישור תשלום PayPlus — לבוט ה-native. מחזיר
    {number, total, pay_link}. מקושר ל-IPN דרך payplus_pru:."""
    base, k, s = _wc_creds()
    import requests as _rq
    li = {"product_id": int(product_id), "quantity": 1}
    if variation_id:
        li["variation_id"] = int(variation_id)
    if price not in (None, "", "0"):
        tot = str(round(float(price), 2))
        li["subtotal"] = tot
        li["total"] = tot
    payload = {"status": "pending",
               "billing": {"first_name": (name or "לקוח")[:40], "phone": str(phone), "country": "IL"},
               "line_items": [li],
               "meta_data": [{"key": "greenos_source", "value": "whatsapp-bot"},
                             {"key": "greenos_wa_phone", "value": str(phone)}]}
    r = _rq.post(f"{base}/wp-json/wc/v3/orders", json=payload, auth=(k, s), timeout=45)
    if r.status_code not in (200, 201):
        logger.warning("bot order create failed %s: %s", r.status_code, r.text[:200])
        raise RuntimeError("order create failed")
    o = r.json()
    pp = _payplus_link(float(o.get("total") or 0), str(o.get("number")),
                       {"name": name, "phone": str(phone)}, payments=1)
    try:
        db.sales_state_set(f"payplus_pru:{pp['pru']}", str(o.get("id")))
    except Exception:  # noqa: BLE001
        pass
    return {"number": o.get("number"), "total": o.get("total"), "pay_link": pp["link"]}


def bot_product_search(q: str, limit: int = 8) -> list:
    """חיפוש מוצרים לבוט ה-native — שם/מחיר/תמונה/קישור, **מדורג לפי רלוונטיות**
    (מספר דגם + דרגה Pro/Ultra במשקל גבוה → S26 Ultra עולה ראשון). עם נפילה
    מקצרת אם 0 תוצאות (כמו ב-wc-search)."""
    creds = _wc_creds()
    q = (q or "").strip()
    if not creds or len(q) < 2:
        return []
    base, k, s = creds
    import requests as _rq
    import re as _re

    # מילות מילוי שמזהמות את החיפוש ("עם","אני מחפש"...) — WC מתאים עליהן בתיאורים
    _FILLERS = {"אני", "מחפש", "מחפשת", "רוצה", "רוצים", "צריך", "צריכה", "את", "עם",
                "של", "יש", "לכם", "לי", "אפשר", "מה", "המחיר", "חפש", "למצוא",
                "מעוניין", "מעוניינת", "בבקשה", "היי", "שלום", "הי", "כמה", "עולה",
                "במלאי", "זמין", "עוד", "גם", "כן", "תודה", "גיגה", "ג'יגה",
                "gb", "ram", "רם", "mb", "tb"}
    _HEB_TIER = {"פרו": "pro", "מקס": "max", "אולטרה": "ultra", "אלטרה": "ultra",
                 "פלוס": "plus", "מיני": "mini", "אייר": "air", "לייט": "lite",
                 "פולד": "fold", "פליפ": "flip"}
    _HEB_BRAND = {"אייפון": "iphone", "אפל": "apple", "גלקסי": "galaxy", "סמסונג": "samsung",
                  "שיאומי": "xiaomi", "רדמי": "redmi", "אופו": "oppo", "הונור": "honor",
                  "וואנפלוס": "oneplus"}
    _TIERS = {"pro", "max", "ultra", "plus", "fe", "mini", "air", "edge", "fold",
              "flip", "lite", "neo", "ace", "prime"}
    # נפחי אחסון — תכונת וריאציה, לא בשם המוצר-האב. מוציאים מחיפוש WC (פוגע בתוצאות).
    _STORAGE = {"32", "64", "128", "256", "512", "1024", "2048"}

    raw = [t for t in _re.split(r"[\s/,]+", q.lower()) if t and t not in _FILLERS]

    def _en(t):
        return _HEB_BRAND.get(t) or _HEB_TIER.get(t) or t
    search_he = " ".join(t for t in raw if t not in _STORAGE).strip()
    search_en = " ".join(_en(t) for t in raw if t not in _STORAGE).strip()
    search_q = search_he or q.strip()

    def _fetch(query):
        if not query:
            return []
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products",
                        params={"search": query, "per_page": 20, "status": "publish"},
                        auth=(k, s), timeout=15)
            return r.json() if r.ok else []
        except Exception:  # noqa: BLE001
            return []

    # שתי שאילתות — עברית (כפי שהוקלד) + אנגלית ממופה — ומיזוג. שמות מוצרים מעורבים:
    # אייפון בעברית, סמסונג/גלקסי באנגלית בלבד. כך מוצאים את שניהם.
    prods, _seen = [], set()
    for _sq in [search_q] + ([search_en] if search_en and search_en != search_q else []):
        for p in _fetch(_sq):
            if isinstance(p, dict) and p.get("id") not in _seen:
                _seen.add(p.get("id"))
                prods.append(p)
    if not prods:                       # נפילה אחרונה: מקצרים מילה מהסוף
        toks = (search_en or search_q).split()
        while not prods and len(toks) > 1:
            toks = toks[:-1]
            prods = _fetch(" ".join(toks))

    q_models = [t for t in raw if _re.fullmatch(r"\d{1,4}", t) and t not in _STORAGE]

    def _forms(t):
        f = {t}
        if t in _HEB_TIER:
            f.add(_HEB_TIER[t])
        if t in _HEB_BRAND:
            f.add(_HEB_BRAND[t])
        return f

    scored = []
    for p in (prods or []):
        if not isinstance(p, dict):
            continue
        # מסננים: (1) מוצרים נסתרים (catalog_visibility=hidden) — אלה "מוצרי צל לזאפ"
        # שלא אמורים להיראות ללקוח; (2) external/grouped — לא ניתנים לקנייה בעגלה.
        if (p.get("catalog_visibility") == "hidden"
                or p.get("type") in ("external", "grouped")):
            continue
        name = (p.get("name") or "").lower()
        sc, model_hit = 0, False
        for t in raw:
            hit = any(f in name for f in _forms(t))
            if t in q_models:
                if hit:
                    sc += 6
                    model_hit = True
            elif t in _TIERS or t in _HEB_TIER:
                if hit:
                    sc += 4
            elif len(t) >= 2 and hit:
                sc += 2
        # סינון זבל: אם בשאילתה יש מספר דגם — חובה שיתאים; אחרת לפחות התאמה אחת
        if q_models and not model_hit:
            continue
        if sc <= 0:
            continue
        img = ((p.get("images") or [{}])[0] or {}).get("src", "")
        scored.append((sc, {"id": p.get("id"), "name": p.get("name") or "",
                            "price": p.get("price"), "permalink": p.get("permalink") or "",
                            "sku": p.get("sku") or "", "type": p.get("type"),
                            "image": img, "stock_status": p.get("stock_status"),
                            # מותג המוצר (taxonomy native) — לחילוץ מדויק של הדגם לכותרת
                            "brand": ((p.get("brands") or [{}])[0] or {}).get("name", ""),
                            # קטגוריות — לקישור "עוד באתר" חכם (לפי קטגוריית המוצרים שנמצאו)
                            "cats": [{"slug": c.get("slug"), "name": c.get("name")}
                                     for c in (p.get("categories") or []) if c.get("slug")]}))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [p for _sc, p in scored][:limit]


_CATS_CACHE = {"at": 0.0, "data": None}


def _wc_categories():
    """כל קטגוריות המוצרים (slug→{name,count}), cache שעה — לבחירת קטגוריה לקישור."""
    import time as _t
    if _CATS_CACHE["data"] is not None and (_t.time() - _CATS_CACHE["at"] < 3600):
        return _CATS_CACHE["data"]
    base, k, s = _wc_creds()
    import requests as _rq
    out, page = {}, 1
    try:
        while page <= 12:
            r = _rq.get(f"{base}/wp-json/wc/v3/products/categories",
                        params={"per_page": 100, "page": page}, auth=(k, s), timeout=25)
            js = r.json() if r.ok else []
            for c in js:
                out[c.get("slug")] = {"name": c.get("name") or "", "count": c.get("count") or 0,
                                      "id": c.get("id")}
            if len(js) < 100:
                break
            page += 1
        _CATS_CACHE.update(at=_t.time(), data=out)
    except Exception as e:  # noqa: BLE001
        logger.warning("categories fetch failed: %s", e)
    return out


_TERM_LINK_CACHE: dict = {}


def _wc_term_link(taxonomy: str, slug: str) -> str:
    """הכתובת הקנונית (permalink) של ארכיון taxonomy term — דרך wp/v2, cache.
    קריטי לקישורי הבוט: קישור `?product_cat=slug` עושה redirect קנוני, והדפדפן
    הפנימי של וואטסאפ נכשל ב-navigation הראשון על redirect קר ('אין אינטרנט').
    קישור ישיר לכתובת הקנונית = בלי redirect = נטען בלחיצה הראשונה."""
    key = f"{taxonomy}:{slug}"
    if key in _TERM_LINK_CACHE:
        return _TERM_LINK_CACHE[key]
    link = ""
    try:
        base = _wc_creds()[0]
        import requests as _rq
        r = _rq.get(f"{base}/wp-json/wp/v2/{taxonomy}",
                    params={"slug": slug}, auth=_wp_app_auth(), timeout=20)
        if r.ok and r.json():
            link = r.json()[0].get("link") or ""
    except Exception as e:  # noqa: BLE001
        logger.warning("term link fetch failed %s/%s: %s", taxonomy, slug, e)
    _TERM_LINK_CACHE[key] = link
    return link


def bot_best_category(cat_freq, min_count=0):
    """בוחר קטגוריה לקישור 'עוד באתר'. cat_freq = {slug: כמה מהמוצרים שנמצאו שייכים
    לקטגוריה}. הכלל: לא קטגוריית מותג (שם אנגלי); הקטגוריה ה**משותפת לרוב** (freq
    גבוה — כך נבחר 'אוזניות' ולא תת-סוג 'open ear'), ובין שוות-freq הספציפית ביותר
    (count נמוך — 'סטרימרים' ולא 'מוצרי חשמל'). מחזיר {slug, name, count} או None."""
    cats = _wc_categories()
    cand = []
    for sl, freq in (cat_freq or {}).items():
        info = cats.get(sl)
        if not info:
            continue
        nm = info.get("name") or ""
        if nm.isascii():          # קטגוריות מותג/אנגלית (AMAZON, Xiaomi...) — מדלגים
            continue
        cnt = info.get("count") or 0
        if cnt > min_count:
            cand.append((-int(freq), cnt, sl, nm))   # freq גבוה קודם, ואז count נמוך
    if not cand:
        return None
    cand.sort()
    return {"slug": cand[0][2], "name": cand[0][3], "count": cand[0][1]}


# ════════════════ חיפוש חכם (Smart Search v2) ════════════════
# מנוע שמבין כוונה: ממפה את שאילתת הלקוח אל אוצר-המילים החי של החנות
# (קטגוריות/מותגים/תכונות) ומסנן עם הפילטרים האמיתיים של WooCommerce — במקום
# ניחוש מילולי. שכבת Claude Haiku (אם יש ANTHROPIC_API_KEY) מבינה ניסוח חופשי;
# בלעדיה נופל להתאמת-vocabulary היוריסטית. שתיהן מסתנכרנות לבד עם החנות.
_BRANDS_CACHE = {"at": 0.0, "data": None}
_HE_BRAND_ALIAS = {"אנקר": "anker", "סמסונג": "samsung", "אפל": "apple", "שיאומי": "xiaomi",
                   "סוני": "sony", "וואווי": "huawei", "אופו": "oppo", "ריאלמי": "realme",
                   "הונור": "honor", "וויוו": "vivo", "מרשל": "marshall", "בוס": "bose",
                   "נטינג": "nothing", "גוגל": "google", "וואנפלוס": "oneplus"}
_SEARCH_STOP = {"עם", "של", "את", "אני", "מחפש", "מחפשת", "רוצה", "צריך", "יש", "לכם",
                "תחת", "עד", "מתחת", "מעל", "the", "a", "for", "with", "and", "מכשיר", "דגם"}


def _wc_brands():
    """כל מותגי החנות (taxonomy product_brand) — [{name, slug, id}], cache שעה."""
    import time as _t
    if _BRANDS_CACHE["data"] is not None and (_t.time() - _BRANDS_CACHE["at"] < 3600):
        return _BRANDS_CACHE["data"]
    base, k, s = _wc_creds()
    import requests as _rq
    out, page = [], 1
    try:
        while page <= 6:
            r = _rq.get(f"{base}/wp-json/wc/v3/products/brands",
                        params={"per_page": 100, "page": page}, auth=(k, s), timeout=25)
            js = r.json() if r.ok else []
            for b in js:
                if (b.get("count") or 0) > 0:
                    out.append({"name": b.get("name") or "", "slug": b.get("slug") or "",
                                "id": b.get("id")})
            if len(js) < 100:
                break
            page += 1
        _BRANDS_CACHE.update(at=_t.time(), data=out)
    except Exception as e:  # noqa: BLE001
        logger.warning("brands fetch failed: %s", e)
    return out


def _search_vocab():
    """אוצר-המילים המובנה של החנות לחיפוש החכם (מותגים/קטגוריות/תכונות)."""
    cats = [{"slug": sl, "name": info.get("name") or "", "count": info.get("count") or 0,
             "id": info.get("id")}
            for sl, info in (_wc_categories() or {}).items() if info.get("id")]
    return {"brands": _wc_brands(), "cats": cats, "terms": _wc_attr_terms()}


def _parse_price(ql):
    import re as _re2
    mx = _re2.search(r"(?:עד|תחת|מתחת\s*ל-?|under|below|<)\s*[₪]?\s*(\d{2,6})", ql)
    mn = _re2.search(r"(?:מעל|above|over|>)\s*[₪]?\s*(\d{2,6})", ql)
    return (int(mx.group(1)) if mx else 0, int(mn.group(1)) if mn else 0)


def _understand_heuristic(q, vocab):
    """מיפוי שאילתה→מבנה ע"י התאמה לאוצר-המילים החי של החנות (בלי AI)."""
    import re as _re2
    ql = (q or "").lower().strip()
    max_price, min_price = _parse_price(ql)
    ql2 = _re2.sub(r"(?:עד|תחת|מתחת\s*ל-?|מעל|under|below|above|over|<|>)\s*[₪]?\s*\d{2,6}",
                   " ", ql)
    toks = [t for t in _re2.split(r"[\s/,]+", ql2) if t and t not in _SEARCH_STOP]
    tokset = set(toks)
    brand = None
    for b in vocab["brands"]:
        bl = (b["name"] or "").lower()
        if bl and (bl in ql or b["slug"] in tokset):
            brand = b
            break
    if not brand:
        for he, en in _HE_BRAND_ALIAS.items():
            if he in ql:
                brand = next((b for b in vocab["brands"]
                              if b["slug"] == en or (b["name"] or "").lower() == en),
                             {"name": en.title(), "slug": en, "id": None})
                break
    def _cat_hit(cnl):
        if cnl in ql:                          # שם הקטגוריה במלואו בשאילתה
            return True
        cwords = cnl.split()
        if len(cwords) == 1 and len(cwords[0]) >= 4:   # קטגוריה חד-מילתית — התאמת תחילית
            cw = cwords[0]                              # (סטרימר↔סטרימרים, יחיד↔רבים)
            return any(len(t) >= 4 and (cw.startswith(t) or t.startswith(cw)) for t in toks)
        return False
    cmatch = [c for c in vocab["cats"]
              if c["name"] and not c["name"].isascii() and _cat_hit(c["name"].lower())]
    cmatch.sort(key=lambda c: c["count"])      # הקטגוריה הספציפית ביותר קודם
    cat = cmatch[0] if cmatch else None
    # תכונות — התאמה **קשיחה** בלבד (היוריסטיקה לא מנחשת תכונות; ניחוש שגוי גרוע
    # מכלום): slug אנגלי מדויק (anc) או כל מילות-העברית של ה-term קיימות בשאילתה.
    bname = (brand["name"] or "").lower() if brand else ""
    cat_words = set((cat["name"] or "").lower().split()) if cat else set()
    term_hits = []
    for t in vocab["terms"]:
        tn = (t["name"] or "").lower()
        if bname and tn == bname:              # שם מותג אינו תכונה
            continue
        he_words = {w for w in _re2.split(r"[\s/,\-]+", tn)
                    if len(w) >= 3 and not w.isascii() and w not in cat_words}
        slug_hit = bool(t["slug"]) and t["slug"].lower() in tokset
        # דורש ביטוי בן 2+ מילות-עברית (מילה גנרית בודדת כמו 'אלחוטי' לא מסננת)
        phrase_hit = len(he_words) >= 2 and he_words <= tokset
        if slug_hit or phrase_hit:
            term_hits.append((len(he_words) + (2 if slug_hit else 0), t))
    term_hits.sort(key=lambda x: x[0], reverse=True)
    terms = [t for _n, t in term_hits[:1]]     # WC מסנן תכונה אחת — הטובה ביותר
    used = set((brand["name"] or "").lower().split()) if brand else set()
    used |= set((cat["name"] or "").lower().split()) if cat else set()
    keywords = " ".join(t for t in toks if t not in used).strip()
    return {"brand": brand, "cat": cat, "cat_id": (cat or {}).get("id"),
            "terms": terms, "max_price": max_price, "min_price": min_price,
            "keywords": keywords, "via": "heuristic"}


_CLAUDE_Q_CACHE = {}          # שאילתה מנורמלת → (ts, data) — חוסך קריאות API חוזרות
_CLAUDE_Q_TTL = 12 * 3600


def _understand_claude(q, vocab):
    """שכבת Claude Haiku — מיפוי ניסוח חופשי אל ה-taxonomy. None אם אין מפתח/נכשל.
    cache לפי שאילתה (12ש) — אותו חיפוש לא מחויב פעמיים."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return None
    import time as _t
    import json as _json
    import re as _re2
    qn = (q or "").strip().lower()
    hit = _CLAUDE_Q_CACHE.get(qn)
    if hit and (_t.time() - hit[0] < _CLAUDE_Q_TTL):
        data = hit[1]
    else:
        import requests as _rq
        cat_names = [c["name"] for c in vocab["cats"] if c["name"] and not c["name"].isascii()]
        brand_names = [b["name"] for b in vocab["brands"] if b["name"]]
        term_list = [{"id": t["id"], "name": t["name"]} for t in vocab["terms"] if t["name"]]
        sys = ("אתה ממפה שאילתת קונה (עברית או אנגלית) בחנות אלקטרוניקה ישראלית אל "
               "הטקסונומיה של החנות. החזר אך ורק JSON תקין, בלי טקסט נוסף. "
               "השתמש רק בערכים שמופיעים ברשימות. אם הקונה מציין מותג שלא ברשימה — "
               "החזר אותו ב-brand עם brand_unknown=true. price_max/price_min רק אם צוין במפורש.")
        schema = ('{"category": <שם קטגוריה מהרשימה או null>, "brand": <שם מותג מהרשימה '
                  'או null>, "brand_unknown": <true/false>, "term_ids": [<מזהי תכונות '
                  'מהרשימה>], "price_max": <מספר או null>, "price_min": <מספר או null>, '
                  '"keywords": "<מילות דגם/חיפוש שנותרו, או ריק>"}')
        user = (f"שאילתה: {q!r}\n\nקטגוריות: {_json.dumps(cat_names, ensure_ascii=False)}\n\n"
                f"מותגים: {_json.dumps(brand_names, ensure_ascii=False)}\n\n"
                f"תכונות: {_json.dumps(term_list, ensure_ascii=False)}\n\n"
                f"החזר JSON במבנה: {schema}")
        try:
            r = _rq.post("https://api.anthropic.com/v1/messages", timeout=12,
                         headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                  "content-type": "application/json"},
                         json={"model": "claude-haiku-4-5-20251001", "max_tokens": 400,
                               "system": sys, "messages": [{"role": "user", "content": user}]})
            if not r.ok:
                logger.warning("claude understand HTTP %s: %s", r.status_code, r.text[:200])
                return None
            txt = "".join(b.get("text", "") for b in r.json().get("content", []))
            m = _re2.search(r"\{[\s\S]*\}", txt)
            data = _json.loads(m.group(0)) if m else {}
        except Exception as e:  # noqa: BLE001
            logger.warning("claude understand failed: %s", e)
            return None
        _CLAUDE_Q_CACHE[qn] = (_t.time(), data)
        if len(_CLAUDE_Q_CACHE) > 3000:
            _CLAUDE_Q_CACHE.clear()
    cat = next((c for c in vocab["cats"] if c["name"] == data.get("category")), None)
    brand = None
    if data.get("brand"):
        brand = next((b for b in vocab["brands"]
                      if (b["name"] or "").lower() == str(data["brand"]).lower()), None)
        if not brand:
            sl = str(data["brand"]).lower().strip().replace(" ", "-")
            brand = {"name": data["brand"], "slug": sl, "id": None, "unknown": True}
    tid = set(data.get("term_ids") or [])
    terms = [t for t in vocab["terms"] if t["id"] in tid]
    return {"brand": brand, "cat": cat, "cat_id": (cat or {}).get("id"), "terms": terms,
            "max_price": int(data["price_max"]) if data.get("price_max") else 0,
            "min_price": int(data["price_min"]) if data.get("price_min") else 0,
            "keywords": (data.get("keywords") or "").strip(), "via": "claude"}


def _smart_pack(p):
    img = ((p.get("images") or [{}])[0] or {}).get("src", "")
    return {"id": p.get("id"), "name": p.get("name") or "", "price": p.get("price"),
            "permalink": p.get("permalink") or "", "sku": p.get("sku") or "",
            "type": p.get("type"), "image": img, "stock_status": p.get("stock_status"),
            "brand": ((p.get("brands") or [{}])[0] or {}).get("name", ""),
            "cats": [{"slug": c.get("slug"), "name": c.get("name")}
                     for c in (p.get("categories") or []) if c.get("slug")]}


def bot_wc_title_search(query: str, limit: int = 20) -> list:
    """חיפוש כותרת ישיר ב-WooCommerce (פרמטר search) — בלי מנוע ה-facet/relaxation.
    לכניסה מעמוד מוצר, שבה הכותרת בהודעה כמעט זהה לכותרת המוצר באתר. החיפוש של WC
    הוא AND על המילים, אז כותרת ארוכה (חבילה/תיאור) עלולה להחזיר 0 — לכן **משחררים**:
    מורידים מילים מהסוף עד שיש תוצאות. מחזיר packed; הדירוג לפי כיסוי בצד הבוט."""
    creds = _wc_creds()
    query = (query or "").strip()
    if not creds or len(query) < 2:
        return []
    base, k, s = creds
    import requests as _rq

    def _fetch(q):
        try:
            r = _rq.get(f"{base}/wp-json/wc/v3/products",
                        params={"search": q, "per_page": limit, "status": "publish"},
                        auth=(k, s), timeout=20)
            return r.json() if r.ok else []
        except Exception:  # noqa: BLE001
            return []
    toks = query.split()
    prods = []
    for cut in range(len(toks), 1, -1):          # מלא → פחות מילים, עד שיש תוצאות
        prods = _fetch(" ".join(toks[:cut]))
        if prods:
            break
    return [_smart_pack(p) for p in prods
            if p.get("catalog_visibility") != "hidden"
            and p.get("type") not in ("external", "grouped")]


# ════════════════ פיצול כוונות-בחירה (multi-intent) ════════════════
# WHY: לקוח ששוקל שני מוצרים שולח שאילתה *אחת* עם מפריד-בחירה —
# "או oppo find 9 או vivo x300", "רמקול JBL או Sony", "iPhone 17 vs S25".
# חיפוש WooCommerce הוא AND על כל המילים, אז חיפוש מילולי על כל המחרוזת (כולל
# "או"/"vs") מחזיר תערובת אקראית או 0 תוצאות (כשל אמיתי 17/07). הפתרון המבני:
# לזהות מפריד-בחירה, לפצל לשאילתות מוצר נפרדות, לחפש כל אחת לגופה, ולשלב את
# התוצאות round-robin כך שכל מוצר שהוזכר מקבל ייצוג הוגן ברשימה.
# עיקרון-בטיחות: מפצלים רק כשיש מפריד **וגם** ≥2 קטעים שכל אחד מפנה למוצר מובחן
# (מותג ידוע) — אחרת לא נוגעים בשאילתה (מוצר בודד כמו "אייפון 17 פרו מקס 256"
# לעולם לא מפוצל).
_CHOICE_SPLIT_RE = re.compile(r"\s*(?:\bאו\b|\bor\b|\bvs\.?\b|\bלעומת\b|\s/\s|,)\s*", re.I)
_HE_PREFIXES = ("ב", "ל", "ה", "מ", "ו", "ש", "כ")   # אותיות-שימוש לפני שם-עצם
# שמות-עצם של קטגוריה שנפוץ להקדים לבחירת מותג ("רמקול JBL או Sony") — כדי להצמיד
# את ההקשר המשותף לכל האופציות, לא רק לראשונה שבהן.
_CATEGORY_NOUNS = {"רמקול", "רמקולים", "אוזניות", "אוזנייה", "אוזניה", "שעון", "שעונים",
                   "טאבלט", "טאבלטים", "מטען", "מטענים", "כבל", "כבלים", "מסך", "מסכים",
                   "טלוויזיה", "מקרן", "סוללה", "פאוורבנק", "מקלדת", "עכבר", "ראוטר",
                   "מצלמה", "מצלמות", "טלפון", "סמארטפון", "רחפן", "גימבל", "דיבורית",
                   "סטרימר", "מיקרופון", "שעון-חכם"}
# מותגים (טוקנים) לזיהוי "האם קטע הוא הפניה למוצר מובחן". רשימה סטטית קלה — משמשת
# רק להחלטת-הפיצול; המיפוי המדויק נעשה אח"כ מול ה-taxonomy החי של החנות.
_BRAND_TOKENS = {"apple", "iphone", "ipad", "macbook", "imac", "airpods", "samsung",
                 "galaxy", "xiaomi", "redmi", "poco", "oppo", "vivo", "realme", "oneplus",
                 "huawei", "honor", "google", "pixel", "nothing", "motorola", "nokia",
                 "sony", "jbl", "bose", "anker", "soundcore", "marshall", "beats",
                 "sennheiser", "logitech", "razer", "lenovo", "asus", "hp", "dell", "lg",
                 "tcl", "dji", "gopro", "garmin", "nubia", "tecno", "infinix"}
_BRAND_TOKENS |= {k for k in _HE_BRAND_ALIAS} | {v for v in _HE_BRAND_ALIAS.values()}
# מונחי דגם עבריים נפוצים המתפקדים כזיהוי-מותג בשאילתות השוואה ("אייפון 16 או גלקסי S25")
_BRAND_TOKENS |= {"אייפון", "איפון", "אייפד", "מקבוק", "גלקסי", "רדמי", "פיקסל",
                  "וואנפלוס", "רחפן"}


def _strip_he_prefix(tok):
    """מסיר אות-שימוש בודדת מתחילת טוקן ('ברמקול'→'רמקול') לזיהוי קטגוריה/מותג."""
    if len(tok) > 3 and tok[0] in _HE_PREFIXES:
        return tok[1:]
    return tok


def _seg_has_brand(seg):
    """האם הקטע מכיל טוקן-מותג ידוע (עם/בלי אות-שימוש מקדימה)."""
    for t in re.split(r"[\s/,\-]+", (seg or "").lower()):
        if t and (t in _BRAND_TOKENS or _strip_he_prefix(t) in _BRAND_TOKENS):
            return True
    return False


def _seg_category_noun(seg):
    """מחזיר שם-עצם-קטגוריה שמופיע בקטע (לצורך הצמדת הקשר משותף), או None."""
    for t in re.split(r"[\s/,\-]+", seg or ""):
        base = _strip_he_prefix(t)
        if base in _CATEGORY_NOUNS or t in _CATEGORY_NOUNS:
            return base if base in _CATEGORY_NOUNS else t
    return None


def _split_search_intents(q):
    """מפצל שאילתת-בחירה בין מוצרים ל-N שאילתות מוצר נפרדות.
    מחזיר רשימה — [q] בודד כשזו כוונה יחידה (אין מפריד או אין השוואת-מוצרים).
    דוגמאות:
      'או oppo find 9 או vivo x300' → ['oppo find 9', 'vivo x300']
      'רמקול JBL או Sony'           → ['רמקול JBL', 'רמקול Sony']  (הקשר משותף)
      'אייפון 17 פרו מקס 256'        → ['אייפון 17 פרו מקס 256']    (לא מפוצל)."""
    q = (q or "").strip()
    if not q:
        return [q]
    parts = [p.strip() for p in _CHOICE_SPLIT_RE.split(q) if p and p.strip()]
    if len(parts) < 2:
        return [q]
    # דורשים ≥2 קטעים שכל אחד מזוהה כמוצר מובחן (מותג). כך "או" בתוך משפט רגיל
    # ('אולי') או פסיק בתוך תיאור לא ישברו שאילתה תמימה.
    branded = [p for p in parts if _seg_has_brand(p)]
    if len(branded) < 2:
        return [q]
    # שם-עצם-קטגוריה שהקדים לאופציה הראשונה ("רמקול JBL או Sony") מוצמד לכל אופציה
    # שאין בה קטגוריה משלה — כדי ש-'Sony' לבד לא ייפול לחיפוש-מותג רחב בין כל
    # הקטגוריות אלא יישאר בהקשר "רמקול".
    shared = _seg_category_noun(parts[0])
    out = []
    for p in parts:
        if not _seg_has_brand(p):
            continue                       # קטע-שארית ('ש...', מילות-שיח) — לא מוצר
        if shared and not _seg_category_noun(p):
            p = f"{shared} {p}"
        out.append(p)
    return out or [q]


def _multi_intent_search(intents, limit):
    """מריץ חיפוש נפרד לכל כוונת-מוצר ומשלב round-robin: תוצאה מכל כוונה בתורה,
    כדי שכל מוצר שהלקוח הזכיר יקבל ייצוג הוגן ולא ייבלע ע"י מוצר אחר."""
    per = max(2, (limit // max(1, len(intents))) + 1)
    lists, labels = [], []
    for sub in intents:
        r = bot_smart_search(sub, limit=per + 2, _no_split=True)
        lists.append([p for p in (r.get("results") or []) if p.get("id")][:per + 2])
        labels.append(sub)
    merged, seen, idx = [], set(), 0
    while len(merged) < limit and any(idx < len(lst) for lst in lists):
        for lst in lists:
            if idx < len(lst):
                p = lst[idx]
                if p.get("id") not in seen:
                    seen.add(p.get("id"))
                    merged.append(p)
                    if len(merged) >= limit:
                        break
        idx += 1
    return {"results": merged,
            "meta": {"via": "multi_intent", "intents": labels,
                     "counts": [len(lst) for lst in lists]}}


def bot_smart_search(q: str, limit: int = 20, _no_split: bool = False) -> dict:
    """חיפוש חכם: מבין כוונה (Claude Haiku אם יש מפתח, אחרת היוריסטיקה), ממפה
    אל ה-taxonomy של החנות, ומסנן עם WooCommerce. מחזיר {results, meta}.
    אם לא זוהה אף facet מובנה — נופל לחיפוש המילולי הקיים (שמות/דגמים).
    _no_split=True — פנימי, מונע רקורסיה בפיצול ריבוי-הכוונות."""
    q = (q or "").strip()
    if len(q) < 2:
        return {"results": [], "meta": {}}
    # נרמול יחידות נפח בעברית אל מונחי ה-taxonomy: "1 טרה"→"1TB", "256 ג'יגה"→"256GB".
    # בלי זה נפח בעברית לא מסנן כלום (כשל 16/07: "אייפון 17 פרו מקס 1 טרה" החזיר
    # את כל המשפחה בלי סינון נפח).
    q = re.sub(r"(\d+)\s*(?:טרהבייט|טרה|tb)\b", r"\1TB", q, flags=re.I)
    q = re.sub(r"(\d+)\s*(?:ג'יגה|ג׳יגה|גיגה|ג״ב|ג\"ב|gb)\b", r"\1GB", q, flags=re.I)
    # ריבוי-כוונות: "או X או Y" / "X vs Y" → חיפוש נפרד לכל מוצר ושילוב התוצאות.
    # לפני מיפוי ה-facet, כי facet יחיד לא יכול לייצג שני מוצרים שונים בו-זמנית.
    if not _no_split:
        intents = _split_search_intents(q)
        if len(intents) > 1:
            return _multi_intent_search(intents, limit)
    vocab = _search_vocab()
    # היוריסטיקה (חינם) קודם; Haiku רק כשהיא לא זיהתה מבנה — חוסך ~רוב קריאות ה-API
    facets = _understand_heuristic(q, vocab)
    structured = bool(facets.get("cat_id") or facets.get("brand") or facets.get("terms")
                      or facets.get("max_price") or facets.get("min_price"))
    if not structured:
        cl = _understand_claude(q, vocab)
        if cl:
            facets = cl
            structured = bool(facets.get("cat_id") or facets.get("brand") or facets.get("terms")
                              or facets.get("max_price") or facets.get("min_price"))
    if not structured:
        # שאילתת שם/דגם טהורה — החיפוש המילולי הקיים מצוין לזה
        return {"results": bot_product_search(q, limit=limit),
                "meta": {"via": facets.get("via"), "facets": facets}}
    base, k, s = _wc_creds()
    import requests as _rq
    terms = facets.get("terms") or []
    brand = facets.get("brand")
    cat_name = ((facets.get("cat") or {}).get("name") or "").lower()
    kw = [w for w in (facets.get("keywords") or "").lower().split() if w]
    if not kw:                                   # Haiku לפעמים מרוקן keywords — נפילה
        import re as _kre                        # למילות השאילתה (לא מותג/קטגוריה) לדירוג
        _used = set((brand.get("name", "") or "").lower().split()) if brand else set()
        _used |= set(cat_name.split())
        kw = [w for w in _kre.split(r"[\s/,]+", q.lower())
              if w and w not in _used and w not in _SEARCH_STOP and len(w) >= 3
              and not w.isdigit()]

    def _cat_related(p):
        # שייך לקטגוריית-היעד או לתת-קטגוריה שלה — לפי **שם** מול כל קטגוריות המוצר
        # (לא ID בודד צר; כך AirPods Max ב'אוזניות ורמקולים' נשאר תחת 'אוזניות').
        if not cat_name:
            return True
        for c in (p.get("categories") or []):
            cn = (c.get("name") or "").lower()
            if cn and (cat_name in cn or cn in cat_name):
                return True
        return False

    def _fetch(search=None, use_cat_id=False, use_term=True):
        params = {"per_page": 60, "status": "publish"}
        if use_cat_id and facets.get("cat_id"):
            params["category"] = facets["cat_id"]
        if facets.get("max_price"):
            params["max_price"] = facets["max_price"]
        if facets.get("min_price"):
            params["min_price"] = facets["min_price"]
        if use_term and terms:
            params["attribute"], params["attribute_term"] = terms[0]["attr"], terms[0]["id"]
        if search:
            params["search"] = search
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products", params=params, auth=(k, s), timeout=20)
            raw = r.json() if r.ok else []
        except Exception:  # noqa: BLE001
            raw = []
        out = []
        for p in (raw or []):
            if not isinstance(p, dict):
                continue
            if (p.get("catalog_visibility") == "hidden"
                    or p.get("type") in ("external", "grouped")):
                continue
            if brand and brand.get("slug"):
                bn = (brand.get("name", "") or "").lower()
                name = (p.get("name") or "").lower()
                pb = [(b.get("slug"), (b.get("name") or "").lower()) for b in (p.get("brands") or [])]
                if not (any(brand["slug"] == bs or bn == bnm for bs, bnm in pb)
                        or (bn and bn in name)):
                    continue
            out.append(p)
        return out

    def _rank_pack(raw):
        # צמצום-קטגוריה רך: שומר רק קשורי-קטגוריה; אם מצמצם לאפס — מוותר (לא מאבד הכל)
        pool = [p for p in raw if _cat_related(p)] if cat_name else list(raw)
        if cat_name and not pool:
            pool = list(raw)
        scored = []
        for p in pool:
            name = (p.get("name") or "").lower()
            sc = sum(2 for w in kw if w in name)
            if _cat_related(p):
                sc += 1
            if p.get("stock_status") == "instock":
                sc += 1
            scored.append((sc, _smart_pack(p)))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [p for _sc, p in scored][:limit]

    def _gather(use_term=True):
        # **מיזוג** של שתי שאילתות → לא צר מדי ולא רחב מדי:
        # (1) דפדוף הקטגוריה (מבטיח את פריטי הקטגוריה — מקלדות, לא פדים),
        # (2) חיפוש מותג/דגם (מבטיח פריטים חוצי-קטגוריה — AirPods על פני תתי-קטגוריות).
        merged = {}
        if facets.get("cat_id"):
            for p in _fetch(use_cat_id=True, use_term=use_term):
                merged[p.get("id")] = p
        srch = brand.get("name") if brand else (" ".join(kw) if kw else q)
        if srch:
            for p in _fetch(search=srch, use_term=use_term):
                merged[p.get("id")] = p
        return list(merged.values())

    results = _rank_pack(_gather())
    if not results and terms:                     # שחרור: הורד תכונה שמצמצמת מדי
        results = _rank_pack(_gather(use_term=False))
    if not results:                               # אחרון: חיפוש מילולי עם קיצור מילים
        results = bot_product_search(q, limit=limit)
    note = None
    if brand and not results:                     # מותג שצוין אך אין לו מוצר בתוצאה
        note = f"no_brand:{brand.get('name')}"
    return {"results": results,
            "meta": {"brand": (brand or {}).get("name") if brand else None,
                     "cat": (facets.get("cat") or {}).get("name") if facets.get("cat") else None,
                     "max_price": facets.get("max_price") or None,
                     "terms": [t["name"] for t in terms], "note": note,
                     "via": facets.get("via")}}


# ── חשבוניות לקוח (נקלטות ממייל הקופה; לשליחה חוזרת ללקוח בוואטסאפ) ──
@app.get("/api/admin/invoices")
def admin_invoices(phone: str = "", q: str = "", order: str = "",
                   x_admin_key: Optional[str] = Header(None),
                   x_device_token: Optional[str] = Header(None)):
    """חיפוש חשבוניות שנקלטו — לפי טלפון לקוח / מספר הזמנה / טקסט (מספר/שם/סכום)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    return JSONResponse({"invoices": db.invoice_search(phone=phone, q=q, order=order),
                         "total": db.invoice_count()},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/admin/invoices/{iid}/pdf")
def admin_invoice_pdf(iid: int, x_admin_key: Optional[str] = Header(None),
                      x_device_token: Optional[str] = Header(None)):
    """מוריד/מציג את ה-PDF של חשבונית שנקלטה (לתצוגה מקדימה בקונסולה)."""
    _require_admin_or_device(x_admin_key, x_device_token)
    inv = db.invoice_get(iid, with_pdf=True)
    if not inv or not inv.get("pdf_b64"):
        raise HTTPException(404, "חשבונית/קובץ לא נמצא")
    import base64 as _b64
    pdf = _b64.b64decode(inv["pdf_b64"])
    fn = inv.get("filename") or f"invoice-{inv.get('doc_number') or iid}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{fn}"',
                             "Cache-Control": "no-store"})


class InvoiceSendIn(BaseModel):
    phone: str
    caption: str = ""


@app.post("/api/admin/invoices/{iid}/send")
def admin_invoice_send(iid: int, body: InvoiceSendIn,
                       x_admin_key: Optional[str] = Header(None)):
    """שולח את ה-PDF של החשבונית ללקוח בוואטסאפ (חלון 24ש נאכף בצד wa)."""
    _require_admin(x_admin_key)
    inv = db.invoice_get(iid, with_pdf=True)
    if not inv or not inv.get("pdf_b64"):
        raise HTTPException(404, "חשבונית/קובץ לא נמצא")
    import base64 as _b64
    pdf = _b64.b64decode(inv["pdf_b64"])
    fn = inv.get("filename") or f"invoice-{inv.get('doc_number') or iid}.pdf"
    cap = (body.caption or "").strip() or "מצורף עותק החשבונית. Green Mobile 🟢"
    import wa
    try:
        res = wa.send_document(body.phone, pdf, filename=fn, caption=cap)
    except wa.WaError as e:
        raise HTTPException(502, str(e))
    return res


@app.post("/api/admin/invoices/capture")
def admin_invoices_capture(probe: int = 0, reset: int = 0, dump: int = 0,
                           x_admin_key: Optional[str] = Header(None)):
    """הפעלה ידנית של קליטת חשבוניות ממייל. probe=1 — אבחון בלבד (מה בתיבה).
    dump=1 — דיאגנוסטיקת INBOX (From/Subject/flags/pdf לכל הודעה).
    reset=1 — מוחק את כל מה שנקלט וקולט מחדש (לכיוונון פענוח)."""
    _require_admin(x_admin_key)
    import invoice_capture
    if not invoice_capture.configured():
        return {"ok": False, "reason": "חסר INVOICE_IMAP_USER/INVOICE_IMAP_PASS ב-env"}
    if dump:
        return invoice_capture.inbox_dump()
    if probe == 2:
        return invoice_capture.probe_sent()
    if probe == 3:
        return invoice_capture.probe_storage()
    if probe:
        return invoice_capture.probe()
    cleared = db.invoices_reset() if reset else 0
    out = invoice_capture.capture()
    if reset:
        out["cleared"] = cleared
    return out


def _invoice_capture_job():
    """קליטת חשבוניות ממייל הקופה — כל 10 דק' (אם מוגדר IMAP)."""
    try:
        import invoice_capture
        if invoice_capture.configured():
            r = invoice_capture.capture()
            if r.get("new"):
                logger.info("invoice capture: %s new", r.get("new"))
    except Exception as e:  # noqa: BLE001
        logger.warning("invoice capture job error: %s", e)


@app.delete("/api/admin/orders/{oid}")
def admin_order_trash(oid: int, x_admin_key: Optional[str] = Header(None)):
    """העברת הזמנה לפח (לא מחיקה סופית) — מותר רק על בוטלו/נכשל/הוחזר."""
    _require_admin(x_admin_key)
    _need("orders.trash")
    _order_trash_one(oid)
    return {"ok": True}


_TRASHABLE = ("cancelled", "failed", "refunded")


def _order_trash_one(oid: int):
    """העברת הזמנה אחת לפח — משותף לבודד ולקבוצתי. זורק HTTPException עם סיבה.

    ⛔ DELETE **בלי** force = פח (הפיך, יש "שחזור"). ⛔ אסור להשתמש ב-orders/batch
    {"delete": [...]} — WooCommerce מריץ שם כל מחיקה עם force=true, כלומר מחיקה
    סופית בלי פח. לכן גם הקבוצתי רץ הזמנה-הזמנה דרך כאן."""
    import requests as _rq
    base, k, s = _wc_creds()
    cur = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                  params={"_fields": "id,status"}, auth=(k, s), timeout=30)
    if not cur.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    st = cur.json().get("status")
    if st == "trash":
        return   # כבר בפח — אידמפוטנטי
    if st not in _TRASHABLE:
        raise HTTPException(400, f"לפח אפשר להעביר רק הזמנות שבוטלו/נכשלו/הוחזרו (הסטטוס: {ordst_he(st)})")
    r = _rq.delete(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=30)  # בלי force = פח
    if not r.ok:
        raise HTTPException(502, "ההעברה לפח נכשלה")


def ordst_he(st: str) -> str:
    return {"pending": "ממתין לתשלום", "processing": "בטיפול", "on-hold": "בהמתנה",
            "completed": "הושלם", "cancelled": "בוטל", "refunded": "הוחזר",
            "failed": "נכשל", "trash": "בפח"}.get(st or "", st or "?")


class BulkTrashIn(BaseModel):
    ids: list[int]


@app.post("/api/admin/orders/bulk-trash")
def admin_orders_bulk_trash(body: BulkTrashIn, x_admin_key: Optional[str] = Header(None)):
    """העברה מרובה לפח (בחירה מרובה במסך ההזמנות). אותו כלל כמו הבודד: רק
    בוטל/נכשל/הוחזר. הזמנה בסטטוס אחר **מדולגת** ומדווחת — לא מפילה את השאר."""
    _require_admin(x_admin_key)
    _need("orders.trash")
    ids = list(dict.fromkeys(int(i) for i in (body.ids or [])))
    if not ids:
        raise HTTPException(400, "לא נבחרו הזמנות")
    if len(ids) > 100:
        raise HTTPException(400, "עד 100 הזמנות בפעולה אחת")
    ok, skipped, failed = [], [], []
    for oid in ids:
        try:
            _order_trash_one(oid)
            ok.append(oid)
        except HTTPException as e:
            (skipped if e.status_code == 400 else failed).append({"id": oid, "error": str(e.detail)[:140]})
        except Exception as e:  # noqa: BLE001
            logger.warning("bulk trash failed for %s: %s", oid, e)
            failed.append({"id": oid, "error": str(e)[:140]})
    return {"ok": True, "trashed": len(ok), "skipped": skipped, "failed": failed, "ids": ok}


@app.post("/api/admin/orders/{oid}/restore")
def admin_order_restore(oid: int, x_admin_key: Optional[str] = Header(None)):
    """שחזור הזמנה מהפח → חוזרת כ'בוטל' (PUT status מוציא מ-trash). רק להזמנה שבפח."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    cur = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=30)
    if not cur.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    st = cur.json().get("status")
    if st != "trash":
        raise HTTPException(400, f"שחזור אפשרי רק להזמנה שבפח (הסטטוס: {st})")
    r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                json={"status": "cancelled"}, auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(502, "השחזור נכשל")
    return {"ok": True, "status": "cancelled"}


def _wp_app_auth():
    """Basic Auth של WP Application Password — לקריאות גשר ה-Cargo (gm-cargo/v1)."""
    u, p = os.getenv("WP_USERNAME", ""), os.getenv("WP_APP_PASSWORD", "")
    if not (u and p):
        raise HTTPException(502, "חיבור WP (App Password) לא מוגדר")
    return (u, p)


class CargoCreateIn(BaseModel):
    pickup: bool = False        # נק׳ איסוף (shipping_type=2)
    double: bool = False        # משלוח כפול
    # 📦 משלוח השלמה (אסי 01/12/26): הזמנה שכבר נשלחה וצריך לשלוח עוד פריט → משלוח **נוסף**
    # ב-Cargo (שליח חדש, עלות נוספת). דורש גשר ≥1.2.0. לא מקדם סטטוס ולא שולח ללקוח הודעת הפצה.
    supplement: bool = False


_STATUS_NOTIFY_TPL = {                       # סטטוס → template מאושר (2 פרמטרים)
    "shipping-stage": "order_update_distribution",
    "send-cargo": "order_update_distribution",
    "order-ready": "order_ready_for_pickup",
    "tlv-pickup": "messege_tlv_pickup",
}


def _il_phone(raw) -> str:
    d = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if d.startswith("972"):
        return d
    if d.startswith("0"):
        return "972" + d[1:]
    if len(d) == 9 and d.startswith("5"):
        return "972" + d
    return d


def bot_confirm_received(num):
    """לקוח לחץ 'קיבלתי את ההזמנה' → מסמן 'נמסרה' + שולח חוו"ד (דדופ עם זרימת Cargo)."""
    try:
        base, k, s = _wc_creds()
        import requests as _rq
        r = _rq.get(f"{base}/wp-json/wc/v3/orders", params={"search": str(num), "per_page": 3},
                    auth=(k, s), timeout=20)
        orders = [o for o in (r.json() if r.ok else []) if str(o.get("number")) == str(num)]
        if not orders:
            return False
        o = orders[0]
        oid = o.get("id")
        if o.get("status") not in ("delivered", "completed"):
            try:
                _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}", json={"status": "delivered"},
                        auth=(k, s), timeout=20)
            except Exception:  # noqa: BLE001
                pass
        # ⚠️ גם מסירה שהלקוח אישר בעצמו מסמנת "נמסר" — אחרת כשהחשבונית תונפק
        # ב-NewOrder הסטטוס יעלה ל'הושלם', ומשרת הקידום תדחוף אותו חזרה ל'הפצה'
        # והמעגל יתחיל מכאן (30/07/2026). לחיצה בטעות מתוקנת ידנית, ושינוי ידני
        # גובר על האוטומציה ל-36 שעות (_manual_recent).
        db.sales_state_set(f"ord_delivered:{oid}", "1")
        # פעולת לקוח מפורשת — שולחים חוו"ד תמיד (לא מגודר ב-WA_SEND_REVIEW), בדדופ עם
        # זרימת Cargo. מחזיר True רק אם חוו"ד נשלחה בקריאה זו (כדי שהבוט לא יוסיף תודה).
        if not db.sales_state_get(f"review_sent:{num}"):
            b = o.get("billing") or {}
            ph = _il_phone(b.get("phone"))
            if len(ph) >= 11:
                import wa
                wa.send_review_template(ph, b.get("first_name") or "", str(num), "נמסרה")
                db.sales_state_set(f"review_sent:{num}", "1")
                return True
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("confirm received failed for %s: %s", num, e)
        return False


def _status_notify_job():
    """עוקב אחרי שינויי סטטוס ושולח ללקוח את ה-template המאושר המתאים (בהפצה/מוכן
    לאיסוף/נק' מסירה) נייטיב — מחליף את זרימות הסטטוס של קונקטופ. ריצה ראשונה רק
    רושמת סטטוסים (בלי לשלוח — מונע backfill). מאחורי דגל WA_SEND_STATUS_AUTO.
    דדופ פר הזמנה+סטטוס. 'delivered' לא כאן (מטופל ב-cargo_delivery → חוו"ד)."""
    try:
        base, k, s = _wc_creds()
        import requests as _rq
        r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                    params={"per_page": 50, "orderby": "modified", "order": "desc"},
                    auth=(k, s), timeout=40)
        orders = r.json() if r.ok else []
    except Exception as e:  # noqa: BLE001
        logger.warning("status notify fetch failed: %s", e)
        return
    init = db.sales_state_get("status_notify_init")
    enabled = os.getenv("WA_SEND_STATUS_AUTO", "0") == "1"
    for o in (orders or []):
        if isinstance(o, dict):
            _notify_order_status(o, enabled=enabled, init=init)
    if not init:
        db.sales_state_set("status_notify_init", datetime.now().isoformat(timespec="seconds"))


def _classify_cancellation(o: dict) -> str:
    """מסווג ביטול הזמנה: 'abandoned' (אי-תשלום) מול 'real_cancel' (חוסר מלאי/ביטול אמיתי).
    משקף את לוגיקת ה-CF worker (classify-cancellation) כדי שה-cutover ישנה רק את הצינור
    (קונקטופ→Meta ישיר) ולא את התוצאה: לא שולם ובוטל מהר/היה pending → abandoned."""
    has_pay = bool(str(o.get("transaction_id") or "").strip()) or bool(
        o.get("date_paid") or o.get("date_paid_gmt"))
    mins = -1
    try:
        cs = (o.get("date_created") or "").replace("Z", "")
        ms = (o.get("date_modified") or "").replace("Z", "")
        if cs and ms:
            mins = round((datetime.fromisoformat(ms) - datetime.fromisoformat(cs)).total_seconds() / 60)
    except Exception:  # noqa: BLE001
        mins = -1
    return "abandoned" if (not has_pay and (0 <= mins <= 30)) else "real_cancel"


def _notify_order_status(o, enabled=None, init="__fetch__", force=False):
    """שולח ללקוח template סטטוס מאושר אם הסטטוס *השתנה* (בהפצה/מוכן לאיסוף/נק' מסירה).
    משמש גם ב-job (כל 3 דק') וגם ב-webhook (מיידי). מגודר WA_SEND_STATUS_AUTO + דדופ
    פר הזמנה+סטטוס. ריצה ראשונה (init=None) רק רושמת — מונע backfill.
    ביטול (cancelled): מגודר בדגל *נפרד* WA_SEND_CANCEL_AUTO — שולח native את תבנית
    הביטול המתאימה (cart_recovery/order_cancelled_stock), מחליף את נתיב קונקטופ.
    force=True (שינוי סטטוס מפורש מהקונסולה): עוקף את שמירת ה-backfill/שינוי כדי שתמיד
    תצא התראה — הדדופ פר-סטטוס (status_sent) עדיין מונע כפילות מול ה-webhook/job."""
    num = str(o.get("number") or "")
    if not num:
        return
    st = o.get("status")
    if enabled is None:
        enabled = os.getenv("WA_SEND_STATUS_AUTO", "0") == "1"
    if init == "__fetch__":
        init = db.sales_state_get("status_notify_init")
    key = f"order_last_status:{num}"
    last = db.sales_state_get(key)
    db.sales_state_set(key, st)
    if not force and (not init or last is None or last == st):
        return                               # ריצה ראשונה / לא ידוע / ללא שינוי → דלג
    # --- ביטול הזמנה native (דגל נפרד, רדום עד cutover קונקטופ — מונע כפילות) ---
    if st == "cancelled":
        if os.getenv("WA_SEND_CANCEL_AUTO", "0").strip() != "1":
            return
        if db.sales_state_get(f"status_sent:{num}:cancelled"):
            return
        b = o.get("billing") or {}
        phone = _il_phone(b.get("phone"))
        if len(phone) < 11:
            return
        name = (b.get("first_name") or "").strip()
        cls = _classify_cancellation(o)
        try:
            import wa
            if cls == "abandoned":
                items = o.get("line_items") or []
                prod = (items[0].get("name") if items else "") or "המוצר שהזמנת"
                wa.send_cancel_template(phone, name, str(prod)[:200], "cart_recovery")
                tplname = "cart_recovery"
            else:
                wa.send_cancel_template(phone, name, num, "order_cancelled_stock")
                tplname = "order_cancelled_stock"
            db.sales_state_set(f"status_sent:{num}:cancelled", "1")
            logger.info("cancel notify %s -> %s (%s)", num, cls, tplname)
        except Exception as e:  # noqa: BLE001
            logger.warning("cancel notify send failed %s: %s", num, e)
        return
    # --- נמסרה (גם משינוי סטטוס ידני בקונסולה) → בקשת חוות-דעת native ---
    # "delivered" אינו ב-_STATUS_NOTIFY_TPL בכוונה — החוו"ד בתבנית ייעודית
    # (order_delivered_review_request), בדדופ `review_sent:{num}` משותף עם זרימת
    # Cargo-אוטומטי ולחיצת "קיבלתי" של הלקוח, גדור ב-WA_SEND_REVIEW.
    if st == "delivered":
        if os.getenv("WA_SEND_REVIEW", "0").strip() != "1":
            return
        if db.sales_state_get(f"review_sent:{num}"):
            return
        b = o.get("billing") or {}
        phone = _il_phone(b.get("phone"))
        if len(phone) < 11:
            return
        try:
            import wa
            wa.send_review_template(phone, (b.get("first_name") or "").strip(), num, "נמסרה")
            db.sales_state_set(f"review_sent:{num}", "1")
            logger.info("review notify %s (delivered manual/auto)", num)
        except Exception as e:  # noqa: BLE001
            logger.warning("review notify send failed %s: %s", num, e)
        return
    tpl = _STATUS_NOTIFY_TPL.get(st)
    if not tpl or not enabled or db.sales_state_get(f"status_sent:{num}:{st}"):
        return
    b = o.get("billing") or {}
    phone = _il_phone(b.get("phone"))
    if len(phone) < 11:
        return
    try:
        import wa
        wa.send_status_template(phone, (b.get("first_name") or "").strip(), num, tpl)
        db.sales_state_set(f"status_sent:{num}:{st}", "1")
        logger.info("status notify %s -> %s (%s)", num, st, tpl)
    except Exception as e:  # noqa: BLE001
        logger.warning("status notify send failed %s: %s", num, e)


def _cargo_delivery_sync_job():
    """סנכרון מסירת Cargo → סטטוס הזמנה (רץ על ה-worker כל 30 דק'):
    הזמנות ב-'shipping-stage' שה-Cargo סימן נמסר (status.number==3):
    • נמסרו לאחרונה (date_modified ≤ 2 ימים) → 'delivered' — מפעיל את הודעת חוות
      הדעת ללקוח (זרימה קיימת) — ואז תזמון +24ש → 'completed'.
    • נמסרו מזמן (catch-up של ישנות) → ישר 'completed', בלי להציף חוו"ד ללקוחות ישנים.
    אידמפוטנטי: ברגע ששונה הסטטוס ההזמנה יוצאת מ-shipping-stage ולא נסרקת שוב."""
    try:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        import requests as _rq
        base, k, s = _wc_creds()
        r = _rq.get(f"{base}/wp-json/wc/v3/orders",
                    params={"status": "shipping-stage", "per_page": 100,
                            "_fields": "id,number,date_modified_gmt,meta_data,billing"},
                    auth=(k, s), timeout=40)
        if not r.ok:
            return
        now_utc = datetime.utcnow()
        tz = ZoneInfo(cfg.TZ)
        for o in (r.json() or []):
            try:
                meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
                cs = _cargo_status(meta)
                if cs and int(cs.get("num") or 0) != 3:
                    # סטטוס תקוע? התוסף באתר מתעדכן רק בקרון שלו (לא אמין) — מרעננים
                    # חי מול Cargo API דרך הגשר (gm-cargo/v1/refresh, מגרסה 1.1.0).
                    # נכשל/404 (תוסף ישן) → ממשיכים עם ה-meta הקיים כמו קודם.
                    try:
                        rr = _rq.post(f"{base}/wp-json/gm-cargo/v1/refresh/{o.get('id')}",
                                      auth=_wp_app_auth(), headers={"User-Agent": _PP_UA},
                                      timeout=60)
                        if rr.ok and (rr.json() or {}).get("ok"):
                            fresh = rr.json().get("shipments") or {}
                            if fresh:
                                cs = _cargo_status({"cslfw_shipping": fresh})
                    except Exception:  # noqa: BLE001
                        pass
                if not cs or int(cs.get("num") or 0) != 3:     # 3 = נמסר
                    continue
                oid, onum = o.get("id"), o.get("number")
                # ישן/טרי לפי תאריך יצירת המשלוח — לא date_modified: הרענון החי שלנו
                # מעדכן את ההזמנה ומזיז את date_modified, כך שכל תקועה הייתה נראית
                # "טרייה" ומקבלת חוו"ד בטעות. משלוח שנוצר ≤5 ימים = מסירה טרייה.
                recent = False
                try:
                    ca = str(cs.get("created_at") or "")[:19]
                    if ca:
                        recent = (now_utc - datetime.fromisoformat(ca)).total_seconds() < 5 * 86400
                    else:
                        dmt = datetime.fromisoformat((o.get("date_modified_gmt") or "").replace("Z", ""))
                        recent = (now_utc - dmt).total_seconds() < 2 * 86400
                except Exception:  # noqa: BLE001
                    pass
                if recent:
                    pr = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                                 json={"status": "delivered"}, auth=(k, s), timeout=30)
                    if not pr.ok:
                        logger.warning("cargo-delivery delivered failed %s: %s", onum, pr.text[:120])
                        continue
                    # ⚠️ הדגל שהופך "הושלם" עתידי לסופי — הוא מה שעוצר את המעגל
                    db.sales_state_set(f"ord_delivered:{oid}", "1")
                    run_at = (datetime.now(tz) + timedelta(hours=24)).isoformat()
                    db.sched_status_add(oid, "completed", run_at, order_number=str(onum),
                                        status_label="הושלם", created_by="cargo-delivery-auto")
                    logger.info("cargo-delivery: %s -> delivered (+24h completed)", onum)
                    _tg_admin(f"📦 <b>הזמנה נמסרה</b>\n#{onum} → נמסרה (חוו\"ד ללקוח). הושלם בעוד 24ש.")
                    # אחרי cutover קונקטופ: אנחנו שולחים את template הביקורת (כל עוד
                    # קונקטופ חי הוא שולח — לכן מאחורי דגל, ברירת מחדל כבוי, בלי כפילות).
                    if (os.getenv("WA_SEND_REVIEW", "0").strip() == "1"
                            and not db.sales_state_get(f"review_sent:{onum}")):
                        try:
                            bl = o.get("billing") or {}
                            ph = _il_phone(bl.get("phone"))
                            if len(ph) >= 11:
                                import wa
                                wa.send_review_template(ph, bl.get("first_name") or "", onum, "נמסרה")
                                db.sales_state_set(f"review_sent:{onum}", "1")
                        except Exception as _e:  # noqa: BLE001
                            logger.warning("review template send failed %s: %s", onum, _e)
                else:
                    pr = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                                 json={"status": "completed"}, auth=(k, s), timeout=30)
                    if pr.ok:
                        db.sales_state_set(f"ord_delivered:{oid}", "1")
                        logger.info("cargo-delivery: %s -> completed (ישן, בלי חוו\"ד)", onum)
            except Exception as e:  # noqa: BLE001
                logger.warning("cargo-delivery order %s: %s", o.get("number"), e)
    except Exception as e:  # noqa: BLE001
        logger.warning("cargo delivery sync error: %s", e)



_MANUAL_HOLD_H = 36     # שעות שבהן אוטומציה לא נוגעת בהזמנה אחרי שינוי ידני


def _mark_manual_status(oid, status: str):
    """מסמן ששינוי הסטטוס נעשה בידי אדם. האוטומציה מכבדת את זה למשך
    _MANUAL_HOLD_H שעות — אחרת התיקון הידני נדרס תוך דקות."""
    try:
        # ⚠️ 13/10/2026: היה json.dumps — json לא מיובא ב-main (רק json_mod), השגיאה
        # נבלעה ב-except, וההגנה מעולם לא נרשמה. האוטומציה דרסה תיקונים ידניים.
        db.sales_state_set(f"ord_manual:{oid}",
                           json_mod.dumps({"at": datetime.now().isoformat(timespec="seconds"),
                                       "status": status}, ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        logger.warning("mark manual status failed for %s: %s", oid, e)


def _manual_recent(oid) -> bool:
    try:
        raw = db.sales_state_get(f"ord_manual:{oid}")
        if not raw:
            return False
        at = json_mod.loads(raw).get("at")
        return bool(at) and (datetime.now() - datetime.fromisoformat(at)).total_seconds() \
            < _MANUAL_HOLD_H * 3600
    except Exception:  # noqa: BLE001
        return False


def _advance_to_shipping(oid: int):
    """אחרי הפקת תווית Cargo — מקדם את ההזמנה ל'בשלב הפצה' (shipping-stage),
    אלא אם היא כבר בסטטוס מתקדם/סופי יותר (לא מורידים אחורה). best-effort:
    כשל כאן לעולם לא מפיל את הפקת התווית. מחזיר את הסטטוס הסופי (או None)."""
    try:
        base, k, s = _wc_creds()
        import requests as _rq
        cur = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                      params={"_fields": "id,status"}, auth=(k, s), timeout=20)
        st = (cur.json().get("status") if cur.ok else "") or ""
        # ⚠️ 'completed' אינו סטטוס סופי אצל Green Mobile — NewOrder קובע אותו
        # אוטומטית בהנפקת חשבונית (מצב מוקדם). לכן הוא **כן** מתקדם לבהפצה.
        later = {"shipping-stage", "delivered", "order-ready",
                 "tlv-pickup", "cancelled", "refunded"}
        if st in later:
            return st     # כבר בשלב הזה או מעבר לו — לא נוגעים
        # ⛔ אבל "הושלם" **שהגיע דרך מסירה** כן סופי. בלי ההבחנה הזאת נוצר מעגל
        # אין-סופי: הושלם → הפצה → נמסרה → (+24ש) הושלם → הפצה … כל 24 שעות,
        # והלקוח מקבל מייל "ההזמנה הושלמה" בכל סבב. 35 מתוך 60 ההזמנות
        # האחרונות היו בלופ (אסי, 30/07/2026 — התראה על הזמנה מלפני שבוע).
        if st == "completed" and db.sales_state_get(f"ord_delivered:{oid}"):
            return st
        # ⛔ החלטה אנושית גוברת על אוטומציה. אסי: "לפעמים לקוח מסמן 'קיבלתי'
        # בטעות ואנחנו צריכים לשנות ידנית חזרה לשלב הפצה" — אוטומציה שמתקנת
        # אותו דקה אחר כך הופכת את התיקון הידני לבלתי אפשרי.
        if _manual_recent(oid):
            logger.info("skip auto-advance for %s — שינוי ידני טרי", oid)
            return st
        r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                    json={"status": "shipping-stage"}, auth=(k, s), timeout=30)
        return (r.json().get("status") if r.ok else st)
    except Exception as e:  # noqa: BLE001
        logger.warning("auto shipping-stage failed for %s: %s", oid, e)
        return None


@app.post("/api/admin/orders/{oid}/cargo")
def admin_order_cargo(oid: int, body: CargoCreateIn, x_admin_key: Optional[str] = Header(None)):
    """יצירת משלוח Cargo להזמנה — דרך תוסף הגשר באתר (מפעיל את תוסף Cargo הרשמי)."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s_ = _wc_creds()
    auth = _wp_app_auth()
    # ⚠️ 29/09/2026 (הזמנה 52261, קיבוץ נאות מרדכי): הלקוח מילא רק ישוב, בלי רחוב.
    # Cargo דחה, והמסך הציג "ודא שתוסף הגשר מותקן" — הודעה שגויה לגמרי. ביישובים
    # קטנים וקיבוצים זה חוזר, לכן בודקים לפני הפנייה ל-Cargo ואומרים מה לתקן.
    # איסוף מנקודה (pickup) לא דורש רחוב.
    if not body.pickup:
        try:
            _o = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                         params={"_fields": "shipping,billing"}, auth=(k, s_), timeout=25).json()
            _street = ((_o.get("shipping") or {}).get("address_1")
                       or (_o.get("billing") or {}).get("address_1") or "").strip()
        except Exception:  # noqa: BLE001
            _street = "?"   # לא הצלחנו לבדוק → לא חוסמים, Cargo יחליט
        if not _street:
            raise HTTPException(400, "חסרה כתובת רחוב בהזמנה — Cargo לא יוצר משלוח בלי רחוב. "
                                     "ערוך את פרטי הלקוח (אפשר לכתוב את שם הישוב/הקיבוץ גם בשדה הרחוב) ונסה שוב.")
    r = _rq.post(f"{base}/wp-json/gm-cargo/v1/create",
                 json={"order_id": oid,
                       "shipping_type": 2 if body.pickup else 1,
                       "double_delivery": 2 if body.double else 1,
                       "force_new": bool(body.supplement)},
                 auth=auth, headers={"User-Agent": _PP_UA}, timeout=90)
    try:
        j = r.json()
        not_json = False
    except Exception:  # noqa: BLE001
        j, not_json = {}, True
    if not r.ok or not j.get("ok"):
        # ⚠️ 04/10/2026 (הזמנה 52350): "שגיאה 502" בלי שום פרט. הגשר מחזיר תמיד JSON עם
        # הודעה, אז תשובה שאינה JSON = התהליך באתר קרס באמצע הבקשה — וזה יכול לקרות
        # לפני הפנייה ל-Cargo או **אחריה**, לפני שמספר המשלוח נשמר. התוצאה לא ידועה,
        # וניסיון חוזר עיוור עלול להזמין שליח כפול. לכן: לוכדים את הגוף ומזהירים.
        # (⛔ הסטטוס "הושלם" אינו ראיה שהמשלוח נוצר — אצלנו הוא נקבע מחשבונית בקופה.)
        if not_json:
            ct = (r.headers.get("content-type") or "")[:40]
            body = re.sub(r"<[^>]+>", " ", r.text or "")
            body = re.sub(r"\s+", " ", body).strip()[:160]
            logger.warning("cargo create NON-JSON for %s: http=%s ct=%s body=%s",
                           oid, r.status_code, ct, (r.text or "")[:600])
            try:
                db.sales_state_set(f"cargo_fail:{oid}", json_mod.dumps(
                    {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "http": r.status_code,
                     "ct": ct, "body": (r.text or "")[:1500]}, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
            # ⚠️ 25/11/2026 (הזמנה 54871): הגשר מחזיר 502 + JSON כש-Cargo עצמם דוחים
            # ("Shipping provider is temporarily unavailable") — ו-Cloudflare **מחליף** גוף
            # של 502 בדף שגיאה משלו. לכן גוף לא-JSON לא בהכרח אומר קריסה. בודקים בגשר אם
            # נשמר משלוח להזמנה: אין → בטוח לנסות שוב, ואומרים את זה במפורש.
            try:
                rs = _rq.get(f"{base}/wp-json/gm-cargo/v1/shipment/{oid}", auth=auth,
                             headers={"User-Agent": _PP_UA}, timeout=30)
                sj = rs.json() if rs.ok else None
            except Exception:  # noqa: BLE001
                sj = None
            if isinstance(sj, dict) and "shipments" in sj and not sj.get("shipments"):
                raise HTTPException(502, "Cargo לא זמינים כרגע — המשלוח לא נוצר (בדקתי: אין משלוח "
                                         "רשום להזמנה). זו תקלה אצל Cargo, לא אצלנו — אפשר לנסות שוב "
                                         "בעוד כמה דקות.")
            raise HTTPException(502, f"יצירת המשלוח נכשלה באמצע (HTTP {r.status_code}). "
                                     "⚠️ ייתכן שהמשלוח בכל זאת נוצר אצל Cargo — בדוק בפורטל Cargo "
                                     "לפני ניסיון חוזר, כדי לא להזמין שליח כפול."
                                     + (f" · {body}" if body else ""))
        msg = (j.get("message") or j.get("code") or f"שגיאה {r.status_code}")
        logger.warning("cargo create failed for %s: %s %s", oid, r.status_code, str(j)[:300])
        raise HTTPException(502, f"יצירת המשלוח נכשלה: {msg}")
    out = {"ok": True, "existing": j.get("existing"), "shipments": j.get("shipments") or j.get("shipment")}
    if body.supplement:
        if j.get("existing") or "new_ids" not in j:
            # גשר ישן (<1.2.0) מחזיר את המשלוח הקיים במקום ליצור חדש — לא מעמידים פנים שנוצר
            raise HTTPException(409, "תוסף הגשר באתר ישן — משלוח השלמה דורש את Green Mobile - Cargo Bridge "
                                     "בגרסה 1.2.0. לא נוצר משלוח חדש.")
        new_ids = [str(x) for x in (j.get("new_ids") or [])]
        out["new_ids"] = new_ids
        try:
            u = _current_user()
            who = (u or {}).get("name") or "GreenOS"
            _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes", auth=(k, s_), timeout=25,
                     json={"note": f"📦 נוצר משלוח השלמה ב-Cargo ({', '.join(new_ids) or '?'}) — {who} דרך GreenOS"})
        except Exception:  # noqa: BLE001
            pass
        if new_ids:
            try:
                rl = _rq.get(f"{base}/wp-json/gm-cargo/v1/label/{oid}", params={"shipment_id": new_ids[0]},
                             auth=auth, headers={"User-Agent": _PP_UA}, timeout=60)
                if rl.ok and rl.json().get("ok"):
                    out["pdf"] = rl.json().get("pdf")
            except Exception:  # noqa: BLE001
                pass
        return out      # ⛔ בלי _advance_to_shipping — ההזמנה כבר נשלחה; לא מעירים הודעות ללקוח
    try:  # תווית — מנסים מיד; אם נכשל מחזירים בלי, אפשר לבקש שוב
        rl = _rq.get(f"{base}/wp-json/gm-cargo/v1/label/{oid}", auth=auth,
                     headers={"User-Agent": _PP_UA}, timeout=60)
        if rl.ok and rl.json().get("ok"):
            out["pdf"] = rl.json().get("pdf")
            out["status"] = _advance_to_shipping(oid)   # יש תווית → ההזמנה בשלב הפצה
    except Exception:  # noqa: BLE001
        pass
    return out


@app.get("/api/admin/orders/{oid}/cargo-label")
def admin_order_cargo_label(oid: int, shipment_id: Optional[str] = None,
                            x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import requests as _rq
    base, _, _ = _wc_creds()
    r = _rq.get(f"{base}/wp-json/gm-cargo/v1/label/{oid}", auth=_wp_app_auth(),
                params={"shipment_id": shipment_id} if shipment_id else None,
                headers={"User-Agent": _PP_UA}, timeout=60)
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        j = {}
    if not r.ok or not j.get("ok"):
        raise HTTPException(502, "התווית לא זמינה — ודא שקיים משלוח להזמנה")
    if shipment_id:   # הדפסה חוזרת של משלוח מסוים (גם השלמה) — לא נוגעים בסטטוס
        return {"ok": True, "pdf": j.get("pdf"), "status": None}
    new_status = _advance_to_shipping(oid)   # הדפסת תווית → ההזמנה בשלב הפצה
    return {"ok": True, "pdf": j.get("pdf"), "status": new_status}


# ── 🔀 שינוי אופן משלוח על הזמנה קיימת (איסוף ↔ משלוח) מתוך GreenOS ──
# WooCommerce לא שומר "סוג שיטה" נקי — כל המערכת מזהה איסוף לפי המילה "איסוף"
# בכותרת שורת המשלוח. לכן המתג = שכתוב הכותרת בלבד, עם הכותרות הקנוניות מאזור
# המשלוח (zone 1). ⚠️ **בלי לגעת בסטטוס** → מנוע השידור (scan_orders, status=processing)
# לא מתעורר. תווית Cargo נשארת לכפתור הנפרד הקיים.
_SHIP_MODES = {
    # כותרת קנונית = שיטה 4 באזור 1 (אומת 17/11). אותה שיטה גובה ₪29 מתחת ל-499 (fs_method_rules)
    "delivery":   ("flat_rate",  "משלוח (1-6 ימי עסקים) חינם בהזמנות מ-499 ש״ח", "0"),
    "delivery29": ("flat_rate",  "משלוח (1-6 ימי עסקים) חינם בהזמנות מ-499 ש״ח", "29"),
    "express":  ("flat_rate",    "משלוח באותו היום הזמנות שיתקבלו עד שעה 13:00 (ימים א׳-ה׳ , באזורי חלוקה באר שבע-חיפה)", "89"),
    "heavy":    ("flat_rate",    "משלוח כבד (1–6 ימי עסקים)", "0"),
    "pickup":   ("local_pickup", "איסוף עצמי סניפים (אנו ניצור קשר לתאום ובחירת סניף לאיסוף)", "0"),
    "tlv":      ("local_pickup", "נקודת מסירה תל אביב - מסירה למחרת ביצוע ההזמנה ימים א׳-ה׳ בין השעות 10:00-16:00 בכתובת י.ל פרץ 35 ת״א", "0"),
}


class ShippingMethodIn(BaseModel):
    mode: str
    branch: str = ""
    total: Optional[str] = None   # עלות משלוח; None=ברירת מחדל לפי המצב


@app.post("/api/admin/orders/{oid}/shipping-method")
def admin_order_shipping_method(oid: int, body: ShippingMethodIn,
                                x_admin_key: Optional[str] = Header(None)):
    """משנה את אופן המשלוח של הזמנה (איסוף↔משלוח) ע"י שכתוב כותרת שורת המשלוח
    **במקום** (לפי id, לא שורה כפולה) — **בלי לגעת בסטטוס**. לא מחייב הפרשי תשלום
    (רק מחזיר ישן↔חדש להצגה). מוסיף גארד שלא ישודר שוב + הערה פנימית."""
    _require_admin(x_admin_key)
    mode = (body.mode or "").strip().lower()
    if mode not in _SHIP_MODES:
        raise HTTPException(400, f"מצב משלוח לא מוכר: {mode}")
    method_id, title, default_cost = _SHIP_MODES[mode]
    cost = body.total if body.total is not None else default_cost
    import requests as _rq
    base, k, s = _wc_creds()
    cur = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}",
                  params={"_fields": "id,number,status,total,shipping_lines"},
                  auth=(k, s), timeout=25)
    if not cur.ok:
        raise HTTPException(502, "ההזמנה לא נמצאה")
    od = cur.json()
    old_lines = od.get("shipping_lines") or []
    old_title = (old_lines[0].get("method_title") if old_lines else "") or ""
    old_total = od.get("total") or ""
    sl = {"method_id": method_id, "method_title": title, "total": str(cost)}
    if old_lines:
        sl["id"] = old_lines[0].get("id")        # עדכון במקום (מונע שורת משלוח כפולה)
    payload = {"shipping_lines": [sl]}            # ⚠️ ללא 'status' — לא נוגעים בסטטוס!
    if mode in ("pickup", "tlv"):
        payload["meta_data"] = [{"key": "_gm_pickup_branch", "value": body.branch or ""}]
    r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}", json=payload, auth=(k, s), timeout=30)
    if not r.ok:
        logger.warning("shipping-method change failed %s: %s %s", oid, r.status_code, r.text[:300])
        raise HTTPException(502, "עדכון אופן המשלוח נכשל")
    nj = r.json()
    number = str(nj.get("number") or od.get("number") or oid)
    # גארד שידור: רק ב**איסוף עצמי** (אין משלוח לשדר להעברה) מסמנים "לא לשדר". בשינוי
    # לשיטת *משלוח* (רגיל/אקספרס/קרגו) — לא נוגעים בדגל! אחרת הזמנת משלוח שאופן המשלוח
    # שלה שונה נחסמה בטעות משידור לגיטימי (באג 48532, 09/07: bcast=None אך הדגל דלוק →
    # הפולר דילג, אין העברה, אין סניף).
    if mode in ("pickup", "tlv"):
        try:
            db.sales_state_set(f"auto_tr_bcast:{number}", "1")
        except Exception:  # noqa: BLE001
            pass
    try:                                          # הערה פנימית בהזמנה
        _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": f"אופן משלוח שונה ל: {title} (דרך GreenOS)",
                       "customer_note": False}, auth=(k, s), timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "mode": mode, "method_title": title,
            "old_title": old_title, "old_total": old_total,
            "new_total": nj.get("total") or old_total,
            "status": nj.get("status"), "status_unchanged": True}


class OrderNoteIn(BaseModel):
    note: str
    customer_note: bool = False


@app.post("/api/admin/orders/{oid}/note")
def admin_order_note(oid: int, body: OrderNoteIn, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import requests as _rq
    if not (body.note or "").strip():
        raise HTTPException(400, "הערה ריקה")
    base, k, s = _wc_creds()
    r = _rq.post(f"{base}/wp-json/wc/v3/orders/{oid}/notes",
                 json={"note": body.note.strip(), "customer_note": bool(body.customer_note)},
                 auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(502, "הוספת ההערה נכשלה")
    return {"ok": True}


class CustomerEditIn(BaseModel):
    first_name: str = ""
    last_name: str = ""
    phone: str = ""
    email: str = ""
    address_1: str = ""          # כתובת חיוב
    # ⚠️ address_2 מחזיק לא פעם את **מספר הבית** ולא רק דירה/כניסה (הזמנה 50883:
    # address_1="סמטת המסילות", address_2="316/7"). בלעדיו הכתובת חסרה מספר בית
    # והמשלוח לא ניתן למסירה. (אסי, 19/08/2026)
    address_2: str = ""
    city: str = ""               # עיר חיוב
    # כתובת משלוח נפרדת (אופציונלי). אם ship_same=True או שלא נשלחה כתובת משלוח →
    # המשלוח מועתק מהחיוב (התנהגות קודמת, תאימות לאחור).
    ship_same: bool = False
    ship_first_name: str = ""
    ship_last_name: str = ""
    ship_address_1: str = ""
    ship_address_2: str = ""
    ship_city: str = ""


@app.post("/api/admin/orders/{oid}/customer")
def admin_order_customer(oid: int, body: CustomerEditIn,
                         x_admin_key: Optional[str] = Header(None)):
    """עריכת פרטי הלקוח בהזמנה (שם/טלפון/אימייל/כתובת חיוב) + כתובת משלוח נפרדת."""
    _require_admin(x_admin_key)
    import requests as _rq
    base, k, s = _wc_creds()
    fn = (body.first_name or "").strip()
    ln = (body.last_name or "").strip()
    billing = {"first_name": fn, "last_name": ln, "phone": (body.phone or "").strip(),
               "email": (body.email or "").strip(), "address_1": (body.address_1 or "").strip(),
               "address_2": (body.address_2 or "").strip(),
               "city": (body.city or "").strip()}
    s_addr = (body.ship_address_1 or "").strip()
    s_city = (body.ship_city or "").strip()
    if body.ship_same or (not s_addr and not s_city):
        # משלוח = חיוב (ברירת מחדל / תאימות לאחור)
        shipping = {"first_name": fn, "last_name": ln,
                    "address_1": billing["address_1"],
                    "address_2": billing["address_2"], "city": billing["city"]}
    else:
        shipping = {"first_name": (body.ship_first_name or "").strip() or fn,
                    "last_name": (body.ship_last_name or "").strip() or ln,
                    "address_1": s_addr,
                    "address_2": (body.ship_address_2 or "").strip(), "city": s_city}
    r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                json={"billing": billing, "shipping": shipping}, auth=(k, s), timeout=45)
    if not r.ok:
        raise HTTPException(502, f"עדכון פרטי הלקוח נכשל ({r.status_code}: {r.text[:150]})")
    o = r.json()
    return {"ok": True, "billing": o.get("billing", {}), "shipping": o.get("shipping", {})}


# ── Stock Watch: הרשמת לקוח לעדכון "חזר למלאי" (יסוד משותף לבוט/אורי/קונסולה) ──
class StockWatchAddIn(BaseModel):
    phone: str
    name: str = ""
    sku: str = ""              # מק"ט הוריאציה (בדרך כלל = neworder_id)
    neworder_id: int = 0       # אם כבר ידוע — מדלגים על החיפוש
    product_name: str = ""
    product_url: str = ""
    color: str = ""            # רמז צבע — לפתרון SKU של הוריאציה שאזלה בצד-שרת
    size: str = ""             # רמז מידה/נפח — כנ"ל
    notes: str = ""
    notify: bool = True        # לשלוח ללקוח אישור הרשמה


def _resolve_product_id(url: str = "", name: str = "") -> Optional[int]:
    """slug מתוך permalink → product_id; fallback חיפוש WC לפי שם. דטרמיניסטי, צד-שרת
    (יש כאן WC creds, בניגוד לסביבת אורי). ה-url יכול להיות tinyurl — אז ה-slug ייכשל
    בשקט וניפול לחיפוש לפי שם."""
    creds = _wc_creds()
    if not creds:
        return None
    base, k, s = creds
    import requests as _rq
    from urllib.parse import urlsplit
    slug = ""
    if url:
        path = urlsplit(url).path.rstrip("/")
        if path and "/" in path:
            slug = path.split("/")[-1]
    if slug:
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products", params={"slug": slug},
                        auth=(k, s), timeout=15)
            arr = r.json() if r.ok else []
            if arr:
                return int(arr[0]["id"])
        except Exception:  # noqa: BLE001
            pass
    if name:
        try:
            r = _rq.get(base + "/wp-json/wc/v3/products",
                        params={"search": name, "per_page": 5, "status": "publish"},
                        auth=(k, s), timeout=20)
            arr = [p for p in (r.json() if r.ok else []) if p.get("type") != "grouped"]
            if arr:
                return int(arr[0]["id"])
        except Exception:  # noqa: BLE001
            pass
    return None


_COLOR_ALIASES = {
    "בורדו": "אדום", "יין": "אדום", "דובדבן": "אדום", "צ'רי": "אדום", "צ׳רי": "אדום", "red": "אדום",
    "cherry": "אדום", "burgundy": "אדום", "wine": "אדום", "crimson": "אדום",
    "black": "שחור", "obsidian": "שחור", "graphite": "שחור", "midnight": "שחור",
    "white": "לבן", "cream": "לבן", "blue": "כחול", "navy": "כחול", "תכלת": "כחול", "green": "ירוק",
    "mint": "ירוק", "silver": "כסוף", "כסף": "כסוף", "gray": "אפור", "grey": "אפור", "gold": "זהב",
    "purple": "סגול", "lavender": "סגול", "violet": "סגול", "pink": "ורוד", "orange": "כתום",
    "yellow": "צהוב", "titanium": "טיטניום",
}


def _match_oos_variation(product_id: int, color: str = "", size: str = "",
                         name: str = "") -> Optional[dict]:
    """בוחר את הוריאציה שאזלה (stock!=instock) הכי-תואמת לרמזים. הרמזים נאספים מצבע/מידה
    *וגם משם המוצר* (כי ה-uri-bridge הישן מטמיע את הצבע/נפח בתוך שם המוצר, למשל
    'Google Pixel Watch 4 45mm Obsidian'). ניקוד לפי כמה אסימוני-רמז מופיעים בתכונות
    הוריאציה; מילות-דגם גנריות (Google/Pixel/Watch) ממילא לא נמצאות בערכי-התכונה אז הן
    לא מטות. OOS יחיד → נבחר בלי ספק. אם שום רמז לא תאם וריבוי OOS → None (לא מנחשים)."""
    import re as _re3
    vs = bot_get_variations(product_id) or []
    oos = [v for v in vs if v.get("stock") != "instock"]
    if not oos:
        return None
    if len(oos) == 1:
        return oos[0]
    hint = " ".join([color or "", size or "", name or ""]).lower()
    toks = {t for t in _re3.split(r"[\s,/|\-—.:]+", hint) if len(t) >= 2}
    # שמות צבע שהלקוח/אלה כותבים ≠ שם הצבע באתר (POCO F9 Ultra 18/10: "בורדו" מול "אדום")
    toks |= {_COLOR_ALIASES[t] for t in toks if t in _COLOR_ALIASES}

    def _blob(v):
        b = " ".join([str(v.get("color") or ""), str(v.get("storage") or ""),
                      " ".join(str(x) for x in (v.get("attrs_disp") or {}).values()),
                      " ".join(str(x) for x in (v.get("attrs") or {}).values())]).lower()
        return b, b.replace(" ", "")

    best, best_score, tie = None, 0, False
    for v in oos:
        b, bns = _blob(v)
        score = sum(1 for t in toks if t in b or t.replace(" ", "") in bns)
        if score > best_score:
            best, best_score, tie = v, score, False
        elif score == best_score and score > 0:
            tie = True                   # שתי וריאציות תואמות באותה מידה — לא מנחשים
    if best and best_score > 0 and not tie:
        return best
    return None                          # שום רמז לא תאם / תיקו — עמום מדי, להיכשל בבירור


def _no_sku_by_model_color(names: list, v: dict) -> str:
    """וריאציה בלי מק"ט באתר (WC לא מרשה אותו מק"ט על רשמי+מקביל, ובקופה יש מק"ט אחד לצבע —
    היבואן מפורט ברמת הסידורי). מחפשים בקופה לפי הדגם (מילים לטיניות מהשם) ומסננים לפי הצבע
    (כולל כינויים: אדום↔Cherry/Red/Burgundy). מחזיר מק"ט רק אם יש התאמה יחידה."""
    import re as _re4
    color = str(v.get("color") or "").strip().lower()
    disp = " ".join(str(x) for x in (v.get("attrs_disp") or {}).values()).lower()
    col_words = {color} | {k for k, val in _COLOR_ALIASES.items() if val == color} if color else set()
    storage = _re4.sub(r"\s", "", str(v.get("storage") or "")).lower()
    for nm in names:
        words = [w for w in _re4.findall(r"[A-Za-z0-9+]+", nm or "") if w.lower() not in ("5g", "4g", "lte")]
        for n in range(len(words), 1, -1):
            q = " ".join(words[:n])
            try:
                prods = poller.client().get_products(search=q) or []
            except Exception:  # noqa: BLE001
                prods = []
            hits = [p for p in prods
                    if (not col_words or any(cw and cw in (p.get("name") or "").lower() for cw in col_words))
                    and (not storage or storage in _re4.sub(r"\s", "", (p.get("name") or "")).lower())]
            if len(hits) == 1:
                logger.info("stock-watch: no WC sku for %s (%s) -> NewOrder %s by '%s'",
                            v.get("id"), disp, hits[0].get("id"), q)
                return str(hits[0].get("id"))
            if hits:
                return ""        # כמה כרטיסים תואמים — לא מנחשים
    return ""


def _stock_watch_add(body: StockWatchAddIn):
    """לוגיקת ההרשמה ל-Stock Watcher (משותפת לאדמין/בריג'/בוט): מזהה מוצר
    (SKU→neworder_id דרך NewOrder) → רושם ב-watcher → שולח אישור ללקוח.
    אם לא ניתן SKU/neworder_id — פותר את הוריאציה שאזלה בצד-שרת מ-url/שם + צבע/מידה."""
    import requests as _rq
    phone = _il_phone(body.phone)
    if len(phone) < 11:
        raise HTTPException(400, "טלפון לא תקין")
    no_id = int(body.neworder_id or 0)
    pname = (body.product_name or "").strip()
    sku = (body.sku or "").strip()
    # ── פתרון SKU דטרמיניסטי בצד-שרת (כשאורי לא הצליח להשיג מק"ט) ──
    if not no_id and not sku:
        pid = _resolve_product_id((body.product_url or "").strip(), pname)
        if not pid:
            raise HTTPException(404, "לא מצאתי את המוצר באתר (בדוק שם/קישור)")
        v = _match_oos_variation(pid, (body.color or "").strip(), (body.size or "").strip(),
                                 f"{pname} {body.notes or ''}")
        if not v:
            oos_names = [" · ".join(str(x) for x in (o.get("attrs_disp") or {}).values())
                         for o in (bot_get_variations(pid) or []) if o.get("stock") != "instock"]
            raise HTTPException(409, "לא הצלחתי לזהות חד-משמעית איזו וריאציה אזלה — ציין צבע/מידה"
                                + (f" (אזלו: {', '.join(oos_names)})" if oos_names else ""))
        sku = str(v.get("sku") or "").strip()
        vname = " · ".join(str(x) for x in (v.get("attrs_disp") or {}).values())
        if not pname:
            pname = (body.product_name or "").strip()
        logger.info("stock-watch resolved variant: pid=%s color=%s size=%s -> sku=%s",
                    pid, body.color, body.size, sku)
        if not sku:
            wc_name = ""
            try:
                _b, _k, _s = _wc_creds()
                _r = _rq.get(f"{_b}/wp-json/wc/v3/products/{int(pid)}", params={"_fields": "name"},
                             auth=(_k, _s), timeout=15)
                wc_name = (_r.json() or {}).get("name") or "" if _r.ok else ""
            except Exception:  # noqa: BLE001
                pass
            sku = _no_sku_by_model_color([pname, wc_name], v)
        if not sku:
            raise HTTPException(422, f"הוריאציה \"{vname}\" ללא מק\"ט באתר ולא נמצא כרטיס יחיד בקופה לדגם+צבע — צריך לחבר מק\"ט")
    if not no_id:
        if not sku:
            raise HTTPException(400, "צריך SKU או neworder_id")
        try:
            prods = poller.client().get_products(search=sku) or []
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"חיפוש NewOrder נכשל: {e}")
        match = next((p for p in prods if str(p.get("id")) == sku or str(p.get("barcode")) == sku),
                     prods[0] if prods else None)
        if not match:
            raise HTTPException(404, f"המק\"ט {sku} לא נמצא ב-NewOrder")
        no_id = int(match.get("id"))
        if not pname:
            pname = match.get("name") or sku
    if not pname:
        pname = f"מוצר {no_id}"
    tok = os.getenv("STOCK_WATCHER_TOKEN", "").strip()
    swurl = os.getenv("STOCK_WATCHER_URL", "https://uri-stock-watcher.onrender.com").rstrip("/")
    if not tok:
        raise HTTPException(502, "STOCK_WATCHER_TOKEN לא מוגדר")
    # שם הלקוח: אם הקורא (אורי/בוט) לא העביר שם אמיתי — משלימים משם איש הקשר בוואטסאפ,
    # כדי שלא יירשם "לקוח/ה" גנרי ברשימת המעקב (id 11 Amitai נרשם בלי שם).
    name = (body.name or "").strip()
    import re as _re_nm
    # ג'יבריש/אמוג'י (אין אות עברית/לטינית/ספרה) — אורי תפס פעם "👍" כשם (24/06). מתעלמים.
    _junk = bool(name) and not _re_nm.search(r"[A-Za-zא-ת0-9]", name)
    if not name or _junk or name in ("לקוח", "לקוח/ה"):
        try:
            c = db.wa_contact_get(phone)
            cn = (c.get("name") or "").strip() if c else ""
            if cn:
                name = cn
            elif _junk:
                name = ""        # לא לשמור אמוג'י גם אם אין איש קשר
        except Exception:  # noqa: BLE001
            pass
    name = name or "לקוח/ה"
    try:
        r = _rq.post(f"{swurl}/watch",
                     headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                     json={"customer_phone": phone, "customer_name": name, "neworder_id": no_id,
                           "product_name": pname, "product_url": (body.product_url or "").strip(),
                           "notes": (body.notes or "").strip()}, timeout=40)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"רישום ב-Stock Watcher נכשל: {e}")
    if r.status_code not in (200, 201):
        raise HTTPException(502, f"רישום ב-Stock Watcher נכשל ({r.status_code}: {r.text[:150]})")
    watch = r.json() if r.text else {}
    sent = False
    if body.notify:
        try:
            import wa
            greet = f"היי {name} 🙂" if name and name != "לקוח/ה" else "היי 🙂"
            wa.send_text(phone, f"{greet}\nרשמתי אותך לעדכון אוטומטי — ברגע ש*{pname}* "
                                "חוזר למלאי, תקבל ממני הודעה. שיהיה יום מצוין!")
            sent = True
        except Exception as e:  # noqa: BLE001
            logger.warning("stock-watch confirm send failed for %s: %s", phone, e)
    logger.info("stock-watch add: %s -> %s (neworder %s, watch %s)", phone, pname, no_id, watch.get("id"))
    return {"ok": True, "watch_id": watch.get("id"), "neworder_id": no_id,
            "product_name": pname, "confirmation_sent": sent}


@app.post("/api/admin/stock-watch/{watch_id}/close")
def stock_watch_close(watch_id: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)   # ⛔ 22/11/26: היה פתוח לגמרי — תוקף מחק רישומי המתנה
    """סגירת רישום ברשימת ההמתנה (הלקוח כבר עודכן ידנית / לא רלוונטי) — כדי שלא תצא לו
    הודעת "חזר למלאי" כפולה כשהמלאי ייקלט בקופה. (19/10/2026: אורן, POCO F9 Ultra)"""
    import requests as _rq
    tok = os.getenv("STOCK_WATCHER_TOKEN", "").strip()
    swurl = os.getenv("STOCK_WATCHER_URL", "https://uri-stock-watcher.onrender.com").rstrip("/")
    if not tok:
        raise HTTPException(502, "STOCK_WATCHER_TOKEN לא מוגדר")
    r = _rq.delete(f"{swurl}/watches/{int(watch_id)}", headers={"Authorization": f"Bearer {tok}"}, timeout=30)
    if not r.ok:
        raise HTTPException(502, f"Stock Watcher: {r.status_code} {r.text[:150]}")
    return r.json()


@app.post("/api/admin/stock-watch/add")
def admin_stock_watch_add(body: StockWatchAddIn, x_admin_key: Optional[str] = Header(None)):
    """הרשמת לקוח ל-Stock Watcher מהקונסולה (admin-key)."""
    _require_admin(x_admin_key)
    return _stock_watch_add(body)


@app.post("/api/uri-bridge/stock-watch")
def bridge_stock_watch(body: StockWatchAddIn, x_bridge_key: Optional[str] = Header(None)):
    """הרשמת לקוח ל-Stock Watcher מאורי/הבוט (bridge-key)."""
    _require_bridge(x_bridge_key)
    return _stock_watch_add(body)


# ── תשלום כללי (ללא הזמנת WC): קישור PayPlus חופשי מהמגירה ──
class PayQuick(BaseModel):
    desc: str
    amount: float
    name: str = ""
    phone: str = ""
    email: str = ""
    installments: int = 1


@app.post("/api/admin/pay/standalone")
def pay_standalone(body: PayQuick, x_admin_key: Optional[str] = Header(None)):
    """קישור תשלום PayPlus לפריט/שירות כללי — בלי הזמנת WooCommerce."""
    _require_admin(x_admin_key)
    desc = (body.desc or "").strip()
    if not desc or float(body.amount or 0) <= 0:
        raise HTTPException(400, "חסר תיאור או סכום")
    pp = _payplus_link(float(body.amount), f"כללי: {desc[:40]}",
                       {"name": body.name, "phone": body.phone, "email": body.email},
                       payments=body.installments)
    db.sales_state_set(f"payplus_pru:{pp['pru']}", "standalone")
    db.pay_link_add(pp["pru"], desc, float(body.amount), body.name, body.phone)
    return {"pay_link": pp["link"], "pru": pp["pru"],
            "amount": float(body.amount), "desc": desc}


@app.get("/api/admin/pay/status/{pru}")
def pay_standalone_status(pru: str, x_admin_key: Optional[str] = Header(None)):
    """מצב תשלום של קישור כללי — polling מה-frontend בזמן שה-iframe פתוח."""
    _require_admin(x_admin_key)
    v = _payplus_ipn_check(pru)
    if not v:
        # ⚠️ IPN שותק אינו "לא שולם". מאמתים מול דוח העסקאות לפי הסכום שנרשם
        # לקישור — אחרת מעקב אוטומטי מפספס תשלומים שנקלטו (אסי, 30/07/2026).
        try:
            amt = float((db.pay_link_get(pru) or {}).get("amount") or 0)
        except Exception:  # noqa: BLE001
            amt = 0.0
        v = _pp_tx_by_amount(pru, amt) if amt > 0 else None
        if not v:
            return {"paid": False}
        logger.info("pay/status %s: אומת מדוח PayPlus (IPN שתק)", pru)
        return {"paid": True, "via": "report", **v}
    f = _pp_tx_fields(v)
    _xo = db.sales_state_get(f"payplus_pru:{pru}") or ""
    if _xo.startswith("orderx:"):          # קישור נוסף להזמנה — גם הערה בהזמנה
        _order_xpay_paid(int(_xo.split(":", 1)[1]), pru, f)
    else:
        db.pay_link_mark_paid(pru, f.get("tx"), f.get("approval"), f.get("four_digits"), f.get("brand"))
    return {"paid": True, "tx": f.get("tx"), "approval": f.get("approval"),
            "four_digits": f.get("four_digits"), "brand": f.get("brand")}


@app.get("/api/admin/pay/links")
def pay_links(q: str = "", x_admin_key: Optional[str] = Header(None)):
    """קונסולת התשלומים המהירים — קישורים ידניים עם סטטוס/אישור/4 ספרות וחיפוש."""
    _require_admin(x_admin_key)
    return {"links": db.pay_links_list(q)}


# ── /pay: עמוד נחיתה ציבורי לכפתור התשלום הקבוע בתבנית הוואטסאפ ──
# ConnectOp לא מעבירים פרמטר כפתור דינמי, לכן הכפתור בתבנית מוביל לכאן —
# הלקוח מקליד את מספר ההזמנה (שמופיע בגוף ההודעה) ומועבר לדף PayPlus שלו.
_PAY_HITS: dict = {}   # rate-limit פשוט בזיכרון: ip -> [timestamps]


def _pay_rate_ok(ip: str) -> bool:
    import time as _t
    now = _t.time()
    hits = [t for t in _PAY_HITS.get(ip, []) if now - t < 60]
    hits.append(now)
    _PAY_HITS[ip] = hits
    if len(_PAY_HITS) > 2000:
        _PAY_HITS.clear()
    return len(hits) <= 10


@app.get("/pay")
def pay_landing(err: str = ""):
    from fastapi.responses import HTMLResponse
    msg = ('<div style="color:#dc2626;font-size:13.5px;margin-bottom:10px">'
           'לא נמצאה הזמנה פתוחה עם המספר הזה — בדקו את המספר או דברו איתנו בוואטסאפ</div>') if err else ""
    return HTMLResponse(f"""<!doctype html><html dir="rtl" lang="he"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>תשלום מאובטח — גרין מובייל</title></head>
<body style="margin:0;font-family:-apple-system,Segoe UI,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f0f4f1">
<form method="get" action="/pay/go" style="background:#fff;border-radius:18px;padding:30px 26px;box-shadow:0 8px 30px rgba(0,0,0,.10);text-align:center;width:min(340px,88vw)">
  <div style="font-size:34px">💚</div>
  <h2 style="margin:8px 0 4px;color:#1f2937;font-size:20px">תשלום מאובטח</h2>
  <div style="color:#6b7280;font-size:13.5px;margin-bottom:16px">הקלידו את מספר ההזמנה שקיבלתם בהודעה</div>
  {msg}
  <input name="order" inputmode="numeric" pattern="[0-9]*" required autofocus placeholder="מספר הזמנה"
    style="width:100%;box-sizing:border-box;text-align:center;font-size:22px;letter-spacing:2px;padding:12px;border-radius:12px;border:1.5px solid #d1d5db;outline-color:#16a34a">
  <button type="submit" style="width:100%;margin-top:12px;padding:13px;border:0;border-radius:12px;background:#16a34a;color:#fff;font-size:16px;font-weight:600;cursor:pointer">המשך לתשלום 💳</button>
  <div style="color:#9ca3af;font-size:11px;margin-top:12px">התשלום מתבצע בדף מאובטח של PayPlus · גרין מובייל</div>
</form></body></html>""")


@app.get("/pay/go")
def pay_go(order: str = "", pru: str = "", request: Request = None):
    """מאתר את קישור PayPlus ומעביר אליו. כפתור התבנית מעביר PRU (uuid) → הפניה ישירה
    לדף PayPlus; מספר הזמנה (ספרות) → חיפוש ההזמנה ב-WC (רק הזמנות GreenOS פתוחות)."""
    import requests as _rq
    from fastapi.responses import RedirectResponse
    ip = _client_ip(request) if request else ""
    if not _pay_rate_ok(ip):
        raise HTTPException(429, "יותר מדי ניסיונות — נסו שוב בעוד דקה")
    # כפתור התבנית (payment_link) מעביר את ה-PRU של PayPlus כסיומת ל-URL — uuid עם
    # מקפים. זיהוי PRU → הפניה ישירה לדף התשלום (גם לתשלום כללי בלי הזמנת WC).
    cand = (pru or order or "").strip()
    if cand and "-" in cand and 20 <= len(cand) <= 80 and all(c.isalnum() or c == "-" for c in cand):
        return RedirectResponse(f"https://payments.payplus.co.il/{cand}"
                                "?utm_source=GreenOS&utm_medium=wa-btn", status_code=302)
    oid = "".join(ch for ch in (order or "") if ch.isdigit())
    creds = _wc_creds()
    if not (oid and creds):
        return RedirectResponse("/pay?err=1", status_code=302)
    base, k, s = creds
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/orders/{oid}", auth=(k, s), timeout=25)
        if r.ok:
            o = r.json()
            meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
            link = meta.get("greenos_payplus_link") or ""
            # רק הזמנות שלנו שעדיין ממתינות לתשלום — בלי לחשוף דפי תשלום של אחרים
            if link and meta.get("greenos_source") and o.get("status") == "pending":
                return RedirectResponse(link, status_code=302)
    except Exception as e:  # noqa: BLE001
        logger.warning("pay lookup failed for %s: %s", oid, e)
    return RedirectResponse("/pay?err=1", status_code=302)


@app.get("/pay-done")
def pay_done(ok: str = "1"):
    """עמוד הנחיתה בסיום תשלום — נטען בתוך ה-iframe ב-GreenOS ומאותת להורה."""
    from fastapi.responses import HTMLResponse
    good = str(ok) == "1"
    icon = "✓" if good else "✕"
    color = "#16a34a" if good else "#dc2626"
    msg = "התשלום התקבל בהצלחה" if good else "התשלום לא הושלם"
    sub = "אפשר לסגור את החלון — ההזמנה מתעדכנת" if good else "אפשר לנסות שוב או לשלוח קישור ללקוח"
    return HTMLResponse(f"""<!doctype html><html dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GreenOS</title></head>
<body style="margin:0;font-family:-apple-system,Segoe UI,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f4f6f8">
<div style="text-align:center;padding:30px">
  <div style="width:74px;height:74px;border-radius:50%;background:{color};color:#fff;font-size:38px;line-height:74px;margin:0 auto 14px">{icon}</div>
  <h2 style="margin:0 0 6px;color:#1f2937">{msg}</h2>
  <div style="color:#6b7280;font-size:14px">{sub}</div>
</div>
<script>try{{ (window.parent!==window?window.parent:window.opener||{{postMessage:function(){{}}}}).postMessage({{type:'payplus-done',ok:{str(good).lower()}}},'*'); }}catch(e){{}}</script>
</body></html>""")


# tokens באנגלית ב-URL של ה-curl (1com שומר ASCII בלבד באמינות + ללא בעיות קידוד),
# וכאן ממפים לתווית עברית לתצוגה בפופאפ. נתיב היררכי נבנה ב-db.pbx_call_upsert.
_PBX_ROUTE_LABELS = {
    "city": "סיטי", "star": "סטאר", "ganhair": "גן העיר", "orders": "הזמנות",
    "adhalom": "עד הלום", "shop": "חנות", "lab": "מעבדה",
    "order_new": "הזמנה חדשה", "order_exist": "הזמנה קיימת", "wa": "וואטסאפ",
}
# ── מיפוי ניתוב לפופאפ החי (נתפס חי 24/06) ──
# סניף מ-CHANNELS: תור (queue id ב-appdata) / huntlist / חיוג ישיר לשלוחה.
_PBX_QUEUE_LABELS = {"18058": "הזמנות", "18078": "סיטי"}
# המספרים שלנו (DID) — לא להציג כ"מתקשר" בפופאפ (אחרת השיחה מופיעה גם ככרטיס של המספר שלנו)
_PBX_OWN_DIGITS = {("".join(c for c in n if c.isdigit())[-9:])
                   for n in ((os.getenv("PBX_OWN_NUMBERS") or "089477402,089350202,0733656401").split(","))
                   if n.strip()}
_PBX_EXT_BRANCH = {"203": "סטאר", "201": "גן העיר"}   # חיוג ישיר → סניף
# תת-מחלקה מ-simplecdrs.sc_calleridname (ה-CID-alter; השם שמופיע על הטלפון).
_PBX_SUB_DEPTS = {"חדשה", "קיימת", "חנות", "מעבדה"}
# כשהסניף עוד לא נגזר מ-CHANNELS, שם חד-משמעי מסגיר אותו (חנות/מעבדה דו-משמעי).
_PBX_NAME_BRANCH = {"חדשה": "הזמנות", "קיימת": "הזמנות"}
# מטמוני פופאפ + מילוי-רקע (כדי ש-/live לא ייחסם על WC/simplecdrs האיטיים)
_PBX_IDENT: dict = {}     # intl  -> (ts, {name,orders,order_number,items})
_PBX_TAG: dict = {}       # local -> (ts, {name,who})
_PBX_INFLIGHT: set = set()
_NO_CUST_CACHE: dict = {}  # digits9 -> (ts, cust|None) — לקוח NewOrder לפי טלפון
_NO_NAME_MAP: dict = {"ts": 0.0, "map": {}, "building": False}  # טלפון9→שם, לזיהוי רשימת ההיסטוריה


def _neworder_name_map() -> dict:
    """מפת טלפון(9 ספרות)→שם מכל לקוחות הקופה, cached ~2ש', נבנית ברקע (לא חוסם).
    ריקה בטעינה ראשונה (נבנית), זמינה בטעינה הבאה — לזיהוי הרשימה בלי קריאה פר-שורה."""
    import time as _t
    m = _NO_NAME_MAP
    if (_t.time() - m["ts"]) > 7200 and not m["building"]:
        m["building"] = True

        def _build():
            mp = {}
            try:
                import poller
                cli = poller.client()
                page = 1
                while page <= 80:   # תקרת בטיחות (~40k לקוחות)
                    res = cli.get_customers(page_size=500, page_num=page)
                    rows = res if isinstance(res, list) else (res.get("data") or res.get("customers") or [])
                    if not rows:
                        break
                    for r in rows:
                        nm = (r.get("name") or "").strip()
                        if not nm or nm in (".", "-", "..", "מזדמן"):
                            continue
                        cd = r.get("contactDetails") or {}
                        for ph in (cd.get("phoneNumber1"), cd.get("phoneNumber2")):
                            d9 = "".join(c for c in str(ph or "") if c.isdigit())[-9:]
                            if len(d9) == 9 and d9 not in mp:
                                mp[d9] = nm
                    if len(rows) < 500:
                        break
                    page += 1
                _NO_NAME_MAP["map"] = mp
                _NO_NAME_MAP["ts"] = _t.time()
                logger.info("neworder name map built: %d phones", len(mp))
            except Exception as e:  # noqa: BLE001
                logger.warning("neworder name map build failed: %s", e)
            finally:
                _NO_NAME_MAP["building"] = False

        import threading
        threading.Thread(target=_build, daemon=True).start()
    return m["map"]


def _neworder_customer(phone: str):
    """לקוח NewOrder (קופה) לפי טלפון — שם כפי שנשמר בקופה + רכישה אחרונה + יתרה.
    שכבת זיהוי שנייה (אחרי הזמנת WC, לפני וואטסאפ). מטמון 10 דק'. None אם אין."""
    import time as _t
    d9 = "".join(c for c in str(phone or "") if c.isdigit())[-9:]
    if not d9:
        return None
    hit = _NO_CUST_CACHE.get(d9)
    if hit and (_t.time() - hit[0]) < 600:
        return hit[1]
    cust = None
    try:
        import poller
        res = poller.client().get_customers(search="0" + d9)
        rows = res if isinstance(res, list) else (res.get("data") or res.get("customers") or [])
        for r in rows:
            cd = r.get("contactDetails") or {}
            phd = "".join(c for c in (str(cd.get("phoneNumber1") or "") + str(cd.get("phoneNumber2") or "")) if c.isdigit())
            if d9 in phd:
                cust = {"id": r.get("id"), "name": (r.get("name") or "").strip(),
                        "last_purchase": r.get("lastPurchase") or "",
                        "balance": r.get("balance"),
                        "city": (cd.get("city") or "").strip(),
                        "email": (cd.get("email") or "").strip()}
                break
    except Exception as e:  # noqa: BLE001
        logger.warning("neworder customer lookup failed: %s", e)
    _NO_CUST_CACHE[d9] = (_t.time(), cust)
    return cust


@app.get("/api/pbx/call")
def pbx_call(phone: str = "", key: str = "", dir: str = "", uid: str = "",
             name: str = "", route: str = "", new: str = ""):
    """Webhook ממרכזיית 1com (Recover an URL using Curl) — מזהה לקוח לפי מספר המתקשר,
    מתעד את השיחה (כולל היעד route — סיטי/מעבדה...), ומחזיר טקסט קצר לתצוגה על צג הנציג.
    new=1 (curl הכניסה) = תחילת שיחה → שורה חדשה תמיד (חיוג חוזר לא מתמזג לשיחה קודמת)."""
    from fastapi.responses import PlainTextResponse
    import wa
    pbx_key = os.getenv("PBX_KEY", "").strip()
    if pbx_key and key != pbx_key:
        raise HTTPException(403, "bad key")
    force_new = str(new or "").strip().lower() in ("1", "true", "yes", "on")
    route = _PBX_ROUTE_LABELS.get((route or "").strip().lower(), (route or "").strip())
    import re as _re
    raw = _re.sub(r"\D", "", phone or "")
    intl = _il_phone(raw)
    orders, last_status, wc_name, order_number, items = [], "", "", "", ""
    try:
        orders = wa._wc_orders_by_phone(intl) or []
        if orders:
            last_status = orders[0].get("status") or ""
            wc_name = (orders[0].get("name") or "").strip()   # שם החיוב — האמין ביותר
            order_number = str(orders[0].get("number") or "")
            items = ", ".join(orders[0].get("items") or [])
    except Exception:  # noqa: BLE001
        pass
    cname = wc_name
    if not cname:                                              # נפילה לשם וואטסאפ
        try:
            c = db.wa_contact_get(intl) or (db.wa_contact_get(raw) if raw != intl else None) or {}
            cname = (c.get("name") or "").strip()
        except Exception:  # noqa: BLE001
            pass
    n = len(orders)
    if cname:
        label = cname + (f" · {n} הזמנות" if n else "")
    elif n:
        label = f"לקוח · {n} הזמנות"
    else:
        label = ""   # לא מזוהה — המרכזייה תציג את המספר הגולמי
    try:
        _id, _new = db.pbx_call_upsert(intl, dir or "in", uid, cname, n, last_status,
                                       route=route, order_number=order_number, items=items,
                                       force_new=force_new)
    except Exception as e:  # noqa: BLE001
        _new = True
        logger.warning("pbx call log failed: %s", e)
    logger.info("pbx call %s (%s, route=%s) -> matched=%r orders=%d new=%s",
                intl, dir or "in", route, cname, n, locals().get("_new"))
    return PlainTextResponse(label)


@app.get("/api/admin/pbx/incoming")
def pbx_incoming(after_id: int = 0, x_admin_key: Optional[str] = Header(None)):
    """פולינג לפופאפ שיחה נכנסת — שיחות *פעילות* (חלון אחרון) כולל ה-route שנבחר ב-IVR.
    ה-frontend מזהה שיחה חדשה וגם שינוי שלוחה על אותה שיחה (after_id נשמר לתאימות, מתעלמים)."""
    _require_admin(x_admin_key)
    return {"calls": db.pbx_calls_active()}


def _pbx_bg_fill(cid: str):
    """מילוי-רקע (thread) של זיהוי-לקוח (WC) + תת-מחלקה (simplecdrs) למתקשר,
    כדי ש-/live יחזיר מיד מהמטמון בלי להיחסם על קריאות איטיות."""
    if cid in _PBX_INFLIGHT:
        return
    _PBX_INFLIGHT.add(cid)

    def _work():
        import time as _t
        from datetime import date as _date, timedelta as _td
        intl = _il_phone(cid)
        local = _pbx_local_num(cid)
        try:
            # ── תת-מחלקה (simplecdrs) — זול, מתרענן תכוף (2ש') לעדכון חי של הנתיב ──
            tag_hit = _PBX_TAG.get(local)
            if not tag_hit or (_t.time() - tag_hit[0]) > 2:
                try:
                    import onecom_client
                    today = _date.today().isoformat()
                    tomorrow = (_date.today() + _td(days=1)).isoformat()
                    _PBX_TAG[local] = (_t.time(), onecom_client.recent_call_tag(local, today, tomorrow))
                except Exception:  # noqa: BLE001
                    pass
            # ── זיהוי לקוח — יקר, פעם אחת לשיחה (300ש'); נקבע אטומית בסוף (אפס ריצוד) ──
            ident_hit = _PBX_IDENT.get(intl)
            if ident_hit and (_t.time() - ident_hit[0]) <= 300:
                return
            info = {"name": "", "orders": 0, "order_number": "", "items": ""}
            try:
                c = db.wa_contact_get(intl) or {}
                info["name"] = (c.get("name") or "").strip()   # בסיס (fallback אחרון)
            except Exception:  # noqa: BLE001
                pass
            try:
                import wa
                orders = wa._wc_orders_by_phone(intl) or []
                if orders:                                       # (1) הזמנת WC — הכי אמין
                    info["name"] = (orders[0].get("name") or "").strip() or info["name"]
                    info["orders"] = len(orders)
                    info["order_number"] = str(orders[0].get("number") or "")
                    info["items"] = ", ".join(orders[0].get("items") or [])
                else:                                            # (2) לקוח NewOrder
                    cust = _neworder_customer(intl)
                    if cust and cust.get("name"):
                        info["name"] = cust["name"]
            except Exception:  # noqa: BLE001
                pass
            _PBX_IDENT[intl] = (_t.time(), info)   # ← כתיבה יחידה אטומית = אפס ריצוד
        finally:
            _PBX_INFLIGHT.discard(cid)

    import threading
    threading.Thread(target=_work, daemon=True).start()


@app.get("/api/admin/pbx/live")
def pbx_live(x_admin_key: Optional[str] = Header(None)):
    """שיחות פעילות עכשיו לפופאפ — נגזר מ-CHANNELS של 1com (מחוץ לזרימה!).
    מנרמל ערוצים גולמיים → שיחה אחת לכל מתקשר חיצוני, עם זיהוי+route מהתור."""
    _require_admin(x_admin_key)
    import onecom_client
    import re as _re
    import time as _t
    raw = onecom_client.active_channels()
    by_phone = _pbx_normalize_channels(raw)
    now = _t.time()
    calls = []
    for cid, e in by_phone.items():
        intl = _il_phone(cid)
        local = _pbx_local_num(cid)
        # מטמון זיהוי+תת-מחלקה; אם חסר/ישן → מילוי-רקע (לא חוסם את התשובה)
        ident_hit = _PBX_IDENT.get(intl)
        tag_hit = _PBX_TAG.get(local)
        if not ident_hit or (now - ident_hit[0]) > 300 or not tag_hit or (now - tag_hit[0]) > 2:
            _pbx_bg_fill(cid)
        info = (ident_hit[1] if ident_hit else
                {"name": "", "orders": 0, "order_number": "", "items": ""})
        nm = (tag_hit[1].get("name") if tag_hit else "") or ""
        route, branch, sub = _pbx_route_of(cid, e, tag_name=nm)
        # לכידת נתיב גם מה-web (כשהדשבורד פתוח) — לא תלוי ב-worker
        if route or e.get("answered"):
            try:
                from datetime import datetime, timezone
                db.pbx_route_upsert(e["uid"], intl, route, branch,
                                    e.get("answered", False),
                                    datetime.now(timezone.utc).astimezone().isoformat())
            except Exception:  # noqa: BLE001
                pass
        m = _re.search(r"(\d+)\.(\d+)", e["uid"])
        idnum = (m.group(1) + m.group(2)[:4]) if m else _re.sub(r"\D", "", e["uid"])
        calls.append({
            "id": idnum or cid, "phone": intl, "route": route,
            "matched_name": info["name"], "orders": info["orders"],
            "order_number": info["order_number"], "items": info["items"],
            "state": e["state"], "status": "answered" if e["answered"] else "ringing",
            "direction": "in" if e.get("inbound") else "out",
        })
    return {"calls": calls}


@app.get("/api/admin/pbx/webrtc-config")
def pbx_webrtc_config(x_admin_key: Optional[str] = Header(None)):
    """פרטי חיבור ה-WebRTC (SIP.js) לטלפון המוטמע בקונסולת האדמין — שלוחה 202 מול 1com.
    מוגש רק לאדמין מאומת; הסיסמה מגיעה מ-env (לא בקוד)."""
    _require_admin(x_admin_key)
    # ברירות מחדל מאומתות (24/06): שרת ה-WebRTC של 1com. enabled נגזר מ-user+pass
    # (שמגיעים מ-env לפי השלוחה הייעודית כשתיווצר). TURN פומבי (מקונפיג ה-demo שלהם).
    wss = os.environ.get("PBX_SIP_WSS") or "wss://webrtc.1com.co.il/ws"
    server = os.environ.get("PBX_SIP_SERVER") or "webrtc.1com.co.il"
    user = os.environ.get("PBX_SIP_USER", "")
    pw = os.environ.get("PBX_SIP_PASS", "")
    turn_url = os.environ.get("PBX_TURN_URL") or "turn:webrtc.1com.co.il:443?transport=tcp"
    return {
        "enabled": bool(user and pw),
        "wss": wss, "user": user, "password": pw, "server": server,
        "ice": [{"urls": turn_url,
                 "username": os.environ.get("PBX_TURN_USER") or "websip",
                 "credential": os.environ.get("PBX_TURN_PASS") or "skcjlexfjckhsakjdhds"}],
    }


@app.get("/api/admin/pbx/lookup")
def pbx_lookup(phone: str = "", x_admin_key: Optional[str] = Header(None)):
    """זיהוי מתקשר לפי מספר — לשימוש הטלפון המוטמע ברגע שיחה נכנסת (INVITE).
    מחזיר שם + מס' הזמנות + הזמנה אחרונה + פריטים."""
    _require_admin(x_admin_key)
    import wa
    intl = _il_phone(phone) if phone else ""
    name, orders, order_number, items, last_status = "", [], "", "", ""
    if intl:
        try:
            orders = wa._wc_orders_by_phone(intl) or []
            if orders:
                name = (orders[0].get("name") or "").strip()
                last_status = orders[0].get("status") or ""
                order_number = str(orders[0].get("number") or "")
                items = ", ".join(orders[0].get("items") or [])
        except Exception:  # noqa: BLE001
            pass
        if not name:                               # אין הזמנת WC → לקוח NewOrder (קופה)
            try:
                cust = _neworder_customer(intl)
                if cust and cust.get("name"):
                    name = cust["name"]
            except Exception:  # noqa: BLE001
                pass
        if not name:                               # fallback אחרון — שם וואטסאפ
            try:
                c = db.wa_contact_get(intl)
                if c:
                    name = (c.get("name") or "").strip()
            except Exception:  # noqa: BLE001
                pass
    return {"phone": intl, "name": name, "orders": len(orders),
            "order_number": order_number, "items": items, "last_status": last_status}


@app.get("/api/pbx/wa-invite")
def pbx_wa_invite(phone: str = "", key: str = "", uid: str = ""):
    """הקשה 1 ב-IVR ('נציג דיגיטלי בוואטסאפ') → שולח ללקוח תבנית פתיחה נייטיב ומפעיל את
    אורי (תשובת הלקוח תגיע לבוט). מחליף את ה-curl הישן (make.com→קונקטופ) שמת במעבר לנייטיב."""
    from fastapi.responses import PlainTextResponse
    import wa
    pbx_key = os.getenv("PBX_KEY", "").strip()
    if pbx_key and key != pbx_key:
        raise HTTPException(403, "bad key")
    import re as _re
    intl = _il_phone(_re.sub(r"\D", "", phone or ""))
    if len(intl) < 11:
        return PlainTextResponse("")
    ok = False
    try:
        wa.send_wa_template(intl, "opening_massege", [])   # תבנית מאושרת, עוברת גם מחוץ ל-24ש
        ok = True
    except Exception as e:  # noqa: BLE001
        logger.warning("pbx wa-invite send failed for %s: %s", intl, e)
    try:
        from datetime import datetime, timezone
        db.sales_state_set(f"uri_eng:{intl}", datetime.now(timezone.utc).isoformat())  # הפעלת אורי
    except Exception:  # noqa: BLE001
        pass
    try:
        db.pbx_call_log(intl, "wa-invite", uid, "", 0, "sent" if ok else "fail")
    except Exception:  # noqa: BLE001
        pass
    logger.info("pbx wa-invite -> %s (sent=%s)", intl, ok)
    return PlainTextResponse("נשלח" if ok else "")


@app.get("/api/admin/pbx/calls")
def pbx_calls_list(x_admin_key: Optional[str] = Header(None)):
    """יומן השיחות האחרונות שנקלטו ממרכזיית 1com (לקונסולת ניהול)."""
    _require_admin(x_admin_key)
    return {"calls": db.pbx_calls_recent(150)}


# ── 📇 CRM פנימי — מרכז שיחות + כרטיס לקוח 360 + אנליטיקה (על המידע שלנו, ללא נטוויל) ──
def _crm_stats_cdr(days: int, route: str, date_from: str, date_to: str) -> dict:
    """אנליטיקת נפח/סניף/שעות מ-CDR (חי) + מאגר הנתיב — מחליף את pbx_stats המת.
    מחזיר את אותו מבנה ש-db.pbx_stats מחזיר (ה-frontend לא משתנה)."""
    import onecom_client
    from datetime import datetime as _dt, date as _date, timedelta as _td
    route = (route or "").strip()
    today = _date.today()
    start = end = None
    if date_from and date_to:
        try:
            start = _dt.strptime(date_from, "%Y-%m-%d").date()
            end = _dt.strptime(date_to, "%Y-%m-%d").date()
        except Exception:  # noqa: BLE001
            start = end = None
    if not (start and end):
        end = today
        start = today - _td(days=max(0, int(days or 30) - 1))
    if start > end:
        start, end = end, start
    span = (end - start).days + 1
    rows = [r for r in onecom_client.fetch_simple_cdrs(start.isoformat(), end.isoformat())
            if r["direction"] == "in"]
    routes = db.pbx_routes_by_uids([r["uid"] for r in rows if r.get("uid")])
    name_map = {}
    for p in {_il_phone(r["from"]) for r in rows}:
        try:
            name_map[p] = bool(((db.wa_contact_get(p) or {}).get("name") or "").strip())
        except Exception:  # noqa: BLE001
            name_map[p] = False
    per_day, per_branch, per_path = {}, {}, {}
    per_hour = {h: 0 for h in range(24)}
    seen = {}
    total = ident = today_n = week_n = 0
    for r in rows:
        try:
            ts = _dt.strptime(r["ts_str"], "%Y-%m-%d %H:%M:%S")
        except Exception:  # noqa: BLE001
            continue
        d = ts.date()
        if d < start or d > end:
            continue
        stored = routes.get(r["uid"] or "")
        full = _pbx_best_route(stored.get("route") if stored else "",
                               r["name"], r["answered_by"]).strip()
        branch = (full.split(" › ")[0]).strip() or "—"
        per_branch[branch] = per_branch.get(branch, 0) + 1
        if full:
            per_path[full] = per_path.get(full, 0) + 1
        if route and not (branch == route or full == route or full.startswith(route + " › ")):
            continue
        total += 1
        ph = _il_phone(r["from"])
        seen[ph] = seen.get(ph, 0) + 1
        if name_map.get(ph):
            ident += 1
        if d == today:
            today_n += 1
        if (today - d).days < 7:
            week_n += 1
        per_day[d.isoformat()] = per_day.get(d.isoformat(), 0) + 1
        per_hour[ts.hour] = per_hour.get(ts.hour, 0) + 1
    series = []
    if span <= 92:
        for i in range(span):
            dd = (start + _td(days=i)).isoformat()
            series.append({"date": dd, "count": per_day.get(dd, 0)})
    else:
        cur = start
        while cur <= end:
            wk = min(cur + _td(days=6), end)
            cnt = sum(per_day.get((cur + _td(days=j)).isoformat(), 0)
                      for j in range((wk - cur).days + 1))
            series.append({"date": cur.isoformat(), "count": cnt})
            cur = wk + _td(days=1)
    branches = sorted([{"branch": k, "count": v} for k, v in per_branch.items()],
                      key=lambda x: -x["count"])
    paths = sorted([{"path": k, "count": v} for k, v in per_path.items()],
                   key=lambda x: -x["count"])
    return {
        "total": total, "today": today_n, "week": week_n,
        "identified": ident, "identified_pct": round(100 * ident / total) if total else 0,
        "unique_callers": len(seen),
        "repeat_callers": sum(1 for n in seen.values() if n > 1),
        "series": series, "branches": branches, "paths": paths,
        "hours": [{"hour": h, "count": per_hour.get(h, 0)} for h in range(24)],
        "days": days, "route": route,
        "from": start.isoformat(), "to": end.isoformat(), "span": span,
    }


@app.get("/api/admin/crm/stats")
def crm_stats(route: str = "", days: int = 30, date_from: str = "", date_to: str = "",
              x_admin_key: Optional[str] = Header(None)):
    """אנליטיקת שיחות לדשבורד ה-CRM. days=תקופה, או from/to לטווח; route= מסנן סניף/מחלקה.
    מקור: CDR+מאגר-נתיב (חי). נפילה ל-pbx_stats הישן רק אם 1com לא מוגדר."""
    _require_admin(x_admin_key)
    try:
        import onecom_client
        if onecom_client.is_configured():
            return _crm_stats_cdr(int(days or 30), route, date_from, date_to)
        return db.pbx_stats(int(days or 30), route=route, date_from=date_from, date_to=date_to)
    except Exception as e:  # noqa: BLE001
        logger.warning("crm stats failed: %s", e)
        return {"total": 0, "today": 0, "week": 0, "identified": 0, "identified_pct": 0,
                "unique_callers": 0, "repeat_callers": 0, "series": [], "branches": [],
                "paths": [], "hours": []}


@app.get("/api/admin/crm/cdr-stats")
def crm_cdr_stats(days: int = 30, date_from: str = "", date_to: str = "",
                  x_admin_key: Optional[str] = Header(None)):
    """אנליטיקת CDR מ-1com: נענה/לא-נענה/עסוק + משכים + שיחות יוצאות.
    מקור סמכותי (החליף את curl-בזרימה שמת). days=תקופה או from/to לטווח.
    מחזיר {configured:false} אם PBX_API_KEY לא מוגדר → ה-frontend מסתיר את הסעיף."""
    _require_admin(x_admin_key)
    import onecom_client
    from datetime import date as _date, timedelta as _td
    start, end = date_from, date_to
    if not (start and end):
        today = _date.today()
        end = today.isoformat()
        start = (today - _td(days=max(0, int(days or 30) - 1))).isoformat()
    try:
        return onecom_client.cdr_stats(start, end)
    except Exception as e:  # noqa: BLE001
        logger.warning("crm cdr-stats failed: %s", e)
        return {"configured": False}


def _pbx_local_num(phone: str) -> str:
    """מספר בפורמט מקומי (0XXXXXXXXX) שבו 1com מסנן CDR."""
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if d.startswith("972"):
        d = d[3:]
    return "0" + d[-9:] if len(d) >= 9 else d


# שחזור נתיב מ-CDR (שלוחה שענתה → סניף; שם-הקו → תת-מחלקה)
_PBX_WHO_BRANCH = {"200": "סיטי", "203": "סטאר", "201": "גן העיר", "202": "הזמנות", "204": "עד הלום"}


def _pbx_cdr_route(name: str, who: str) -> str:
    name = (name or "").strip()
    who = (who or "").strip()
    sub = name if name in _PBX_SUB_DEPTS else ""
    branch = _PBX_WHO_BRANCH.get(who, "") or _PBX_NAME_BRANCH.get(name, "")
    if not branch and who == "204":   # 204 משותף; הזמנות תמיד עם שם → 204 ללא שם ≈ עד הלום
        branch = "עד הלום"
    if branch and sub:
        return branch + " › " + sub
    return branch or sub


def _pbx_best_route(stored_route: str, name: str, who: str, src: str = "") -> str:
    """ממזג נתיב שמור (סניף מ-CHANNELS, אמין) עם CDR (תת-מחלקה משם-הקו).
    `src` = שלוחת המקור (לשיחה יוצאת, sc_calleridnum) — לגזירת הסניף כש-whoanswered=הלקוח.
    מתקן מקרה: שיחה שננטשה נלכדה כ'סטאר' לבד, ול-CDR יש 'חנות' → 'סטאר › חנות'."""
    stored = (stored_route or "").strip()
    name = (name or "").strip()
    parts = stored.split(" › ")
    stored_branch = parts[0].strip() if parts and parts[0] else ""
    stored_sub = parts[1].strip() if len(parts) > 1 else ""
    sub = (name if name in _PBX_SUB_DEPTS else "") or stored_sub
    branch = (stored_branch
              or _PBX_WHO_BRANCH.get((who or "").strip(), "")    # נכנסת שנענתה: ענה=שלוחה
              or _PBX_WHO_BRANCH.get((src or "").strip(), "")    # יוצאת: מקור=שלוחה
              or _PBX_NAME_BRANCH.get(name, ""))
    if branch and sub:
        return branch + " › " + sub
    return branch or sub or stored


def _pbx_normalize_channels(raw) -> dict:
    """ערוצי CHANNELS גולמיים → {מתקשר חיצוני: {uid,state,branch,answered}}.
    משותף לפופאפ החי (/live) ול-worker לכידת הנתיב. סניף לפי תור>huntlist>שלוחה."""
    import re as _re
    by_phone: dict = {}
    agent_up = False   # רגל שלוחה (SIP/2xx) במצב Up = נציג ענה (cid שלה=מספר השלוחה → לא עובר את סינון המתקשר החיצוני, לכן נסרק כאן בנפרד)
    agent_ext = ""     # מספר השלוחה הפעילה — לסניף בשיחה יוצאת (מקור) או נכנסת-שנענתה
    for ch in raw:
        if not isinstance(ch, list) or len(ch) < 14:
            continue
        chan, ctx, state = str(ch[0]), str(ch[1]), str(ch[4])
        app, appdata = str(ch[5]), str(ch[6])
        cid, uid = str(ch[7]), str(ch[13])
        am = _re.match(r"SIP/(\d{3})-greenmobile", chan)
        if am:                              # רגל שלוחה (נציג/מקור) — cid שלה=מספר השלוחה
            if state.lower() == "up":
                agent_up = True             # נציג ענה / מקור פעיל
                agent_ext = am.group(1)
            elif not agent_ext:
                agent_ext = am.group(1)
        if not _re.match(r"^0\d{8,9}$", cid):
            continue
        if "".join(c for c in cid if c.isdigit())[-9:] in _PBX_OWN_DIGITS:
            continue   # מספר משלנו (DID) — לא מתקשר אמיתי
        e = by_phone.setdefault(cid, {"uid": uid, "state": state, "branch": "", "answered": False, "inbound": False})
        if chan.startswith("SIP/kamailio") or "queue" in ctx.lower() or ctx.upper() == "IVRDISA":
            e["uid"], e["state"] = uid, state
        # זיהוי כיוון: שיחה נכנסת עוברת דרך תור/IVR/huntlist (מסלולי כניסה). שיחה יוצאת
        # (אנחנו מחייגים ללקוח) — מספר הלקוח מופיע כ-cid אך לא עוברת את מסלולי הכניסה.
        # ⚠️ SIP/kamailio הוא ה-trunk לשני הכיוונים — לא משמש לזיהוי כיוון.
        if "queue" in ctx.lower() or ctx.upper() == "IVRDISA" or "huntlist" in (ctx + app).lower():
            e["inbound"] = True
        qm = _re.search(r"\b(18\d{3})\b", appdata)
        if qm and qm.group(1) in _PBX_QUEUE_LABELS:
            e["branch"] = _PBX_QUEUE_LABELS[qm.group(1)]
            e["inbound"] = True
        elif "huntlist" in (ctx + app).lower():
            e["branch"] = e["branch"] or "עד הלום"
        elif not e["branch"]:
            # חיוג-ישיר-לשלוחת-סניף (סטאר/גן-העיר) — המערכת מחייגת את השלוחה = שיחה נכנסת.
            # גם exten=שלוחה על רגל הלקוח = נכנסת (ביוצאת ה-exten הוא המספר החיצוני,
            # לעולם לא 2xx; אחרי מענה ה-appdata מאבד את "Dial SIP/2xx" ונשאר רק exten).
            em = _re.search(r"SIP/(\d{3})-greenmobile", appdata)
            ext = em.group(1) if em else (ch[2] if str(ch[2]).isdigit() else "")
            if ext in _PBX_EXT_BRANCH:
                e["branch"] = _PBX_EXT_BRANCH[ext]
                e["inbound"] = True
    # ⚠️ נציג ענה → מסומן על השיחה(ות) הפעילה(ות). מדויק לשיחה בודדת (המקרה הנפוץ);
    # בכמה שיחות במקביל ייתכן סימון-יתר (שיחה מצלצלת תיראה כנענתה אם אחרת נענתה).
    if agent_up:
        for e in by_phone.values():
            e["answered"] = True
    # סניף משלוחת המקור/נציג — בעיקר לשיחה יוצאת (אין מסלול-כניסה שייתן סניף)
    if agent_ext in _PBX_WHO_BRANCH:
        for e in by_phone.values():
            if not e["branch"]:
                e["branch"] = _PBX_WHO_BRANCH[agent_ext]
    return by_phone


def _pbx_route_of(cid: str, e: dict, tag_name: str = None) -> tuple:
    """בונה (route מלא, branch, sub) משילוב סניף(CHANNELS)+תת-מחלקה(שם-קו).
    tag_name אופציונלי — אם None, נשלף מ-simplecdrs (recent_call_tag)."""
    import onecom_client
    from datetime import date as _date, timedelta as _td
    branch = e.get("branch") or ""
    sub = ""
    if tag_name is None:
        try:
            today = _date.today().isoformat()
            tomorrow = (_date.today() + _td(days=1)).isoformat()
            tag_name = (onecom_client.recent_call_tag(_pbx_local_num(cid), today, tomorrow).get("name") or "")
        except Exception:  # noqa: BLE001
            tag_name = ""
    nm = (tag_name or "").strip()
    if nm in _PBX_SUB_DEPTS:
        sub = nm
        if not branch:
            branch = _PBX_NAME_BRANCH.get(nm, "")
    route = branch + (" › " + sub if (branch and sub) else "")
    return route, branch, sub


@app.get("/api/admin/crm/history")
def crm_history(days: int = 3, date_from: str = "", date_to: str = "",
                x_admin_key: Optional[str] = Header(None)):
    """היסטוריית שיחות חיה מ-1com (CDR) — מחליפה את הטבלה המקומית המתה.
    days=תקופה או date_from/date_to לטווח. כולל כיוון, תוצאה, משך, נתיב, הקלטה."""
    _require_admin(x_admin_key)
    import onecom_client
    from datetime import date as _date, timedelta as _td
    if not onecom_client.is_configured():
        return {"calls": [], "configured": False}
    today = _date.today()
    if date_from and date_to:
        start, end_d = date_from, date_to
    else:
        end_d = today.isoformat()
        start = (today - _td(days=max(0, int(days or 3) - 1))).isoformat()
    # בלי cache → "↻ רענן" מציג שיחות שזה-עתה הסתיימו (ה-CDR מוטמן אחרת 5 דק')
    all_rows = sorted(onecom_client.fetch_simple_cdrs(start, end_d, use_cache=False),
                      key=lambda r: r.get("ts_str") or "", reverse=True)
    _CAP = 1500
    total_in_range = len(all_rows)
    rows = all_rows[:_CAP]
    # נתיב מדויק מהמאגר החי (worker) — מועדף על שחזור-CDR (שלא יכול לשחזר שיחה שלא נענתה)
    try:
        routes = db.pbx_routes_by_uids([r["uid"] for r in rows if r.get("uid")])
    except Exception:  # noqa: BLE001
        routes = {}
    name_cache: dict = {}
    nomap = _neworder_name_map()   # מפת שמות מהקופה (cached, רקע)
    out = []
    for r in rows:
        phone_raw = r["from"] if r["direction"] == "in" else r["to"]
        if sum(c.isdigit() for c in str(phone_raw)) < 7:   # שלוחה/מספר פנימי — לא שיחת לקוח
            continue
        intl = _il_phone(phone_raw)
        if intl not in name_cache:
            nm = ""
            try:
                nm = ((db.wa_contact_get(intl) or {}).get("name") or "").strip()
            except Exception:  # noqa: BLE001
                pass
            if not nm:                                     # נפילה לשם הקופה (NewOrder)
                nm = nomap.get("".join(c for c in intl if c.isdigit())[-9:], "")
            name_cache[intl] = nm
        stored = routes.get(r["uid"] or "")
        route = _pbx_best_route(stored.get("route") if stored else "",
                                r["name"], r["answered_by"], r.get("from"))
        out.append({
            "ts": r["ts_str"], "phone": intl, "direction": r["direction"],
            "disposition": r["disposition"], "duration": r["duration"],
            "route": route,
            "matched_name": name_cache[intl], "uid": r["uid"],
            "has_rec": bool(r["uid"]) and r["disposition"] == "answered" and r["duration"] > 0,
            "handled": bool(stored and stored.get("handled_at")),
            "note": (stored.get("note") if stored else "") or "",
        })
    return {"calls": out, "configured": True,
            "total": total_in_range, "capped": total_in_range > _CAP, "cap": _CAP}


@app.get("/api/admin/pbx/route-debug")
def pbx_route_debug(x_admin_key: Optional[str] = Header(None)):
    """אבחון: כמה נתיבים נלכדו + האחרונים (לוודא ש-worker/live שומרים)."""
    _require_admin(x_admin_key)
    try:
        rows = db.pbx_routes_recent(20)
    except Exception as e:  # noqa: BLE001
        return {"count": 0, "rows": [], "error": str(e)}
    return {"count": len(rows), "rows": rows}


@app.get("/api/admin/crm/note")
def crm_note(uid: str = "", note: str = "", x_admin_key: Optional[str] = Header(None)):
    """הערה פנימית על שיחה (תיעוד/איכות מענה) — נשמרת לפי uid, לא מוצגת חיצונית."""
    _require_admin(x_admin_key)
    if uid:
        db.pbx_note_set(uid, (note or "").strip())
    return {"ok": True}


@app.get("/api/admin/crm/mark-handled")
def crm_mark_handled(uid: str = "", x_admin_key: Optional[str] = Header(None)):
    """סימון שיחה מוחמצת כ'טופל' (חזרנו ללקוח) — למעקב מחמצות."""
    _require_admin(x_admin_key)
    if uid:
        from datetime import datetime, timezone
        db.pbx_route_mark_handled(uid, datetime.now(timezone.utc).astimezone().isoformat())
    return {"ok": True}


@app.get("/api/admin/crm/full-history")
def crm_full_history(phone: str = "", days: int = 60,
                     x_admin_key: Optional[str] = Header(None)):
    """היסטוריית שיחות מלאה מ-1com (CDR) למספר: תוצאה+משך+כיוון+דגל הקלטה."""
    _require_admin(x_admin_key)
    import onecom_client
    from datetime import date as _date, timedelta as _td
    if not phone:
        return {"calls": [], "configured": onecom_client.is_configured()}
    today = _date.today()
    start = (today - _td(days=max(1, int(days or 60)))).isoformat()
    try:
        calls = onecom_client.fetch_cdrs_by_phone(_pbx_local_num(phone),
                                                  start, today.isoformat())
    except Exception as e:  # noqa: BLE001
        logger.warning("crm full-history failed: %s", e)
        calls = []
    return {"calls": calls, "configured": onecom_client.is_configured()}


@app.get("/api/admin/crm/recording")
def crm_recording(uid: str = "", x_admin_key: Optional[str] = Header(None)):
    """פרוקסי הקלטת שיחה (MP3) מ-1com לפי uniqueid — המפתח לא נחשף לדפדפן."""
    _require_admin(x_admin_key)
    import onecom_client
    res = onecom_client.get_recording(uid)
    if not res:
        return JSONResponse({"error": "not found"}, status_code=404)
    content, ctype = res
    return Response(content, media_type=ctype or "audio/mpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/admin/pbx/dial")
def pbx_dial(dest: str = "", source: str = "",
             x_admin_key: Optional[str] = Header(None)):
    """Click2call: מצלצל לשלוחה (source) ואז מחבר ל-dest. חיוג מהמחשב בלי WebRTC."""
    _require_admin(x_admin_key)
    import onecom_client
    src = (source or os.getenv("PBX_DIAL_SOURCE", "202")).strip()
    if not dest:
        return JSONResponse({"ok": False, "error": "no dest"}, status_code=400)
    return onecom_client.dial(src, _pbx_local_num(dest))


@app.get("/api/admin/pbx/channels")
def pbx_channels(x_admin_key: Optional[str] = Header(None)):
    """שיחות פעילות עכשיו (לפופאפ דרך פולינג — מחוץ לזרימת השיחה)."""
    _require_admin(x_admin_key)
    import onecom_client
    return {"channels": onecom_client.active_channels()}


@app.get("/api/admin/crm/calls-by-phone")
def crm_calls_by_phone(phone: str = "", x_admin_key: Optional[str] = Header(None)):
    """שיחות של מספר נתון — לסקשן הנשלף בכרטיס ההזמנה."""
    _require_admin(x_admin_key)
    intl = _il_phone(phone) if phone else ""
    if not intl:
        return {"calls": []}
    try:
        return {"calls": db.pbx_calls_by_phone(intl, 30)}
    except Exception:  # noqa: BLE001
        return {"calls": []}


@app.get("/api/admin/crm/customer")
def crm_customer(phone: str = "", x_admin_key: Optional[str] = Header(None)):
    """כרטיס לקוח 360 (מהיר): זיהוי + הזמנות אתר + היסטוריית שיחות + תקציר וואטסאפ.
    התיקונים (NewOrder, איטי) נטענים בנפרד דרך /api/admin/crm/repairs."""
    _require_admin(x_admin_key)
    import wa
    intl = _il_phone(phone) if phone else ""
    if not intl:
        return {"phone": "", "name": "", "orders": [], "calls": [], "wa": None, "wa_recent": []}
    orders, name = [], ""
    try:
        orders = wa._wc_orders_by_phone(intl) or []
        if orders:
            name = (orders[0].get("name") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    contact = None
    try:
        contact = db.wa_contact_get(intl)
    except Exception:  # noqa: BLE001
        pass
    # לקוח NewOrder (קופה) — שכבת זיהוי שנייה + תנועות (רכישה אחרונה/יתרה)
    nocust = None
    try:
        nocust = _neworder_customer(intl)
    except Exception:  # noqa: BLE001
        pass
    # שם: הזמנת WC > לקוח NewOrder > שם וואטסאפ
    if not name and nocust and nocust.get("name"):
        name = nocust["name"]
    if not name and contact:
        name = (contact.get("name") or "").strip()
    calls, wa_recent = [], []
    try:
        calls = db.pbx_calls_by_phone(intl, 50)
    except Exception:  # noqa: BLE001
        pass
    try:
        wa_recent = db.wa_msg_thread(intl, 12)
    except Exception:  # noqa: BLE001
        pass
    return {"phone": intl, "name": name, "orders": orders, "calls": calls,
            "wa": contact, "wa_recent": wa_recent, "neworder": nocust}


@app.get("/api/admin/crm/repairs")
def crm_repairs(phone: str = "", x_admin_key: Optional[str] = Header(None)):
    """סטטוס תיקוני מעבדה ללקוח (NewOrder /api/Fixes — איטי, נטען בנפרד בכרטיס)."""
    _require_admin(x_admin_key)
    intl = _il_phone(phone) if phone else ""
    try:
        return {"repairs": bot_repair_status(phone=intl) or []}
    except Exception as e:  # noqa: BLE001
        logger.warning("crm repairs failed: %s", e)
        return {"repairs": [], "error": "unavailable"}


@app.get("/api/admin/wa/order/paystatus/{order_id}")
def wa_order_paystatus(order_id: int, x_admin_key: Optional[str] = Header(None)):
    """בדיקת מצב תשלום של הזמנה — ל-polling מה-frontend בזמן שה-iframe פתוח.
    אם ה-IPN לא הגיע (נדיר), בודק אקטיבית מול PayPlus ומעדכן בעצמו."""
    _require_admin(x_admin_key)
    import requests as _rq
    creds = _wc_creds()
    if not creds:
        raise HTTPException(502, "חיבור WooCommerce לא מוגדר")
    base, k, s = creds
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{order_id}", auth=(k, s), timeout=30)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    meta = {m.get("key"): m.get("value") for m in (o.get("meta_data") or [])}
    paid = bool(meta.get("greenos_payplus_tx")) or o.get("status") in ("processing", "completed")
    if not paid:
        pru = meta.get("greenos_payplus_pru") or ""
        verified = _payplus_ipn_check(pru) if pru else None
        if verified:
            f = _pp_tx_fields(verified)
            if _pp_mark_paid(order_id, f):
                paid = True
                meta.update({"greenos_payplus_tx": f.get("tx"),
                             "greenos_payplus_approval": f.get("approval"),
                             "greenos_payplus_4digits": f.get("four_digits"),
                             "greenos_payplus_brand": f.get("brand")})
                o["status"] = "processing"
    return {"order_id": order_id, "status": o.get("status"), "paid": paid,
            "tx": meta.get("greenos_payplus_tx") or "",
            "approval": meta.get("greenos_payplus_approval") or "",
            "four_digits": meta.get("greenos_payplus_4digits") or "",
            "brand": meta.get("greenos_payplus_brand") or ""}


def _wc_pos_anchor(base: str, k: str, s: str) -> int:
    """מוצר עוגן מוסתר (sku GM-POS-ITEM, פרטי) לשורות של פריטי קופה שאינם באתר.
    נוצר חד-פעמית; ה-id נשמר ב-kv. נוצר בפועל 12/06/2026 — id 46880.
    ⚠️ ריפוי-עצמי: אם העוגן נמחק (status=trash) ב-WC — כל הזמנה עם פריט-קופה נשברת
    (קרה 21/06: 46880 הועבר ל-Trash → 502 שקט). לכן מאמתים שהעוגן חי ומשחזרים אם נמחק."""
    import requests as _rq

    def _restore_if_trashed(pid):
        """מחזיר True אם המוצר קיים ושמיש (משחזר מ-Trash אם צריך)."""
        try:
            r = _rq.get(f"{base}/wp-json/wc/v3/products/{pid}", auth=(k, s), timeout=20)
            if not r.ok:
                return False
            if r.json().get("status") == "trash":
                _rq.put(f"{base}/wp-json/wc/v3/products/{pid}", auth=(k, s), timeout=25,
                        json={"status": "private", "catalog_visibility": "hidden"})
                logger.warning("pos anchor %s was trashed — restored to private", pid)
            return True
        except Exception:  # noqa: BLE001
            return False

    v = db.sales_state_get("wc_pos_anchor")
    if v and str(v).isdigit() and _restore_if_trashed(int(v)):
        return int(v)
    pid = None
    try:
        r = _rq.get(f"{base}/wp-json/wc/v3/products", params={"sku": "GM-POS-ITEM"},
                    auth=(k, s), timeout=30)
        if r.ok and r.json():
            pid = r.json()[0].get("id")
        if not pid:   # ייתכן שהעוגן ב-Trash — מחפשים שם ומשחזרים (יצירה תיכשל על SKU כפול)
            rt = _rq.get(f"{base}/wp-json/wc/v3/products",
                         params={"sku": "GM-POS-ITEM", "status": "trash"}, auth=(k, s), timeout=20)
            if rt.ok and rt.json():
                pid = rt.json()[0].get("id")
                _rq.put(f"{base}/wp-json/wc/v3/products/{pid}", auth=(k, s), timeout=25,
                        json={"status": "private", "catalog_visibility": "hidden"})
                logger.warning("pos anchor %s found in trash — restored", pid)
        if not pid:
            r = _rq.post(f"{base}/wp-json/wc/v3/products", auth=(k, s), timeout=40, json={
                "name": "פריט קופה (GreenOS)", "type": "simple", "sku": "GM-POS-ITEM",
                "regular_price": "0", "catalog_visibility": "hidden", "status": "private",
                "description": "מוצר עוגן טכני לשורות הזמנה של פריטי קופה שאינם באתר."})
            pid = r.json().get("id") if r.ok else None
            if not r.ok:
                logger.warning("pos anchor create failed %s: %s", r.status_code, r.text[:200])
    except Exception as e:  # noqa: BLE001
        logger.warning("pos anchor lookup failed: %s", e)
    if not pid:
        logger.warning("pos anchor unavailable (sku GM-POS-ITEM) — POS-line orders will fail")
        raise HTTPException(502, "מוצר העוגן לפריטי קופה לא זמין")
    db.sales_state_set("wc_pos_anchor", str(pid))
    return int(pid)


def _wc_gc_anchor(base: str, k: str, s: str) -> int:
    """מוצר העוגן של Green Care באתר (sku GM-GREENCARE — נוצר ע"י greenmobile-core).
    הזמנה מ-GreenOS רושמת את Green Care בדיוק כמו קופת האתר: שורה על העוגן +
    meta של התוכנית והטלפון (`_gm_gc_plan` / `_gm_gc_phone_id`)."""
    import requests as _rq
    v = db.sales_state_get("wc_gc_anchor")
    if v and str(v).isdigit():
        return int(v)
    r = _rq.get(f"{base}/wp-json/wc/v3/products", params={"sku": "GM-GREENCARE"},
                auth=(k, s), timeout=30)
    if r.ok and r.json():
        pid = int(r.json()[0]["id"])
        db.sales_state_set("wc_gc_anchor", str(pid))
        return pid
    raise HTTPException(502, "מוצר Green Care (GM-GREENCARE) לא נמצא באתר")


_GC_ORDER_LABEL = {"gc": "Green Care — הרחבת אחריות", "gcp": "Green Care Plus — הגנה מלאה"}
_GC_ORDER_DESC = {"gc": "הרחבת אחריות שנה שנייה", "gcp": "הגנה מלאה 24 ח׳ · שברים · מסך · נזק מוחלט"}


def _gc_short_phone(name: str) -> str:
    """כמו short_phone באתר: הדגם בלבד (מה שאחרי מקף/פסיק), עד 34 תווים."""
    import html as _html
    n = _html.unescape(str(name or ""))
    for sep in (" – ", " — ", " - ", "، ", ", "):
        if sep in n:
            head, tail = n.split(sep, 1)
            # כותרות החנות: "תיאור שיווקי – Brand Model" → הדגם בצד של המותג הלועזי
            n = tail if re.search(r"[A-Za-z]", tail) and not re.search(r"[A-Za-z]", head) else head
            break
    n = n.strip()
    return n[:34] + ("…" if len(n) > 34 else "")


@app.get("/api/admin/wa/order/greencare")
def wa_order_greencare(id: int, x_admin_key: Optional[str] = Header(None)):
    """מחירי Green Care למוצר — מאותו מקור שהאתר מציג ללקוח (gm-services REST)."""
    _require_admin(x_admin_key)
    import requests as _rq
    creds = _wc_creds()
    if not creds:
        raise HTTPException(502, "חיבור WooCommerce לא מוגדר")
    base = creds[0]
    try:
        r = _rq.get(f"{base}/wp-json/gm-services/v1/greencare", params={"ids": int(id)}, timeout=20)
        items = (r.json() or {}).get("items") or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("order gc lookup %s failed: %s", id, e)
        return {"ok": False}
    if not items:
        return {"ok": True, "available": False}
    pid, c = next(iter(items.items()))
    tiers = c.get("tiers") or {}
    prices = c.get("prices") or {}
    return {"ok": True, "available": True, "phone_id": int(pid),
            "tiers": {t: bool(tiers.get(t)) for t in ("gc", "gcp")},
            "prices": {t: float(prices.get(t) or 0) for t in ("gc", "gcp")}}


class WaOrderItem(BaseModel):
    product_id: int = 0             # parent (או המוצר עצמו אם simple); 0 = פריט קופה שאינו באתר
    variation_id: int = 0
    quantity: int = 1
    price: float = -1               # מחיר ליחידה — חובה לפריט שאינו באתר; דריסה לפריט רגיל
    name: str = ""                  # שם לשורה מותאמת (פריט קופה בלבד)
    sku: str = ""                   # מק"ט קופה — נשמר על השורה
    gc_plan: str = ""               # gc | gcp → שורת Green Care (כמו קופת האתר)
    gc_phone_id: int = 0            # מוצר הטלפון המוגן (הורה)
    gc_phone_name: str = ""


class WaOrderTradein(BaseModel):
    device: str = ""
    credit: float = 0
    product_id: int = 0
    brand: str = ""
    model: str = ""
    storage: str = ""
    cond: dict = {}
    notes: str = ""


class WaOrderCustomer(BaseModel):
    first_name: str = ""
    last_name: str = ""
    company: str = ""
    phone: str = ""
    email: str = ""
    address_1: str = ""
    city: str = ""


class WaOrderShipTo(BaseModel):
    first_name: str = ""
    last_name: str = ""
    address_1: str = ""
    city: str = ""


class WaOrderCreate(BaseModel):
    phone: str = ""                 # טלפון השיחה (ריק כשמגיעים ממלאי חי/טלפוני)
    customer: WaOrderCustomer
    ship_same: bool = True          # כתובת משלוח = כתובת חיוב
    ship_to: WaOrderShipTo = WaOrderShipTo()
    items: list[WaOrderItem]
    shipping_title: str = ""
    shipping_total: float = 0
    pickup_branch: str = ""         # באיסוף עצמי: השם הציבורי כמו באתר ("סניף סטאר - ז'בוטינסקי 45, אשדוד")
    note: str = ""
    payment: str = "none"           # none | link
    installments: int = 1           # תשלומים (לקישור/חיוב)
    source: str = "whatsapp"        # whatsapp | greenos_manual (הזמנה חדשה ריקה מעמוד ההזמנות)
    tradein: Optional[WaOrderTradein] = None   # כוונת טרייד-אין — נשמרת כמו באתר (תשלום מלא, זיכוי אחרי בדיקה)


@app.post("/api/admin/wa/order/create")
def wa_order_create(body: WaOrderCreate, x_admin_key: Optional[str] = Header(None)):
    """יוצר הזמנת WooCommerce חיה (סטטוס pending) ואופציונלית קישור תשלום PayPlus."""
    _require_admin(x_admin_key)
    import requests as _rq
    creds = _wc_creds()
    if not creds:
        raise HTTPException(502, "חיבור WooCommerce לא מוגדר")
    base, k, s = creds
    if not body.items:
        raise HTTPException(400, "אין פריטים")
    line_items = []
    for it in body.items:
        qty = max(1, int(it.quantity))
        if it.gc_plan in ("gc", "gcp"):
            if not (it.price and float(it.price) > 0):
                raise HTTPException(400, "חסר מחיר ל-Green Care")
            tot = round(float(it.price) * qty, 2)
            meta = [{"key": "כיסוי", "value": _GC_ORDER_DESC[it.gc_plan]}]
            if it.gc_phone_name:
                meta.append({"key": "למכשיר", "value": _gc_short_phone(it.gc_phone_name)})
            meta += [{"key": "_gm_gc_plan", "value": it.gc_plan},
                     {"key": "_gm_gc_phone_id", "value": str(int(it.gc_phone_id or 0))}]
            line_items.append({"product_id": _wc_gc_anchor(base, k, s), "quantity": qty,
                               "name": _GC_ORDER_LABEL[it.gc_plan],
                               "subtotal": str(tot), "total": str(tot), "meta_data": meta})
            continue
        if it.product_id:
            li = {"product_id": int(it.product_id), "quantity": qty}
            if it.variation_id:
                li["variation_id"] = int(it.variation_id)
            if it.price is not None and float(it.price) >= 0:
                tot = round(float(it.price) * qty, 2)   # דריסת מחיר ידנית מהטופס
                li["subtotal"] = str(tot)
                li["total"] = str(tot)
        else:
            # פריט קופה שאינו מחובר לאתר — שורה על מוצר העוגן עם שם ומחיר דרוסים
            # (WC דורש הפניית מוצר בכל שורה — woocommerce_rest_required_product_reference)
            if not (it.price and float(it.price) > 0):
                raise HTTPException(400, f"חסר מחיר לפריט '{it.name or it.sku}'")
            tot = round(float(it.price) * qty, 2)
            nm = (it.name or "פריט קופה")[:100] + (f' (מק"ט {it.sku})' if it.sku else "")
            li = {"product_id": _wc_pos_anchor(base, k, s), "quantity": qty,
                  "name": nm, "subtotal": str(tot), "total": str(tot)}
        line_items.append(li)
    cust = body.customer
    billing = {"first_name": cust.first_name, "last_name": cust.last_name,
               "phone": cust.phone or body.phone, "country": "IL"}
    # WC דוחה email/כתובת ריקים (400) — מוסיפים רק אם מולאו
    if (cust.email or "").strip():
        billing["email"] = cust.email.strip()
    if (cust.address_1 or "").strip():
        billing["address_1"] = cust.address_1.strip()
    if (cust.city or "").strip():
        billing["city"] = cust.city.strip()
    if (cust.company or "").strip():
        billing["company"] = cust.company.strip()   # חשבונית על חברה
    payload = {
        "status": "pending",
        "billing": billing,
        "shipping": ({k2: billing.get(k2, "") for k2 in ("first_name", "last_name", "company", "address_1", "city", "country")}
                     if body.ship_same else
                     {"first_name": body.ship_to.first_name or cust.first_name,
                      "last_name": body.ship_to.last_name or cust.last_name,
                      "address_1": body.ship_to.address_1, "city": body.ship_to.city,
                      "country": "IL"}),
        "line_items": line_items,
        "customer_note": body.note or "",
        "meta_data": [{"key": "greenos_source",
                       "value": body.source if body.source in ("whatsapp", "greenos_manual") else "whatsapp"},
                      {"key": "greenos_wa_phone", "value": body.phone}],
    }
    ti = body.tradein
    if ti and (ti.device or ti.model).strip():
        _allowed = {"power": ("yes", "no"), "screen": ("ok", "scratch", "crack"),
                    "body": ("ok", "scratch", "dent", "backglass"), "func": ("none", "fault")}
        cond = {q: str(v) for q, v in (ti.cond or {}).items()
                if q in _allowed and str(v) in _allowed[q]}
        device = (ti.device or " ".join(x for x in (ti.brand, ti.model, ti.storage) if x)).strip()
        intent = {"device": device, "credit": int(round(ti.credit or 0)),
                  "product_id": int(ti.product_id or 0), "brand": ti.brand, "model": ti.model,
                  "storage": ti.storage, "cond": cond,
                  "quoted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "via": "greenos"}
        if (ti.notes or "").strip():
            intent["notes"] = ti.notes.strip()[:300]
        payload["meta_data"].append({"key": "_gm_tradein_intent",
                                     "value": json_mod.dumps(intent, ensure_ascii=False)})
    if body.shipping_total or body.shipping_title:
        payload["shipping_lines"] = [{"method_id": "flat_rate",
                                      "method_title": body.shipping_title or "משלוח",
                                      "total": str(body.shipping_total or 0)}]
    # 19/12/2026 (#55973): הזמנת איסוף מ-GreenOS נוצרה בלי סניף — לא הוצג בכרטיס ושודרה לברירת
    # המחדל (סטאר). שומרים באותו מפתח שהאתר שומר, כך שהתג/השידור עובדים כמו בהזמנת אתר.
    if "איסוף" in (body.shipping_title or "") and (body.pickup_branch or "").strip():
        payload["meta_data"].append({"key": "_gm_pickup_branch", "value": body.pickup_branch.strip()})
    r = _rq.post(f"{base}/wp-json/wc/v3/orders", json=payload, auth=(k, s), timeout=45)
    if r.status_code not in (200, 201):
        logger.warning("wc order create failed %s: %s", r.status_code, r.text[:300])
        raise HTTPException(502, f"יצירת הזמנה נכשלה ({r.status_code})")
    o = r.json()
    if ti and (ti.device or ti.model).strip():
        try:  # הערת הזמנה כמו באתר — גלויה בכרטיס ההזמנה
            _rq.post(f"{base}/wp-json/wc/v3/orders/{o['id']}/notes", auth=(k, s), timeout=20,
                     json={"note": f"🔄 טרייד-אין: {device} · זיכוי משוער ₪{int(round(ti.credit or 0))} · יזוכה לאחר בדיקת המכשיר"})
        except Exception:  # noqa: BLE001
            pass
    out = {"order_id": o.get("id"), "number": o.get("number"),
           "total": o.get("total"), "currency": o.get("currency_symbol") or "₪",
           "admin_url": f"{base}/wp-admin/post.php?post={o.get('id')}&action=edit",
           "pay_link": ""}
    if body.payment == "link":
        pp = _payplus_link(float(o.get("total") or 0), str(o.get("number")), {
            "name": f"{cust.first_name} {cust.last_name}".strip(),
            "email": cust.email, "phone": cust.phone or body.phone},
            payments=body.installments)
        out["pay_link"] = pp["link"]
        out["pru"] = pp["pru"]
        import wa as _wa
        # איך תישלח ההודעה ללקוח: button = תבנית payment_link עם כפתור (Meta ישיר)
        out["pay_mode"] = "button" if (_wa.meta_direct_ready() or _wa.pay_template_ready()) else "text"
        try:  # מיפוי pru→order ל-IPN + שמירת הקישור על ההזמנה
            db.sales_state_set(f"payplus_pru:{pp['pru']}", str(o["id"]))
            _rq.put(f"{base}/wp-json/wc/v3/orders/{o['id']}",
                    json={"meta_data": [{"key": "greenos_payplus_link", "value": pp["link"]},
                                        {"key": "greenos_payplus_pru", "value": pp["pru"]}]},
                    auth=(k, s), timeout=30)
        except Exception:  # noqa: BLE001
            pass
    return out




class WaSendSure(BaseModel):
    phone: str
    text: str
    name: str = ""          # שם פרטי — לפנייה בתבנית new_message / payment_link
    # הקשר תשלום (אופציונלי): כשמלא ותבנית payment_link מאושרת — נשלחת תבנית
    # עם כפתור URL לחיץ במקום טקסט (פתרון לקישור לא-לחיץ אצל לקוחות חדשים)
    order_number: str = ""
    total: str = ""
    pru: str = ""
    desc: str = ""          # תשלום כללי (ללא הזמנה) — תיאור הפריט לתבנית payment_general


@app.post("/api/admin/wa/send-guaranteed")
def wa_send_guaranteed(body: WaSendSure, x_admin_key: Optional[str] = Header(None)):
    """שליחה מובטחת בוואטסאפ: קישור תשלום → תבנית payment_link עם כפתור (אם מאושרת);
    אחרת בתוך חלון 24ש׳ → הודעה רגילה; מחוץ לחלון → תבנית new_message. עוברת תמיד."""
    _require_admin(x_admin_key)
    import re as _re
    import wa
    phone = _re.sub(r"\D", "", body.phone or "")
    if phone.startswith("0"):
        phone = "972" + phone[1:]
    if len(phone) < 11:
        raise HTTPException(400, "מספר טלפון לא תקין")
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "הודעה ריקה")
    if body.pru and wa.meta_direct_ready():
        # המסלול המועדף: Meta ישיר — תבנית עם הקישור האישי בכפתור.
        # עם מס׳ הזמנה → payment_link; תשלום כללי (מהמגירה) → payment_general.
        try:
            # גם תשלום כללי (מהמגירה) יוצא בתבנית payment_link — הוראת אסי 12/06:
            # התיאור נכנס בפרמטר של מס׳ ההזמנה ("הזמנה מס׳ {desc}")
            wa.send_pay_template_direct(phone, body.name,
                                        body.order_number or (body.desc or "כללי"),
                                        body.total, body.pru)
            return {"sent": True, "via": "pay-template", "phone": phone}
        except wa.WaError as e:
            logger.warning("meta-direct pay send failed (%s) — falling back", e)
    if body.pru and wa.pay_template_ready():
        try:
            wa.send_pay_template(phone, body.name, body.order_number, body.total, body.pru)
            return {"sent": True, "via": "pay-template", "phone": phone}
        except wa.WaError as e:
            logger.warning("pay-template send failed (%s) — falling back", e)
    try:
        r = wa.send_reply(phone, text)
        if r.get("sent"):
            return {"sent": True, "via": "text", "phone": phone}
    except wa.WaError as e:
        # חסימות מכוונות (test/ping) נשארות שגיאה; כשל קריאת שיחה → ננסה תבנית
        if "test/ping" in str(e):
            raise HTTPException(400, str(e))
        logger.info("send-guaranteed: direct path failed (%s) — using template", e)
    except Exception as e:  # noqa: BLE001
        logger.info("send-guaranteed: direct path error (%s) — using template", e)
    r = _wa_guard(wa.send_template, phone, body.name or "לקוח/ה יקר/ה", text)
    return {"sent": True, "via": "template", "phone": phone}


# ── שליחה מתוזמנת: "שלח בשעה X" — רץ בצד שרת (GreenOS תמיד פעיל), לא תלוי בסשן/אורי ──
class WaSchedule(BaseModel):
    phone: str
    text: str
    at: str                 # "HH:MM" (שעון ישראל) או ISO מלא
    name: str = ""
    order_number: str = ""
    total: str = ""
    pru: str = ""
    desc: str = ""


def _resolve_send_at(at: str) -> str:
    """ממיר "HH:MM" לזמן הקרוב (היום/מחר) בשעון ישראל. ISO מוחזר כמו שהוא."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    import re as _re
    tz = ZoneInfo(cfg.TZ)
    now = datetime.now(tz)
    s = (at or "").strip()
    m = _re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        t = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if t <= now:
            t = t + timedelta(days=1)
        return t.isoformat()
    return s


@app.post("/api/admin/wa/schedule")
def wa_schedule(body: WaSchedule, x_admin_key: Optional[str] = Header(None)):
    """מתזמן שליחת הודעה ללקוח בשעה מסוימת — השרת ישלח בפועל גם אחרי שהסשן ייסגר."""
    _require_admin(x_admin_key)
    import re as _re
    phone = _re.sub(r"\D", "", body.phone or "")
    if phone.startswith("0"):
        phone = "972" + phone[1:]
    if len(phone) < 11:
        raise HTTPException(400, "מספר טלפון לא תקין")
    if not (body.text or "").strip():
        raise HTTPException(400, "הודעה ריקה")
    send_at = _resolve_send_at(body.at)
    sid = db.wa_sched_add(phone, body.text, send_at, body.name, body.order_number,
                          body.total, body.pru, body.desc, created_by=_actor_name(x_admin_key, None))
    return {"scheduled": True, "id": sid, "send_at": send_at, "phone": phone}


@app.get("/api/admin/wa/scheduled")
def wa_scheduled_list(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"scheduled": db.wa_sched_pending()}


@app.delete("/api/admin/wa/scheduled/{sid}")
def wa_scheduled_cancel(sid: int, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    return {"canceled": db.wa_sched_cancel(sid)}


def _wa_scheduled_job():
    """כל 30ש: שולח הודעות מתוזמנות שהגיע זמנן (דרך השליחה המובטחת)."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_iso = datetime.now(ZoneInfo(cfg.TZ)).isoformat()
        for s in db.wa_sched_due(now_iso):
            actx = _perms.ACTOR.set({"kind": "scheduled",
                                     "name": "מתוזמן · " + (s.get("created_by") or "צוות")})
            try:
                res = wa_send_guaranteed(WaSendSure(
                    phone=s["phone"], text=s["text"], name=s.get("name") or "",
                    order_number=s.get("order_number") or "", total=s.get("total") or "",
                    pru=s.get("pru") or "", desc=s.get("descr") or ""),
                    x_admin_key=cfg.ADMIN_PASSWORD)
                db.wa_sched_mark(s["id"], "sent", via=res.get("via", ""))
                logger.info("scheduled send fired: #%s -> %s", s["id"], s["phone"])
                _tg_admin(f"✅ <b>הודעה מתוזמנת נשלחה</b>\nל-{s['phone']}:\n{(s['text'] or '')[:200]}")
            except Exception as e:  # noqa: BLE001
                db.wa_sched_mark(s["id"], "failed", err=str(e))
                logger.warning("scheduled send #%s failed: %s", s["id"], e)
            finally:
                _perms.ACTOR.reset(actx)
    except Exception as e:  # noqa: BLE001
        logger.warning("wa_scheduled job error: %s", e)


def _scheduled_status_job():
    """כל 30ש: מחיל שינויי-סטטוס הזמנה מתוזמנים שהגיע זמנם (רץ בשרת — אמין)."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import requests as _rq
        now_iso = datetime.now(ZoneInfo(cfg.TZ)).isoformat()
        due = db.sched_status_due(now_iso)
        if not due:
            return
        base, k, s = _wc_creds()
        for it in due:
            oid = it["order_id"]
            st = it["status"]
            try:
                r = _rq.put(f"{base}/wp-json/wc/v3/orders/{oid}",
                            json={"status": st}, auth=(k, s), timeout=45)
                if not r.ok:
                    raise RuntimeError(f"{r.status_code}: {r.text[:120]}")
                db.sched_status_mark(it["id"], "done")
                logger.info("scheduled status fired: #%s order %s -> %s", it["id"], oid, st)
                lbl = it.get("status_label") or st
                onum = it.get("order_number") or oid
                _tg_admin(f"✅ <b>סטטוס הזמנה שונה (מתוזמן)</b>\nהזמנה #{onum} → {lbl}")
            except Exception as e:  # noqa: BLE001
                db.sched_status_mark(it["id"], "failed", err=str(e))
                logger.warning("scheduled status #%s failed: %s", it["id"], e)
                _tg_admin(f"⚠️ <b>תזמון סטטוס נכשל</b>\nהזמנה #{it.get('order_number') or oid}: {e}")
    except Exception as e:  # noqa: BLE001
        logger.warning("scheduled_status job error: %s", e)


class WaCharge(BaseModel):
    order_id: int
    card_number: str
    card_exp: str                   # MMYY או MM/YY
    cvv: str = ""
    holder_id: str = ""             # ת.ז. בעל הכרטיס (נדרש בעסקות טלפוניות בישראל)
    holder_name: str = ""
    installments: int = 1


@app.post("/api/admin/wa/order/charge")
def wa_order_charge(body: WaCharge, x_admin_key: Optional[str] = Header(None)):
    """חיוב טלפוני ישיר (MOTO) דרך PayPlus Transactions/Charge — בלי מעבר חיצוני.
    פרטי הכרטיס עוברים ל-PayPlus בלבד ולא נשמרים אצלנו."""
    _require_admin(x_admin_key)
    import requests as _rq
    term = os.getenv("PAYPLUS_TERMINAL_UID", "").strip()
    if not term:
        raise HTTPException(400, "חיוב טלפוני עוד לא מוגדר — חסר PAYPLUS_TERMINAL_UID")
    creds = _wc_creds()
    base, k, sct = creds
    r = _rq.get(f"{base}/wp-json/wc/v3/orders/{body.order_id}", auth=(k, sct), timeout=30)
    if not r.ok:
        raise HTTPException(404, "הזמנה לא נמצאה")
    o = r.json()
    amount = float(o.get("total") or 0)
    exp = body.card_exp.replace("/", "").replace(" ", "")
    payload = {
        "terminal_uid": term,
        "amount": round(amount, 2),
        "currency_code": "ILS",
        "credit_card_number": body.card_number.replace(" ", "").replace("-", ""),
        "card_date_mmyy": exp,
        "payments": max(1, int(body.installments or 1)),
        "more_info": f"GreenOS order {o.get('number')}",
        "customer_name": body.holder_name or f"{o['billing'].get('first_name','')} {o['billing'].get('last_name','')}".strip(),
    }
    if body.cvv:
        payload["cvv"] = body.cvv
    if body.holder_id:
        payload["identification_number"] = body.holder_id
    cr = _rq.post(f"{PAYPLUS_BASE}/Transactions/Charge",
                  headers=_payplus_headers(), json=payload, timeout=60)
    try:
        j = cr.json()
    except Exception:  # noqa: BLE001
        j = {}
    res = (j.get("results") or {})
    data = (j.get("data") or {})
    approved = cr.status_code == 200 and res.get("status") == "success"
    if not approved:
        logger.warning("payplus charge failed %s: %s", cr.status_code, cr.text[:300])
        raise HTTPException(502, f"החיוב נדחה: {res.get('description') or cr.status_code}")
    tx = data.get("transaction_uid") or data.get("number") or ""
    # עדכון ההזמנה לשולם
    try:
        _rq.put(f"{base}/wp-json/wc/v3/orders/{body.order_id}",
                json={"status": "processing", "set_paid": True,
                      "meta_data": [{"key": "greenos_payplus_tx", "value": str(tx)}]},
                auth=(k, sct), timeout=30)
    except Exception as e:  # noqa: BLE001
        logger.warning("order paid-update failed: %s", e)
    return {"ok": True, "transaction": tx, "amount": amount,
            "approval": data.get("approval_number") or data.get("voucher_number") or ""}


# ── Web Push (PWA) — התראות וואטסאפ כשהאפליקציה סגורה ──
class WaPushSub(BaseModel):
    sub: dict
    ua: str = ""


@app.get("/api/admin/wa/push/key")
def wa_push_key(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa_push
    return {"key": wa_push.VAPID_PUBLIC, "devices": len(db.wa_push_subs())}


@app.post("/api/admin/wa/push/subscribe")
def wa_push_subscribe(body: WaPushSub, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)
    import wa_push
    out = wa_push.subscribe(body.sub, body.ua)
    u = _current_user()
    if u is not None:   # המכשיר שייך למשתמש המחובר → מקבל גם התראות צ'אט צוות
        db.wa_push_sub_set_user((body.sub or {}).get("endpoint", ""), u["id"])
    return out


@app.post("/api/admin/wa/push/test")
def wa_push_test(x_admin_key: Optional[str] = Header(None)):
    """שולח push בדיקה לכל המכשירים הרשומים — לאימות מהאייפון."""
    _require_admin(x_admin_key)
    import wa_push
    n = wa_push.send_to_all("GreenOS ✅", "התראות הוואטסאפ פעילות במכשיר הזה")
    return {"sent": n}


# ──────────────────────────────────────────────────────────────
# Frontend (SPA)
# ──────────────────────────────────────────────────────────────
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


@app.get("/")
def index():
    idx = os.path.join(_static_dir, "index.html")
    if os.path.exists(idx):
        # no-cache: ה-PWA באייפון נוטה להגיש HTML ישן מה-cache — מאלץ revalidation
        # בכל פתיחה (ETag → 304 כשאין שינוי, זול). בלי זה דיפלויים לא מגיעים לטלפון.
        return FileResponse(idx, headers={"Cache-Control": "no-cache"})
    return JSONResponse({"app": cfg.APP_TITLE, "note": "frontend not built yet"})


@app.get("/sw.js")
def service_worker():
    """ה-service worker חייב להיות מוגש מהשורש כדי לקבל scope '/'. """
    return FileResponse(os.path.join(_static_dir, "sw.js"),
                        media_type="application/javascript")


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
