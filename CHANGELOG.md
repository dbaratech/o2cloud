# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- **Security Audit Remediation (`SEC-01` – `SEC-22`):**
  - **Local Web Console & API hardening (`SEC-01`, `SEC-02`, `SEC-11`, `SEC-14`, `SEC-17`, `SEC-22`):**
    removed all dynamic `innerHTML` and inline `onclick=` handlers in `web_ui.py` (DOM built via
    `createElement`/`textContent`/`addEventListener`); safely escaped `BOOT` JSON against
    `</script>` and line-separator breakouts; enforced per-response CSP nonces without
    `'unsafe-inline'` plus `form-action 'self'`, `base-uri 'none'`, `frame-ancestors 'none'`,
    `object-src 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
    `Cross-Origin-Resource-Policy: same-origin`, and `Permissions-Policy`; added strict `Host`
    validation (anti-DNS-rebinding), exact `Origin` scheme+host+port and `Sec-Fetch-Site` checks,
    CRLF header sanitization, safe integer query parsing (HTTP 400), socket timeouts + thread cap,
    and required `verify=true` on `POST /api/v1/session/import` (403 in `--read-only`).
  - **WebDAV hardening & TLS (`SEC-02`, `SEC-08`, `SEC-10`, `SEC-11`, `SEC-16`, `SEC-21`):**
    added strict `Host` validation, `X-Content-Type-Options: nosniff` +
    `Content-Security-Policy: default-src 'none'; sandbox` on `GET`, non-loopback guard inside
    `create_webdav_server()`, pre-body-read `_check_host()`/`_check_auth()` and size caps (64 KiB
    non-PUT → 413, max 64 `<D:prop>` elements, DTD/ENTITY rejection), bounded LRU `_dir_cache`
    (512 entries), CRLF header sanitization, Windows/NTFS filename validation on `PUT`, rejection
    of absolute `Destination` without `Host`, and `--tls-cert`/`--tls-key` (TLS ≥ 1.2) plus
    mandatory TLS or explicit `--allow-insecure-http` when `--allow-remote` is enabled.
  - **Origin/account isolation & profile/config/autostart hardening (`SEC-03`, `SEC-04`, `SEC-12`,
    `SEC-14`, `SEC-16`, `SEC-19`, `SEC-20`):**
    wired origin+account-scoped `SecretStore`, `MetadataIndex`, `verify_session_scope()`, and
    `SyncEngine` manifest `account_id`/`base_url` verification across all CLI/SDK/MCP/Web/Daemon/
    Desktop entrypoints; blocked silent cross-origin legacy keyring fallback and cleared both
    scoped and legacy secrets on `logout`; enforced `normalize_profile()` eagerly in
    `resolve_state()`, `state_dir()`, and all offline commands/constructors; escaped control
    characters in `_toml_scalar()`; generated macOS plists via `plistlib.dumps()`, safely quoted
    systemd units, validated autostart executables and symlink confinement; enforced atomic
    `0700`/`0600` permissions via `_fs_private.py` for config, `session.json`, `index.db`, sync
    manifests/journals/trash; verified browser `login --verify` in memory before persisting; added
    `stderr` warnings for secrets passed via `argv`; used `hmac.compare_digest` on OIDC `state`,
    case-insensitive cookie domain matching, and allow-listed `to_public_dict()` DTOs on `Account`,
    `Plan`, `ShareLink`, `TrashItem`, and `Label`; documented local-only `logout` in `SECURITY.md`.
  - **HTTP client SSRF/TLS, secret redaction & terminal safety (`SEC-05`, `SEC-07`, `SEC-15`):**
    required `https://` in configured URLs and `browser_login()`, marked session cookies
    `secure=True`, blocked private/loopback/link-local/off-origin download URLs and replaced
    unbounded `follow_redirects=True` with controlled redirects (max 3 hops, no HTTP downgrade, no
    cross-host `Cookie` forwarding); upgraded `logging.redact()`, `RedactingFilter`,
    `_redact_detail()`, `O2CloudError`, `BatchItem`, and human error output to scrub JSON/quoted
    secrets, `Authorization: Basic/Bearer/OAuth`, full `Cookie`/`Set-Cookie` headers, signed `k=`
    query params, and formatted exception tracebacks; sanitized ANSI/OSC/BiDi control sequences
    and Rich markup in `output.py` and `tui.py`.
  - **Daemon IPC, MCP least privilege, path/symlink/ReDoS & CI supply chain (`SEC-06`, `SEC-08`,
    `SEC-09`, `SEC-10`, `SEC-13`, `SEC-14`, `SEC-17`, `SEC-18`):**
    hardened POSIX Unix socket creation/IPC (`XDG_RUNTIME_DIR`, `lstat()` fail-closed `0700` dir
    checks, `S_ISSOCK` unlink guard, `umask(0o077)` bind window, client socket ownership/mode
    verification); added independent MCP flags `--allow-share`, `--allow-signed-urls`,
    `--allow-local-read`, `--allow-local-write`, disabled local disk MCP tools unless
    `--allow-local-root` is set, required `confirm: true` on `o2cloud_rm(permanent=True)`,
    bounded streaming `read_text` via HTTP `Range` and 1 MiB `serve_stdio()` line limit, rejected
    non-nullable `null` tool args; enforced `classify_local_entry()` symlink rejection across
    `verify()`, `_download_dir()`, `SyncEngine._apply()`, `open_folder_command()` (with `--`),
    and `O_NOFOLLOW`/`mkstemp` in resumable `.part` downloads; collapsed leading `//` in
    `normalize_remote()`; replaced backtracking glob regex in `sync.py` with linear $O(N \cdot M)$
    matcher + bounds; capped pagination cursor offsets and hardened `JobStore._events_path()`;
    enabled Ruff Bandit (`"S"`) rules, 40-char SHA action pinning, `uv sync --frozen`,
    `ubuntu-24.04`, `pip-audit` CI job, and `actions/attest-build-provenance` in `publish.yml`.
  - Added dedicated 31-test security regression suite (`tests/test_security_audit.py`).

