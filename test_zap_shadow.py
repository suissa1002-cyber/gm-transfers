"""מוצרי צל לזאפ — קיבוץ תצורות, התאמת דגם, ובדיקות לפני כתיבה (בלי רשת)."""
import sys, types, json
st = {}
db = types.ModuleType("db")
db.sales_state_get = lambda k: st.get(k)
db.sales_state_set = lambda k, v: st.__setitem__(k, v)
db.sales_state_prefix = lambda p: []
sys.modules["db"] = db
import zap_shadow as z, zap_hub, zap_price

U = "https://x/p/?attribute_pa_%d7%92%d7%95%d7%93%d7%9c-%d7%9e%d7%a1%d7%9a={}&attribute_pa_color={}"
def V(i, size, col, price): return {"id": i, "sku": str(i), "price": price, "stock_status": "instock", "permalink": U.format(size, col),
    "attributes": [{"slug": "pa_גודל-מסך", "name": "גודל מסך", "option": size}, {"slug": "pa_color", "name": "בחירת צבע", "option": col}], "image": {"id": 9}}
VS = [V(1, "46mm", "blue", "1639"), V(2, "46mm", "yellow", "1639"), V(3, "41mm", "white", "1569")]
g = z.group_variations(VS)
assert [x["label"] for x in g] == ["41mm", "46mm"] and g[0]["rep"]["id"] == 3
bad_url = "https://x/p/?attribute_pa_בחירת-גודל-קוטר=41mm&attribute_pa_color=white"
assert z.match_shadow(g[0]["attrs"], bad_url) and not z.url_ok(g[0]["attrs"], bad_url) and not z.match_shadow(g[1]["attrs"], bad_url)
assert z.core_name("שעון חכם HUAWEI Watch GT 7 AMOLED סוללה עד 21 יום") == "HUAWEI Watch GT 7"
F = z.model_fits
assert F("HUAWEI Watch GT 7 46mm", "שעון חכם Huawei Watch GT 7 46mm Fluoroelastomer Strap")
assert not F("HUAWEI Watch GT 7 46mm", "שעון חכם Huawei Watch GT 7 Pro 46mm Fluoroelastomer Strap")
assert not F("HUAWEI Watch GT 7 46mm", "שעון חכם Huawei Watch GT 7 41mm Leather Strap")
assert not F("HUAWEI Watch GT 7 46mm", "שעון חכם Huawei Watch GT 6 46mm")
assert F("Samsung Galaxy Z Fold 8 256GB", "טלפון סלולרי Samsung Galaxy Z Fold8 SM-F971B 256GB 12GB RAM")
assert not F("POCO X8 Pro 256GB", "טלפון סלולרי Xiaomi Poco X8 Pro Max 256GB 12GB RAM")

calls = []
class R:
    ok, status_code = True, 200
    def __init__(s, j): s._j = j
    def json(s): return s._j
P = {"id": 50, "name": "GT 7", "type": "variable", "categories": [{"id": 1, "name": "שעונים"}], "brands": [], "images": [], "meta_data": []}
SH = [{"id": 77, "name": "GT 7 None", "url": bad_url, "price": 1569}]
z._load = lambda pid: (P, VS)
z._shadows = lambda pid: SH
z.requests = types.SimpleNamespace(post=lambda u, **k: (calls.append(("POST", u, k.get("json"))), R({"id": 90 + len(calls)}))[1],
                                   put=lambda u, **k: (calls.append(("PUT", u, k.get("json"))), R({"id": 77}))[1])
zap_price.zap_visibility = lambda pid, h: (calls.append(("HIDE", pid, h)), {"ok": True})[1]
ap = lambda *it: z.apply(50, list(it), "אודי")
T46, T41 = "שעון חכם Huawei Watch GT 7 46mm Fluoroelastomer Strap", "שעון חכם Huawei Watch GT 7 41mm Leather Strap"
for it in ([{"vid": 1, "title": "GT 7 00512gb"}], [{"vid": 1, "title": "GT 7 None"}], [{"vid": 1, "title": ""}], [{"vid": 99, "title": T46}],
           [{"vid": 1, "title": T46}, {"vid": 3, "title": T46, "shadow_id": 77}], [{"vid": 3, "title": T41}], [{"vid": 1, "title": T46, "shadow_id": 5}]):
    assert not ap(*it)["ok"], it
