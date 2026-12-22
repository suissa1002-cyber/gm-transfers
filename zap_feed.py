"""שדות הפיד לזאפ (אחריות / נותן אחריות / סוג יבוא / ימי אספקה) — מתוך מה שכתוב בעמוד המוצר שלנו.

כללים של אסי (22/12/2026), לכל משתמש:
• משלוח לזאפ תמיד חינם.
• אספקה תמיד עד 6 ימי עסקים, אלא אם נקבע אחרת נקודתית למוצר. ברירת המחדל יושבת בתוסף Cetu Zap,
  ולכן כותבים מטא רק כשהערך שונה מ-6.
• יבואן רשמי נשלח עם שמו. כל השאר נשלח כ"יבואן מקביל", בלי שם (גם לא Green Mobile).
• אחריות נקבעת לכל מוצר לגופו: קוראים את שורת "אחריות:" של אותו מוצר, ומה שלא כתוב בה נשאר ריק.
"""
from __future__ import annotations

import html
import logging
import re
import time

logger = logging.getLogger("transfers.zapfeed")
DAYS = 6
K_WAR, K_BY, K_DET = "_woocommerce_zap_warranty", "_gm_zap_warrantyby", "_woocommerce_zap_product_description"
K_DAYS, K_SHIP = "_woocommerce_zap_delivery", "_woocommerce_zap_shipment"
OFFICIAL, PARALLEL = "רשמי", "מקביל"
BY_PARALLEL = "יבואן מקביל"
# רק שמות מוכרים: שם שלא זוהה נשאר ריק ("עדיף ריק מתיאור כללי" — זאפ, 05/11/2026)
_BY = [(r"בנדא\s*מגנטיק", "בנדא מגנטיק"), (r"בנדא", "בנדא"), (r"המילטון", "המילטון"), (r"ישפאר|שיפאר", "ישפאר"),
       (r"מודן", "מודן"), (r"גולן אימפורטס", "גולן אימפורטס"), (r"\bDCS\b", "DCS מחשבים"), (r"סאני", "סאני"),
       (r"סל נאו|cell now", "סל נאו"), (r"סיטי[ \-]סל", "סיטי סל"), (r"רונלייט", "רונלייט"), (r"מומדיה", "מומדיה"),
       (r"B-?Connect|BeConnect|בי קונקט", "B-Connect"), (r"green ?mobile|גרין מובייל", "Green Mobile")]


def warranty_line(short: str) -> str:
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", short or "")))
    m = re.search(r"אחריות\s*:\s*(.{0,160}?)(?=\s*(?:תשלומים|שירות ו|משלוח|$))", t)
    return m.group(1).strip() if m else ""


