"""יצירה וניהול של מוצרי צל לזאפ מתוך מרכז הניהול — לפי בחירה מפורשת של תצורות.

למה זה קיים (אסי, 22/12/2026): "צור מוצר צל" במרכז יצר בלחיצה אחת צל יחיד לווריאציה הזולה,
עם כותרת שבורה ("… 00512gb" / "… None"), והסתיר את האב — בלי להציג את הגדלים/נפחים.
כאן: options() מחזיר את כל התצורות (גודל/נפח/RAM/יבואן — בלי צבע), models() את דגמי זאפ
המתאימים לכל תצורה, ו-apply() יוצר/מתקן רק את מה שסומן.

⚠️ כתובת הצל = ה-permalink ש-WooCommerce עצמו מחזיר לווריאציה. ניחוש שם המאפיין לפי ערך
("41mm" קיים גם ב-pa_בחירת-גודל-קוטר וגם ב-pa_גודל-מסך) נתן כתובת שלא בוחרת וריאציה → טווח
מחירים בדף, וזאפ פוסלים הצגה כזו."""
from __future__ import annotations

import html as _html
import logging
import re
import threading
import urllib.parse

import requests

logger = logging.getLogger("transfers.zapshadow")
_LOCK = threading.Lock()

BAD_TITLE = re.compile(r"\b0\d{4}gb\b|\bNone\b|\bnull\b|\bundefined\b", re.I)
_SPEC_WORDS = re.compile(r"\b(?:super|dynamic|amoled|oled|lcd|ips|tft|bluetooth|wi-?fi|gps|lte|esim|nfc|ois|leica|"
                         r"ram|android|smartwatch|smartphone)\b", re.I)
_QUAL = {"pro", "max", "ultra", "plus", "lite", "mini", "se", "fe", "air", "fold", "flip", "classic",
         "edge", "neo", "slim", "active", "trifold", "xl", "s"}
_OPTIONAL = {"5g", "4g", "xiaomi", "zte", "nubia", "samsung", "google", "smart"}


def _is_color(a: dict) -> bool:
    return "color" in str(a.get("slug") or "").lower() or "צבע" in str(a.get("name") or "")


def _is_importer(a: dict) -> bool:
    t = str(a.get("slug") or "") + str(a.get("name") or "") + str(a.get("option") or "")
    return "יבואן" in t or "אחריות" in t


def url_attrs(url: str) -> dict:
    """{taxonomy: slug} מכתובת עם ?attribute_… — מפוענח, כדי ש-%d7 ו-עברית יושוו כשווים."""
    out = {}
    for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url or "").query).items():
        k = urllib.parse.unquote(k)
        if k.startswith("attribute_") and v and v[0]:
            out[k[len("attribute_"):].lower()] = urllib.parse.unquote(v[0]).lower()
    return out


# גודל שצמוד לשם הדגם ("Redmi Pad SE 8.7״") הוא חלק מהשם; "מסך 6.59״" הוא מפרט
_INCH = re.compile(r"([A-Za-z][A-Za-z0-9+\-.&' ]*?)\s+(\d{1,2}(?:\.\d{1,2})?)\s*(?:[\"״”“״″’]|''|inch|אינ)", re.I)
_CELL = {"lte", "cellular", "4g", "5g"}


def _wifi(s: str) -> str:
    return re.sub(r"\bwi[\s\-]?fi\b", "wifi", s or "", flags=re.I)


def _size(s: str) -> str:
    """גודל טאבלט שהוא חלק משם הדגם: "8.7", "9.7", "10.1"."""
    m = re.search(r"(?<![\d.])(\d{1,2}\.\d)(?![\d.])", s or "")
    return m.group(1) if m and 7 <= float(m.group(1)) < 20 else ""


def spec_title(spec: str) -> str:
    """מפרט בסגנון זאפ: בלי WiFi, וה-LTE/5G בסוף."""
    w = [x for x in _wifi(spec).split() if x.lower() != "wifi"]
    cell = [x for x in w if x.lower() in _CELL]
    return " ".join([x for x in w if x.lower() not in _CELL] + [x.upper() if x.lower() != "cellular" else "Cellular" for x in cell])


