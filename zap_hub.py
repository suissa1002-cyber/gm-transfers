"""מרכז ניהול זאפ — שורה אחת לכל מוצר באתר, עם כל מה שידוע עליו:

    אתר (WooCommerce) · קופה (מלאי לפי מק"ט) · הפיד (מה זאפ מקבל) · פאנל הסוחר
    של זאפ (השיוך הרשמי לדגם) · קליקים · מכירות שהגיעו מזאפ · סריקת דפי הדגם
    (מיקום / הזול / כמה לחתוך לטופ 5 — קיים למכשירים ולאוזניות)

ולכל שורה **פעולה אחת מומלצת** (`verdict`) — כדי שהמסך יהיה תיבת משימות ולא טבלה
לפענח (אסי, 21/12/2026: "אזור ניהול שרואה את כל המוצרים שלנו באתר, בקופה ובזאפ").

⚠️ למה הפאנל הוא מקור-האמת לשיוך: הסריקה שלנו מנחשת לפי דפי הדגם ומצאה 29 מכשירים
רשומים, בזמן שבפאנל הסוחר זאפ עצמו מדווח לכל מוצר "משויך לדגם X" / "לא נמצא דגם
מתאים" / "קטגוריה ללא עמוד דגם". הסריקה נשארת למחיר ולמיקום בלבד.

⚠️ למה קליקים ומכירות: בבדיקה הראשונה (21/12) 482 מתוך 3,478 קליקים בחודש הלכו
ל-GTA 6 ל-PS5 (2 מכירות), ו-395 קליקים הלכו למוצרים שכבר לא מפורסמים באתר.
בלי שני המספרים האלה אי אפשר להחליט על מה משלמים.

הבנייה כבדה (~340 מוצרים משתנים → בקשת וריאציות לכל אחד), ולכן היא רצה ברקע
ונשמרת כתמונת מצב (`zap_hub:snap`); המסך קורא את התמונה.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

import db

logger = logging.getLogger("transfers.zaphub")

K_SNAP = "zap_hub:snap"
K_PROG = "zap_hub:progress"
K_PANEL = "zap_panel:products"     # {at, rows:[{pid, state, modelid, zap_name, price, sog}]}
K_CLICKS = "zap_panel:clicks"      # {at, from, to, by_slug:{slug:n}, total}
K_BILLING = "zap_hub:billing"      # {amount, fixed, clicks, period, cpc}

K_ACTS = "zap_hub:vis_actions"     # {pid: {hidden, by, at}} — הסתרה/הצגה שבוצעה מהמסך (22/12)

CLICK_BURN = 20                    # קליקים בתקופה בלי אף מכירה = "משלמים בלי למכור"
CAP_CATS = {"מכשירים", "טאבלטים"}   # תחומים שבהם נפח מבדיל בין דגמים (מוצרי צל)


# ───────────────────────────── WooCommerce ─────────────────────────────
def _wc():
    base = os.getenv("WC_STORE_URL", "https://greenmobile.co.il").rstrip("/")
    return base, (os.getenv("WC_CONSUMER_KEY", ""), os.getenv("WC_CONSUMER_SECRET", ""))


_META_KEEP = ("_woocommerce_zap_disable", "_woocommerce_zap_product_name", "gm_parent_product_id")


def _catalog_all() -> list:
    """כל המוצרים המפורסמים — כל הקטגוריות, כולל מוסתרים מזאפ וכולל מוצרי צל."""
    base, auth = _wc()
    out, page = [], 1
    while page <= 30:
        r = requests.get(f"{base}/wp-json/wc/v3/products", auth=auth, timeout=90, params={
            "status": "publish", "per_page": 100, "page": page, "_fields":
            "id,name,slug,type,sku,price,permalink,stock_status,catalog_visibility,"
            "categories,meta_data,external_url,date_created"})
        rows = r.json() if r.ok else []
        if not isinstance(rows, list) or not rows:
            break
        for p in rows:
            p["meta"] = {m["key"]: str(m["value"]) for m in (p.pop("meta_data", None) or [])
                         if m.get("key") in _META_KEEP}
        out += rows
        page += 1
    return out


def _top_cats() -> list:
    base, auth = _wc()
    try:
        r = requests.get(f"{base}/wp-json/wc/v3/products/categories", auth=auth, timeout=60,
                         params={"parent": 0, "per_page": 100, "hide_empty": "true", "_fields": "id,name,count"})
        return [c for c in (r.json() if r.ok else []) if c.get("count")]
    except Exception as e:  # noqa: BLE001
        logger.warning("zap_hub: top cats failed: %s", e)
        return []


def _variations(pids: list, beat=None) -> dict:
    """מזהה מוצר משתנה → [{sku, label, cap}] — בבקשה אחת למוצר, 8 במקביל."""
    import zap_price
    base, auth = _wc()

    def one(pid):
        try:
            r = requests.get(f"{base}/wp-json/wc/v3/products/{pid}/variations", auth=auth,
                             timeout=60, params={"per_page": 100, "_fields": "sku,attributes,stock_status"})
            rows = r.json() if r.ok else []
        except Exception:  # noqa: BLE001
            rows = []
        out = []
        for v in rows if isinstance(rows, list) else []:
            attrs = v.get("attributes") or []
            out.append({"sku": str(v.get("sku") or ""),
                        "label": ", ".join(str(a.get("option") or "") for a in attrs if a.get("option")),
                        "cap": zap_price._cap_from_attrs(attrs) or "",
                        "instock": v.get("stock_status") != "outofstock"})
        return pid, out

    res, done = {}, 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for pid, rows in ex.map(one, pids):
            res[pid] = rows
            done += 1
            if beat and done % 20 == 0:
                beat(f"קורא וריאציות… {done}/{len(pids)}")
    return res


def _orders(days: int = 90) -> list:
    base, auth = _wc()
    after = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00")
    out, page = [], 1
    while page <= 40:
        r = requests.get(f"{base}/wp-json/wc/v3/orders", auth=auth, timeout=90, params={
            "after": after, "per_page": 100, "page": page, "status": "any",
            "_fields": "id,date_created,status,total,line_items,meta_data"})
        rows = r.json() if r.ok else []
        if not isinstance(rows, list) or not rows:
            break
        out += rows
        page += 1
    return out


_DEAD = {"cancelled", "failed", "pending", "refunded", "trash", "checkout-draft"}


def _is_zap(meta: dict) -> bool:
    """הזמנה שהגיעה מזאפ — לפי כל שדה ייחוס של WooCommerce, לא רק utm_source.
    ⚠️ זאפ לא מוסיף תמיד utm; לקוח שהגיע בהפניה רגילה נרשם כ-referral עם
    referrer=zap.co.il. ספירה לפי utm בלבד מחמיצה אותם ומציגה מוצר מוכר
    כ"משלמים בלי למכור" (אסי, 21/12/2026: "רק בוודאות של 200%")."""
    for k in ("_wc_order_attribution_utm_source", "_wc_order_attribution_referrer",
              "_wc_order_attribution_session_entry"):
        v = (meta.get(k) or "").lower()
        if "zap.co.il" in v or "utm_source=zap" in v or v == "zap":
            return True
    return False


def _sales(orders: list, since: datetime | None = None) -> dict:
    """מכירות לפי מוצר: מזאפ ומכל הערוצים — 30/90 יום, וגם מאז תחילת תקופת הקליקים."""
    now = datetime.now()
    per = {}
    tot = {"zap_orders_90": 0, "zap_rev_90": 0.0, "zap_orders_30": 0, "zap_rev_30": 0.0}
    for o in orders:
        if o.get("status") in _DEAD:
            continue
        meta = {m["key"]: str(m["value"]) for m in (o.get("meta_data") or [])}
        is_zap = _is_zap(meta)
        try:
            d = datetime.fromisoformat(str(o.get("date_created"))[:19])
        except Exception:  # noqa: BLE001
            continue
        r30 = (now - d).days <= 30
        if is_zap:
            tot["zap_orders_90"] += 1
            tot["zap_rev_90"] += float(o.get("total") or 0)
            if r30:
                tot["zap_orders_30"] += 1
                tot["zap_rev_30"] += float(o.get("total") or 0)
        for li in o.get("line_items") or []:
            pid = str(li.get("product_id") or "")
            if not pid:
                continue
            q, t = int(li.get("quantity") or 0), float(li.get("total") or 0)
            s = per.setdefault(pid, {"all_90": 0, "zap_90": 0, "zap_rev_90": 0.0, "zap_30": 0,
                                     "site_win": 0, "zap_win": 0})
            s["all_90"] += q
            if since and d >= since:
                s["site_win"] += q
                if is_zap:
                    s["zap_win"] += q
            if is_zap:
                s["zap_90"] += q
                s["zap_rev_90"] += t
                if r30:
                    s["zap_30"] += q
    tot["zap_rev_90"] = round(tot["zap_rev_90"])
    tot["zap_rev_30"] = round(tot["zap_rev_30"])
    return {"per": per, "tot": tot}


# ───────────────────────────── פאנל זאפ ─────────────────────────────
def panel_import(products: list | None = None, clicks: dict | None = None,
                 period_from: str = "", period_to: str = "", source: str = "manual") -> dict:
    """שמירת נתוני פאנל הסוחר. products: [{pid, state, modelid?, zap_name?, price?, sog?}]
    כש-state ∈ model / nomodel / nopage. clicks: {slug: n} לתקופת החיוב."""
    at = datetime.now().isoformat(timespec="seconds")
    out = {"ok": True}
    if products is not None:
        rows, seen = [], {}
        for p in products:
            try:
                pid = int(p.get("pid"))
            except (TypeError, ValueError):
                continue
            st = p.get("state") or "nomodel"
            # אותו מוצר מופיע בכמה קטגוריות בפאנל — שיוך לדגם גובר
            if pid in seen and not (st == "model" and seen[pid]["state"] != "model"):
                continue
            seen[pid] = {"pid": pid, "state": st, "modelid": int(p.get("modelid") or 0) or None,
                         "zap_name": str(p.get("zap_name") or "")[:160],
                         "price": p.get("price"), "sog": str(p.get("sog") or "")[:60]}
        rows = list(seen.values())
        db.sales_state_set(K_PANEL, json.dumps({"at": at, "source": source, "rows": rows},
                                               ensure_ascii=False))
        out["products"] = len(rows)
    if clicks is not None:
        by = {urllib.parse.unquote(str(k)): int(v) for k, v in clicks.items() if str(v).isdigit()}
        db.sales_state_set(K_CLICKS, json.dumps({"at": at, "source": source, "from": period_from,
                                                 "to": period_to, "by_slug": by,
                                                 "total": sum(by.values())}, ensure_ascii=False))
        out["clicks"] = sum(by.values())
    return out


def _load(k: str) -> dict:
    try:
        return json.loads(db.sales_state_get(k) or "{}") or {}
    except Exception:  # noqa: BLE001
        return {}


# ───────────────────── סנכרון פאנל מהתוסף (22/12, אסי: "משיכה יומית") ─────────────────────
K_SYNC = "zap_panel:sync"          # {ok_at, try_at, error, by, products, clicks}
K_SYNC_TOK = "zap_panel:sync_tok"  # {token: expires_ts} — חד-פעמי, מהכפתור במסך
K_SYNC_KEY = "zap_panel:sync_key"  # sha256 של מפתח התוסף (מסנכרן יומית לבד; מותר לו רק לכתוב נתוני פאנל)


def sync_start(by: str = "") -> dict:
    import hashlib
    import secrets
    import time
    tok, key = secrets.token_urlsafe(18), secrets.token_urlsafe(24)
    toks = {k: v for k, v in (_load(K_SYNC_TOK) or {}).items() if v > time.time()}
    toks[tok] = time.time() + 3600
    db.sales_state_set(K_SYNC_TOK, json.dumps(toks))
    db.sales_state_set(K_SYNC_KEY, json.dumps({"h": hashlib.sha256(key.encode()).hexdigest(), "by": by,
                                               "at": datetime.now().isoformat(timespec="seconds")}))
    return {"token": tok, "key": key}


def sync_auth(token: str = "", key: str = "") -> bool:
    import hashlib
    import hmac
    import time
    if token:
        toks = _load(K_SYNC_TOK) or {}
        if toks.get(token, 0) > time.time():
            return True
    if key:
        h = (_load(K_SYNC_KEY) or {}).get("h") or ""
        return bool(h) and hmac.compare_digest(h, hashlib.sha256(key.encode()).hexdigest())
    return False


def sync_ingest(products: list, clicks: dict, period_from: str, period_to: str,
                error: str = "", mode: str = "") -> dict:
    """נתונים מהתוסף: products = שורות GetProductsBySog מקוצרות; clicks = {slug: n} מדו"ח החיוב האחרון."""
    st = _load(K_SYNC) or {}
    now = datetime.now().isoformat(timespec="seconds")
    st.update(try_at=now, mode=mode or "")
    if error:
        st["error"] = str(error)[:200]
        db.sales_state_set(K_SYNC, json.dumps(st, ensure_ascii=False))
        return {"ok": False, "error": st["error"]}
    rows = []
    for p in products or []:
        pid = str(p.get("pid") or "").replace("bh-", "").strip()
        if not pid.isdigit():
            continue
        mid = str(p.get("modelid") or "").strip()
        zn = str(p.get("zap_name") or "")
        state = "model" if mid.isdigit() and mid != "0" else ("nopage" if "קטגוריה ללא" in zn else "nomodel")
        rows.append({"pid": pid, "state": state, "modelid": mid if state == "model" else None,
                     "zap_name": "" if state != "model" else zn, "price": p.get("price"), "sog": p.get("sog")})
    if len(rows) < 30:   # הגנה: דף ריק/שגיאה לא מוחק את התמונה הקיימת
        st["error"] = f"התקבלו רק {len(rows)} מוצרים מהפאנל — לא נשמר"
        db.sales_state_set(K_SYNC, json.dumps(st, ensure_ascii=False))
        return {"ok": False, "error": st["error"]}
    r = panel_import(rows, clicks if clicks is not None else None, period_from, period_to, f"extension {mode}".strip())
    st.update(ok_at=now, error="", products=r.get("products"), clicks=r.get("clicks"),
              period=f"{period_from}–{period_to}")
    db.sales_state_set(K_SYNC, json.dumps(st, ensure_ascii=False))
    return {"ok": True, **r}


