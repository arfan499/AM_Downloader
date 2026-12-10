// AM Downloader bridge — sends downloads to the desktop app.
//
// The app listens on 127.0.0.1 only and requires a pairing token, which the user copies from
// AM Downloader > Settings > Pairing token. Nothing here can reach the app without it.
//
// The capture-rule logic (which file types the app takes over) lives in capture.js as pure
// functions so it can be unit-tested without a browser; this file only wires those decisions
// to chrome.* APIs.

importScripts("capture.js");

const DEFAULTS = { token: "", port: 47823, enabled: true };

// Read settings and fold them into one effective config. "capture" is the new per-type model;
// normalizeCapture migrates the legacy "intercept" boolean so a user who had turned
// interception off stays off after this update.
async function settings() {
  const base = await chrome.storage.sync.get(DEFAULTS);
  const stored = await chrome.storage.sync.get(["capture", "intercept"]);
  base.capture = AMDLCapture.normalizeCapture(stored.capture, stored.intercept);
  return base;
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

// Hand one download to the app and only then touch the browser's copy.
// The ordering guarantee is the whole point of this function: /add must have returned
// success BEFORE the browser download is cancelled, so a dead app or a wrong token never
// loses the file — the browser keeps downloading it as if the extension were not there.
async function takeOver(url, referer, downloadId) {
  const result = await send(url, referer);
  if (result && result.ok) {
    // The POST is async; a tiny file can finish while it is in flight. Never cancel a download
    // that already completed, and only erase the browser entry we actually cancelled.
    let active = false;
    if (downloadId !== undefined && downloadId !== null) {
      try {
        const found = await chrome.downloads.search({ id: downloadId });
        active = found.length > 0 && found[0].state === "in_progress";
      } catch (_) { /* leave the browser copy alone */ }
      if (active) {
        try { await chrome.downloads.cancel(downloadId); } catch (_) { /* already gone */ }
        try { await chrome.downloads.erase({ id: downloadId }); } catch (_) { /* best effort */ }
      }
    }
    badge("✓", "#2f6b4f");
    return true;
  }
  badge("!", "#9b3b34");
  chrome.notifications.create({
    type: "basic",
    iconUrl: "icon128.png",
    title: "AM Downloader did not accept the download",
    message: (result && result.error) || "Check the app is running and paired."
  });
  return false;
}

// An "ask" rule: leave the download running in the browser and offer a choice. If the service
// worker is recycled while the notification is up, the button handler recovers the download
// from chrome.downloads by id, so no in-memory state is trusted.
function askUser(item) {
  chrome.notifications.create(`amdl-ask-${item.id}`, {
    type: "basic",
    iconUrl: "icon128.png",
    title: "AM Downloader found a file",
    message: `${item.filename || item.url}\nTake it with AM Downloader?`,
    buttons: [{ title: "Download with AM Downloader" }, { title: "Keep in browser" }]
  });
}

// Recover a download by id and hand it over. Shared by the ask-notification button and body
// click, because the service worker may have been recycled between the two events.
async function takeById(downloadId) {
  let item = null;
  try {
    const found = await chrome.downloads.search({ id: downloadId });
    item = found.length > 0 ? found[0] : null;
  } catch (_) { return; }
  if (!item || !/^https?:/i.test(item.url)) return;  // vanished, or not ours to take
  await takeOver(item.url, item.referrer || null, item.id);
}

chrome.notifications.onButtonClicked.addListener(async (notificationId, buttonIndex) => {
  if (!notificationId.startsWith("amdl-ask-")) return;
  chrome.notifications.clear(notificationId);
  if (buttonIndex !== 0) return;                     // "Keep in browser", or dismissed
  const downloadId = Number(notificationId.slice("amdl-ask-".length));
  if (!Number.isInteger(downloadId)) return;
  await takeById(downloadId);
});

// Clicking the notification body is the same as pressing its first button.
chrome.notifications.onClicked.addListener(async (notificationId) => {
  if (!notificationId.startsWith("amdl-ask-")) return;
  chrome.notifications.clear(notificationId);
  const downloadId = Number(notificationId.slice("amdl-ask-".length));
  if (Number.isInteger(downloadId)) await takeById(downloadId);
});

// Take over new downloads according to the capture rules.
chrome.downloads.onCreated.addListener(async (item) => {
  const config = await settings();
  if (!config.enabled) return;
  if (!/^https?:/i.test(item.url)) return;          // never touch blob:, data:, file:
  if (/^https?:\/\/(127\.0\.0\.1|localhost)/i.test(item.url)) return; // our own API

  const decision = AMDLCapture.decide(item.filename, item.url, config.capture, {
    // The manifest carries the "notifications" permission, so ask is available; this flag
    // exists because capture.js documents the fallback if it ever is not.
    canAsk: typeof chrome.notifications !== "undefined"
      && typeof chrome.notifications.create === "function"
  });

  if (decision.decision === "browser") return;       // unlisted types, off mode, rule "browser"
  if (decision.decision === "ask") { askUser(item); return; }
  await takeOver(item.url, item.referrer || null, item.id);
});

// Right-click a link -> send it, regardless of the capture rules (explicit user request).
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
