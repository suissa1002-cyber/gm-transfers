"""בדיקות להסתרה האוטומטית של צללים שאזלו. בלי רשת: python3 test_zap_stock.py"""
import sys, types
db = types.ModuleType("db"); ST = {}
db.sales_state_get = lambda k: ST.get(k, ""); db.sales_state_set = lambda k, v: ST.__setitem__(k, v)
sys.modules["db"] = db
import zap_stock as z, zap_price, zap_hub

def V(i, stock, color=None, storage=None, ram=None):
    A, q = [], []
    for slug, name, x in (("pa_color", "צבע", color), ("pa_storage", "נפח", storage), ("pa_ram", "RAM", ram)):
        if x: A.append({"slug": slug, "name": name, "option": x}); q.append(f"attribute_{slug}={x.lower()}")
    return {"id": i, "price": "100", "stock_status": stock, "attributes": A, "permalink": "https://x/p/?" + "&".join(q)}
def S(i, q, t="", hidden=False): return {"id": i, "url": "https://x/p/?" + q, "zap_title": t, "name": t, "hidden": hidden}
IN, OUT = "instock", "outofstock"

# רק צבע, שני צללים — כל אחד לפי הצבע שלו (Huawei Ultimate 2)
hw = [V(1, OUT, "black"), V(2, IN, "blue")]
assert z.in_stock([S(10, "attribute_pa_color=black"), S(11, "attribute_pa_color=blue")], hw) == {10: False, 11: True}
# צל יחיד לתצורה — מספיק שצבע אחד במלאי
ph = [V(1, OUT, "black", "512GB"), V(2, IN, "white", "512GB"), V(3, OUT, "black", "1TB"), V(4, OUT, "white", "1TB")]
assert z.in_stock([S(10, "attribute_pa_color=black&attribute_pa_storage=512gb"), S(11, "attribute_pa_color=black&attribute_pa_storage=1tb")], ph) == {10: True, 11: False}
# קישור חלקי בלי RAM (OPPO), וערך ישן שלא קיים (Honor) — לפי הכותרת; לא מזוהה = לא נוגעים
op = [V(1, IN, "a", "512GB", "12GB"), V(2, OUT, "a", "1TB", "16GB")]
assert z.in_stock([S(10, "attribute_pa_storage=512gb"), S(11, "attribute_pa_storage=16gb1tb", "Honor 1TB 16GB RAM"), S(12, "attribute_pa_storage=zzz", "Honor")], op) == {10: True, 11: False, 12: None}

d = z.decide; H = {"5": {"st": "hidden", "at": "2026-01-02"}}
assert d(5, False, False, {}, {}) == "hide" and d(5, False, True, {}, {}) == "" and d(5, False, None, {}, {}) == ""
assert d(5, True, True, H, {}) == "show" and d(5, True, False, H, {}) == ""
assert d(5, True, True, {}, {}) == ""                                                         # אדם הסתיר — לא חוזר לבד
assert d(5, True, True, H, {"hidden": True, "by": "אודי", "at": "2026-01-03"}) == "forget"     # הסתיר אחרי האוטומציה
assert d(5, True, True, H, {"hidden": True, "by": z.BY_OUT, "at": "2026-01-03"}) == "show"
assert d(5, False, False, H, {}) == "override" and d(5, False, False, {"5": {"st": "override"}}, {}) == ""

# סבב מלא: הסתרה → חזרה, ומפסק בטיחות
SH, W, STK = {"7": [S(70, "attribute_pa_color=black"), S(71, "attribute_pa_color=blue")]}, [], {"v": hw}
zap_price.shadow_map = lambda: SH; zap_price._shadow_cache_clear = lambda: None
zap_price.zap_visibility = lambda i, h: (W.append((i, h)), [s.update(hidden=h) for L in SH.values() for s in L if s["id"] == i], {"ok": True})[2]
z._parent = lambda p: (True, STK["v"]) if STK["v"] is not None else None
assert [x["do"] for x in z.run(dry=True)["plan"]] == ["hide"] and not W
z.run(dry=False); assert W == [(70, True)]
STK["v"] = None; assert z.run(dry=False)["plan"] == [] and len(W) == 1                         # האתר לא ענה — לא נוגעים
STK["v"] = [V(1, IN, "black"), V(2, IN, "blue")]; z.run(dry=False); assert W[-1] == (70, False)
assert zap_hub._load(zap_hub.K_ACTS)["70"]["by"] == z.BY_BACK
z._parent = lambda p: (False, []); SH.clear(); SH["8"] = [S(100 + i, "") for i in range(11)]
n = len(W); r = z.run(dry=False); assert not r["ok"] and len(W) == n
print("✅ צללים לפי מלאי האתר")
