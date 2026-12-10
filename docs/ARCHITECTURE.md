# Architecture

## 1. How to read this document

Audience: contributors. This document captures the big picture that spans multiple files — the
layering, the authentication model, security controls, and the reverse-engineered SAPI contract.
Field-level detail lives in the code; the observed API lives in [`api-reference.md`](api-reference.md);
the current capability matrix and prioritized backlog live in [`roadmap.md`](roadmap.md); and the
full `SEC-01`–`SEC-22` security audit and remediation ledger lives in
[`auditoria-seguridad.md`](auditoria-seguridad.md).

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
  cli.py                 Typer app: global --json/--verbose/--quiet/--profile/--version, parser exit-1 normalization, help, wiring
  commands/              one module per command group (auth, account, files, sync, jobs, share, trash, labels, config, doctor, index, mcp, serve, tui, daemon, desktop)
  service.py             use-case orchestration (list/tree/du/dedupe/verify/cat/url/upload/download/cp/mv/rm, conflict policy)
  sdk.py                 public Python SDK (O2CloudClient) with allow-listed DTOs and bounded streaming read_text
  sync.py, paths.py      locked 3-way sync engine (manifest v2, origin/account check, linear O(N*M) globs, watch, local trash); remote-path <-> folder-id resolution
  jobs.py, pagination.py durable job store, applicable plans, opaque bounded cursor pagination
  fs_mapping.py          portable NTFS/exFAT/APFS/POSIX preflight, reserved names, case/NFC-NFD collisions, symlink rejection
  capabilities.py        machine-readable SAPI capability registry (supported / composed / pending_capture)
  index.py               per-profile origin/account-scoped SQLite WAL metadata cache (0600 perms, branches v2, zero secrets/URLs)
  mcp_server.py          least-privilege JSON-RPC 2.0 stdio MCP server (remote read-only by default; opt-in local roots, write, delete, share, signed URLs)
  webdav.py              hardened RFC 4918 WebDAV bridge (streaming GET/Range, bounded-spool PUT, TLS >= 1.2, strict Host, sandbox headers, 512 LRU cache)
  web_api.py, web_ui.py  loopback-only local Web Console (zero-innerHTML, per-response CSP nonce) + Product HTTP API v1 + OpenAPI 3.1
  daemon.py, desktop.py  per-user daemon (single-instance lock, hardened Unix socket IPC, opt-in autostart) & desktop/tray controller
  tui.py                 portable Rich explorer (POSIX UTF-8 & Windows ConPTY decoders, async workers, ANSI/markup sanitization, --plain)
  api/                   SAPI client + typed models
    client.py            httpx transport: HTTPS/SSRF/redirect guards, auth, rate & bandwidth limiters, envelope parsing, retry, error mapping, streaming download/upload
    auth.py quota.py media.py folders.py labels.py trash.py share.py   resource wrappers
    models.py            pydantic models (extra="allow" parsing + allow-listed to_public_dict() DTOs on MediaItem/Account/Plan/ShareLink/TrashItem/Label)
  auth/
    oidc.py              login orchestration, hmac.compare_digest state check, cookie/validationKey extraction
    browser.py           Playwright browser-assisted login (optional; HTTPS-only, case-insensitive host scoping)
  _fs_private.py         atomic user-only (0700 dir / 0600 file) private persistence helpers
  config.py secrets.py session.py logging.py errors.py output.py progress.py state.py i18n.py   infrastructure
