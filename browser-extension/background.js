// AM Downloader bridge — sends downloads to the desktop app.
//
// The app listens on 127.0.0.1 only and requires a pairing token, which the user copies from
// AM Downloader > Settings > Pairing token. Nothing here can reach the app without it.

const DEFAULTS = { token: "", port: 47823, intercept: true, enabled: true };

async function settings() {
  return { ...DEFAULTS, ...(await chrome.storage.sync.get(DEFAULTS)) };
}

async function send(url, referer) {
  const { token, port } = await settings();
  if (!token) return { ok: false, error: "not paired" };
  try {
    const response = await fetch(`http://127.0.0.1:${port}/add`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-AMDL-Token": token },
      body: JSON.stringify({ url, referer })
    });
    return await response.json();
  } catch (error) {
    return { ok: false, error: String(error) };
  }
}

function badge(text, color) {
  chrome.action.setBadgeText({ text });
  if (color) chrome.action.setBadgeBackgroundColor({ color });
}

// Take over new downloads when interception is on.
chrome.downloads.onCreated.addListener(async (item) => {
  const config = await settings();
  if (!config.enabled || !config.intercept) return;
  if (!/^https?:/i.test(item.url)) return;          // never touch blob:, data:, file:
  if (/^https?:\/\/(127\.0\.0\.1|localhost)/i.test(item.url)) return; // our own API

  const result = await send(item.url, item.referrer || null);
  if (result && result.ok) {
    // The POST is async; a tiny file can finish while it is in flight. Never cancel a download
    // that already completed, and only erase the browser entry we actually cancelled.
    let active = false;
    try {
      const found = await chrome.downloads.search({ id: item.id });
      active = found.length > 0 && found[0].state === "in_progress";
    } catch (_) { /* leave the browser copy alone */ }
    if (active) {
      try { await chrome.downloads.cancel(item.id); } catch (_) { /* already gone */ }
      try { await chrome.downloads.erase({ id: item.id }); } catch (_) { /* best effort */ }
    }
    badge("✓", "#2f6b4f");
  } else {
    badge("!", "#9b3b34");
    chrome.notifications.create({
      type: "basic",
      iconUrl: "icon128.png",
      title: "AM Downloader did not accept the download",
      message: (result && result.error) || "Check the app is running and paired."
    });
  }
});

// Right-click a link -> send it, regardless of the interception setting.
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "amdl-send",
    title: "Download with AM Downloader",
    contexts: ["link", "image", "video", "audio"]
  });
});

chrome.contextMenus.onClicked.addListener(async (info) => {
  if (info.menuItemId !== "amdl-send") return;
  const url = info.linkUrl || info.srcUrl;
  if (!url) return;
  const result = await send(url, info.pageUrl || null);
  badge(result && result.ok ? "✓" : "!", result && result.ok ? "#2f6b4f" : "#9b3b34");
});
