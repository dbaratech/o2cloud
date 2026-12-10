# Roadmap & Project Status

> Single source of truth for what `o2cloud` currently implements, how well each area is verified
> against the real O2 Cloud SAPI, and what remains to be built — ordered by priority.
>
> **Maintenance rule:** update the capability matrix and checkboxes below whenever a priority item,
> bug fix, or live SAPI capture lands.

## 1. Current snapshot

- **Version:** `0.6.0` (`Development Status :: 3 - Alpha`; `P0`–`P5.4` in `v0.6.0`, `P6`–`P12`, Product Audit `P0-01`–`P2-03`, and Security Audit `SEC-01`–`SEC-22` complete in `[Unreleased]` toward `v0.7.0`)
- **Target:** Python 3.11+ · managed with `uv` (`uv sync --frozen`, `uv lock --check`) · CI gate on `ubuntu-24.04` / `macos-14` / `windows-2022` × Python 3.11–3.13 (`ruff check` incl. Bandit `"S"`, `ruff format --check`, `mypy src` strict, `pytest -q`, `pip-audit`, wheel smoke, SHA-40 pinned Actions, SLSA build provenance)
- **Local quality gate:** `ruff` clean (incl. Bandit `"S"`) · `mypy src` strict clean (**60 modules**) · **426 tests passing** (+ 1 opt-in `@pytest.mark.live` read-only smoke test verified passing against live session, skipped by default), including 31 dedicated security regression tests in `tests/test_security_audit.py`
- **Verified live / against official web portal bundle:** browser-assisted login (`JSESSIONID` + `validationKey`), `quota`, `account`/`whoami`, hierarchical `ls`/`mkdir`/`rmdir` (`folder/root`, `folder?action=list&parentid=`, `media?action=get&folderid=&offset=`), all-4-type batch detail (`file`/`picture`/`video`/`audio`), byte-exact `upload` + `download`, folder `share` create/list/revoke, and official web-bundle payloads for `mv` (move + rename), `cp`, `rm` (soft/permanent), `trash` (`list`/`restore`/`empty`), and media-set `share`.
- **Primary architectural constraint:** O2's IdP enforces SMS OTP (`acr_values=2`) and the mobile app's silent OAuth2 refresh secret is fetched dynamically at runtime ([`apk-analysis.md`](apk-analysis.md)). Re-authentication on session expiry remains human-in-the-loop via `o2cloud login`.

## 2. Capability matrix (implemented state)

| Area / Command | Implementation | Live SAPI status | Tests | Notes / known gaps |
| --- | --- | --- | --- | --- |
| `login` (browser) | Complete | Confirmed | Mocked session/clock | Optional `[browser]` extra (Playwright, HTTPS-only, case-insensitive host scoping); harvests httpOnly `JSESSIONID` + `validationKey`; `--verify` validates in memory before persisting |
| `login --import-cookie` / `logout` / `whoami` | Complete | Confirmed | Unit + CLI | Unwraps raw cookie header or `Copy as cURL -b '...'`, supports stdin (`-`, warns on `argv` secret) + `--verify`; `logout` ends the session on O2's server (confirmed live), then clears scoped + legacy keyring entries & `session.json`; `--local-only` skips the server (see `SECURITY.md`) |
| `account` / `quota` | Complete | Confirmed | Unit + CLI | `profile?action=get`, `subscription/plan?action=get`, `media?action=get-storage-space`, optional `--counts` via `media/<type>?action=count` |
| `ls` / `tree` / `du` | Complete | Confirmed live | Unit + CLI | `O(N)` `folder_id` traversal, all-4-type enrichment, `ls --sort/--reverse/--type/--min-size/--max-size`, `tree --max-depth/--type`, `du` rolled-up usage summary (`--cache` offline SQLite mode), folder-id cycle guard |
| `stat` / `cat` / `url` / `verify` | Complete | Confirmed live | Unit + CLI | `stat` (with folder `date`/`parent_id` + bare numeric ids), `cat` (raw stdout stream), `url` (signed absolute download URL), `verify` (read-only local ↔ remote size/presence check) |
| `upload` | Complete | Confirmed live | Unit + CLI | Per-folder atomic name cache (`--force` skips listing), `folderid`, `X-deviceid: web-…`, `acceptasynchronous=true` (>50 MiB), 4 GiB check, `stderr` progress bar, `--recursive/-r`, `--dry-run`, `--exclude/-x`, `--jobs/-j`, `--bwlimit`, collision-safe `--rename` |
| `download` | Complete | Confirmed live | Unit + streaming + resume + recursive + dry-run + path-traversal | Folder-scoped lookup + sparse enrichment, `--recursive/-r`, `--dry-run`, `--exclude/-x`, `--jobs/-j`, `--bwlimit`, HTTP 2xx validation, atomic streaming write, `--resume`, `stderr` progress bar, path-traversal defense |
| `mkdir` | Complete | Confirmed live | Unit (API + Service) | `POST /media/folder?action=save` with `parentid`, unwraps `data.folder`, supports `--parents` / `-p` |
| `mv` / `cp` / `rm` | Complete | Confirmed (live + web bundle) | Unit + CLI | `mv` moves & renames files (`save-metadata`) and renames folders (`folder?action=save`); `cp` copies files and folders (`--recursive/-r`, self-copy guard, conflict policies); `rm` handles files (`softdelete=true` / `media?action=delete`), folders (`softdelete` / empty-200 `delete`), and bare numeric ids |
| `search` / `dedupe` | Complete (client-side + SQLite `--cache`) | Confirmed (no server endpoint) | Unit + CLI | Paginated client-side filter (`--in`, `--type`, `--glob`, `--min-size`/`--max-size`); duplicate detection (`--by etag\|name-size\|name\|size`, `--keep`, safe `--trash-duplicates --yes`, `--dry-run`); both support instant offline `--cache` |
| `labels` | Complete (read-only) | Confirmed live | Unit (API + CLI) | Paginated `POST /label?action=get&shared_items=true` listing albums/labels (`--shared/--no-shared`) |
| `sync` | Complete (mocked) | Unverified live | Diff + manifest + lock + `SyncEngine.run()` + filters + watch + CLI | 3-way diff, verified per-action manifest commits, `--exclude`/`.o2cloudignore`, `--min-size`/`--max-size`, auto-skip internal `.o2cloud*.part`, `--jobs/-j`, `--bwlimit`, `--watch` (`--interval`/`--max-runs`, clean SIGINT, exit `2` on auth expiry), offline `--status` & `--reset-baseline`, traversal guards, stale PID lock recovery, exits `4`/`8` |
| `index` (`refresh`/`status`/`clear`/`search`/`du`/`dedupe`/`export`) | Complete | Confirmed (uses `tree`) | Unit + CLI (100% offline verified) | Per-profile origin/account-scoped SQLite WAL cache (`state_dir/index.db`, `0600` perms, `branches` v2 coverage, zero secrets/signed URLs, escaped LIKE subtree queries); powers `--cache` on `ls`/`search`/`du`/`dedupe`/`tui` and MCP offline tools |
| `mcp` (JSON-RPC 2.0 `stdio`) | Complete | Confirmed (wraps `O2CloudService`) | Unit + CLI + security audit | Least-privilege MCP server: remote read-only by default (local disk disabled without `--allow-local-root`); independent `--allow-write`, `--allow-delete`, `--allow-share`, `--allow-signed-urls`, `--allow-local-read`/`--allow-local-write`; `confirm: true` on permanent `rm` & `trash_empty`; Range-streaming `read_text`; 1 MiB line cap; zero stdout pollution |
| `serve webdav` (RFC 4918) | Complete | Confirmed (wraps `O2CloudService`) | Unit + CLI + socket + security audit | Streaming WebDAV bridge (`127.0.0.1` default, `OPTIONS`/`PROPFIND`/`GET`/`HEAD`+Range/`PUT`/`MKCOL`/`DELETE` soft-delete/`MOVE`/`COPY`, Basic Auth via `O2CLOUD_WEBDAV_PASSWORD`, TLS ≥ 1.2 `--tls-cert`/`--tls-key`, mandatory TLS or `--allow-insecure-http` with `--allow-remote`, strict `Host`, `nosniff`/`sandbox` headers, 64 KiB/64-prop DoS caps, 512 LRU cache, `--read-only`, `--bwlimit`) |
| `tui` (`ncdu`-style Rich explorer) | Complete | Confirmed (live & `--cache`) | Unit + CLI + PTY | Portable MVC Rich TUI with POSIX UTF-8 & Windows ConPTY decoders, async workers, ANSI/OSC/BiDi & Rich markup sanitization, proportional usage bars, sort/filter/inspector/help, download, signed URL, confirmed soft-delete (`--read-only` guard), `--cache`, `--snapshot`, and `--plain` |
| `share` (`list`/`create`/`revoke`) | Complete | Confirmed (live folders + web bundle media sets) | Unit + CLI | Supports media sets (`--description/-d`) and shared folders (`link/folder`, `link`), `share list --type media\|folder` |
| `trash` (`ls`/`restore`/`empty`) | Complete | Confirmed (live list + web bundle restore/empty) | Unit + CLI | Cursor-paginated `POST /media/trash?action=get`, `trash ls --type`, auto-dispatched media/folder `restore`, single-call `action=empty`, `--yes` guard |
| `config` (`get`/`set`/`unset`/`profiles`) | Complete | N/A (local) | Unit + CLI | Per-profile TOML + `O2CLOUD_*` env precedence, `unset` override removal, profile discovery |
| `doctor` | Complete | Confirmed (`whoami`) | Unit + CLI | Read-only diagnostics (`--online/--offline`) checking config TOML, credential presence + `JSESSIONID`/`validationKey` keys (no leaks), session metadata, optional Playwright extra, and live session |
| Transport, errors, `--json`, redaction | Complete | Confirmed | High + security audit | Frozen exit codes `0..8`, parser exit-1 normalization, stdout/stderr separation, HTTPS + SSRF + max-3-hop redirect guards, `secure=True` cookies, full redaction (logs/`RedactingFilter`/errors/batch/tracebacks), ANSI/markup sanitization, allow-listed `to_public_dict()` DTOs across all models, atomic `0700`/`0600` private persistence |

