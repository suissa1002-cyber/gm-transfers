"""צללים בזאפ עוקבים אחרי המלאי **באתר**: תצורה שאזלה — הצל מוסתר, חזרה — הצל חוזר.

כללים (אסי, 22/12/2026):
  • קובע המלאי באתר, לא בקופה — יש מוצרים שמשיגים מהספק אחרי הרכישה.
  • מה שאדם הסתיר ידנית לא חוזר לבד. מחזירים רק מה שהאוטומציה הסתירה.
  • אדם שהציג ידנית צל שאזל — לא מסתירים שוב עד שהמלאי חוזר ואוזל מחדש.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime

import requests

import db
import zap_shadow

logger = logging.getLogger("transfers.zapstock")
K_AUTO = "zap_stock:auto"          # {shadow_id: {"st": "hidden"|"override", "at": iso}}
MAX_HIDE = 10                      # יותר מזה בסבב אחד = כנראה תקלת נתונים, לא מלאי
BY_OUT, BY_BACK = "אוטומטי (אזל באתר)", "אוטומטי (חזר למלאי)"
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|mm)", re.I)


def _sizes(t) -> set:
    return {f"{float(n):g}{u.lower()}" for n, u in _SIZE.findall(str(t or ""))}


def config_vars(shadow: dict, vs: list) -> tuple:
    """(וריאציות התצורה בלי תלות בצבע, מתוכן אלה שבצבע שבקישור). ריק = לא זוהה, לא נוגעים."""
    sa = zap_shadow.url_attrs(shadow.get("url") or "")
    rows, colors, dims = [], set(), set()
    for v in vs:
        attrs = [a for a in (v.get("attributes") or []) if a.get("option")]
        ua = zap_shadow.url_attrs(v.get("permalink") or "")
        cs = {str(a.get("slug") or "").lower() for a in attrs if zap_shadow._is_color(a)}
        colors |= cs
        dims |= set(ua) - cs
        opts = [a["option"] for a in attrs if not zap_shadow._is_color(a) and not zap_shadow._is_importer(a)]
        rows.append((v, ua, set().union(*[_sizes(o) for o in opts]) if opts else set()))
    keys = set(sa) - colors
    if not dims:
        cfg = rows
    else:
        cfg = [r for r in rows if keys & set(r[1]) and all(r[1].get(k) == sa[k] for k in keys & dims)] \
            if keys & dims else []
        if not cfg:        # ערך/מאפיין ישן בקישור (‎12gb512gb‎) — לפי הנפח/הגודל שבכותרת
            t = _sizes(shadow.get("zap_title") or shadow.get("name"))
            cfg = [r for r in rows if r[2] and r[2] <= t]
    ck = [k for k in sa if k in colors]
    exact = [r for r in cfg if ck and all(r[1].get(k) == sa[k] for k in ck)]
    return [r[0] for r in cfg], [r[0] for r in exact]


def in_stock(shadows: list, vs: list) -> dict:
    """{shadow_id: True/False/None}. None = לא זוהה. שני צללים על אותה תצורה (נבדלים בצבע) — כל אחד
    לפי הצבע שלו; צל יחיד לתצורה — מספיק שצבע אחד במלאי."""
    live = lambda L: any(v.get("stock_status") != "outofstock" and float(v.get("price") or 0) > 1 for v in L)  # noqa: E731
    cfgs = {s["id"]: config_vars(s, vs) for s in shadows}
    out = {}
    for sid, (cfg, exact) in cfgs.items():
        ids = {v["id"] for v in cfg}
        twin = any(o != sid and {v["id"] for v in c[0]} == ids for o, c in cfgs.items())
        out[sid] = None if not cfg else live(exact if twin and exact else cfg)
    return out


def decide(sid, hidden: bool, stock, auto: dict, act: dict) -> str:
    """'' / 'hide' / 'show' / 'forget' (אדם הסתיר) / 'override' (אדם הציג)."""
    a = auto.get(str(sid)) or {}
    human = bool(act) and not str(act.get("by") or "").startswith("אוטומטי") and (act.get("at") or "") > (a.get("at") or "")
    if stock is None:
        return ""
    if a.get("st") == "hidden":
        if human and act.get("hidden"):
            return "forget"
        if not hidden:
            return "forget" if stock else "override"
        return "show" if stock else ""
    if a.get("st") == "override":
        return "forget" if stock or hidden else ""
    return "hide" if not hidden and not stock else ""


def _parent(pid):
    """(מפורסם?, וריאציות) או None כשהאתר לא ענה כמו שצריך — ואז לא נוגעים."""
    import zap_price
    base, auth = zap_price._wc()
    r = requests.get(f"{base}/wp-json/wc/v3/products/{pid}", auth=auth, timeout=45,
                     params={"_fields": "id,type,status,stock_status"})
    p = r.json() if r.ok else {}
    if not isinstance(p, dict) or not p.get("id"):
        return None
    if p.get("status") != "publish":
        return False, []
    if p.get("type") != "variable":
        return None
    vs, page = [], 1
    while page <= 5:
        rv = requests.get(f"{base}/wp-json/wc/v3/products/{pid}/variations", auth=auth, timeout=60, params={
            "per_page": 100, "page": page, "_fields": "id,price,stock_status,attributes,permalink"})
        L = rv.json() if rv.ok else None
        if not isinstance(L, list):
            return None
        vs += L
        if len(L) < 100:
            break
        page += 1
    return (True, vs) if vs else None


def run(dry: bool = True, adopt: list | None = None) -> dict:
    """adopt = צללים שכבר מוסתרים ידנית וצריכים לחזור לבד כשהמלאי חוזר."""
    import zap_hub
    import zap_price
    auto = json.loads(db.sales_state_get(K_AUTO) or "{}")
    acts = zap_hub._load(zap_hub.K_ACTS) or {}
    now = datetime.now().isoformat(timespec="seconds")
    for s in adopt or []:
        auto[str(int(s))] = {"st": "hidden", "at": now}
    plan, unknown = [], []
    zap_price._shadow_cache_clear()
    for pid, shadows in zap_price.shadow_map().items():
        try:
            got = _parent(pid)
        except Exception as e:  # noqa: BLE001
            logger.warning("zap stock: parent %s failed: %s", pid, e)
            got = None
        if got is None:
            unknown += [s["id"] for s in shadows]
            continue
        pub, vs = got
        st = in_stock(shadows, vs) if pub else {s["id"]: False for s in shadows}
        for s in shadows:
            if st[s["id"]] is None:
                unknown.append(s["id"])
            do = decide(s["id"], bool(s.get("hidden")), st[s["id"]], auto, acts.get(str(s["id"])) or {})
            if do:
                plan.append({"id": s["id"], "do": do, "name": s.get("zap_title") or s.get("name")})
    res = {"ok": True, "dry": dry, "plan": plan, "unknown": unknown, "failed": []}
    hides = [x for x in plan if x["do"] == "hide"]
    if len(hides) > MAX_HIDE:
        res.update(ok=False, error=f"{len(hides)} צללים אמורים לרדת בבת אחת — נעצר לבדיקה, לא הוסתר כלום")
        return res
    if dry:
        return res
    for x in plan:
        k = str(x["id"])
        if x["do"] in ("hide", "show"):
            hide = x["do"] == "hide"
            r = zap_price.zap_visibility(int(x["id"]), hide)
            if not r.get("ok"):
                res["failed"].append(x["id"])
                continue
            zap_hub.record_vis([x["id"]], hide, BY_OUT if hide else BY_BACK)
            if hide:
                auto[k] = {"st": "hidden", "at": datetime.now().isoformat(timespec="seconds")}
            else:
                auto.pop(k, None)
        elif x["do"] == "override":
            auto[k] = {"st": "override", "at": now}
        else:
            auto.pop(k, None)
    if plan or adopt:
        db.sales_state_set(K_AUTO, json.dumps(auto, ensure_ascii=False))
        logger.info("zap stock: %s", [(x["id"], x["do"]) for x in plan])
    return res