tests/                   unit, integration, PTY, subprocess, socket, benchmark & security audit regression tests (test_security_audit.py) — no live network in CI
docs/                    architecture, roadmap, product & security audits, API reference, APK analysis, agent usage, and testing guides
```

## 5. Core architecture principles

Clean layering **CLI -> service -> api -> infrastructure**. The API client is dependency-injected so
the CLI stays thin and everything is unit-testable against mocked HTTP. Secrets never touch ordinary
files (keyring or environment only). Untrusted SAPI responses are parsed with pydantic. Only the
endpoints documented in the API reference are used — no invented paths.

## 6. Build system and toolchain

`uv sync --frozen --extra dev [--extra browser]`; local gate: `uv lock --check` · `uv run ruff check .`
(including Bandit `"S"` security rules) · `uv run ruff format --check .` · `uv run mypy src` (strict) ·
`uv run pytest -q`. CI also runs a `security-audit` job (`pip-audit` over the frozen dependency export)
with all Actions pinned to 40-char commit SHAs. Install: `uv tool install --editable .` (add
`--with playwright` for browser login).

## 7. Configuration

`config.py` (`pydantic-settings`): non-secret settings (HTTPS-only base URL `cloud.o2online.es`, upload
host `upload.cloud.o2online.es`, user-agent, device id, request rate) are loaded from a `0600` TOML file
(control-char escaped via `_toml_scalar()`, written atomically via `_fs_private.py`) in the `0700`
platform config directory, with `O2CLOUD_*` environment overrides, namespaced per eagerly validated
`--profile` (`normalize_profile()`). Secrets (`token`, `cookie`, credentials) are handled by
`secrets.py` via the OS keyring (`o2cloud:<profile>`, scoped by origin and account with no silent
cross-origin legacy fallback) or `O2CLOUD_*` environment variables (including `O2CLOUD_WEBDAV_PASSWORD`).

## 8. Authentication (the crux)

SAPI accepts two schemes (confirmed via static analysis; see [`apk-analysis.md`](apk-analysis.md)):

- **validationKey scheme (used here):** every call sends the `JSESSIONID` **httpOnly** session cookie
  **plus** `validationKey` (as a cookie and a `?validationkey=` query parameter; cookies are marked
  `secure=True`). **Both are required** — the token alone returns 401.
- **OAuth2 bearer scheme** (`Authorization: oauth <b64 access_token>`, silent-refreshable) — **not
  used**: its client credentials come from a runtime remote configuration that cannot be extracted
  from the app.

Login paths (`auth/oidc.py`, using `hmac.compare_digest` for OIDC `state`): (1) **browser**
(`auth/browser.py`, Playwright, `https://` only, case-insensitive cookie domain matching) opens the
real login page, the user completes MobileConnect/SMS, and the CLI harvests the cookies including the
httpOnly `JSESSIONID`; (2) **manual import** (`--import-cookie -` via `stdin`, or `O2CLOUD_COOKIE`)
from a browser DevTools "Copy as cURL" (passing a literal secret on `argv` warns on `stderr`). With
`--verify`, both browser and cookie-import flows validate credentials in memory before persisting.
There is no silent refresh (see [`apk-analysis.md`](apk-analysis.md)) — re-run `login` on expiry.
`logout` ends the session on O2's server (`AuthApi.logout` → `POST /sapi/login?action=logout`)
and then clears both scoped and legacy keyring entries plus `session.json`; local cleanup always
runs, and `--local-only` skips the server call (see [`../SECURITY.md`](../SECURITY.md)).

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
under `--json`) so exit `2` is strictly reserved for `AuthError`. `output.py`, `logging.py`, and
`errors.py` render the JSON success/error/batch envelopes (machine JSON on stdout; human errors, logs,
and progress on stderr), scrub secrets across logs, `RedactingFilter`, `O2CloudError`, `BatchItem`,
human error output, and exception tracebacks (JSON/quoted secrets, `Authorization: Basic/Bearer/OAuth`,
`Cookie`/`Set-Cookie`, and signed `k=` params), and sanitize ANSI/OSC/BiDi control sequences and Rich
markup; `i18n.py` provides `es`/`en` human copy while keeping machine keys invariant.

## 11. Product interfaces, state schemas, and migrations

Beyond the CLI, all product surfaces share the same domain contracts (`O2CloudService`,
`MetadataIndex`, `JobStore`, `PlanStore`, `fs_mapping`, `pagination`, `capabilities`, `_fs_private`),
with origin/account isolation (`SecretStore`, `MetadataIndex`, `verify_session_scope()`, `SyncEngine`)
wired end-to-end across CLI, SDK, MCP, Web, Daemon, and Desktop:

