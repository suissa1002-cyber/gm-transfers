// GreenOS: מסמן שהתוסף מותקן ומעביר בקשות סנכרון לרקע (מחירי מתחרים ב-/competitors, פאנל זאפ במסך זאפ).
document.documentElement.dataset.gmPriceExt = chrome.runtime.getManifest().version;
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data) return;
  if (e.data.type === "gm-cmp-start")
    chrome.runtime.sendMessage({type: "start", token: e.data.token, api: e.data.api, sources: e.data.sources});
  if (e.data.type === "gm-ext-reload") chrome.runtime.sendMessage({type: "reload"});
  if (e.data.type === "gm-zap-sync")
    chrome.runtime.sendMessage({type: "zap-start", token: e.data.token, key: e.data.key, api: e.data.api});
});
chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "zap-sync-done") window.postMessage({type: "gm-zap-sync-result", res: msg.res}, "*");
});
