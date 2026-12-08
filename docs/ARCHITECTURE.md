# Architecture

## 1. How to read this document

Audience: contributors. This document captures the big picture that spans multiple files — the
layering, the authentication model, and the reverse-engineered SAPI contract. Field-level detail
lives in the code; the observed API lives in [`api-reference.md`](api-reference.md); the current
capability matrix and prioritized backlog live in [`roadmap.md`](roadmap.md).

## 2. Overview

`o2cloud` is a scriptable, agent-friendly CLI for **O2 Cloud** (Telefónica España), whose backend is
**Funambol OneMediaHub** reached over an undocumented **SAPI**. There is no official API or SDK; the
contract was reverse-engineered from web traffic and static analysis of the Android app, and is
documented in [`api-reference.md`](api-reference.md) and [`apk-analysis.md`](apk-analysis.md). Every
command speaks JSON (`--json`) with a frozen exit-code contract so that agents and scripts can drive
it reliably.

## 3. Technology stack

Python ≥ 3.11 · `httpx` (transport) · `typer` + `rich` (CLI) · `pydantic` / `pydantic-settings`
(models and config) · `keyring` (secrets) · `platformdirs` · `tenacity` (retry). The optional
`browser` extra adds `playwright` for browser-assisted login. Development tooling: `ruff`, `mypy`,
`pytest` (with `respx`). The project is managed with `uv` and installed as a tool
(`uv tool install`), exposing the `o2cloud` console entry point.

## 4. Project structure

```
src/o2cloud/
  cli.py                 Typer app: global --json/--verbose/--quiet/--profile/--version, help, wiring
  commands/              one module per command group (auth, account, files, sync, share, trash, labels, config, doctor, index, mcp, serve, tui)
  service.py             use-case orchestration (list/tree/du/dedupe/verify/cat/url/upload/download/cp/mv/rm, conflict policy)
  sync.py, paths.py      three-way sync engine (exclusions, size filters, watch, lock, manifest); remote-path <-> folder-id resolution
  index.py               per-profile SQLite WAL metadata cache (0600 perms, zero secrets/URLs) for offline search/du/dedupe/tui/MCP
  mcp_server.py          zero-dependency JSON-RPC 2.0 stdio MCP server (read-only by default; --allow-write / --allow-delete)
  webdav.py              zero-dependency RFC 4918 local WebDAV bridge (ThreadingHTTPServer + decoupled WebDavApp)
  tui.py                 pure MVC Rich ncdu-style interactive explorer & disk-usage analyzer
  api/                   SAPI client + typed models
    client.py            httpx transport: auth, rate & bandwidth limiters, envelope parsing, retry, error mapping, streaming download/upload
    auth.py quota.py media.py folders.py labels.py trash.py share.py   resource wrappers
    models.py            pydantic models (extra="allow" — tolerant to sparse or richer real responses)
  auth/
    oidc.py              login orchestration + validationKey/cookie extraction and persistence
    browser.py           Playwright browser-assisted login (optional; harvests httpOnly JSESSIONID)
  config.py secrets.py session.py logging.py errors.py output.py progress.py state.py   infrastructure
tests/                   unit tests (mocked SAPI via respx; fake browser; headless TUI/MCP/WebDAV/SQLite) — no live network in CI
docs/                    architecture, roadmap, API reference, APK analysis, agent usage, and testing guides
```

## 5. Core architecture principles

Clean layering **CLI -> service -> api -> infrastructure**. The API client is dependency-injected so
the CLI stays thin and everything is unit-testable against mocked HTTP. Secrets never touch ordinary
files (keyring or environment only). Untrusted SAPI responses are parsed with pydantic. Only the
endpoints documented in the API reference are used — no invented paths.

## 6. Build system and toolchain

`uv sync --extra dev [--extra browser]`; gate: `uv run ruff check .` · `uv run ruff format --check .`
· `uv run mypy src` · `uv run pytest -q`. Install: `uv tool install --editable .` (add
`--with playwright` for browser login).

