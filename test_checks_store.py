"""מאגר הצ'קים: העתקה מ-Monday, השוואה, מעבר, הוספה/עריכה/ביטול, כתיבה כפולה, R2. Monday ו-R2 מדומים."""
import sys, os, tempfile, io, json, hashlib, re
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ.update(TRANSFERS_DB_PATH=_tmp, DATABASE_URL="", ADMIN_PASSWORD="legacy-secret", CHECKS_PASSWORD="chk-secret", MONDAY_API_TOKEN="x")
for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"): os.environ.pop(k, None)
from fastapi.testclient import TestClient
from PIL import Image
import main, db, checks_store as S
db.init_db(); main.cfg.ADMIN_PASSWORD = "legacy-secret"
c = TestClient(main.app); fails = []
def check(label, cond, extra=""):
    print(f"{'✅' if cond else '❌'} {label}" + (f"  [{extra}]" if not cond else "")); cond or fails.append(label)
def jpg(col="white", size=(3000, 1400)):
    b = io.BytesIO(); Image.new("RGB", size, col).save(b, "JPEG"); return b.getvalue()

# ── Monday מדומה ──
BOARD, ASSETS, R2, SEQ, DOWN = {}, {}, {}, [900000], [False]
def item(i, num, sup, amt, due, grp="topics", img=True, note="", old=False):
    a = str(i * 10)
    if img: ASSETS[a] = jpg((i % 255, 90, 90))
    BOARD[str(i)] = {"id": str(i), "name": num, "created_at": "2025-01-01T00:00:00Z", "group": {"id": grp}, "column_values": [
        {"id": S.C_SUP, "text": "" if old else sup}, {"id": S.C_SUP_OLD, "text": sup if old else ""}, {"id": S.C_AMT, "text": str(amt)},
        {"id": S.C_DUE, "text": due}, {"id": S.C_ENTRY, "text": "2025-01-01"}, {"id": S.C_NOTE, "text": note}, {"id": S.C_BANK, "text": "בנק פועלים"},
        {"id": S.C_FILE, "text": f"https://x.monday.com/protected_static/1/resources/{a}/c.jpg" if img else ""}]}
def setcol(it, k, v): next(x for x in it["column_values"] if x["id"] == k)["text"] = v
def apply(it, v):
    v = json.loads(v)
    for k, x in v.items():
        if k == "name": it["name"] = x; continue
        setcol(it, k, x["labels"][0] if isinstance(x, dict) and x.get("labels") else x.get("date", "") if isinstance(x, dict) else x)
def fake_gql(q, variables=None, timeout=60):
    v = variables or {}
    if DOWN[0]: raise RuntimeError("Monday down")
    if "create_item" in q:
        SEQ[0] += 1; item(SEQ[0], v["n"], "", 0, "", grp=v["g"], img=False); apply(BOARD[str(SEQ[0])], v["v"]); return {"create_item": {"id": str(SEQ[0])}}
    if "delete_item" in q: BOARD.pop(re.search(r"item_id: (\d+)", q)[1]); return {}
    if "change_multiple" in q: apply(BOARD[v["i"]], v["v"]); return {}
    if "move_item" in q: BOARD[v["i"]]["group"]["id"] = v["g"]; return {}
    if "assets(ids" in q: return {"assets": [{"id": a, "name": "c.jpg", "public_url": "http://s3/" + a} for a in v["i"] if a in ASSETS]}
    L = json.loads(json.dumps(list(BOARD.values())))
    if "next_items_page" in q: return {"next_items_page": {"cursor": None, "items": L[2:]}}
    return {"boards": [{"items_page": {"cursor": "n", "items": L[:2]}}]}
S.gql = fake_gql
UP_FAIL = [False]
def fake_upload(mid, data, name, mime):
    if UP_FAIL[0] or DOWN[0]: raise RuntimeError("upload failed")
    SEQ[0] += 1; ASSETS[str(SEQ[0])] = data; setcol(BOARD[str(mid)], S.C_FILE, f"https://x/resources/{SEQ[0]}/c.jpg")