def name_caps(name: str) -> str:
    """נפח ו-RAM שכתובים רק בשם המוצר ("Redmi Pad 2 9.7״ 128GB 4GB RAM") → "128GB 4GB RAM"."""
    c = re.findall(r"(?<![\d.+])(\d+)\s*(TB|GB)\b", name or "", re.I)
    sto = [f"{n}{u.upper()}" for n, u in c if u.upper() == "TB" or int(n) >= 64]
    ram = [f"{n}GB RAM" for n, u in c if u.upper() == "GB" and int(n) < 64]
    return " ".join(sto[:1] + ram[:1]) if len(sto) == 1 and len(ram) <= 1 else ""


def core_name(name: str) -> str:
    """מותג + דגם בלבד מתוך שם המוצר: "שעון חכם HUAWEI Watch GT 7 AMOLED סוללה עד 21 יום" → "HUAWEI Watch GT 7"."""
    import zap_scan
    clean = zap_scan.BIDI_RE.sub("", name or "")
    m = _INCH.search(clean)
    if m and zap_scan.brand_of(m.group(1)) != "אחר":
        z = _size(m.group(2))
        c = _SPEC_WORDS.sub(" ", re.sub(r"\b\d+\s*(?:TB|GB)\b", " ", _wifi(m.group(1)), flags=re.I))
        return re.sub(r"\s+", " ", f"{c} {z}").strip(" -–—,.")
    t = zap_scan.SPEC_RE.sub(" ", clean)
    runs = [r.strip(" -–—,.") for r in re.findall(r"[A-Za-z][A-Za-z0-9+\-.&' ]*", t)]
    runs = [r for r in runs if len(r) > 1]
    if not runs:
        return re.sub(r"\s+", " ", t).strip()
    best = next((r for r in runs if zap_scan.brand_of(r) != "אחר"), None) or max(runs, key=len)
    best = re.sub(r"\b\d+\s*(?:TB|GB)\b", " ", best, flags=re.I)
    best = _SPEC_WORDS.sub(" ", best)
    return re.sub(r"\s+", " ", best).strip(" -–—,.")


def _lead(name: str, cats: list) -> str:
    c = " ".join(cats)
    if "שעונ" in c or "Watch" in c or "שעון" in (name or ""):
        return "שעון חכם"
    if re.search(r"סמארטפון|טלפון", name or "") or "סמארטפונים" in c or "מכשירי" in c:
        return "טלפון סלולרי"
    if re.search(r"טאבלט|אייפד|\biPad\b", name or ""):
        return "טאבלט"
    m = re.match(r"\s*([\u0590-\u05FF ]{2,30}?)\s+[A-Za-z]", name or "")
    return m.group(1).strip() if m and len(m.group(1).split()) <= 3 else ""


