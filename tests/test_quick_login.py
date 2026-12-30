"""כניסה מהירה באישור טלגרם — שרת מלא על מאגר זמני, בלי רשת."""
import os
import sys
import tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.update(TRANSFERS_DB_PATH=os.path.join(tempfile.mkdtemp(), "t.db"), DATABASE_URL="", ADMIN_PASSWORD="legacy",
                  DEVICE_ENFORCE="1", WC_STORE_URL="https://example.invalid", WC_CONSUMER_KEY="k", WC_CONSUMER_SECRET="s")
from fastapi.testclient import TestClient  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
db.init_db(); main.cfg.ADMIN_PASSWORD = "legacy"; main.DEVICE_ENFORCE = True
c = TestClient(main.app, raise_server_exceptions=False)
sent, edits = [], []
main._tg_admin = lambda t, buttons=None: sent.append((t, buttons))
import requests  # noqa: E402
requests.post = lambda url, json=None, **k: edits.append((url.rsplit("/", 1)[1], json))
main.TG_ADMIN_CHAT = "1"
ADM = {"X-Admin-Key": "legacy"}
BR = {"cf-connecting-ip": "10.0.0.4"}
OUT = {"cf-connecting-ip": "99.9.9.9"}


def tap(data, chat="1"):
    n = len(edits)
    r = c.post("/api/tg/webhook", headers={"x-telegram-bot-api-secret-token": main._tg_webhook_secret()},
               json={"callback_query": {"id": "1", "data": data, "message": {"message_id": 5, "text": "כותרת\nא\n\nב", "chat": {"id": chat}}}})
    assert r.status_code == 200, r.text
    return [e[1].get("text", "") for e in edits[n:] if e[0] == "editMessageText"]


def req(slug="katya", h=BR):
    return c.post("/api/auth/quick/request", headers=h, json={"slug": slug})


def st(rid, h=BR):
    return c.post("/api/auth/quick/status", headers=h, json={"rid": rid}).json()


own = c.post("/api/admin/users", headers=ADM, json={"username": "boss", "name": "B", "password": "x" * 9, "role": "owner"}).json()["user"]["id"]
uid = c.post("/api/admin/users", headers=ADM, json={"username": "dana", "name": "דנה", "password": "x" * 9, "perms": ["whatsapp"]}).json()["user"]["id"]
Q = lambda i, s, h=ADM: c.post(f"/api/admin/users/{i}/quick-link", headers=h, json={"slug": s})  # noqa: E731
assert c.get("/katya").status_code == 404 and req().status_code == 404
assert Q(own, "boss").status_code == 400 and Q(uid, "health").status_code == 400 and Q(uid, "a b").status_code == 400
assert Q(uid, "katya", {}).status_code == 401 and Q(uid, "Katya").json()["slug"] == "katya"
assert c.get("/katya").status_code == 200 and c.get("/health").status_code == 200 and c.get("/nope").status_code == 404 and c.get("/").status_code == 200
assert next(u for u in c.get("/api/admin/users", headers=ADM).json()["users"] if u["id"] == uid)["quick"] == "katya"

# מחוץ לרשת של סניף: אין בקשה ואין הודעה בטלגרם
assert req(h=OUT).status_code == 400 and not sent
db.device_register("d" * 20, "עמדה", "", "1.1.1.1", "4", "approved")
c.get("/api/transfers?branch_id=4", headers={**BR, "X-Device-Token": "d" * 20})
j = req().json(); text, btn = sent[-1]; ok = btn[0]["callback_data"]
assert str(j["code"]) in text and "עד הלום" in text and "דנה" in text and j["rid"] not in str(sent)
assert st(j["rid"])["status"] == "pending" and st(j["rid"], OUT)["status"] == "expired"
assert tap(ok, chat="2") == [] and st(j["rid"])["status"] == "pending"      # רק הצ'אט של אסי
assert "אושר" in tap(ok)[0]
a = st(j["rid"]); assert a["status"] == "approved" and a["branch_id"] == 5
assert st(j["rid"])["status"] == "expired"                                  # אסימון פעם אחת
T = {"X-User-Token": a["token"]}
me = c.get("/api/auth/me", headers={**BR, **T}); assert me.status_code == 200 and me.json()["user"]["name"] == "דנה"
assert c.get("/api/auth/me", headers={**OUT, **T}).status_code == 401       # רק מהרשת שאושרה
assert c.get("/api/admin/users", headers={**BR, **T}).status_code == 403    # ההרשאות שלה בלבד
s = db.sessions_for_user(uid)[0]["expires_at"]; db.session_touch(a["token"]); assert db.sessions_for_user(uid)[0]["expires_at"] == s
with db._conn() as k:
    k.cursor().execute("UPDATE user_sessions SET last_seen = '2026-01-01T00:00:00+02:00'")
assert db.session_user(a["token"]) == (None, None); db.session_touch(a["token"]); assert db.session_user(a["token"])[0]
assert "נותק" in tap(ok.replace(":ok:", ":off:"))[0] and c.get("/api/auth/me", headers={**BR, **T}).status_code == 401

# כניסה רגילה ממשיכה להתארך
t = db.session_create(uid, "x", days=1); e = db.sessions_for_user(uid)[0]["expires_at"]; db.session_touch(t); assert db.sessions_for_user(uid)[0]["expires_at"] > e
# דחייה, בקשה חדשה מבטלת ישנה, תפוגה, מגבלה
j = req().json(); tap(sent[-1][1][1]["callback_data"]); assert st(j["rid"])["status"] == "denied"
j1 = req().json(); b1 = sent[-1][1][0]["callback_data"]; j2 = req().json(); assert "פגה" in tap(b1)[0] and st(j1["rid"])["status"] == "expired"
main._QUICK_REQ[j2["rid"]]["at"] -= 301; assert "פגה" in tap(sent[-1][1][0]["callback_data"])[0] and st(j2["rid"])["status"] == "expired"
assert [req().status_code for _ in range(3)] == [200, 200, 429]
main._QUICK_RATE.clear(); j = req().json(); Q(uid, ""); assert c.get("/katya").status_code == 404 and req().status_code == 404
print("quick login: all pass")
