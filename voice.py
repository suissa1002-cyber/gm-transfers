"""
קול בוואטסאפ: הקראת הודעות, הכתבה בעברית ותמלול הודעות קוליות של לקוחות.

ספק: Soniox (תמלול והקראה באותו מפתח). נבחר 28/12/2026 לפי מדד העברית הבלתי תלוי
leaderboard.ivrit.ai, בסט הקלטות הוואטסאפ: Soniox v6 8.3% שגיאות מול 12.8% ב-ElevenLabs Scribe v3.
ל-API של Claude אין קלט או פלט קולי.

⛔ המפתח (SONIOX_API_KEY) נשאר בשרת. להכתבה חיה הדפדפן מקבל מפתח זמני, חד-פעמי ומוגבל בזמן.
פרטיות: בתמלול חי הספק לא שומר כלום. בתמלול קובץ הוא שומר עד שמוחקים, לכן transcribe() מוחק תמיד.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict

import requests

logger = logging.getLogger("transfers.voice")

API = "https://api.soniox.com"
WS_URL = "wss://stt-rt.soniox.com/transcribe-websocket"
STT_LIVE, STT_FILE, TTS_MODEL = "stt-rt-v6", "stt-async-v6", "tts-rt-v2"
DEFAULT_VOICE = "Maya"
MAX_SPEAK = 1500          # תווים להקראה אחת
MAX_LIVE_SEC = 180        # אורך הכתבה מרבי במפתח זמני אחד
MAX_AUDIO = 16 * 1024 * 1024

# מותגים ומונחים שחייבים להיכתב באנגלית (כלל החנות) או שנוטים להישמע לא נכון
TERMS = ["Green Mobile", "Samsung", "Galaxy", "Galaxy S26 Ultra", "Apple", "iPhone", "iPhone 18 Pro Max", "iPad",
         "MacBook", "AirPods", "Apple Watch", "Xiaomi", "Redmi", "POCO", "Google Pixel", "OPPO", "OnePlus", "Honor",
         "Huawei", "Nothing", "Motorola", "Infinix", "Garmin", "JBL", "Bose", "Sony", "PlayStation", "DualSense",
         "Xbox", "Nintendo Switch", "Marshall", "Anker", "eufy", "Soundcore", "Dyson", "Meta Quest", "SanDisk",
         "eSIM", "NFC", "USB-C", "Bluetooth", "WhatsApp", "Green Care", "טרייד-אין", "יבואן רשמי", "יבואן מקביל",
         "איסוף עצמי", "קישור תשלום", "סיטי", "סטאר", "עד הלום", "אשדוד"]


class VoiceError(RuntimeError):
    pass


def _key() -> str:
    return os.getenv("SONIOX_API_KEY", "").strip()


def ready() -> bool:
    return bool(_key())


def _call(method: str, path: str, timeout: int = 30, **kw):
    try:
        r = requests.request(method, API + path, timeout=timeout,
                             headers={"Authorization": f"Bearer {_key()}"}, **kw)
    except requests.RequestException as e:
        raise VoiceError(f"שירות הקול לא זמין ({type(e).__name__})") from None
    if r.status_code >= 400:
        try:
            d = r.json()
        except ValueError:
            d = {}
        kind = d.get("error_type") or r.status_code
        logger.warning("voice %s %s → %s %s", method, path.split("?")[0], r.status_code,
                       str(d.get("error_message") or "")[:200])
        if r.status_code == 401:
            raise VoiceError("מפתח שירות הקול שגוי")
        if r.status_code == 402:
            raise VoiceError("נגמרה היתרה בשירות הקול")
        raise VoiceError(f"שגיאה בשירות הקול ({kind})")
    return r


# ── טקסט → משהו שנשמע טבעי בקול ──
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2190-\u21FF\u2300-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u20E3]+")
_BIDI = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?"


def _shekels(m) -> str:
    whole, cents = m.group(1).replace(",", ""), (m.group(2) or "").ljust(2, "0")
    return f"{whole} שקלים" + (f" ו-{int(cents)} אגורות" if cents.strip("0") else "")


def speakable(text: str) -> str:
    t = _BIDI.sub("", text or "")
    t = _URL.sub(lambda m: " קישור לתשלום " if "payplus" in m.group(0).lower() else " קישור ", t)
    t = re.sub(r"\n?\[[^\[\]\n]*·[^\[\]\n]*\]\s*$", "", t)      # שורת הכפתורים בסוף תבנית
    t = re.sub(r"\[(?:image|video|audio|document|file|sticker)[^\]]*\]", " ", t)
    t = _EMOJI.sub(" ", t)
    t = re.sub(r"[*_~`]+", "", t)
    t = re.sub(r"(?:₪|ש\"ח|ש״ח)\s*" + _NUM, _shekels, t)
    t = re.sub(_NUM + r"\s*(?:₪|ש\"ח|ש״ח|שח\b)", _shekels, t)
    t = re.sub(r"\bמס['׳]\s*(?=#?\d)", "מספר ", t)
    t = re.sub(r"#(?=\d)", "", t)
    lines = [re.sub(r"\s+", " ", x).strip() for x in t.split("\n")]
    out = ""
    for x in filter(None, lines):
        out += x + (" " if x[-1] in ".,!?:;…" else ". ")
    out = out.strip()
    if len(out) > MAX_SPEAK:
        out = out[:MAX_SPEAK].rsplit(" ", 1)[0] + "… ההודעה ארוכה, ההמשך על המסך."
    return out if re.search(r"\w", out) else ""


def lang_of(text: str) -> str:
    n = {"he": len(re.findall(r"[\u05d0-\u05ea]", text)), "ar": len(re.findall(r"[\u0621-\u064a]", text)),
         "ru": len(re.findall(r"[\u0400-\u04ff]", text)), "en": len(re.findall(r"[A-Za-z]", text))}
    if n["he"]:                      # שם מוצר ארוך באנגלית בתוך משפט עברי = עדיין עברית
        return "he"
    best = max(n, key=n.get)
    return best if n[best] else "he"


# ── הקראה ──
_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_CACHE_BYTES = 24 * 1024 * 1024
_LOCK = threading.Lock()


def speak(text: str, voice: str = "", speed: float = 1.0) -> bytes:
    """mp3. b"" אם אין מה להקריא (למשל הודעה של אימוג'י בלבד)."""
    t = speakable(text)
    if not t:
        return b""
    voice = voice if re.fullmatch(r"[\w-]{1,50}", voice or "") else DEFAULT_VOICE
    speed = round(min(1.3, max(0.7, float(speed or 1))), 2)
    k = hashlib.sha256(f"{voice}|{speed}|{t}".encode()).hexdigest()
    with _LOCK:
        if k in _CACHE:
            _CACHE.move_to_end(k)
            return _CACHE[k]
    data = _call("POST", "/tts", timeout=60, json={
        "model": TTS_MODEL, "language": lang_of(t), "voice": voice, "audio_format": "mp3",
        "sample_rate": 24000, "bitrate": 64000, "text": t, "speed": speed}).content
    if not data:
        raise VoiceError("שירות הקול החזיר הקלטה ריקה")
    with _LOCK:
        _CACHE[k] = data
        while sum(map(len, _CACHE.values())) > _CACHE_BYTES:
            _CACHE.popitem(last=False)
    return data


_VOICES = {"ts": 0.0, "list": []}


def voices() -> list:
    if _VOICES["list"] and time.time() - _VOICES["ts"] < 86400:
        return _VOICES["list"]
    models = _call("GET", "/v1/tts-models").json().get("models") or []
    m = next((x for x in models if x.get("id") == TTS_MODEL), models[0] if models else {})
    _VOICES.update(ts=time.time(), list=[{"id": v["id"], "gender": v.get("gender") or ""}
                                         for v in m.get("voices") or [] if v.get("id")])
    return _VOICES["list"]


# ── הכתבה חיה: הדפדפן מתחבר ישירות לספק עם מפתח זמני ──
def live_session() -> dict:
    d = _call("POST", "/v1/auth/temporary-api-key", timeout=15, json={
        "usage_type": "transcribe_websocket", "expires_in_seconds": 60, "single_use": True,
        "max_session_duration_seconds": MAX_LIVE_SEC}).json()
    return {"key": d["api_key"], "url": WS_URL, "max_sec": MAX_LIVE_SEC, "config": {
        "model": STT_LIVE, "audio_format": "pcm_s16le", "sample_rate": 16000, "num_channels": 1,
        "language_hints": ["he", "en"], "enable_endpoint_detection": True, "context": _context()}}


def _context() -> dict:
    return {"general": [{"key": "domain", "value": "שירות לקוחות של חנות סלולר ואלקטרוניקה בישראל"},
                        {"key": "organization", "value": "Green Mobile"}], "terms": TERMS}


# ── תמלול הודעה קולית של לקוח ──
def transcribe(data: bytes, mime: str = "", max_wait: float = 60) -> str:
    if not data or len(data) > MAX_AUDIO:
        raise VoiceError("הקלטה ריקה או גדולה מדי")
    ext = next((e for k, e in (("ogg", "ogg"), ("mpeg", "mp3"), ("mp4", "m4a"), ("aac", "aac"), ("amr", "amr"),
                               ("webm", "webm"), ("wav", "wav")) if k in (mime or "")), "ogg")
    fid = tid = None
    try:
        fid = _call("POST", "/v1/files", timeout=60, files={"file": (f"voice.{ext}", data)}).json()["id"]
        tid = _call("POST", "/v1/transcriptions", json={
            "model": STT_FILE, "file_id": fid, "language_hints": ["he", "en", "ru", "ar"],
            "context": _context()}).json()["id"]
        end = time.time() + max_wait
        while True:
            s = _call("GET", f"/v1/transcriptions/{tid}").json()
            if s.get("status") == "completed":
                return (_call("GET", f"/v1/transcriptions/{tid}/transcript").json().get("text") or "").strip()
            if s.get("status") == "error":
                raise VoiceError("התמלול נכשל" + (f" ({s['error_type']})" if s.get("error_type") else ""))
            if time.time() > end:
                raise VoiceError("התמלול לוקח יותר מדי זמן — נסה שוב")
            time.sleep(0.7)
    finally:
        for p in ([f"/v1/transcriptions/{tid}"] if tid else []) + ([f"/v1/files/{fid}"] if fid else []):
            try:
                _call("DELETE", p, timeout=15)
            except VoiceError:
                logger.warning("voice: לא נמחק אצל הספק: %s", p)
