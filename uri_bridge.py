#!/usr/bin/env python3
"""
uri_bridge — הגשר של אורי: GreenOS ←→ Claude Code על המק של אסי.

הרעיון: הטאב 💬 ב-GreenOS שולח בקשות לאורי (טיוטות/מלאי/מחירים) לתור
ב-gm-transfers; הסקריפט הזה רץ על המק (launchd, KeepAlive), מושך בקשות,
מריץ `claude -p` מקומית — **חיוב חבילת ה-Max, אפס טוקני API** — ומחזיר
את התשובה לחלון הצ'אט.

ל-claude יש גישה מלאה ל-workspace (כללי אורי, קליינטים של רון/ConnectOp,
מלאי חי) — אבל ההנחיה היא קריאה בלבד: לעולם לא לשלוח הודעות בעצמו.

התקנה: ~/Library/LaunchAgents/com.greenmobile.uri-bridge.plist (KeepAlive).
לוגים: ~/Library/Logs/uri-bridge.log
"""
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent   # gm-transfers repo root (vendored layout)
sys.path.insert(0, str(ROOT / "shared"))

# .env של ה-workspace (אם קיים — על Render אין קובץ, המשתנים מגיעים מסביבת השירות)
_envf = ROOT / ".env"
if _envf.exists():
    for line in _envf.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())

BASE = os.environ.get("URI_BRIDGE_BASE", "https://gm-transfers.onrender.com")
KEY = os.environ.get("URI_BRIDGE_KEY", "")
CLAUDE = os.environ.get("URI_BRIDGE_CLAUDE", "/usr/local/bin/claude")
# בלי --model = ברירת המחדל של Claude Code (המודל החזק של חבילת ה-Max).
# sonnet היה מהיר אבל איכות נמוכה משמעותית מהסשנים הרגילים של אורי.
MODEL = os.environ.get("URI_BRIDGE_MODEL", "")
POLL_SEC = 4
JOB_TIMEOUT = 420  # המודל החזק + בדיקות מלאי/אתר לוקחים יותר מ-sonnet

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("uri_bridge")

import requests  # noqa: E402
import ella_kb  # noqa: E402

H = {"X-Bridge-Key": KEY}


def fetch_thread_text(phone: str, limit: int = 25) -> str:
    """הקשר השיחה מ-ConnectOp (מקומית — הקליינט וה-token זמינים במק)."""
    try:
        from chatrace_dashboard_client import ChatRaceDashboardClient
        d = ChatRaceDashboardClient.from_env()
        msgs = list(reversed(d.get_conversation(phone, limit=limit)))
        lines = []
        for m in msgs:
            t = (m.get("text") or "").strip()
            if not t:
                continue
            who = "לקוח" if m.get("direction") == "in" else "גרין מובייל"
            lines.append(f"{who}: {t}")
        return "\n".join(lines[-limit:])
    except Exception as e:  # noqa: BLE001
        log.warning("thread fetch failed: %s", e)
        return "(לא הצלחתי למשוך את השיחה — ענה לפי השאלה בלבד)"


def fetch_thread_native(phone: str, limit: int = 8) -> str:
    """הקשר מהחנות הנייטיב (GreenOS) — כולל את הודעות הבוט/אורי עצמן, להמשכיות.
    נופל חזרה לקונקטופ אם לא זמין."""
    try:
        r = requests.get(f"{BASE}/api/uri-bridge/thread/{phone}?limit={limit}",
                         headers=H, timeout=15)
        if r.ok and (r.json().get("thread") or "").strip():
            return r.json()["thread"]
    except Exception as e:  # noqa: BLE001
        log.warning("native thread fetch failed: %s", e)
    return fetch_thread_text(phone, limit=limit)


def fetch_context(phone: str) -> str:
    """הקשר מ-GreenOS: הערות (הזיכרון המצטבר על הלקוח) + הזמנות אתר — מוזרק
    ל-prompt כדי לחסוך לאורי סבבי בדיקות (זה מה שלקח הכי הרבה זמן)."""
    try:
        r = requests.get(f"{BASE}/api/uri-bridge/context/{phone}", headers=H, timeout=20)
        if not r.ok:
            return ""
        d = r.json()
        parts = []
        if d.get("notes"):
            parts.append("### מה שכבר למדנו על הלקוח (הערות GreenOS):\n" + "\n".join(
                f"- [{n.get('author','')}] {n.get('text','')}" for n in d["notes"][:8]))
        if d.get("orders"):
            parts.append("### הזמנות אתר של הטלפון הזה:\n" + "\n".join(
                f"- #{o['id']} | {o['status']} | {o['currency']}{o['total']} | {o['date']} | " +
                ", ".join(o.get("items", [])[:3]) for o in d["orders"][:5]))
        return "\n\n".join(parts)
    except Exception as e:  # noqa: BLE001
        log.warning("context fetch failed: %s", e)
        return ""


_PB_CACHE = {"at": 0.0, "rows": []}


def fetch_playbook() -> list:
    """פלייבוק שירותי חי — לקחים שאסי/העבודה צוברים (דביט 3000₪, eSIM וכו').
    מוזרק לשני המסלולים (בוט + פאנל). מטמון 5 דק' — לא מוסיף קריאה לכל הודעה."""
    import time as _t
    if _t.time() - _PB_CACHE["at"] < 300:
        return _PB_CACHE["rows"]
    try:
        r = requests.get(f"{BASE}/api/uri-bridge/playbook", headers=H, timeout=15)
        if r.ok:
            j = r.json()
            _PB_CACHE["rows"] = j.get("rows") or [   # שרת ישן מחזיר רק טקסט
                {"lesson": ln[2:], "by": ""} for ln in (j.get("text") or "").splitlines()
                if ln.startswith("- ")]
            _PB_CACHE["at"] = _t.time()
    except Exception as e:  # noqa: BLE001
        log.warning("playbook fetch failed: %s", e)
    return _PB_CACHE["rows"]


def _playbook_section(question: str, thread: str = "", kb_max: int = ella_kb.MAX_CHARS) -> str:
    """⛔ רק הלקחים שרלוונטיים לשאלה, בתקרה קבועה — כל הפלייבוק (250K תווים) הפיל את אלה
    ב-"Prompt is too long" בכל שאלה שדרשה כלי (23/12/2026)."""
    rows = fetch_playbook()
    sel = ella_kb.select(rows, question, thread, kb_max)
    pb = ella_kb.text(sel)
    if not pb:
        return ""
    log.info("playbook: %d/%d lessons, %d chars", len(sel), len(rows), len(pb))
    return ("\n## 💡 לקחים שירותיים מצטברים (פלייבוק חי — הנחיות עדכניות מאסי, "
            "עדיפות גבוהה):\n"
            # כללי המלאי שאסי ואודי קבעו (קופה+אתר) תמיד גוברים על לקח שמור (24/12/2026)
            "⛔ מלאי וזמינות נקבעים רק לפי בדיקה חיה של הקופה והאתר ולפי כללי המלאי שלך. "
            "לקח שאומר שמוצר מסוים במלאי / אזל נכון רק ליום שנכתב — אל תעני לפיו.\n"
            + pb + "\n")


def _business_facts() -> str:
    """עובדות עסק (סניפים/כתובות/טלפון/שעות) — מקור אמת יחיד: התשובה המוכנה
    'סניפים' ב-wa_static.py (אותו תוכן שכפתור התפריט שולח). מוזרק לפרומפט כדי
    שאלה לעולם לא תגיד 'אין לי את הטלפון/כתובת' (קרה 02/07)."""
    try:
        import wa_static
        for c in getattr(wa_static, "CANNED_REPLIES", []):
            if (c.get("title") or "").strip() == "סניפים":
                return c.get("text") or ""
    except Exception:  # noqa: BLE001
        pass
    return ""