assert not calls, "נכתב משהו למרות שגיאה"
st[zap_hub.K_SNAP] = json.dumps({"at": "2026-12-22T00:00:00", "rows": [{"id": 50, "name": "GT 7", "on_zap": True, "zap_hidden": False, "shadows": [], "site_stock": "instock"}]})
r = ap({"vid": 3, "title": T41, "shadow_id": 77})
assert r["ok"] and [c[0] for c in calls] == ["PUT", "POST"] and calls[0][2]["external_url"] == z.deep_url(VS[2]["permalink"], VS[2]["id"]), calls   # POST = ניקוי מטמון
calls.clear()
r = ap({"vid": 1, "title": T46})
new = calls[0][2]
assert r["ok"] and new["external_url"] == z.deep_url(VS[0]["permalink"], VS[0]["id"]) and new["regular_price"] == "1639" and new["catalog_visibility"] == "hidden"
assert ("HIDE", 50, True) in calls
rows = {x["id"]: x for x in zap_hub.latest()["rows"]}
sid = r["done"][0]["id"]
assert rows[50]["vis_act"]["pending"] and rows[50]["is_shadow_parent"] and rows[50]["vis_act"]["by"] == "אודי"
assert rows[sid]["vis_act"]["kind"] == "shadow" and rows[sid]["vis_act"]["pending"] and rows[sid]["name"] == T46
print("✅ הכל עבר")
# מחיר התצורה = מה שיש בקופה, גם אם צבע בלי מלאי זול יותר
VP = [V(1, "46mm", "blue", "1500"), V(2, "46mm", "yellow", "1639")]
assert z.group_variations(VP, {"2": 1})[0]["rep"]["id"] == 2 and z.group_variations(VP)[0]["rep"]["id"] == 1
print("✅ מלאי קופה")
# צל קיים שתוקן מוצג מיד עם הכותרת והמחיר החדשים; תמונה חדשה יותר גוברת
def _fix(at):
    s = {"at": at, "rows": [{"id": 1, "shadows": [2]}, {"id": 2, "name": "x None", "price": 5}]}
    zap_hub._add_new_shadows(s, {"2": {"kind": "shadow", "parent": 1, "at": "2026-12-22T17:00:00", "name": "טוב", "price": 7}})
    return s["rows"][1]["name"], s["rows"][1]["price"]
assert _fix("2026-12-22T16:00:00") == ("טוב", 7) and _fix("2026-12-22T18:00:00") == ("x None", 5)
print("✅ צל שתוקן מוצג מיד")
# בלי מק"ט קופה = לא ידוע, לא אפס
def _sku(v, s): return {**v, "sku": s}
U = [_sku(V(1, "46mm", "blue", "10"), ""), _sku(V(2, "41mm", "white", "10"), "520916")]
assert [g["unlinked"] for g in sorted(z.group_variations(U, {"520916": 0}), key=lambda g: g["rep"]["id"])] == [1, 0]
print("✅ לא מקושר ≠ אין מלאי")
# רשמי ומקביל = אותו מק"ט קופה: המלאי משותף, גם כשהמק"ט יושב רק על אחד מהם
def I(i, imp, sku, price):
    return {"id": i, "sku": sku, "price": price, "stock_status": "instock", "image": {"id": 9},
            "permalink": f"https://x/p/?attribute_pa_color=black&attribute_pa_storage=00256gb&attribute_pa_אחריות-יבואן={imp}",
            "attributes": [{"slug": "pa_color", "name": "צבע", "option": "שחור"}, {"slug": "pa_storage", "name": "נפח", "option": "256GB"},
                           {"slug": "pa_אחריות-יבואן", "name": "אחריות יבואן", "option": imp}]}
