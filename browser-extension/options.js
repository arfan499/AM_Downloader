const DEFAULTS = { token: "", port: 47823, intercept: true, enabled: true };

async function load() {
  const config = { ...DEFAULTS, ...(await chrome.storage.sync.get(DEFAULTS)) };
  document.getElementById("token").value = config.token;
  document.getElementById("port").value = config.port;
  document.getElementById("enabled").checked = config.enabled;
  document.getElementById("intercept").checked = config.intercept;
  return config;
}

function status(text, ok) {
  const el = document.getElementById("status");
  el.textContent = text;
  el.className = ok ? "ok" : "bad";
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

document.getElementById("save").addEventListener("click", async () => {
  const token = document.getElementById("token").value.trim();
  const port = Number(document.getElementById("port").value) || DEFAULTS.port;
  const enabled = document.getElementById("enabled").checked;
  const intercept = document.getElementById("intercept").checked;
  await chrome.storage.sync.set({ token, port, enabled, intercept });
  const result = await ping(port, token);
  status(result.text, result.ok);
});

load();