def _months(t: str) -> int:
    m = re.search(r"(\d+)\s*(?:חודש|חוד)", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*(?:שנים|שנות)", t)
    if m:
        return int(m.group(1)) * 12
    for w, n in (("שנתיים", 24), ("שלוש שנ", 36), ("שנה", 12)):
        if w in t:
            return n
    return 0


def parse(line: str, importer: str = "") -> dict:
    """{months, by, kind}. importer = שם הווריאציה ("יבואן רשמי"/"יבואן מקביל") אם המוצר מחולק ליבואנים."""
    kind = PARALLEL if PARALLEL in (importer or "") else OFFICIAL if OFFICIAL in (importer or "") else ""
    seg = line or ""
    if OFFICIAL in seg and PARALLEL in seg:          # שורה אחת לשני היבואנים — רק החלק של התצורה הזו
        if not kind:
            return {"months": 0, "by": "", "kind": ""}
        seg = next((s for s in re.split(r"[,/;|]", seg) if kind in s), "")
    elif kind and ((OFFICIAL in seg and kind == PARALLEL) or (PARALLEL in seg and kind == OFFICIAL)):
        seg = ""                                     # העמוד מתאר רק את היבואן השני
    if re.search(r"ללא אחריות|אין אחריות", seg):
        seg = ""
    kind = kind or (OFFICIAL if re.search(r"רשמי", seg) else PARALLEL if PARALLEL in seg else "")
    by = next((n for rx, n in _BY if re.search(rx, seg, re.I)), "")
    return {"months": _months(seg), "by": by, "kind": kind}


def by_rule(d: dict) -> dict:
    """הכלל של אסי: לא רשמי = "יבואן מקביל" בלי שם. שם של יבואן אחר שכתוב בעמוד בלי "רשמי" (סל נאו וכו') נשאר לבדיקה."""
    if d["kind"] == PARALLEL or (not d["kind"] and d["months"] and d["by"] in ("", "Green Mobile")):
        return {**d, "kind": PARALLEL, "by": BY_PARALLEL}
    return d


def fields(short: str, meta: dict, importer: str = "", name: str = "") -> dict:
    """מה שיישלח לזאפ: הגדרה מפורשת במטא גוברת על מה שנקרא מהעמוד."""
    d = parse(warranty_line(short), importer)
    w, by = str(meta.get(K_WAR) or ""), str(meta.get(K_BY) or "")
    if w or by:                                      # כבר הוגדר למוצר — מציגים את מה שהוגדר, הכלל לא דורס
        e = parse(w, importer)
        d = {k: e[k] or d[k] for k in d}
        d["by"] = by or d["by"]
        d["kind"] = d["kind"] or (PARALLEL if PARALLEL in by else "")
    else:
        d = by_rule(d)
    if d["kind"] == OFFICIAL and not d["by"] and re.search(r"\bpoco\b", name or "", re.I):
        d["by"] = "המילטון"                          # אסי, 22/12/2026: POCO רשמי בלי שם בעמוד = המילטון
    try:
        d["days"] = int(str(meta.get(K_DAYS) or "").strip() or DAYS)
    except ValueError:
        d["days"] = DAYS
    d["line"] = warranty_line(short)
    return d


def clean(f: dict) -> dict:
    """קלט מהחלון → ערכים תקינים. זורק ValueError עם הודעה למשתמש."""
    f = f or {}
    try:
        months, days = int(f.get("months") or 0), int(f.get("days") or DAYS)
    except (TypeError, ValueError):
        raise ValueError("חודשי אחריות וימי אספקה חייבים להיות מספרים") from None
    if not 0 <= months <= 120 or not 1 <= days <= 60:
        raise ValueError("ערך לא סביר באחריות או בימי האספקה")
    kind = f.get("kind") if f.get("kind") in (OFFICIAL, PARALLEL) else ""
    return {"months": months, "days": days, "kind": kind,
            "by": re.sub(r"[<>\"]|\s+", " ", str(f.get("by") or "")).strip()[:60]}


def to_meta(f: dict, details: str = "") -> list:
    """מטא לפיד. "יבואן רשמי" בתוך WARRANTY הוא הנוסח שזאפ מציג כ"יבוא רשמי" (אומת ב-Fold8);
    השם עצמו ב-WARRANTYBY (אומת ב-Pixel 11). details קיים (SIM/eSIM/NFC) לא נדרס."""
    # ⚠️ "יבוא מקביל" בתוך WARRANTY לא נקלט בזאפ (OnePlus 15, דגם 1256028: "יבוא - לא צוין") — לכן ב-DETAILS וב-WARRANTYBY
    imp = "יבואן רשמי" if f["kind"] == OFFICIAL else ""
    war = f"{f['months']} חודשי אחריות" if f["months"] else ""
    if not details and (war or f["kind"]):
        details = " ".join(x for x in ("מכשיר חדש.", f"יבוא {f['kind']}." if f["kind"] else "",
                                       f"{war} {f['by']}".strip() + "." if war else "") if x)
    return [{"key": K_WAR, "value": f"{war} {imp}".strip() if war else ""}, {"key": K_BY, "value": f["by"]},
            {"key": K_DET, "value": details}, {"key": K_SHIP, "value": "0.00"},
            {"key": K_DAYS, "value": "" if f["days"] == DAYS else str(f["days"])}]


# ───────── קטגוריות שמוסתרות מזאפ בהגדרות התוסף ─────────
_hid: dict = {"at": 0.0, "ids": None}


def hidden_cats():
    """set של קטגוריות חסומות, או None אם לא הצלחנו לקרוא (ואז לא טוענים כלום)."""
    if _hid["ids"] is not None and time.time() - _hid["at"] < 600:
        return _hid["ids"]
    try:
        import main
        o = (main._bp_wp_options("woocommerce_zap_options") or {}).get("woocommerce_zap_options") or {}
        raw = o.get("woocommerce_zap_hide_category") if isinstance(o, dict) else None
        if raw is None:
            return None
        ids = {int(x) for x in (raw if isinstance(raw, list) else str(raw).split(",")) if str(x).strip().isdigit()}
        _hid.update(at=time.time(), ids=ids)
        return ids
    except Exception as e:  # noqa: BLE001
        logger.warning("zap hidden categories: %s", type(e).__name__)
        return None


def blocked(cats: list) -> list:
    """שמות הקטגוריות החוסמות. מוצר נכנס לפיד אם לפחות אחת מהקטגוריות שלו פתוחה (POCO: 2019 חסומה, 1948 פתוחה)."""
    h = hidden_cats()
    return [c.get("name") or "" for c in cats] if h and cats and all(c.get("id") in h for c in cats) else []
