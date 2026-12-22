// רקע: (1) מחירי מתחרים — פותח לשונית לכל מקור, מקבל ממנה את המוצרים, שולח ל-GreenOS וסוגר.
//       (2) פאנל זאפ — לחיצה ב-GreenOS או אוטומטית כל 6 שעות: לשונית של sa.zap.co.il → zap_collect.js → GreenOS.
const ALLOWED_API = ["https://gm-transfers.onrender.com"];
const TIMEOUT_MS = 300000;   // לשוניות רקע מואטות ע"י כרום — מחסני חשמל לפעמים צריך 2–3 דק׳
const ZAP_URL = "https://sa.zap.co.il/Products/Index";
const ZAP_EVERY_MIN = 360;

async function jobs() { return (await chrome.storage.session.get("jobs")).jobs || {}; }
async function saveJobs(j) { await chrome.storage.session.set({jobs: j}); }
async function zjobs() { return (await chrome.storage.session.get("zjobs")).zjobs || {}; }
async function saveZ(j) { await chrome.storage.session.set({zjobs: j}); }

async function zapOpen(job, active, timeoutMs) {
  const tab = await chrome.tabs.create({url: ZAP_URL, active});
  const z = await zjobs(); z[tab.id] = {...job, started: Date.now()}; await saveZ(z);
  setTimeout(async () => {
    const zz = await zjobs();
    if (zz[tab.id]) { delete zz[tab.id]; await saveZ(zz); if (job.mode === "daily") chrome.tabs.remove(tab.id).catch(() => {}); }
  }, timeoutMs);
}
async function zapPost(job, payload) {
  try {
    const r = await fetch(job.api + "/api/zap/panel-ingest", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({token: job.token || "", key: job.key || "", mode: job.mode, ...payload})});
    return await r.json();
  } catch (e) { return {ok: false, error: String(e)}; }
}
function notify(id, title, msg) {
  try { chrome.notifications.create(id, {type: "basic", iconUrl: "icon.png", title, message: msg}); } catch (e) {}
}

chrome.alarms.create("zap-sync", {periodInMinutes: ZAP_EVERY_MIN, delayInMinutes: 2});
chrome.alarms.onAlarm.addListener(async (a) => {
  if (a.name !== "zap-sync") return;
  const {zapKey, zapApi, zapOkAt} = await chrome.storage.local.get(["zapKey", "zapApi", "zapOkAt"]);
  if (!zapKey || !ALLOWED_API.includes(zapApi)) return;
  if (zapOkAt && Date.now() - zapOkAt < (ZAP_EVERY_MIN - 20) * 60000) return;
  const z = await zjobs(); if (Object.values(z).some(j => Date.now() - j.started < 600000)) return;
  zapOpen({api: zapApi, key: zapKey, mode: "daily"}, false, 180000);
});
chrome.notifications && chrome.notifications.onClicked.addListener(async (id) => {
  if (id !== "zap-login") return;
  const {zapKey, zapApi} = await chrome.storage.local.get(["zapKey", "zapApi"]);
  if (zapKey) zapOpen({api: zapApi, key: zapKey, mode: "manual"}, true, 900000);
});

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    if (msg.type === "start") {
      if (!ALLOWED_API.includes(msg.api)) return reply({ok: false});
      const j = await jobs();
      for (const s of msg.sources || []) {
        const tab = await chrome.tabs.create({url: s.url, active: false});
        j[tab.id] = {token: msg.token, api: msg.api, source_id: s.id, chain: s.chain, started: Date.now()};
        setTimeout(async () => {           // לשונית שלא דיווחה — נסגרת, בלי לשלוח כלום (לא מוחקים נתונים קיימים)
          const jj = await jobs();
          if (jj[tab.id]) { delete jj[tab.id]; await saveJobs(jj); chrome.tabs.remove(tab.id).catch(() => {}); }
        }, TIMEOUT_MS);
      }
      await saveJobs(j);
      return reply({ok: true});
    }
    if (msg.type === "reload") {           // "עדכן עכשיו" ב-GreenOS — טוען מחדש את קבצי התוסף מהתיקייה
      reply({ok: true}); return chrome.runtime.reload();
    }
    if (msg.type === "collector-ready") {
      const j = await jobs();
      return reply(j[sender.tab && sender.tab.id] || null);
    }
    if (msg.type === "result") {
      const j = await jobs();
      const job = j[sender.tab.id];
      if (!job) return reply({ok: false});
      let res;
      try {
        const r = await fetch(job.api + "/api/competitors/ingest", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({token: job.token, source_id: job.source_id, items: msg.items, page_url: msg.page_url})});
        res = await r.json();
      } catch (e) { res = {ok: false, error: String(e)}; }
      delete j[sender.tab.id]; await saveJobs(j);
      reply(res);
      setTimeout(() => chrome.tabs.remove(sender.tab.id).catch(() => {}), 1500);
      return;
    }
    // ── פאנל זאפ ──
    if (msg.type === "zap-start") {
      if (!ALLOWED_API.includes(msg.api) || !msg.token) return reply({ok: false});
      await chrome.storage.local.set({zapKey: msg.key || "", zapApi: msg.api});
      await zapOpen({api: msg.api, token: msg.token, key: msg.key, mode: "manual", origin: sender.tab && sender.tab.id}, true, 900000);
      return reply({ok: true});
    }
    if (msg.type === "zap-ready") {
      const z = await zjobs();
      return reply(z[sender.tab && sender.tab.id] || null);
    }
    if (msg.type === "zap-login-needed") {
      const z = await zjobs(), job = z[sender.tab.id];
      reply({ok: true});
      if (job && job.mode === "daily") {     // אוטומטי ואין חיבור — לא משאירים לשונית; מתריעים
        delete z[sender.tab.id]; await saveZ(z);
        await zapPost(job, {error: "צריך להתחבר מחדש לפאנל זאפ"});
        chrome.tabs.remove(sender.tab.id).catch(() => {});
        notify("zap-login", "GreenOS · סנכרון זאפ", "החיבור לפאנל זאפ פג. לחץ כאן כדי להתחבר — הסנכרון ימשיך לבד.");
      }
      return;
    }
    if (msg.type === "zap-result") {
      const z = await zjobs(), job = z[sender.tab.id];
      if (!job) return reply({ok: false, error: "אין עבודת סנכרון ללשונית הזו"});
      const res = await zapPost(job, msg.error ? {error: msg.error} : {products: msg.products, clicks: msg.clicks,
                                                    period_from: msg.period_from, period_to: msg.period_to});
      delete z[sender.tab.id]; await saveZ(z);
      if (res && res.ok) await chrome.storage.local.set({zapOkAt: Date.now()});
      reply(res);
      if (job.origin) chrome.tabs.sendMessage(job.origin, {type: "zap-sync-done", res}).catch(() => {});
      if (res && res.ok) setTimeout(() => chrome.tabs.remove(sender.tab.id).catch(() => {}), job.mode === "daily" ? 500 : 3500);
    }
  })();
  return true;
});