- **Python SDK (`sdk.py`):** context-managed `O2CloudClient` with typed exceptions, bounded HTTP
  `Range` streaming `read_text`, and allow-listed public DTOs (`to_public_dict()` on `MediaItem`,
  `Account`, `Plan`, `ShareLink`, `TrashItem`, and `Label` strips signed `url`s and unmodeled
  provider fields).
- **MCP (`mcp_server.py`):** least-privilege read-only remote inspection by default; local disk tools
  (`verify`, `sync_status`, `sync_plan`, `upload`, `download`) are disabled unless
  `--allow-local-root <dir>` is passed (with symlink rejection inside allowed roots); independent
  opt-in flags (`--allow-write`, `--allow-delete`, `--allow-share`, `--allow-signed-urls`,
  `--allow-local-read`/`--no-allow-local-read`, `--allow-local-write`/`--no-allow-local-write`);
  `confirm: true` on `o2cloud_rm(permanent=True)` and `o2cloud_trash_empty`; bounded Range-streaming
  `o2cloud_read_text`; 1 MiB `serve_stdio()` line cap; strict `inputSchema` pre-validation (rejecting
  non-nullable `null`); `isError` batch propagation; and MCP 2025-03-26 annotations +
  `structuredContent`.
- **Portable TUI (`tui.py`):** separated POSIX multibyte UTF-8 & Windows ConPTY (`msvcrt`) input
  decoders, non-blocking background workers, ANSI/OSC/BiDi & Rich markup sanitization, 48-column
  responsive tables, and `--plain` snapshot.
- **Streaming WebDAV (`webdav.py`):** chunked streaming GET with upstream Range forwarding (and
  O(chunk) slicing fallback), `X-Content-Type-Options: nosniff` + `Content-Security-Policy:
  default-src 'none'; sandbox` on `GET`/`HEAD`, bounded-spool PUT (`max_body_bytes` 413, Windows/NTFS
  filename checks), pre-body-read `_check_host()`/`_check_auth()`, 64 KiB non-PUT body cap (413),
  max 64 `<D:prop>` & `DOCTYPE`/`ENTITY` rejection, bounded 512-entry LRU `_dir_cache`, CRLF header
  sanitization, socket timeouts & thread cap (32), RFC 4918 preconditions (`201` vs `204`,
  `If-Match`/`If-None-Match`, same-authority `Destination` rejecting absolute targets without `Host`),
  process-wide `BandwidthLimiter`, TLS ≥ 1.2 (`--tls-cert`/`--tls-key`) + mandatory TLS (or explicit
  `--allow-insecure-http`) and auth on `--allow-remote`, and `read-supported` vs `write-experimental`
  capability profile.
- **Local Web Console & Product HTTP API v1 (`web_api.py`, `web_ui.py`):** loopback-only WCAG 2.2
  AA console + OpenAPI 3.1 (`/api/v1/openapi.json`) built without dynamic `innerHTML` or inline
  `onclick=`, safely escaped `<script id="o2cloud-boot" type="application/json">`, per-response
  cryptographic CSP nonces (no `'unsafe-inline'`), `X-Content-Type-Options`/`Referrer-Policy`/
  `Cross-Origin-Resource-Policy`/`Permissions-Policy`, strict `Host` + exact `Origin` +
  `Sec-Fetch-Site` + `X-O2Cloud-Token` guards, CRLF sanitization, safe integer query parsing (HTTP
  400), socket timeouts & thread cap, and `verify=true` required on `POST /api/v1/session/import`
  (HTTP 403 in `--read-only`, HTTP 400 in read-write). Zero O2 credentials leave the local backend.
- **User Daemon & Desktop (`daemon.py`, `desktop.py`):** OS single-instance lock, hardened POSIX Unix
  socket IPC (`XDG_RUNTIME_DIR` priority, `lstat()` fail-closed `0700` dir ownership, `S_ISSOCK`
  before unlink, `umask(0o077)` bind window, client socket ownership check, macOS 104-byte `sun_path`
  safe fallback), hardened opt-in OS autostart descriptors (`plistlib.dumps()`, quoted systemd
  `ExecStart`, executable & anti-symlink checks), `open_folder_command()` real-dir validation + `--`,
  and synchronized menu-bar/tray + desktop recovery workflows.