### Changed

- **`logout` now ends the session on O2's server.** It calls `POST /sapi/login?action=logout`
  (confirmed live: the session is rejected with HTTP 401 afterwards) before removing the local
  keyring entries and `session.json`. Until now it only deleted local credentials and the
  `JSESSIONID` stayed valid on O2's side for hours. The JSON result gains `server_session`
  (`revoked` · `already_invalid` · `none` · `not_attempted`, plus `reason`); `revoked` is
  reported only after a follow-up request confirms O2 rejects the session. Local credentials
  are always removed; if the session cannot be ended the command exits with the error's code
  (e.g. `5`) and `detail.server_session = "not_revoked"` (or `"unconfirmed"`). A session bound to another origin is never
  sent (`reason: "origin_mismatch"`). New `--local-only` flag keeps the previous offline
  behaviour. **Behaviour change for scripts:** `logout` with stored credentials now needs
  network access unless `--local-only` is passed.

### Fixed

- **Auth findings from the QA audit (`F-032`, `F-009`, `F-011`, `F-012`):**
  - `whoami`/`account` returned an empty identity: `GET /sapi/profile?action=get` nests it under
    `data.user.generic` (and phones under `data.user.phones`). `Account` now unpacks that shape,
    keeps flat payloads working and `to_public_dict()` allow-listed. With an `account_id`
    available, `login --verify` finally activates account isolation (`SEC-03`) on real accounts.
  - `SecretStore.get()` no longer falls back to the legacy unscoped `o2cloud:<profile>` keyring
    entry for a non-default origin when `session.json` is absent, so a stored session is not
    sent to another origin.
  - `o2cloud doctor` exits `2` (`auth`) instead of `8` when every failed check is an
    authentication failure.
  - `login` without Playwright no longer repeats the install hint.
  - A successful `login` now retires every other stored entry of the profile and origin
    (legacy, origin-only, or scoped to the previously verified account), so a superseded
    session cannot be picked up again if `session.json` is lost. A failed `--verify` still
    leaves the existing session untouched. The local web console's session import follows
    the same rule, and a `session.json` with the wrong shape no longer blocks `login`.
  - `doctor` reports a well-formed `config.toml` holding a rejected value as a failed
    `config` check instead of silently diagnosing the defaults.