def group_variations(vs: list, stock: dict | None = None) -> list:
    """וריאציות → תצורות (כל המאפיינים חוץ מצבע). המייצגת: הזולה שיש **בקופה**; אין בקופה — הזולה באתר.
    ⚠️ S26 Ultra 256GB: ₪3,699 היה של צבע בלי מלאי, ומה שיש בפועל עולה ₪3,789 (אסי, 22/12/2026:
    "להקים לפי מה שיש לנו במלאי")."""
    stock = stock or {}
    groups = {}
    for v in vs or []:
        attrs = [a for a in (v.get("attributes") or []) if a.get("option")]
        ua = url_attrs(v.get("permalink") or "")
        colors = {str(a.get("slug") or "").lower() for a in attrs if _is_color(a)}
        key = tuple(sorted((k, x) for k, x in ua.items() if k not in colors))
        imps = {str(a.get("slug") or "").lower() for a in attrs if _is_importer(a)}
        base = tuple((k, x) for k, x in key if k not in imps)
        try:
            price = float(v.get("price") or 0)
        except (TypeError, ValueError):
            price = 0
        dims = [a for a in attrs if not _is_color(a)]
        g = groups.setdefault(key, {
            "attrs": dict(key), "vars": [], "base": base,
            "dims": [str(a["option"]) for a in dims if not _is_importer(a)],
            "ram": next((str(a["option"]) for a in dims if "ram" in str(a.get("slug") or "").lower()), ""),
            "importer": " ".join(str(a["option"]).replace("-", " ") for a in dims if _is_importer(a))})
        g["vars"].append({"id": v.get("id"), "sku": str(v.get("sku") or ""), "price": price,
                          "instock": v.get("stock_status") != "outofstock",
                          "color": next((str(a["option"]) for a in attrs if _is_color(a)), ""),
                          "url": v.get("permalink") or "", "image": (v.get("image") or {}).get("id")})
    # ⚠️ רשמי ומקביל הם **אותו מק"ט קופה** (אסי, 22/12/2026), והמק"ט יושב רק על אחת הווריאציות. לכן
    # המלאי נקבע לפי נפח+צבע ומשותף לשני היבואנים — לא "למקביל אין מלאי".
    linked = {}
    for g in groups.values():
        for x in g["vars"]:
            if x["sku"].isdigit():
                k = (g["base"], x["color"])
                linked[k] = max(linked.get(k, 0), stock.get(x["sku"], 0) or 0)
    for g in groups.values():
        g["shared"] = any(o is not g and o["base"] == g["base"] for o in groups.values())
        for x in g["vars"]:
            x["stk"] = linked.get((g["base"], x["color"]))      # None = לא מקושר, המלאי לא ידוע
    out = []
    for g in groups.values():
        priced = [x for x in g["vars"] if x["price"] > 1]
        have = [x for x in priced if (x["stk"] or 0) > 0]
        live = have or [x for x in priced if x["instock"]] or priced
        if not live:
            continue                               # בלי מחיר אין מה לשדר
        g["rep"] = min(live, key=lambda x: x["price"])
        g["instock"] = any(x["instock"] for x in priced)
        g["pos_stock"] = sum(max(0, x["stk"] or 0) for x in g["vars"])
        # ⚠️ וריאציה בלי מק"ט קופה (ריק או "poco-x8-…") = המלאי **לא ידוע**, לא אפס. ב-Pixel 11 Pro XL
        # היו 13 יחידות על המדף והמסך כתב "אין בקופה" (אסי, 22/12/2026).
        g["unlinked"] = sum(1 for x in g["vars"] if x["instock"] and x["stk"] is None)
        dims = [f"{d} RAM" if d == g["ram"] and "RAM" not in d.upper() else d for d in g["dims"]]
        # סדר כמו בכותרות זאפ: נפח/גודל ואז RAM
        dims.sort(key=lambda d: "RAM" in d.upper())
        g["spec"] = " ".join(dims)
        g["label"] = " · ".join(dims + ([g["importer"]] if g["importer"] else [])) or "תצורה יחידה"
        out.append(g)

    def order(g):
        n = [float(x) * (1024 if u.upper() == "TB" else 1)
             for x, u in re.findall(r"(\d+(?:\.\d+)?)\s*(TB|GB|mm)", g["spec"], re.I)]
        return (n or [0], g["importer"], g["rep"]["price"])
    out.sort(key=order)
    return out


def deep_url(url: str, vid) -> str:
    """קישור הווריאציה + gmv=<מזהה>. ⚠️ WooCommerce מוחק מהכתובת ערכים בעברית ("כסופה"), ואז הדף בחר
    את האפשרות הראשונה — גם אם אזלה או יקרה יותר (Watch SE 40mm, 23/12). gm-product.js בוחר לפי gmv."""
    url = re.sub(r"[?&]gmv=\d+", "", url or "")
    if not url or not vid:
        return url
    return f"{url}{'&' if '?' in url else '?'}gmv={int(vid)}"


