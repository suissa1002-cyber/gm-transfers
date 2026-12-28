# -*- coding: utf-8 -*-
"""בדיקות קול — בלי רשת: python3 tests/test_voice.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import voice as v

os.environ["SONIOX_API_KEY"] = "test-key"

CASES = [
    ("המחיר 3,699.00 ₪", "המחיר 3699 שקלים."),
    ("עולה ₪3699.90 בלבד", "עולה 3699 שקלים ו-90 אגורות בלבד."),
    ('רק 50 ש"ח?', "רק 50 שקלים?"),
    ("https://payments.payplus.co.il/7be0?utm_source=GreenOS&x=1", "קישור לתשלום."),
    ("הנה https://greenmobile.co.il/product/x/ תודה", "הנה קישור תודה."),
    ("היי נדב,\nיש nfc\nיש לבן", "היי נדב, יש nfc. יש לבן."),
    ("עדכון בנוגע להזמנה מס' 56379\n\nתודה, גרין מובייל.\n[בדיקת סטטוס הזמנה · תפריט · נציג]",
     "עדכון בנוגע להזמנה מספר 56379. תודה, גרין מובייל."),
    ("מעולה 👍🏼🙏", "מעולה."), ("👍", ""), ("[audio]", ""), ("", ""),
    ("*חשוב*: מסך 6.7 אינץ'", "חשוב: מסך 6.7 אינץ'."),
    ("0525976656", "0525976656."), ("‫שלום‬", "שלום."),
]
for src, want in CASES:
    got = v.speakable(src)
    assert got == want, (src, got, want)
assert len(v.speakable("מילה " * 2000)) < v.MAX_SPEAK + 60
assert [v.lang_of(x) for x in ("יש Samsung Galaxy S26 Ultra", "Здравствуйте", "مرحبا", "ok thanks", "123")] == \
    ["he", "ru", "ar", "en", "he"]


class R:
    def __init__(s, js=None, code=200, content=b""):
        s._j, s.status_code, s.content = js or {}, code, content

    def json(s):
        return s._j


calls = []


def fake(plan):
    calls.clear()

    def req(method, url, **k):
        assert k["headers"]["Authorization"] == "Bearer test-key" and k["timeout"]
        p = url.replace(v.API, "")
        calls.append((method, p, k))
        r = plan[(method, p)]
        r = r.pop(0) if isinstance(r, list) else r
        if isinstance(r, Exception):
            raise r
        return r
    v.requests.request = req


v.time.sleep = lambda s: None
base = {("POST", "/v1/files"): R({"id": "F"}, 201), ("POST", "/v1/transcriptions"): R({"id": "T"}, 201),
        ("GET", "/v1/transcriptions/T"): [R({"status": "queued"}), R({"status": "completed"})],
        ("GET", "/v1/transcriptions/T/transcript"): R({"text": " יש לכם במלאי? "}),
        ("DELETE", "/v1/transcriptions/T"): R(), ("DELETE", "/v1/files/F"): R()}
dels = lambda: [p for m, p, _ in calls if m == "DELETE"]
fake(base)
assert v.transcribe(b"x", "audio/ogg; codecs=opus") == "יש לכם במלאי?"
assert dels() == ["/v1/transcriptions/T", "/v1/files/F"] and calls[0][2]["files"]["file"][0] == "voice.ogg"


def fails(fn, part):
    try:
        fn()
    except v.VoiceError as e:
        assert part in str(e) and "test-key" not in str(e), str(e)
        return
    raise AssertionError("expected VoiceError: " + part)


# ההקלטה נמחקת אצל הספק גם כשהתמלול נכשל או נתקע
fake({**base, ("GET", "/v1/transcriptions/T"): R({"status": "error", "error_type": "bad_audio"})})
fails(lambda: v.transcribe(b"x"), "bad_audio"); assert len(dels()) == 2
fake({**base, ("GET", "/v1/transcriptions/T"): R({"status": "processing"})})
fails(lambda: v.transcribe(b"x", max_wait=0), "יותר מדי זמן"); assert len(dels()) == 2
fake({**base, ("POST", "/v1/transcriptions"): R({"error_type": "x"}, 402)})
fails(lambda: v.transcribe(b"x"), "היתרה"); assert dels() == ["/v1/files/F"]
fails(lambda: v.transcribe(b""), "ריקה")

fake({("POST", "/tts"): R(content=b"mp3")})
assert v.speak("שלום 👋", "Maya", 9) == b"mp3" == v.speak("שלום", "Maya", 1.3) and len(calls) == 1   # מטמון
assert calls[0][2]["json"]["speed"] == 1.3 and calls[0][2]["json"]["language"] == "he"
assert v.speak("👍") == b"" and len(calls) == 1
fake({("POST", "/tts"): v.requests.ConnectionError("secret url")})
fails(lambda: v.speak("אחר"), "לא זמין")

fake({("POST", "/v1/auth/temporary-api-key"): R({"api_key": "tmp"}, 201)})
s = v.live_session()
assert s["key"] == "tmp" and "test-key" not in str(s) and calls[0][2]["json"]["single_use"] is True
print("voice: all pass")
