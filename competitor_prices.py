"""
💲 מחירי מתחרים (KSP / מחסני חשמל) → מחיר שלנו = הנמוך מביניהם − 1%.

למה ככה (אסי, 14/12/2026): KSP ומחסני חשמל חוסמים איסוף אוטומטי (403 / "אימות אבטחה"),
ולא עוקפים את זה. האיסוף נעשה מהדפדפן של עובד: לחיצה על "סנכרן מחירי מתחרים" ב-GreenOS
(/competitors) → תוסף Chrome שלנו פותח את דפי הקטגוריה של כל רשת, קורא את המוצרים
והמחירים כפי שהם מוצגים, שולח לכאן וסוגר את הלשונית.

אחסון (app_settings):
  cmp_sources      — [{id, chain, label, url}]  (רשת חדשה/קטגוריה חדשה = שורה כאן)
  cmp_data:<chain> — {ts, items: [{name, price, oos, url, src}]}  (מיזוג כל הקטגוריות של הרשת)
  cmp_overrides    — {"<wc_id>": {"<chain>": "none" | "<url>"}}  (תיקון התאמה ידני)
  cmp_run:<token>  — {ts, expected: [source ids], got: {...}}

כלל התמחור (target_price):
  יש מחיר זמין (במלאי) באחת הרשתות → floor(min × 0.99)
  אין באף אחת → floor(מחיר המילטון × 0.99)
"""
from __future__ import annotations

import json
import math
import re
import secrets
import time

import db

CHAINS = {"ksp": "KSP", "payngo": "מחסני חשמל"}
DEFAULT_SOURCES = [
    {"id": "ksp-eufy", "chain": "ksp", "label": "KSP · שואבים רובוטיים",
     "url": "https://ksp.co.il/web/search?q=%D7%A9%D7%95%D7%90%D7%91%20%D7%A8%D7%95%D7%91%D7%95%D7%98%D7%99"},
    {"id": "payngo-eufy", "chain": "payngo", "label": "מחסני חשמל · eufy",
     "url": "https://www.payngo.co.il/catalogsearch/result/?q=eufy"},
]
DISCOUNT = 0.01
SANITY = (0.5, 1.6)   # התאמה שמחירה מחוץ ל-50%–160% ממחיר המילטון = כנראה מוצר אחר (אביזר/באנדל)
_ACCESSORY = ("אביזר", "ערכת", "ערכה ל", "מברשת", "שקית", "מסנן", "פילטר", "מטלית", "מטליות",
              "נוזל", "קפסול", "kit", "bag", "filter", "brush", "mop pad", "replacement", "חלקי", "כיסוי")
_QUAL = ("pro", "max", "plus", "ultra", "lite", "mini", "se")
_BRANDS = ("eufy", "anker", "xiaomi", "roborock", "dreame", "samsung")
# סוללות גיבוי (15/12): שם הסדרה אצלם ≠ אצלנו → מוצר אחר (Zolo 30W ≠ Anker 323); ומאפיין ייחודי אצלנו
# חייב להופיע אצלם (MagGo+Apple Watch A1657 הותאם ל-Nano 45W כי רק "10000mah" היה טוקן-דגם).
_LINES = ("zolo", "nano", "maggo", "prime", "powercore", "slim", "323", "335")
_MUST = ("watch", "qi2", "magsafe")


# ── אחסון ─────────────────────────────────────────────────────────
def _jget(key, default):
    try:
        v = db.setting_get(key)
        return json.loads(v) if v else default
    except Exception:  # noqa: BLE001
        return default


def _jset(key, val, by="cmp"):
    db.setting_set(key, json.dumps(val, ensure_ascii=False), by)


_OLD_DEFAULT_URLS = {"https://ksp.co.il/web/search/?q=eufy"}


def sources() -> list:
    s = _jget("cmp_sources", None)
    if s and any(x.get("url") in _OLD_DEFAULT_URLS for x in s):
        # 14/12: חיפוש "eufy" ב-KSP מחזיר רק מצלמות (16 תוצאות) → חיפוש "שואב רובוטי" (62, כל המותגים)
        s = [x for x in s if x.get("url") not in _OLD_DEFAULT_URLS] + [DEFAULT_SOURCES[0]]
        _jset("cmp_sources", s)
    if s is None:
        _jset("cmp_sources", DEFAULT_SOURCES)
        s = DEFAULT_SOURCES
    return s