def match_shadow(group_attrs: dict, shadow_url: str) -> bool:
    """צל שייך לתצורה כשכל המאפיינים שאינם צבע זהים. צל בלי אף מאפיין משותף — לא משויך."""
    sa = url_attrs(shadow_url)
    common = set(group_attrs) & set(sa)
    if not group_attrs:
        return True
    if len(common) == len(group_attrs) and all(group_attrs[k] == sa[k] for k in common):
        return True
    # כתובת עם שם מאפיין שגוי אבל אותם ערכים (41mm) — אותו צל, רק שבור; מתוקן ב-apply
    return not (common and any(group_attrs[k] != sa[k] for k in common)) \
        and set(group_attrs.values()) <= set(sa.values())


def url_ok(group_attrs: dict, shadow_url: str) -> bool:
    sa = url_attrs(shadow_url)
    return all(sa.get(k) == v for k, v in group_attrs.items())


def _shadows(pid) -> list:
    import zap_price
    return list(zap_price._shadow_map_cached().get(str(pid)) or [])


def _load(pid: int):
    import zap_price
    base, auth = zap_price._wc()
    r = requests.get(f"{base}/wp-json/wc/v3/products/{int(pid)}", auth=auth, timeout=45, params={
        "_fields": "id,name,type,price,permalink,stock_status,categories,brands,images,meta_data,short_description"})
    p = r.json() if r.ok else {}
    if not p.get("id"):
        return None, []
    vs = []
    if p.get("type") == "variable":
        rv = requests.get(f"{base}/wp-json/wc/v3/products/{int(pid)}/variations", auth=auth, timeout=60, params={
            "per_page": 100, "_fields": "id,sku,price,stock_status,attributes,permalink,image"})
        vs = rv.json() if rv.ok else []
    return p, vs if isinstance(vs, list) else []


def _metas(ids: list) -> dict:
    """{id: מטא} של מוצרי הצל הקיימים — מה שכבר נשלח לזאפ."""
    if not ids:
        return {}
    import zap_price
    base, auth = zap_price._wc()
    r = requests.get(f"{base}/wp-json/wc/v3/products", auth=auth, timeout=45, params={
        "include": ",".join(map(str, ids)), "per_page": 100, "status": "any", "_fields": "id,meta_data"})
    return {x["id"]: {m["key"]: m["value"] for m in (x.get("meta_data") or [])} for x in (r.json() if r.ok else [])}


def _hub_stock(pid) -> tuple:
    """(שורת המרכז, {מק"ט: מלאי קופה}) מהתמונה האחרונה."""
    import zap_hub
    row = next((r for r in (zap_hub._load(zap_hub.K_SNAP).get("rows") or []) if r["id"] == int(pid)), {})
    return row, {x["sku"]: x["stock"] for x in (row.get("sku_stock") or []) if x.get("sku")}


