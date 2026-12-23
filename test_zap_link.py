"""python3 test_zap_link.py — דגם קיים בזאפ מול שיוך שגוי (בלי רשת)."""
import json, sys, types
from datetime import datetime, timedelta
D = {}
sys.modules["db"] = types.SimpleNamespace(sales_state_get=lambda k: D.get(k), sales_state_set=lambda k, v: D.__setitem__(k, v), sales_state_prefix=lambda p: [])
import zap_link as L, zap_scan, zap_shadow as z
CAT, OFF = [], {}
zap_scan._get = lambda u, *a: "x"
z.parse_models = lambda p: [{"modelid": i, "title": t, "stores": 2} for i, t in enumerate(CAT, 1)]
zap_scan.fetch_model = lambda m: {"offers": OFF.get(m, [])}
def R(name, **k): return {"id": 1, "name": name, "on_zap": True, "zap_state": "nomodel", "verdict": "title", "price": 100, **k}
def C(name, titles, **k): CAT[:] = titles; return L.check(R(name, **k))
XB = ["Microsoft Xbox Series X 1TB Digital Edition", "Microsoft Xbox Series X 1TB Blu-ray Edition"]
OFF[1] = [{"price": 90, "seller": "א"}, {"price": 95, "seller": "א"}, {"price": 120, "seller": "ב"}]
o = C("קונסולת משחק Microsoft Xbox Series X Digital Edition - נפח 1TB SSD - צבע לבן", XB)
assert (o["state"], o["modelid"], o["rank"], o["sellers"], o["low"]) == ("exists", 1, 2, 2, 90), o
o = C("קונסולת משחק Microsoft Xbox Series X - נפח 1TB SSD", XB, zap_title=XB[1])
assert o["modelid"] == 2 and o["n"] == 1, o
print("✅ Xbox: הדגם הנכון, מקום לפי חנות")
for name, titles in [("טלפון סלולרי ZTE Nubia RedMagic 12 Pro 256GB 12GB RAM", ["טלפון סלולרי ZTE Nubia RedMagic 11S Pro 256GB 12GB RAM"]),
                     ("כרטיס זכרון SanDisk Ultra Micro SDXC UHS-I – נפח 1.5TB", ["כרטיס זיכרון SanDisk Ultra Ultra micro SDXC 512GB SDSQUAC-512G"]),
                     ("שעון חכם HUAWEI Watch GT 6 Pro מהדורת HONMA טיטניום זהב", ["שעון חכם Huawei Watch GT 6 Pro 46mm Titanium Strap"]),
                     ("שואב רובוטי שוטף Ecovacs Deebot T80 Omni", ["שואב אבק רובוטי Ecovacs Deebot T80S Omni"]),
                     ("Apple Watch SE (2nd Generation) – שעון חכם אפל SE דור 2", ["שעון חכם Apple Watch SE 3rd Gen 2025 40mm"])]:
    assert C(name, titles)["state"] == "none", (name, titles)
print("✅ דגם דומה אינו הדגם")
assert C("שעון חכם Samsung Galaxy Watch Ultra 2 47mm LTE", ["שעון חכם Samsung Galaxy Watch Ultra2 SM-L715 LTE"])["state"] == "exists"
assert z.model_fits("HONOR Magic 9 Pro Max 512GB", "טלפון סלולרי Honor Magic9 Pro Max 512GB 12GB RAM")
print("✅ קוטר חסר בזאפ, ורווח לפני המספר")
now = datetime.now()
def A(link, act=None, **k): r = R("x", **k); L.attach([r], {"1": link}, {"1": act} if act else {}); return r
E1 = {"state": "exists", "title": XB[0], "modelid": 1, "n": 1, "key": "k", "at": now.isoformat()}
assert "לא שויכנו" in A(E1)["why"] and "key" not in A(E1)["link"]
assert "ממתין" in A(E1, {"kind": "title", "at": now.isoformat()}, zap_title=XB[0])["why"]
assert "לפנות" in A(E1, {"kind": "title", "at": (now - timedelta(days=4)).isoformat()}, zap_title=XB[0])["why"]
assert "link" not in A(E1, zap_state="model") and A(E1, verdict="unproven", why="w")["why"] == "w"
print("✅ הסיבה המוצגת")
CAT[:] = XB; L.refresh([R("קונסולת Microsoft Xbox Series X Digital Edition 1TB")], 0)
assert json.loads(D[L.K_LINK])["1"]["state"] == "exists" and L.refresh([R("קונסולת Microsoft Xbox Series X Digital Edition 1TB")], 0) == 0
z.models = lambda q: {"ok": False}; L.refresh([R("קונסולת Microsoft Xbox Series X Digital Edition 1TB", price=5)], 0)
assert json.loads(D[L.K_LINK])["1"]["state"] == "exists"
print("✅ מטמון; תקלה בזאפ לא מוחקת תשובה")