- **Accepted uploads no longer crash:** the live upload host answers
  `"success": "Media uploaded successfully"` (text, not a JSON boolean). `UploadResult`
  declared `success` as a strict boolean, so every accepted upload ended in an uncaught
  `ValidationError` after the file was already stored: no JSON envelope, no item id. The model
  now accepts the text form (and numeric ids). Found by the first live QA run.
- **Frozen exit codes through the declared console entry point:** `o2cloud.cli:entrypoint`
  called `app(standalone_mode=False)` and discarded the exit code Typer returns in that mode, so
  every domain error (auth `2`, not found `3`, conflict `4`, command-level usage `1`, batch
  aggregates…) exited `0` on a clean install; only parser errors exited `1`. `entrypoint()` now
  propagates the returned code. Covered by `tests/test_entrypoint_exit_codes.py` (real
  `sys.exit(entrypoint())` subprocesses) and by the black-box QA battery in `qa/`
  (see [`docs/auditoria-qa.md`](docs/auditoria-qa.md), finding `F-004`).
- `o2cloud doctor` no longer truncates its credentials message: the text
  `(cookie:<source>, token:<source>)` looked like a `Cookie:` header to the secret redactor and was
  cut to `(cookie:***REDACTED***`. It now reads `(cookie_source=…, token_source=…)`. The
  over-eager redaction itself is still open (`F-006` in `docs/auditoria-qa.md`).
- The opt-in live smoke test (`tests/test_live_smoke.py`) now builds its secret store with
  `build_secret_store()`, so it finds sessions stored under the origin/account-scoped keyring
  service instead of only the legacy `o2cloud:<profile>` entry.

### Added

- **Product Audit Roadmap (`P0-01` – `P2-03`):**
  - **Sync safety & integrity (`P0-01`, `P0-02`):** OS file-locked `SyncLock` acquired before
    reading the baseline, non-destructive manifest `v1 → v2` migration with corrupt-manifest
    quarantine backups, unmounted-volume `st_dev` halt (`--allow-volume-change` / `--create-local`),
    destructive batch threshold (`--max-deletes` / `--confirm-deletes <plan_id>`), recoverable local
    trash, incomplete-inventory delete blocking, `--verify-content` SHA-256 first-sync equivalence,
    and edit-vs-delete conflict preservation across all three sync directions.
  - **Transfer & cleanup integrity (`P0-03`, `P0-04`):** atomic `.part.meta.json` resume sidecars
    verifying origin, `item_id`, `ETag`, `Content-Range`, and final byte length; 4 GiB upload limit
    enforced in `--dry-run` and execution; `UploadResult.validation_state` polling; explicit
    `verify --verify-content` (`metadata_only` vs `content_sha256`); SHA-256 content proof and live
    metadata revalidation before `dedupe --trash-duplicates`; explicit `--yes` required on
    `rm --permanent`.
  - **Isolation & portable filesystem mapping (`P0-05`, `P0-06`):** origin/account-scoped keyring &
    session verification, `0700`/`0600` state permissions, host-scoped cookies, allow-listed public
    DTOs (`MediaItem.to_public_dict()` stripping signed URLs), SQLite index schema v2 (`branches`
    coverage table + `v1 → v2` migration), MCP `--allow-local-root` confinement, non-loopback WebDAV
    auth guard, and `fs_mapping.py` (NTFS/exFAT/APFS/POSIX preflight, reserved names, case/NFC-NFD
    collision detection, symlink/reparse handling, empty directory preservation).
  - **SDK, CLI/MCP parity, onboarding & portable TUI (`P1-03`, `P1-06`, `P1-07`, `P2-01`):**
    public `O2CloudClient` SDK, parser exit-1 JSON normalization (reserving exit `2` for auth),
    validate-before-persist `login`, enhanced `doctor`, bilingual `es`/`en` human i18n, strict MCP
    `inputSchema` validation + `isError` propagation + parity tools, POSIX multibyte UTF-8 & Windows
    ConPTY TUI decoders, non-blocking TUI worker threads, 48-col responsive render, `--plain`
    screen-reader snapshot, and pinned multi-OS CI matrix + clean wheel/sdist smoke job.
  - **Pagination, durable jobs, file/share/trash flows & streaming WebDAV (`P1-01`, `P1-02`, `P1-04`, `P1-05`):**
    opaque cursor pagination (`--limit` / `--cursor`), SQL-pushed SQLite queries + 1k/10k/100k
    benchmarks, `o2cloud jobs` durable queue + `--save-plan`/`--apply-plan` + bounded `--watch`
    (`--max-history`, `--events`) + `index export` & `jobs restore-dry-run`, ambiguous-name
    `ConflictError` with `candidates[]`, safe `mv --copy-and-trash`, multi-item `share create` with
    verified expiry & partial failure recovery, paginated/batch `trash`, SAPI capability registry
    (`capabilities.py`), and streaming WebDAV GET/Range forwarding + bounded-spool PUT + process-wide
    `BandwidthLimiter` + RFC 4918 preconditions.
  - **Local Web Console, Product API v1, User Daemon & Desktop/Tray (`P2-02`, `P2-03`):**
    loopback-only WCAG 2.2 AA Web Console (`o2cloud serve web`) + versioned Product HTTP API v1 +
    OpenAPI 3.1 (`/api/v1/openapi.json`), per-user session daemon (`o2cloud daemon`) with single-instance
    OS lock, `0600` versioned IPC & opt-in OS autostart, and `o2cloud desktop` window & synchronized
    tray controller.