def options(pid: int) -> dict:
    import zap_feed
    import zap_price
    zap_price._shadow_cache_clear()
    p, vs = _load(pid)
    if not p:
        return {"ok": False, "error": "המוצר לא נמצא באתר"}
    if p.get("type") == "external":
        return {"ok": False, "error": "זה מוצר צל — פתח את מוצר האב"}
    meta = {m["key"]: str(m["value"]) for m in (p.get("meta_data") or [])}
    cats = [c.get("name") or "" for c in (p.get("categories") or [])]
    core, lead = core_name(p.get("name")), _lead(p.get("name"), cats)
    in_name = name_caps(p.get("name"))
    row, stock = _hub_stock(pid)
    shadows, used, groups = _shadows(pid), set(), []
    short, smeta = p.get("short_description") or "", _metas([s["id"] for s in shadows])
    for g in group_variations(vs, stock):
        sh = next((s for s in shadows if s["id"] not in used and match_shadow(g["attrs"], s.get("url"))), None)
        if sh:
            used.add(sh["id"])
        spec = g["spec"] if re.search(r"\d\s*(?:GB|TB|mm)\b", g["spec"], re.I) else f"{g['spec']} {in_name}".strip()
        groups.append({
            "vid": g["rep"]["id"], "label": g["label"], "spec": g["spec"], "importer": g["importer"],
            "price": g["rep"]["price"], "instock": g["instock"],
            "colors": sorted({x["color"] for x in g["vars"] if x["color"]}),
            "pos_stock": g["pos_stock"], "unlinked": g["unlinked"], "shared": g["shared"],
            "has_sku": any(x["sku"] for x in g["vars"]),
            "query": f"{core} {spec}".strip(),
            "default_title": re.sub(r"\s+", " ", f"{lead} {core} {spec_title(spec)}").strip(),
            "feed": zap_feed.fields(short, (smeta.get(sh["id"]) or {}) if sh else meta, g["importer"], p.get("name") or ""),
            "feed_set": bool(sh and (smeta.get(sh["id"]) or {}).get(zap_feed.K_WAR)),
            "shadow": {**_sh_view(sh), "url_ok": url_ok(g["attrs"], sh.get("url"))} if sh else None})
    if not groups:                                 # מוצר פשוט — כותרת למוצר עצמו
        groups = [{"vid": None, "label": "המוצר עצמו", "spec": "", "importer": "",
                   "price": float(p.get("price") or 0), "instock": p.get("stock_status") != "outofstock",
                   "colors": [], "pos_stock": row.get("pos_stock") or 0, "has_sku": True, "query": f"{core} {in_name}".strip(),
                   "default_title": re.sub(r"\s+", " ", f"{lead} {core} {in_name}").strip(), "shadow": None}]
    # צל שלא מתאים לאף תצורה (כתובת עם מאפיין שגוי) — מוצג כדי שיוצמד ויתוקן, לא נעלם
    orphans = [_sh_view(s) for s in shadows if s["id"] not in used]
    return {"ok": True, "id": p["id"], "name": p.get("name"), "type": p.get("type"),
            "hidden": meta.get("_woocommerce_zap_disable") == "yes",
            "zap_title": meta.get("_woocommerce_zap_product_name") or "",
            "mode": "title" if len(groups) == 1 and not shadows else "shadow",
            "blocked": zap_feed.blocked(p.get("categories") or []), "groups": groups, "orphans": orphans}


def _sh_view(s: dict) -> dict:
    title = s.get("zap_title") or s.get("name") or ""
    return {"id": s["id"], "title": title, "price": s.get("price"), "hidden": bool(s.get("hidden")),
            "bad": bool(BAD_TITLE.search(title))}


# ───────────────────────── דגמי זאפ ─────────────────────────
def parse_models(page: str) -> list:
    """כרטיסי דגם מדף החיפוש של זאפ: [{modelid, title, stores}] — בלי מודעות zap store."""
    out, seen = [], set()
    for c in re.split(r'(?=<div[^>]*class="[^"]*\bcard-v2\b(?!_)[^"]*")', page or "")[1:]:
        m = re.search(r'data-modelId="(\d+)"[^>]*aria-label="הוספה למועדפים: ([^"]+)"', c)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        n = re.search(r"השוואה ב-\s*(\d+)\s*חנויות", c)
        out.append({"modelid": int(m.group(1)), "title": re.sub(r"\s+", " ", _html.unescape(m.group(2))).strip(),
                    "stores": int(n.group(1)) if n else 0})
    return out


def _toks(s: str) -> list:
    s = re.sub(r"(\d+)\s*(tb|gb|mm)\b", r"\1\2", (s or "").lower())
    s = s.replace("+", " plus ")
    return re.findall(r"[a-z]+\d+[a-z0-9]*|\d+[a-z]*|[a-z]+", s)