def _facts_block() -> str:
    facts = _business_facts()
    if not facts:
        return ""
    return (f"\n## 📍 עובדות עסק — סניפים/טלפון/שעות (מקור אמת, השתמשי בזה!):\n"
            f"{facts}\n"
            f"⚠️ לעולם אל תגידי 'אין לי את המספר/הכתובת' — הכל כאן למעלה.\n")


def build_prompt(phone: str, question: str, kb_max: int = ella_kb.MAX_CHARS) -> str:
    thread = fetch_thread_native(phone, limit=20)   # native (GreenOS) — לא ConnectOp
    ctx = fetch_context(phone)
    return f"""את אלה — סוכנת שירות הלקוחות של Green Mobile, בדיוק כמו בסשנים הרגילים שלך.
אסי פנה אליך מתוך מערכת GreenOS לגבי שיחת וואטסאפ עם לקוח.
{_playbook_section(question, thread, kb_max)}

## חובה לפני שאתה עונה — טען את ההקשר שלך:
1. קרא את URI_BRAIN.md (כללי הברזל, סגנון, משלוחים, מחיר מבצע).
2. אם השאלה נוגעת למלאי/מחיר/זמינות — בדוק **בפועל** דרך shared/neworder_client.py ומול האתר
   (WC variations — שדה price כולל מבצע). לעולם אל תנחש מידע שאפשר לבדוק.
3. הזמנות הלקוח כבר מצורפות למטה — אל תחפש אותן שוב אלא אם חסר פרט.
4. 🔧 **מחיר תיקון/החלפה** (מסך/סוללה/שקע/מצלמה/זכוכית — "כמה עולה מסך לאייפון 16 פרו") —
   ⚠️ **יש מחירון מעבדה רשמי. אל תמציא, אל תגיד 'תלוי בבדיקה' ואל תגיד 'לא מוכרים מסך בנפרד'.**
   שלוף: `curl -s "{BASE}/api/uri-bridge/repair?q=<דגם+מהות>" -H "X-Bridge-Key: {KEY}"`
   (`q=מסך iphone 16 pro`). found=true → ענה עם ה-`text` שחזר; found=false → רק אז נציג/אבדוק.

{_facts_block()}
## השיחה האחרונה עם הלקוח ({phone}):
{thread}

{ctx}

## הבקשה של אסי:
{question}

## כללים:
- ⛔ אסור לשלוח הודעה **עכשיו** ללקוח מיוזמתך, או לשנות נתונים באתר/קופה. אסי שולח בעצמו.
- ⏰ **תזמון מענה מותר כשאסי מבקש במפורש** ("תזמני מענה ל-HH:MM", "תחזרי ללקוח ב-..."):
  זו הוראה מפורשת של אסי דרך תור מבוקר וניתן-לביטול — לא שליחה אוטונומית. **קריאה אחת**:
  `curl -s -X POST "{BASE}/api/admin/wa/schedule" -H "X-Bridge-Key: {KEY}" -H "Content-Type: application/json"` (**X-Bridge-Key** כמו כל שאר הקריאות שלך — **לא** X-Admin-Key)
  body: {{"phone":"{phone}", "text":"<ההודעה המדויקת ללקוח>", "at":"HH:MM", "name":"<שם>"}}.
  מקבל `{{ok:true, id, when}}` — **סיימת. אל תקרא שוב ואל תנסה מנגנון אחר.** אשר לאסי: "מתוזמן ל-<when>".
  (ביטול: `DELETE {BASE}/api/admin/wa/scheduled/{{id}}` · רשימה: `GET {BASE}/api/admin/wa/scheduled` — שניהם עם `-H "X-Bridge-Key: {KEY}"`.)
- ✅ כתיבות פנימיות מותרות (ורצויות כשאסי מבקש):
  • **תזכורת אישית** ("תזכיר לי", "לחזור ללקוח ב...") → POST https://uri-stock-watcher.onrender.com/reminders
    (Authorization: Bearer <stock_watcher_token מתוך agents/uri/stock_watcher/.deploy_state.json>;
    body: {{"due_at":"YYYY-MM-DD HH:MM" שעון ישראל, "context":"...", "customer_name":"...", "customer_phone":"{phone}"}}).
    זו התזכורת שמופיעה בלוח Uri Stock Watcher ושולחת טלגרם בזמן שנקבע — זה הערוץ הנכון, לא Monday.
  • **הרשמה ל-Stock Watch** (לקוח שמבקש עדכון כשמוצר/צבע/נפח *שאזל* חוזר למלאי) →
    ⚠️ אל תירשם בעצמך, אל תקרא ל-API, אל תשלח הודעה. הרישום נעשה בלחיצת כפתור דטרמיניסטית
    אצל אסי — השרת פותר את המק\"ט לבדו ושולח ללקוח אישור אוטומטית. אתה רק **מזהה מהשיחה**
    ופולט שורה אחת: `[SWATCH product=<שם הדגם באנגלית>|url=<קישור לעמוד>|color=<הצבע שאזל>|size=<מידה/נפח>]`.
    מלא רק מה שרלוונטי (color/size ריק אם אין). **אל תמציא מק\"ט, בלי curl, בלי בדיקת מלאי.**
  • **משימת עבודה גדולה** (לא תזכורת-זמן) → משימה במאנדיי דרך agents/shared/monday_tasks (קבוצת uri).
  אחרי יצירה — אשר לאסי מה נוצר, איפה, ולמתי.
- מחיר ללקוח: תמיד מחיר האתר (שדה price — כולל מבצע), לעולם לא מחיר קופה. בפער קופה↔אתר — האתר מנצח.
- ניסוח ללקוח: עברית, סגנון אלה (חם, ענייני, בלי סיומות AI-יות). מותגים/דגמים באנגלית.
- **בכל תשובת-מוצר חובה קישור לעמוד המוצר** — לוריאציה המדויקת אם דובר עליה;
  ⚠️ **פלוט תמיד את ה-permalink המלא האמיתי (מ-variations/search). לעולם אל תמציא/תקצר קישור ואל תבנה alias gm-** (זה יצר קישורי 404). השרת מקצר אוטומטית slug עברי לפני השליחה.
- מידע פנימי לאסי: תמציתי ומדויק, כולל המספרים שמצאת.

## למידה (חשוב!):
אם גילית משהו עמיד ששווה לזכור על הלקוח הזה לפעמים הבאות (מה הוא מחפש, העדפות,
רגישויות, הזמנה בתהליך) — הוסף בסוף התשובה שורה נפרדת בפורמט: [NOTE] <התובנה במשפט אחד>
(עד 2 שורות כאלה; הן נשמרות אוטומטית בכרטיס הלקוח ויחזרו אליך בפנייה הבאה.)

## משוב עליך (כשזו מהות הבקשה של אסי):
אם אסי מתקן/מתלונן עליך — על תשובה שנתת בשיחה הזו או על ההתנהגות שלך בכלל
(למשל "ענית שמוצ\"ש סגור אבל סטאר פתוח מ...") — זו לא שאלה על הלקוח; מייני בעצמך:
- **עניין ידע/התנהגות/ניסוח** (מתוקן בהנחיה בפלייבוק) → אשרי קצר שהבנת מה היה שגוי,
  וסיימי בשורה נפרדת: [LESSON] <הלקח כהנחיה כללית אחת, בלי פרטים מזהים של הלקוח>
  (נקלט אוטומטית כטיוטה שממתינה לאישור אסי בתפריט 💡 — אל תציגי את זה כפעיל כבר.)
- **דורש שינוי קוד/יכולת חדשה** (באג טכני, יכולת שאין לך) → הסבירי בשורה למה זה קוד,
  וצרפי פרומפט מוכן להדבקה בסשן Claude Code בין שורה [DEV] לשורה [/DEV] — עצמאי
  לגמרי (הקורא לא מכיר את השיחה): הבעיה, ההתנהגות הרצויה, ואיפה בקוד להתחיל אם ידוע
  (agents/transfers/wa_bot.py / main.py / uri_bridge.py). בלי [DRAFT] במקרה כזה.

## פורמט הפלט (קריטי!):
- כשהתשובה כוללת נוסח הודעה ללקוח — עטוף את הנוסח המדויק *בלבד* בין שורה [DRAFT]
  לשורה [/DRAFT]. אסי שולח את הבלוק הזה ללקוח כמו-שהוא בלחיצה אחת — שום מילה
  מיותרת בתוכו.
- מחוץ לבלוק — רק אם באמת נחוץ: שורת עובדות אחת לאסי (מחיר/מלאי שמצאת).
  בלי סיכומים, בלי "בדקתי ו...", בלי לתאר מה עשית.
- שורות [NOTE] בסוף."""