- `o2cloud login --import-cookie -` and `--import-token -` to read credentials from `stdin` without
  exposing them in shell history or `argv`, plus `--verify` to immediately run a read-only `whoami`
  validation.
- `o2cloud url <remote>` to print/emit the self-authenticated absolute download URL for a remote
  file (suitable for piping into `curl`, `mpv`, `ffmpeg`, etc.).
- `o2cloud verify <local> <remote>` (`--exclude` / `-x`) for read-only local ↔ remote file and
  directory backup verification (exits `0` on match, `4` on size mismatch or missing entries).
- `--dry-run` and repeatable `--exclude` / `-x <glob>` on `upload` and `download` (previewing
  actions and conflict outcomes with zero local or remote mutations).
- Size parser (`parse_size`: `B`, `K`/`KB`/`KiB`, `M`/`MB`/`MiB`, `G`/`GB`/`GiB`, `T`/`TB`/`TiB`)
  and `--min-size` / `--max-size` filters on `ls`, `search`, and `sync` (protecting baselined files
  that exceed size filters from accidental `--delete`).
- `o2cloud share create --description` (`-d`), `o2cloud share list --type media|folder`, and
  `o2cloud trash ls --type folder|file|picture|video|audio`.
- Byte-throughput throttling (`--bwlimit`, e.g. `--bwlimit 5M`) via a shared thread-safe
  `BandwidthLimiter` token bucket on `upload`, `download`, `sync`, and `serve webdav`.
- `o2cloud dedupe [remote]` for duplicate file auditing (`--by etag|name-size|name|size`,
  `--keep oldest|newest|shortest|first`, `--min-size`/`--max-size`, `--cache`) with optional safe
  soft-delete cleanup (`--trash-duplicates --yes`, `--dry-run`).
- Continuous polling sync (`o2cloud sync --watch [--interval 60] [--max-runs N]`), stopping cleanly
  on `SIGINT` and halting immediately with exit `2` on `AuthError`.
- Native zero-dependency JSON-RPC 2.0 `stdio` MCP server (`o2cloud mcp [--allow-write]
  [--allow-delete] [--list-tools]`) exposing typed tools and `o2cloud://quota|root|labels`
  resources (read-only by default, with offline SQLite `cache: true` support and zero stdout
  pollution).
