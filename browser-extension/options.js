const DEFAULTS = { token: "", port: 47823, enabled: true };

// Keys that ship pre-listed; rows for these cannot be deleted, only set to
// "leave to the browser". Types the user adds can be removed again.
const KNOWN = Object.keys(AMDLCapture.CAPTURE_DEFAULTS.rules);

let rows = []; // [{ext, value, custom}]

function defaultRows() {
  return KNOWN.map(ext => ({ ext, value: AMDLCapture.CAPTURE_DEFAULTS.rules[ext], custom: false }));
}

async function load() {
  const config = { ...DEFAULTS, ...(await chrome.storage.sync.get(DEFAULTS)) };
  document.getElementById("token").value = config.token;
  document.getElementById("port").value = config.port;
  document.getElementById("enabled").checked = config.enabled;

  const stored = await chrome.storage.sync.get(["capture", "intercept"]);
  const capture = AMDLCapture.normalizeCapture(stored.capture, stored.intercept);
  document.querySelector(`input[name=mode][value=${capture.mode}]`).checked = true;

  rows = defaultRows();
  const extra = Object.keys(capture.rules).filter(ext => KNOWN.indexOf(ext) === -1);
  extra.sort();
  for (const ext of extra) {
    rows.push({ ext, value: capture.rules[ext], custom: true });
  }
  renderRules();
  showConnection(config.port);          // app state from /ping, does not need the token
  return config;
}

function renderRules() {
  const table = document.getElementById("rules");
  table.textContent = "";
  for (const row of rows) {
    const tr = document.createElement("tr");
    const tdType = document.createElement("td");
    tdType.className = "type";
    tdType.textContent = "." + row.ext;
    const tdPick = document.createElement("td");
    const select = document.createElement("select");
    for (const value of AMDLCapture.RULE_VALUES) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value === "browser" ? "leave to the browser" : value;
      option.selected = row.value === value;
      select.appendChild(option);
    }
    select.addEventListener("change", () => { row.value = select.value; });
    tdPick.appendChild(select);
    tr.appendChild(tdType);
    tr.appendChild(tdPick);
    if (row.custom) {
      const tdDel = document.createElement("td");
      const del = document.createElement("button");
      del.type = "button";
      del.className = "small";
      del.textContent = "remove";
      del.addEventListener("click", () => {
        rows.splice(rows.indexOf(row), 1);
        renderRules();
      });
      tdDel.appendChild(del);
      tr.appendChild(tdDel);
    }
    table.appendChild(tr);
  }
}

function status(text, ok) {
  const el = document.getElementById("status");
  el.textContent = text;
  el.className = ok ? "ok" : "bad";
}

// Connection state comes from /ping, which the app answers without the token.
async function pingApp(port) {
  try {
    const info = await (await fetch(`http://127.0.0.1:${port}/ping`)).json();
    return { ok: true, text: `Connected to ${info.app} ${info.version}.` };
  } catch (_) {
    return { ok: false, text: "Cannot reach AM Downloader. Is it running?" };
  }
}

async function showConnection(port) {
  const result = await pingApp(port);
  status(result.text, result.ok);
}

async function ping(port, token) {
  try {
    const base = `http://127.0.0.1:${port}`;
    const info = await (await fetch(`${base}/ping`)).json();
    const probe = await fetch(`${base}/pair`, { headers: { "X-AMDL-Token": token } });
    if (probe.status === 401) return { ok: false, text: "App reachable, but the token is wrong." };
    return { ok: true, text: `Paired with ${info.app} ${info.version}.` };
  } catch (_) {
    return { ok: false, text: "Cannot reach AM Downloader. Is it running?" };
  }
}

document.getElementById("add").addEventListener("click", () => {
  const input = document.getElementById("add-type");
  const ext = input.value.trim().toLowerCase().replace(/^[.\s]+/, "").replace(/[.\s]*$/, "");
  if (!/^[a-z0-9][a-z0-9.+-]{0,15}$/.test(ext)) {
    status("That does not look like a file type.", false);
    return;
  }
  if (rows.some(r => r.ext === ext)) {
    status(`.${ext} is already listed.`, false);
    return;
  }
  rows.push({ ext, value: "take", custom: true });  // you added it because you want it
  input.value = "";
  renderRules();
});

document.getElementById("save").addEventListener("click", async () => {
  const token = document.getElementById("token").value.trim();
  const port = Number(document.getElementById("port").value) || DEFAULTS.port;
  const enabled = document.getElementById("enabled").checked;
  const mode = document.querySelector("input[name=mode]:checked").value;
  const rules = {};
  for (const row of rows) rules[row.ext] = row.value;
  const capture = { mode, rules };
  // "intercept" is the pre-rules boolean; keep it consistent in case the extension is
  // ever downgraded. background.js prefers "capture" and only reads it for migration.
  await chrome.storage.sync.set({ token, port, enabled, capture, intercept: mode !== "off" });
  const result = await ping(port, token);
  status(result.text, result.ok);
});

load();
