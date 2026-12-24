"""בדיקות מתחרים לפי יצרן: התאמת דגם, בידוד בין בדיקות ומ-Anker, מחיר מבצע של KSP, אישור/ביטול מול WC מדומה."""
import json, os, sys, types
from datetime import date, timedelta
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
ST = {}
m = types.ModuleType("db")
m.setting_get = lambda k, d=None: ST.get(k, d)
m.setting_set = lambda k, v, by="": ST.__setitem__(k, v)
sys.modules["db"] = m
zp = types.ModuleType("zap_price"); zp.shadows_for = lambda pid: []; sys.modules["zap_price"] = zp
import competitor_checks as C
import competitor_prices as P

W = ["Xiaomi", "Razer", "Corsair", "Turtle Beach", "JBL", "Samsung"]
cmp = lambda a, b: C.compare(C.sig(a, W), C.sig(b, W))
CASES = [
    ("אוזניות גיימינג אלחוטיות Razer Kraken V4 עם THX Spatial Audio", "אוזניות גיימינג חוטיות Kraken V4 X Razer", ""),
    ("אוזניות גיימינג - Razer Kraken V4 X", "אוזניות גיימינג חוטיות Kraken V4 X Razer", "match"),
    ("מקלדת גיימינג RAZER BlackWidow V3", "מקלדת Blackwidow V3 Tenkeyless Razer", ""),
    ("עכבר גיימינג אלחוטי Razer Viper V3 Pro SE", "עכבר גיימינג Viper V3 Pro Razer", ""),
    ("עכבר גיימינג אלחוטי Razer Viper V3 Pro SE", "עכבר גיימינג אלחוטי Razer Viper V3 Pro SE - שחור", "match"),
    ("Razer Basilisk V3 35K – עכבר גיימינג עם חיישן Focus+ DPI 35,000", "עכבר גיימינג חוטי Basilisk V3 35K Razer", "match"),
    ("עכבר גיימינג חוטי - Razer Basilisk V3", "עכבר גיימינג חוטי Basilisk V3 35K Razer", "check"),
    ("משטח Razer Gigantus V2 Medium Pokémon Edition", "משטח לעכבר Gigantus V2 Medium Minecraft Edition Razer", ""),
    ("עכבר גיימינג Corsair Katar Pro", "עכבר גיימינג אלחוטי Katar Pro Corsair", "check"),
    ("אוזניות גיימינג אלחוטיות - Turtle Beach Stealth 600 Gen 2 MAX For Playstation", "אוזניות Turtle Beach Stealth 600 Gen 2 MAX Xbox", ""),
    ("אוזניות גיימינג אלחוטיות - Turtle Beach Stealth 600 Gen 2 MAX For Xbox", "אוזניות אלחוטיות Turtle Beach Stealth 600 Gen 3 Xbox", ""),
    ("אוזניות Corsair HS55", 'אוזניות גיימינג חוטיות 3.5 מ"מ HS55 Corsair', "match"),
    ("אוזניות גיימינג איכותיות עם סאונד היקפי - Corsair HS55", 'אוזניות גיימינג חוטיות 3.5 מ"מ HS55 Corsair', "check"),
    ("בקר אלחוטי Turtle Beach Rematch תואם Nintendo Switch 2 - עיצובי Super Mario", "בקר אלחוטי לקונסולה Nintendo Switch 2 צבע שחור Turtle Beach Rematch", ""),
    ("Samsung Galaxy S26 Ultra 256GB", "טלפון סלולרי Samsung Galaxy S26 Ultra SM-S948B 12GB/256GB", "check"),
    ("משטח לעכבר Corsair MM100", "משטח לעכבר Corsair MM300", ""),
    ("רמקול נייד - JBL Flip Essential", "רמקול אלחוטי נייד Flip Essential 2 JBL", ""),
    ("רמקול בלוטות' נייד - JBL Flip 7", "רמקול אלחוטי נייד Flip 7 JBL", "match"),
    ("רמקול בלוטות' נייד - JBL Flip 7", "רמקול אלחוטי נייד Flip 6 JBL", ""),
    ("סמארטפון Samsung Galaxy S26 Plus 12GB Ram", "סמארטפון Galaxy S26 Plus 12GB+512GB כסוף Samsung", "check"),
    ("סמארטפון Samsung Galaxy S26 Ultra", "כיסוי סיליקון מגנטי עבור Galaxy S26 Ultra - כחול Samsung", ""),
    ("עכבר Razer Cobra", "משטח Razer Cobra", ""),
    ("מצלמת אבטחה חכמה Xiaomi Smart Camera C701 4K 360°", "מצלמת אבטחה אלחוטית C701 Xiaomi - שיאומי", "match"),
    ("מצלמת אבטחה חכמה Xiaomi Smart Camera C701 Pro 4K זום פי 9", "מצלמת אבטחה אלחוטית C701 Xiaomi - שיאומי", ""),
    ("מצלמת אבטחה Xiaomi Smart Camera C500 Dual עם AI", "מצלמת אבטחה אלחוטית Smart Camera C500", ""),
    ("סמארטפון Xiaomi 17T עם מצלמת Leica", "מצלמת אבטחה Xiaomi 17T", ""),
]
for a, b, w in CASES:
    assert cmp(a, b) == w, (a, b, cmp(a, b), w)
