// רקע: פותח לשונית לכל מקור, מקבל ממנה את המוצרים, שולח ל-GreenOS וסוגר.
const ALLOWED_API = ["https://gm-transfers.onrender.com"];
const TIMEOUT_MS = 300000;   // לשוניות רקע מואטות ע"י כרום — מחסני חשמל לפעמים צריך 2–3 דק׳

async function jobs() { return (await chrome.storage.session.get("jobs")).jobs || {}; }
async function saveJobs(j) { await chrome.storage.session.set({jobs: j}); }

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
    }
  })();
  return true;
});