---

## 3. Prioritized backlog

Work is ordered strictly from highest to lowest priority. `P0`–`P2` can be executed offline with mocked SAPI (`respx`); `P3` requires a live authenticated session (SMS OTP) or release action.

### P0 — Critical reliability & contract fixes

Bugs that cause data/manifest corruption, silent failures, or break the frozen `--json` / exit-code contract.

- [x] **P0.1 — Fix `SyncEngine` execution, manifest integrity, and exit codes**
  - *Files:* `src/o2cloud/sync.py`, `src/o2cloud/commands/sync_cmd.py`, `tests/test_sync.py`
  - Inspect the `BatchItem` results returned by `service.upload()` / `service.download()` instead of assuming success when no exception is raised; never advance the manifest on a failed or conflicted transfer.
  - Persist the real post-upload `remote_id` and `remote_sig` (`etag:` / `size:`) returned by `upload`, and recompute `local_signature()` on the downloaded file after `download` so subsequent sync runs stay idempotent.
  - Ensure missing remote parent folders are created before uploading nested files.
  - Return exit code `4` (conflict) or `8` (partial failure) from `o2cloud sync` when conflicts or failed actions occur instead of always exiting `0`.
  - Detect and recover stale `SyncLock` lockfiles when the recorded PID is no longer alive.

- [x] **P0.2 — Harden `download`: HTTP status validation & streaming writes**
  - *Files:* `src/o2cloud/api/client.py`, `src/o2cloud/service.py`, `tests/test_client.py`, `tests/test_service.py`
  - Validate HTTP status codes on `download_url` / `get_bytes` (map `401`/`403` → `AuthError`, `404` → `NotFoundError`, `429` → `RateLimitedError`, `5xx` → `NetworkError`, other non-2xx → `ServerError`) instead of silently writing error/SPA HTML to disk.
  - Stream downloaded bytes to a temporary file in the destination directory and atomically replace the target path, avoiding full-file RAM buffering and partial files on error.

- [x] **P0.3 — Fix sparse-listing filename resolution (`resolve_item`, conflict checks, `search`)**
  - *Files:* `src/o2cloud/paths.py`, `src/o2cloud/api/media.py`, `src/o2cloud/service.py`, `tests/test_service.py`, `tests/test_api.py`
  - Keep direct `id` matching as the zero-extra-call fast path, and enrich sparse media items via batch `MediaApi.get_many()` when matching by filename in `PathResolver.resolve_item()` and `MediaApi.search()`.
  - Ensure `stat`, `download`, `rm`, `mv`, `cp`, upload conflict detection, and `search` all resolve real filenames even when `GET /sapi/media?action=get` returns sparse items (`name=None`).