print("✅ התאמת דגמים", len(CASES))

# KSP: price=רגיל, sale=מבצע · מוחדש מסונן
it = C._clean_items([{"name": "Razer A1", "price": 429, "sale": 245, "url": "https://ksp.co.il/web/item/1"},
                     {"name": "Razer B1", "price": 100, "sale": None, "approx": True}, {"name": "מציאון Razer C1", "price": 50},
                     {"name": "x", "price": 10, "url": "javascript:alert(1)"}])
assert (it[0]["price"], it[0]["was"]) == (245, 429) and it[1]["was"] is None and not it[1]["approx"] and len(it) == 3 and it[2]["url"] == ""
print("✅ מחיר מבצע")

BR = [{"id": 1, "name": "Razer"}]
a = C.save(None, "גיימינג", BR, C.default_sources(BR, ["ksp", "bug"]), "אסי")
b = C.save(None, "אחר", BR, C.default_sources(BR, ["ksp"]), "אודי")
try:
    C.save(None, "x", BR, [{"chain": "ksp", "url": "https://evil.example/"}]); assert 0
except ValueError: pass
assert not C._host_ok("https://127.0.0.1/") and not C._host_ok("http://www.bug.co.il/") and not C._host_ok("https://localhost/")
C.threading.Thread = lambda target, args, daemon: types.SimpleNamespace(start=lambda: None)
run = C.start_run(a["id"], "אסי"); ext = run["ext"][0]
assert [s["chain"] for s in C.start_run(a["id"], "", "bug")["sources"]] == ["bug"]
assert len(run["ext"]) == 1 and len(run["sources"]) == 2
before = {k: v for k, v in ST.items() if k.startswith(("cmp_", f"cmpc:{b['id']}"))}
C.ingest(run["token"], ext["id"], [{"name": "עכבר גיימינג אלחוטי Razer Viper V3 Pro SE", "price": 429, "sale": 245, "url": "https://ksp.co.il/web/item/9"}])
assert before == {k: v for k, v in ST.items() if k.startswith(("cmp_", f"cmpc:{b['id']}"))}
try:
    C.ingest(run["token"], b["sources"][0]["id"], []); assert 0
except ValueError: pass
C.ingest(run["token"], ext["id"], [])                                    # סריקה ריקה לא מוחקת
assert len(json.loads(ST[f"cmpc:{a['id']}:data"])[ext["id"]]["items"]) == 1
try:
    P.ingest(run["token"], ext["id"], []); assert 0                      # טוקן של בדיקה לא תקף ב-Anker
except ValueError: pass
C.ingest(run["token"], ext["id"], [], "https://www.ivory.co.il/catalog.php?act=all_az&q=x")   # "אין תוצאות" מפורש
assert C.results(a["id"])["fresh"][ext["id"]]["n"] == 0
C.ingest(run["token"], ext["id"], [{"name": "עכבר גיימינג אלחוטי Razer Viper V3 Pro SE", "price": 429, "sale": 245, "url": "https://ksp.co.il/web/item/9"}])
C.ingest(run["token"], ext["id"], [{"name": "Razer Q9", "price": 5, "url": "https://ksp.co.il/web/item/7"}], "", True)      # קריאה שנקטעה
assert len(json.loads(ST[f"cmpc:{a['id']}:data"])[ext["id"]]["items"]) == 2 and C.run_status(run["token"])["got"][ext["id"]]["error"]
C.ingest(run["token"], ext["id"], [{"name": "עכבר גיימינג אלחוטי Razer Viper V3 Pro SE", "price": 429, "sale": 245, "url": "https://ksp.co.il/web/item/9"}])
print("✅ סנכרון של בדיקה אחת בלבד, Anker לא מושפע")

