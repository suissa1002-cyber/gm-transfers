"""
🔄 סנכרון מחיר+מלאי מול המילטון (anker-il.co.il / mi-il.co.il — אותה פלטפורמה).

סוכם עם המילטון: מוצרי "בית לקוח" שלהם אצלנו מסונכרנים למחיר ולמלאי שבאתר שלהם.
גל ראשון (14/12/2026): 8 שואבים רובוטיים eufy. ההרחבה = רק לסמן מוצר חדש ב-meta,
בלי לשנות קוד:
    _supplier=hamilton · _hamilton_barcode=<מק"ט המילטון> · _hamilton_url=<דף המוצר אצלם>

איך: GET אחד של /all-products לכל אתר (~0.5MB, כל הקטלוג בכרטיסים) →
barcode → מחיר נוכחי, מחיר מחוק (del), במלאי/אזל. מוצר שלא נמצא בכרטיסים →
fallback לדף המוצר עצמו. מעדכן ב-WC רק כשיש הבדל.

הגנות:
- מחיר שלא נקרא / 0 → לא נוגעים.
- קפיצת מחיר מעל 40% → לא מעדכנים, התראה לאדמין (טעות הקלדה אצלם / פרסור שבור).
- מוצר שנעלם מהאתר שלהם (404) → אזל מהמלאי + התראה.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from urllib.parse import urlparse

import requests

log = logging.getLogger("hamilton_sync")

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) GreenMobile-sync"}
TAG_BEIT_LAKOACH = 3630
MAX_JUMP = 0.40

_CUBE = re.compile(r'(?=<div class="[^"]*product-cube)')
_BARCODE = re.compile(r'data-barcode="(\d+)"')
_SITE_PRICE = re.compile(r'class="site-price">\s*([\d,]+)\s*₪')
_DEL_CARD = re.compile(r'class="del[^"]*">\s*([\d,]+)\s*₪')
_PAGE_PRICE = re.compile(r'single-price[^"]*">\s*<span class="price">\s*([\d,]+)\s*₪')
_PAGE_DEL = re.compile(r'<span class="del">\s*([\d,]+)\s*₪')


def _num(s):
    try:
        return int(round(float(str(s).replace(",", "").strip())))
    except (TypeError, ValueError):
        return None


def parse_cards(html: str) -> dict:
    """barcode → {price, was, in_stock} מכל כרטיסי המוצר בעמוד."""
    out = {}
    for c in _CUBE.split(html)[1:]:
        m = _BARCODE.search(c)
        if not m or m.group(1) in out:
            continue
        # הכרטיס נגמר לפני הכרטיס הבא — אבל לא לגלוש לבלוק ההשוואה
        body = c[:6000]
        p = _SITE_PRICE.search(body)
        d = _DEL_CARD.search(body)
        out[m.group(1)] = {
            "price": _num(p.group(1)) if p else None,
            "was": _num(d.group(1)) if d else None,
            "in_stock": "Out_of_stock" not in body,
        }
    return out


def parse_product_page(html: str) -> dict | None:
    i = html.find('<h1')
    if i < 0:
        return None
    body = html[i:i + 6000]
    p = _PAGE_PRICE.search(body)
    d = _PAGE_DEL.search(body)
    return {"price": _num(p.group(1)) if p else None,
            "was": _num(d.group(1)) if d else None,
            "in_stock": "Out_of_stock" not in body and "addToCart(" in body}


def _known_ids() -> list:
    try:
        import db as _db
        return [int(x) for x in json.loads(_db.setting_get("hamilton_ids") or "[]")]
    except Exception:  # noqa: BLE001
        return []


def _save_known_ids(ids):
    try:
        import db as _db
        _db.setting_set("hamilton_ids", json.dumps(sorted(set(ids))), "hamilton_sync")
    except Exception:  # noqa: BLE001
        pass


def _wc_list(base, auth):
    """כל מוצרי המילטון (כל סטטוס) שמסומנים _supplier=hamilton: המתויגים 'בית לקוח'
    + מי שהתג הוסר ממנו כי יש לנו מלאי בקופה (נשמרים ב-hamilton_ids, אחרת היו נעלמים)."""
    out, seen, page = [], set(), 1
    def _take(batch):
        for p in batch:
            meta = {m["key"]: m["value"] for m in p.get("meta_data") or []}
            if p["id"] not in seen and meta.get("_supplier") == "hamilton" and meta.get("_hamilton_barcode"):
                seen.add(p["id"]); out.append((p, meta))
    while True:
        r = requests.get(f"{base}/wp-json/wc/v3/products", auth=auth, timeout=60, params={
            "tag": TAG_BEIT_LAKOACH, "per_page": 100, "page": page, "status": "any"})
        r.raise_for_status()
        batch = r.json() or []
        _take(batch)
        if len(batch) < 100:
            break
        page += 1
    extra = [i for i in _known_ids() if i not in seen]
    for i in range(0, len(extra), 100):
        r = requests.get(f"{base}/wp-json/wc/v3/products", auth=auth, timeout=60, params={
            "include": ",".join(map(str, extra[i:i + 100])), "per_page": 100, "status": "any"})
        if r.ok:
            _take(r.json() or [])
    return out


def run(alert=None, dry=False, use_competitors=True, pos_stock=None) -> dict:
    """ריצה אחת. alert(text) — התראת טלגרם (אופציונלי).
    pos_stock(sku) → כמות בסניפים הפיזיים (או None אם לא ידוע). כלל אסי 15/12/2026:
    יש לנו מלאי בקופה → מוצר רגיל (התג 'בית לקוח' מוסר → איסוף+אקספרס חוזרים, המלאי
    שלנו קובע); אזל אצלנו → חוזר להיות בית לקוח (תג + מלאי לפי המילטון)."""
    base = os.getenv("WC_STORE_URL", "").rstrip("/")
    auth = (os.getenv("WC_CONSUMER_KEY", ""), os.getenv("WC_CONSUMER_SECRET", ""))
    if not (base and auth[0]):
        return {"ok": False, "error": "no WC creds"}
    items = _wc_list(base, auth)
    if not items:
        return {"ok": True, "checked": 0, "changed": []}
    if not dry:
        _save_known_ids([p["id"] for p, _ in items] + _known_ids())

    cards = {}
    for origin in {f"{urlparse(m['_hamilton_url']).scheme}://{urlparse(m['_hamilton_url']).netloc}"
                   for _, m in items if m.get("_hamilton_url")}:
        try:
            r = requests.get(f"{origin}/all-products", headers=UA, timeout=60)
            if r.ok:
                cards.update(parse_cards(r.text))
        except Exception as e:  # noqa: BLE001
            log.warning("hamilton all-products %s: %s", origin, e)

    changed, warnings, calc = [], [], []
    approved = {}
    try:
        import db as _db0
        approved = {k: float(v) for k, v in json.loads(_db0.setting_get("cmp_approved") or "{}").items()}
    except Exception:  # noqa: BLE001
        pass
    for p, meta in items:
        bc = str(meta["_hamilton_barcode"])
        src = cards.get(bc)
        if src is None and meta.get("_hamilton_url"):
            try:
                r = requests.get(meta["_hamilton_url"], headers=UA, timeout=45)
                if r.status_code == 404:
                    src = {"price": None, "was": None, "in_stock": False, "gone": True}
                elif r.ok:
                    src = parse_product_page(r.text)
            except Exception as e:  # noqa: BLE001
                log.warning("hamilton page %s: %s", bc, e)
        if not src:
            warnings.append(f"{p['name'][:45]} — לא נקרא מהמילטון ({bc})")
            continue

        upd = {}
        tags = [t["id"] for t in (p.get("tags") or [])]
        tagged = TAG_BEIT_LAKOACH in tags
        ours = None                                  # כמות בקופה שלנו (None = לא מקושר/לא ידוע)
        if pos_stock and (p.get("sku") or "").strip():
            try:
                ours = pos_stock(p["sku"].strip())
            except Exception as e:  # noqa: BLE001
                log.warning("pos stock %s: %s", p["sku"], e)
        own_line = None
        if ours is not None and ours > 0:
            want_stock = "instock"
            if tagged:
                upd["tags"] = [{"id": t} for t in tags if t != TAG_BEIT_LAKOACH]
                own_line = f"🏬 יש מלאי בקופה ({int(ours)}) → מוצר רגיל (איסוף+אקספרס)"
        else:
            want_stock = "instock" if src["in_stock"] else "outofstock"
            if ours is not None and not tagged:
                upd["tags"] = [{"id": t} for t in tags] + [{"id": TAG_BEIT_LAKOACH}]
                own_line = "📦 אזל בקופה → בית לקוח (משלוח רגיל ממלאי המילטון)"
        if p.get("stock_status") != want_stock:
            upd["stock_status"] = want_stock
        price, was = src.get("price"), src.get("was")
        # 💲 כלל התמחור (14/12/2026): הנמוך מבין KSP/מחסני חשמל −1%; אין אצלם → המילטון −1%.
        # בלי GreenOS (ריצה מקומית) / בלי נתוני מתחרים → המילטון −1%.
        tgt = {"price": math.floor(price * 0.99) if price else None, "basis": "hamilton", "chains": {}}
        if price and use_competitors:
            try:
                import competitor_prices as _cp
                tgt = _cp.target_price(p["id"], p["name"], price)
            except Exception as e:  # noqa: BLE001
                log.warning("competitor price %s: %s", p["id"], e)
        calc.append({"id": p["id"], "name": p["name"], "hamilton": price, "hamilton_was": was,
                     "target": tgt.get("price"), "basis": tgt.get("basis"),
                     "chains": {k: {kk: v.get(kk) for kk in ("state", "price", "name", "url", "manual")}
                                for k, v in (tgt.get("chains") or {}).items()},
                     "in_stock": src["in_stock"]})
        target = tgt.get("price")
        # 🚨 התראות חריגות לעמוד /competitors (אסי 15/12/2026): פופ-אפ עם אישור/"לא תואם"
        alerts = []
        if target and price and tgt.get("basis") == "competitor":
            r_ = target / price
            if r_ < 0.75:
                alerts.append({"kind": "cheap", "text": f"המתחרה זול ב-{round((1 - r_) * 100)}% מהמילטון — אולי מוצר אחר"})
            elif r_ > 1.02:
                alerts.append({"kind": "dear", "text": f"המחיר שלנו יעלה מעל המילטון (₪{target} מול ₪{price}) — לבדוק התאמה"})
        blocked = False
        if target:
            cur = _num(p.get("sale_price")) or _num(p.get("regular_price"))
            if cur and abs(target - cur) / cur > MAX_JUMP and approved.get(str(p["id"])) != target:
                blocked = True
                alerts.append({"kind": "blocked", "text": f"קפיצת מחיר ₪{cur}→₪{target} נעצרה — לא עודכן עד אישור"})
        calc[-1]["alerts"] = alerts
        calc[-1]["current"] = _num(p.get("sale_price")) or _num(p.get("regular_price"))
        if target:
            if blocked:
                warnings.append(f"{p['name'][:45]} — קפיצת מחיר חשודה ₪{cur}→₪{target}, לא עודכן (לבדוק התאמה ב-/competitors)")
            else:
                # מחיר מחוק = המחיר הרשמי של המילטון (המחוק שלהם אם יש), כשהמחיר שלנו נמוך ממנו
                ref = max(x for x in (was, price) if x)
                reg, sale = (str(ref), str(target)) if target < ref else (str(target), "")
                if (_num(p.get("regular_price")), _num(p.get("sale_price"))) != (_num(reg), _num(sale)):
                    upd["regular_price"], upd["sale_price"] = reg, sale
        if src.get("gone"):
            warnings.append(f"{p['name'][:45]} — הדף אצל המילטון נעלם (404) → אזל")
        if not upd:
            continue
        line = f"{p['name'][:50]}: " + ", ".join(
            ([f"₪{_num(p.get('price'))}→₪{target}"
              + (" (מתחרים)" if tgt.get("basis") == "competitor" else " (המילטון −1%)")] if "regular_price" in upd else [])
            + ([("✅ חזר למלאי" if want_stock == "instock" else "⛔ אזל")] if "stock_status" in upd else [])
            + ([own_line] if own_line else []))
        changed.append(line)
        if not dry:
            r = requests.put(f"{base}/wp-json/wc/v3/products/{p['id']}", auth=auth, json=upd, timeout=60)
            if not r.ok:
                warnings.append(f"{p['name'][:45]} — עדכון WC נכשל {r.status_code}")
        log.info("hamilton sync %s %s", p["id"], upd)

    if alert and (changed or warnings) and not dry:
        msg = "🔄 <b>סנכרון המילטון</b>\n" + "\n".join("• " + c for c in changed)
        if warnings:
            msg += "\n⚠️ " + "\n⚠️ ".join(warnings)
        try:
            alert(msg)
        except Exception:  # noqa: BLE001
            pass
    if use_competitors and not dry:
        try:
            import db as _db
            _db.setting_set("cmp_last_calc", json.dumps({"ts": time.time(), "rows": calc}, ensure_ascii=False), "hamilton_sync")
        except Exception as e:  # noqa: BLE001
            log.warning("cmp_last_calc save: %s", e)
    return {"ok": True, "checked": len(items), "cards": len(cards),
            "changed": changed, "warnings": warnings, "calc": calc}


if __name__ == "__main__":
    import sys
    from pathlib import Path
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        os.environ.setdefault("WC_STORE_URL", "https://greenmobile.co.il")
    except ImportError:
        pass
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(run(dry="--apply" not in sys.argv, use_competitors=False), ensure_ascii=False, indent=1))
