"""בחירת הלקחים של אלה לפי השאלה — במקום לשלוח את כל הפלייבוק בכל הודעה.

⚠️ למה (אסי, 23/12/2026): הפלייבוק הגיע ל-1,281 לקחים / 250,000 תווים ונכנס כולו לכל
הודעה. כל שאלה התחילה כמעט בגבול המודל, וברגע שאלה הפעילה כלי (חיפוש מוצר) היא חרגה:
"Prompt is too long" → הלקוח קיבל "יש לי תקלה רגעית". רבע מהמשימות נכשלו.

כללים: לקחים שאסי כתב נכנסים תמיד; השאר לפי קרבה לשאלה ולשיחה; תקרת תווים קבועה,
כך שהפלייבוק יכול לגדול בלי שהפרומפט יגדל. שום לקח לא נמחק."""
import math
import re

MAX_CHARS = 30000        # תקרה לשאלה רגילה (≈ 20K טוקנים)
SAFE_CHARS = 8000        # ניסיון שני אחרי "Prompt is too long"
LEARN_CHARS = 45000      # משימת למידה — צריכה יותר, כדי לא להציע לקח שכבר קיים
FOLLOWUP_CHARS = 6000    # תוספת לשאלת המשך (הסשן כבר מחזיק את הלקחים הראשונים)
ALWAYS_BY = ("קונסולת ניהול", "אסי")     # נכתב ע"י אדם → תמיד

_STOP = set("של על את אני הוא היא זה זו יש אין לי לך לו לה אם כי או גם רק כל עם לא כן מה איך "
            "היי שלום תודה אפשר לקוח כשלקוח שואל יכול צריך אבל אז כבר עוד בלי לפני אחרי".split())


# לקוחות כותבים "אייפון 17 פרו", הלקחים כתובים לרוב "iPhone 17 Pro"
_ALIAS = {"אייפון": "iphone", "איפון": "iphone", "פרו": "pro", "מקס": "max", "אולטרה": "ultra",
          "פלוס": "plus", "סמסונג": "samsung", "גלקסי": "galaxy", "שיאומי": "xiaomi", "רדמי": "redmi",
          "פיקסל": "pixel", "סוני": "sony", "אפל": "apple", "אייפד": "ipad", "פולד": "fold", "פליפ": "flip",
          "אקסבוקס": "xbox", "פלייסטיישן": "playstation", "וואווי": "huawei", "הונור": "honor", "אנקר": "anker"}


def _stem(w: str) -> str:
    """קילוף גס לעברית: תחילית אחת וסיומת רבים/נטייה. לא בלשנות — רק ש'הגלגלים' יפגוש 'גלגל'."""
    if not re.match(r"[א-ת]", w):
        return w
    al = _ALIAS.get(w) or (_ALIAS.get(w[1:]) if w[0] in "הבלמשוכ" else None)
    if al:
        return al
    if len(w) > 3 and w[0] in "הבלמשוכ":
        w = w[1:]
    for suf in ("יות", "ים", "ות", "ה", "ת"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[:-len(suf)]
            break
    return w.translate(str.maketrans("ךםןףץ", "כמנפצ")).replace("יי", "י")


def words(text: str) -> list:
    out = []
    for w in re.findall(r"[א-ת]+|[a-z]+|\d+", (text or "").lower()):
        if w in _STOP or (len(w) < 2 and not w.isdigit()):
            continue
        out.append(_stem(w))
    return out


def always(row: dict) -> bool:
    return str(row.get("by") or "").startswith(ALWAYS_BY)


def select(rows: list, question: str, thread: str = "", max_chars: int = MAX_CHARS) -> list:
    """הלקחים לשאלה הזו, בסדר המקורי. rows = [{lesson, by}]."""
    rows = [r for r in rows if (r.get("lesson") or "").strip()]
    if sum(len(r["lesson"]) + 3 for r in rows) <= max_chars:
        return rows
    toks = [set(words(r["lesson"])) for r in rows]
    df = {}
    for t in toks:
        for w in t:
            df[w] = df.get(w, 0) + 1
    q = {w: 1.0 for w in words(thread)}
    q.update({w: 3.0 for w in words(question)})      # השאלה שוקלת יותר מהשיחה
    n = len(rows)

    def score(i):
        s = sum(q[w] * math.log(1 + n / df[w]) for w in toks[i] if w in q)
        return s / math.sqrt(8 + len(toks[i]))
    sc = [score(i) for i in range(n)]
    # קודם לקחים של אסי (עד חצי מהתקרה), אחריהם לפי ציון; בשוויון — החדש קודם
    order = sorted(range(n), key=lambda i: (-sc[i], -i))
    picked, used = set(), 0
    for cap, pool in ((max_chars // 2, [i for i in order if always(rows[i])]),
                      (max_chars, [i for i in order if sc[i] > 0])):
        for i in pool:
            size = len(rows[i]["lesson"]) + 3
            if i not in picked and used + size <= cap:
                picked.add(i)
                used += size
    return [rows[i] for i in sorted(picked)]


def text(rows: list) -> str:
    return "\n".join(f"- {r['lesson'].strip()}" for r in rows)


def too_long(reason: str) -> bool:
    return "prompt is too long" in (reason or "").lower()
