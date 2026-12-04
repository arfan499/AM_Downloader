# ADR 0001 — Boundary between the browser extension and the desktop app

- Status: accepted
- Date: 2026-12-04
- Deciders: orchestrator, on inspection after the architect subagent failed to produce output

## Context

AM Downloader needs IDM-style browser hand-off. The browser cannot start a desktop process, so the app exposes a loopback HTTP API and an MV3 extension calls it.

## Decision

The extension is a thin browser-side client with exactly three jobs: detect a new browser download,
offer a right-click item, and verify pairing. It owns removing the browser's own copy of a download
it handed off, because only the browser can do that.

The app owns every download decision: filename, folder, connection count, auto-tuning, retries,
resume state, and the SQLite record. It accepts `url`, optional `filename`, optional `folder`, and
optional `referer`.

The API is loopback-only (`127.0.0.1`), token-gated on every endpoint except `GET /ping`, and
`GET /pair` exists so the options page can validate a token without side effects.

## Consequences

- The extension needs no knowledge of the engine, the database, or settings beyond the port and token.
- URL eligibility is duplicated on both sides (http/https only, never the app's own API). This is
  deliberate: the browser should not hand over blob/data URLs, and the app must still validate what
  it receives.
- Cookies are not forwarded. A login-protected link will fail in the app; that is a security
  decision, not an oversight, and changing it needs an explicit per-download opt-in.
- A `Referer` header is forwarded (0.5.0), because many CDNs refuse hotlinked requests. It is a
  page URL, not a credential.
- Adding a field to `/add` is a small, additive change: extension, API, controller, and engine
  header building. It must be covered by a test that asserts the server actually received it.

## Alternatives rejected

- Force-installing the extension through browser policy: enterprise-only, hard to reverse, and
  inappropriate for a free per-user app.
- A local helper that reads browser history or the Downloads folder: fragile and privacy-hostile.
- Forwarding cookies: hands a browser session to a desktop process; too large a trust decision.