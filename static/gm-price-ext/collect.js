// רץ על KSP / מחסני חשמל — רק כשהלשונית נפתחה ע"י לחיצת "סנכרן" ב-GreenOS.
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
  let items = [];
  try {
    items = job.chain === "ksp" ? await ksp() : await payngo();
  } catch (e) { console.warn("gm collect", e); }
  if (!items.length) items = genericDom();
  badge.textContent = `GreenOS: נאספו ${items.length} מוצרים — שולח…`;
  const res = await chrome.runtime.sendMessage({type: "result", items, page_url: location.href});
  badge.textContent = res && res.ok ? `GreenOS: ✓ ${res.n} מוצרים נקלטו` : `GreenOS: ✗ ${res && (res.detail || res.error) || "שגיאה"}`;

  async function ksp() {
    const u = new URL(location.href);
    const cat = (u.pathname.match(/\/web\/cat\/([^/?#]+)/) || [])[1];
    const q = u.searchParams.get("q") || u.searchParams.get("search");
    const base = cat ? `/m_action/api/category/${cat}` : `/m_action/api/category/?search=${encodeURIComponent(q || "")}`;
    const out = [];
    for (let p = 1; p <= 40; p++) {
      const r = await fetch(base + (base.includes("?") ? "&" : "?") + "page=" + p, {headers: {Accept: "application/json"}});
      if (!r.ok) break;
      let res; try { res = (await r.json()).result || {}; } catch (e) { break; }
      const its = res.items || [];
      if (!its.length) break;
      for (const it of its) out.push({name: it.name, price: it.price, oos: !!it.outOfStock, url: "https://ksp.co.il/web/item/" + it.uin});
      if (!res.next) break;
      await sleep(400);
    }
    return out;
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
    const seen = new Set(); const out = [];
    const add = (arr) => { let n = 0; for (const x of arr) if (!seen.has(x.url || x.name)) { seen.add(x.url || x.name); out.push(x); n++; } return n; };
    add(parseMagento(document));
    for (let p = 2; p <= 30; p++) {
      const u = new URL(location.href); u.searchParams.set("p", p);
      const r = await fetch(u.toString(), {credentials: "include"});
      if (!r.ok) break;
      const doc = new DOMParser().parseFromString(await r.text(), "text/html");
      if (!add(parseMagento(doc))) break;
      await sleep(500);
    }
    return out;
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