- Per-profile local SQLite WAL metadata index (`o2cloud index refresh|status|clear|search|du|dedupe`
  and `--cache` on `search`, `du`, `dedupe`, `tui`) storing strictly non-secret metadata under
  `state_dir(profile)/index.db` (`0600` permissions, zero signed URLs or credentials).
- Zero-dependency local RFC 4918 WebDAV bridge (`o2cloud serve webdav [--host 127.0.0.1]
  [--port 8080] [--read-only] [--auth-user/--auth-password] [--cache-ttl] [--bwlimit]`),
  supporting `OPTIONS`, `PROPFIND` (Depth 0/1), `GET`/`HEAD` (with HTTP `Range`), `PUT`, `MKCOL`,
  `DELETE` (soft-delete), `MOVE`, and `COPY` for Finder, Nautilus, NAS tools, and `rclone`
  (`crypt` / `chunker`).
- Interactive `ncdu`-inspired Rich TUI disk-usage & file explorer (`o2cloud tui [remote]
  [--cache] [--read-only] [--sort size|name|date] [--download-dir] [--snapshot]`) with proportional
  usage bars, live filtering, metadata inspector, downloads, signed URLs, and confirmed soft-delete.

### Changed

- `O2CloudService.tree()` now traverses directly by `folder_id` (`O(N)` folder-list calls instead
  of `O(depth * N)` root re-walks).
- `O2CloudService.upload()` now uses a thread-safe per-operation remote-name cache (single
  `GET /media` listing per destination folder, atomic `--rename` collision reservation under
  `--jobs > 1`, and zero remote-existence lookups under `--force` / `sync`).
- Updated [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`docs/agent-usage.md`](docs/agent-usage.md),
  [`docs/testing.md`](docs/testing.md), [`docs/roadmap.md`](docs/roadmap.md), and root `--help` to
  reflect the complete CLI surface and confirmed SAPI endpoints.

## [0.6.0] - 2026-12-08

### Added

- Recursive directory download (`o2cloud download <remote> --recursive` / `-r`), preserving remote
  folder hierarchies under the local destination, rejecting remote folders cleanly with `UsageError`
  when `-r` is omitted, and enforcing path-traversal confinement on every folder and file entry.
- Sync exclusion filters (`--exclude` / `-x <glob>`, repeatable) and `.o2cloudignore` auto-loading
  (`--ignore-file <path>` / `--no-ignore-file`), applied consistently across local, remote, and
  baseline diffing so excluded paths are never transferred or deleted.
- `o2cloud mkdir --parents` (`-p`) to create intermediate remote folders via `ensure_folder()`.
- `o2cloud tree --max-depth` (`-L N`) to limit recursion depth.
- `o2cloud ls --sort name|size|date`, `--reverse`, and `--type folder|file|picture|video|audio`.
- `o2cloud search --in <folder>`, `--type <mediatype>`, and `--glob` (`-g`) for folder-scoped,
  type-filtered, and wildcard searches.
- `o2cloud labels` (`LabelsApi` over confirmed `POST /sapi/label?action=get`) for read-only
  album/label listings with pagination and repeat-page loop protection.
- `o2cloud quota --counts` to include per-type media counts (`GET /sapi/media/<type>?action=count`).
- `o2cloud du [remote]` (`--max-depth` / `-L`) for recursive remote storage summaries with per-type
  and rolled-up subfolder breakdowns.
- Bounded concurrent transfers (`--jobs` / `-j`, 1–8, default `1`) on `upload`, `download`, and
  `sync`, backed by a thread-safe cookie jar in `SapiClient`, sequential folder pre-creation, and
  serialized manifest commits.
- Clean human-readable tables and summaries (non-`--json` mode) for `ls`, `tree`, `search`, `stat`,
  `whoami`, `account`, `quota`, `du`, `labels`, `share`, `trash`, and `sync` (`--json` envelopes
  remain strictly unchanged).