def sync_status() -> dict:
    return _load(K_SYNC) or {}


def billing_set(amount: float, fixed: float = 0, clicks: int = 0, period: str = "") -> dict:
    """סכום חשבונית זאפ לתקופה → עלות לקליק. ⚠️ החיוב הקבוע לא נכנס לעלות-לקליק:
    הוא משולם גם בלי אף קליק, ולכן הוא לא שיקול בהחלטה על מוצר בודד."""
    clicks = clicks or int(_load(K_CLICKS).get("total") or 0)
    var = max(float(amount or 0) - float(fixed or 0), 0)
    cpc = round(var / clicks, 2) if clicks else None
    d = {"amount": amount, "fixed": fixed, "clicks": clicks, "period": period, "cpc": cpc,
         "at": datetime.now().isoformat(timespec="seconds")}
    db.sales_state_set(K_BILLING, json.dumps(d, ensure_ascii=False))
    return {"ok": True, **d}


# ───────────────────────────── הכרעה ─────────────────────────────
VERDICTS = {
    # קוד: (תווית, עדיפות — נמוך=דחוף, צבע)
    "hide_oos": ("להסתיר — אין מלאי", 0, "red"),
    "burn":     ("משלמים בלי למכור", 1, "orange"),
    "shadow":   ("צריך מוצרי צל", 2, "yellow"),
    "title":    ("לא משויך לדגם", 3, "yellow"),
    "show":     ("במלאי ולא בזאפ", 4, "blue"),
    "unproven": ("קליקים בלי מכירה מזוהה", 5, "gray"),
    "idle":     ("בזאפ בלי קליקים", 5, "gray"),
    "nopage":   ("קטגוריה בלי דפי דגם", 6, "gray"),
    "ok":       ("תקין", 7, "green"),
    "shadow_parent": ("מיוצג ע״י מוצרי צל", 8, "gray"),
    "off":      ("לא רלוונטי", 9, "none"),
}