def model_fits(query: str, title: str) -> bool:
    """הדגם בזאפ הוא בדיוק התצורה: כל מילות הדגם + גודל/נפח שלנו נמצאות, ואין סיומת דגם זרה (Pro/Max/…)."""
    zq, zt = _size(query), _size(title)
    if zq and zt and zq != zt:
        return False
    drop = lambda x, z: x.replace(z, " ") if z else x  # noqa: E731  — "8.7" נבדק כגודל, לא כשתי ספרות
    q, t = _toks(drop(_wifi(query), zq)), _toks(drop(_wifi(title), zt))
    # זאפ לא תמיד כותב WiFi (Xiaomi בלי, Samsung עם): דגם בלי LTE/5G **הוא** דגם ה-WiFi. ולהפך — תצורת LTE חייבת דגם סלולרי.
    if "wifi" in q:
        if set(t) & _CELL:
            return False
        q = [w for w in q if w != "wifi"]
    elif "lte" in q or "cellular" in q:
        if not set(t) & _CELL:
            return False
        q = [w for w in q if w not in _CELL]
    qs, ts = set(q) - {"ram"}, set(t) - {"ram"}
    glued_t = "".join(t)
    for w in qs - _OPTIONAL:
        if w in ts:
            continue
        if re.fullmatch(r"\d+(?:gb|tb|mm)", w):    # ⚠️ "8gb" אינו "128gb": יחידות נבדקות רק בשוויון מלא
            if w.endswith("gb") and int(w[:-2]) < 64 and not any(re.fullmatch(r"\d+gb", x) and int(x[:-2]) < 64 for x in ts):
                continue                           # זאפ לא ציין RAM
            return False
        i = q.index(w)                             # "Fold 8" מול "Fold8"
        near = [a + b for a, b in zip(q, q[1:])]
        if any(w in n and n in glued_t and n in ts for n in near[max(0, i - 1):i + 1]):
            continue
        # ⚠️ בלי יחידות: "12" של RedMagic 12 Pro נמצא ב-"12gb" וזוהה כ-RedMagic 11S Pro (23/12)
        if any(x.startswith(w) or x.endswith(w) for x in ts if len(w) > 1 and not re.fullmatch(r"\d+(?:gb|tb|mm)", x)
               and x in "".join(q)):
            continue
        return False
    joined_q = "".join(q)
    extra = {w for w in ts - qs if w in _QUAL and w not in joined_q}
    if extra:
        return False
    caps = lambda s: {x for x in s if re.fullmatch(r"\d+(?:gb|tb)", x) and (x.endswith("tb") or int(x[:-2]) >= 64)}
    return not (caps(qs) and caps(ts) and not (caps(qs) & caps(ts)))


def models(q: str) -> dict:
    import zap_scan
    full = re.sub(r"\s+", " ", _wifi(q)).strip()     # ההתאמה נבדקת מול המלא, כולל WiFi
    q = re.sub(r"\s+", " ", re.sub(r"\bwifi\b", " ", full, flags=re.I)).strip()
    if len(q) < 3:
        return {"ok": False, "error": "חיפוש קצר מדי"}
    # זאפ מחזיר דף ריק לשאילתה מפורטת מדי ("POCO X8 Pro 5G 256GB 8GB RAM") — מקצרים את החיפוש,
    # אבל ההתאמה נבדקת תמיד מול התצורה המלאה
    short = re.sub(r"\s+", " ", re.sub(r"\b\d{1,2}\s*GB\s*RAM\b|\b[45]G\b", " ", q, flags=re.I)).strip()
    base_q = re.sub(r"\s+", " ", re.sub(r"\b\d+\s*(?:TB|GB|mm)\b", " ", short, flags=re.I)).strip()
    size = _size(q)
    bare = re.sub(r"\s+", " ", base_q.replace(size, " ")).strip() if size else ""
    found, seen, err = [], set(), None
    for attempt in dict.fromkeys(x for x in (q, short, base_q, bare) if len(x) > 2):
        try:
            page = zap_scan._get(f"{zap_scan.BASE}/search.aspx?keyword={urllib.parse.quote(attempt)}")
        except Exception as e:  # noqa: BLE001
            logger.warning("zap models %s: %s", attempt, e)
            err = e
            continue
        for m in parse_models(page):
            if m["modelid"] not in seen:
                seen.add(m["modelid"])
                m["fit"] = model_fits(full, m["title"])
                found.append(m)
        if any(m["fit"] for m in found):
            break
    if not found and err:
        return {"ok": False, "error": "זאפ לא ענה — נסה שוב"}
    # "Redmi Pad SE" ו-"Redmi Pad SE 8.7" הם שני דגמים: אם זאפ מבדיל לפי גודל — רק מי שזהה לנו
    same = [m for m in found if _size(m["title"]) == size]
    if (size and same) or (not size and any(m["fit"] for m in same)):
        for m in found:
            m["fit"] = m["fit"] and _size(m["title"]) == size
    qs = set(_toks(q))
    for m in found:
        ts = set(_toks(m["title"]))
        m["_s"] = (len(qs & ts), -len(ts - qs))
    found.sort(key=lambda m: (not m["fit"], -m["stores"] if m["fit"] else 0, -m["_s"][0], -m["_s"][1]))
    for m in found:
        m.pop("_s")
    return {"ok": True, "q": q, "models": found[:12]}