- [x] **P0.4 — Implement `upload --recursive` (`-r`) & safe directory handling**
  - *Files:* `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/service.py`, `tests/test_service.py`, `tests/test_cli.py`
  - Pass `recursive` from `files_cmd.upload` into `O2CloudService.upload`.
  - When a local directory is passed with `--recursive`, create missing remote subdirectories and upload all files preserving relative layout.
  - When a local directory is passed *without* `--recursive`, report a clean `UsageError` batch failure instead of crashing with an unhandled `IsADirectoryError`.

### P1 — Core command completeness, pagination & safety

- [x] **P1.1 — Paginate media listings (`more: bool`) with loop protection**
  - *Files:* `src/o2cloud/api/media.py`, `src/o2cloud/service.py`, `src/o2cloud/paths.py`, `src/o2cloud/api/trash.py`, `tests/test_api.py`
  - Add `MediaApi.list_all()` (iterating while `listing.more` is `True`, passing pagination offset and stopping safely if the backend repeats seen ids or returns an empty page so it can never loop infinitely).
  - Use paginated listing in `list_dir`, `resolve_item`, `search`, and `trash.list` instead of silently truncating at 100 / 500 items.

- [x] **P1.2 — Complete `mv`, `cp`, `rm`, `_suffixed`, and `trash empty` semantics**
  - *Files:* `src/o2cloud/service.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/api/trash.py`, `tests/test_service.py`
  - Honour `--skip` and `--rename` conflict policies in `mv` and `cp` (instead of silently overwriting like `--force`).
  - Support deleting folders in `rm` via `FoldersApi.delete(..., permanent=permanent)` and renaming folders in `mv` via `FoldersApi.rename(...)`; raise a clear `UsageError` when asked to rename a file in-place within the same folder (unsupported by confirmed SAPI endpoints).
  - Fix `_suffixed()` for dotfiles (e.g. `.env` → `.env (1)`), multi-dot extensions (`archive.tar.gz` → `archive.tar (1).gz` / stem handling), and iterative collision avoidance (`(1)`, `(2)`, …).
  - Make `TrashApi.empty()` dispatch deletion using each item's `mediatype` (`/media/file|picture|video|audio`) rather than hardcoding `/media/file`.

- [x] **P1.3 — Guard `tree()` against folder-id recursion cycles**
  - *Files:* `src/o2cloud/service.py`, `tests/test_service.py`
  - Track visited folder ids in `O2CloudService._walk()` so if the backend ignores `parent_id` and returns root folders again, `tree` stops cleanly instead of recursing infinitely.

- [x] **P1.4 — Enforce `request_rate_per_sec` and emit redacted diagnostic logs**
  - *Files:* `src/o2cloud/api/client.py`, `src/o2cloud/service.py`, `src/o2cloud/sync.py`, `tests/test_client.py`
  - Implement a lightweight min-interval rate limiter in `SapiClient` driven by `config.request_rate_per_sec` (bypassable/disabled when `<= 0` for fast tests).
  - Emit structured `DEBUG`/`INFO` logs through `get_logger()` (protected by `RedactingFilter`) on SAPI requests, retries, uploads/downloads, and sync actions so `--verbose` / `-v` is actionable.

### P2 — Test hardening, documentation alignment & repo hygiene

- [x] **P2.1 — Close unit-test gaps and isolate CLI tests from local Playwright**
  - *Files:* `tests/test_cli.py`, `tests/test_sync.py`, `tests/test_service.py`, `tests/test_api.py`, `tests/test_share_trash.py`
  - Monkeypatch `browser.is_available` in `test_cli.py::test_login_browser_mode_is_auth_error_without_token` so running `pytest` in a dev environment with `[browser]` installed never launches real Chromium.
  - Add unit tests for `SyncEngine.run()` (success, failure rollback, conflicts, nested dirs, exit codes), `ShareApi`/`share_cmd`, `TrashApi`/`trash_cmd`, `AuthApi`, and `O2CloudService` (`mv`, `cp`, `rm`, `mkdir`, `stat`, `tree`, `search`).

- [x] **P2.2 — Add the documented opt-in `@pytest.mark.live` smoke test**
  - *Files:* `tests/test_live_smoke.py`, `docs/testing.md`
  - Implement a minimal read-only live smoke test (`whoami` + `quota` + root `ls`) marked `@pytest.mark.live` and skipped unless `O2CLOUD_LIVE=1` is set, matching `pyproject.toml` and `docs/testing.md`.