S.monday_upload = fake_upload
class Resp:
    def __init__(s, content=b"", code=200, headers=None): s.content, s.status_code, s.headers, s.text = content, code, headers or {"Content-Type": "image/jpeg"}, ""
    def raise_for_status(s):
        if s.status_code >= 400: raise RuntimeError(s.status_code)
class Rq:
    @staticmethod
    def get(u, timeout=0): return Resp(ASSETS[u.rsplit("/", 1)[1]])
    @staticmethod
    def put(u, data, headers, timeout=0):
        R2[u.split(".com/", 1)[1]] = data; return Resp(headers={"ETag": '"%s"' % hashlib.md5(data).hexdigest()})
    @staticmethod
    def post(*a, **k): raise RuntimeError("no net")
S.requests = Rq; S.time.sleep = lambda s: None

T = S.today_il()
item(1, "1001", "המילטון", 5000.5, "2025-03-01"); item(2, "1002", "GSM", 7000, "2099-01-01", note="שורה\nשנייה")
item(3, "1003", "NST", 100, "2099-02-01", grp=S.G_CANCELLED); item(4, "1004", "STS", 1, "2024-02-01", old=True, grp=S.G_PASSED); item(5, "1005", "GSM", 9, "2099-01-01", img=False)
K, A = {"X-Checks-Key": "chk-secret"}, {"X-Admin-Key": "legacy-secret"}

check("⛔ בלי הרשאה: list/add/edit/img/store", [c.get("/api/checks/list").status_code, c.post("/api/checks/add").status_code, c.post("/api/checks/edit/1").status_code,
      c.get("/api/checks/img/10").status_code, c.get("/api/checks/store/status").status_code, c.post("/api/checks/store", json={"mode": "greenos"}).status_code] == [401] * 6)
check("⛔ מפתח הצ'קים לא יכול לעביר מצב", c.post("/api/checks/store", headers=K, json={"mode": "greenos"}).status_code == 401)
r = c.get("/api/checks/list", headers=K).json()
check("מצב monday: כל העמודים, כולל ספק מהעמודה הישנה", r["mode"] == "monday" and len(r["checks"]) == 5 and r["checks"][3]["supplier"] == "STS" and r["checks"][0]["amount"] == 5000.5 and r["checks"][0]["image"] == "10", r)
check("צילום לפני העתקה — נמשך מ-Monday", c.get("/api/checks/img/10", headers=K).content[:2] == b"\xff\xd8")
S.tick(); check("import=off → שום דבר לא מועתק", S.status()["checks"] == 0)
c.post("/api/checks/store", headers=A, json={"import_level": "full"}); S.tick()
st = c.get("/api/checks/store/status", headers=A).json()
check("העתקה מלאה: 5 צ'קים, 4 צילומים", st["checks"] == 5 and st["images"]["got"] == 4 and not st["images"]["err"], st)
v = c.get("/api/checks/store/status?verify=1", headers=A).json(); check("השוואה נקייה", v["ok"] and v["diffs"] == 0 and v["sum_monday"] == v["sum_greenos"] == 12110.5, v)
setcol(BOARD["1"], S.C_AMT, "5001"); v = S.verify(); check("השוואה תופסת הבדל בסכום", not v["ok"] and v["examples"][0]["field"] == "amount", v)
S.import_items(); check("עדכון ב-Monday → מתעדכן אצלנו", S.verify()["ok"])
x = BOARD.pop("5"); S.import_items(); check("נמחק ב-Monday → מסומן, לא נמחק", S.verify()["ok"] and len(S._rows("SELECT id FROM ck_check")) == 5); BOARD["5"] = x; S.import_items(); check("חזר ל-Monday → חזר אצלנו", S.status()["checks"] == 5)
keep = dict(BOARD); [BOARD.pop(k) for k in ("2", "3", "4", "5")]
try: S.import_items(); check("Monday חלקי → לא מעדכן", False)
except RuntimeError: check("Monday חלקי → לא מעדכן", True)
BOARD.update(keep)

