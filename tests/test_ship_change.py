"""שינוי אופן משלוח בהזמנה ששולמה: אישור לפני, ורישום מי שינה. (הזמנה 56364, 28/12/2026) — בלי רשת."""
import os
import re
import sys
from typing import Optional  # noqa: F401
s = open(os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8").read()
ns = {}
for f in ("_ship_change_warning", "_ship_change_note"):
    exec(re.search(rf"def {f}\(.*?(?=\n\n\n)", s, re.S)[0], ns)
W, N = ns["_ship_change_warning"], ns["_ship_change_note"]
o = {"id": 1, "number": "1", "total": "3333.00", "shipping_total": "0.00", "shipping_tax": "0.00", "date_paid": "x",
     "billing": {"first_name": "נדב"}, "shipping_lines": [{"method_title": "רגיל"}]}
m = W(o, "אקספרס", "89")
assert "3,333 ₪ ל-3,422 ₪" in m and "של נדב" in m and "לא יחויב ב-89" in m, m
assert W(o, "איסוף", "0") == ""                                        # אותו סכום
assert W({**o, "date_paid": None}, "אקספרס", "89") == ""               # לא שולמה
assert "לא יזוכה אוטומטית ב-89" in W({**o, "total": "3422", "shipping_total": "89"}, "רגיל", "0")
assert N("רגיל", "אקספרס", "3333.00", "3422.00", "אודי") == "אופן משלוח שונה מ: רגיל | ל: אקספרס | סכום: 3333.00 הפך ל-3422.00 | ע״י אודי (דרך GreenOS)"
assert "סכום" not in N("רגיל", "איסוף", "10", "10", "אודי")
r = re.search(r"def admin_order_shipping_method.*?\n\n\nclass ", s, re.S)[0]
assert r.index("409") < r.index("_rq.put(")                            # השאלה לפני הכתיבה
print("ship change: all pass")
sys.exit(0)
