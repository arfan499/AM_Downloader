// AM Downloader bridge — capture rules, pure logic.
//
// Loaded by background.js with importScripts() (the manifest declares a classic service
// worker, no "type": "module"), and required directly by the Node self-tests. No browser
// APIs are touched here: everything depends only on its arguments, so decide() can be
// read and tested in isolation.

// Defaults chosen so that an unconfigured extension behaves exactly like the old one:
// mode "all" takes every http/https download the app can take.
var CAPTURE_DEFAULTS = {
  mode: "all",
  rules: {
    zip: "take", exe: "take", msi: "take", iso: "take", "7z": "take", rar: "take",
    mp4: "ask", mkv: "ask", mp3: "ask", pdf: "ask"
  }
};

var MODES = ["all", "rules", "off"];
var RULE_VALUES = ["take", "ask", "browser"];

// Multi-part archive suffixes that are a single "type" in the user's mind: answering
// "what kind of file is this .tar.gz?" with "gz" would be technically true and useless.
var COMPOUND = ["tar.gz", "tar.bz2", "tar.xz", "tar.zst", "tgz"];

// Strip the query and fragment, take the last path segment, and pull the extension out of
// it, lower-cased. Order matters: "setup.zip?token=123.gz" is a zip, not a gz.
function extensionFromUrl(url) {
  if (!url) return null;
  var clean;
  try {
    // URL parsing also removes any userinfo or port tricks; we only want the path.
    var u = new URL(url, "http://invalid.");
    clean = u.pathname;
  } catch (_) {
    clean = String(url).split(/[?#]/)[0];
  }
  var seg = clean.split("/").pop() || "";
  try {
    seg = decodeURIComponent(seg);
  } catch (_) { /* leave the raw segment; a stray % is not worth failing over */ }
  return extensionFromName(seg);
}

// "Foo.TAR.GZ" -> "tar.gz", "archive.Zip" -> "zip", "noext" -> null, ".hidden" -> null.
function extensionFromName(name) {
  if (!name) return null;
  var lower = String(name).trim().toLowerCase();
  // trailing dots/spaces are what Windows strips, ignore a name that ends in one
  lower = lower.replace(/[.\s]+$/, "");
  for (var i = 0; i < COMPOUND.length; i++) {
    if (lower.endsWith("." + COMPOUND[i])) return COMPOUND[i];
  }
  var dot = lower.lastIndexOf(".");
  // no dot, leading dot only (".gitignore"), or a final segment that is all dots
  if (dot <= 0) return null;
  var ext = lower.slice(dot + 1);
  // guard against "https://x/v1.2/files" being read as extension "2"
  if (!/^[a-z0-9][a-z0-9_+-]{0,9}$/.test(ext)) return null;
  return ext;
}

// Build the effective capture object from storage. Two migrations are handled:
//  - no "capture" key at all and the legacy "intercept" boolean saved false -> mode "off"
//  - a partial or hand-edited capture object gets defaults filled in and bad values clamped.
function normalizeCapture(raw, legacyIntercept) {
  var capture = raw && typeof raw === "object" ? raw : null;
  if (!capture) {
    // First run under the new code: no capture stored. Today's behaviour was
    // intercept (default true) taking everything; intercept false meant never take.
    return { mode: legacyIntercept === false ? "off" : "all", rules: assign({}, CAPTURE_DEFAULTS.rules) };
  }
  var mode = MODES.indexOf(capture.mode) !== -1 ? capture.mode : CAPTURE_DEFAULTS.mode;
  var rules = {};
  var src = capture.rules && typeof capture.rules === "object" ? capture.rules : {};
  var keys = Object.keys(CAPTURE_DEFAULTS.rules);
  for (var i = 0; i < keys.length; i++) rules[keys[i]] = CAPTURE_DEFAULTS.rules[keys[i]];
  var custom = Object.keys(src);
  for (var j = 0; j < custom.length; j++) {
    var key = String(custom[j]).toLowerCase().replace(/^[.\s]+/, "").replace(/[.\s]+$/, "");
    if (!key) continue;
    var value = RULE_VALUES.indexOf(src[custom[j]]) !== -1 ? src[custom[j]] : "browser";
    rules[key] = value;
  }
  return { mode: mode, rules: rules };
}

// The one decision function background.js calls. Returns
//   { decision: "take" | "browser" | "ask", reason: string, ext: string|null }
// "ask" only comes out when opts.canAsk is true (the manifest carries the notifications
// permission); with no way to ask, an "ask" rule falls back to "take" so the user still
// gets the download through the app rather than a silent browser save.
function decide(filename, url, capture, opts) {
  opts = opts || {};
  var canAsk = opts.canAsk === true;
  var cap = normalizeCapture(capture, undefined);
  if (cap.mode === "off") return { decision: "browser", reason: "capture-off", ext: null };
  if (cap.mode === "all") return { decision: "take", reason: "mode-all", ext: null };
  var ext = extensionFromName(filename) || extensionFromUrl(url);
  if (!ext) return { decision: "browser", reason: "no-extension", ext: null };
  var rule = cap.rules[ext];
  if (rule === undefined) return { decision: "browser", reason: "unlisted-type", ext: ext };
  if (rule === "take") return { decision: "take", reason: "rule-take", ext: ext };
  if (rule === "browser") return { decision: "browser", reason: "rule-browser", ext: ext };
  // rule === "ask"
  if (canAsk) return { decision: "ask", reason: "rule-ask", ext: ext };
  return { decision: "take", reason: "ask-fallback-notifications", ext: ext };
}

// Tiny helper so this file works the same when loaded as a classic script, a service
// worker script, or a CommonJS module under Node.
function assign(target, source) {
  var keys = Object.keys(source);
  for (var i = 0; i < keys.length; i++) target[keys[i]] = source[keys[i]];
  return target;
}

var AMDLCapture = {
  CAPTURE_DEFAULTS: CAPTURE_DEFAULTS,
  MODES: MODES,
  RULE_VALUES: RULE_VALUES,
  decide: decide,
  normalizeCapture: normalizeCapture,
  extensionFromName: extensionFromName,
  extensionFromUrl: extensionFromUrl
};

if (typeof self !== "undefined") self.AMDLCapture = AMDLCapture;
if (typeof module !== "undefined" && module.exports) module.exports = AMDLCapture;
