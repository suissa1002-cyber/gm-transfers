"""
קול בוואטסאפ — תמלול חינמי. ההקראה עצמה נעשית בטלפון (הקול העברי המובנה), ראו static/voice.js.

28/12/2026, אסי: "חינמי או Claude בחבילה" — אין כאן ספק בתשלום. ל-API של Claude אין קלט קולי, ולכן
התמלול רץ על ה-Mac של אסי (agents/voice_stt, מודל ivrit.ai). השרת הוא רק תור: דפדפן → תור → Mac → תשובה.
התור בזיכרון: השרת רץ כתהליך אחד, ואם הוא עולה מחדש באמצע — מקליטים שוב.
"""
from __future__ import annotations

import threading
import time
import uuid

MAX_AUDIO = 16 * 1024 * 1024
ALIVE = 60            # ה-Mac שואל כל ~25 שניות; בתמלול ארוך הוא לא שואל, ולכן יש מרווח


class VoiceError(RuntimeError):
    pass


_C = threading.Condition()
_Q: list = []         # [id]
_J: dict = {}         # id → {"data", "text", "error", "done", "taken"}
_S = {"seen": 0.0, "warm": False}


def online() -> bool:
    with _C:
        busy = any(j["taken"] and not j["done"] for j in _J.values())
        return time.time() - _S["seen"] < (180 if busy else ALIVE)


def warm():
    """מתחילים לדבר בעוד רגע → שהמודל יעלה לזיכרון כבר עכשיו."""
    with _C:
        _S["warm"] = True
        _C.notify_all()


def transcribe(data: bytes, max_wait: float = 60) -> str:
    if not data or len(data) > MAX_AUDIO:
        raise VoiceError("הקלטה ריקה או גדולה מדי")
    if not online():
        raise VoiceError("התמלול לא זמין: ה-Mac כבוי או לא מחובר לרשת")
    jid = uuid.uuid4().hex
    j = {"data": data, "text": "", "error": "", "done": False, "taken": False}
    with _C:
        _J[jid] = j
        _Q.append(jid)
        _C.notify_all()
        ok = _C.wait_for(lambda: j["done"], max_wait)
        _J.pop(jid, None)
        if jid in _Q:
            _Q.remove(jid)
    if not ok:
        raise VoiceError("התמלול לוקח יותר מדי זמן — נסה שוב")
    if j["error"]:
        raise VoiceError(j["error"])
    return j["text"]


# ── צד ה-Mac ──
def agent_next(wait: float = 25):
    """(id, bytes) · ("warm", b"") · None אם אין עבודה."""
    with _C:
        _S["seen"] = time.time()
        _C.wait_for(lambda: _Q or _S["warm"], wait)
        _S["seen"] = time.time()
        if _Q:
            _S["warm"] = False
            jid = _Q.pop(0)
            _J[jid]["taken"] = True
            return jid, _J[jid]["data"]
        if _S["warm"]:
            _S["warm"] = False
            return "warm", b""
        return None


def agent_done(jid: str, text: str = "", error: str = ""):
    with _C:
        _S["seen"] = time.time()
        j = _J.get(jid)
        if j:
            j.update(text=(text or "").strip(), error=error or "", done=True, data=b"")
            _C.notify_all()