def verdict(r: dict) -> tuple:
    sellable = r["site_stock"] in ("instock", "onbackorder")
    on_zap = r["on_zap"]
    if r.get("is_shadow_parent") and not on_zap:
        return "shadow_parent", ""
    if on_zap and not sellable:
        return "hide_oos", ("משלמים על קליקים למוצר שאי אפשר לקנות" if r["clicks"] else "")
    f = r.get("fam") or {"clicks": r["clicks"], "zap": r.get("zap_win", 0), "site": 0, "pos": 0}
    if on_zap and f["clicks"] >= CLICK_BURN and not f["zap"]:
        # ⚠️ "משלמים בלי למכור" רק בוודאות מלאה (אסי, 21/12/2026): אף הזמנה מזאפ,
        # **וגם** אף מכירה של המוצר בשום ערוץ — אתר (כל מקור) וקופה (כל הסניפים) —
        # מתחילת תקופת הקליקים. לקוח שלחץ בזאפ וקנה בוואטסאפ/בטלפון/בחנות לא מזוהה
        # כמכירת זאפ, ולכן מוצר שנמכר בערוץ אחר הוא "לא מוכח", לא "נשרף".
        if r.get("pos_ok") and not f["site"] and not f["pos"]:
            cut = r.get("cut_top5")
            pre = "0 יח׳ בקופה · " if (r.get("skus") and not r.get("pos_stock")) else ""
            tail = f"להוריד ₪{int(cut)} לטופ 5, או להסתיר" if cut and cut > 0 else "בדוק מחיר בדף, או הסתר"
            return "burn", f"{pre}{f['clicks']} קליקים · 0 מכירות בכל הערוצים — {tail}"
        why = (f"{f['clicks']} קליקים, אף הזמנה לא שויכה לזאפ — אבל נמכרו "
               f"{f['site']} באתר · {f['pos']} בקופה בתקופה; ייתכן שחלקן מזאפ")
        if not r.get("pos_ok"):
            why = f"{f['clicks']} קליקים בלי הזמנה מזאפ — נתוני קופה לא זמינים, לא ניתן לאמת"
        return "unproven", why
    if r.get("needs_shadow"):
        return "shadow", f"{len(r.get('caps') or [])} נפחים תחת כותרת אחת"
    if on_zap and r["zap_state"] == "nomodel" and not r["is_shadow"]:
        return "title", "לא משויך לדגם בזאפ"
    if not on_zap and sellable and not r["is_shadow"]:
        if r["zap_hidden"]:
            return "show", "מוסתר אצלנו — להחזיר?"
        return "show", ("לא נשלח בפיד" if not r["in_feed"] else "בפיד, טרם הופיע בפאנל")
    if on_zap and r["zap_state"] == "nopage":
        return "nopage", ""
    if on_zap and not r["clicks"] and not r["zap_90"]:
        return "idle", ""
    if on_zap:
        return "ok", ""
    return "off", ""