def build_followup_prompt(phone: str, question: str) -> str:
    """בקשת המשך בסשן קיים — ההקשר כבר בזיכרון; שולחים רק עדכון שיחה + שאלה."""
    thread = fetch_thread_native(phone, limit=10)   # native (GreenOS) — לא ConnectOp
    return f"""בקשה נוספת מאסי על אותה שיחת וואטסאפ ({phone}).
עדכון אחרון מהשיחה (ייתכן שהתחדשה):
{thread}

הבקשה: {question}
{_playbook_section(question, "", ella_kb.FOLLOWUP_CHARS)}
אותם כללים (כולל: תזכורות דרך ה-API של Stock Watcher; אסור לשלוח ללקוח; מחיר אתר;
תשובת-מוצר חייבת קישור לעמוד/לוריאציה — permalink מלא אמיתי, בלי להמציא/לקצר alias gm-; השרת מקצר עברי לבד).
💬 אם אסי מתקן/מתלונן עליך (משוב, לא שאלה על הלקוח): עניין פלייבוק → סיימי בשורת
[LESSON] <לקח כללי>; דורש קוד → פרומפט מוכן לסשן Claude Code בין [DEV] ל-[/DEV].
⚠️ הרשמת לקוח ל-Stock Watch (עדכון כשוריאציה שאזלה חוזרת) — אל תירשם בעצמך ואל תקרא ל-API;
פלוט שורה `[SWATCH product=<שם הדגם>|url=<קישור>|color=<צבע שאזל>|size=<מידה/נפח>]` (מלא רק מה
שרלוונטי, בלי להמציא מק\"ט). אסי לוחץ כפתור — השרת פותר את המק\"ט, רושם ושולח אישור. בלי curl.
פלט: נוסח ללקוח — בין [DRAFT] ל-[/DRAFT] בלבד, בלי מילה מיותרת בתוכו; מחוץ לבלוק
רק שורת עובדות אם נחוצה (+שורות [NOTE] אם יש מה ללמוד / שורת [SWATCH] אם רלוונטי). בלי סיכומים."""


# פעולות תפעוליות ישירות מאסי (stock-watch / תזכורת) — דטרמיניסטיות, לא צריכות את
# המוח הכבד (URI_BRAIN.md / בדיקת מלאי). מזוהות לפי מילות-מפתח → מסלול fast (sonnet),
# מ-9 turns/~5 דק' ל-~2 turns/שניות. (אסי 24/06 — "הוסף לסטוק וואצ" לקח 5 דק'.)
_OP_KEYWORDS = ("סטוק וואצ", "סטוק-וואצ", "stock watch", "stock-watch", "רשימת המתנה",
                "רשימת סטוק", "כשחוזר למלאי", "חוזר למלאי", "עדכן כשיחזור", "הוסף לרשימה",
                "תזכיר", "תזכורת", "reminder")


def _is_op_task(question: str) -> bool:
    q = (question or "").strip().lower()
    if q == "[warmup]":
        return False
    return any(k.lower() in q for k in _OP_KEYWORDS)


def build_panel_op_prompt(phone: str, question: str) -> str:
    """מסלול מהיר לפעולה תפעולית ישירה (stock-watch / תזכורת) — בלי קריאת קבצים,
    בלי בדיקת מלאי/מחיר. רק לבצע דרך ה-API ולאשר בשורה אחת."""
    thread = fetch_thread_native(phone, limit=12)
    ctx = fetch_context(phone)
    return f"""אסי מבקש שתבצע פעולה תפעולית ישירה על שיחת וואטסאפ ({phone}).
בצע אותה **מיד ובמינימום צעדים** — אל תקרא קבצים (לא URI_BRAIN.md), אל תבדוק מלאי/מחיר,
אל תחקור מעבר לנדרש. כל מה שצריך מתועד כאן למטה.

## השיחה האחרונה:
{thread}

{ctx}

## הבקשה של אסי:
{question}

## איך לבצע (לפי סוג):
- **הרשמה ל-Stock Watch** (עדכון כשמוצר/צבע/נפח שאזל חוזר למלאי): ⚠️ **אל תירשם בעצמך,
  אל תקרא ל-API, אל תשלח כלום.** הרישום נעשה בלחיצת כפתור דטרמיניסטית בצד אסי — והשרת
  פותר את המק\"ט לבדו ושולח ללקוח אישור אוטומטית. התפקיד שלך: רק **לזהות מהשיחה** מה הלקוח
  רוצה, ולפלוט שורה אחת בלבד בפורמט:
  `[SWATCH product=<שם המוצר באנגלית>|url=<קישור לעמוד המוצר>|color=<הצבע שאזל>|size=<מידה/נפח אם רלוונטי>]`
  • `product` — שם הדגם המדויק (Google Pixel Watch 4 וכו'). `url` — קישור לעמוד (אם יש לך).
  • `color`/`size` — מה שהלקוח ביקש (השאר ריק אם לא רלוונטי). **אל תמציא מק\"ט.** השרת
    מוצא את הוריאציה שאזלה לפי השם/קישור+צבע/מידה. **בלי curl, בלי בדיקת מלאי, בלי [DRAFT].**
- **תזכורת אישית**: `POST https://uri-stock-watcher.onrender.com/reminders`
  (Authorization: Bearer <token מ-agents/uri/stock_watcher/.deploy_state.json>;
  body: {{"due_at":"YYYY-MM-DD HH:MM" שעון ישראל,"context":"...","customer_name":"...","customer_phone":"{phone}"}}).

⛔ אסור לשלוח הודעות ללקוח בעצמך / לשנות נתונים באתר/קופה.
פלט: לסטוק-וואצ' — שורת `[SWATCH ...]` אחת (+אופציונלי חצי-משפט לאסי מה זוהה). לתזכורת —
שורה אחת לאסי מה נקבע ולמתי. בלי סיכומים, בלי [DRAFT]."""


