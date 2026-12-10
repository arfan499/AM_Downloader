// Run with: node --test browser-extension/test/capture.test.js  (from the repo root)
// Plain Node built-ins only: node:test + assert. No package.json, no dependencies.
const { test } = require("node:test");
const assert = require("node:assert/strict");

const {
  decide,
  normalizeCapture,
  extensionFromName,
  extensionFromUrl,
  CAPTURE_DEFAULTS
} = require("../capture.js");

// A rules-mode capture with an explicit override for one type; everything else keeps the
// shipped defaults (zip/exe/... = take, mp4/mkv/mp3/pdf = ask).
function rules(overrides) {
  return { mode: "rules", rules: Object.assign({}, CAPTURE_DEFAULTS.rules, overrides) };
}

test("mode all takes everything, any type and none", () => {
  const cap = { mode: "all", rules: {} };
  assert.equal(decide("movie.mp4", "https://x/a.mp4", cap, { canAsk: true }).decision, "take");
  assert.equal(decide("mystery", "https://x/mystery", cap, { canAsk: true }).decision, "take");
  assert.equal(decide(null, "https://x/", cap, { canAsk: true }).reason, "mode-all");
});

test("mode off takes nothing", () => {
  const cap = { mode: "off", rules: CAPTURE_DEFAULTS.rules };
  for (const name of ["a.zip", "b.exe", "c", null]) {
    const d = decide(name, "https://x/f", cap, { canAsk: true });
    assert.equal(d.decision, "browser");
    assert.equal(d.reason, "capture-off");
  }
});

test("rules mode honours take and browser", () => {
  const cap = rules({ mp4: "browser" });
  assert.equal(decide("setup.zip", "https://x/setup.zip", cap, { canAsk: true }).decision, "take");
  assert.equal(decide("movie.mp4", "https://x/movie.mp4", cap, { canAsk: true }).decision, "browser");
  const askedElsewhere = decide("song.mp3", "https://x/song.mp3", rules(), { canAsk: true });
  assert.equal(askedElsewhere.decision, "ask");
});

test("rules mode: unlisted (unknown) type is left to the browser", () => {
  const d = decide("book.epub", "https://x/book.epub", rules(), { canAsk: true });
  assert.equal(d.decision, "browser");
  assert.equal(d.reason, "unlisted-type");
  assert.equal(d.ext, "epub");
});

test("uppercase extension still matches the rule (.Zip)", () => {
  const d = decide("Archive.Zip", "https://x/Archive.Zip", rules(), { canAsk: true });
  assert.equal(d.decision, "take");
  assert.equal(d.ext, "zip");
});

test("compound archives: .tar.gz is one type, .TAR.GZ too", () => {
  assert.equal(extensionFromName("backup.TAR.GZ"), "tar.gz");
  assert.equal(extensionFromName("backup.tar.gz"), "tar.gz");
  assert.equal(extensionFromName("plain.gz"), "gz");
  // unlisted by default -> browser
  assert.equal(decide("backup.tar.gz", "https://x/backup.tar.gz", rules(), { canAsk: true }).reason, "unlisted-type");
  // the user can add it
  assert.equal(decide("backup.TAR.GZ", "https://x/backup.TAR.GZ", rules({ "tar.gz": "take" }), { canAsk: true }).decision, "take");
});

test("ask yields ask when notifications exist, take with a stated reason when they do not", () => {
  const cap = rules();
  const asked = decide("clip.mp4", "https://x/clip.mp4", cap, { canAsk: true });
  assert.equal(asked.decision, "ask");
  assert.equal(asked.reason, "rule-ask");
  const fellBack = decide("clip.mp4", "https://x/clip.mp4", cap, { canAsk: false });
  assert.equal(fellBack.decision, "take");           // not silently dropped: app still gets it
  assert.equal(fellBack.reason, "ask-fallback-notifications");
});

test("filename absent from downloadItem: fall back to the URL path", () => {
  const cap = rules();
  assert.equal(decide(undefined, "https://x/files/setup.zip", cap, { canAsk: true }).decision, "take");
  assert.equal(decide("", "https://x/files/movie.mp4", cap, { canAsk: true }).decision, "ask");
});

test("query-string-only URL: the query never invents or hides an extension", () => {
  const cap = rules();
  // extension before the query still counts
  // a zip named only in the query is not a zip: path "/get" has no extension -> browser
  assert.equal(decide(null, "https://x/get?name=setup.zip", cap, { canAsk: true }).reason, "no-extension");
  assert.equal(decide(null, "https://x/setup.zip?token=.mp4", cap, { canAsk: true }).decision, "take");
  assert.equal(extensionFromUrl("https://x/a.zip?e=mp4"), "zip");
  assert.equal(extensionFromUrl("https://x/dl?id=7"), null);
});

test("no extension at all is left to the browser in rules mode", () => {
  const d = decide("LICENSE", "https://x/trunk/files/LICENSE", rules(), { canAsk: true });
  assert.equal(d.decision, "browser");
  assert.equal(d.reason, "no-extension");
});

test("bogus rule values are treated as browser, never as take", () => {
  const cap = { mode: "rules", rules: { zip: "yes-please" } };
  const d = decide("a.zip", "https://x/a.zip", cap, { canAsk: true });
  assert.equal(d.decision, "browser");
});

test("normalizeCapture migrates the legacy intercept boolean when there is no capture", () => {
  assert.equal(normalizeCapture(undefined, false).mode, "off");   // user had interception off
  assert.equal(normalizeCapture(undefined, true).mode, "all");
  assert.equal(normalizeCapture(undefined, undefined).mode, "all"); // first run = today's behaviour
});

test("normalizeCapture fills defaults and clamps a hand-edited object", () => {
  const cap = normalizeCapture({ mode: "sideways", rules: { zip: "take", " .EPUB ": "ASK" } });
  assert.equal(cap.mode, "all");                                    // bad mode -> shipped default
  assert.equal(cap.rules.zip, "take");
  assert.equal(cap.rules.exe, "take");                               // defaults restored
  assert.equal(cap.rules.epub, "browser");                           // "ASK" (bad value) -> browser
});

test("the shipped default in rules mode takes archives and asks for media and pdfs", () => {
  const cap = normalizeCapture({ mode: "rules", rules: CAPTURE_DEFAULTS.rules }, undefined);
  assert.equal(cap.mode, "rules");
  assert.equal(decide("a.iso", "https://x/a.iso", cap, { canAsk: true }).decision, "take");
  assert.equal(decide("a.mkv", "https://x/a.mkv", cap, { canAsk: true }).decision, "ask");
  assert.equal(decide("a.pdf", "https://x/a.pdf", cap, { canAsk: true }).decision, "ask");
});
