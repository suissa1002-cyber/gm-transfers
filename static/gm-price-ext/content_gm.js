// GreenOS /competitors: מסמן שהתוסף מותקן ומעביר את בקשת הסנכרון לרקע.
document.documentElement.dataset.gmPriceExt = chrome.runtime.getManifest().version;
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || e.data.type !== "gm-cmp-start") return;
  chrome.runtime.sendMessage({type: "start", token: e.data.token, api: e.data.api, sources: e.data.sources});
});
window.addEventListener("message", (e) => {
  if (e.source === window && e.data && e.data.type === "gm-ext-reload") chrome.runtime.sendMessage({type: "reload"});
});