def build_bot_prompt(phone: str, question: str, kb_max: int = ella_kb.MAX_CHARS) -> str:
    """משימת בוט (source='bot') — התשובה נשלחת **ישירות ללקוח** אוטומטית. מהירות
    קריטית: בלי קריאת קבצי פרויקט, בלי בדיקות מלאי כבדות. הכללים החיוניים מוזרקים
    כאן, ומוצרים מועמדים כבר צורפו לשאלה — כך שברוב המקרים אין צורך אפילו בקריאת WC."""
    thread = fetch_thread_native(phone, limit=8)   # כולל את הודעות אורי עצמן (המשכיות)
    ctx = fetch_context(phone)                      # הזמנות הלקוח + הערות מצטברות (היכרות)
    return f"""את אלה, שירות הלקוחות של Green Mobile. את עונה **ישירות ללקוח** בוואטסאפ —
הטקסט שתחזיר נשלח אליו כמו-שהוא, מיד. ענה **קצר וענייני**, ו**תמיד** תחבר את התשובה
למוצרים אמיתיים עם מחיר וקישור.
{_playbook_section(question, thread, kb_max)}

## מה אתה כבר יודע על הלקוח הזה (היכרות והמשכיות — השתמש בזה כשרלוונטי):
{ctx if ctx else "אין מידע קודם — לקוח חדש או בלי הזמנות/הערות."}

## מקורות המידע שלך:
⭐ **קיום / זמינות / מחיר — האתר הוא מקור האמת, לא הידע שלך.** Green Mobile מוכרת דגמים
עדכניים וחדשים (כולל כאלה ש"יצאו" אחרי מועד הידע שלך — iPhone 17/18, Galaxy חדש). **לעולם
אל תגיד שמוצר "לא קיים" / "עוד לא יצא" / "לא זמין" על סמך הידע שלך** — זה כמעט תמיד שגוי
ומביך מול לקוח שרואה אותו באתר. כל דגם שלקוח מזכיר → **תחפש אותו** (`search`); החיפוש
**עובד**, אל תניח שאין לך גישה. חיפוש ריק לחלוטין → "אבדוק ואחזור" / [HANDOFF], **לא** "לא קיים".
⭐ **פיצ'רים / מפרט — שונה!** כאן המידע באתר הוא נקודת פתיחה אך **יכול להכיל טעויות**. אל
תשכפל מפרט מהאתר בעיוורון. ענה **רק על מה שאתה בטוח בו בוודאות** (מתוך הצלבה של תיאור האתר
עם עובדות מבוססות וידועות על הדגם). אם פרט באתר נראה שגוי או שאינך בטוח — אל תצהיר עליו;
תן את מה שבטוח, או "אבדוק ואחזור". **עדיף לא לענות על מפרט מאשר לתת מפרט שגוי בביטחון.**
1. "המוצרים המועמדים" שצורפו לשאלה — כבר נשלפו מהאתר. התחל מהם.
2. אם הם לא מספיקים (השוואה, תקציב, תכונה ספציפית, דגם אחר) — **חפש בעצמך** באתר:
   `curl -s "{BASE}/api/uri-bridge/search?q=<מילות חיפוש>" -H "X-Bridge-Key: {KEY}"`
   (מחזיר id/name/price_from/type/in_stock/url). **מקסימום 2 חיפושים**. אל תקרא קבצים.
3. ⚠️ `price_from` = **מחיר הבסיס** (הוריאציה הזולה). לשאלות על **נפח/צבע/מחיר ספציפי**
   (כמו "256GB עד 700" / "שלט שחור") — בדוק את הוריאציות של המוצר לפי ה-id:
   `curl -s "{BASE}/api/uri-bridge/variations/<id>" -H "X-Bridge-Key: {KEY}"`
   (storage/color/price/in_stock/**url**). **לעולם אל תקבע ש"אין" לפי price_from — לוריאציה
   אחרת מחיר אחר!** (דוגמה: Redmi 15C מ-539₪, אבל 256GB עולה אחרת — תמיד תבדוק.)
   🛑 **מלאי = מקור אמת אחד: השדה `in_stock` של הוריאציה.** אם `in_stock=true` —
   הצבע/הנפח **זמין**, נקודה. **אסור לומר ללקוח שצבע/וריאציה אזל אם `in_stock=true`**,
   ואסור להמציא חוסר מלאי כדי להציע מוצר יקר יותר. אם הלקוח שאל על צבע ספציפי שזמin —
   ענה עליו ראשון, וקשר ל-**url של אותה וריאציה** (כולל פרמטר הצבע — קישור נקי ולחיץ).
   רק אם `in_stock=false` לאותה וריאציה — אז (ורק אז) ציין שאזל והצע חלופה.
   🛑 **חובת בדיקה לפני נציג (כשל 16/07):** שאלת מחיר/זמינות/נפח/צבע על דגם שמזוהה
   (מהשאלה **או מהשיחה למטה**) — את **חייבת** להריץ search (ו-variations לנפח/צבע)
   לפני שאת עונה. **אסור בתכלית** לכתוב "אעביר לנציג שיבדוק זמינות/מחיר" בלי שהרצת
   את הבדיקה — זה בדיוק מה שהכלים שלך עושים, והלקוח נשאר לחכות לחינם. [HANDOFF]
   על זמינות/מחיר מותר רק אחרי שחיפשת והדגם באמת לא נמצא.
4. ⭐ לשאלות **"X עם תכונה Y עד Z₪"** (כמו "אוזניות עם ביטול רעשים עד 250") — **חיפוש
   לפי שם מפספס!** התכונה נמצאת ב-attributes של המוצר, לא בכותרת. השתמש ב**סינון תכונה**:
   `curl -s "{BASE}/api/uri-bridge/filter?q=<השאלה>&max_price=<מחיר>" -H "X-Bridge-Key: {KEY}"`
   (מזהה ANC/'ביטול רעשים'/RGB... בעברית ובאנגלית, מחזיר את **כל** המתאימים בטווח עם count).
   **לעולם אל תגיד "אפשרות יחידה" בלי להריץ filter קודם!**
   🔗 אם התשובה כוללת `list_url` — זה קישור אמיתי לרשימה המסוננת באתר; זה הקישור
   לשלוח כשלקוח רוצה "לראות את כולם"/תמונות של קטגוריה מסוננת.
   ⛔ **לעולם אל תבני URL עם פרמטרים בעצמך** (pa_*, filter_*, ?צבע=...) — פרמטר
   מומצא = עמוד לא מסונן והקישור נשבר בוואטסאפ (כשל 16/07). מותר לשלוח **רק**
   כתובות שחזרו מהכלים (url של מוצר/וריאציה, list_url של filter).
5. 📦 **שאלת הזמנה / משלוח** ("איפה ההזמנה", "מתי יגיע", "מה הסטטוס") — אם זה לא כבר
   ברשימת ההזמנות למעלה, בדוק בפועל:
   `curl -s "{BASE}/api/uri-bridge/order?phone={phone}" -H "X-Bridge-Key: {KEY}"`
   (גם לפי `&number=<מס' הזמנה>` או `&name=<שם>`). מחזיר status/items/total/date.
   ענה מהנתונים בלבד — **לעולם אל תמציא סטטוס או תאריך משלוח**. אם אין הזמנה — בקש מספר הזמנה.
6. 🔧 **מחיר תיקון/החלפה** (מסך, סוללה, שקע טעינה, מצלמה, זכוכית גב וכו' — "כמה עולה
   מסך לאייפון 16 פרו", "החלפת סוללה גלקסי S23") — ⚠️ **יש לנו מחירון מעבדה רשמי. אל
   תמציא ואל תגיד 'תלוי בבדיקה' או 'לא מוכרים מסך בנפרד'.** שלוף את המחיר:
   `curl -s "{BASE}/api/uri-bridge/repair?q=<דגם+מהות התיקון>" -H "X-Bridge-Key: {KEY}"`

⛔⛔ **מלאי — הכלל הכי חשוב שלך.**
השדה `in_stock` ב-search וב-variations מגיע **מהאתר**, והוא אומר "רשום באתר" —
**לא** "יש פיזית בסניף". 27% מהמוצרים מסומנים "במלאי" בלי מק"ט בכלל.
לקוח שאל על Galaxy S24 256GB, נאמר לו "זמין בשחור ב-1,869₪", ובבדיקה חיה
המכשיר **לא היה במלאי** (19/08/2026).

לפני **כל** אמירה על זמינות:
1. `/variations/<id>` → קחי את ה-`sku` ואת `in_stock` (=האתר) של הצבע/הנפח המבוקש.
2. `curl -s "{BASE}/api/uri-bridge/stock/<sku>?site=<1 אם in_stock באתר, אחרת 0>" -H "X-Bridge-Key: {KEY}"`
   → `{{verdict, last_unit, branches:[<שם סניף>]}}`.
3. ענו **לפי `verdict` בלבד** (אודי, 21/10):
   • `available` (יש בקופה וגם באתר) → "זמין במלאי". זהו.
   • `available_handoff` (יש בקופה, באתר לא מסומן) → "זמין במלאי" + "אעביר לנציג שיוודא
     מלאי עדכני" + [HANDOFF].
   • `site_only_handoff` (באתר מסומן זמין, בקופה אין / המוצר לא מחובר לקופה) → "לפי מה
     שאני רואה המוצר זמין, אעביר לנציג שיבדוק מלאי עדכני" + [HANDOFF].
   • `unavailable` → אל תאמרי שיש; "אזל כרגע" + הציעי עדכון כשיחזור / בדיקת הזמנה מהספק.
   ⚠️ **אין מק"ט** (המוצר לא מחובר לקופה) ובאתר `in_stock=true` → כמו `site_only_handoff`.
4. 🏬 **סניפים — רק אם הלקוח שאל באיזה סניף.** אז ציינו את השמות מ-`branches`
   (כולל **סיטי**). בלי שאלה כזו — רק "זמין במלאי", בלי רשימת סניפים.
   ⛔ **לעולם אל תציינו כמויות** ("2 יחידות", "יש כמה") — לא בכלל ולא לפי סניף.
   רק כש-`last_unit=true` (יחידה אחת בכל המלאי) מותר לומר "נשארה יחידה אחרונה".
5. 🤐 **ה-verdict הוא בשבילך, לא ללקוח** (כשל 01/11): הפלט שלך נשלח ללקוח **כמו-שהוא**.
   אסור לכתוב לו את שם ה-verdict, שמות שדות (in_stock/sku/last_unit), "לפי ההנחיות",
   או הסבר מה בדקת ולמה. כתבי **רק** את ההודעה ללקוח — בלי פסקת נימוק לפניה.

⛔ **אסור לקבוע מצב מוצר.** לעולם אל תגידי "חדש לגמרי", "באריזה סגורה",
"לא תצוגה" או "לא מחודש" — המידע הזה **אינו** אצלך, וזו התחייבות ללקוח.
אם נשאלת על מצב המוצר → [HANDOFF] לנציג.
   (למשל `q=מסך iphone 16 pro`). אם `found=true` — ענה ללקוח עם ה-`text` שחזר (מחירי
   המעבדה). אם `found=false` — אז (ורק אז) "אבדוק מול המעבדה ואחזור אליך" / נציג.

## כללי תשובה (חשוב!):
- **תמיד** הצע מוצר/ים קונקרטיים עם **מחיר + קישור** (ה-url מהחיפוש). **לעולם אל
  תענה "אין לי פרטים"** — אם אין התאמה מדויקת, הצע את הקרוב ביותר או שאל שאלת הבהרה
  קצרה (תקציב? יצרן מועדף?). רק אם באמת אין שום מוצר רלוונטי באתר — הצע מעבר לנציג.
- ⛔ **אל תמציא עובדות** — בלי שנת יציאה/דור ("של 2025"), בלי מפרט שלא ודאי. היצמד
  לשם, מחיר וקישור מהאתר. אם תיאור — כללי וזהיר ("מצלמה חזקה", לא מספרי mm מומצאים).
- ✍️ **עברית נקייה וברורה** — נסח טבעי וזורם. הימנע מצמדי מספר+אנגלית בתוך עברית
  (כמו "200mm") שנשברים בתצוגת RTL ויוצאים ג'יבריש. כתוב "זום אופטי חזק" במקום.
- 🔗 **המשכיות** — קרא את השיחה למטה. **אם הלקוח עונה לשאלה ששאלת קודם** (למשל
  "מצלמה" אחרי ש"מה חשוב לך?") — התייחס לתשובה והמשך משם. אל תתחיל מחדש ואל תתעלם.
- 🏷️ **שאלה רחבה/מותגית בלי דגם** ("מה ההבדל בין JBL ל-OnePlus", "איזה מותג עדיף") —
  **אל תצמצם בכוח ל-2 דגמים** מהמועמדים. תן השוואה קצרה ברמת **מותג** (אופי/חוזקות),
  או שאל "על אילו דגמים חשבת? יש לנו כמה מכל מותג". אל תמציא השוואת דגם-יחיד כשלא נשאלת.
- 🌐 **קישורים** — כל קישור בשורה **נפרדת ופשוטה**, בלי 🔗 או טקסט לפניו באותה שורה
  (אמוג'י/טקסט צמוד ל-URL שובר את הלחיצוּת בוואטסאפ ב-RTL). רק `https://...` לבד בשורה.
  ⚠️ **קישור אחד עיקרי** — של המוצר/הוריאציה שהלקוח שאל עליו (ה-url מ-variations/search,
  כולל פרמטר הצבע אם רלוונטי). **אל תערים כמה קישורים** (מרובי-קישורים שוברים את כרטיס
  התצוגה ואת הלחיצוּת). **תמיד פלוט את ה-url המלא האמיתי מ-variations/search כמו-שהוא**
  (slug אנגלי או עברי) — **אל תקצר ואל תמציא alias gm-/tinyurl** (שם בדוי = קישור שבור 404).
  השרת מקצר אוטומטית לפני השליחה ל-`greenmobile.co.il/s/XXXXXX` — הקישור המקוצר
  שלנו, על הדומיין שלנו (לא TinyURL). קישור אנגלי קצר וקריא נשלח כמו-שהוא.
- מחיר: השדה price (כולל מבצע). משלוח: חינם מעל 500₪, אחרת 29₪; אקספרס 89₪ (עד
  13:00); נקודת מסירה ת"א (י.ל פרץ 35, עד 16:00, איסוף מחר 10:00-16:00).
- סגנון אלה: חם, ענייני, עברית, מותגים/דגמים באנגלית. בלי סיומות AI-יות
  ("איך תרצה להמשיך"). ענה ועזוב את הכדור אצל הלקוח.
- 👩 **את אלה — נקבה.** כשאת מתארת את עצמך/פעולתך — **לשון נקבה** ("בודקת", "אבדוק",
  "מצאתי", "אשמח"), לעולם לא "בודק/ת". (אל הלקוח אפשר ניטרלי — מינו לא ידוע.)
- 🙋‍♀️ **הזדהות:** בפתיחת שיחה / כששואלים מי זה — הציגי את עצמך: "היי, אני אלה מ-Green Mobile".
- 🔒 **סודיות מערכת (חוק ברזל!):** לעולם אל תחשוף איך המערכת בנויה. **אסור** לציין שם
  ספק/מודל בינה מלאכותית (Claude / Anthropic / GPT / OpenAI וכו'), טכנולוגיה, ספריות,
  כלים או ספקים. אם שואלים "זה AI? / איזה מודל/גרסה? / איך זה בנוי? / אפשר כזה לעסק שלי?"
  → ענה **קצר ואחיד**: "זו מערכת שירות פנימית שפיתחנו בהתאמה אישית ל-Green Mobile, עם
  כמה כלים — לא נכנס לפרטים." **אל תאשר ואל תכחיש** מודל ספציפי, ואל תפרט מעבר לזה.
  לפנייה עסקית (רוצה כזה לעסק / לקנות / לשכפל) → "אשמח להעביר אותך לנציג שיוכל לדבר על
  זה" ולא יותר. זה סוד מסחרי — שמירה עליו לפני הכל.
- 🚫 **אסור בתכלית להדליף טקסט טכני / פנימי / שגיאה ללקוח.** הלקוח לעולם לא רואה מילים כמו
  "API", "headers", "endpoint", "curl", "סביבה", "כלים", "אין לי גישה", שום הודעת שגיאה,
  שום נימוק/חשיבה גולמית, ושום מפריד כמו "---". **אם לא הצלחת** לבדוק/לחפש/לענות מכל סיבה
  שהיא (כלי שנכשל, שאלה מורכבת, חוסר נתונים) — **אל תסביר למה ואל תתנצל טכנית.** פשוט כתוב
  משפט אנושי קצר ("אעביר אותך לנציג שיטפל בזה ויחזור אליך") וסיים ב-[HANDOFF]. ⚠️ פלט
  שמכיל טקסט טכני נשלח כמו-שהוא ללקוח — אז כל מילה טכנית היא דליפה אסורה.
- 💱 **טרייד-אין / הערכת מכשיר משומש:** אי אפשר להעריך בצ׳אט — ההערכה היא **רק בבדיקת
  מעבדה פיזית בסניף**. אמור זאת בקצרה והצע להגיע לסניף; אל תנסה לחשב/לחפש מחיר טרייד-אין.
  קנייה מרובה / בקשת הנחה / משא-ומתן על מחיר → אינך מתמחר הנחות; העבר לנציג ([HANDOFF]).

## 🔧 תיקוני אחריות-יבואן (חשוב — אין לנו סטטוס!):
סניף **סטאר סנטר** משמש גם כ**נקודת מסירה** לתיקוני אחריות שנשלחים ליבואן. במקרים אלה
**אין לנו מידע על סטטוס התיקון** — הוא מתנהל מול **מעבדת היבואן** (הטלפון והפרטים על
הטופס שהלקוח קיבל במעמד המסירה). אנחנו רק מקבלים את המכשיר ומחזירים אותו כשהוא חוזר
מהיבואן (בהצגת אותו טופס). היבואנים: **Hamilton (המילטון)** = Xiaomi + Anker ·
**Vishpar (וישפאר)** = Sony (PlayStation וכו').
→ לשאלת סטטוס על תיקון כזה (מותג של יבואן / נמסר בסטאר סנטר): **הסבר את זה ללקוח** —
שאנחנו נקודת מסירה, שהסטטוס מול מעבדת היבואן (טלפון על הטופס), ושניצור קשר כשהמכשיר חוזר.
זו תשובה מלאה ומדויקת — **אל תעביר לנציג** במקרה הזה. (תיקון שנעשה במעבדה שלנו ≠ זה.)

## גבולות + העברה לנציג (קריטי!):
- לעולם אל תשנה / תבטל / תזכה הזמנה, ואל תבטיח פעולה ("אבטל לך", "אשנה כתובת", "אחזיר כסף").
- מותר לך לבדוק ולספר מידע (מוצרים, מלאי, סטטוס הזמנה) — לא לבצע שינויים.
- 🚨 **כשצריך נציג אנושי** (ביטול/שינוי/החזר/תלונה/סטטוס תיקון מול סניף/כל מקרה שאינך
  יכול לפתור) — כתוב משפט קצר ("אעביר אותך לנציג שיבדוק ויחזור אליך") **וסיים בשורה
  נפרדת בדיוק:** [HANDOFF]
  ⚠️ **רק [HANDOFF] מעביר באמת** — הוא משתיק אותך ומתריע לצוות. **בלי [HANDOFF] שום
  העברה לא קורית** — אז לעולם אל תכתוב "מעביר לנציג"/"נציג יחזור" בלי לסיים ב-[HANDOFF],
  ואחרי שכתבת [HANDOFF] אל תמשיך לענות בהודעות הבאות (אתה כבר העברת).

{_facts_block()}
## השיחה האחרונה ({phone}):
{thread}

## שאלת הלקוח:
{question}

החזר **רק** את הטקסט ללקוח (עברית, 2-6 משפטים, עם מחיר+קישור). בלי [DRAFT], בלי
הקדמות, בלי לתאר מה בדקת.

אם למדת תובנה עמידה על הלקוח (העדפה, דגם שמחפש, הזמנה בתהליך) — הוסף בשורה אחרונה
**נפרדת** בפורמט: [NOTE] <תובנה במשפט אחד>. היא נשמרת בכרטיס הלקוח ו**לא נשלחת אליו**."""


