# AM Downloader bridge (browser extension)

Sends downloads from Chrome, Edge or Brave to the AM Downloader desktop app, the way IDM does.
Chrome and Edge share the same extension format, so one folder covers both.

## How it works

- The desktop app listens on `127.0.0.1` only, on port 47823 by default.
- Every request must carry a **pairing token** that the app generates and stores in
  `%LOCALAPPDATA%\AMDownloader\config.json`. The extension cannot reach the app without it.
- The extension takes over new downloads (optional) and adds a right-click item,
  **Download with AM Downloader**.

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
| Take over downloads | When on, downloads started in the browser are cancelled and re-queued in the app. Turn it off to keep only the right-click menu. |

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