S2 = z.group_variations([I(1, "יבואן-רשמי", "520079", "3999"), I(2, "יבואן-מקביל", "", "3789")], {"520079": 5})
assert [(g["pos_stock"], g["shared"], g["unlinked"]) for g in S2] == [(5, True, 0)] * 2, S2
print("✅ מלאי משותף לשני היבואנים")
# Redmi Pad SE 8.7: הגודל הוא חלק מהדגם, וזאפ לא כותב WiFi (אסי, 23/12/2026)
N = 'טאבלט חכם ועוצמתי - Xiaomi Redmi Pad SE 8.7"'
assert z.core_name(N) == "Xiaomi Redmi Pad SE 8.7" and z._lead(N, []) == "טאבלט", z.core_name(N)
assert z.core_name("טאבלט Xiaomi Redmi Pad 2 9.7״ 128GB 4GB RAM כולל כיסוי") == "Xiaomi Redmi Pad 2 9.7"
assert z.core_name("סמארטפון Google Pixel 11 Pro XL מסך 6.8״ מצלמה 50MP") == "Google Pixel 11 Pro XL"
W64, L64, L128 = (f"Xiaomi Redmi Pad SE 8.7 {x} RAM" for x in ("wifi 64GB 4GB", "lte 64GB 4GB", "lte 128GB 6GB"))
Z = ["טאבלט Xiaomi Redmi Pad SE 8.7 64GB 4GB RAM", "טאבלט Xiaomi Redmi Pad SE 8.7 128GB 6GB RAM", "טאבלט Xiaomi Redmi Pad SE 8.7 128GB 6GB RAM LTE",
     "טאבלט Xiaomi Redmi Pad 2 SE 9.7 64GB 4GB RAM", "טאבלט Xiaomi Redmi Pad SE 64GB 4GB RAM"]
import zap_scan
zap_scan._get = lambda u: "x"; z.parse_models = lambda p: [{"modelid": i, "title": t, "stores": 2} for i, t in enumerate(Z)]
fit = lambda q: [m["title"] for m in z.models(q)["models"] if m["fit"]]
assert fit(W64) == [Z[0]] and fit(L64) == [] and fit(L128) == [Z[2]], (fit(W64), fit(L64), fit(L128))
assert fit("Xiaomi Redmi Pad SE wifi 64GB 4GB RAM") == [Z[4]]
assert z.spec_title("wifi 64GB 4GB RAM") == "64GB 4GB RAM" and z.spec_title("lte 64GB 4GB RAM") == "64GB 4GB RAM LTE"
print("✅ טאבלטים: גודל בשם, WiFi/LTE")
A = "Samsung Galaxy Tab A11 Plus 128GB wifi 8GB RAM"
assert not F(A, "טאבלט Samsung Galaxy Tab A11 Plus 11 SM-X230 128GB 6GB RAM Wi-fi") and F(A, "טאבלט Samsung Galaxy Tab A11 Plus 11 SM-X230 128GB 8GB RAM Wi-Fi")
assert not F(A, "טאבלט Samsung Galaxy Tab A11 Plus 11 SM-X236 128GB 8GB RAM 5G") and F("Google Pixel 11 256GB 12GB RAM", "Google Pixel 11 256GB")
assert z.name_caps("טאבלט Xiaomi Redmi Pad 2 9.7״ 128GB 4GB RAM") == "128GB 4GB RAM" and z.name_caps("סמארטפון Infinix Note 50S 5G 8GB 256GB") == "256GB 8GB RAM"
assert z.name_caps("Xiaomi 256GB / 512GB") == "" and z.name_caps("Pixel 11 Pro") == ""
print("✅ RAM בשוויון מלא, נפח מתוך השם")

U = "https://x/p/?attribute_pa_color=silver&attribute_pa_s=%25d7%2590"
assert z.deep_url(U, 5) == U + "&gmv=5" and z.deep_url(U + "&gmv=5", 7) == U + "&gmv=7" and z.deep_url("https://x/p/", 5) == "https://x/p/?gmv=5"
assert z.url_attrs(z.deep_url(U, 5)) == z.url_attrs(U) and z.match_shadow({"pa_s": "א"}, z.deep_url(U, 5))
print("✅ קישור עם מזהה וריאציה")