- **Sync, paths, pagination & durable jobs (`sync.py`, `paths.py`, `pagination.py`, `jobs.py`):**
  linear $O(N \cdot M)$ glob matcher (anti-ReDoS, max 256 chars / 500 patterns), leading `//`
  collapse in `normalize_remote()`, `O_NOFOLLOW`/`mkstemp` in resumable `.part` downloads, symlink
  rejection across `verify`/`download`/`upload`/`sync`, bounded cursor offsets (`<= 10_000_000`), and
  strict `job_id` path validation in `JobStore._events_path()`.
- **State migrations (non-destructive, tested with legacy v1 fixtures):**
  - Sync manifests: `v1 → v2` adds `schema_version`, `generation`, `local_root`, `remote_root`,
    `local_device_id`, `base_url`, and `account_id`; corrupt manifests are quarantined to
    `.corrupt.<ts>.bak` instead of silently resetting the baseline.
  - SQLite index: `v1 → v2` adds the `branches` coverage table and composite indexes while
    preserving existing rows.

## 12. Testing strategy

CI runs across pinned Linux (`ubuntu-24.04`), macOS ARM64 (`macos-26`), and Windows
(`windows-2022`) matrices with `uv sync --frozen`, SHA-40 pinned Actions, Ruff Bandit `"S"`, a
`security-audit` (`pip-audit`) job, and a clean wheel/sdist installed-package smoke job. SAPI traffic
is mocked with `respx`; real POSIX PTYs, subprocess contracts, kernel sockets, OS file locks,
1k/10k/100k SQLite benchmarks, and the 31-test security regression suite (`tests/test_security_audit.py`)
run locally and in CI. Live O2 Cloud SMS login and external client certification are tracked
separately in [`testing.md`](testing.md) and [`roadmap.md`](roadmap.md).

## 13. Security considerations

Secrets live in the keyring (origin/account-scoped, no silent cross-origin legacy fallback) or
environment only, never in files or logs. Passing secrets on `argv` warns on `stderr` (prefer
`--import-cookie -` and `O2CLOUD_WEBDAV_PASSWORD`). All config and state files (`config.toml`,
`session.json`, `index.db` + WAL/SHM, sync manifests/journals/trash, durable job JSON, daemon state &
Unix socket) use atomic user-only permissions (`0700` dirs / `0600` files via `_fs_private.py`).
Configured URLs and `browser_login()` enforce `https://`, cookies are marked `secure=True`, direct
downloads block private/loopback/link-local/off-origin SSRF targets, and redirects are capped at 3
hops without HTTP downgrade or cross-host `Cookie` forwarding. Allow-listed `to_public_dict()` DTOs
strip signed `url`s and unmodeled fields across `MediaItem`, `Account`, `Plan`, `ShareLink`,
`TrashItem`, and `Label`. `o2cloud serve web` is strictly loopback-only with zero-`innerHTML` DOM,
per-response CSP nonces, `X-O2Cloud-Token`, and strict `Host`/`Origin`/`Sec-Fetch-Site` checks;
`o2cloud serve webdav` enforces strict `Host` validation, `nosniff`/`sandbox` headers, pre-read limits,
and refuses non-loopback binds unless `--allow-remote`, `--auth-user`/`O2CLOUD_WEBDAV_PASSWORD`, and
`--tls-cert`/`--tls-key` (or explicit `--allow-insecure-http`) are provided. No `shell=True`, `eval`,
or `pickle`. See [`../SECURITY.md`](../SECURITY.md) and [`auditoria-seguridad.md`](auditoria-seguridad.md).

## 14. Distribution

Distributed as a Python wheel/sdist (`uv tool install` / `pipx` / `pip`) with optional `browser`
extra (Playwright), published via PyPI Trusted Publishing (OIDC) with SLSA build provenance
attestations (`actions/attest-build-provenance`). Opt-in user autostart descriptors
(`o2cloud daemon autostart`) cover macOS LaunchAgents (`plistlib`), Linux systemd user services
(quoted `ExecStart`), and Windows Startup scripts without requiring root.
