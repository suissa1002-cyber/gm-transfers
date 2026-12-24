"""
🔎 בדיקות מתחרים — השוואות מחיר לפי יצרן, כל אחת בעמוד משלה (אסי, 24/12/2026).

למה מודול נפרד מ-competitor_prices: שם חי Anker/eufy — המחיר באתר מתעדכן שם **לבד** מול המילטון.
כאן שום מחיר לא משתנה לבד: סריקה → התאמה → הצעת מבצע עם תאריך סיום → אישור בעלים → עדכון באתר.
כל בדיקה מחזיקה מקורות, נתונים והתאמות משלה, וסנכרון של אחת לא נוגע באחרות.

איך נאסף:
  mode=ext    — KSP / מחסני חשמל / אייבורי חוסמים איסוף אוטומטי מהשרת, ולא עוקפים את זה: תוסף ה-Chrome קורא מהדפדפן של העובד.
  mode=server — אתרים שמגישים את דף החיפוש כרגיל (באג, כל אתר שמוסיפים) — השרת קורא את הדף.
                אתר שמחזיר חסימה/אימות → מדווחים, לא מנסים לעקוף.

⚠️ KSP: ברשימת החיפוש `price` = המחיר ה**רגיל**; מחיר המבצע מופיע רק בפריסת התשלומים
   (estimated_payment × מספר תשלומים). נבדק 24/12 על 28 מוצרים מול המבצע באתר — 28/28 זהה.
   בתשלום אחד מדויק; בכמה תשלומים מעוגל → approx.
⚠️ תאריך סיום: רק אייבורי מפרסמת. ב-KSP `priceValidUntil` זהה לכל המוצרים = לא תאריך מבצע.

אחסון (app_settings): cmpc_ids · cmpc:<id> · cmpc:<id>:data · :ours · :ovr · :plan · :log · cmpc_run:<token>
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date, datetime
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

import requests

import db

logger = logging.getLogger("transfers.cmpchecks")

CHAINS = {
    "ksp": {"name": "KSP", "mode": "ext", "host": "ksp.co.il",
            "search": "https://ksp.co.il/web/search?q={q}"},
    "payngo": {"name": "מחסני חשמל", "mode": "ext", "host": "www.payngo.co.il",
               "search": "https://www.payngo.co.il/catalogsearch/result/?q={q}"},
    "bug": {"name": "באג", "mode": "server", "host": "www.bug.co.il",
            "search": "https://www.bug.co.il/search?q={q}"},
    "ivory": {"name": "אייבורי", "mode": "ext", "host": "www.ivory.co.il",
              "search": "https://www.ivory.co.il/catalog.php?act=cat&q={q}"},
}
MAX_PAGES = 15
MAX_PRODUCTS = 20     # מוצרים שנבחרו אחד אחד: חיפוש לכל מוצר בכל רשת
PRODUCT_PAGES = 2     # חיפוש של דגם מסוים — התוצאות הראשונות מספיקות
RUN_TTL = 3600
_LOCK = threading.RLock()


# ── אחסון ─────────────────────────────────────────────────────────
def _jget(key, default):
    try:
        v = db.setting_get(key)
        return json.loads(v) if v else default
    except Exception:  # noqa: BLE001
        return default


def _jset(key, val, by="cmpc"):
    db.setting_set(key, json.dumps(val, ensure_ascii=False), by)


def chains() -> dict:
    """רשתות מובנות + אתרים שהוסיפו מהמסך."""
    return {**CHAINS, **_jget("cmpc_chains", {})}


def ids() -> list:
    return _jget("cmpc_ids", [])


def get(cid) -> dict | None:
    return _jget(f"cmpc:{cid}", None)


def checks() -> list:
    return [c for c in (get(i) for i in ids()) if c]


def _host_ok(url: str) -> bool:
    """רק אתר ציבורי ב-https — שלא יהיה אפשר להפנות את השרת לכתובת פנימית."""
    import ipaddress
    import socket
    u = urlparse(url or "")
    if u.scheme != "https" or not u.hostname or u.username or u.port not in (None, 443):
        return False
    try:
        infos = socket.getaddrinfo(u.hostname, 443, proto=socket.IPPROTO_TCP)
        return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except Exception:  # noqa: BLE001
        return False


def add_chain(name: str, url: str, by="") -> str:
    """אתר חדש: מזהה לפי הדומיין. מחזיר את מזהה הרשת (קיים או חדש)."""
    host = (urlparse(url).hostname or "").lower()
    bare = host.removeprefix("www.") if hasattr(host, "removeprefix") else re.sub(r"^www\.", "", host)
    for k, c in chains().items():
        if re.sub(r"^www\.", "", c["host"]) == bare:
            return k
    cid = "x-" + re.sub(r"[^a-z0-9]+", "-", bare)[:30].strip("-")
    with _LOCK:
        cur = _jget("cmpc_chains", {})
        cur[cid] = {"name": (name or bare)[:40], "mode": "server", "host": host, "search": ""}
        _jset("cmpc_chains", cur, by)
    return cid


def _clean_sources(lst, brands) -> list:
    out, seen, ch = [], set(), chains()
    for s in lst or []:
        chain, url = str(s.get("chain") or ""), str(s.get("url") or "").strip()
        if chain not in ch or not url.startswith("https://") or (chain, url) in seen:
            continue
        host = (urlparse(url).hostname or "").lower()
        if re.sub(r"^www\.", "", host) != re.sub(r"^www\.", "", ch[chain]["host"]):
            raise ValueError(f"הכתובת לא שייכת ל-{ch[chain]['name']}: {url[:80]}")
        seen.add((chain, url))
        sid = str(s.get("id") or "")
        if not re.fullmatch(r"[\w-]{1,40}", sid) or any(x["id"] == sid for x in out):
            sid = f"{chain}-{secrets.token_hex(3)}"
        pid = str(s.get("pid") or "")
        out.append({"id": sid, "chain": chain, "url": url, **({"pid": int(pid)} if pid.isdigit() else {}),
                    "label": (str(s.get("label") or "").strip() or ch[chain]["name"])[:60]})
    return out


def clean_brands(lst) -> list:
    """יצרן שלם, או יצרן + קטגוריות נבחרות (cats). q = מה לחפש אצל הרשתות עבור הקטגוריה."""
    out = {}
    for b in lst or []:
        if not str(b.get("id") or "").isdigit():
            continue
        name, cats = str(b.get("name") or "")[:60], {}
        for c in b.get("cats") or []:
            if str(c.get("id") or "").isdigit():
                cn = str(c.get("name") or "")[:60]
                cats[int(c["id"])] = {"id": int(c["id"]), "name": cn,
                                      "q": (str(c.get("q") or "").strip() or f"{name.lower()} {cn}")[:100]}
        out[int(b["id"])] = {"id": int(b["id"]), "name": name, **({"cats": list(cats.values())} if cats else {})}
    return list(out.values())


def brand_label(b) -> str:
    return b["name"] + (f" ({', '.join(c['name'] for c in b['cats'])})" if b.get("cats") else "")


def _targets(b) -> list:
    """מה מחפשים ליצרן: [(טקסט חיפוש, תווית)] — היצרן כולו, או חיפוש אחד לכל קטגוריה."""
    if b.get("cats"):
        return [(c["q"], f"{b['name']} · {c['name']}") for c in b["cats"]]
    return [(b["name"].lower(), b["name"])]


def default_sources(brands: list, chain_ids: list, products=()) -> list:
    out, ch = [], chains()
    for c in chain_ids:
        tpl = (ch.get(c) or {}).get("search")
        for q, label in [t for b in brands for t in _targets(b)] if tpl else []:
            out.append({"chain": c, "label": f"{ch[c]['name']} · {label}", "url": tpl.format(q=quote(q))})
        for p in products if tpl else []:
            out.append({"chain": c, "label": f"{ch[c]['name']} · {p['q']}", "pid": p["id"],
                        "url": tpl.format(q=quote(p["q"]))})
    return out


def clean_products(lst) -> list:
    out = {}
    for p in lst or []:
        if str(p.get("id") or "").isdigit():
            name = str(p.get("name") or "")[:200]
            out[int(p["id"])] = {"id": int(p["id"]), "name": name, "brand": str(p.get("brand") or "")[:60],
                                 "q": (str(p.get("q") or "").strip() or search_text(name, p.get("brand")))[:100]}
    if len(out) > MAX_PRODUCTS:
        raise ValueError(f"אפשר לבחור עד {MAX_PRODUCTS} מוצרים בבדיקה אחת")
    return list(out.values())


def save(cid, name, brands, sources, by="", products=()) -> dict:
    name = (name or "").strip()[:60]
    brands = clean_brands(brands)
    if not name:
        raise ValueError("חסר שם לבדיקה")
    products = clean_products(products)
    if not brands and not products:
        raise ValueError("צריך לבחור לפחות יצרן אחד או מוצר אחד")
    src = _clean_sources(sources, brands)
    if not src:
        raise ValueError("צריך לפחות מקור סריקה אחד")
    with _LOCK:
        old = get(cid) if cid else None
        if cid and not old:
            raise ValueError("הבדיקה לא נמצאה")
        cid = cid or secrets.token_hex(4)
        c = {**(old or {"created_at": time.time(), "created_by": by}), "id": cid, "name": name,
             "brands": brands, "products": products, "sources": src, "updated_at": time.time(), "updated_by": by}
        _jset(f"cmpc:{cid}", c, by)
        if cid not in ids():
            _jset("cmpc_ids", ids() + [cid], by)
        # מקור שהוסר — גם הנתונים שלו לא משתתפים יותר
        d = _jget(f"cmpc:{cid}:data", {})
        keep = {s["id"]: s["url"] for s in src}
        old_url = {s["id"]: s["url"] for s in (old or {}).get("sources", [])}
        _jset(f"cmpc:{cid}:data", {k: v for k, v in d.items() if k in keep and old_url.get(k) == keep[k]}, by)
    return c


def archive(cid, by=""):
    """מסירה מהרשימה. הנתונים נשארים שמורים (אפשר לשחזר)."""
    with _LOCK:
        c = get(cid)
        if not c:
            raise ValueError("הבדיקה לא נמצאה")
        c["archived"] = True
        _jset(f"cmpc:{cid}", c, by)
        _jset("cmpc_ids", [i for i in ids() if i != cid], by)
        _jset("cmpc_archived", list(dict.fromkeys(_jget("cmpc_archived", []) + [cid])), by)


# ── המוצרים שלנו ──────────────────────────────────────────────────
def _wc():
    return (os.getenv("WC_STORE_URL", "https://greenmobile.co.il").rstrip("/"),
            (os.getenv("WC_CONSUMER_KEY", ""), os.getenv("WC_CONSUMER_SECRET", "")))


def _f(v):
    try:
        x = float(v)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


_FIELDS = ("id,name,type,price,regular_price,sale_price,date_on_sale_to,stock_status,sku,permalink,"
           "catalog_visibility,brands,categories,status")


def _products(**params) -> list:
    base, auth = _wc()
    r = requests.get(f"{base}/wp-json/wc/v3/products", auth=auth, timeout=60,
                     params={"status": "publish", "_fields": _FIELDS, **params})
    r.raise_for_status()
    # external = מוצר צל של זאפ, לא מוצר שלנו להשוואה
    return r.json()


def _ours_row(p, brand="") -> dict:
    brand = brand or _html.unescape(((p.get("brands") or [{}])[0] or {}).get("name") or "")
    return {"id": p["id"], "name": _html.unescape(p["name"]), "type": p["type"],
            "price": _f(p["price"]), "regular": _f(p["regular_price"]),
            "sale": _f(p["sale_price"]), "until": (p.get("date_on_sale_to") or "")[:10],
            "stock": p["stock_status"] == "instock", "sku": p.get("sku") or "",
            "url": p["permalink"], "brand": brand}


def search_ours(q: str) -> list:
    """חיפוש מוצר באתר שלנו לפי שם או מספר מוצר, לבחירה בבדיקה."""
    q = (q or "").strip()[:80]
    if len(q) < 2:
        return []
    js = _products(include=q, per_page=5) if q.isdigit() and len(q) >= 4 else []
    js = js or _products(search=q, per_page=30)
    out = [_ours_row(p) for p in js if p["type"] in ("simple", "variable")]
    return [{**{k: x[k] for k in ("id", "name", "price", "stock", "brand")}, "q": search_text(x["name"], x["brand"])}
            for x in out[:20]]


_QDROP = {"fps", "moba", "dpi", "rgb", "thx", "hyperclear", "esports", "for", "with", "and", "the", "chroma", "bluetooth",
          "usb", "hd", "led", "ram", "over-ear", "on-ear", "in-ear", "pure", "bass", "edition", "ip67", "ip68", "ip65", "ip55", "ip54", "tws", "enc", "anc", "to", "of", "type", "wifi", "hz", "mah"}


def search_text(name: str, brand="") -> str:
    """מה לחפש אצל הרשתות: יצרן + שם הדגם באנגלית, בלי מילות תיאור."""
    toks, out = re.findall(r"[A-Za-z0-9][A-Za-z0-9.+'-]*", (name or "").replace("é", "e")), []
    for t in toks:
        t = t.strip(".-'").lower()
        if not t or t in _QDROP or t in out or re.fullmatch(r"\d{4,}|\d+\.\d+|\d+(?:hz|mah|mm|w|dpi|k|mp|gb)", t):
            continue
        out.append(t)
    bw = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", brand or "")]
    if not [t for t in out if t not in bw]:                            # שם בעברית בלבד
        return " ".join((name or "").split()[:5])
    return " ".join(([] if any(w in out for w in bw) else bw) + out[:7])


def _brand_products(bid: int) -> list:
    out, page = [], 1
    while page <= 20:
        js = _products(brand=bid, per_page=100, page=page, orderby="id")
        out += [p for p in js if p["type"] in ("simple", "variable")]
        if len(js) < 100:
            break
        page += 1
    return out


def _cat_query(names: list, brand: str, cat: str) -> str:
    """איך קוראים למוצרים האלה בשם שלהם ("מצלמת אבטחה") — הרשתות לא מכירות את שמות הקטגוריות שלנו."""
    from collections import Counter
    cnt = Counter()
    for n in names:
        w = re.findall(r"[א-ת][א-ת\"'״׳]*", n)
        if w:
            two = w[0].endswith("ת") and not w[0].endswith("ות") and len(w) > 1      # סמיכות: מצלמת אבטחה
            cnt[" ".join(w[:2]) if two else w[0]] += 1
    top = cnt.most_common(1)
    return f"{brand.lower()} {top[0][0] if top and top[0][1] >= len(names) * 0.4 else cat}"


_CATS: dict = {}


def brand_cats(bid: int, brand: str) -> dict:
    """הקטגוריות שיש בהן מוצרים של היצרן, עם כמות והצעה למה לחפש. קטגוריות עם אותם מוצרים בדיוק מוצגות פעם אחת."""
    hit = _CATS.get(bid)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    ps, by = _brand_products(bid), {}
    for p in ps:
        for c in p.get("categories") or []:
            by.setdefault(c["id"], (_html.unescape(c["name"]), {}))[1][p["id"]] = _html.unescape(p["name"])
    seen, cats = set(), []
    for i, (name, items) in sorted(by.items(), key=lambda x: (-len(x[1][1]), len(x[1][0]))):
        if frozenset(items) in seen:
            continue
        seen.add(frozenset(items))
        cats.append({"id": i, "name": name, "n": len(items), "q": _cat_query(list(items.values()), brand, name)})
    out = {"total": len(ps), "cats": cats}
    _CATS[bid] = (time.time(), out)
    return out


def refresh_ours(cid) -> list:
    c = get(cid)
    out, seen = [], set()

    def add(js, brand=""):
        for p in js:
            if p["id"] not in seen and p["type"] in ("simple", "variable"):
                seen.add(p["id"])
                out.append(_ours_row(p, brand))
    for b in c["brands"]:
        want = {x["id"] for x in b.get("cats") or []}
        add([p for p in _brand_products(b["id"])
             if not want or want & {x["id"] for x in p.get("categories") or []}], b["name"])
    want = [str(p["id"]) for p in c.get("products") or []]
    if want:
        add(_products(include=",".join(want), per_page=100))
    _jset(f"cmpc:{cid}:ours", {"ts": time.time(), "items": out})
    return out


# ── סריקה ─────────────────────────────────────────────────────────
def start_run(cid, by="", chain="") -> dict:
    """פותח ריצה לבדיקה **אחת** (או רק לרשת אחת מתוכה). מקורות server נסרקים כאן ברקע; ext נשלחים לתוסף."""
    c = get(cid)
    if not c:
        raise ValueError("הבדיקה לא נמצאה")
    ch, tok = chains(), secrets.token_urlsafe(18)
    src = [s for s in c["sources"] if not chain or s["chain"] == chain]
    if not src:
        raise ValueError("הרשת הזו לא בבדיקה")
    ext = [s for s in src if ch[s["chain"]]["mode"] == "ext"]
    srv = [s for s in src if ch[s["chain"]]["mode"] == "server"]
    _jset(f"cmpc_run:{tok}", {"ts": time.time(), "by": by, "check": cid,
                              "expected": [s["id"] for s in src], "got": {}, "ours": False})
    threading.Thread(target=_server_run, args=(tok, cid, srv), daemon=True).start()
    return {"token": tok, "sources": src, "ext": [{**s, "full": True, "pages": PRODUCT_PAGES if s.get("pid") else 0} for s in ext]}


def run_status(tok) -> dict | None:
    return _jget(f"cmpc_run:{tok}", None)


def _mark(tok, sid, info):
    with _LOCK:
        run = run_status(tok)
        if run:
            run["got"][sid] = {**info, "ts": time.time()}
            _jset(f"cmpc_run:{tok}", run)


def _server_run(tok, cid, srv):
    try:
        refresh_ours(cid)
        with _LOCK:
            run = run_status(tok)
            run["ours"] = True
            _jset(f"cmpc_run:{tok}", run)
    except Exception as e:  # noqa: BLE001
        logger.warning("cmpc ours %s: %s", cid, e)
        with _LOCK:
            run = run_status(tok) or {}
            run["ours_error"] = "קריאת המוצרים שלנו מהאתר נכשלה — ההשוואה לפי הקריאה הקודמת"
            _jset(f"cmpc_run:{tok}", run)
    for s in srv:
        try:
            items, note = scan_url(s["url"], PRODUCT_PAGES if s.get("pid") else MAX_PAGES)
            if items:
                store(cid, s["id"], items)
                _mark(tok, s["id"], {"n": len(items), "note": note})
            else:
                _mark(tok, s["id"], {"n": 0, "error": note or "לא נמצאו מוצרים בדף"})
        except Exception as e:  # noqa: BLE001
            logger.warning("cmpc scan %s: %s", s["url"], e)
            _mark(tok, s["id"], {"n": 0, "error": "הסריקה נכשלה"})


_USED = re.compile(r"מציאון|מוחדש|מחודש|עודפים|תצוגה|יד ?שני|refurb|renewed|outlet|open ?box", re.I)


def _clean_items(items) -> list:
    out = []
    for it in items or []:
        price, was = _f(str(it.get("price")).replace(",", "")), _f(str(it.get("was") or "").replace(",", ""))
        sale = _f(str(it.get("sale") or "").replace(",", ""))
        name = re.sub(r"\s+", " ", _html.unescape(str(it.get("name") or ""))).strip()
        if not name or not price or _USED.search(name):      # מציאון/מוחדש — לא בר השוואה למוצר חדש
            continue
        if sale and sale < price:                 # KSP: price=רגיל, sale=מבצע
            was, price = price, sale
        if was and was <= price:
            was = None
        url = str(it.get("url") or "")
        out.append({"name": name[:200], "price": round(price, 2), "was": was,
                    "approx": bool(it.get("approx")) and bool(was), "until": str(it.get("until") or "")[:10],
                    "oos": bool(it.get("oos")), "url": url[:400] if url.startswith("https://") else ""})
    return out


def store(cid, sid, items):
    """מחליף רק את המקור הזה. שאר המקורות והבדיקות לא נגעו."""
    with _LOCK:
        d = _jget(f"cmpc:{cid}:data", {})
        d[sid] = {"ts": time.time(), "items": items}
        _jset(f"cmpc:{cid}:data", d)


def ingest(tok, source_id, items, page_url="", cut=False, empty=False) -> dict:
    """מהתוסף."""
    run = run_status(tok)
    if not run or time.time() - run["ts"] > RUN_TTL:
        raise ValueError("טוקן סנכרון לא תקף או פג (שעה)")
    cid = run["check"]
    if source_id not in run["expected"] or not any(s["id"] == source_id for s in (get(cid) or {}).get("sources", [])):
        raise ValueError("מקור לא מוכר")
    clean = _clean_items(items)
    if cut:                                        # קריאה חלקית מעדכנת את מה שנקרא ולא מוחקת את השאר
        old = (_jget(f"cmpc:{cid}:data", {}).get(source_id) or {}).get("items", [])
        new = {i["url"] or i["name"] for i in clean}
        if clean:
            store(cid, source_id, clean + [i for i in old if (i["url"] or i["name"]) not in new])
        _mark(tok, source_id, {"n": len(clean), "error": f"האתר הגביל את הקריאה, נקראו {len(clean)} מוצרים. לנסות שוב בעוד שעה" if clean
                                else "האתר לא הגיב או הגביל את הקריאה. לנסות שוב בעוד שעה"})
        return {"ok": True, "n": len(clean)}
    if clean:
        store(cid, source_id, clean)
        _mark(tok, source_id, {"n": len(clean)})
    elif not items and empty:                      # הרשת ענתה במפורש שאין תוצאות לחיפוש
        store(cid, source_id, [])
        _mark(tok, source_id, {"n": 0, "note": "אין תוצאות"})
    elif not items and re.search(r"^https://www\.ivory\.co\.il/.*[?&]act=all_az", page_url or ""):
        store(cid, source_id, [])                  # אייבורי מפנה לדף הזה כשאין אף תוצאה — הרשת לא מוכרת את המותג
        _mark(tok, source_id, {"n": 0, "note": "לא נמכר שם"})
    else:                                          # סריקה ריקה לא מוחקת נתונים קיימים
        _mark(tok, source_id, {"n": 0, "error": "לא נמצאו מוצרים בדף"})
    return {"ok": True, "n": len(clean)}


_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/130.0 Safari/537.36", "Accept-Language": "he-IL,he;q=0.9"}
_BLOCK = re.compile(r"captcha|cf-challenge|just a moment|one moment, please|access denied|אימות אבטחה", re.I)


def _get(url):
    """GET עם בדיקת יעד בכל הפניה."""
    for _ in range(4):
        if not _host_ok(url):
            raise ValueError("כתובת לא מותרת")
        r = requests.get(url, headers=_UA, timeout=30, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            url = urljoin(url, r.headers["location"])
            continue
        return r
    raise ValueError("יותר מדי הפניות")


def scan_url(url, max_pages=MAX_PAGES) -> tuple[list, str]:
    """→ (מוצרים, הערה). עוצר בדף שלא מוסיף מוצרים."""
    out, seen, page, nxt = [], set(), 1, url
    while nxt and page <= max_pages:
        r = _get(nxt)
        if r.status_code in (401, 403, 429, 503) or (len(r.text) < 60000 and _BLOCK.search(r.text)):
            return out, f"האתר חוסם סריקה מהשרת ({r.status_code})"
        if r.status_code != 200:
            return out, f"הדף החזיר שגיאה {r.status_code}"
        if r.encoding and r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        items, follow = parse_page(r.text, nxt)
        new = [x for x in _clean_items(items) if (x["url"] or x["name"]) not in seen]
        if not new:
            break
        seen.update(x["url"] or x["name"] for x in new)
        out += new
        page += 1
        nxt = follow or None
        if nxt and page <= max_pages:
            time.sleep(0.6)
    return out, f"נסרקו {max_pages} דפים ראשונים" if nxt and page > max_pages and max_pages > 1 else ""


_PRICE = re.compile(r"(?:₪|ש\"ח|\b(?:NIS|ILS)\b)\s*([\d,]+(?:\.\d+)?)|([\d,]+(?:\.\d+)?)\s*(?:₪|ש\"ח|(?:NIS|ILS)\b)", re.I)


def _prices(txt) -> list:
    return [x for x in (_f((a or b).replace(",", "")) for a, b in _PRICE.findall(txt or "")) if x and x >= 5]


def parse_page(text, url) -> tuple[list, str]:
    from bs4 import BeautifulSoup
    s = BeautifulSoup(text, "html.parser")
    host = urlparse(url).hostname or ""
    if host.endswith("bug.co.il"):
        items = _parse_bug(s, url)
    else:
        items = _parse_generic(s, url)
    nxt = _next_page(s, url)
    s.decompose()
    return items, nxt


def _next_page(s, url) -> str:
    u = urlparse(url)
    q = dict(parse_qsl(u.query, keep_blank_values=True))
    cur = int(q.get("page") or 1) if str(q.get("page") or "1").isdigit() else 1
    a = s.select_one('a[rel="next"][href], link[rel="next"][href], a.next[href]')
    if a:
        n = urljoin(url, a["href"])
        return n if urlparse(n).hostname == u.hostname and n != url else ""
    for a in s.find_all("a", href=re.compile(r"[?&]page=\d+")):
        m = re.search(r"[?&]page=(\d+)", a["href"])
        if int(m.group(1)) == cur + 1 and urlparse(urljoin(url, a["href"])).path == u.path:
            q["page"] = str(cur + 1)
            return urlunparse(u._replace(query=urlencode(q)))
    return ""


def _parse_bug(s, url) -> list:
    out = []
    for c in s.select(".product-cube-inner-2[href]"):
        t, p = c.select_one(".c1"), c.select_one(".c2")
        if not t or not p:
            continue
        old = p.find("del")
        was = (_prices(old.get_text(" ")) or [None])[0] if old else None
        if old:
            old.extract()
        pr = _prices(p.get_text(" "))
        if pr:
            out.append({"name": t.get_text(" ", strip=True), "price": pr[0], "was": was,
                        "url": urljoin(url, c["href"]).split("?")[0], "oos": False})
    return out


def _parse_generic(s, url) -> list:
    """אתר לא מוכר: לכל קישור למוצר מטפסים עד הכרטיס הקטן ביותר שיש בו מחיר, ומוודאים שזה כרטיס של מוצר אחד."""
    out, seen, host = [], set(), urlparse(url).hostname
    for x in s(["script", "style", "noscript", "header", "footer", "nav"]):
        x.decompose()
    for a in s.find_all("a", href=True):
        href = urljoin(url, a["href"]).split("#")[0]
        if urlparse(href).hostname != host or href in seen or href.rstrip("/") == url.rstrip("/"):
            continue
        img = a.find("img", alt=True)
        name = a.get_text(" ", strip=True) or a.get("title") or (img["alt"] if img else "")
        if len(name) < 8:
            continue
        card = a
        for _ in range(6):
            if _prices(card.get_text(" ")):
                break
            card = card.parent
            if card is None or card.name in ("body", "main", "html", "ul", "section"):
                card = None
                break
        if card is None or not _prices(card.get_text(" ")):
            continue
        links = {urljoin(url, x["href"]).split("#")[0].split("?")[0] for x in card.find_all("a", href=True)
                 if len(x.get_text(" ", strip=True)) >= 8}
        if len(links) > 2:
            continue                                       # גוש של כמה מוצרים — לא מנחשים איזה מחיר שייך למי
        was = None
        for o in card.select("del, s, .old-price, .compare-at-price, .price--compare, .was-price"):
            was = was or (_prices(o.get_text(" ")) or [None])[0]
            o.extract()
        title = card.select_one("h2, h3, h4, .product-title, .product-item-link, .woocommerce-loop-product__title")
        nm = title.get_text(" ", strip=True) if title and len(title.get_text(strip=True)) >= 8 else name
        pr = _prices(re.sub(r"\s+", " ", card.get_text(" ")).replace(re.sub(r"\s+", " ", nm), " "))   # סכום שמופיע בשם אינו המחיר
        if not pr or "/collections/" in href and "/products/" not in href:
            continue
        seen.add(href)
        out.append({"name": _PRICE.sub("", nm).strip()[:200], "price": min(pr), "was": was, "url": href,
                    "oos": bool(re.search(r"אזל|לא במלאי|out of stock|sold out", card.get_text(" "), re.I))})
    return out


# ── התאמת דגמים ───────────────────────────────────────────────────
# וריאנט = מילה שמשנה את הדגם. חייבת להיות זהה בשני הצדדים (Kraken V4 ≠ Kraken V4 X).
_VARIANT = {"x", "xs", "s", "pro", "mini", "lite", "se", "max", "plus", "ultra", "tkl", "hyperspeed", "elite", "essential",
            "minecraft", "pokemon", "medium", "large", "small", "xl", "xxl", "3xl", "xxxl", "core", "advanced", "air",
            "fe", "fold", "flip", "slim", "ti", "gen1", "gen2", "gen3", "gen4", "gen5", "nano", "prime", "speed", "control",
            "mobile", "fit", "duo", "edge", "neo", "note", "classic", "tournament", "mercury", "quartz", "phantom", "niko",
            "faker", "zenless", "roblox", "fortnite", "halo", "kitty", "sanrio", "mario", "zelda", "genshin", "valorant", "hatsune"}
# מילים שלא מבדילות בין דגמים
_NOISE = {"gaming", "gamer", "headset", "headphones", "earbuds", "mouse", "keyboard", "controller", "mousepad", "for", "with",
          "and", "the", "of", "by", "edition", "thx", "spatial", "audio", "hall", "effect", "tmr", "dpi", "hyperclear", "focus",
          "optical", "esports", "fps", "moba", "hi", "fi", "anc", "enc", "bluetooth", "bt", "pc", "mac", "mecha", "membrane",
          "switch", "switches", "sound", "surround", "tws", "wifi", "led", "type", "israel", "official", "new", "surface",
          "black", "white", "red", "blue", "green", "pink", "purple", "gray", "grey", "silver", "gold", "yellow", "orange",
          "beige", "cream", "camo", "rgb", "wheel", "pdp", "super", "sm", "ram", "over", "ear", "in", "on", "pure", "bass", "smartphone", "us", "il", "hebrew", "series", "design", "ergonomic", "5g", "4g", "lte"}
# מאפיין שלפעמים רק צד אחד כותב → "לבדיקה", לא התאמה ודאית ולא פסילה
_SOFT = {"chroma", "usb", "multiplatform", "wireless", "wired", "fade", "tenkeyless60"}
# מצלמות: קוד הדגם (C302, CW400) מזהה אותן; רזולוציה ותיאור כתובים אחרת בכל רשת
_CAM_NOISE = {"smart", "camera", "cam", "ptz", "outdoor", "indoor", "security", "solar", "set", "kit", "eu", "mi", "home", "ip",
              "ai", "wi", "360", "2k", "3k", "4k", "2.5k", "1080p", "fhd", "uhd", "hd", "mp", "qhd", "poe"}
_UNIT = re.compile(r"^(\d+(?:\.\d+)?)(mah|w|k|hz|khz|mm|ml|inch|gb|tb|pct|mp)$")
_KIND = [("mouse", r"עכבר(?!ים)(?! ל)"), ("pad", r"משטח|\bפד\b|mouse ?pad"), ("keyboard", r"מקלדת|מקלדות"),
         ("headset", r"אוזני"), ("controller", r"בקר |בקר$|שלט|ג.ויסטיק|controller"), ("mic", r"מיקרופון (?!מת|איכ|hyper)"),
         ("camera", r"מצלמת (?!leica|לייקה)|מצלמות אבטחה|(?:smart|security|outdoor|ip) camera"), ("chair", r"כיסא"), ("speaker", r"רמקול"), ("wheel", r"הגה"), ("dock", r"עמדת|תחנת"), ("case", r"מארז|נרתיק|כיסוי|חיפוי|\bמגן|מדבק"),
         ("phone", r"סמארטפון|טלפון|smartphone"), ("tablet", r"טאבלט|tablet"), ("watch", r"שעון"), ("console", r"קונסול"),
         ("game", r"\bמשחק (?!אלחוטי|חוטי|מודולרי|מקצועי|razer|turtle|scuf)"), ("power", r"מטען|סוללה|סוללת"), ("cable", r"\bכבל"), ("strap", r"רצועה|רצועת")]


def _kind(name: str) -> str:
    """סוג המוצר = המילה שמופיעה ראשונה ("משטח לעכבר" = משטח; "אוזניות עם מיקרופון" = אוזניות)."""
    n, best = name.lower(), None
    if re.search(r"\bסט\b|קומבו|combo|באנדל|bundle", n):
        return "bundle"
    for k, rx in _KIND:
        m = re.search(rx, n)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), k)
    return best[1] if best else ""


def sig(name: str, brand_words=()) -> dict:
    """חתימת דגם: hard (מילות דגם), soft, יחידות מידה, פלטפורמות, סוג, חיבור."""
    n = _html.unescape(name or "").lower().replace("é", "e").replace("־", " ").replace("–", " ").replace("’", "'")
    conn = "wireless" if re.search(r"אלחוט|wireless|בלוטות|bluetooth", n) else "wired" if re.search(r"חוטי|wired", n) else ""
    plat = set()
    for p, rx in (("ps", r"play ?station(?: ?[345])?|\bps ?[45]\b|פלייסטיישן(?: ?[345])?"), ("xbox", r"xbox(?: series)?(?: ?[xs]\b(?:/s|\|s)?)?|אקסבוקס"),
                  ("switch", r"nintendo(?: switch)?(?: ?2)?|\bswitch ?2\b|נינטנדו(?: סוויץ'?)?(?: ?2)?")):
        n, k = re.subn(rx, " ", n)
        if k:
            plat.add(p)
    n = re.sub(r"rgb (?:razer )?chroma|(?:razer )?chroma rgb", " ", n)      # תיאור תאורה, לא שם דגם (Barracuda X Chroma = כן דגם)
    n = re.sub(r"\breloaded\b", "re", n)
    n = re.sub(r"\d+(?:\.\d+)?\s*(?:מ[\"״']?מ|mm\b)(?!\w)", " ", n)
    n = re.sub(r"ten ?key ?less", "tkl", n)
    n = re.sub(r"\bgen(?:eration)? ?(\d)\b", r"gen\1", n)
    n = re.sub(r"\bhyper speed\b", "hyperspeed", n)
    n = re.sub(r"(\d),(\d{3})", r"\1\2", n)
    n = re.sub(r"(\d+)\s*%", r"\1pct ", n)
    n = re.sub(r"\b(\d{1,3})000 ?dpi|\bdpi ?(\d{1,3})000\b", lambda m: f"{m.group(1) or m.group(2)}k ", n)
    n = re.sub(r"(\d)\s+(mah|gb|tb|hz|mm|w)\b", r"\1\2", n)
    n = re.sub(r"\d+\s*[x×*]\s*\d+(\s*מ.?מ)?", " ", n)              # מידות
    n = re.sub(r"\brz\d\d-?\w[\w-]*", " ", n)                        # מק"ט יצרן
    # ספרה אחרי שם דגם היא חלק ממנו: Flip 7, Flip Essential 2, Buds 4
    n = re.sub(r"\b(?!usb|bluetooth|wifi|type|switch|with|and|for|of|the|up|to)([a-z]{2,}) (\d)(?![\w.,]|\s*[x×])", r"\1\2", n)
    toks = re.findall(r"[a-z0-9.]*[a-z0-9]", re.sub(r"[^a-z0-9.\s]", " ", n))
    out = {"hard": set(), "soft": set(), "units": {}, "plat": plat, "kind": _kind(name), "conn": conn,
           "surround": bool(re.search(r"היקפי|surround", n)), "stereo": bool(re.search(r"סטריאו|stereo|3\.5 ?מ", name.lower()))}
    bw = {w for b in brand_words for w in b.lower().split()}
    cam = out["kind"] == "camera"
    if cam:
        out["conn"] = ""                                              # "אלחוטית" נכתב רק בחלק מהרשתות, ואינו מבדיל בין דגמים
    for i, t in enumerate(toks):
        t = t.strip(".")
        if not t or t in bw or t in _NOISE or cam and (t in _CAM_NOISE or re.fullmatch(r"\d+(\.\d+)?(k|mp|gb|p)", t)):
            continue
        m = _UNIT.match(t)
        if m:
            out["units"].setdefault(m.group(2), set()).add(m.group(1))
        elif t in _SOFT:
            if t not in ("wireless", "wired"):
                out["soft"].add(t)
        elif t.isdigit() and len(t) == 1 or re.fullmatch(r"\d+\.\d+|ip\d\d", t):
            continue                                                  # ספרה בודדת יתומה
        else:
            out["hard"].add(t)
    return out


def compare(a: dict, b: dict) -> str:
    """'match' / 'check' / '' (מוצר אחר). a=שלנו, b=שלהם."""
    if not a["hard"] or not b["hard"]:
        return ""
    if a["kind"] and b["kind"] and a["kind"] != b["kind"]:
        return ""
    if a["conn"] and b["conn"] and a["conn"] != b["conn"]:
        return ""
    doubt = b["conn"] == "wireless" and not a["conn"]                 # Katar Pro ≠ Katar Pro אלחוטי
    for u in set(a["units"]) | set(b["units"]):
        x, y = a["units"].get(u), b["units"].get(u)
        if x and y and not (x & y):
            return ""
        big = [bool([v for v in z or () if float(v) >= 64]) for z in (x, y)]
        if u == "gb" and big[0] != big[1]:
            doubt = True                                              # נפח אחסון כתוב רק בצד אחד — המחיר תלוי בו
        if bool(x) != bool(y) and u in ("gb", "tb", "k", "mah", "pct"):
            doubt = True
    diff = a["hard"] ^ b["hard"]
    code = {t for t in diff if re.fullmatch(r"[a-z]{1,4}\d{3,}[a-z0-9]*", t)}
    if code and len(a["hard"] & b["hard"]) >= 2 and not (code & a["hard"] and code & b["hard"]):
        diff, doubt = diff - code, True                               # רק צד אחד כתב קוד יצרן (SM-S948B)
    if diff & _VARIANT or any(re.fullmatch(r"v\d+|.*\d.*", t) for t in diff):
        return ""                                                     # וריאנט/מספר דגם שונה = מוצר אחר
    if diff:
        if len(diff) > 1 or len(a["hard"] & b["hard"]) < 2:
            return ""
        doubt = True
    if a["plat"] and b["plat"] and not (a["plat"] & b["plat"]):
        return ""
    if bool(a["plat"]) != bool(b["plat"]):
        doubt = True
    if any(x["surround"] and y["stereo"] and not y["surround"] for x, y in ((a, b), (b, a))):
        doubt = True                                                  # HS55 Surround ≠ HS55 Stereo
    if a["soft"] ^ b["soft"]:
        doubt = True
    if not a["kind"] or not b["kind"]:
        doubt = True
    return "check" if doubt else "match"


def overrides(cid) -> dict:
    return _jget(f"cmpc:{cid}:ovr", {})


def set_override(cid, wc_id, chain, value, by=""):
    with _LOCK:
        o = overrides(cid)
        row = o.setdefault(str(int(wc_id)), {})
        if value in (None, ""):
            row.pop(chain, None)
        else:
            row[chain] = str(value)[:400]
        _jset(f"cmpc:{cid}:ovr", o, by)


def results(cid) -> dict:
    """ההשוואה המלאה לבדיקה אחת — מחושב מהנתונים השמורים, בלי סריקה."""
    c = get(cid)
    if not c:
        raise ValueError("הבדיקה לא נמצאה")
    ch, data, ovr = chains(), _jget(f"cmpc:{cid}:data", {}), overrides(cid)
    ours, plan = _jget(f"cmpc:{cid}:ours", {"ts": 0, "items": []}), _jget(f"cmpc:{cid}:plan", {})
    words = [b["name"] for b in c["brands"]] + [p["brand"] for p in c.get("products") or [] if p.get("brand")]
    by_chain, fresh, scanned = {}, {}, set()
    for s in c["sources"]:
        d = data.get(s["id"])
        by_chain.setdefault(s["chain"], {})
        if d:
            scanned.add(s["chain"])
            fresh[s["id"]] = {"ts": d["ts"], "n": len(d["items"])}
            for it in d["items"]:
                by_chain[s["chain"]].setdefault(it["url"] or it["name"], it)
    pool = {k: [(sig(it["name"], words), it) for it in v.values()] for k, v in by_chain.items()}
    rows = []
    for p in ours["items"]:
        a, per = sig(p["name"], words), {}
        for k, lst in pool.items():
            ov = ovr.get(str(p["id"]), {}).get(k)
            if ov == "none":
                per[k] = {"state": "excluded"}
                continue
            if k not in scanned:
                per[k] = {"state": "nodata"}
                continue
            if ov:
                hit = by_chain[k].get(ov)
                per[k] = {"state": "ok", "manual": True, **hit} if hit else {"state": "gone", "url": ov}
                continue
            got = [(compare(a, b), it) for b, it in lst]
            sure = [it for r, it in got if r == "match"]
            maybe = [it for r, it in got if r == "check"]
            pick = lambda L: min(L, key=lambda x: (x["oos"], x["price"]))        # noqa: E731
            if sure:
                per[k] = {"state": "ok", "more": len(sure) - 1, **pick(sure)}
            elif maybe:
                per[k] = {"state": "check", "cands": sorted(maybe, key=lambda x: x["price"])[:4], **pick(maybe)}
            else:
                per[k] = {"state": "none"}
        live = [(v["price"], k) for k, v in per.items() if v["state"] == "ok" and not v.get("oos")]
        low = min(live) if live else None
        rows.append({**p, "chains": per, "low": low[0] if low else None, "low_chain": low[1] if low else None,
                     "gap": round(p["price"] - low[0], 2) if (low and p["price"]) else None,
                     "check": any(v["state"] == "check" for v in per.values()), "plan": plan.get(str(p["id"]))})
    rows.sort(key=lambda r: (r["gap"] is None, -(r["gap"] or 0)))
    return {"check": c, "chains": {k: {"name": ch[k]["name"], "mode": ch[k]["mode"]} for k in by_chain if k in ch},
            "fresh": fresh, "ours_ts": ours["ts"], "rows": rows, "log": _jget(f"cmpc:{cid}:log", [])[-30:]}


def summary(c) -> dict:
    """כרטיס בעמוד הראשי."""
    r = results(c["id"])
    ts = [v["ts"] for v in r["fresh"].values()]
    return {"id": c["id"], "name": c["name"], "brands": [brand_label(b) for b in c["brands"]], "picked": len(c.get("products") or []),
            "chains": [v["name"] for v in r["chains"].values()], "products": len(r["rows"]),
            "last": max(ts) if ts else 0, "synced": len(ts), "sources": len(c["sources"]),
            "expensive": sum(1 for x in r["rows"] if (x["gap"] or 0) > 0.5),
            "to_check": sum(1 for x in r["rows"] if x["check"]),
            "pending": sum(1 for x in r["rows"] if (x["plan"] or {}).get("status") == "pending")}


# ── הצעת מבצעים → אישור → אתר ─────────────────────────────────────
def _until_ok(until) -> str:
    d = date.fromisoformat(str(until or ""))
    if d < date.today():
        raise ValueError("תאריך הסיום כבר עבר")
    if (d - date.today()).days > 180:
        raise ValueError("תאריך הסיום רחוק מדי (עד חצי שנה)")
    return d.isoformat()


def plan_set(cid, items: list, by="") -> dict:
    """items=[{id, price, until, mode, rule}] → ממתין לאישור. price ריק = הסרה מההצעה.
    mode: sale = מחיר מבצע עד תאריך (חייב להיות נמוך מהיום) · price = מחיר רגיל חדש, גם גבוה מהיום."""
    ours = {str(p["id"]): p for p in _jget(f"cmpc:{cid}:ours", {"items": []})["items"]}
    with _LOCK:
        plan = _jget(f"cmpc:{cid}:plan", {})
        for it in items or []:
            k = str(it.get("id"))
            if it.get("price") in (None, ""):
                if (plan.get(k) or {}).get("status") == "pending":
                    last = plan.pop(k).get("last")
                    if last:                                          # היה שם עדכון חי — חוזר, כדי שאפשר יהיה לבטל אותו
                        plan[k] = last
                continue
            p, price = ours.get(k), _f(it["price"])
            if not p or not price:
                raise ValueError("מוצר או מחיר לא תקינים")
            mode = "price" if it.get("mode") == "price" else "sale"
            if mode == "price" and p["price"] and price == p["price"]:
                raise ValueError(f"{p['name'][:50]}: זה כבר המחיר היום")
            if mode == "sale" and p["price"] and price >= p["price"]:
                raise ValueError(f"{p['name'][:50]}: המחיר המוצע לא נמוך מהמחיר היום (₪{p['price']:g})")
            old = plan.get(k) or {}
            last = {x: v for x, v in old.items() if x != "last"} if old.get("status") in ("live", "partial") else old.get("last")
            plan[k] = {"price": round(price, 2), "until": _until_ok(it.get("until")) if mode == "sale" else "",
                       "mode": mode, "rule": str(it.get("rule") or "")[:120], "status": "pending",
                       "was": p["price"], "by": by, "at": time.time(), **({"last": last} if last else {})}
        _jset(f"cmpc:{cid}:plan", plan, by)
    return plan


def _sale_body(node, price, until):
    reg = _f(node.get("regular_price"))
    if not reg or price >= reg:
        return None
    return {"sale_price": f"{price:.2f}", "date_on_sale_from": "", "date_on_sale_to": f"{until}T23:59:59"}


def _price_body(price):
    return {"regular_price": f"{price:.2f}", "sale_price": "", "date_on_sale_from": "", "date_on_sale_to": ""}


def apply(cid, wc_ids: list, by="") -> list:
    """מעדכן באתר **רק** שורות שממתינות לאישור ונבחרו. שומר את הערכים הקודמים לביטול.
    מעדכנים רק את המחיר שהוצג במסך (was): וריאציה במחיר אחר — למשל נפח גדול יותר — לא משתנה.
    אם המחיר באתר השתנה מאז הסנכרון, לא נוגעים."""
    base, auth = _wc()
    done = []
    for wid in wc_ids:
        k = str(int(wid))
        with _LOCK:                                                   # תפיסה: לחיצה כפולה לא מעדכנת פעמיים
            plan = _jget(f"cmpc:{cid}:plan", {})
            row = plan.get(k)
            if not row or row["status"] != "pending":
                done.append({"id": wid, "ok": False, "error": "לא ממתין לאישור"})
                continue
            row["status"] = "applying"
            _jset(f"cmpc:{cid}:plan", plan, by)
        prev, err, n = [], "", 0
        try:
            mode, other = row.get("mode") or "sale", 0
            until = _until_ok(row["until"]) if mode == "sale" else ""
            u = f"{base}/wp-json/wc/v3/products/{k}"
            r = requests.get(u, auth=auth, timeout=45)
            r.raise_for_status()
            p = r.json()
            if any(m.get("key") == "_supplier" and m.get("value") == "hamilton" for m in p.get("meta_data") or []):
                raise ValueError("המחיר של המוצר הזה מתעדכן לבד מול המילטון, ולכן אי אפשר לקבוע אותו כאן")
            nodes = [(u, p)]
            if p["type"] == "variable":
                v = requests.get(f"{u}/variations", auth=auth, timeout=60, params={"per_page": 100})
                v.raise_for_status()
                nodes = [(f"{u}/variations/{x['id']}", x) for x in v.json()]
            for nu, node in nodes:
                cur = _f(node.get("price"))
                if not cur or not row.get("was") or abs(cur - row["was"]) > 0.01:
                    other += 1 if cur else 0
                    continue
                body = _sale_body(node, row["price"], until) if mode == "sale" else _price_body(row["price"])
                if not body:
                    continue
                w = requests.put(nu, auth=auth, timeout=45, json=body)
                w.raise_for_status()
                prev.append({"url": nu, **({"regular_price": node.get("regular_price") or ""} if mode == "price" else {}),
                             "sale_price": node.get("sale_price") or "",
                             "date_on_sale_from": node.get("date_on_sale_from") or "",
                             "date_on_sale_to": node.get("date_on_sale_to") or ""})
                n += 1
                if _f(w.json().get("sale_price" if mode == "sale" else "regular_price")) != row["price"]:
                    raise ValueError("האתר לא שמר את המחיר")
            if not n:
                err = "המחיר באתר השתנה מאז הסנכרון. לסנכרן שוב ולנסות" if other else "המחיר באתר כבר נמוך או שווה להצעה"
            else:
                _sync_zap(int(k))
        except Exception as e:  # noqa: BLE001
            logger.warning("cmpc apply %s: %s", k, e)
            err = str(e) if isinstance(e, ValueError) else "העדכון באתר נכשל"
        with _LOCK:
            plan = _jget(f"cmpc:{cid}:plan", {})
            row = {**row, "status": "live" if (n and not err) else "pending", "prev": prev, "other": other if n else 0,
                   "approved_by": by, "approved_at": time.time()}
            if err:
                row["error"] = err + (f" ({n} וריאציות כבר עודכנו)" if n else "")
                row["status"] = "partial" if n else "pending"
            else:
                row.pop("error", None)
                row.pop("last", None)
            plan[k] = row
            _jset(f"cmpc:{cid}:plan", plan, by)
            lg = _jget(f"cmpc:{cid}:log", [])
            lg.append({"ts": time.time(), "by": by, "id": int(k), "price": row["price"], "until": row["until"],
                       "was": row.get("was"), "n": n, "mode": row.get("mode") or "sale", "rule": row.get("rule") or "", "error": row.get("error", "")})
            _jset(f"cmpc:{cid}:log", lg[-300:], by)
        done.append({"id": wid, "ok": not err, "n": n, "error": row.get("error", "")})
    try:
        refresh_ours(cid)
    except Exception as e:  # noqa: BLE001
        logger.warning("cmpc refresh after apply: %s", e)
    return done


def revert(cid, wc_id, by="") -> dict:
    """מחזיר את המחיר והתאריכים שהיו לפני האישור."""
    _, auth = _wc()
    k = str(int(wc_id))
    plan = _jget(f"cmpc:{cid}:plan", {})
    row = plan.get(k) or {}
    if row.get("status") not in ("live", "partial") or not row.get("prev"):
        raise ValueError("אין מה לבטל")
    for x in row["prev"]:
        r = requests.put(x["url"], auth=auth, timeout=45, json={f: x[f] for f in (
            "regular_price", "sale_price", "date_on_sale_from", "date_on_sale_to") if f in x})
        if not r.ok:
            raise ValueError("הביטול באתר נכשל — לנסות שוב")
    _sync_zap(int(k))
    with _LOCK:
        plan = _jget(f"cmpc:{cid}:plan", {})
        plan.pop(k, None)
        _jset(f"cmpc:{cid}:plan", plan, by)
        lg = _jget(f"cmpc:{cid}:log", [])
        lg.append({"ts": time.time(), "by": by, "id": int(k), "reverted": True, "price": row["price"]})
        _jset(f"cmpc:{cid}:log", lg[-300:], by)
    refresh_ours(cid)
    return {"ok": True, "n": len(row["prev"])}


def _sync_zap(pid):
    """מוצר שיש לו מוצרי צל בזאפ — המחיר שלהם חייב להתיישר עם האתר."""
    try:
        import zap_price
        if zap_price.shadows_for(pid):
            zap_price.sync_via_plugin(pid)
    except Exception as e:  # noqa: BLE001
        logger.warning("cmpc zap sync %s: %s", pid, e)
