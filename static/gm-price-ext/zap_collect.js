// פאנל הסוחר של זאפ (sa.zap.co.il): כשיש עבודת סנכרון ללשונית הזו — אוסף את "המוצרים שלי ב-zap"
// (שיוך לדגם לכל מוצר) + דו"ח הכניסות מהחיוב האחרון (קליקים לכל מוצר) ושולח לרקע → GreenOS.
// ⚠️ לא נוגע בשום הגדרה בפאנל — קריאה בלבד. כניסה (טלפון + SMS + reCAPTCHA) = רק המשתמש.
(async () => {
  const job = await chrome.runtime.sendMessage({type: "zap-ready"});
  if (!job) return;
  const banner = (html, color) => {
    let b = document.getElementById("gm-zap-banner");
    if (!b) { b = document.createElement("div"); b.id = "gm-zap-banner"; document.documentElement.appendChild(b); }
    b.style.cssText = `position:fixed;top:0;left:0;right:0;z-index:2147483647;direction:rtl;font:600 15px Arial;
      padding:12px 18px;color:#fff;background:${color || "#1a7f45"};box-shadow:0 2px 10px rgba(0,0,0,.25);text-align:center`;
    b.innerHTML = html;
  };
  const loggedIn = !!document.querySelector('a[href*="/Login/Logout"], a[href*="Logout"]');
  const onIndex = location.pathname.toLowerCase().startsWith("/products/index");
  if (!loggedIn) {
    chrome.runtime.sendMessage({type: "zap-login-needed"});
    banner("🔐 GreenOS: התחבר לפאנל זאפ (טלפון + קוד SMS). אחרי הכניסה הסנכרון ימשיך לבד — אל תסגור את הלשונית.", "#b45309");
    return;
  }
  if (!onIndex) { location.href = "/Products/Index"; return; }
  banner("⏳ GreenOS מסנכרן את נתוני הפאנל (מוצרים + קליקים)… אל תסגור את הלשונית");
  try {
    const sogs = [...document.querySelectorAll("td.sogRabim")].map(t => [t.dataset.sogname, t.textContent.trim()]);
    if (!sogs.length) throw new Error("לא נמצאו קטגוריות בדף 'המוצרים שלי'");
    const products = [];
    for (const [s, label] of sogs) {
      const j = await fetch("/Products/GetProductsBySog?iSogRabim=" + encodeURIComponent(s),
                            {method: "POST", credentials: "include"}).then(r => r.json());
      for (const o of (j.aaData || [])) {
        const ml = (o.ModelLink && o.ModelLink !== "null") ? String(o.ModelLink) : "";
        products.push({pid: String(o.PCode || "").replace("bh-", ""),
                       modelid: (ml.match(/>(\d+)</) || ml.match(/modelid=(\d+)/i) || [, ""])[1],
                       zap_name: String(o.ZapModelName || "").replace(/<[^>]+>/g, "").slice(0, 160),
                       price: o.TotalPrice, sog: label});
      }
    }
    const q = "sEcho=1&iColumns=5&sColumns=%2C%2C%2C%2C&iDisplayStart=0&iDisplayLength=20000&mDataProp_0=theDate&mDataProp_1=modelID" +
              "&mDataProp_2=sogYahid&mDataProp_3=modelName&mDataProp_4=prodLink&sSearch=&bRegex=false&iSortCol_0=0&sSortDir_0=asc&iSortingCols=1";
    const cj = await fetch("/Reports/GetLastBillReport?" + q, {credentials: "include"}).then(r => r.json());
    const C = cj.aaData || [], clicks = {};
    const key = d => { const [dd, mm, yy] = String(d).split(" ")[0].split("/"); return yy + mm + dd; };
    let lo = "", hi = "";
    for (const c of C) {
      const m = String(c.prodLink || "").match(/greenmobile\.co\.il\/(?:product\/)?([^\/'"?#\s]+)/);
      let sl = m ? m[1] : ""; try { sl = decodeURIComponent(sl); } catch (e) {}
      const k = sl || ("NAME:" + String(c.modelName || "").slice(0, 40));
      clicks[k] = (clicks[k] || 0) + 1;
      const d = String(c.theDate || "").split(" ")[0];
      if (d && (!lo || key(d) < key(lo))) lo = d;
      if (d && (!hi || key(d) > key(hi))) hi = d;
    }
    const res = await chrome.runtime.sendMessage({type: "zap-result", products, clicks, period_from: lo, period_to: hi});
    if (res && res.ok) banner(`✓ סונכרן ל-GreenOS: ${res.products} מוצרים · ${res.clicks || 0} קליקים. הלשונית תיסגר.`);
    else banner("⚠️ הסנכרון נכשל: " + ((res && (res.error || res.detail)) || "שגיאה"), "#b91c1c");
  } catch (e) {
    chrome.runtime.sendMessage({type: "zap-result", error: String(e && e.message || e)});
    banner("⚠️ הסנכרון נכשל: " + String(e && e.message || e), "#b91c1c");
  }
})();