- [x] **P2.3 — Documentation alignment, CLI help fixes, and repo hygiene**
  - *Files:* `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `pyproject.toml`, `docs/*`, `src/o2cloud/cli.py`, stale command docstrings
  - Unify repository URLs to `https://github.com/dbaratech/o2cloud`.
  - Update root CLI `--help` in `cli.py` to recommend `o2cloud login` / `--import-cookie` instead of obsolete `--import-token`.
  - Fix release instructions in `CONTRIBUTING.md` (single-source version in `src/o2cloud/__init__.py`).
  - Clean up outdated pre-v0.3 docstrings (`account_cmd.py`, `config_cmd.py`, `auth_cmd.py`, `oidc.py`) and remove the empty `docs/4-unit-tests/` directory.

### P3 — Live SAPI captures & future enhancements

- [x] **P3.1 — Confirm `share create` / `share revoke` payloads** (confirmed live for folder links via `/link/folder?action=save`, `/link?action=get|delete`; confirmed via web portal bundle for media sets via `/media/set?action=save|update|delete`).
- [x] **P3.2 — Confirm `trash list` / `trash restore` / `trash empty` endpoints** (confirmed live `POST /media/trash?action=get` and `POST /trash/folder?action=restore`, plus web portal bundle `POST /media?action=restore` and `POST /media/trash?action=empty`).
- [x] **P3.3 — Confirm live pagination query param, nested folder hierarchy, per-type detail, upload headers, and file rename/move/copy endpoints** (confirmed live: `offset=`, `folderid=`, `GET /media/folder/root?action=get`, `GET /media/folder?action=list&parentid=`, `POST /media/<type>?action=get {data:{ids:[…]}}`, empty HTTP 200 on folder delete, `X-deviceid: web-…` + `folderid` on upload; confirmed via web bundle: `POST /upload/<type>?action=save-metadata` for rename/move and `POST /media/file?action=copy {id,parentid,name}`).
- [x] **P3.4 — Capture labels/albums (`POST /sapi/label?action=get`), server-side search verdict, and `action=export`** (confirmed live `POST /label?action=get {data:{}}` → `labels[]`; confirmed via web bundle that there is no server-side media search endpoint and `action=export` is email sharing).
- [x] **P3.5 — Large-file streaming transfers, resumable downloads (`--resume`), and Rich `stderr` progress bars** (`src/o2cloud/progress.py`, `acceptasynchronous=true` for >50 MiB uploads, 4 GiB SAPI single-file limit check, `HTTP Range` + `If-Range` + `.part` resumable downloads, silent under `--json`/`--quiet`).
- [ ] **P3.6 — Publish first PyPI release (`v0.6.0`) on GitHub Releases & PyPI** (version bump, `CHANGELOG.md`, and build verified on `main`; remaining step: register pending publisher on PyPI and publish GitHub Release `v0.6.0`).

### P4 — v0.6.0: Power-user & agent ergonomics, sync filters & remaining confirmed endpoints

- [x] **P4.1 — `download --recursive` (`-r`) & safe remote directory handling**
  - *Files:* `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/service.py`, `tests/test_service.py`, `tests/test_labels_du.py`
  - Add `--recursive` / `-r` to `o2cloud download` (mirroring `upload -r`).
  - Detect remote folders cleanly: fail with `UsageError` when `--recursive` is omitted, and recursively download subfolders preserving relative layout under `local_dest` (with path-traversal confinement, conflict policies, `--resume`, and progress bars) when `--recursive` is set.

- [x] **P4.2 — `sync` exclusion filters (`--exclude` / `.o2cloudignore`), temp-part skip & `delete_local` traversal guard**
  - *Files:* `src/o2cloud/sync.py`, `src/o2cloud/commands/sync_cmd.py`, `tests/test_sync.py`
  - Guard `delete_local` in `SyncEngine._apply()` against escaping `local_root` (matching the existing `download` guard).
  - Automatically skip internal download temp/resume sidecar files (`.o2cloud-*.part`, `.*.o2cloud.part`) during local sync scans so interrupted sync downloads are never uploaded back.
  - Support repeatable `--exclude` / `-x <pattern>` globs and `.o2cloudignore` / `--ignore-file` (opt-out with `--no-ignore-file`) across both local and remote sync scans.

- [x] **P4.3 — `mkdir --parents` (`-p`), `tree --max-depth` (`-L`), `ls` sort/filter & scoped `search`**
  - *Files:* `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/service.py`, `src/o2cloud/api/media.py`, `tests/test_service.py`, `tests/test_labels_du.py`
  - Add `-p` / `--parents` to `o2cloud mkdir` using `O2CloudService.ensure_folder()`.
  - Add `-L` / `--max-depth` to `o2cloud tree`.
  - Add `--sort name|size|date`, `--reverse`, and `--type` to `o2cloud ls`.
  - Add `--in <folder>`, `--type <mediatype>`, and `--glob` to `o2cloud search`.

- [x] **P4.4 — Expose confirmed `labels` (albums), `quota --counts`, and `du` (folder usage)**
  - *Files:* `src/o2cloud/api/labels.py`, `src/o2cloud/api/models.py`, `src/o2cloud/commands/labels_cmd.py`, `src/o2cloud/commands/account_cmd.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/service.py`, `src/o2cloud/cli.py`, `tests/test_labels_du.py`
  - Add `LabelsApi` (`POST /sapi/label?action=get&limit=N&shared_items=true {data:{}}`) and `o2cloud labels` (read-only album/label listing).
  - Add `--counts` to `o2cloud quota` using the confirmed `MediaApi.count()` endpoint across `file`/`picture`/`video`/`audio`.
  - Add `o2cloud du [remote]` for recursive remote storage summary (bytes, file/folder counts, per-type breakdown).

- [x] **P4.5 — Concurrent batch transfers & sync (`--jobs` / `-j`) and human table formatting polish**
  - *Files:* `src/o2cloud/api/client.py`, `src/o2cloud/service.py`, `src/o2cloud/sync.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/commands/sync_cmd.py`, `src/o2cloud/output.py`, `tests/test_output.py`, `tests/test_labels_du.py`
  - Add bounded `--jobs` / `-j` (1–8, default `1`) concurrency to `upload`, `download`, and `sync` (with thread-safe cookie jar locking, sequential pre-creation of parent folders, and serialized `ManifestWriter` commits).
  - Add readable non-`--json` tables and summaries for `ls`, `tree`, `search`, `quota`, `du`, `labels`, and `sync` while keeping the `--json` contract strictly unchanged.

### P5 — Diagnostics, recursive copy, streaming pipelines, profile/baseline tooling & polish

- [x] **P5.1 — `o2cloud doctor` read-only health diagnostics (`--online/--offline`)**
  - *Files:* `src/o2cloud/commands/doctor_cmd.py`, `src/o2cloud/cli.py`, `tests/test_doctor.py`
  - Inspect config TOML validity, credential presence & required cookie keys (`JSESSIONID` + `validationKey`) with zero secret exposure, local `session.json` metadata, optional Playwright availability, and optional live read-only `whoami`.

- [x] **P5.2 — `cp --recursive` (`-r`), `tree --type`, and `o2cloud cat <remote>`**
  - *Files:* `src/o2cloud/api/client.py`, `src/o2cloud/service.py`, `src/o2cloud/commands/files_cmd.py`, `tests/test_p5.py`
  - Add recursive server-side folder copy (`cp -r`) with self-copy rejection and conflict policies (`--force`/`--skip`/`--rename`), `--type` filtering on `tree` (skipping media listing when `--type folder`), and `cat` streaming raw file bytes to stdout (refusing `--json` cleanly).

- [x] **P5.3 — Profile management (`config unset`, `config profiles`) & offline sync baseline commands (`sync --status`, `sync --reset-baseline`)**
  - *Files:* `src/o2cloud/config.py`, `src/o2cloud/commands/config_cmd.py`, `src/o2cloud/sync.py`, `src/o2cloud/commands/sync_cmd.py`, `tests/test_p5.py`
  - Add `config unset <key>` to remove persisted overrides, `config profiles` to list known profiles, and offline `sync --status` / `--reset-baseline` (lock-protected, never touching local or remote files).

- [x] **P5.4 — Complete human formatters, folder `stat` metadata, bare-id lookup fix & coverage hardening**
  - *Files:* `src/o2cloud/paths.py`, `src/o2cloud/service.py`, `src/o2cloud/output.py`, `tests/test_p5.py`
  - Fix bare numeric id fallback in `stat`/`mv`/`cp`/`rm` (previously masked by pre-normalization to `/<id>`), enrich subfolder `stat` with real `date`/`folder_id`, add human formatters for `stat`, `whoami`, `account`, `share`, and `trash`, and raise coverage across `paths.py` (94%), `client.py` (93%), and `sync.py` (90%).

- [ ] **P5.5 — File version history (`revisions ls|restore`) once `/sapi/media/revision` payload shapes are captured**
  - Blocked on observing exact JSON request/response payloads for `/sapi/media/revision?action=get` and `action=restore` (endpoint names confirmed in the web bundle; payloads not yet captured).

### P6 — Large-account performance, stdin auth, signed URLs & backup verification

- [x] **P6.1 — Optimize `tree()` (`O(N)` direct `folder_id` traversal) and `upload()` (thread-safe per-folder remote-name cache)**
  - *Files:* `src/o2cloud/service.py`, `tests/test_p6.py`
  - Eliminate `O(depth * N)` root re-walks in `tree()`, batch conflict checks to one `GET /media` per destination folder in `upload()`, prevent concurrent `--rename` races, and skip remote listing under `--force`.

- [x] **P6.2 — `login --import-cookie -` / `--import-token -` (stdin) and `--verify`**
  - *Files:* `src/o2cloud/commands/auth_cmd.py`, `tests/test_p6.py`
  - Read credentials safely from `stdin` without shell-history exposure and optionally run a read-only `whoami` check immediately.

- [x] **P6.3 — `o2cloud url <remote>` and read-only `o2cloud verify <local> <remote>`**
  - *Files:* `src/o2cloud/api/client.py`, `src/o2cloud/service.py`, `src/o2cloud/commands/files_cmd.py`, `tests/test_p6.py`
  - Expose direct signed download URLs (`url`) and read-only file/directory backup verification (`verify`, supporting `--exclude`, exit `4` on diff).

### P7 — Transfer dry-run/exclusions, size filters & share/trash flags

- [x] **P7.1 — `--dry-run` and repeatable `--exclude` / `-x` on `upload` and `download`**
  - *Files:* `src/o2cloud/service.py`, `src/o2cloud/commands/files_cmd.py`, `tests/test_p7.py`
  - Preview recursive and single-item uploads/downloads (including conflicts/renames) with zero local or remote mutations.

- [x] **P7.2 — `parse_size` & `--min-size` / `--max-size` filters on `ls`, `search`, and `sync`**
  - *Files:* `src/o2cloud/output.py`, `src/o2cloud/service.py`, `src/o2cloud/sync.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/commands/sync_cmd.py`, `tests/test_p7.py`
  - Support binary (`K`/`KiB`/`M`/`MiB`/`G`/`GiB`/`T`/`TiB`) and SI (`KB`/`MB`/`GB`/`TB`) size filters, protecting baselined sync entries that fall outside size bounds from deletion.

- [x] **P7.3 — `share create --description`, `share list --type`, and `trash ls --type`**
  - *Files:* `src/o2cloud/api/share.py`, `src/o2cloud/commands/share_cmd.py`, `src/o2cloud/commands/trash_cmd.py`, `tests/test_p7.py`

### P8 — Full documentation synchronization & edge-case coverage hardening

- [x] **P8.1 — Sync `ARCHITECTURE.md`, `agent-usage.md`, `testing.md`, `README.md`, `CHANGELOG.md`, `roadmap.md`, and CLI `--help`**
- [x] **P8.2 — Edge-case unit-test hardening (`tests/test_edge_cases.py`)**

### P9 — Bandwidth throttling, duplicate auditing & watch-mode sync

- [x] **P9.1 — Byte-throughput throttling (`--bwlimit`) across `upload`, `download`, and `sync`**
  - *Files:* `src/o2cloud/api/client.py`, `src/o2cloud/service.py`, `src/o2cloud/sync.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/commands/sync_cmd.py`, `tests/test_p9.py`
  - Add a thread-safe byte token-bucket limiter (`BandwidthLimiter`) driven by `parse_size` (e.g. `--bwlimit 5M`, `--bwlimit 500K`), applied cleanly to streaming uploads (`_ProgressReader`) and streaming downloads (`stream_download_url` / resumable downloads) and shared across concurrent `--jobs`.

- [x] **P9.2 — Duplicate file detection & safe cleanup (`o2cloud dedupe`)**
  - *Files:* `src/o2cloud/service.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/output.py`, `tests/test_p9.py`
  - Group duplicates by `--by etag|size|name|name-size` (read-only audit by default), report wasted bytes, and optionally move redundant copies to trash (`--trash-duplicates --yes` + `--keep oldest|newest|shortest|first`, `--dry-run`).

- [x] **P9.3 — Continuous polling sync (`o2cloud sync --watch`)**
  - *Files:* `src/o2cloud/commands/sync_cmd.py`, `src/o2cloud/sync.py`, `tests/test_p9.py`
  - Poll at `--interval <seconds>` (default `60`, optional `--max-runs`), stop cleanly on `SIGINT` and stop immediately with exit `2` on `AuthError` (session expiry).

### P10 — Native MCP server for AI agents (`o2cloud mcp`)

- [x] **P10.1 — Zero-dependency JSON-RPC 2.0 `stdio` MCP server (`o2cloud mcp`)**
  - *Files:* `src/o2cloud/mcp_server.py`, `src/o2cloud/commands/mcp_cmd.py`, `src/o2cloud/cli.py`, `tests/test_mcp.py`
  - Implement MCP `stdio` transport (`initialize`, `ping`, `tools/list`, `tools/call`, `resources/list`, `resources/read`) directly over `O2CloudService`, plus `o2cloud_index_status` and offline `cache: true` support on `du`/`search`/`dedupe`.
  - Safe by default: **read-only enabled by default** (exposing only read-only tools); explicit `--allow-write` and `--allow-delete` unlock mutating/destructive tools. All logs strictly on `stderr`; secret redaction preserved.

### P11 — Local SQLite metadata index & WebDAV bridge

- [x] **P11.1 — Per-profile SQLite WAL metadata cache (`o2cloud index` + `--cache`)**
  - *Files:* `src/o2cloud/index.py`, `src/o2cloud/commands/index_cmd.py`, `src/o2cloud/commands/files_cmd.py`, `src/o2cloud/cli.py`, `tests/test_index.py`
  - Store strictly non-secret folder/media metadata (never persisting signed URLs or tokens; `0600` file permissions) in `state_dir(profile)/index.db` (SQLite WAL mode).
  - Expose `o2cloud index refresh|status|clear|search|du|dedupe` and `--cache` on `search`, `du`, and `dedupe` for sub-millisecond offline queries on large accounts.

- [x] **P11.2 — Local RFC 4918 WebDAV bridge (`o2cloud serve webdav`)**
  - *Files:* `src/o2cloud/webdav.py`, `src/o2cloud/commands/serve_cmd.py`, `src/o2cloud/cli.py`, `tests/test_webdav.py`
  - Implement a zero-dependency WebDAV handler (`OPTIONS`, `PROPFIND` Depth 0/1, `GET`/`HEAD` with HTTP `Range`, `PUT`, `MKCOL`, `DELETE` soft-delete, `MOVE`, `COPY`) served over `ThreadingHTTPServer`, bound to `127.0.0.1` by default, with optional `--read-only`, `--auth-user`/`--auth-password` (constant-time comparison), `--bwlimit`, and TTL metadata cache. Unlocks Finder, Nautilus, Duplicati, and `rclone` (including `rclone crypt` and `rclone chunker`).

### P12 — Interactive Rich TUI disk-usage & file explorer (`o2cloud tui`)

- [x] **P12.1 — `ncdu`-inspired interactive terminal UI (`o2cloud tui [remote]`)**
  - *Files:* `src/o2cloud/tui.py`, `src/o2cloud/commands/tui_cmd.py`, `src/o2cloud/cli.py`, `tests/test_tui.py`
  - Pure `TuiState` + Rich renderer + raw-key loop (`↑`/`↓`/`j`/`k`, `Enter`/`Backspace`, proportional size bars, sort cycling `s`/`r`, live filter `/`, metadata inspector `i`, download `d`, signed URL `u`, confirmed soft-delete `D` disabled under `--read-only`, help `?`, `--snapshot`, and `--cache` support).

### Audit Product Roadmap Traceability (`P0-01` – `P2-03`)

Implements the product audit documented in [`docs/auditoria-producto.md`](auditoria-producto.md).
Each ticket tracks **code implementation**, **offline/fixture/PTY/subprocess verification**,
**installed-package smoke**, and **remaining external OS/client/live certification** separately:

| Audit ID | Scope | Key Modules & Entry Points | Automated Verification (Mocks / Local macOS ARM64) | External Certification Pending |
| --- | --- | --- | --- | --- |
| **P0-01** | Concurrency OS lock before baseline, manifest v2 (`v1→v2`), corrupt quarantine, unmounted volume guard, batch delete guard, recoverable local trash | `sync.py`, `commands/sync_cmd.py`, `tests/test_p0_sync.py` | Threads + real cross-process `subprocess` OS `flock` + `SIGKILL` recovery + `v1→v2` migration | Native Windows `msvcrt.locking` + real removable drive eject |
| **P0-02** | Inventory completeness checks, content equivalence (`--verify-content`), edit-vs-delete conflicts in all 3 directions, file/dir collisions & move-by-ID | `api/media.py`, `service.py`, `sync.py`, `tests/test_p0_sync.py` | All incomplete listing modes block deletes; same-size diff-bytes never coalesce | Live O2 pagination/enrichment smoke |
| **P0-03** | Verifiable resume (`.part.meta.json` sidecar + `Content-Range`/ETag/length checks), 4 GiB limit in dry-run & real upload, `get-validation-status` states | `api/client.py`, `api/media.py`, `service.py`, `tests/test_p0_transfers_verify.py` | HTTP 206/416/ETag mismatch/truncation/orphan `.part` + upload validation states | Live O2 upload validation & >100 MiB resume |
| **P0-04** | Explicit `verify` modes (`metadata_only` vs `content_sha256`), `dedupe` live revalidation + SHA-256 content proof, `rm --permanent --yes` | `service.py`, `commands/files_cmd.py`, `tests/test_p0_transfers_verify.py` | Content mismatch blocks dedupe trash; `rm --permanent` refuses without `--yes` | Live O2 dedupe & restore smoke |
| **P0-05** | Origin/account session isolation wired end-to-end, atomic `0700`/`0600` persistence (`_fs_private.py`), HTTPS/SSRF/cookie host scoping, allow-listed `to_public_dict()` DTOs across all models, index `branches` v2, MCP least-privilege (`--allow-local-root`/`--allow-share`/`--allow-signed-urls`), WebDAV non-loopback + TLS guard | `_fs_private.py`, `secrets.py`, `session.py`, `index.py`, `api/models.py`, `mcp_server.py`, `commands/serve_cmd.py`, `tests/test_p0_isolation_fs.py`, `tests/test_security_audit.py` | Cross-origin/account rejection, zero leaked URLs/extra fields, index `v1→v2` migration, `SEC-03`/`SEC-05`/`SEC-09`/`SEC-12`/`SEC-20` | Real OS Keychain / Credential Manager / Secret Service |
| **P0-06** | Portable FS preflight (`auto\|posix\|macos_apfs\|windows_ntfs\|exfat`), reserved names, NFC/NFD & case collisions, symlink/reparse skip, empty-dir upload | `fs_mapping.py`, `service.py`, `sync.py`, `tests/test_p0_isolation_fs.py` | NTFS/exFAT/APFS/POSIX unit & collision matrix + preview/exec parity | Native Windows NTFS/exFAT & Linux ext4 run |
| **P1-01** | Opaque cursor pagination (`PageResult`), SQL-pushed SQLite search/list + indexes, stale refresh guard, `max_depth` vs provider error, reproducible 1k/10k/100k benchmark | `pagination.py`, `index.py`, `service.py`, `tests/test_p1_pagination_jobs.py` | 1k/10k/100k SQLite first-page p95 < 500ms + bounded `tracemalloc` + live/cache Unicode parity | CI calibration across Linux/macOS/Windows runners |
| **P1-02** | Durable persistent jobs (`o2cloud jobs`), applicable plans with TTL/generation (`--save-plan`/`--apply-plan`), bounded watch history + `--events` + exit codes, inventory export & restore dry-run | `jobs.py`, `commands/jobs_cmd.py`, `commands/sync_cmd.py`, `tests/test_p1_pagination_jobs.py` | 401→`needs_session`→retry without duplicates, bounded `--max-history`, restore attribute contract | Live interrupted upload/restore smoke |
| **P1-03** | Public Python SDK (`O2CloudClient`), CLI parser exit-1 JSON normalization (reserving exit `2` for auth), UTF-8 stdio, MCP least-privilege flags (`--allow-local-root`, `--allow-share`, `--allow-signed-urls`, `--allow-local-read`/`--allow-local-write`), strict `inputSchema` validation (rejecting non-nullable `null`), Range-streaming `read_text`, 1 MiB line cap, `isError` batch propagation + annotations | `sdk.py`, `cli.py`, `mcp_server.py`, `commands/mcp_cmd.py`, `tests/test_p1_contracts_onboarding.py`, `tests/test_security_audit.py` | Real `subprocess` CLI & UTF-8 MCP pipe contract tests + `SEC-08`/`SEC-09`/`SEC-17` | Two external MCP hosts on Win/macOS/Linux |
| **P1-04** | Ambiguous-name `ConflictError` with `candidates[]`, file/dir collision checks, `copy_detailed`, safe `mv --copy-and-trash` (`copy→verify→trash`), multi-item share + verified expiry + partial failure recovery, paginated/batch trash, SAPI capability registry | `capabilities.py`, `paths.py`, `api/share.py`, `api/trash.py`, `service.py`, `tests/test_p1_flows_webdav_stream.py` | Ambiguity, safe folder move failure rollback, partial expiry exit-8, batch trash | Live HAR capture for `pending_capture` endpoints (revisions, albums write, thumbnails, ZIP, email) |
| **P1-05** | Streaming WebDAV GET + Range forwarding + O(chunk) slicing, `nosniff`/`sandbox` headers, bounded-spool PUT (`max_body_bytes` 413, NTFS name check), strict `Host` & pre-read auth/64 KiB/64-prop XML DoS caps, 512 LRU cache, TLS ≥ 1.2 (`--tls-cert`/`--tls-key`) + mandatory TLS or `--allow-insecure-http` with `--allow-remote`, RFC 4918 preconditions, process-wide `BandwidthLimiter`, `read-supported` vs `write-experimental` profile | `webdav.py`, `api/client.py`, `commands/serve_cmd.py`, `tests/test_p1_flows_webdav_stream.py`, `tests/test_security_audit.py` | Streaming GET/Range/PUT + real OS socket HTTP/1.1 handler roundtrip + `SEC-02`/`SEC-08`/`SEC-10`/`SEC-11`/`SEC-16`/`SEC-21` | External DAV client certification (Finder, Nautilus, Explorer/WebClient, `rclone`) |
| **P1-06** | Task-grouped `--help` (POSIX + PowerShell), validate-before-persist `login` (browser & stdin import) + `argv` secret warnings, enhanced `doctor` (Chromium binary + headless display + `next_action`), `es`/`en` human i18n, ANSI-sanitized human errors on `stderr` | `i18n.py`, `commands/auth_cmd.py`, `commands/doctor_cmd.py`, `state.py`, `tests/test_p1_contracts_onboarding.py`, `tests/test_security_audit.py` | Validate-before-persist preserves valid session, bilingual messages, `stderr` separation + `SEC-14`/`SEC-15`/`SEC-16` | 5-user onboarding usability study & screen-reader CLI pass |
| **P1-07** | Portable POSIX multibyte UTF-8 + Windows ConPTY (`msvcrt`) TUI decoders, non-blocking background workers, ANSI/OSC/BiDi & Rich markup sanitization, `item_id` focus retention, 48-col responsive render, human UTC dates, distinct empty/filter/cache states, `--plain` screen-reader snapshot | `tui.py`, `commands/tui_cmd.py`, `tests/test_p1_tui_pty_and_pkg.py`, `tests/test_security_audit.py` | Real macOS POSIX `pty.openpty()` multibyte `á`/NFD filter test + 48-col + async worker + Windows decoder unit tests + `SEC-15` | Native Windows 10/11 ConPTY & iTerm/Terminal manual pass |
| **P2-01** | Pinned multi-OS CI matrix (`ubuntu-24.04`, `macos-14`, `windows-2022` × py 3.11–3.13), 40-char SHA-pinned Actions, `uv sync --frozen`, Ruff Bandit `"S"`, `pip-audit` `security-audit` job, isolated wheel/sdist smoke job, and SLSA build provenance (`actions/attest-build-provenance`) | `.github/workflows/ci.yml`, `.github/workflows/publish.yml`, `pyproject.toml`, `docs/testing.md`, `tests/test_security_audit.py` | Local macOS ARM64 clean wheel build & isolated-venv smoke + `SEC-18` supply-chain checks verified | GitHub Actions Linux/Windows runs + Win10 22H2 / macOS Intel VMs + live O2 smoke |
| **P2-02** | Local loopback-only Web Console (`o2cloud serve web`) + Product HTTP API v1 + OpenAPI 3.1 (`/api/v1/openapi.json`), all 6 views, WCAG 2.2 AA, zero-`innerHTML` DOM, per-response CSP nonces (no `'unsafe-inline'`), strict `Host`/`Origin`/`Sec-Fetch-Site` + `X-O2Cloud-Token`, `verify=true` on `/session/import` | `web_api.py`, `web_ui.py`, `commands/serve_cmd.py`, `tests/test_p2_web_and_desktop.py`, `tests/test_security_audit.py` | Full E2E flow + WCAG HTML audit + <100ms p95 local API + `SEC-01`/`SEC-02`/`SEC-11`/`SEC-14`/`SEC-17`/`SEC-22` | Browser E2E (Chromium/Edge, Firefox, Safari) + manual VoiceOver/NVDA/Narrator/Orca audit |
| **P2-03** | Per-user session daemon (`o2cloud daemon`) with OS single-instance lock, hardened POSIX Unix IPC (`XDG_RUNTIME_DIR`, `lstat`/`S_ISSOCK`/`umask`), hardened opt-in OS autostart (`plistlib`, quoted systemd, anti-symlink) + Desktop/Tray controller & window (`o2cloud desktop`) | `daemon.py`, `desktop.py`, `commands/daemon_cmd.py`, `commands/desktop_cmd.py`, `tests/test_p2_web_and_desktop.py`, `tests/test_security_audit.py` | Single-instance lock, real kernel socket IPC, macOS/Linux/Win autostart, full desktop/tray recovery flow + `SEC-04`/`SEC-06`/`SEC-14` | Native macOS/Win10-11/GNOME/KDE GUI packaging, signing, sleep/wake & uninstall certification |

### Security Audit Remediation Traceability (`SEC-01` – `SEC-22`)

All **22 findings (`SEC-01` – `SEC-22`)** documented in [`docs/auditoria-seguridad.md`](auditoria-seguridad.md)
have been remediated across phases **P0 → P1 → P2** and locked down by 31 regression tests in
`tests/test_security_audit.py` (see [`docs/auditoria-seguridad.md`](auditoria-seguridad.md) §8 for
the full per-ID matrix):

| Group | Audit IDs | Key Controls Landed | Verification |
| --- | --- | --- | --- |
| **Local Web Console & Product API** | `SEC-01`, `SEC-02`, `SEC-11`, `SEC-14`, `SEC-17`, `SEC-22` | Zero dynamic `innerHTML`/`onclick=`, escaped `BOOT` JSON, per-response CSP nonces (no `'unsafe-inline'`), strict `Host` + exact `Origin` + `Sec-Fetch-Site`, security response headers, CRLF sanitization, integer query validation (400), socket timeout/thread cap, `verify=true` required on `POST /api/v1/session/import` | `tests/test_security_audit.py` (`test_sec01_*`, `test_sec02_*`, `test_sec11_*`, `test_sec14_*`, `test_sec17_*`, `test_sec22_*`) |
| **WebDAV Hardening & TLS** | `SEC-02`, `SEC-08`, `SEC-10`, `SEC-11`, `SEC-16`, `SEC-21` | Strict `Host` validation, `nosniff` + `sandbox` CSP on `GET`, non-loopback guard in `create_webdav_server()`, pre-body-read `_check_host()`/`_check_auth()`, 64 KiB non-PUT (413) & 64 `<D:prop>` / DTD rejection, 512-entry LRU `_dir_cache`, NTFS filename validation on `PUT`, absolute `Destination` rejected without `Host`, `--tls-cert`/`--tls-key` (TLS ≥ 1.2) + mandatory TLS or `--allow-insecure-http` with `--allow-remote` | `tests/test_security_audit.py` (`test_sec02_*`, `test_sec08_*`, `test_sec10_*`, `test_sec11_*`, `test_sec16_*`, `test_sec21_*`) |
| **Origin/Account Isolation, HTTPS/SSRF & Secrets** | `SEC-03`, `SEC-04`, `SEC-05`, `SEC-07`, `SEC-12`, `SEC-16`, `SEC-19`, `SEC-20` | End-to-end origin+account scoping (`SecretStore`, `MetadataIndex`, `verify_session_scope()`, `SyncEngine`), atomic `0700`/`0600` persistence (`_fs_private.py`), eager `normalize_profile()` & `_toml_scalar()` escaping, mandatory `https://` + `secure=True` cookies + SSRF/max-3-hop redirect guards, comprehensive secret redaction (logs/errors/batch/tracebacks), `argv` secret warnings, `hmac.compare_digest` OIDC state, local-only `logout` policy, allow-listed `to_public_dict()` on all models | `tests/test_security_audit.py` (`test_sec03_*`, `test_sec04_*`, `test_sec05_*`, `test_sec07_*`, `test_sec12_*`, `test_sec16_*`, `test_sec19_*`, `test_sec20_*`) |
| **MCP, Daemon IPC, Files, Sync & Terminal** | `SEC-06`, `SEC-08`, `SEC-09`, `SEC-10`, `SEC-13`, `SEC-14`, `SEC-15`, `SEC-17` | MCP local disk disabled without `--allow-local-root`, independent `--allow-share` / `--allow-signed-urls` / `--allow-local-read` / `--allow-local-write`, `confirm: true` on `o2cloud_rm(permanent=True)`, Range-streaming `read_text`, 1 MiB stdio cap, non-nullable `null` rejection; hardened POSIX Unix IPC (`XDG_RUNTIME_DIR`, `lstat`, `S_ISSOCK`, `umask`) & autostart (`plistlib`, quoted systemd); `open_folder_command()` + `--`; symlink rejection & `O_NOFOLLOW` `.part` downloads; leading `//` collapse; linear $O(N \cdot M)$ globbing (anti-ReDoS); bounded pagination cursors & `JobStore._events_path()`; ANSI/OSC/BiDi & Rich markup sanitization | `tests/test_security_audit.py` (`test_sec06_*`, `test_sec08_*`, `test_sec09_*`, `test_sec10_*`, `test_sec13_*`, `test_sec14_*`, `test_sec15_*`, `test_sec17_*`) |
| **CI/CD & Supply Chain** | `SEC-18` | 40-char SHA-pinned GitHub Actions, `uv sync --frozen`, `ubuntu-24.04` in `publish.yml`, Ruff Bandit `"S"` rules, `pip-audit` CI job, and SLSA build provenance (`actions/attest-build-provenance`) | `tests/test_security_audit.py` (`test_sec18_*`) + `ruff check .` |

### Explicitly out of scope (by design)

- **Native FUSE mount (`o2cloud mount`):** requires fragile OS kernel drivers (`macFUSE`/WinFSP/FUSE3); covered via `o2cloud serve webdav` (subject to client certification) or future per-OS File Provider / Cloud Files API exploration.
- **Proprietary client-side encryption (`crypt`) or >4 GiB file splitting (`chunker`):** avoids custom format lock-in and crypto liability; evaluate audited `rclone crypt` / `rclone chunker` over certified WebDAV before promising encrypted backups or >4 GiB files.
- **Remote multi-user web portal:** `o2cloud serve web` is strictly a **local loopback-only** single-device console (`127.0.0.1` / `localhost` / `::1`) reusing local OS keyring credentials.
- **Unverified Movistar Cloud preset:** keep configurable via `config set base_url/upload_base_url/oidc_*` until real `micloud.movistar.es` endpoints are observed.
- **Unverified SAPI mutations (`P5.5` / `pending_capture`):** native cross-parent folder move, file revisions, album CRUD/membership, thumbnails, ZIP downloads, and external email export remain explicitly gated on sanitized live HAR captures (tracked in `src/o2cloud/capabilities.py`).