# ───────────────────────────── בנייה ─────────────────────────────
def _beat(msg: str, done: int = 0, total: int = 0):
    db.sales_state_set(K_PROG, json.dumps({"msg": msg, "done": done, "total": total,
                                           "beat": datetime.now().isoformat(timespec="seconds")},
                                          ensure_ascii=False))


def build() -> dict:
    import zap_price
    import zap_scan
    # ⚠️ חותמת = תחילת הקריאה. בנייה נמשכת ~5 דק׳, ופעולה שנעשתה באמצע נחשבה "ישנה מהתמונה"
    # ונעלמה מהמסך (2 צללים של Pixel 11 Pro XL, 22/12/2026).
    started = datetime.now().isoformat(timespec="seconds")
    _beat("קורא את הקטלוג…")
    cat = _catalog_all()
    if not cat:
        raise RuntimeError("הקטלוג ריק — WooCommerce לא זמין?")
    _beat("קורא את הפיד…")
    # ⚠️ הפיד בלי product_cat מחזיר ריק — קוראים לכל קטגוריית-על בנפרד (במקביל)
    tops = sorted({c["id"] for c in _top_cats()})
    feed = {}

    def _f(c):
        try:
            return zap_price.feed(c) or []
        except Exception as e:  # noqa: BLE001
            logger.warning("zap_hub: feed %s failed: %s", c, e)
            return []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for rows_ in ex.map(_f, tops):
            for f in rows_:
                if f.get("num"):
                    feed[str(f["num"])] = f
    if tops and not feed:
        # תחזוקה בוורדפרס / מפתח חסר — לא מסמנים 886 מוצרים "לא בפיד"
        raise RuntimeError("הפיד של זאפ ריק בכל הקטגוריות — נסה שוב בעוד כמה דקות")
    _beat("קורא מוצרי צל…")
    try:
        shmap = zap_price.shadow_map() or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("zap_hub: shadow_map failed: %s", e)
        shmap = {}
    _beat("קורא מלאי קופה…")
    stock = zap_scan._pos_stock() or {}
    variable = [str(p["id"]) for p in cat if p.get("type") == "variable"]
    var = _variations(variable, beat=lambda m: _beat(m))
    clk0 = _load(K_CLICKS)
    since = _parse_d(clk0.get("from")) or (datetime.now() - timedelta(days=30))
    _beat("קורא מכירות קופה…")
    try:
        pos_sold = {k: v.get("qty", 0) for k, v in db.sales_aggregate(since.strftime("%Y-%m-%d")).items()}
        pos_ok = bool(pos_sold)
    except Exception as e:  # noqa: BLE001
        logger.warning("zap_hub: POS sales failed: %s", e)
        pos_sold, pos_ok = {}, False
    _beat("קורא הזמנות (90 יום)…")
    try:
        sales = _sales(_orders(90), since)
    except Exception as e:  # noqa: BLE001
        logger.warning("zap_hub: orders failed: %s", e)
        sales = {"per": {}, "tot": {}}
    panel = _load(K_PANEL)
    pmap = {str(r["pid"]): r for r in panel.get("rows") or []}
    clk = _load(K_CLICKS)
    by_slug = clk.get("by_slug") or {}
    bill = _load(K_BILLING)
    cpc = bill.get("cpc")
    # סריקת דפי הדגם (מכשירים/אוזניות) — מיקום, הזול, כמה לחתוך
    scan = {}
    for c in zap_scan.ZAP_CATS:
        try:
            for r in (zap_scan.latest(c) or {}).get("rows") or []:
                pid = str(r.get("product_id") or r.get("id") or "")
                if pid and pid not in scan:
                    scan[pid] = r
        except Exception:  # noqa: BLE001
            pass

    shadow_ids = {str(sh["id"]) for v in shmap.values() for sh in v}
    slug_pid = {}
    rows = []
    for p in cat:
        pid = str(p["id"])
        slug = urllib.parse.unquote(p.get("slug") or "")
        slug_pid[slug] = pid
        meta = p.get("meta") or {}
        is_shadow = pid in shadow_ids or bool(meta.get("gm_parent_product_id"))
        vs = var.get(pid) or []
        if p.get("type") == "variable":
            skus = [(v["sku"], v["label"]) for v in vs if v["sku"]]
        elif is_shadow and meta.get("gm_parent_product_id"):
            cap = zap_price._cap_slug(p.get("external_url") or "") or ""
            skus = [(v["sku"], v["label"]) for v in var.get(meta["gm_parent_product_id"]) or []
                    if v["sku"] and (not cap or v["cap"] == cap)]
        else:
            skus = [(str(p.get("sku")), "")] if p.get("sku") else []
        pos = sum(int(stock.get(k, 0) or 0) for k, _ in skus)
        caps = sorted({v["cap"] for v in vs if v["cap"]})
        cats = [c.get("name") for c in (p.get("categories") or [])]
        pr = panel and pmap.get(pid)
        sc = scan.get(pid) or {}
        s = sales["per"].get(pid) or {}
        f = feed.get(pid)
        on_zap = bool(pr) if panel else bool(f)
        row = {
            "id": int(pid), "name": p.get("name") or "", "type": p.get("type"),
            "sku": skus[0][0] if len(skus) == 1 else "",
            "cats": cats[:3], "price": _num(p.get("price")), "url": p.get("permalink"),
            "site_stock": p.get("stock_status"), "cat_hidden": p.get("catalog_visibility") in ("hidden", "search"),
            "pos_stock": pos, "skus": len(skus),
            "sku_stock": [{"sku": k, "label": lab, "stock": int(stock.get(k, 0) or 0)} for k, lab in skus][:60],
            "in_feed": bool(f), "zap_hidden": meta.get("_woocommerce_zap_disable") == "yes",
            "zap_title": meta.get("_woocommerce_zap_product_name") or "",
            "is_shadow": is_shadow, "parent_id": int(meta["gm_parent_product_id"]) if meta.get("gm_parent_product_id", "").isdigit() else None,
            "shadows": [int(sh["id"]) for sh in shmap.get(pid) or []],
            "created": (p.get("date_created") or "") if is_shadow else "",
            "is_shadow_parent": bool(shmap.get(pid)),
            "caps": caps,
            "on_zap": on_zap,
            "zap_state": (pr or {}).get("state") if pr else ("feed" if f else "none"),
            "modelid": (pr or {}).get("modelid") or sc.get("modelid"),
            "zap_name": (pr or {}).get("zap_name") or "",
            "clicks": int(by_slug.get(slug, 0)),
            "zap_90": int(s.get("zap_90", 0)), "zap_30": int(s.get("zap_30", 0)),
            "zap_rev_90": round(s.get("zap_rev_90", 0)), "all_90": int(s.get("all_90", 0)),
            # בחלון הקליקים: מזאפ / כל ההזמנות באתר / קופה (כל הסניפים, לפי המק"טים)
            "zap_win": int(s.get("zap_win", 0)), "site_win": int(s.get("site_win", 0)),
            "pos_win": int(round(sum(pos_sold.get(k, 0) for k, _ in skus))),
            # סריקת דף הדגם
            "rank": sc.get("rank"), "sellers": sc.get("sellers"), "low": sc.get("low"),
            "low_seller": sc.get("low_seller"), "cut_top5": sc.get("cut_top5"),
            "gap_pct": sc.get("gap_pct"), "scan_reason": sc.get("reason") or "",
            "scan_cat": 1963 if sc and str(sc.get("cat")) == "1963" else (1934 if sc else None),
        }
        # צריך צללים: כמה נפחים, בתחום שבו נפח מבדיל, ואין צללים — או שהסריקה אמרה זאת
        row["needs_shadow"] = bool(sc.get("reason_code") == "needs_shadow" or (
            len(caps) > 1 and not row["is_shadow_parent"] and not is_shadow
            and (set(cats) & CAP_CATS) and (on_zap or row["in_feed"])))
        row["cost"] = round(row["clicks"] * cpc) if cpc else None
        rows.append(row)

    # משפחה = אב + מוצרי הצל שלו. ⚠️ הקליק נרשם על כתובת הצל והמכירה על האב (או
    # להפך) — בלי איחוד, מוצר שנמכר מזאפ דרך הצל שלו נראה "משלמים בלי למכור".
    fam = {}
    for r in rows:
        k = r["parent_id"] if (r["is_shadow"] and r["parent_id"]) else r["id"]
        f = fam.setdefault(k, {"clicks": 0, "zap": 0, "site": 0, "pos": 0})
        f["clicks"] += r["clicks"]
        f["zap"] += r["zap_win"]
        f["site"] += r["site_win"]
        f["pos"] = max(f["pos"], r["pos_win"])   # הצל נושא את מק"טי האב — לא לספור פעמיים
    for r in rows:
        f = fam[r["parent_id"] if (r["is_shadow"] and r["parent_id"]) else r["id"]]
        r["fam"] = f
        r["pos_ok"] = pos_ok
        r["verdict"], r["why"] = verdict(r)

    # קליקים על כתובות שכבר לא מפורסמות באתר — כסף שנשרף
    gone = sorted(([s, n] for s, n in by_slug.items() if n and s not in slug_pid
                   and not s.startswith("NAME:")), key=lambda x: -x[1])
    vc = {}
    for r in rows:
        vc[r["verdict"]] = vc.get(r["verdict"], 0) + 1
    tclk = int(clk.get("total") or 0)
    gone_n = sum(n for _, n in gone)
    oos_clk = sum(r["clicks"] for r in rows if r["verdict"] == "hide_oos")
    summary = {
        "products": len(rows),
        "on_zap": sum(1 for r in rows if r["on_zap"]),
        "model": sum(1 for r in rows if r["zap_state"] == "model"),
        "nomodel": sum(1 for r in rows if r["zap_state"] == "nomodel"),
        "nopage": sum(1 for r in rows if r["zap_state"] == "nopage"),
        "hidden": sum(1 for r in rows if r["zap_hidden"]),
        "in_feed": sum(1 for r in rows if r["in_feed"]),
        "clicks": tclk, "clicks_gone": gone_n, "clicks_oos": oos_clk,
        "clicks_from": clk.get("from"), "clicks_to": clk.get("to"),
        "cpc": cpc, "cost": round(tclk * cpc) if cpc else None,
        "burned": round((gone_n + oos_clk) * cpc) if cpc else None,
        "billing": bill or None,
        **(sales.get("tot") or {}),
        "verdicts": vc,
        "panel_at": panel.get("at"), "clicks_at": clk.get("at"),
        "sources": {"catalog": len(cat), "feed": len(feed), "panel": len(pmap),
                    "pos": len(stock), "scan": len(scan), "shadows": len(shadow_ids)},
    }
    snap = {"at": started, "rows": rows,
            "gone": gone[:200], "summary": summary,
            "verdict_labels": {k: {"label": v[0], "prio": v[1], "color": v[2]} for k, v in VERDICTS.items()}}
    db.sales_state_set(K_SNAP, json.dumps(snap, ensure_ascii=False))
    return snap