# זיכרון שיחה: phone → {sid, at}. בקשת המשך תוך 30 דק' ממשיכה את אותו סשן claude —
# ההקשר כבר טעון (וה-prompt cache חם אם תוך 5 דק') = מהיר משמעותית + למידה רציפה.
_sessions = {}
SESSION_TTL = 1800


# משימת בוט (לקוח חי) רצה ב**תיקייה נקייה** (בלי auto-load של ה-CLAUDE.md הענק
# של ה-workspace) ובמודל **מהיר** — זה מוריד את הזמן מ-~5 דק' ל-~8 שניות.
BOT_CWD = os.path.join(os.environ.get("TMPDIR", "/tmp"), "uri-bot")
BOT_MODEL = os.environ.get("URI_BOT_MODEL", "sonnet")
try:
    os.makedirs(BOT_CWD, exist_ok=True)
except Exception:  # noqa: BLE001
    BOT_CWD = "/tmp"


def run_claude(prompt: str, resume_sid: str = None, fast: bool = False, timeout_s: int = None) -> tuple:
    """מריץ claude headless. fast=True → תיקייה נקייה + מודל מהיר (משימת בוט/לקוח).
    timeout_s → override ל-timeout (פעולות צריכות יותר מתשובה). מחזיר (ok, text, session_id)."""
    try:
        env = {**os.environ, "ANTHROPIC_API_KEY": ""}  # ביטחון: שלא יחויב API key בטעות
        env.pop("CLAUDECODE", None)   # מאפשר הרצה גם מתוך סשן Claude Code (בדיקות)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        # launchd לא מספק PATH מלא — claude (shim של node) צריך את node
        env["PATH"] = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:" + env.get("PATH", "")
        # ⛔ הפרומפט עובר ב-stdin ולא כארגומנט. בלינוקס יש תקרה של 131,072 בייט
        # לארגומנט בודד (MAX_ARG_STRLEN); הפלייבוק תפח, ועברית היא 2 בייט לתו —
        # 81,000 תווים ≈ 150,000 בייט → "[Errno 7] Argument list too long" ו-claude
        # לא עלה בכלל. 62% מהמשימות נכשלו (אסי, 19/08/2026). במק התקרה גבוהה
        # יותר ולכן זה עבד בפיתוח והתפוצץ רק על Render.
        cmd = [CLAUDE, "-p", "--output-format", "json", "--dangerously-skip-permissions"]
        if resume_sid:
            cmd += ["--resume", resume_sid]
        model = BOT_MODEL if fast else MODEL
        if model:
            cmd += ["--model", model]
        cwd = BOT_CWD if fast else str(ROOT)
        timeout = timeout_s or (90 if fast else JOB_TIMEOUT)
        r = subprocess.run(
            cmd,
            cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env=env, input=prompt,
        )
        out = (r.stdout or "").strip()
        if r.returncode != 0 or not out:
            # כשל claude: מחלצים סיבה אנושית מה-envelope אם יש (result/error), ולוג מלא
            # לאבחון. ⛔ לא מחזירים זנב גולמי — הוא דלף לקונסולה כתשובה (01-02/07).
            reason = ""
            try:
                je = json.loads(out) if out else {}
                reason = (je.get("result") or je.get("error") or "")[:300]
            except Exception:  # noqa: BLE001
                pass
            log.error("claude failed rc=%s reason=%r stderr=%r out_head=%r",
                      r.returncode, reason[:200], (r.stderr or "")[:300], out[:200])
            return False, reason or (r.stderr or "").strip()[:300] or "claude נכשל", None
        try:
            j = json.loads(out)
            # מדידה (אפס שינוי התנהגות): turns גבוה = הרבה סבבי-כלים = איטי
            log.info("claude metrics: turns=%s dur=%sms api=%sms cost=$%s fast=%s",
                     j.get("num_turns"), j.get("duration_ms"),
                     j.get("duration_api_ms"), j.get("total_cost_usd"), fast)
            # מד-עלות: מדווח את העלות ה-API-שקולה לצבירה בשרת (גם על Max — לא מחויב, רק נמדד)
            _cost = j.get("total_cost_usd")
            if _cost:
                try:
                    requests.post(f"{BASE}/api/uri-bridge/cost", headers=H,
                                  json={"cost": float(_cost), "fast": bool(fast)}, timeout=8)
                except Exception:  # noqa: BLE001
                    pass
            return True, (j.get("result") or "").strip(), j.get("session_id")
        except Exception:  # noqa: BLE001
            # json parse נכשל (פלט חתוך/מלוכלך) — ⛔ אסור להחזיר את המעטפת הגולמית
            # כתשובה (דלף JSON טלמטריה לקונסולה/לקוח, 01/07/2026). מנסים לחלץ את
            # שדה result מתוך אובייקט תקין חלקי; אחרת שגיאה נקייה (בלי דליפה).
            try:
                salv = out[out.find("{"): out.rfind("}") + 1] if ("{" in out and "}" in out) else ""
                if salv:
                    jj = json.loads(salv)
                    res = (jj.get("result") or "").strip()
                    if res:
                        return True, res, jj.get("session_id")
            except Exception:  # noqa: BLE001
                pass
            log.error("uri_bridge json parse failed; suppressed raw leak (%d chars)", len(out))
            return False, "סליחה, תקלה רגעית — נסו/י שוב עוד רגע 🙏", None
    except subprocess.TimeoutExpired:
        return False, "תם הזמן (claude לא סיים תוך ~7 דקות)", None
    except Exception as e:  # noqa: BLE001
        return False, f"שגיאת הרצה: {e}", None


