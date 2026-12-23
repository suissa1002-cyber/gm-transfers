"""מוצר שמופיע בזאפ בלי שיוך לדגם — האם הדגם בכלל קיים שם, ואיפה היינו במחיר.

למה זה קיים (אסי, 23/12/2026): המסך כתב "זאפ לא מצא דגם" גם על Xbox Series X Digital, שיש לו
דף השוואה עם 8 חנויות. הפאנל של זאפ אומר רק "אין שיוך"; כאן נבדק החיפוש הציבורי של זאפ.
קריאה בלבד — לא משנה כותרות ולא יוצר צללים.

⚠️ "none" = החיפוש האוטומטי לא מצא התאמה בטוחה, לא הוכחה שהדגם חסר."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime

import db

logger = logging.getLogger("transfers.zaplink")
K_LINK = "zap_hub:links"      # {pid: {key, at, state, modelid, title, n, rank, sellers, low}}
TTL_H = 20
WAIT_DAYS = 3                 # כותרת מדויקת נשלחה ועדיין אין שיוך → לפנות לזאפ
_LOCK = threading.Lock()
_BIDI = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_NOISE = re.compile(r"\b(?:microsoft|sony|edition|gen(?:eration)?|global|all-in-one)\b", re.I)


def needs(r: dict) -> bool:
    return bool(r.get("on_zap") and r.get("zap_state") == "nomodel" and not r.get("zap_hidden"))


def query(r: dict) -> str:
    """מה מחפשים: הכותרת שכבר נשלחת לזאפ; ואם אין — מותג+דגם מהשם, עם הנפח כשהוא יחיד."""
    import zap_shadow
    if (r.get("zap_title") or "").strip():
        t = _BIDI.sub("", r["zap_title"])
        return re.sub(r"\s+", " ", re.sub(r"[\u0590-\u05FF]+", " ", t)).strip()
    name = _BIDI.sub("", r.get("name") or "")
    q = zap_shadow.core_name(name)
    gen = re.search(r"\b(\d(?:st|nd|rd|th))\s+Gen", name, re.I)      # "Watch SE (2nd Generation)" ≠ דור 3
    if gen and gen.group(1).lower() not in q.lower():
        q += " " + gen.group(1)
    caps = [c for c in (r.get("caps") or []) if c]
    dec = re.search(r"\b\d\.\d\s*TB\b", name, re.I)                 # "1.5TB" — name_caps מכיר רק מספר שלם
    cap = dec.group(0) if dec else zap_shadow.name_caps(name)
    if not cap and len(caps) == 1:
        gb = int(re.sub(r"\D", "", caps[0]) or 0)
        cap = f"{gb // 1024}TB" if gb >= 1024 and gb % 1024 == 0 else (f"{gb}GB" if gb else "")
    return re.sub(r"\s+", " ", f"{q} {cap}").strip()


def rank_of(price, offers: list) -> dict:
    """המקום שהיינו מקבלים — לפי ההצעה הזולה של כל חנות, לא לפי מספר השורות בדף.
    ⚠️ offers מ-fetch_model בלבד: שורות ה-HTML כוללות "מכירה באילת בלבד" (בלי מע"מ), והן
    הראו את Xiaomi 18 Pro Max יקר ב-925 ₪ מהזול כשהפער האמיתי 101 ₪ (23/12)."""
    best = {}
    for o in offers or []:
        p, s = float(o.get("price") or 0), o.get("seller") or ""
        if p and (s not in best or p < best[s]):
            best[s] = p
    if not best or not price:
        return {}
    return {"sellers": len(best), "low": min(best.values()),
            "rank": 1 + sum(1 for p in best.values() if p < float(price))}


def check(r: dict) -> dict:
    import zap_scan
    import zap_shadow
    q = query(r)
    d = {"key": f"{q}|{r.get('price')}", "at": datetime.now().isoformat(timespec="seconds"), "q": q}
    m = zap_shadow.models(q)
    if not m.get("ok"):
        return {**d, "state": "error"}
    fit = [x for x in m.get("models") or [] if x.get("fit")]
    if not fit and re.search(r"\b\d{2}\s*mm\b", q):      # זאפ לא תמיד כותב קוטר ("Watch Ultra2 SM-L715 LTE")
        m = zap_shadow.models(re.sub(r"\b\d{2}\s*mm\b", " ", q))
        fit = [x for x in m.get("models") or [] if x.get("fit") and not re.search(r"\d\s*mm\b", x["title"], re.I)]
    # מהדורה מיוחדת היא מוצר אחר (GT 6 Pro HONMA ≠ GT 6 Pro ברצועת סיליקון)
    ed = re.search(r"מהדורת\s+([A-Za-z]{3,})", r.get("name") or "")
    if ed:
        fit = [x for x in fit if ed.group(1).lower() in x["title"].lower()]
    exact = [x for x in fit if _same(r.get("zap_title"), x["title"])]
    fit = exact[:1] or fit
    if not fit:
        return {**d, "state": "none"}
    d.update(state="exists", modelid=fit[0]["modelid"], title=fit[0]["title"], n=len(fit))
    # כמה דגמים (נפחים/גדלים) — המחיר שלנו הוא של הזול שבהם, והשוואה לדגם אחר תטעה
    if len(fit) == 1:
        page = zap_scan.fetch_model(fit[0]["modelid"])
        d.update(rank_of(r.get("price"), (page or {}).get("offers")))
    return d


def load() -> dict:
    try:
        return json.loads(db.sales_state_get(K_LINK) or "{}") or {}
    except Exception:  # noqa: BLE001
        return {}


def refresh(rows: list, pause: float = 1.0) -> int:
    """בודק את מי שעוד לא נבדק / השתנה / התיישן. נשמר תוך כדי, כדי שעצירה באמצע לא תאפס."""
    if not _LOCK.acquire(blocking=False):
        return 0
    try:
        cur, now, n = load(), datetime.now(), 0
        todo = [r for r in rows if needs(r)]
        keep = {str(r["id"]) for r in todo}
        cur = {k: v for k, v in cur.items() if k in keep}
        for r in sorted(todo, key=lambda r: -(r.get("clicks") or 0)):
            old = cur.get(str(r["id"])) or {}
            if old.get("state") in ("exists", "none") and old.get("key") == f"{query(r)}|{r.get('price')}" \
                    and (now - datetime.fromisoformat(old["at"])).total_seconds() < TTL_H * 3600:
                continue
            try:
                new = check(r)
            except Exception as e:  # noqa: BLE001
                logger.warning("zap link %s: %s", r.get("id"), e)
                new = {"state": "error"}
            if new["state"] == "error":      # זאפ לא ענה — לא דורסים תשובה קודמת
                continue
            cur[str(r["id"])] = new
            n += 1
            db.sales_state_set(K_LINK, json.dumps(cur, ensure_ascii=False))
            time.sleep(pause)
        db.sales_state_set(K_LINK, json.dumps(cur, ensure_ascii=False))
        return n
    finally:
        _LOCK.release()


def _same(a: str, b: str) -> bool:
    f = lambda s: re.sub(r"[^a-z0-9\u0590-\u05FF+]+", "", _BIDI.sub("", s or "").lower())  # noqa: E731
    return bool(a) and f(a) == f(b)


def attach(rows: list, links: dict, acts: dict | None = None):
    """מוסיף r["link"] ומתקן את הסיבה המוצגת. acts = יומן הפעולות (מתי נשלחה הכותרת)."""
    for r in rows:
        ln = links.get(str(r.get("id")))
        if not ln or not needs(r):
            continue
        ln = {k: v for k, v in ln.items() if k not in ("key", "q")}
        if ln["state"] == "exists":
            ln["sent"] = _same(r.get("zap_title"), ln.get("title"))
            a = (acts or {}).get(str(r["id"])) or {}
            if ln["sent"] and a.get("kind") in ("title", "shadow") and a.get("at"):
                ln["sent_at"] = a["at"]
                try:
                    ln["late"] = (datetime.now() - datetime.fromisoformat(a["at"])).days >= WAIT_DAYS
                except ValueError:
                    pass
        r["link"] = ln
        if r.get("verdict") not in ("title", "shadow"):
            continue
        if ln["state"] == "none":
            r["why"] = "לא מצאנו דגם מתאים בחיפוש של זאפ"
        elif r["verdict"] == "shadow":
            r["why"] = "הדגמים קיימים בזאפ — צריך מוצר צל לכל נפח"
        elif not ln.get("sent"):
            r["why"] = "הדגם קיים בזאפ, לא שויכנו — לשלוח את הכותרת המדויקת"
        elif ln.get("late"):
            r["why"] = "הכותרת המדויקת נשלחה ועדיין אין שיוך — לפנות לזאפ"
        else:
            r["why"] = "הכותרת המדויקת נשלחה — ממתין לזאפ"
