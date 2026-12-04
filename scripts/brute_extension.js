// Brute test for browser-extension/background.js without a browser.
// Mocks the Chrome APIs and fetch, then drives the real listener code 200+ times.

const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const file = path.join(__dirname, "..", "browser-extension", "background.js");
const code = fs.readFileSync(file, "utf8");

let store = { token: "test-token", port: 47823, intercept: true, enabled: true };
let fetches = [], cancels = [], erases = [], badges = [], notices = [];
let menuCreate = null, menuClick = null, onCreated = null, onInstalled = null;

let searchImpl = async () => [{ state: "in_progress" }];
let fetchImpl = async () => ({ json: async () => ({ ok: true }) });

const chrome = {
  storage: { sync: { get: async () => store, set: async (v) => { store = { ...store, ...v }; } } },
  downloads: {
    onCreated: { addListener: (fn) => { onCreated = fn; } },
    cancel: async (id) => { cancels.push(id); },
    erase: async (q) => { erases.push(q.id); },
    search: (q) => searchImpl(q),
  },
  contextMenus: {
    create: (v) => { menuCreate = v; },
    onClicked: { addListener: (fn) => { menuClick = fn; } },
  },
  runtime: { onInstalled: { addListener: (fn) => { onInstalled = fn; } } },
  action: {
    setBadgeText: (v) => { badges.push(v.text); },
    setBadgeBackgroundColor: () => {},
  },
  notifications: { create: (v) => { notices.push(v); } },
};

vm.runInNewContext(code, {
  chrome,
  fetch: (url, opts) => { fetches.push({ url, opts }); return fetchImpl(url, opts); },
  console,
  String,
});

async function main() {
  onInstalled();
  assert.strictEqual(menuCreate.id, "amdl-send");

  // 1. successful hand-off cancels and erases the browser download, and forwards the referer
  fetches = [];
  await onCreated({ id: 1, url: "https://example.com/a.bin",
                    referrer: "https://example.com/page" });
  assert.strictEqual(cancels.length, 1);
  assert.strictEqual(erases.length, 1);
  assert.ok(badges.includes("✓"));
  assert.strictEqual(JSON.parse(fetches[0].opts.body).referer, "https://example.com/page",
                     "the page URL must reach the app as referer");

  // 2. app offline: nothing is cancelled, the user is notified
  fetches = []; cancels = []; erases = []; notices = [];
  fetchImpl = async () => { throw new Error("fetch failed"); };
  await onCreated({ id: 2, url: "https://example.com/b.bin" });
  assert.strictEqual(cancels.length, 0);
  assert.strictEqual(notices.length, 1);
  assert.ok(notices[0].message.length > 0);

  // 3. blob:, data: and localhost URLs are never touched
  fetchImpl = async () => ({ json: async () => ({ ok: true }) });
  fetches = []; cancels = [];
  await onCreated({ id: 3, url: "blob:https://example.com/uuid" });
  await onCreated({ id: 4, url: "data:text/plain,hi" });
  await onCreated({ id: 5, url: "http://127.0.0.1:47823/ping" });
  assert.strictEqual(fetches.length, 0);

  // 4. right-click menu sends the link and the page it was clicked on
  fetches = [];
  await menuClick({ menuItemId: "amdl-send", linkUrl: "https://example.com/c.bin",
                    pageUrl: "https://example.com/articles/1" });
  assert.strictEqual(fetches.length, 1);
  const sent = JSON.parse(fetches[0].opts.body);
  assert.strictEqual(sent.url, "https://example.com/c.bin");
  assert.strictEqual(sent.referer, "https://example.com/articles/1");
  assert.strictEqual(fetches[0].opts.headers["X-AMDL-Token"], "test-token");

  // 5b. the download finished while the POST was in flight: do not cancel or erase it
  fetches = []; cancels = []; erases = [];
  searchImpl = async () => [{ state: "complete" }];
  await onCreated({ id: 999, url: "https://example.com/tiny.bin" });
  assert.strictEqual(cancels.length, 0, "must not cancel an already-complete download");
  assert.strictEqual(erases.length, 0, "must not erase an already-complete download");
  searchImpl = async () => [{ state: "in_progress" }];

  // 5c. the download is no longer in the list at all: attempt nothing
  fetches = []; cancels = []; erases = [];
  searchImpl = async () => [];
  await onCreated({ id: 998, url: "https://example.com/gone.bin" });
  assert.strictEqual(cancels.length, 0, "must not cancel a download it cannot find");
  assert.strictEqual(erases.length, 0, "must not erase a download it cannot find");
  searchImpl = async () => [{ state: "in_progress" }];

  // 6. brute: 200 concurrent onCreated events, all handed off exactly once
  fetches = []; cancels = []; erases = []; badges = [];
  const events = Array.from({ length: 200 }, (_, i) => ({
    id: 100 + i, url: `https://example.com/f${i}.bin`,
  }));
  await Promise.all(events.map(onCreated));
  assert.strictEqual(fetches.length, 200, "one POST per event");
  assert.strictEqual(cancels.length, 200, "one cancel per event");
  assert.strictEqual(erases.length, 200, "one erase per event");
  assert.strictEqual(badges.filter((b) => b === "✓").length, 200);

  console.log("extension brute: PASS (success, offline, non-http, context menu, 200 concurrent)");
}

main().catch((e) => { console.error("extension brute: FAIL", e.message); process.exit(1); });
