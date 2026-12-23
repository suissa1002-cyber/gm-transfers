"""בחירת לקחים לפי שאלה — שהפרומפט של אלה לא יגדל עם הפלייבוק (23/12/2026)."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ella_kb as k  # noqa: E402

rows = [{"lesson": f"עובדה מספר {i} על נושא אחר לגמרי שאינו קשור לשום דבר " + "מילוי " * 25, "by": "אלה (עובדה)"} for i in range(3000)]
rows[7] = {"lesson": "כיסא גיימינג Dragon מגיע עם גלגלים ננעלים", "by": "אלה (עובדה)"}
rows[2999] = {"lesson": "כשל תשלום אינו חשד", "by": "קונסולת ניהול"}
rows[2998] = {"lesson": "תשובה של אסי", "by": "אסי (תשובה לשאלת אלה)"}
s = k.select(rows, "אפשר לעצור את הגלגלים בכיסא?")
assert rows[7] in s and rows[2999] in s and rows[2998] in s
for cap in (k.SAFE_CHARS, k.MAX_CHARS, k.LEARN_CHARS):
    assert len(k.text(k.select(rows, "עובדה על נושא", "", cap))) <= cap
big = [{"lesson": "x" * 400, "by": "קונסולת ניהול"} for _ in range(500)]
assert len(k.text(k.select(big, "שאלה", "", 8000))) <= 8000          # גם לקחי אסי לא חורגים
assert k.select(rows[:3], "לא קשור") == rows[:3] and k.select([], "x") == []   # פלייבוק קטן — הכל
assert k.words("לאייפון 17 פרו מקס") == k.words("iPhone 17 Pro Max") and k.words("הגלגלים") == k.words("גלגל")
print("✅ בחירה ותקרה")

os.environ.setdefault("URI_BRIDGE_KEY", "test")
import uri_bridge as u  # noqa: E402
u.fetch_playbook = lambda: rows
u.fetch_thread_native = lambda p, limit=8: "לקוח: היי"
u.fetch_context = lambda p: ""
calls, posts = [], []
u.requests.post = lambda url, **kw: posts.append((url, kw.get("json")))
u.time.sleep = lambda s: None


def fake(prompt, resume_sid=None, **kw):
    calls.append((len(prompt), resume_sid))
    return (True, "תשובה", "s1") if len(calls) >= OK_AT else (False, "Prompt is too long", None)


u.run_claude = fake
for src, OK_AT in (("bot", 2), ("panel", 2)):
    calls.clear(); posts.clear(); u._sessions.clear()
    u.process({"id": 1, "phone": "0", "question": "עובדה על הגלגלים?", "source": src})
    assert len(calls) == 2 and calls[1][0] < calls[0][0] < 80000, (src, calls)
    assert posts[0][1]["status"] == "done", (src, posts)
print("✅ פרומפט ארוך מדי → ניסיון שני קצר, בבוט ובפאנל")
OK_AT = 3                                             # סשן קיים שהתמלא → סשן חדש → מקוצר
calls.clear(); posts.clear(); u._sessions["0"] = {"sid": "old", "at": u.time.time()}
u.process({"id": 1, "phone": "0", "question": "עובדה על כיסא?", "source": "panel"})
assert [c[1] for c in calls] == ["old", None, None] and posts[0][1]["status"] == "done", calls
OK_AT = 1
for q in ("[WARMUP]",):
    calls.clear(); u._sessions.clear(); u.process({"id": 1, "phone": "0", "question": q, "source": "panel"})
    assert calls[0][0] < 80000
assert len(u.build_learn_prompt("0")) < 60000
print("✅ סשן מלא, חימום ולמידה")
