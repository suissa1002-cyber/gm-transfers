// רץ על KSP / מחסני חשמל / אייבורי — רק כשהלשונית נפתחה ע"י לחיצת "סנכרן" ב-GreenOS.
// קורא את המוצרים והמחירים כפי שהאתר מציג אותם בדפדפן הזה.
(async () => {
  const job = await chrome.runtime.sendMessage({type: "collector-ready"});
  if (!job) return;
  const badge = document.createElement("div");
  badge.style.cssText = "position:fixed;top:12px;left:12px;z-index:2147483647;background:#12a355;color:#fff;padding:10px 14px;border-radius:10px;font:600 14px system-ui;direction:rtl";
  badge.textContent = "GreenOS: אוסף מחירים…";
  document.documentElement.appendChild(badge);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const num = (s) => { const m = String(s || "").replace(/,/g, "").match(/\d+(\.\d+)?/); return m ? parseFloat(m[0]) : null; };
  await sleep(2500);
  let items = [], empty = false, cut = false;                       // cut = האתר הגביל באמצע; מה שנקרא הוא רק חלק
  try {
    items = job.chain === "ksp" ? await ksp() : job.chain === "ivory" ? ivory() : await payngo();
  } catch (e) { console.warn("gm collect", e); }
  if (!items.length) items = genericDom();
  badge.textContent = `GreenOS: נאספו ${items.length} מוצרים — שולח…`;
  const res = await chrome.runtime.sendMessage({type: "result", items, cut, empty: empty && !items.length, page_url: location.href});
  badge.textContent = res && res.ok ? `GreenOS: ✓ ${res.n} מוצרים נקלטו` : `GreenOS: ✗ ${res && (res.detail || res.error) || "שגיאה"}`;

  async function ksp() {
    const u = new URL(location.href);
    const cat = (u.pathname.match(/\/web\/cat\/([^/?#]+)/) || [])[1];
    const q = u.searchParams.get("q") || u.searchParams.get("search");
    const base = cat ? `/m_action/api/category/${cat}` : `/m_action/api/category/?search=${encodeURIComponent(q || "")}`;
    const out = [];
    for (let p = 1; p <= (job.pages || 40); p++) {
      const r = await fetch(base + (base.includes("?") ? "&" : "?") + "page=" + p, {headers: {Accept: "application/json"}});
      if (!r.ok) { cut = true; break; }              // 429 = האתר מבקש להאט. עוצרים, לא מנסים שוב
      let res; try { res = (await r.json()).result || {}; } catch (e) { cut = true; break; }
      const its = res.items || [];
      if (!its.length) { empty = p === 1; break; }
      for (const it of its) {
        // price = המחיר הרגיל. מחיר המבצע מופיע רק בפריסת התשלומים (תשלום × מספר תשלומים; ביותר מאחד — מעוגל)
        const pay = it.payments || {}, k = pay.max_num_payments_wo_interest || 1;
        const est = pay.estimated_payment ? Math.round(pay.estimated_payment * k) : 0;
        const sale = est && est < it.price - k ? est : null;
        out.push({name: it.name, price: it.price, sale, approx: !!sale && k > 1, oos: !!it.outOfStock, url: "https://ksp.co.il/web/item/" + it.uin});
      }
      if (!res.next) break;
      await sleep(job.full ? 1800 : 400);
    }
    return out;
  }

  function ivory() {                                 // כל תוצאות החיפוש בדף אחד. מפרסמת גם מתי המבצע נגמר
    return [...document.querySelectorAll(".entry-wrapper")].map((c) => {
      const a = c.querySelector('a.product-anchor[href], a[href*="catalog.php?id="]');
      let reg = null, sale = null;
      for (const col of c.querySelectorAll(".pricing-details .pricing-col")) {
        if (/eilat/.test(col.className) || col.querySelector(".eilatprice")) continue;   // מחיר אילת
        const v = num((col.querySelector(".price") || {}).textContent);
        if (v && col.classList.contains("is-sale-price")) sale = v; else if (v && reg === null) reg = v;
      }
      const cd = c.querySelector("[data-current-date]");
      const m = sale && cd && (cd.dataset.currentDate || "").match(/^(\d{4})[\/-](\d\d)[\/-](\d\d)/);
      return {name: ((c.querySelector(".title_product_catalog") || {}).textContent || "").trim(), price: sale || reg,
              was: sale ? reg : null, until: m ? m.slice(1).join("-") : "", url: a ? a.href : "", oos: false};
    }).filter((x) => x.name && x.price);
  }

  function parseMagento(doc) {
    return [...doc.querySelectorAll(".product-item, li.item.product")].map((el) => {
      const a = el.querySelector("a.product-item-link, .product-item-name a, a.product-item-photo, a[href]");
      const pr = el.querySelector('[data-price-type="finalPrice"]') || el.querySelector("[data-price-amount]");
      const price = pr ? num(pr.getAttribute("data-price-amount")) : num((el.querySelector(".price") || {}).textContent);
      const txt = el.textContent || "";
      return {name: (el.querySelector(".product-item-link, .product-item-name") || a || {}).textContent?.trim(),
              price, url: a ? a.href : "", oos: /אזל|לא במלאי|out of stock/i.test(txt) || !!el.querySelector(".stock.unavailable")};
    }).filter((x) => x.name && x.price);
  }

  async function payngo() {
    // תוצאות החיפוש של מחסני חשמל (Fast Simon) מוצגות בתוך shadow DOM של #fast-simon-serp-app
    const root = () => (document.querySelector("#fast-simon-serp-app") || {}).shadowRoot;
    const cards = () => { const r = root(); return r ? [...r.querySelectorAll(".fs-results-product-card")] : []; };
    for (let i = 0; i < 30 && !cards().length; i++) await sleep(500);
    if (job.full) {                                  // לשונית רקע נטענת עם 24 מוצרים בלבד. page=N מציג את כל התוצאות עד דף N
      const total = () => { const m = (((root() || document).querySelector(".fs-pagination-progress-wrapper") || {}).textContent || "").match(/(\d+)\D+(\d+)/); return m ? +m[2] : 0; };
      for (let i = 0; i < 10 && cards().length && !total(); i++) await sleep(500);
      const u = new URL(location.href), n = cards().length;
      if (n && !job.pages && total() > n && !u.searchParams.has("page")) {
        u.searchParams.set("page", String(Math.min(20, Math.ceil(total() / n))));
        location.replace(u.href);
        await new Promise(() => {});                 // הדף נטען מחדש והאיסוף ממשיך שם
      }
      for (let i = 0; !job.pages && i < 60 && cards().length < Math.min(total(), 20 * 24); i++) await sleep(1000);
    }
    if (!root()) cut = true;                         // דף שגיאה (502/500) — לא "אין מוצרים"
    if (!cards().length && root()) empty = /\b0 results|no results|לא נמצאו|אין תוצאות/i.test(root().textContent + document.body.innerText);
    let prev = -1, still = 0;                        // גלילה עד שלא נטענים עוד מוצרים
    for (let i = 0; i < (job.pages ? 2 : 60) && still < 3; i++) {
      still = cards().length === prev ? still + 1 : 0;
      prev = cards().length; window.scrollTo(0, 0); window.scrollTo(0, document.body.scrollHeight); await sleep(1200);
    }
    window.scrollTo(0, 0);
    const out = cards().map((c) => {
      const a = c.querySelector("a[href]");
      const st = (c.querySelector("[class*=stock]") || {}).textContent || "";
      return {name: (c.querySelector(".fs-product-title") || {}).textContent?.trim(),
              price: num((c.querySelector(".fs-serp-price, .price") || {}).textContent),
              was: num((c.querySelector(".fs-compare") || {}).textContent),
              url: a ? a.href.split("?")[0] : "",
              oos: /out of stock|אזל|לא במלאי/i.test(st)};
    }).filter((x) => x.name && x.price);
    if (out.length) return out;
    const alt = parseMagento(document); if (alt.length) cut = false;
    return alt;
  }

  function genericDom() {
    // גיבוי: כל קישור למוצר עם מחיר ₪ בכרטיס שלו
    const out = []; const seen = new Set();
    for (const a of document.querySelectorAll('a[href*="/web/item/"], a.product-item-link')) {
      const card = a.closest("li, article, div[class*=product], div[class*=item]") || a.parentElement;
      const m = (card.textContent || "").match(/([\d,]{3,})\s*₪|₪\s*([\d,]{3,})/);
      if (!m || seen.has(a.href)) continue;
      seen.add(a.href);
      out.push({name: (a.textContent || a.title || "").trim(), price: num(m[1] || m[2]), url: a.href, oos: /אזל/.test(card.textContent)});
    }
    return out.filter((x) => x.name);
  }
})();