def set_sources(lst: list, by=""):
    clean = []
    for i, s in enumerate(lst or []):
        chain = str(s.get("chain") or "").strip()
        url = str(s.get("url") or "").strip()
        if chain not in CHAINS or not url.startswith("https://"):
            continue
        clean.append({"id": str(s.get("id") or f"{chain}-{i}")[:40], "chain": chain,
                      "label": str(s.get("label") or CHAINS[chain])[:60], "url": url})
    _jset("cmp_sources", clean, by)
    return clean


def chain_data(chain) -> dict:
    return _jget(f"cmp_data:{chain}", {"ts": 0, "items": []})


def overrides() -> dict:
    return _jget("cmp_overrides", {})


def set_override(wc_id, chain, value, by=""):
    o = overrides()
    o.setdefault(str(wc_id), {})
    if value in (None, ""):
        o[str(wc_id)].pop(chain, None)
    else:
        o[str(wc_id)][chain] = value
    _jset("cmp_overrides", o, by)


# ── ריצה / קליטה מהתוסף ───────────────────────────────────────────
def start_run(by="") -> dict:
    tok = secrets.token_urlsafe(18)
    src = sources()
    _jset(f"cmp_run:{tok}", {"ts": time.time(), "by": by, "expected": [s["id"] for s in src], "got": {}})
    db.setting_set("cmp_last_run_token", tok, by)
    return {"token": tok, "sources": src}


def run_status(tok) -> dict | None:
    return _jget(f"cmp_run:{tok}", None)


def ingest(tok, source_id, items, page_url="") -> dict:
    run = run_status(tok)
    if not run or time.time() - run["ts"] > 3600:
        raise ValueError("טוקן סנכרון לא תקף או פג (שעה)")
    src = next((s for s in sources() if s["id"] == source_id), None)
    if not src:
        raise ValueError("מקור לא מוכר")
    clean = []
    for it in items or []:
        try:
            price = float(str(it.get("price")).replace(",", ""))
        except (TypeError, ValueError):
            continue
        name = re.sub(r"\s+", " ", str(it.get("name") or "")).strip()
        if not name or price <= 0:
            continue
        clean.append({"name": name[:200], "price": round(price, 2), "oos": bool(it.get("oos")),
                      "url": str(it.get("url") or "")[:300], "src": source_id})
    # מיזוג: מחליפים רק את הפריטים של המקור הזה, שומרים את שאר הקטגוריות של אותה רשת
    cd = chain_data(src["chain"])
    keep = [x for x in cd.get("items", []) if x.get("src") != source_id]
    cd = {"ts": time.time(), "items": keep + clean}
    _jset(f"cmp_data:{src['chain']}", cd)
    run["got"][source_id] = {"n": len(clean), "ts": time.time(), "url": page_url[:300]}
    _jset(f"cmp_run:{tok}", run)
    return {"ok": True, "n": len(clean), "done": set(run["expected"]) <= set(run["got"])}


# ── התאמה ─────────────────────────────────────────────────────────
def _norm(s: str) -> str:
    s = (s or "").lower().replace("‎", "").replace("‏", "")
    s = re.sub(r"\b([a-z]{1,2})\s+(\d)", r"\1\2", s)   # "E 25" → "e25" (לא "zolo 10000")
    # סוללות גיבוי (15/12): "10,000mAh" / "10000 mAh" / "10K" → "10000mah"; "30 W" → "30w"
    s = re.sub(r"(\d),(\d{3})", r"\1\2", s)
    s = re.sub(r"(\d)\s+(mah|w)\b", r"\1\2", s)
    s = re.sub(r"\b(\d{1,3})k\b", r"\g<1>000mah", s)
    return re.sub(r"[^\w֐-׿]+", " ", s)


def _tokens(s: str) -> set:
    return set(_norm(s).split())


