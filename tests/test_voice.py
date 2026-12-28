# -*- coding: utf-8 -*-
"""בדיקות קול — בלי רשת: python3 tests/test_voice.py  (תור התמלול + ניקוי הטקסט להקראה ב-voice.js)"""
import json
import os
import subprocess
import sys
import threading
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import voice as v


def fails(fn, part):
    try:
        fn()
    except v.VoiceError as e:
        assert part in str(e), str(e)
        return
    raise AssertionError("expected: " + part)


# ── תור ──
fails(lambda: v.transcribe(b""), "ריקה")
fails(lambda: v.transcribe(b"x"), "לא מחובר")                 # אף פעם לא התחבר → תשובה מיידית, לא המתנה
assert v.stt.next(0) is None and v.stt.online()


def agent(n, fn):
    def run():
        for _ in range(n):
            j = v.stt.next(5)
            if j:
                fn(*j)
    t = threading.Thread(target=run)
    t.start()
    return t


t = agent(3, lambda i, d: v.stt.done(i, " טקסט " + d.decode()))
out = {}
ts = [threading.Thread(target=lambda k=k: out.update({k: v.transcribe(k.encode())})) for k in "abc"]
[x.start() for x in ts]; [x.join() for x in ts]; t.join()
assert out == {k: "טקסט " + k for k in "abc"}, out          # כל אחד מקבל את התשובה שלו
t = agent(1, lambda i, d: v.stt.done(i, error="התמלול נכשל")); fails(lambda: v.transcribe(b"x"), "נכשל"); t.join()
fails(lambda: v.transcribe(b"x", 0.1), "יותר מדי זמן")
assert not v.stt.q and not v.stt.j                                # פג הזמן → לא נשאר בתור
v.stt.done("no-such-job", "x")
v.stt.warm(); assert v.stt.next(0) == ("warm", b"") and v.stt.next(0) is None
v.stt.seen = time.time() - 100; assert not v.stt.online()

# טקסט ביניים: מסומן PCML, וסופי תמיד לפניו בתור
v.stt.next(0); R = {}
ts = []
for k, f in (("live", lambda: v.live(b"a")), ("live2", lambda: v.live(b"b")), ("final", lambda: v.transcribe(b"PCM1c"))):
    ts.append(threading.Thread(target=lambda k=k, f=f: R.update({k: f()}))); ts[-1].start(); time.sleep(.05)
got = []
for _ in range(3):
    j = v.stt.next(1); got.append(j[1]); v.stt.done(j[0], j[1].decode())
[t.join() for t in ts]
assert got == [b"PCM1c", b"PCMLa", b"PCMLb"] and R["live"] == "PCMLa", got
fails(lambda: v.live(b"x" * 32000 * 29), "קטע")

# הקראה: תור נפרד, ומשפט שחוזר לא מיוצר שוב
fails(lambda: v.speak("שלום"), "הקול הטבעי")
v.tts.next(0); n = []
t = threading.Thread(target=lambda: [v.tts.done(j[0], b"mp3:" + j[1]) or n.append(1) for j in [v.tts.next(5)]]); t.start()
assert v.speak(" מה  לענות? ") == "mp3:מה לענות?".encode() == v.speak("מה לענות?") and len(n) == 1; t.join()
fails(lambda: v.speak(""), "ריק"); fails(lambda: v.speak("א" * 700), "ארוך")

# ── הקראה: הפונקציות הטהורות מתוך voice.js ──
src = open(os.path.join(ROOT, "static", "voice.js"), encoding="utf-8").read()
cut = lambda a, b: src[src.index(a):src.index(b, src.index(a))]
js = (cut("function vxSpeakable", "function vxVoices") + cut("function vxChunks", "function vxUtter")
      + cut("const VX_CMD=", "function vxAgo"))
CASES = [
    ("המחיר 3,699.00 ₪", "המחיר 3699 שקלים."), ("עולה ₪3699.90 בלבד", "עולה 3699 שקלים ו-90 אגורות בלבד."),
    ('רק 50 ש"ח?', "רק 50 שקלים?"), ("https://payments.payplus.co.il/7be0?utm_source=GreenOS&x=1", "קישור לתשלום."),
    ("הנה https://greenmobile.co.il/product/x/ תודה", "הנה קישור תודה."),
    ("היי נדב,\nיש nfc\nיש לבן", "היי נדב, יש nfc. יש לבן."),
    ("עדכון בנוגע להזמנה מס' 56379\n\nתודה, גרין מובייל.\n[בדיקת סטטוס הזמנה · תפריט · נציג]",
     "עדכון בנוגע להזמנה מספר 56379. תודה, גרין מובייל."),
    ("מעולה 👍🏼🙏", "מעולה."), ("👍", ""), ("[audio]", ""), ("", ""), ("*חשוב*: מסך 6.7 אינץ'", "חשוב: מסך 6.7 אינץ'."),
    ("0525976656", "0525976656."), ("‫שלום‬", "שלום."), ("יש 5 שחורים", "יש 5 שחורים."),
]
CMDS = [("שלח.", "send"), ("כן, תשלח.", "send"), ("כן.", ""), ("כן, תשלח לי כתובת", ""), ("דלג", "skip"),
        ("אל תשלח", "redo"), ("תוסיף", "add"), ("שוב!", "again"), ("עצור", "stop")]
LONG = "משפט ראשון עם מחיר 6.7 בפנים. " * 30 + "מילה " * 80
js += f"""
const C={json.dumps(CASES)},K={json.dumps(CMDS)},L={json.dumps(LONG)};
for(const [a,b] of C) if(vxSpeakable(a)!==b) throw new Error(JSON.stringify([a,vxSpeakable(a),b]));
for(const [a,b] of K) if(vxCmd(a)!==b) throw new Error(JSON.stringify([a,vxCmd(a),b]));
const c=vxChunks(L), f=x=>x.replace(/\\s+/g,''); if(c.some(x=>x.length>181)||f(c.join(''))!==f(L)) throw new Error('chunks');
if(['יש Samsung Galaxy S26','Здравствуйте','مرحبا','ok thanks','123'].map(vxLang).join()!=='he,ru,ar,en,he') throw new Error('lang');
if(vxSpeakable('מילה '.repeat(2000)).length>1560) throw new Error('long');"""
r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
assert r.returncode == 0, r.stderr[:600]
print("voice: all pass")
