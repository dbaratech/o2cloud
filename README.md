# o2cloud

[![CI](https://github.com/dbaratech/o2cloud/actions/workflows/ci.yml/badge.svg)](https://github.com/dbaratech/o2cloud/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A scriptable, agent-friendly command-line client for **O2 Cloud** — the personal-cloud storage of
O2 / Telefónica España (`cloud.o2online.es`). The backend is reached
through the API namespace at `https://cloud.o2online.es/sapi/`.

`o2cloud` gives you `ls`, `upload`, `download`, `sync`, `share`, `trash`, and more from the terminal,
with a stable `--json` output contract and frozen exit codes so scripts and AI agents can drive it
reliably.

## Status and disclaimer

> **Unofficial interoperability client.** `o2cloud` is not affiliated with, endorsed by, or supported
> by O2 or Telefónica. There is no official public API; the client speaks an **undocumented
> API** reverse-engineered from observed traffic, so endpoints may change or break without notice.
>
> It is intended for an account owner to access **their own data**. You are responsible for complying
> with **O2's Terms of Service** and applicable law. **Use at your own risk.**

The command set, Python SDK, MCP server, TUI, streaming WebDAV bridge, local Web Console, and
per-user daemon/desktop controller are implemented against the observed O2 Cloud SAPI contract.
Known limits and certification boundaries:

- **Upload validation:** `upload` polls `get-validation-status` and reports explicit
  `validation_state` (`validated`, `validation_pending`, `rejected`, or `unknown`); files larger
  than the observed **4 GiB** SAPI limit are rejected in both `--dry-run` and execution.
- **Verification & deduplication:** `verify` defaults to `metadata_only` (pass `--verify-content`
  for streaming SHA-256 byte proof); `dedupe --trash-duplicates` revalidates live metadata and
  proves identical SHA-256 bytes before moving any candidate to trash.
- **JSON exceptions:** `cat` (raw bytes), `tui` (interactive), `mcp` (JSON-RPC stdio),
  `serve webdav`, and `serve web` are streaming/interactive and do not emit CLI `--json` envelopes.
- **Auth:** login is federated OIDC + SMS OTP with no silent refresh — re-run `o2cloud login` when
  a command exits `2`. Parser/usage errors exit `1` (exit `2` is strictly reserved for auth).
- **WebDAV profile:** read-only mode (`--read-only`) is `read-supported`; write mode is
  `write-experimental` until certified against each target client (Finder, Nautilus, Explorer,
  `rclone`).
- **Verification scope:** Automated suite (`pytest` + `respx` + real POSIX PTY + subprocess +
  kernel sockets + installed-wheel smoke) is verified locally on **macOS ARM64** and configured on
  GitHub Actions (`ubuntu-24.04`, `macos-14`, `windows-2022`). Native Windows 10 22H2 / Windows 11,
  macOS Intel, live O2 SMS login, real OS keychains, and external GUI/WebDAV/screen-reader clients
  are tracked separately as pending external certification (WSL counts as Linux).

See [`docs/roadmap.md`](docs/roadmap.md) for the live capability & audit traceability matrix
(`P0`–`P12`, `P0-01`–`P2-03`, and `SEC-01`–`SEC-22`), and
[`docs/auditoria-seguridad.md`](docs/auditoria-seguridad.md) for the full security audit and
remediation ledger.

## Features

- **Public Python SDK (`o2cloud.O2CloudClient`)** sharing the exact same validators, allow-listed public DTOs (`MediaItem`, `Account`, `Plan`, `ShareLink`, `TrashItem`, `Label`), pagination, and error taxonomy as CLI and MCP.
- **Full file management:** `ls`, `tree`, `stat`, `du`, `dedupe`, `verify`, `cat`, `url`, `upload`, `download`, `mkdir`, `mv` (including safe `--copy-and-trash` cross-parent folder workflow), `cp`, `rm` (`--permanent` requires `--yes`), `search`.
- **Safe 3-way `sync`:** OS file lock acquired before baseline read, manifest v2 (`v1→v2` migration) with corrupt quarantine, origin/account verification, unmounted-volume guard, incomplete-inventory delete protection, linear-time $O(N \cdot M)$ glob filtering (ReDoS-safe), recoverable local trash, applicable plans (`--save-plan` / `--apply-plan`), and bounded-memory `--watch` (`--max-history`, `--events`).
- **Durable jobs & restore simulation (`o2cloud jobs`):** persistent job queue (`queued | active | paused | needs_session | conflict | partial | failed | completed | cancelled`), conflict resolution, duplicate-free retry, inventory export (`o2cloud index export`), and `jobs restore-dry-run`.
- **Paginated SQLite WAL index (`o2cloud index` + `--cache`):** origin/account-isolated SQL-pushed `list`/`search` with opaque bounded cursors (`--limit` / `--cursor`), per-branch coverage (`complete | partial | stale | uncovered`), and reproducible 1k/10k/100k benchmarks.
- **Portable accessible TUI (`o2cloud tui`):** POSIX multibyte UTF-8 & Windows ConPTY input adapters, non-blocking background workers, ANSI/OSC/BiDi & Rich-markup sanitization, 48-column responsive layout, readable UTC dates, and `--plain` screen-reader snapshot.
- **Hardened streaming WebDAV (`o2cloud serve webdav`):** chunked streaming GET with Range forwarding, `nosniff` + `sandbox` CSP headers, bounded-spool PUT (`--max-body-size`), 64 KiB non-PUT / 64-prop XML DoS caps, 512-entry LRU directory cache, process-wide `--bwlimit`, RFC 4918 preconditions, strict `Host` validation (anti-DNS-rebinding), TLS ≥ 1.2 (`--tls-cert`/`--tls-key`), and mandatory auth + TLS (or explicit `--allow-insecure-http`) for `--allow-remote`.
- **Local Web Console & Product HTTP API v1 (`o2cloud serve web`):** loopback-only WCAG 2.2 AA console with all 6 views (Conectar, Archivos, Almacenamiento, Trabajos y conflictos, Compartidos y papelera, Preferencias y diagnóstico), OpenAPI 3.1 (`/api/v1/openapi.json`), zero-`innerHTML` DOM, per-response CSP nonces (no `'unsafe-inline'`), strict `Host`/`Origin`/`Sec-Fetch-Site` anti-DNS-rebinding, and `verify=true` enforcement on `POST /api/v1/session/import`.
- **Per-user daemon & desktop controller (`o2cloud daemon`, `o2cloud desktop`):** single-instance OS lock, hardened user-only (`0700`/`0600`) versioned Unix socket IPC (`XDG_RUNTIME_DIR`, `lstat`/`S_ISSOCK`/`umask`), hardened opt-in OS autostart descriptors, and synchronized menu-bar/tray + desktop recovery workflows.
- **Least-privilege `stdio` MCP server (`o2cloud mcp`):** read-only remote inspection by default; local disk tools are disabled unless `--allow-local-root <dir>` is passed; independent opt-in flags for writes (`--allow-write`), deletes (`--allow-delete`), public shares (`--allow-share`), signed URLs (`--allow-signed-urls`), and local read/write (`--allow-local-read`/`--allow-local-write`); `confirm: true` on permanent delete; bounded Range-streaming `o2cloud_read_text`; strict JSON Schema validation (rejecting non-nullable `null`); `isError` batch propagation; and allow-listed DTOs.
- **Bilingual CLI UX (`es`/`en` via `O2CLOUD_LANG`)** with ANSI/markup-sanitized human errors on `stderr` and machine JSON strictly on `stdout`.

## Install

The project targets **Python 3.11+** and is developed with [`uv`](https://docs.astral.sh/uv/).

### As a tool (recommended)

```bash
uv tool install o2cloud        # from PyPI once published, or:
uv tool install .              # from a checkout
o2cloud --help
```

### Browser login extra

Browser-assisted login uses Playwright, which is an optional extra:

```bash
uv tool install --with playwright --with-executables-from playwright .
playwright install chromium    # one-time Chromium download
```

### With pipx

```bash
pipx install .
o2cloud --help
```

## Authentication

O2's session requires the httpOnly **`JSESSIONID`** cookie **and** the `validationKey`; the token
alone returns 401. Login is federated OpenID Connect via Mi O2 (`t3.o2online.es/acceso`) and forces
**strong auth (SMS OTP)**, so it cannot be fully automated. There are two ways to log in:

### Browser login (recommended)

```bash
o2cloud login
```

A real browser window opens at the O2 login page (HTTPS only); **you** complete the login
(DNI/password + SMS — the CLI never types your password nor reads the OTP). When login finishes, the
CLI reads the cookies (including the httpOnly `JSESSIONID`) from the browser and stores them in the
OS keyring (with `--verify`, the session is validated in memory before persisting). On expiry, run
`o2cloud login` again. Flags: `--timeout <s>`, `--verify`, `--headless` (for tests only — cannot
pass SMS).

Requires the `browser` extra (see Install). Why not a fully silent OAuth refresh? See
[`docs/apk-analysis.md`](docs/apk-analysis.md).

### Manual cookie import (fallback, no Playwright)

Log in at `cloud.o2online.es`, then in DevTools open **Network**, filter `sapi`, pick any request,
**right-click → Copy → Copy as cURL**, and pipe the `-b` cookie value via `stdin` (validated in
memory before overwriting any existing keyring session when `--verify` is passed; passing a literal
cookie value via `argv` emits a `stderr` warning):

**macOS / Linux (Bash / Zsh):**

```bash
pbpaste | o2cloud login --import-cookie - --verify         # macOS
wl-paste | o2cloud login --import-cookie - --verify        # Linux (Wayland)
xclip -o -sel clip | o2cloud login --import-cookie - --verify  # Linux (X11)
```

**Windows (PowerShell):**

```powershell
Get-Clipboard | o2cloud login --import-cookie - --verify
```

Verify installation and session health:

```bash
o2cloud doctor
o2cloud ls / --limit 20
```

Agents can also inject `O2CLOUD_COOKIE` and `O2CLOUD_TOKEN` directly (see
[`docs/agent-usage.md`](docs/agent-usage.md)).

No credentials are ever stored in files or in this repository. Secrets live only in the OS keyring
(scoped by profile, origin, and account) or in `O2CLOUD_*` environment variables. Note that
`o2cloud logout` ends the session on O2's server and then removes the local credentials and
`session.json`; `--local-only` skips the server call (see [`SECURITY.md`](SECURITY.md)).

## Usage

```bash
o2cloud --version
o2cloud quota --json
o2cloud ls / --json
o2cloud upload ./photo.jpg --to /Pictures --json
o2cloud download /Pictures/photo.jpg --to ./ --json
o2cloud rm /Pictures/photo.jpg --json
```

With `--json`, only the JSON result goes to **stdout**; logs and progress go to **stderr**, and the
command never prompts. Global options are accepted before **or** after the command:
`--json`, `--verbose/-v`, `--quiet/-q`, `--profile <name>`, `--version`.

### Command reference

| Command | Purpose |
| --- | --- |
| `login` / `logout` / `whoami` / `doctor` | authenticate (`--import-cookie -` via stdin, `--verify` validates before persisting), end the session on O2's server and clear local credentials (`--local-only` to skip the server), show identity, run health diagnostics (`--offline`) |
| `account` / `quota` | storage usage (`--counts` for per-type item counts) and plan details |
| `ls [remote]` / `tree [remote]` | list a folder (`--sort`, `--reverse`, `--type`, `--min-size`/`--max-size`, `--cache`, `--limit`/`--cursor`) / recursive listing (`--max-depth/-L`, `--type`, `--no-detail`) |
| `stat <remote>` / `du [remote]` / `cat <remote>` / `url <remote>` | file/folder metadata / recursive usage breakdown (`--cache`) / stream raw bytes to stdout / print signed download URL |
| `verify <local> <remote>` / `dedupe [remote]` | backup verification (`metadata_only` default, `--verify-content` for SHA-256) / duplicate candidates (`--by`, `--keep`, `--cache`, SHA-256-proven `--trash-duplicates --yes`) |
| `upload <local...> [--to <remote>]` | upload files/dirs (4 GiB limit enforced in `--dry-run` & live); `--recursive/-r`, `--dry-run`, `--exclude/-x`, `--jobs/-j`, `--bwlimit`, `--force/--skip/--rename` |
| `download <remote...> [--to <local>]` | download files/dirs with verifiable `--resume` (`.part.meta.json`); `--recursive/-r`, `--dry-run`, `--exclude/-x`, `--jobs/-j`, `--bwlimit`, `--force/--skip/--rename` |
| `mkdir <remote>` | create a folder (`--parents/-p` for nested paths) |
| `mv <src> <dst>` / `cp <src> <dst>` | move/rename (`--copy-and-trash` for safe cross-parent folder move) / copy (`--recursive/-r`); `--force/--skip/--rename` |
| `rm <remote>` | delete (to trash by default; `--permanent --yes` required for hard delete) |
| `search <query>` | search (`--in <folder>`, `--type`, `--glob/-g`, `--min-size`/`--max-size`, `--cache`, `--limit`/`--cursor`) |
| `labels` | list remote albums / labels (`--shared/--no-shared`) |
| `share create/list/revoke` | share links (single/multi-item media sets & folders, verified `--expires`, `--description/-d`, `--type`) |
| `trash ls/restore/empty` | paginated `trash ls [--limit/--cursor] [-t …]`, batch `trash restore <id...>`, confirmed `trash empty --yes` |
| `sync <local> <remote>` | locked 3-way sync (`--up/--down/--two-way`, `--dry-run`, `--save-plan`/`--apply-plan`, `--delete`, `--max-deletes`/`--confirm-deletes`, `--verify-content`, `--watch --max-history --events`, `--status`, `--reset-baseline`) |
| `jobs list/show/pause/cancel/retry/resolve/restore-dry-run` | inspect & manage durable jobs, resolve conflicts, retry unfinished items, simulate inventory restore |
| `index refresh/status/clear/search/du/dedupe/export` | per-profile SQLite WAL metadata cache & portable non-secret inventory export |
| `tui [remote]` | portable Rich explorer (`--cache`, `--read-only`, `--sort`, `--download-dir`, `--snapshot`, `--plain`, `--width`) |
| `serve webdav` / `serve web` | streaming RFC 4918 WebDAV bridge (`--read-only`, `--max-body-size`, `--tls-cert`/`--tls-key`, `--allow-remote`, `--allow-insecure-http`, `O2CLOUD_WEBDAV_PASSWORD`) / loopback-only local Web Console & Product API v1 (nonce CSP, anti-DNS-rebinding, `/api/v1/openapi.json`) |
| `daemon start/status/pause/resume/stop/autostart` | per-user background coordinator with single-instance lock, hardened `0700`/`0600` local IPC, and opt-in autostart |
| `desktop [--status]` | desktop window & synchronized menu-bar/tray controller |
| `mcp` | least-privilege JSON-RPC 2.0 `stdio` MCP server (read-only remote by default; `--allow-write`, `--allow-delete`, `--allow-share`, `--allow-signed-urls`, `--allow-local-root`, `--allow-local-read`/`--allow-local-write`, `--list-tools`) |
| `config get/set/unset/profiles` | manage local non-secret config and profiles |

## Using it from an agent or script

The machine interface is a stability contract:

- **Streams.** With `--json`, only the JSON result goes to stdout; logs go to stderr.
- **Success envelope:** `{"ok": true, "command": "<name>", "data": <result>}`.
- **Error envelope:** `{"ok": false, "command": "<name>", "error": {"code": "<slug>", "message": "...", "detail": {...}}}`.
- **Batch envelope:** `data` is a per-item array; each item carries a `status`
  (`ok | skipped | conflict | failed`). `ok` is `true` only when every item is `ok`/`skipped`.

See [`docs/agent-usage.md`](docs/agent-usage.md) for the full guide, including the environment-variable
auth pattern and human-in-the-loop renewal.

### Exit codes (frozen at 1.0)

| Code | Meaning |
| --- | --- |
| 0 | success |
| 1 | generic / usage error |
| 2 | authentication failure |
| 3 | not found |
| 4 | destination conflict (non-clobber) |
| 5 | network / transport |
| 6 | rate limited (HTTP 429) |
| 7 | insufficient quota |
| 8 | partial batch failure |

**Batch aggregation precedence:** single item → that item's code; a batch with one outcome → that
outcome's code; a mixed batch → any hard `failed` ⇒ 8, else any `conflict` ⇒ 4, else 0.

## Configuration and secrets

- **Non-secret config & private state:** non-secret settings (HTTPS base URLs, user-agent, OIDC
  parameters, defaults) live in a TOML file under the platform config directory, namespaced per
  profile. Override the location with `O2CLOUD_CONFIG_DIR`. Every `O2CLOUD_*` environment variable
  overrides the corresponding config key. Config files, `session.json`, SQLite `index.db`, sync
  manifests/journals/trash, and daemon state are written atomically with user-only permissions
  (`0700` dirs / `0600` files).
- **Secrets:** credentials live only in the OS keyring (service `o2cloud:<profile>`, scoped by
  origin and account without silent cross-origin fallback) or in the environment:
  `O2CLOUD_USERNAME`, `O2CLOUD_PASSWORD`, `O2CLOUD_TOKEN`, `O2CLOUD_COOKIE`, and
  `O2CLOUD_WEBDAV_PASSWORD`. They are **never** written to files. Passing secrets via `argv`
  (`--import-cookie <value>`, `--auth-password`) prints a `stderr` warning — prefer
  `--import-cookie -` and `O2CLOUD_WEBDAV_PASSWORD`. See [`.env.example`](.env.example).
- **Profiles, HTTPS & SSRF:** `--profile <name>` (default `default`, eagerly validated) namespaces
  config, keyring entries, `session.json`, SQLite index, and sync manifests by
  `(profile, base_url, account_id)` to prevent cross-account or cross-origin credential reuse.
  Configured endpoints must use `https://`, session cookies are marked `secure=True`, download URLs
  block private/loopback/link-local/off-origin SSRF targets, and redirects are capped at 3 hops
  without HTTP downgrade or cross-host `Cookie` forwarding.
- **Server-side logout:** `o2cloud logout` ends the session on O2's server
  (`POST /sapi/login?action=logout`) and then clears scoped and legacy keyring entries plus
  `session.json`. Local credentials are removed even if O2 is unreachable; in that case the
  command exits non-zero and says the remote session is still valid (see
  [`SECURITY.md`](SECURITY.md)).

## Development

```bash
uv sync --frozen --extra dev   # or: uv pip install -e ".[dev]"
uv run ruff check .            # lint + Bandit ("S") security rules
uv run ruff format --check .   # formatting
uv run mypy src                # strict type-check
uv run pytest -q               # tests
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the full development workflow, and
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the design overview.

## Documentation

- [`docs/roadmap.md`](docs/roadmap.md) — implemented capability matrix and prioritized roadmap (`P0`–`P12`, `P0-01`–`P2-03`, `SEC-01`–`SEC-22`).
- [`docs/auditoria-producto.md`](docs/auditoria-producto.md) — product, platform, API, CLI, MCP, and UX audit with implementation criteria (Spanish).
- [`docs/auditoria-seguridad.md`](docs/auditoria-seguridad.md) — security audit and full `SEC-01`–`SEC-22` remediation ledger (Spanish).
- [`docs/auditoria-qa.md`](docs/auditoria-qa.md) — black-box product QA audit, findings `F-001`–`F-031`, and how to run the `qa/` battery (Spanish).
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — architecture and design.
- [`docs/api-reference.md`](docs/api-reference.md) — the observed SAPI contract (confirmed vs best-effort).
- [`docs/apk-analysis.md`](docs/apk-analysis.md) — Android app analysis and headless-feasibility verdict.
- [`docs/agent-usage.md`](docs/agent-usage.md) — driving `o2cloud` from an agent or script.
- [`docs/testing.md`](docs/testing.md) — testing guide.
- [`SECURITY.md`](SECURITY.md) — security policy and the legal/interoperability notice.

## License

[MIT](LICENSE) © 2026 David Baratech.