- `o2cloud doctor` (`--online/--offline`) read-only diagnostics for config TOML, credential presence
  and required `JSESSIONID`/`validationKey` cookie keys (zero secret leakage), session metadata,
  optional Playwright extra, and live SAPI session health.
- Recursive folder copy (`o2cloud cp <src> <dst> --recursive` / `-r`) with self-copy protection and
  conflict policies, `o2cloud tree --type`, and `o2cloud cat <remote>` streaming raw file bytes to
  stdout for shell pipelines.
- `o2cloud config unset <key>`, `o2cloud config profiles`, and offline `o2cloud sync --status` /
  `--reset-baseline` (lock-safe baseline inspection and reset without deleting files).

### Fixed

- `SyncEngine._scan_local()` now automatically skips internal download sidecar/temp files
  (`.o2cloud-*.part`, `.*.o2cloud.part`) so interrupted sync downloads are never uploaded back.
- Fixed bare numeric item-id resolution in `stat`, `mv`, `cp`, and `rm` (passing the raw target to
  `PathResolver.resolve_item()` instead of a pre-normalized `/<id>` path), and enriched subfolder
  `stat` output with real `date` and `folder_id` metadata.

### Security

- `SyncEngine._apply()` now confines `delete_local` targets to the resolved local sync root
  (matching the existing `download` traversal guard).

## [0.5.0] - 2026-12-07

### Added

- Prioritized project status and backlog tracker ([`docs/roadmap.md`](docs/roadmap.md)).
- Recursive directory upload (`o2cloud upload <dir> --recursive` / `-r`), creating missing remote
  subdirectories and rejecting directories cleanly with `UsageError` when `-r` is omitted.
- Streaming atomic downloads (`SapiClient.stream_download_url`) with HTTP status validation and
  resumable `--resume` support (`HTTP Range` + `If-Range` + `.part` preservation on transport error).
- Rich transfer progress bars rendered strictly to `stderr` (`src/o2cloud/progress.py`) for
  `upload`, `download`, and `sync` (automatically disabled under `--json` and `--quiet`).
- Large-file upload safeguards: pre-flight 4 GiB SAPI limit check (`QuotaError`) and
  `acceptasynchronous=true` for files over 50 MiB (matching the official web uploader).
- Media listing pagination (`MediaApi.list_all`, `TrashApi.list`) while `more` is `True`, with a
  repeat-page loop guard.
- Request rate limiting in `SapiClient` driven by `config.request_rate_per_sec` and redacted
  `DEBUG`/`INFO` diagnostic logging across transport, service, and sync operations.
- Opt-in read-only live smoke test (`tests/test_live_smoke.py`, marked `@pytest.mark.live` and gated
  behind `O2CLOUD_LIVE=1`), plus expanded unit-test coverage for `SyncEngine.run()`, `ShareApi`,
  `TrashApi`, `AuthApi`, and file/folder service operations.

### Fixed

- Aligned SAPI transport and resource wrappers with the live O2 Cloud backend and official web portal
  contract:
  - Hierarchical folder traversal via `GET /sapi/media/folder/root?action=get` and
    `GET /sapi/media/folder?action=list&parentid=<id>`, plus folder-scoped media listing
    (`folderid=`) and real pagination (`offset=`).
  - Batch metadata detail (`POST /sapi/media/<type>?action=get {data:{ids:[…]}}`) now resolves
    names, sizes, URLs, and `folder` ids across all four media types (`files`, `pictures`,
    `videos`, `audios`).
  - Upload now uses `folderid`, `X-deviceid: web-…`, and `Origin`/`Referer` headers (fixing a live
    HTTP 401 against `upload.cloud.o2online.es`).
  - `SapiClient._parse_envelope()` accepts empty HTTP 2xx responses (confirmed on folder deletion).
  - `mv` now supports in-place file rename and cross-folder file moves via
    `POST /sapi/upload/<type>?action=save-metadata`; `cp` uses `{id, parentid, name}`; `rm` uses
    `softdelete=true` / `POST /sapi/media?action=delete` for files and `softdelete` / `delete` for
    folders.
  - `trash` now uses `POST /sapi/media/trash?action=get` (cursor-paginated), `action=empty`,
    `POST /sapi/media?action=restore`, and `POST /sapi/trash/folder?action=restore`.
  - `share` now supports both media sets (`media/set`) and shared folders (`link/folder`, `link`).