def _parse_d(s):
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s or "").strip(), fmt)
        except ValueError:
            pass
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def job():
    try:
        build()
    except Exception as e:  # noqa: BLE001
        logger.exception("zap_hub build failed")
        db.sales_state_set(K_PROG, json.dumps({"error": str(e)[:200],
                                               "beat": datetime.now().isoformat(timespec="seconds")},
                                              ensure_ascii=False))
        return
    db.sales_state_set(K_PROG, "")
    try:   # אחרי שהמסך כבר מעודכן — חיפוש הדגמים איטי בכוונה (זאפ) ולא מעכב אף אחד
        import zap_link
        zap_link.refresh(latest().get("rows") or [])
    except Exception:  # noqa: BLE001
        logger.exception("zap_link refresh failed")


def record_vis(pids, hidden: bool, by: str = "", at: str = ""):
    """נרשם מי הסתיר/הציג ומתי — כדי שכל המשתמשים יראו את אותו מצב מיד (התמונה עצמה
    נבנית כל 6 שעות), ושמוצר שסומן להסתרה אבל זאפ עוד מציג אותו יופיע "בתהליך"
    ולא ייראה אצל אחד מוסתר ואצל השני גלוי (אסי, 22/12/2026)."""
    acts = _load(K_ACTS) or {}
    now = datetime.now()
    acts = {k: v for k, v in acts.items()
            if (now - datetime.fromisoformat(v.get("at") or now.isoformat())).days < 30}
    for p in pids or []:
        acts[str(int(p))] = {"hidden": bool(hidden), "by": by or "", "at": at or now.isoformat(timespec="seconds")}
    db.sales_state_set(K_ACTS, json.dumps(acts, ensure_ascii=False))