def match_candidates(our_name: str, items: list, ref_price: float | None) -> list:
    """מועמדים מדורגים. חובה: אותו מותג + כל טוקני הדגם (עם ספרה) + אותם מסווגים (pro/max…)."""
    ours = _tokens(our_name)
    model = {t for t in ours if re.search(r"\d", t) and re.search(r"[a-z]", t)}
    brand = {t for t in ours if t in _BRANDS}
    qual = {t for t in ours if t in _QUAL}
    if not model:
        return []
    out = []
    for it in items:
        th = _tokens(it["name"])
        if not model <= th:
            continue
        if brand and not (brand & th) and not ({"eufy", "anker"} & brand and {"eufy", "anker"} & th):
            continue
        if {t for t in th if t in _QUAL} != qual:
            continue
        if {t for t in th if t in _LINES} - ours:
            continue
        _feat = lambda ts: ({"wireless"} if ts & {"qi2", "magsafe", "אלחוטית", "אלחוטי"} else set()) | (ts & {"watch"})
        if _feat(ours) != _feat(th):
            continue                                   # אלחוטי/שעון אצל אחד בלבד = מוצר אחר
        if {t for t in ours if t in _LINES and t.isdigit()} - th:
            continue                                   # 323/335 = מספר דגם, חובה גם אצלם
        ow = {t for t in ours if re.fullmatch(r"\d+(\.\d+)?w", t)}
        tw = {t for t in th if re.fullmatch(r"\d+(\.\d+)?w", t)}
        if ow and tw and not (ow & tw):
            continue
        low = it["name"].lower()
        if any(a in low for a in _ACCESSORY):
            continue
        ok_price = True
        if ref_price:
            r = it["price"] / ref_price
            ok_price = SANITY[0] <= r <= SANITY[1]
        extra = len(th - ours)
        out.append({**it, "ok_price": ok_price, "score": len(ours & th) * 10 - extra})
    out.sort(key=lambda x: (not x["ok_price"], -x["score"], x["price"]))
    return out


def best_offer(wc_id, our_name, chain, ref_price) -> dict:
    """{'state': 'ok'|'oos'|'none'|'excluded'|'nodata', 'price', 'name', 'url', 'cands'}"""
    cd = chain_data(chain)
    if not cd.get("items"):
        return {"state": "nodata"}
    ov = overrides().get(str(wc_id), {}).get(chain)
    if ov == "none":
        return {"state": "excluded"}
    items = cd["items"]
    if ov:
        hit = [x for x in items if x.get("url") == ov]
        if not hit:
            return {"state": "none", "note": "ההתאמה הידנית לא נמצאה בסריקה האחרונה"}
        x = hit[0]
        return {"state": "oos" if x["oos"] else "ok", "price": x["price"], "name": x["name"],
                "url": x["url"], "manual": True, "cands": []}
    cands = match_candidates(our_name, items, ref_price)
    good = [c for c in cands if c["ok_price"]]
    if not good:
        return {"state": "none", "cands": cands[:5]}
    instock = [c for c in good if not c["oos"]]
    x = min(instock, key=lambda c: c["price"]) if instock else good[0]
    return {"state": "oos" if not instock else "ok", "price": x["price"], "name": x["name"],
            "url": x["url"], "cands": cands[:5]}


def target_price(wc_id, our_name, hamilton_price) -> dict:
    """המחיר שלנו לפי הכלל + פירוט לכל רשת."""
    per = {ch: best_offer(wc_id, our_name, ch, hamilton_price) for ch in CHAINS}
    avail = [v["price"] for v in per.values() if v.get("state") == "ok"]
    if all(v.get("state") == "nodata" for v in per.values()):
        # עוד לא נסרקה אף רשת — לא מנחשים "לא נמכר אצלם"; נשארים על מחיר המילטון כמו שהוא
        return {"price": hamilton_price, "basis": "nodata", "chains": per}
    if avail:
        base, basis = min(avail), "competitor"
    elif hamilton_price:
        base, basis = hamilton_price, "hamilton"
    else:
        return {"price": None, "basis": None, "chains": per}
    return {"price": math.floor(base * (1 - DISCOUNT)), "basis": basis, "base": base, "chains": per}


def freshness() -> dict:
    return {ch: chain_data(ch).get("ts") or 0 for ch in CHAINS}