DOWN[0] = True; r = c.get("/api/checks/list", headers=K).json(); check("Monday לא זמין → המסך נטען מהעותק, עם השעה", len(r["checks"]) == 5 and r["as_of"] and r["checks"][0]["image"], r)
check("Monday לא זמין → הוספה נדחית ולא הולכת לאיבוד בשקט", c.post("/api/checks/add", headers=K, data={"number": "1", "supplier": "a", "amount": "1", "due": "2099-01-01"}).status_code == 502); DOWN[0] = False
def _lim(*a, **k): raise S.MondayLimit("מכסה")
_g0, n = S.gql, len(BOARD); S.gql = _lim; W = {"number": "7001", "supplier": "GSM", "amount": "10", "due": "2099-01-01", "client_id": "w1"}
r = c.post("/api/checks/add", headers=K, data=W, files={"file": ("w.jpg", jpg("green"), "image/jpeg")}); r2 = c.post("/api/checks/add", headers=K, data=W); wid = r.json().get("id")
check("מכסה נגמרה → הצ'ק נשמר אצלנו, פעם אחת", r.status_code == 200 and r.json()["waiting"] and r2.json()["id"] == wid, r.text)
check("ומוצג במסך עם צילום", any(x["id"] == wid and x["image"] for x in c.get("/api/checks/list", headers=K).json()["checks"])); S.mirror_push()
S.gql = _g0; check("Monday חזר, לפני הכתיבה: עדיין מוצג", any(x["id"] == wid for x in S.list_checks()["checks"])); S.import_items(); check("הייבוא לא מסמן אותו כמחוק", not S._rows("SELECT missing_in_monday m FROM ck_check WHERE id = ?", (wid,))[0]["m"])
S.mirror_push(); S.import_items(); S.import_images(); L = S.list_checks()["checks"]
check("נכתב ל-Monday פעם אחת עם צילום, בלי כפול, והשוואה נקייה", len(BOARD) == n + 1 and sum(x["number"] == "7001" for x in L) == 1 and next(x for x in L if x["number"] == "7001")["image"] and S.verify()["ok"], S.verify())
_b = next(k for k, b in BOARD.items() if b["name"] == "7001"); BOARD.pop(_b)
with db._conn() as _c: _c.cursor().execute("DELETE FROM ck_image WHERE check_id = ?", (wid,)); _c.cursor().execute("DELETE FROM ck_check WHERE id = ?", (wid,))
_g, CALLS = S.gql, []; S.gql = lambda *a, **k: (CALLS.append(1), _g(*a, **k))[1]; r = c.get("/api/checks/list?cached=1", headers=K).json(); check("מסך הבית לא קורא ל-Monday", not CALLS and len(r["checks"]) == 5)
F = {"number": "2001", "supplier": "המילטון", "amount": "1,234.50", "due": "2099-05-01", "bank": "בנק לאומי", "notes": "x"}
UP_FAIL[0] = True; n = len(BOARD); r = c.post("/api/checks/add", headers=K, data=F, files={"file": ("a.jpg", jpg(), "image/jpeg")})
check("monday: צילום נכשל → הצ'ק לא נשאר", r.status_code == 502 and len(BOARD) == n, r.text); UP_FAIL[0] = False
r = c.post("/api/checks/add", headers=K, data=F, files={"file": ("a.jpg", jpg(), "image/jpeg")}); check("monday: הוספה עם צילום", r.status_code == 200 and len(BOARD) == n + 1, r.text)
check("monday: עריכה חסומה", c.post("/api/checks/edit/1", headers=K, data={"notes": "z"}).status_code == 400)
for bad in ({"amount": "nan"}, {"amount": "0"}, {"amount": "abc"}, {"due": "2099-13-01"}, {"number": " "}, {"supplier": ""}):
    r = c.post("/api/checks/add", headers=K, data={**F, **bad}); check(f"קלט שגוי נדחה {bad}", r.status_code == 400, r.text)
check("קובץ שאינו תמונה נדחה", c.post("/api/checks/add", headers=K, data=F, files={"file": ("a.jpg", b"zzz", "image/jpeg")}).status_code == 400)