# חנות מדומה
STORE = {"10": {"id": 10, "name": "עכבר גיימינג אלחוטי Razer Viper V3 Pro SE", "type": "simple", "regular_price": "399", "sale_price": "", "price": "399",
                "stock_status": "instock", "sku": "1", "permalink": "https://g/10", "date_on_sale_to": None, "date_on_sale_from": None},
         "20": {"id": 20, "name": "עכבר Razer Zed1", "type": "variable", "regular_price": "", "sale_price": "", "price": "200",
                "stock_status": "instock", "sku": "", "permalink": "https://g/20", "date_on_sale_to": None}}
VAR = {"21": {"id": 21, "regular_price": "300", "sale_price": "250", "price": "250", "date_on_sale_from": None, "date_on_sale_to": "2026-12-30T23:59:59"},
       "22": {"id": 22, "regular_price": "200", "sale_price": "", "price": "200"}}
PUTS = []
class R:
    ok = True; status_code = 200
    def __init__(s, j): s.j = j
    def json(s): return json.loads(json.dumps(s.j))
    def raise_for_status(s): pass
def get(u, **k):
    if u.endswith("/products"):
        inc = (k.get("params") or {}).get("include")
        return R([v for i, v in STORE.items() if not inc or i in str(inc).split(",")])
    if u.endswith("/variations"): return R(list(VAR.values()))
    return R(STORE[u.split("/")[-1]])
def put(u, json=None, **k):
    PUTS.append((u.split("/")[-1], json)); n = (VAR if "/variations/" in u else STORE)[u.split("/")[-1]]
    n.update(json); n["price"] = n["sale_price"] or n["regular_price"]; return R(n)
C.requests = types.SimpleNamespace(get=get, put=put)
cid = a["id"]; C.refresh_ours(cid)
r = {x["id"]: x for x in C.results(cid)["rows"]}
assert r[10]["low"] == 245 and r[10]["gap"] == 154 and r[10]["chains"]["bug"]["state"] == "nodata"
until = (date.today() + timedelta(days=7)).isoformat()
for bad in ({"id": 10, "price": 500, "until": until}, {"id": 10, "price": 245, "until": "2020-01-01"}, {"id": 10, "price": 245, "until": ""}, {"id": 99, "price": 5, "until": until}):
    try: C.plan_set(cid, [bad]); assert 0, bad
    except ValueError: pass
C.plan_set(cid, [{"id": 10, "price": 245, "until": until}, {"id": 20, "price": 180, "until": until}], "אודי")
assert not PUTS                                                           # הצעה לא נוגעת באתר
assert C.apply(cid, [77])[0]["ok"] is False and not PUTS                  # לא ממתין לאישור
orig = json.dumps([STORE["10"], VAR], sort_keys=True)
res = C.apply(cid, [10, 20], "אסי")
assert all(x["ok"] for x in res) and [x["n"] for x in res] == [1, 1]
assert STORE["10"]["sale_price"] == "245.00" and STORE["10"]["regular_price"] == "399" and STORE["10"]["date_on_sale_to"] == until + "T23:59:59"
n = len(PUTS); assert C.apply(cid, [10])[0]["ok"] is False and len(PUTS) == n   # לחיצה כפולה
C.revert(cid, 10, "אסי"); C.revert(cid, 20, "אסי")
assert STORE["10"]["price"] == "399" and VAR["21"]["sale_price"] == "250" and VAR["21"]["date_on_sale_to"].startswith("2026-12-30") and VAR["22"]["price"] == "200"
assert VAR["21"]["price"] == "250"                                        # גרסה במחיר אחר (נפח אחר) — לא נוגעים
# סנכרון מחיר קבוע: מותר גם לעלות, מחיר רגיל חדש, ביטול מחזיר הכול
C.plan_set(cid, [{"id": 10, "price": 420, "mode": "price", "rule": "יקר ב-₪21 לפי KSP"}], "אסי")
assert C.apply(cid, [10], "אסי")[0]["ok"] and STORE["10"]["regular_price"] == "420.00" and STORE["10"]["sale_price"] == ""
C.plan_set(cid, [{"id": 10, "price": 400, "mode": "price"}]); C.plan_set(cid, [{"id": 10, "price": None}])
C.revert(cid, 10, "אסי"); assert STORE["10"]["regular_price"] == "399" and STORE["10"]["price"] == "399"   # הביטול שרד הצעה שהוסרה
C.plan_set(cid, [{"id": 10, "price": 300, "mode": "price"}]); STORE["10"].update(regular_price="350", price="350"); n = len(PUTS)
x = C.apply(cid, [10])[0]; assert not x["ok"] and "השתנה" in x["error"] and len(PUTS) == n       # המחיר השתנה בינתיים
STORE["10"]["meta_data"] = [{"key": "_supplier", "value": "hamilton"}]
C.plan_set(cid, [{"id": 10, "price": 340, "mode": "price"}]); x = C.apply(cid, [10])[0]; assert "המילטון" in x["error"] and len(PUTS) == n
STORE["10"]["meta_data"] = []
try: C.plan_set(cid, [{"id": 10, "price": 350, "mode": "price"}]); assert 0
except ValueError: pass
C.archive(b["id"]); assert C.ids() == [cid]
print("✅ הצעה → אישור → ביטול")

