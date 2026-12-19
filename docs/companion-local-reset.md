# Companion "Start fresh" (local reset)

**Status:** implemented on `feature/companion-reset-local-data`; not released, not published, no production change.

## Why

Reinstalling the Companion deliberately keeps its saved connection, offline cache, settings and
Windows credential (`hooks.nsh`: "AppData/cache/vault are never deleted"). After the 2026-12-08
server move, Companions registered on the old server kept a credential the new server rejects
(`POST /api/v1/companion/token` → `400 invalid_grant`, hourly). A reinstall brought the same stale
state back, and there was no in-app way to clear it, including when the window failed to draw.

## What it does

"Start fresh" signs this PC out of the Companion and deletes, from `%APPDATA%\team.twich.market`
(or `…\team.twich.market.dev` for the private development build):

* the saved connection, offline price cache, settings, archive/staging data and delivery settings;
* the Windows Credential Manager entries `TwichUI-Market/<hash>` and `TwichUI-Market/<hash>:companion-v2`
  for the production server and for the server named in the saved settings.

It never deletes the `exports` folder, anything outside the data folder, or files already installed
in the game. The device stays listed under Account & devices on the website until revoked there.

## How it works

* The request writes a marker file and restarts the app (`reset_local_data` command). The deletion
  runs at the **next start, before the cache database is opened**, because Windows cannot delete open files.
* Credentials are removed first. If that fails, no data is deleted and the request is withdrawn,
  because a surviving credential would rebuild the same stale connection. A failed reset never repeats.
* Only a folder named exactly `team.twich.market` / `team.twich.market.dev` is ever touched; links are
  removed, never followed. See `desktop/core/src/reset.rs` and its tests.

## Where it appears

1. **Settings → Troubleshooting → Start fresh…** (two-step confirmation).
2. **"Still not working? Start fresh"** under the status area whenever sign-in is required, an error is
   shown or saved settings are unreadable.
3. **Recovery banner** (`desktop/ui/recovery.js`, loaded before `app.js`): appears when the first render
   fails, on an uncaught error before anything has drawn, or when nothing has drawn after 10 seconds.
   It never appears after a successful draw and never in a browser preview.
4. **Command line**: with the companion closed, run
   `"%LOCALAPPDATA%\TwichUI Market Companion\twichui-market-companion.exe" --reset-local-data`.
   (A second launch of a running companion is forwarded to the running copy and ignores the flag.)

## Manual fallback (older versions)

Quit the companion (tray → Quit, or Task Manager), delete `%APPDATA%\team.twich.market`, remove the
`TwichUI-Market/…` entries in Windows Credential Manager → Windows Credentials, then start it again.

## Verification and limits

* `cargo test -p twichui-market-core --lib reset::` → 10 tests (exports kept, credentials first, wrong
  folders refused, lookalike folder names refused, links not followed, failure withdraws the request).
* `desktop/ui` behaviour was exercised in jsdom against the real `index.html`/`app.js`/`recovery.js`
  (healthy, stale connection, settings entry, failed first render, hung start, preview, late errors).
* **Not verified here:** the Tauri layer (`reset_local_data`, `Runtime::request_reset`, startup hook)
  was not compiled because this host lacks the Windows/WebKit build environment; `apply_requested_reset`
  was type-checked against the real core crate. Windows CI (`cargo test --manifest-path
  desktop/src-tauri/Cargo.toml --locked`), a real installed-app run and real Credential Manager removal
  remain to be done before any release.
* The 28 other core tests that fail on Linux (Windows delivery/workshop layouts) fail identically
  without this change, and `delivery::tests::refuses_links_unsafe_parents_and_broad_writes` is flaky
  on the unmodified baseline.
* Releasing it needs the usual owner-authorized signed beta; none is authorized by this change.