## 7. Configuration

`config.py` (`pydantic-settings`): non-secret settings (base URL `cloud.o2online.es`, upload host
`upload.cloud.o2online.es`, user-agent, device id, request rate) are loaded from a TOML file in the
platform config directory, with `O2CLOUD_*` environment overrides, namespaced per `--profile`.
Secrets (`token`, `cookie`, credentials) are handled by `secrets.py` via the keyring
(`o2cloud:<profile>`) or `O2CLOUD_*` environment variables.

## 8. Authentication (the crux)

SAPI accepts two schemes (confirmed via static analysis; see [`apk-analysis.md`](apk-analysis.md)):

- **validationKey scheme (used here):** every call sends the `JSESSIONID` **httpOnly** session cookie
  **plus** `validationKey` (as a cookie and a `?validationkey=` query parameter). **Both are
  required** — the token alone returns 401.
- **OAuth2 bearer scheme** (`Authorization: oauth <b64 access_token>`, silent-refreshable) — **not
  used**: its client credentials come from a runtime remote configuration that cannot be extracted
  from the app.

Login paths (`auth/oidc.py`): (1) **browser** (`auth/browser.py`, Playwright) opens the real login
page, the user completes MobileConnect/SMS, and the CLI harvests the cookies including the httpOnly
`JSESSIONID`; (2) **manual import** (`--import-cookie` / `O2CLOUD_COOKIE`) from a browser DevTools
"Copy as cURL". There is no silent refresh (see [`apk-analysis.md`](apk-analysis.md)) — re-run
`login` on expiry.

## 9. SAPI surface (observed)

Base `https://cloud.o2online.es/sapi`. Envelopes: success `{data, responsetime}` / error
`{error{code,message,parameters,cause}, responsetime}` (an error may arrive with HTTP 200; folder
hard-delete returns an empty HTTP 200). Key operations: quota `GET /media?action=get-storage-space`;
account `GET /profile?action=get`; root & child folders `GET /media/folder/root?action=get` and
`GET /media/folder?action=list&parentid=<id>`; media list `GET /media?action=get&folderid=<id>&offset=<n>`
(sparse); batch detail across all 4 types `POST /media/<type>?action=get {data:{ids:[…]}}`
(includes `url`); download = GET the signed relative `url` made absolute (with optional HTTP `Range`
resume); upload = multipart to `upload.cloud.o2online.es/sapi/upload?action=save` (`data` + `file`
parts, `X-deviceid: web-…`, `YYYYMMDDThhmmssZ` dates); rename/move `POST /upload/<type>?action=save-metadata`;
soft/hard delete `POST /media/<type>?action=delete&softdelete=true` / `POST /media?action=delete {data:{ids:[…]}}`;
server-side copy `POST /media/file?action=copy {data:{id,parentid,name}}`; labels
`POST /label?action=get`. The full map is in [`api-reference.md`](api-reference.md).

## 10. Error handling and exit codes

`errors.py` maps a typed hierarchy to a frozen exit-code table (0 ok · 1 usage · 2 auth · 3 not
found · 4 conflict · 5 network · 6 rate-limited · 7 quota · 8 partial batch). `cli.py:entrypoint()`
normalizes Typer/Click parser and startup errors to exit `1` (preserving JSON envelopes on stdout
under `--json`) so exit `2` is strictly reserved for `AuthError`. `output.py` renders the JSON
success/error/batch envelopes (machine JSON on stdout; human errors, logs, and progress on stderr)
and redacts secrets; `i18n.py` provides `es`/`en` human copy while keeping machine keys invariant.

## 11. Product interfaces, state schemas, and migrations

Beyond the CLI, all product surfaces share the same domain contracts (`O2CloudService`,
`MetadataIndex`, `JobStore`, `PlanStore`, `fs_mapping`, `pagination`, `capabilities`):