# מוצרים שנבחרו אחד אחד
assert C.search_text("עכבר גיימינג חוטי ארגונומי - Razer Basilisk V3", "Razer") == "razer basilisk v3"
assert C.search_text("קל משקל, ביצועים ל FPS ו־Corsair Katar Pro - MOBA", "Corsair") == "corsair katar pro"
pr = C.clean_products([{"id": 20, "name": "עכבר Razer Zed1", "brand": "Razer"}, {"id": 20, "name": "כפול"}])
assert len(pr) == 1
src = C.default_sources([], ["ksp", "bug"], [{"id": 20, "name": "עכבר Razer Zed1", "brand": "Razer", "q": "razer zed1"}])
c = C.save(None, "מוצר אחד", [], src, "אודי", [{"id": 20, "name": "עכבר Razer Zed1", "brand": "Razer"}])
assert [s["pid"] for s in c["sources"]] == [20, 20]
r = C.start_run(c["id"]); assert r["ext"][0]["pages"] == C.PRODUCT_PAGES
C.refresh_ours(c["id"])
C.ingest(r["token"], r["ext"][0]["id"], [], "", False, True)
o = C.results(c["id"]); assert [x["id"] for x in o["rows"]] == [20] and o["rows"][0]["chains"]["ksp"]["state"] == "none"
for bad in ([], [{"id": i, "name": "x"} for i in range(1, 30)]):
    try: C.save(None, "x", [], src, "", bad); assert 0
    except ValueError: pass
print("✅ בחירת מוצרים")

# יצרן בקטגוריה מסוימת
STORE["10"]["categories"] = [{"id": 7, "name": "עכברים"}]; STORE["20"]["categories"] = [{"id": 8, "name": "מקלדות"}]
CB = C.clean_brands([{"id": 1, "name": "Razer", "cats": [{"id": 7, "name": "עכברים", "q": "razer עכבר"}]}])
assert C.clean_brands([{"id": 1, "name": "Razer", "cats": []}]) == [{"id": 1, "name": "Razer"}] == C.clean_brands(BR)
src = C.default_sources(CB, ["ksp"]); assert len(src) == 1 and src[0]["url"].endswith("razer%20%D7%A2%D7%9B%D7%91%D7%A8")
c = C.save(None, "עכברי Razer", CB, src); C.refresh_ours(c["id"])
assert [x["id"] for x in C.results(c["id"])["rows"]] == [10] and C.summary(c)["brands"] == ["Razer (עכברים)"]
C.save(c["id"], c["name"], BR, c["sources"]); assert {10, 20} <= {x["id"] for x in C.refresh_ours(c["id"])}
bc = C.brand_cats(1, "Razer"); assert {x["id"]: x["n"] for x in bc["cats"]} == {7: 1, 8: 1}
assert C._cat_query(["מצלמת אבטחה X1", "מצלמת אבטחה X2", "מצלמה X3"], "Xiaomi", "IP") == "xiaomi מצלמת אבטחה"
assert C._cat_query(["אוזניות אלחוטיות A", "אוזניות B"], "JBL", "אודיו") == "jbl אוזניות"
print("✅ יצרן בקטגוריה")