def record_shadows(parent: int, created: list, by: str = "", parent_hidden: bool = True):
    """מוצרי צל שנוצרו עכשיו — נכנסים מיד למסך של כולם (לשונית "בתהליך"), בלי לחכות לבנייה הבאה."""
    now = datetime.now().isoformat(timespec="seconds")
    if parent_hidden:
        record_vis([parent], True, by, now)
    acts = _load(K_ACTS) or {}
    for d in created or []:
        acts[str(int(d["id"]))] = {"hidden": bool(d.get("hidden")), "by": by or "", "at": now, "kind": "shadow",
                                   "parent": int(parent), "name": d.get("title") or "",
                                   "price": d.get("price"), "url": d.get("url") or ""}
    db.sales_state_set(K_ACTS, json.dumps(acts, ensure_ascii=False))


def _add_new_shadows(snap: dict, acts: dict):
    rows = snap["rows"]
    by_id = {r["id"]: r for r in rows}
    for sid, a in acts.items():
        par = by_id.get(a.get("parent"))
        if a.get("kind") != "shadow" or not par:
            continue
        if int(sid) not in by_id:
            if (snap.get("at") or "") > (a.get("at") or ""):
                continue                 # התמונה חדשה מהפעולה והצל לא בה — נמחק בינתיים
            row = {**par, "id": int(sid), "name": a.get("name") or "", "type": "external", "sku": "",
                   "price": a.get("price"), "url": a.get("url") or par.get("url"), "is_shadow": True,
                   "parent_id": par["id"], "shadows": [], "is_shadow_parent": False, "in_feed": True,
                   "zap_hidden": False, "zap_title": a.get("name") or "", "on_zap": False, "zap_state": "feed",
                   "modelid": None, "zap_name": "", "clicks": 0, "cost": 0, "rank": None, "sellers": None,
                   "needs_shadow": False, "verdict": "show", "why": "נוצר — ממתין לסריקת זאפ",
                   "created": a.get("at") or ""}
            row.pop("vis_act", None)
            rows.append(row)
            by_id[int(sid)] = row
        elif (a.get("at") or "") > (snap.get("at") or "") and a.get("name"):
            # צל קיים שתוקן אחרי התמונה — בלי זה המסך הציג עוד שעות את הכותרת השבורה
            by_id[int(sid)].update(name=a["name"], zap_title=a["name"],
                                   price=a.get("price") or by_id[int(sid)].get("price"))
        if int(sid) not in (par.get("shadows") or []):
            par["shadows"] = (par.get("shadows") or []) + [int(sid)]
        par["is_shadow_parent"] = True


