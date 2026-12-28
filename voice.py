"""
קול בוואטסאפ — חינמי, רץ על מחשבים שלנו (agents/voice_stt, אפשר כמה במקביל): תמלול (מודל ivrit.ai) והקראה (BlueV3, קול Daniel).

28/12/2026, אסי: "חינמי או Claude בחבילה" — אין כאן ספק בתשלום, וטקסט של לקוחות לא יוצא לאף חברה.
השרת הוא רק תור: דפדפן → תור → Mac → תשובה. לכן זה עובד מכל טלפון ומחשב שמחובר לגרינוס.
התור בזיכרון: השרת רץ כתהליך אחד, ואם הוא עולה מחדש באמצע — מנסים שוב.
"""
from __future__ import annotations

import hashlib
import hmac
import threading
import time
import uuid
from collections import OrderedDict

MAX_AUDIO = 16 * 1024 * 1024
MAX_SPEAK = 600       # הדפדפן שולח משפט-משפט
ALIVE = 60            # ה-Mac שואל כל ~25 שניות; באמצע עבודה הוא לא שואל, ולכן יש מרווח


# מפתח המחשבים שמריצים את הקול (agents/voice_stt) — פותח רק את התור הזה. כאן רק ה-hash.
AGENT_KEY_SHA256 = "44ff38f54d65c56f7d15b82664e1aaace11c6862a86ce741171b1fa60cadcfec"


def agent_ok(key: str) -> bool:
    return hmac.compare_digest(hashlib.sha256((key or "").encode()).hexdigest(), AGENT_KEY_SHA256)


class VoiceError(RuntimeError):
    pass


class Queue:
    """תור עבודה אחד מול תהליך אחד ב-Mac."""

    def __init__(self, off: str):
        self.off, self.c = off, threading.Condition()
        self.q: list = []
        self.j: dict = {}
        self.seen, self.want_warm = 0.0, False

    def online(self) -> bool:
        with self.c:
            busy = any(j["taken"] and not j["done"] for j in self.j.values())
            return time.time() - self.seen < (180 if busy else ALIVE)

    def warm(self):
        """עוד רגע יצטרכו → שהמודל יעלה לזיכרון כבר עכשיו."""
        with self.c:
            self.want_warm = True
            self.c.notify_all()

    def run(self, data: bytes, max_wait: float, low: bool = False):
        if not self.online():
            raise VoiceError(self.off)
        jid = uuid.uuid4().hex
        j = {"data": data, "out": None, "error": "", "done": False, "taken": False, "low": low}
        with self.c:
            self.j[jid] = j
            # טקסט ביניים (low) לא מעכב אף פעם תמלול סופי שמישהו מחכה לו
            i = next((i for i, k in enumerate(self.q) if self.j[k]["low"]), len(self.q))
            self.q.insert(len(self.q) if low else i, jid)
            self.c.notify_all()
            ok = self.c.wait_for(lambda: j["done"], max_wait)
            self.j.pop(jid, None)
            if jid in self.q:
                self.q.remove(jid)
        if not ok:
            raise VoiceError("זה לוקח יותר מדי זמן — נסה שוב")
        if j["error"]:
            raise VoiceError(j["error"])
        return j["out"]

    # ── צד ה-Mac ──
    def next(self, wait: float = 25):
        """(id, bytes) · ("warm", b"") · None אם אין עבודה."""
        with self.c:
            self.seen = time.time()
            self.c.wait_for(lambda: self.q or self.want_warm, wait)
            self.seen = time.time()
            if self.q:
                self.want_warm = False
                jid = self.q.pop(0)
                self.j[jid]["taken"] = True
                return jid, self.j[jid]["data"]
            if self.want_warm:
                self.want_warm = False
                return "warm", b""
            return None

    def done(self, jid: str, out=None, error: str = ""):
        with self.c:
            self.seen = time.time()
            j = self.j.get(jid)
            if j:
                j.update(out=out, error=error or "", done=True, data=b"")
                self.c.notify_all()


stt = Queue("התמלול לא זמין: מחשב התמלול לא מחובר כרגע")
tts = Queue("הקול הטבעי לא זמין כרגע")
QUEUES = {"stt": stt, "tts": tts}


def live(pcm: bytes) -> str:
    """טקסט ביניים בזמן שעוד מדברים. לא הספיק → הדפדפן פשוט ישלח קטע חדש יותר."""
    if not pcm or len(pcm) > 32000 * 28:
        raise VoiceError("קטע לא תקין")
    return (stt.run(b"PCML" + pcm, 6, low=True) or "").strip()


def transcribe(data: bytes, max_wait: float = 60) -> str:
    if not data or len(data) > MAX_AUDIO:
        raise VoiceError("הקלטה ריקה או גדולה מדי")
    return (stt.run(data, max_wait) or "").strip()


_CACHE: "OrderedDict[str, bytes]" = OrderedDict()      # "מה לענות?", "נשלח." וכו' חוזרים כל הזמן
_CACHE_BYTES = 16 * 1024 * 1024
_CL = threading.Lock()


def speak(text: str, max_wait: float = 40) -> bytes:
    """mp3 של משפט אחד. הטקסט כבר נוקה לדיבור בדפדפן (vxSpeakable)."""
    t = " ".join((text or "").split())
    if not t or len(t) > MAX_SPEAK:
        raise VoiceError("טקסט ריק או ארוך מדי")
    with _CL:
        if t in _CACHE:
            _CACHE.move_to_end(t)
            return _CACHE[t]
    data = tts.run(t.encode("utf-8"), max_wait)
    if not data:
        raise VoiceError("ההקראה נכשלה")
    with _CL:
        _CACHE[t] = data
        while sum(map(len, _CACHE.values())) > _CACHE_BYTES:
            _CACHE.popitem(last=False)
    return data
