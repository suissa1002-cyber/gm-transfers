import zap_feed as f
P=f.parse
T=lambda *a: tuple(P(*a)[k] for k in ("months","by","kind"))
assert T("שנתיים אחריות יבואן רשמי המילטון")==(24,"המילטון","רשמי")
assert T("5 שנות אחריות יבואן רשמי בנדא")==(60,"בנדא","רשמי") and T("24 חודשי אחריות יבואן רשמי בנדא מגנטיק אפשרות לעד 12")==(24,"בנדא מגנטיק","רשמי")
assert T("18 חודשי אחריות יבואן רשמי המילטון")[0]==18 and T("שנתיים למכשיר ושנה לסוללה – יבואן רשמי המילטון")[0]==24
F9="שנתיים אחריות יבואן רשמי המילטון / שנה יבואן מקביל – עפ״י בחירת לקוח"
assert T(F9,"יבואן רשמי")==(24,"המילטון","רשמי") and T(F9,"יבואן מקביל")==(12,"","מקביל") and T(F9)==(0,"","")
X8="יבואן רשמי שנתיים אחריות , יבואן מקביל שנה אחת אחריות."
assert T(X8,"יבואן מקביל")==(12,"","מקביל") and T(X8,"יבואן רשמי")==(24,"","רשמי")
assert T("שנה אחריות יבואן רשמי בנדא","יבואן מקביל")==(0,"","מקביל")
assert T("שנה אחריות")==(12,"","") and T("אחריות לטיב המוצר באספקה")==(0,"","") and T("תוכנה – ללא אחריות")==(0,"","")
assert T("שנה אחריות על ידי היבואן הרשמי מודן")==(12,"מודן","רשמי") and T("12 חודשי אחריות יבואן")==(12,"","")
S='<div>אחריות:</div><div>שנתיים אחריות יבואן רשמי המילטון</div><div>תשלומים:</div>'
r=f.fields(S,{}); assert (r["months"],r["by"],r["kind"],r["days"])==(24,"המילטון","רשמי",6),r
assert f.fields(S,{f.K_DAYS:"1"})["days"]==1 and f.fields("",{f.K_WAR:"12 חודשי אחריות",f.K_BY:"Green Mobile"})["by"]=="Green Mobile"
m={x["key"]:x["value"] for x in f.to_meta(f.clean(r))}
assert m=={f.K_WAR:"24 חודשי אחריות יבואן רשמי",f.K_BY:"המילטון",f.K_DET:"מכשיר חדש. יבוא רשמי. 24 חודשי אחריות המילטון.",f.K_SHIP:"0.00",f.K_DAYS:""},m
assert {x["key"]:x["value"] for x in f.to_meta(f.clean({"days":1}),"SIM")}[f.K_DAYS]=="1"
assert all(x["value"]!="מכשיר חדש." for x in f.to_meta(f.clean({})))
for bad in ({"months":"abc"},{"days":99},{"months":999}):
    try: f.clean(bad); raise SystemExit("לא נחסם")
    except ValueError: pass
f._hid.update(at=9e12,ids={1954,1961,2019})
assert f.blocked([{"id":1954,"name":"טאבלטים"},{"id":1961,"name":"Xiaomi Pad"}]) and not f.blocked([{"id":2019,"name":"Poco"},{"id":1948,"name":"X"}]) and not f.blocked([])
import zap_shadow as z
assert z._own_details({f.K_DET:m[f.K_DET]})=="" and "eSIM" in z._own_details({f.K_DET:"מכשיר חדש. תומך SIM פיזי. תומך eSIM. תומך NFC. 12 חודשי אחריות Green Mobile."})
print("✅ שדות פיד")
G=lambda line,meta={},imp="": (lambda r:(r["months"],r["by"],r["kind"]))(f.fields(f"<b>אחריות:</b> {line} <b>תשלומים:</b>",meta,imp))
PX="יבואן מקביל"
assert G("שנה אחריות")==(12,PX,"מקביל") and G('12 חודשי אחריות ע"י היבואן Green Mobile אפשרות לעד 12')==(12,PX,"מקביל") and G("12 חודשי אחריות יבואן")==(12,PX,"מקביל")
assert G(F9,{},"יבואן מקביל")==(12,PX,"מקביל") and G(F9,{},"יבואן רשמי")==(24,"המילטון","רשמי") and G("שנה אחריות על ידי סל נאו.")==(12,"סל נאו","")
assert G("אחריות לטיב המוצר")==(0,"","")
assert G("שנה אחריות",{f.K_WAR:"12 חודשי אחריות",f.K_BY:"Green Mobile"})==(12,"Green Mobile","")      # Pixel: הגדרה קיימת לא נדרסת
m={x["key"]:x["value"] for x in f.to_meta(f.clean(f.fields("<b>אחריות:</b> שנה אחריות",{})))}
assert (m[f.K_WAR],m[f.K_BY],m[f.K_DET])==("12 חודשי אחריות",PX,"מכשיר חדש. יבוא מקביל. 12 חודשי אחריות יבואן מקביל."),m
assert z._own_details(m)=="" and G("שנה אחריות",m)==(12,PX,"מקביל")
print("✅ רשמי עם שם, מקביל בלי שם")
H=lambda n,imp: (lambda r:(r["months"],r["by"],r["kind"]))(f.fields(f"<b>אחריות:</b> {X8} <b>תשלומים:</b>",{},imp,n))
assert H("סמארטפון POCO X8 Pro 5G","יבואן רשמי")==(24,"המילטון","רשמי") and H("סמארטפון POCO X8 Pro 5G","יבואן מקביל")==(12,PX,"מקביל") and H("Samsung S26","יבואן רשמי")==(24,"","רשמי")
print("✅ POCO רשמי = המילטון")