def _implied_pending(r: dict):
    """מצב ביניים גם בלי רישום פעולה (נעשה בווקומרס/בכלי אחר): מוסתר אצלנו אבל עוד בזאפ, או צל
    חדש שזאפ עוד לא קלט. ⚠️ בלי זה הם נחתו ב"מוסתרים" / ב"אפשר להוסיף" כאילו אין מה לחכות."""
    if r.get("vis_act"):
        return
    if r.get("zap_hidden") and r.get("on_zap"):
        r["vis_act"] = {"hidden": True, "by": "", "at": "", "pending": True}
    elif r.get("is_shadow") and r.get("parent_id") and not r.get("zap_hidden") and not r.get("on_zap") \
            and r.get("site_stock") != "outofstock":
        r["vis_act"] = {"hidden": False, "by": "", "at": r.get("created") or "", "kind": "shadow", "pending": True}


def overlay(snap: dict) -> dict:
    """מחיל על התמונה את הפעולות שבוצעו אחריה, ומסמן pending עד שפאנל זאפ משקף אותן:
    הסתרה — כל עוד המוצר עדיין מופיע בפאנל; הצגה — כל עוד עדיין לא מופיע."""
    acts = _load(K_ACTS) or {}
    snap_at = snap.get("at") or ""
    try:   # פעולות מלפני הרישום הזה (או מהמסך הישן) — מיומן הפעולות של zap_price, בלי "מי"
        import zap_price
        for pid, a in (zap_price.acts() or {}).items():
            if a.get("kind") in ("hidden", "shown") and str(pid) not in acts and (a.get("at") or "") > snap_at:
                acts[str(pid)] = {"hidden": a["kind"] == "hidden", "by": "", "at": a["at"]}
    except Exception:  # noqa: BLE001
        pass
    if not snap.get("rows"):
        return snap
    _add_new_shadows(snap, acts)
    for r in snap["rows"]:
        a = acts.get(str(r["id"]))
        if not a:
            _implied_pending(r)
            continue
        if snap_at > (a.get("at") or "") and bool(r.get("zap_hidden")) != bool(a.get("hidden")):
            _implied_pending(r)
            continue     # שונה מאז ישירות בווקומרס — הפעולה הישנה כבר לא בתוקף
        r["zap_hidden"] = bool(a["hidden"])
        pending = bool(r.get("on_zap")) if a["hidden"] else not r.get("on_zap")
        r["vis_act"] = {**a, "pending": pending}
    try:   # לא משויך ≠ אין דגם: מה שמצא החיפוש בזאפ (zap_link)
        import zap_link
        import zap_price
        zap_link.attach(snap["rows"], zap_link.load(), zap_price.acts() or {})
    except Exception as e:  # noqa: BLE001
        logger.warning("zap_hub links: %s", e)
    return snap


def latest() -> dict:
    return overlay(_load(K_SNAP))


def progress() -> dict:
    p = _load(K_PROG)
    if p and p.get("beat") and not p.get("error"):
        try:
            if (datetime.now() - datetime.fromisoformat(p["beat"])).total_seconds() > 300:
                db.sales_state_set(K_PROG, "")       # ת'רד שמת (deploy באמצע)
                return {}
        except Exception:  # noqa: BLE001
            pass
    return p