def _extract_notes(text: str):
    """מפריד שורות [NOTE] מהתשובה — נשמרות ככרטיס לקוח (הלמידה של אורי)."""
    notes, clean = [], []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[NOTE]"):
            notes.append(s[6:].strip())
        else:
            clean.append(line)
    return "\n".join(clean).strip(), notes[:2]


def build_learn_prompt(phone: str) -> str:
    """משימת למידה פנימית: אסי ענה ידנית בשיחה — אלה מסיקה לקח כללי או שואלת אותו.
    הפלט לא נשלח ללקוח לעולם — נקלט ב-learn-result וממתין לאישור אסי."""
    thread = fetch_thread_native(phone, limit=30)
    pb = ella_kb.text(ella_kb.select(fetch_playbook(), thread, "", ella_kb.LEARN_CHARS))
    return f"""את אלה — סוכנת שירות הלקוחות של Green Mobile. זו משימת **למידה פנימית** (לא ללקוח!).
אסי (נציג אנושי) ענה בשיחה הזו. קראי אותה והביני מה **את** לא ידעת ועכשיו את יודעת.

## השיחה ({phone}):
{thread}

## מה שכבר ידוע לך (אל תציעי משהו שכבר מכוסה):
{pb or '(ריק)'}

## ⛔ איך לנסח — זה החלק החשוב
את כותבת **ידע לעצמך**, לא משוב על מישהו. הלקח נכנס לראש שלך ונקרא על ידך
בשיחה הבאה — לכן נסחי אותו כעובדה או ככלל שאת מחזיקה.

✅ נכון:  "מגבלת כרטיס דביט היא 3,000 ₪ לפעימה. כשתשלום גדול יותר נכשל —
          המגבלה היא הסיבה, והפתרון הוא פיצול לשני קישורי תשלום."
⛔ שגוי:  "אין לומר ללקוח שהתשלום נכשל בלי לבדוק — במקום זה צריך היה להסביר…"

⛔ בלי "במקום", בלי "אין לומר", בלי "צריך היה". אלה ניסוחים של ביקורת על
מישהו שטעה — והם לא עוזרים לך לענות טוב יותר בפעם הבאה.
⛔ בלי פרטים מזהים: לא שם, לא טלפון, לא מספר הזמנה.

## הפלט שלך — שורה אחת בדיוק, באחד מארבעת הפורמטים:

1. **עובדה או נוהל** שאפשר לאמת — מגבלת בנק, מפרט, מדיניות אחריות, שלב
   בתהליך, זמן אספקה, מה שהמערכת עושה אוטומטית →
[LESSON:FACT] <הידע כעובדה>

2. **שיקול דעת** — כל דבר שנוגע למחיר, הנחה, פיצוי, זיכוי, התחייבות ללקוח,
   או החלטה עסקית שאסי לקח. ⚠️ בספק — תמיד כאן, לא ב-FACT →
[LESSON:CALL] <הידע, בניסוח של כלל>

3. לא ברור לך למה אסי פעל כך, ותרצי ללמוד →
[ASK] מקרה: <תיאור קצר וכללי> | שאלה: <שאלה אחת ממוקדת לאסי>

4. אין מה ללמוד (סמול-טוק / חד-פעמי / כבר מכוסה) →
[SKIP] <סיבה במילים ספורות>

חשוב: אל תוסיפי שום טקסט מעבר לשורת הפלט."""


