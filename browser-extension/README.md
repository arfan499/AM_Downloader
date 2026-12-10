# AM Downloader bridge (browser extension)

Sends downloads from Chrome, Edge or Brave to the AM Downloader desktop app, the way IDM does.
Chrome and Edge share the same extension format, so one folder covers both.

## How it works

- The desktop app listens on `127.0.0.1` only, on port 47823 by default.
- Every request must carry a **pairing token** that the app generates and stores in
  `%LOCALAPPDATA%\AMDownloader\config.json`. The extension cannot reach the app without it.
- The extension takes over new downloads according to the **capture rules** (optional) and adds
  a right-click item, **Download with AM Downloader**.
- **The desktop app's Settings must have the browser API enabled** (*Accept downloads from the
  browser extension*), or nothing here can reach it.

Nothing is exposed to the network: the listener is loopback-only and refuses any request without
the token. Turning the feature off in the app closes the port.

## Install (unpacked, 2 minutes)

1. Open **AM Downloader** → **Settings**. Tick *Accept downloads from the browser extension*.
   Copy the **Pairing token** with the button next to it.
2. In Chrome/Edge/Brave open `chrome://extensions` (Edge: `edge://extensions`).
3. Turn on **Developer mode** (top right).
4. Click **Load unpacked** and select this `browser-extension` folder.
5. Click the extension's **Details → Extension options**, paste the token, press **Save**.
   You should see *Paired with AM Downloader 0.4.0*.
6. Try it: right-click any download link → **Download with AM Downloader**.

If the extension says "Cannot reach AM Downloader", the app is not running, or its browser API
could not bind the port (the app tells you in its status bar if the port is taken).

## Settings

| Setting | Meaning |
|---|---|
| Pairing token | Copied from the app. Required. |
| Port | Must match the app (default 47823). |
| Enabled | Master switch for the extension. |
| Downloads to capture | Which browser downloads the app takes over — see below. |

### Downloads to capture

Three modes, instead of the old single on/off:

- **Take all downloads** — every http/https download goes to the app. This is the default and
  matches what older versions did.
- **Use the rules below** — one rule per file type: **take** (the app gets it silently),
  **ask** (a notification; press *Download with AM Downloader* to move it, ignore it to keep
  the browser's copy), or **leave to the browser**. Unlisted types — and files with no
  extension, like `https://example.com/get?id=17` — are always left to the browser. Use
  *add a type* for anything not in the list, including compound types such as `tar.gz`.
- **Off** — the extension never intercepts; only the right-click menu works.

Shipped rules: `.zip .exe .msi .iso .7z .rar` are taken; `.mp4 .mkv .mp3 .pdf` ask.

The browser's own download is cancelled **only after** the app has accepted it, in every mode,
so a closed or unpaired app never costs you a file. The right-click item ignores the rules:
if you chose it, the app gets the download.

## Testing the rules logic

The decision logic is pure and browser-free:

```
node --test browser-extension/test/capture.test.js
```

## Honest limits

- **Unpacked only.** This is not on the Chrome Web Store or Edge Add-ons, so it is not signed by
  them and will show the usual "developer mode" warning. Loading it unpacked is the supported path.
- **Firefox is not supported.** It needs a different manifest and a different download API.
- **No cookies or sessions are forwarded.** Sites that require your login cookie will not
  authenticate when the app fetches the file. That is a deliberate choice: handing a browser's
  cookies to a desktop process is a larger security decision than this bridge should make.
- **Only http/https.** `blob:`, `data:` and DRM streams are left to the browser.
- Browser downloads that redirect through a temporary URL may still fail in the app; those are
  the ones browsers do not expose as a fetchable link.