- `SyncEngine.run()` now inspects `BatchItem` outcomes (never advancing the manifest on failed
  transfers), persists real post-upload `id`/`etag` and recomputed post-download local signatures,
  creates missing remote parent folders, coalesces identical first-run items into the baseline,
  recovers stale `SyncLock` files from dead PIDs, and returns exit code `4` (conflicts) or `8`
  (transfer failures) from `o2cloud sync`.
- `PathResolver.resolve_item()`, `MediaApi.search()`, and `O2CloudService.stat()` now enrich sparse
  listings on demand so filename lookups work against real sparse SAPI responses.
- `mv`, `cp`, and `rm` now honour `--skip`/`--rename` conflict policies, avoid false self-conflicts
  when moving a file to another folder with the same name, support folder rename (`mv`) and folder
  deletion (`rm`), reject unsupported cross-parent folder moves clearly, and iterate `--rename`
  suffixes safely (including dotfiles and multi-dot names).
- `tree` now tracks visited folder ids to prevent infinite recursion if the backend ignores
  `parent_id`.
- Fixed repository URLs (`dbaratech/o2cloud`), root CLI `--help`, `CONTRIBUTING.md` release steps,
  stale docstrings, and Playwright isolation in `tests/test_cli.py`.

## [0.4.0] - 2026-07-27

### Added

- `ls` and `tree` now resolve file names and sizes. The sparse SAPI media listing is enriched with a
  batch detail call, so listings show human-readable names instead of bare ids. A failing detail call
  is best-effort: affected files fall back to their id rather than failing the whole listing.
- `--no-detail` flag on `ls`/`tree` to keep the fast, raw, id-only listing.
- Agent usage guide ([`docs/agent-usage.md`](docs/agent-usage.md)) documenting the JSON envelope and
  exit-code contract, the environment-variable authentication pattern
  (`O2CLOUD_COOKIE` / `O2CLOUD_TOKEN`) and its human-in-the-loop renewal, an invocation example, and
  common gotchas.

## [0.3.0] - 2026-07-23

### Added

- Browser-assisted login: `o2cloud login` now opens a real browser (Playwright, via the optional
  `browser` extra). The user completes MobileConnect/SMS, and the CLI harvests the session cookies —
  including the httpOnly `JSESSIONID` — removing the need for the manual DevTools "Copy as cURL" step.
- APK analysis notes ([`docs/apk-analysis.md`](docs/apk-analysis.md)) documenting why a fully silent
  OAuth refresh is not feasible (a runtime-fetched client secret and SIM-based MobileConnect), which
  is the rationale for choosing browser automation.

### Changed

- `--import-cookie` remains available as the fallback that needs no Playwright. New `--timeout` and
  `--headless` flags on `login`.

## [0.2.0] - 2026-07-22

### Added

- Initial functional release: a scriptable, agent-friendly CLI for O2 Cloud over the reverse-engineered
  Funambol SAPI. Commands: `login`, `logout`, `whoami`, `account`, `quota`, `ls`, `tree`, `stat`,
  `upload`, `download`, `mkdir`, `mv`, `cp`, `rm`, `search`, `sync`, `share`, `trash`, and `config`.
- `--json` output mode with a frozen exit-code contract for reliable scripting and agent use.
- Verified end-to-end against a live account, including a byte-exact upload/download cycle.

### Security

- Pre-release security review. Fixed a token leak into the error envelope and a path-traversal risk in
  download filename handling.

[Unreleased]: https://github.com/dbaratech/o2cloud/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.6.0
[0.5.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.5.0
[0.4.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.4.0
[0.3.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.3.0
[0.2.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.2.0