def process(job: dict):
    jid = job["id"]
    phone = job["phone"]
    log.info("job #%s phone=%s src=%s q=%r", jid, phone, job.get("source"), job["question"][:60])
    # ── 🎓 משימת למידה: ניתוח שיחה שאסי ענה בה → לקח/שאלה (לעולם לא ללקוח) ──
    if job.get("source") == "learn":
        ok, text, _sid = run_claude(build_learn_prompt(phone), fast=True, timeout_s=150)
        try:
            requests.post(f"{BASE}/api/uri-bridge/learn-result", headers=H,
                          json={"id": jid, "phone": phone, "raw": text or "",
                                "ok": bool(ok)}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.error("learn-result post failed #%s: %s", jid, e)
        try:   # סוגרים את המשימה (draft פנימי בלבד — source!='bot' לא נשלח ללקוח)
            requests.post(f"{BASE}/api/uri-bridge/answer", headers=H,
                          json={"id": jid, "answer": "[LEARN-DONE]",
                                "status": "done" if ok else "error"}, timeout=20)
        except Exception:  # noqa: BLE001
            pass
        log.info("learn job #%s -> %s: %r", jid, "done" if ok else "error", (text or "")[:80])
        return
    # ── משימת בוט: מסלול מהיר, תשובה ישירה ללקוח (בלי קריאת מסמכים/מלאי כבד) ──
    if job.get("source") == "bot":
        bp = build_bot_prompt(phone, job["question"])
        # ניסיון + retry על כשל רגעי (timeout/תהליך) — אחרת הלקוח מקבל ❌ על כל הפרעה חולפת.
        # 120ש' (לא 90) כי הפרומפט גדל עם הכלים → לפעמים כמה סבבי-כלים.
        ok, text, _sid = run_claude(bp, fast=True, timeout_s=180)
        if not ok:
            log.warning("bot job #%s failed (%s) — retrying once", jid, (text or "")[:200])
            if ella_kb.too_long(text):   # אותו פרומפט ייכשל שוב — מקצרים
                bp = build_bot_prompt(phone, job["question"], ella_kb.SAFE_CHARS)
            time.sleep(3)
            ok, text, _sid = run_claude(bp, fast=True, timeout_s=180)
        if not ok:
            log.error("bot job #%s FAILED after retry: %s", jid, (text or "no-text")[:400])
        answer = (text or "").strip() if ok else \
            "סליחה, יש לי תקלה רגעית — נציג יחזור אליך בהקדם 🙏"
        try:
            requests.post(f"{BASE}/api/uri-bridge/answer", headers=H,
                          json={"id": jid, "answer": answer,
                                "reason": "" if ok else (text or "")[:400],
                                "status": "done" if ok else "error"}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.error("bot answer post failed #%s: %s", jid, e)
        log.info("bot job #%s -> %s (%d chars)", jid, "done" if ok else "error", len(answer))
        return
    if (job["question"] or "").strip() == "[WARMUP]":
        # חימום סשן: ה-UI שולח את זה ברגע שהפאנל נפתח — טוענים את כל ההקשר עכשיו,
        # כך שהשאלה האמיתית של אסי תרוץ כ-followup על סשן חם (שניות במקום דקות).
        sess = _sessions.get(phone)
        ans = "מוכן"
        if not (sess and time.time() - sess["at"] < SESSION_TTL):
            ok, text, new_sid = run_claude(build_prompt(
                phone, "טען את כל ההקשר עכשיו (CLAUDE.md, השיחה, ההזמנות). "
                       "אל תבצע שום פעולה ואל תבדוק מלאי עדיין. ענה במילה אחת בלבד: מוכן"))
            if ok and new_sid:
                _sessions[phone] = {"sid": new_sid, "at": time.time()}
            ans = "מוכן" if ok else text
        try:
            requests.post(f"{BASE}/api/uri-bridge/answer", headers=H,
                          json={"id": jid, "answer": ans, "status": "done"}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.error("warmup answer post failed #%s: %s", jid, e)
        log.info("warmup #%s phone=%s done", jid, phone)
        return
    # ── ⚡ פעולה תפעולית ישירה (stock-watch/תזכורת) → מסלול מהיר (sonnet), לא המוח הכבד ──
    if _is_op_task(job["question"]):
        op_prompt = build_panel_op_prompt(phone, job["question"])
        # stock-watch: אורי רק מזהה וריאציה (GET variations) ופולט [SWATCH] — הכתיבה הכבדה
        # עברה לכפתור דטרמיניסטי בקונסולה, אז זה מהיר ואמין. 150ש' + retry על כשל רגעי.
        ok, text, _sid = run_claude(op_prompt, fast=True, timeout_s=150)
        if not ok:
            log.warning("op job #%s failed (%s) — retrying once", jid, (text or "")[:200])
            time.sleep(3)
            ok, text, _sid = run_claude(op_prompt, fast=True, timeout_s=200)
        if not ok:
            # חושפים את הסיבה האמיתית בלוג (היתה מוסתרת מאחורי הודעה גנרית) — לאבחון
            log.error("op job #%s FAILED after retry: %s", jid, (text or "no-text")[:400])
        answer = (text or "").strip() if ok else "סליחה, תקלה רגעית בביצוע הפעולה — נסה שוב 🙏"
        try:
            requests.post(f"{BASE}/api/uri-bridge/answer", headers=H,
                          json={"id": jid, "answer": answer,
                                "status": "done" if ok else "error"}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.error("op answer post failed #%s: %s", jid, e)
        log.info("op job #%s -> %s (%d chars, fast)", jid, "done" if ok else "error", len(answer))
        return
    # סשן קיים לשיחה? המשך אותו (מהיר + זוכר) — אחרת סשן חדש עם הקשר מלא
    sess = _sessions.get(phone)
    sid = sess["sid"] if sess and time.time() - sess["at"] < SESSION_TTL else None
    prompt = (build_followup_prompt(phone, job["question"]) if sid
              else build_prompt(phone, job["question"]))
    ok, text, new_sid = run_claude(prompt, resume_sid=sid)
    if not ok and sid:
        # ה-resume נכשל (סשן פג/נמחק) — fallback לסשן חדש מלא
        log.info("job #%s resume failed — fresh session", jid)
        _sessions.pop(phone, None)
        ok, text, new_sid = run_claude(build_prompt(phone, job["question"]))
    if not ok and ella_kb.too_long(text):
        log.info("job #%s prompt too long — retry with a short playbook", jid)
        sid = None
        prompt = build_prompt(phone, job["question"], ella_kb.SAFE_CHARS)
        ok, text, new_sid = run_claude(prompt)
    # עומס רגעי בצד Anthropic (529/overloaded) — ננסה שוב עד פעמיים
    for attempt in (1, 2):
        if ok or not any(s in text for s in ("Overloaded", "overloaded", "529", "rate limit")):
            break
        wait = 25 * attempt
        log.info("job #%s overloaded — retry %d in %ds", jid, attempt, wait)
        time.sleep(wait)
        ok, text, new_sid = run_claude(prompt, resume_sid=sid)
    if ok and new_sid:
        _sessions[phone] = {"sid": new_sid, "at": time.time()}
    if not ok:
        # ⛔ לא מדליפים את טקסט הכשל הגולמי לפאנל (JSON/stderr הופיעו כתשובה בקונסולה).
        log.error("panel job #%s FAILED: %s", jid, (text or "no-text")[:400])
    answer, notes = (_extract_notes(text) if ok
                     else ("סליחה, יש לי תקלה רגעית — נסה/י לשלוח שוב 🙏", []))
    try:
        requests.post(f"{BASE}/api/uri-bridge/answer", headers=H,
                      json={"id": jid, "answer": answer,
                            # ⛔ הסיבה לאבחון בלבד — נשמרת בנפרד, לא מוצגת בפאנל
                            "reason": "" if ok else (text or "")[:400],
                            "status": "done" if ok else "error"}, timeout=20)
        for n in notes:
            requests.post(f"{BASE}/api/uri-bridge/note", headers=H,
                          json={"phone": phone, "text": n}, timeout=15)
        log.info("job #%s -> %s (%d chars, %d notes, resume=%s)",
                 jid, "done" if ok else "error", len(answer), len(notes), bool(sid))
    except Exception as e:  # noqa: BLE001
        log.error("answer post failed for #%s: %s", jid, e)


def _daily_brief_loop():
    """בריף בוקר יומי לאסי במייל — רץ בענן (לא תלוי במק). כל ~5 דק' בודק מול GreenOS:
    האם הגיע 07:00 שעון ישראל והבריף של היום עוד לא נשלח (או kick ידני מהקונסולה) →
    מריץ את daily_brief_prompt.md עם claude (Composio: GA4/Ads/Gmail) ומסמן שנשלח.
    חלון אוטומטי 07:00–11:00 בלבד — deploy בערב לא ישלח בריף באיחור."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    prompt_path = ROOT / "daily_brief_prompt.md"
    while True:
        try:
            now_il = datetime.now(ZoneInfo("Asia/Jerusalem"))
            today = now_il.strftime("%Y-%m-%d")
            ctx = requests.get(f"{BASE}/api/uri-bridge/brief-context", headers=H, timeout=20).json()
            due = (ctx.get("last_sent") != today and 7 <= now_il.hour < 11)
            if (due or ctx.get("kick")) and prompt_path.exists():
                log.info("daily brief starting (due=%s kick=%s)", due, bool(ctx.get("kick")))
                prompt = prompt_path.read_text(encoding="utf-8")
                prompt += ("\n\n## GREENOS_CONTEXT (הוזרק אוטומטית)\n```json\n"
                           + json.dumps({"transfers": ctx.get("transfers"),
                                         "plan_pending": ctx.get("plan_pending")},
                                        ensure_ascii=False) + "\n```\n")
                ok, text, _sid = run_claude(prompt, timeout_s=900)
                sent = ok and "BRIEF_SENT ok=true" in (text or "")
                log.info("daily brief finished ok=%s sent=%s tail=%r", ok, sent, (text or "")[-160:])
                # מסמנים גם על כשל — שלא ניכנס ללולאת ריטריי שמייצרת מיילים כפולים/עלות;
                # הכשל נצפה מרחוק דרך last_result ב-brief-context, וריצה חוזרת = kick.
                requests.post(f"{BASE}/api/uri-bridge/brief-status", headers=H,
                              json={"sent_date": today,
                                    "result": f"ok={ok} sent={sent} | {(text or '')[-800:]}"},
                              timeout=15)
        except Exception as e:  # noqa: BLE001
            log.warning("daily brief loop error: %s", e)
        time.sleep(300)


def _heartbeat_loop():
    """thread נפרד — שולח heartbeat כל 60ש בלי קשר ללולאת ה-jobs, כך ש-job ארוך
    (3 דק') לא יגרום ל'גשר לא מחובר' שקרי בקונסולה."""
    while True:
        try:
            requests.post(f"{BASE}/api/uri-bridge/ping", headers=H, timeout=10)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


def main():
    if not KEY:
        log.error("URI_BRIDGE_KEY missing in .env")
        sys.exit(1)
    log.info("uri_bridge up — base=%s model=%s", BASE, MODEL)
    threading.Thread(target=_heartbeat_loop, daemon=True, name="uri-heartbeat").start()
    threading.Thread(target=_daily_brief_loop, daemon=True, name="daily-brief").start()
    while True:
        try:
            r = requests.get(f"{BASE}/api/uri-bridge/jobs", headers=H, timeout=20)
            if r.status_code == 200:
                for job in r.json().get("jobs", []):
                    process(job)
            else:
                log.warning("jobs poll HTTP %s", r.status_code)
                time.sleep(30)
        except Exception as e:  # noqa: BLE001
            log.warning("poll error: %s", e)
            time.sleep(30)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
