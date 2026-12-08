# Roadmap & Project Status

> Single source of truth for what `o2cloud` currently implements, how well each area is verified
> against the real O2 Cloud SAPI, and what remains to be built — ordered by priority.
>
> **Maintenance rule:** update the capability matrix and checkboxes below whenever a priority item,
> bug fix, or live SAPI capture lands.

## 1. Current snapshot

- **Version:** `0.6.0` (`Development Status :: 3 - Alpha`; `P0`–`P5.4` in `v0.6.0`, `P6`–`P8` complete in `[Unreleased]` toward `v0.7.0`)
- **Target:** Python 3.11+ · managed with `uv` · CI gate on Python 3.11 / 3.12 / 3.13 (`ruff check`, `ruff format --check`, `mypy src` strict, `pytest -q`)
- **Local quality gate:** `ruff` clean · `mypy src` strict clean (38 files) · **277 unit tests passing** (+ 1 opt-in `@pytest.mark.live` read-only smoke test verified passing against live session, skipped by default) · **91% branch coverage**
- **Verified live / against official web portal bundle:** browser-assisted login (`JSESSIONID` + `validationKey`), `quota`, `account`/`whoami`, hierarchical `ls`/`mkdir`/`rmdir` (`folder/root`, `folder?action=list&parentid=`, `media?action=get&folderid=&offset=`), all-4-type batch detail (`file`/`picture`/`video`/`audio`), byte-exact `upload` + `download`, folder `share` create/list/revoke, and official web-bundle payloads for `mv` (move + rename), `cp`, `rm` (soft/permanent), `trash` (`list`/`restore`/`empty`), and media-set `share`.
- **Primary architectural constraint:** O2's IdP enforces SMS OTP (`acr_values=2`) and the mobile app's silent OAuth2 refresh secret is fetched dynamically at runtime ([`apk-analysis.md`](apk-analysis.md)). Re-authentication on session expiry remains human-in-the-loop via `o2cloud login`.

## 2. Capability matrix (implemented state)

| Area / Command | Implementation | Live SAPI status | Tests | Notes / known gaps |
| --- | --- | --- | --- | --- |
| `login` (browser) | Complete | Confirmed | Mocked session/clock | Optional `[browser]` extra (Playwright); harvests httpOnly `JSESSIONID` + `validationKey` scoped to SAPI host |
| `login --import-cookie` / `logout` / `whoami` | Complete | Confirmed | Unit + CLI | Unwraps raw cookie header or `Copy as cURL -b '...'`, supports stdin (`-`) + `--verify`; `--import-token` kept for compatibility |
| `account` / `quota` | Complete | Confirmed | Unit + CLI | `profile?action=get`, `subscription/plan?action=get`, `media?action=get-storage-space`, optional `--counts` via `media/<type>?action=count` |
| `ls` / `tree` / `du` | Complete | Confirmed live | Unit + CLI | `O(N)` `folder_id` traversal, all-4-type enrichment, `ls --sort/--reverse/--type/--min-size/--max-size`, `tree --max-depth/--type`, `du` rolled-up usage summary, folder-id cycle guard |
| `stat` / `cat` / `url` / `verify` | Complete | Confirmed live | Unit + CLI | `stat` (with folder `date`/`parent_id` + bare numeric ids), `cat` (raw stdout stream), `url` (signed absolute download URL), `verify` (read-only local ↔ remote size/presence check) |
| `upload` | Complete | Confirmed live | Unit + CLI | Per-folder atomic name cache (`--force` skips listing), `folderid`, `X-deviceid: web-…`, `acceptasynchronous=true` (>50 MiB), 4 GiB check, `stderr` progress bar, `--recursive/-r`, `--dry-run`, `--exclude/-x`, `--jobs/-j`, collision-safe `--rename` |
| `download` | Complete | Confirmed live | Unit + streaming + resume + recursive + dry-run + path-traversal | Folder-scoped lookup + sparse enrichment, `--recursive/-r`, `--dry-run`, `--exclude/-x`, `--jobs/-j`, HTTP 2xx validation, atomic streaming write, `--resume`, `stderr` progress bar, path-traversal defense |
| `mkdir` | Complete | Confirmed live | Unit (API + Service) | `POST /media/folder?action=save` with `parentid`, unwraps `data.folder`, supports `--parents` / `-p` |
| `mv` / `cp` / `rm` | Complete | Confirmed (live + web bundle) | Unit + CLI | `mv` moves & renames files (`save-metadata`) and renames folders (`folder?action=save`); `cp` copies files and folders (`--recursive/-r`, self-copy guard, conflict policies); `rm` handles files (`softdelete=true` / `media?action=delete`), folders (`softdelete` / empty-200 `delete`), and bare numeric ids |
| `search` | Complete (client-side) | Confirmed (no server endpoint) | Unit (API + Service + CLI) | Paginated client-side filter over enriched media items with `--in <folder>`, `--type`, `--glob`, and `--min-size`/`--max-size` |
| `labels` | Complete (read-only) | Confirmed live | Unit (API + CLI) | Paginated `POST /label?action=get&shared_items=true` listing albums/labels (`--shared/--no-shared`) |
| `sync` | Complete (mocked) | Unverified live | Diff + manifest + lock + `SyncEngine.run()` + filters + CLI | 3-way diff, verified per-action manifest commits, `--exclude`/`.o2cloudignore`, `--min-size`/`--max-size`, auto-skip internal `.o2cloud*.part`, `--jobs/-j`, offline `--status` & `--reset-baseline`, traversal guards, stale PID lock recovery, exits `4`/`8` |
| `share` (`list`/`create`/`revoke`) | Complete | Confirmed (live folders + web bundle media sets) | Unit + CLI | Supports media sets (`--description/-d`) and shared folders (`link/folder`, `link`), `share list --type media\|folder` |
| `trash` (`ls`/`restore`/`empty`) | Complete | Confirmed (live list + web bundle restore/empty) | Unit + CLI | Cursor-paginated `POST /media/trash?action=get`, `trash ls --type`, auto-dispatched media/folder `restore`, single-call `action=empty`, `--yes` guard |
| `config` (`get`/`set`/`unset`/`profiles`) | Complete | N/A (local) | Unit + CLI | Per-profile TOML + `O2CLOUD_*` env precedence, `unset` override removal, profile discovery |
| `doctor` | Complete | Confirmed (`whoami`) | Unit + CLI | Read-only diagnostics (`--online/--offline`) checking config TOML, credential presence + `JSESSIONID`/`validationKey` keys (no leaks), session metadata, optional Playwright extra, and live session |
| Transport, errors, `--json`, redaction | Complete | Confirmed | High | Frozen exit codes `0..8`, stdout/stderr separation, human table/summary formatters across all commands (non-`--json`), redaction on logs & JSON errors, thread-safe cookie jar & `request_rate_per_sec` rate limiter, redacted `--verbose` diagnostic logs |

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
