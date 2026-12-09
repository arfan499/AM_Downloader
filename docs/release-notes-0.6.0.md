## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.0 — one proxy setting for everything

Settings had a single proxy text field; now it has a real configuration: **Automatic** (system
and environment), **No proxy**, or **Manual**. In Manual you pick the proxy type, then host,
port, and an optional username and password. Types supported: HTTP, HTTPS (TLS to the proxy
itself), SOCKS4, SOCKS4a and SOCKS5. SOCKS5 and SOCKS4a resolve the destination hostname at the
proxy, so a hostname that only resolves through the proxy works.

Authentication applies where the proxy asks for it: HTTP Basic for HTTP and HTTPS proxies, the
RFC 1929 username/password exchange for SOCKS5. SOCKS4 has no password, only a user id, so only
the username is sent there. Blank username and password are fine, and the defaults are 8080 for
HTTP and HTTPS proxies, 1080 for SOCKS.

The proxy covers downloads and the built-in updater with one setting — there is no separate
update-proxy field to keep in sync. Segmented downloads, probes, the single-stream path and
update checks all honour it. A **Test connection** button connects to the proxy and reports
reachable, or the reason it is not.

## How the password is stored and what Automatic means

The proxy password is encrypted at rest with Windows DPAPI, per user: `config.json` does not
contain it in readable form. It is never shown in messages, the status bar or the update log —
the type, host, port and username are.

Automatic keeps its 0.5.2 meaning: `HTTP_PROXY`/`HTTPS_PROXY`/`all_proxy` environment variables,
then the Windows system proxy, then direct. One deliberate difference: an explicitly configured
SOCKS proxy is used as the only route — the app does not silently fall back to a direct
connection behind it, because that would defeat the point of configuring it. An HTTP proxy
setting keeps its direct fallback.

## Notes

- The settings file gains an encrypted password field in this release. An older build opened
  with the same config ignores that field; there is nothing to migrate by hand.

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies are not forwarded; links needing a login session will not authenticate in the app.