S.import_items(); r = c.post("/api/checks/store", headers=A, json={"mode": "greenos"}); check("⛔ מעבר נחסם כשחסר צילום", r.status_code == 400 and S.mode() == "monday", r.text)
S.import_images(); r = c.post("/api/checks/store", headers=A, json={"mode": "greenos"}); check("⛔ מעבר נחסם בלי עותק שני", r.status_code == 400 and "העותק השני" in r.text, r.text)
os.environ.update(R2_ACCOUNT_ID="acc", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s", R2_BUCKET="b"); CALLS.clear(); S.r2_originals(); check("העלאת מקורות: קריאה אחת לכל הקבוצה", len(CALLS) == 1, len(CALLS)); S.tick()
check("מקורות מלאים ב-R2, זהים", sum("originals" in k for k in R2) == 5 and R2["b/checks/originals/1/10.jpg"] == ASSETS["10"], list(R2))
r = c.post("/api/checks/store", headers=A, json={"mode": "greenos"}); check("מעבר הצליח", r.status_code == 200 and S.mode() == "greenos", r.text)
check("עותק יומי ב-R2", len(json.loads(R2[f"b/checks/daily/{T}.json"])["checks"]) == 6)
check("מסך ישן נחסם", "errors" in c.post("/api/checks/gql", headers=K, json={"query": "{x}"}).json() and c.post("/api/checks/upload", headers=K, data={"item_id": "1"}).status_code == 409)
DOWN[0] = True   # מכאן Monday נפול — המסך חייב לעבוד
L = {x["number"]: x for x in c.get("/api/checks/list", headers=K).json()["checks"]}
check("greenos: קבוצה לפי תאריך + בוטל נשמר", (L["1001"]["group"], L["1002"]["group"], L["1003"]["group"]) == (S.G_PASSED, S.G_ACTIVE, S.G_CANCELLED), L)
main._CK_IMG_CACHE.clear(); im = c.get("/api/checks/img/10?rot=1", headers=K); check("צילום מהמאגר שלנו + סיבוב", im.status_code == 200 and Image.open(io.BytesIO(im.content)).size[1] == 1400)
G = {**F, "number": "3001", "client_id": "abc"}; j = jpg("blue"); r1 = c.post("/api/checks/add", headers=K, data=G, files={"file": ("n.jpg", j, "image/jpeg")}).json(); r2 = c.post("/api/checks/add", headers=K, data=G, files={"file": ("n.jpg", j, "image/jpeg")}).json()
check("greenos: הוספה; לחיצה כפולה → אותו צ'ק", r1["id"] == r2["id"] and r2.get("existing"), (r1, r2))
nid = r1["id"]; S.tick(); check("Monday נפול → ממתין, לא אובד", S.status()["mirror_pending"] == 1)
img = next(x for x in S.list_checks()["checks"] if x["id"] == nid)["image"]; check("צילום חדש מוצג", c.get(f"/api/checks/img/{img}", headers=K).status_code == 200)
DOWN[0] = False; S.tick(); S.tick(); m = [b for b in BOARD.values() if b["name"] == "3001"]
check("Monday חזר → נכתב פעם אחת עם צילום", len(m) == 1 and S.asset_ids(m[0]["column_values"][-1]["text"]) and S.status()["mirror_pending"] == 0, m)
check("המקור המלא ב-R2 והתפנה מהמאגר", any(j == x for x in R2.values()) and S._rows("SELECT orig FROM ck_image WHERE id = ?", (img,))[0]["orig"] is None)
check("השוואה אחרי הוספה נקייה", S.verify()["ok"], S.verify())
r = c.post(f"/api/checks/edit/{nid}", headers=K, data={"amount": "999", "notes": "תוקן"}, files={"file": ("n2.jpg", jpg("red"), "image/jpeg")}).json(); check("עריכה: סכום, הערה, צילום", set(r["changed"]) == {"amount", "notes", "image"}, r)
r = c.post("/api/checks/edit/2", headers=K, data={"cancelled": "1"}).json(); check("ביטול צ'ק", r["changed"] == ["grp"], r)
S.tick(); check("עריכה וביטול עברו ל-Monday", BOARD["2"]["group"]["id"] == S.G_CANCELLED and S.verify()["ok"], S.verify())
check("שמירה בלי שינוי → כלום", c.post("/api/checks/edit/2", headers=K, data={"number": "1002"}).json()["changed"] == [], "")
c.post("/api/checks/edit/2", headers=K, data={"cancelled": "0"}); check("החזרה מביטול", next(x for x in S.list_checks()["checks"] if x["id"] == "2")["group"] == S.G_ACTIVE)
check("⛔ חזרה ל-Monday עם שינוי ממתין נחסמת", c.post("/api/checks/store", headers=A, json={"mode": "monday"}).status_code == 400)
with db._conn() as _c: _c.cursor().execute("UPDATE ck_check SET amount = 0 WHERE id = '5'")
check("ביטול צ'ק ישן עם נתונים חסרים", c.post("/api/checks/edit/5", headers=K, data={"cancelled": "1"}).status_code == 200)
check("צ'ק לא קיים → 404", c.post("/api/checks/edit/zzz", headers=K, data={"notes": "a"}).status_code == 404)
check("יומן שינויים", len(S._rows("SELECT * FROM ck_log WHERE check_id = ?", (nid,))) == 2)
S.tick(); r = c.post("/api/checks/store", headers=A, json={"mode": "monday"}); n = S.status()["checks"]; S.import_items()
check("חזרה ל-Monday בלי כפולים", r.status_code == 200 and S.status()["checks"] == n and S._rows("SELECT COUNT(*) AS n FROM ck_check")[0]["n"] == n, r.text)
os.environ["R2_SECRET_ACCESS_KEY"] = "PASTE_HERE"; check("מפתח שעוד לא הוזן → R2 לא פעיל", not S.r2_ready()); os.environ["R2_SECRET_ACCESS_KEY"] = "s"
sent = []; main._tg_admin = lambda t, *a, **k: sent.append(t); S.R2_LIMIT = S.r2_used() + 10; n = len(R2)
for _ in range(2):
    try: S.r2_put("checks/x", b"z" * 11); check("תקרת 8GB", False)
    except RuntimeError: pass
check("תקרת R2: נעצר, והתראה אחת בלבד", len(R2) == n and len(sent) == 1, sent)
from PIL import ImageOps
_b = Image.effect_noise((60, 40), 90).convert("RGB")
def _o(o):
    e = Image.Exif(); e[0x0112] = o; b = io.BytesIO(); _b.save(b, "JPEG", exif=e, quality=95); return b.getvalue()
def _same(o):
    a = Image.open(io.BytesIO(S.shrink(_o(o), quality=95))); b = ImageOps.exif_transpose(Image.open(io.BytesIO(_o(o)))).convert("RGB")
    return a.size == b.size and sum(abs(x - y) for p, q in zip(a.getdata(), b.getdata()) for x, y in zip(p, q)) / (a.size[0] * a.size[1] * 3) < 12
check("כיוון צילום: זהה לספרייה בכל 8 המצבים", all(_same(o) for o in range(1, 9)), [o for o in range(1, 9) if not _same(o)])
import importlib.util as _iu
_sp = _iu.spec_from_file_location("ck_real", S.__file__); _m = _iu.module_from_spec(_sp); _sp.loader.exec_module(_m)
class _L:
    status_code = 200
    @staticmethod
    def json(): return {"errors": [{"message": "Daily limit exceeded", "extensions": {"code": "DAILY_LIMIT_EXCEEDED", "retry_in_seconds": 60}}]}
_m.requests = type("Q", (), {"post": staticmethod(lambda *a, **k: _L)})
try: _m.gql("{x}"); check("מכסה יומית → הודעה בעברית עם שעה", False)
except _m.MondayLimit as e: check("מכסה יומית → הודעה בעברית עם שעה", re.search(r"\d\d:\d\d", str(e)), str(e))
# חתימת R2 מול הדוגמה הרשמית של AWS (S3 GET Object)
h = S.sign_v4("GET", "examplebucket.s3.amazonaws.com", "/test.txt", hashlib.sha256(b"").hexdigest(), "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "20130524T000000Z", region="us-east-1", extra={"range": "bytes=0-9"})
check("חתימה תואמת לדוגמה הרשמית", h["Authorization"].endswith("f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"), h)
os.unlink(_tmp); print("\n" + ("✅ הכול עבר" if not fails else f"❌ נכשלו {len(fails)}: {fails}")); sys.exit(1 if fails else 0)