# ───────────────────────── ביצוע ─────────────────────────
def _own_details(meta: dict) -> str:
    """תיאור לזאפ שנכתב ידנית (SIM/eSIM/NFC) נשמר; תיאור שאנחנו יצרנו נבנה מחדש לפי השדות."""
    d = str(meta.get("_woocommerce_zap_product_description") or "")
    return "" if re.fullmatch(r"מכשיר חדש\.(?: יבוא \S+\.)?(?: \d+ חודשי אחריות[^.]*\.)?", d) else d


def apply(pid: int, items: list, by: str = "") -> dict:
    """items: [{vid, title, modelid?, shadow_id?}]. shadow_id = תיקון צל קיים (כותרת + כתובת + מחיר).
    האב מוסתר מזאפ רק אחרי שלפחות צל אחד קיים בפועל."""
    import zap_feed
    import zap_hub
    import zap_price
    if not items:
        return {"ok": False, "error": "לא נבחרה אף תצורה"}
    if not _LOCK.acquire(timeout=90):
        return {"ok": False, "error": "יצירה אחרת רצה כרגע — נסה שוב בעוד דקה"}
    try:
        zap_price._shadow_cache_clear()
        p, vs = _load(pid)
        if not p or p.get("type") != "variable":
            return {"ok": False, "error": "מוצר צל נוצר רק ממוצר עם וריאציות"}
        groups = group_variations(vs, _hub_stock(pid)[1])
        shadows = _shadows(pid)
        mine = {int(s["id"]) for s in shadows}
        plan, titles = [], set()
        for it in items:                           # בדיקה מלאה לפני כתיבה ראשונה
            g = next((g for g in groups if any(str(v["id"]) == str(it.get("vid")) for v in g["vars"])), None)
            title = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()
            sid = int(it.get("shadow_id") or 0)
            if not g:
                return {"ok": False, "error": "אחת התצורות כבר לא קיימת במוצר — פתח את החלון מחדש"}
            if len(title) < 6 or BAD_TITLE.search(title):
                return {"ok": False, "error": f"כותרת לא תקינה ל-{g['label']}: {title or 'ריקה'}"}
            if title.lower() in titles:
                return {"ok": False, "error": f"אותה כותרת נבחרה לשתי תצורות: {title}"}
            if sid and sid not in mine:
                return {"ok": False, "error": f"מוצר צל #{sid} לא שייך למוצר הזה"}
            if not sid:
                ex = next((s for s in shadows if match_shadow(g["attrs"], s.get("url"))), None)
                if ex:
                    return {"ok": False, "error": f"כבר קיים מוצר צל ל-{g['label']} (#{ex['id']}) — פתח את החלון מחדש"}
            titles.add(title.lower())
            feed = None
            if isinstance(it.get("feed"), dict):   # דף ישן בלי השדות — לא נוגעים בקיים
                try:
                    feed = zap_feed.clean(it["feed"])
                except ValueError as e:
                    return {"ok": False, "error": f"{g['label']}: {e}"}
            plan.append((g, title, sid, it.get("modelid"), feed))
        base, auth = zap_price._wc()
        done, failed = [], []
        pmeta = {m["key"]: m["value"] for m in (p.get("meta_data") or [])}
        smeta = _metas([sid for _, _, sid, _, f in plan if sid and f])
        for g, title, sid, mid, feed in plan:
            rep = g["rep"]
            body = {"name": title, "external_url": deep_url(rep["url"], rep["id"]), "regular_price": f"{rep['price']:g}",
                    "sale_price": "", "stock_status": "instock" if g["instock"] else "outofstock"}
            try:
                if sid:
                    body["meta_data"] = [{"key": "_woocommerce_zap_product_name", "value": title}]
                    if feed:
                        body["meta_data"] += zap_feed.to_meta(feed, _own_details(smeta.get(sid) or {}))
                    r = requests.put(f"{base}/wp-json/wc/v3/products/{sid}", auth=auth, timeout=60, json=body)
                else:
                    feed = feed or zap_feed.fields(p.get("short_description") or "", pmeta, g["importer"], p.get("name") or "")
                    fm = zap_feed.to_meta(feed, _own_details(pmeta))
                    img = [{"id": rep["image"]}] if rep.get("image") else [
                        {"id": x["id"]} for x in (p.get("images") or [])[:1]]
                    body.update({
                        "type": "external", "status": "publish", "catalog_visibility": "hidden",
                        "categories": [{"id": c["id"]} for c in (p.get("categories") or [])],
                        "brands": [{"id": b["id"]} for b in (p.get("brands") or [])], "images": img,
                        "meta_data": [{"key": "gm_parent_product_id", "value": str(pid)},
                                      {"key": "_woocommerce_zap_product_name", "value": title}] + [
                            {"key": m["key"], "value": m["value"]} for m in (p.get("meta_data") or [])
                            if m.get("key") in zap_price._ZAP_INHERIT_META and m.get("value")
                            and m["key"] not in {x["key"] for x in fm}] + fm})
                    r = requests.post(f"{base}/wp-json/wc/v3/products", auth=auth, timeout=60, json=body)
                new = r.json() if r.ok else {}
            except Exception as e:  # noqa: BLE001
                logger.warning("zap shadow %s/%s failed: %s", pid, g["label"], e)
                failed.append({"label": g["label"], "error": "השרת לא ענה — ייתכן שנוצר, פתח את החלון מחדש לפני ניסיון נוסף"})
                continue
            if not new.get("id"):
                failed.append({"label": g["label"], "error": f"האתר החזיר {r.status_code}"})
                continue
            done.append({"id": int(new["id"]), "label": g["label"], "title": title, "price": rep["price"],
                         "url": new.get("permalink") or "", "updated": bool(sid), "modelid": mid})
            zap_price.act_log(new["id"], "title" if sid else "shadow", title)
            try:
                requests.post(f"{base}/wp-json/gm-zap/v1/purge/{new['id']}", auth=zap_price._wp_auth(), timeout=20)
            except Exception:  # noqa: BLE001
                pass
        hidden_ok = None
        if done:
            fresh = [d for d in done if not d["updated"]]
            if fresh:                              # תיקון כותרת בלבד לא נוגע באב
                hidden_ok = bool(zap_price.zap_visibility(int(pid), True).get("ok"))
            hid = {int(s["id"]) for s in shadows if s.get("hidden")}
            zap_hub.record_shadows(int(pid), [{**d, "hidden": d["id"] in hid} for d in done], by,
                                   bool(fresh and hidden_ok))
        zap_price._shadow_cache_clear()
        return {"ok": bool(done), "done": done, "failed": failed, "parent_hidden": hidden_ok,
                "blocked": zap_feed.blocked(p.get("categories") or []),
                "error": "" if done else (failed[0]["error"] if failed else "נכשל")}
    finally:
        _LOCK.release()