- **Python SDK (`sdk.py`):** context-managed `O2CloudClient` with typed exceptions and allow-listed
  public DTOs (`MediaItem.to_public_dict()` strips signed `url`s).
- **MCP (`mcp_server.py`):** read-only by default, strict `inputSchema` pre-validation,
  `--allow-local-root` confinement, `isError` batch propagation, and MCP 2025-03-26 annotations +
  `structuredContent`.
- **Portable TUI (`tui.py`):** separated POSIX multibyte UTF-8 & Windows ConPTY (`msvcrt`) input
  decoders, non-blocking background workers, 48-column responsive tables, and `--plain` snapshot.
- **Streaming WebDAV (`webdav.py`):** chunked streaming GET with upstream Range forwarding (and
  O(chunk) slicing fallback), bounded-spool PUT (`max_body_bytes` 413), RFC 4918 preconditions
  (`201` vs `204`, `If-Match`/`If-None-Match`, same-authority `Destination`), process-wide
  `BandwidthLimiter`, subtree cache invalidation, and `read-supported` vs `write-experimental`
  capability profile.
- **Local Web Console & Product HTTP API v1 (`web_api.py`, `web_ui.py`):** loopback-only WCAG 2.2
  AA console + OpenAPI 3.1 (`/api/v1/openapi.json`) protected by a per-session capability token
  (`X-O2Cloud-Token`) without ever exposing O2 credentials to the browser.
- **User Daemon & Desktop (`daemon.py`, `desktop.py`):** OS single-instance lock, `0600` versioned
  local Unix socket IPC (macOS 104-byte `sun_path` safe fallback), opt-in OS autostart descriptors,
  and synchronized menu-bar/tray + desktop recovery workflows.
- **State migrations (non-destructive, tested with legacy v1 fixtures):**
  - Sync manifests: `v1 → v2` adds `schema_version`, `generation`, `local_root`, `remote_root`,
    `local_device_id`, `base_url`, and `account_id`; corrupt manifests are quarantined to
    `.corrupt.<ts>.bak` instead of silently resetting the baseline.
  - SQLite index: `v1 → v2` adds the `branches` coverage table and composite indexes while
    preserving existing rows.

## 12. Testing strategy

CI runs across pinned Linux (`ubuntu-24.04`), macOS ARM64 (`macos-14`), and Windows
(`windows-2022`) matrices plus a clean wheel/sdist installed-package smoke job. SAPI traffic is
mocked with `respx`; real POSIX PTYs, subprocess contracts, kernel sockets, OS file locks, and
1k/10k/100k SQLite benchmarks run locally and in CI. Live O2 Cloud SMS login and external client
certification are tracked separately in [`testing.md`](testing.md) and [`roadmap.md`](roadmap.md).

## 13. Security considerations

Secrets live in the keyring (origin/account-scoped) or environment only, never in files or logs.
All state files (`session.json`, `index.db` + WAL/SHM, sync manifests, durable job JSON, daemon
state & Unix socket) use user-only permissions (`0700` dirs / `0600` files). `MediaItem.to_public_dict()`
strips signed capability `url`s from listings/cache/API/MCP. `o2cloud serve web` is strictly
loopback-only with `X-O2Cloud-Token` + `Origin` checks; `o2cloud serve webdav` refuses non-loopback
binds unless both `--allow-remote` and `--auth-user`/`--auth-password` are provided. No
`shell=True`, `eval`, or `pickle`. See [`../SECURITY.md`](../SECURITY.md).

## 14. Distribution

Distributed as a Python wheel/sdist (`uv tool install` / `pipx` / `pip`) with optional `browser`
extra (Playwright). Opt-in user autostart descriptors (`o2cloud daemon autostart`) cover macOS
LaunchAgents, Linux systemd user services, and Windows Startup scripts without requiring root.
