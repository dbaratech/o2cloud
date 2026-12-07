# Roadmap & Project Status

> Single source of truth for what `o2cloud` currently implements, how well each area is verified
> against the real O2 Cloud SAPI, and what remains to be built — ordered by priority.
>
> **Maintenance rule:** update the capability matrix and checkboxes below whenever a priority item,
> bug fix, or live SAPI capture lands.

## 1. Current snapshot

- **Version:** `0.5.0` (`Development Status :: 3 - Alpha`; `P0`–`P3.5` complete, `v0.5.0` prepared for GitHub Release / PyPI Trusted Publishing)
- **Target:** Python 3.11+ · managed with `uv` · CI gate on Python 3.11 / 3.12 / 3.13 (`ruff check`, `ruff format --check`, `mypy src` strict, `pytest -q`)
- **Local quality gate:** `ruff` clean · `mypy src` strict clean (35 files) · **229 unit tests passing** (+ 1 opt-in `@pytest.mark.live` read-only smoke test verified passing against live session, skipped by default) · **90% branch coverage**
- **Verified live / against official web portal bundle:** browser-assisted login (`JSESSIONID` + `validationKey`), `quota`, `account`/`whoami`, hierarchical `ls`/`mkdir`/`rmdir` (`folder/root`, `folder?action=list&parentid=`, `media?action=get&folderid=&offset=`), all-4-type batch detail (`file`/`picture`/`video`/`audio`), byte-exact `upload` + `download`, folder `share` create/list/revoke, and official web-bundle payloads for `mv` (move + rename), `cp`, `rm` (soft/permanent), `trash` (`list`/`restore`/`empty`), and media-set `share`.
- **Primary architectural constraint:** O2's IdP enforces SMS OTP (`acr_values=2`) and the mobile app's silent OAuth2 refresh secret is fetched dynamically at runtime ([`apk-analysis.md`](apk-analysis.md)). Re-authentication on session expiry remains human-in-the-loop via `o2cloud login`.

## 2. Capability matrix (implemented state)

| Area / Command | Implementation | Live SAPI status | Tests | Notes / known gaps |
| --- | --- | --- | --- | --- |
| `login` (browser) | Complete | Confirmed | Mocked session/clock | Optional `[browser]` extra (Playwright); harvests httpOnly `JSESSIONID` + `validationKey` scoped to SAPI host |
| `login --import-cookie` / `logout` / `whoami` | Complete | Confirmed | Unit + CLI | Unwraps raw cookie header or `Copy as cURL -b '...'`; `--import-token` kept for compatibility |
| `account` / `quota` | Complete | Confirmed | Unit + CLI | `profile?action=get`, `subscription/plan?action=get`, `media?action=get-storage-space` |
| `ls` / `tree` | Complete | Confirmed live | Unit + CLI | Uses real hierarchy (`folder/root` + `folder?action=list&parentid=` + `media?action=get&folderid=&offset=`), enriches all 4 mediatypes (`files`/`pictures`/`videos`/`audios`), guards `tree` against folder-id cycles |
| `stat` | Complete | Confirmed live | Unit | Resolves root/subfolders and enriches sparse media items via detail call |
| `upload` | Complete | Confirmed live | Unit + CLI | Uses `folderid`, `X-deviceid: web-…`, `Origin`/`Referer`, `acceptasynchronous=true` (>50 MiB), 4 GiB pre-flight check, `stderr` Rich progress bar; supports `--recursive` / `-r`, rejects directories without `-r`, collision-safe `--rename` |
| `download` | Complete | Confirmed live | Unit + streaming + resume + path-traversal | Folder-scoped lookup + sparse enrichment, HTTP 2xx validation, atomic streaming write, `--resume` (`HTTP Range` + `If-Range` + `.part`), `stderr` Rich progress bar, path-traversal defense |
| `mkdir` | Complete | Confirmed live | Unit (API + Service) | `POST /media/folder?action=save` with `parentid`, unwraps `data.folder` |
| `mv` / `cp` / `rm` | Complete | Confirmed (live + web bundle) | Unit + CLI | `mv` moves & renames files (`save-metadata`) and renames folders (`folder?action=save`); `cp` uses `copy {id,parentid,name}`; `rm` handles files (`softdelete=true` / `media?action=delete`) & folders (`softdelete` / empty-200 `delete`) |
| `search` | Complete (client-side) | Confirmed (no server endpoint) | Unit (API) | Paginated client-side filter over enriched media items |
| `sync` | Complete (mocked) | Unverified live | Diff + manifest + lock + `SyncEngine.run()` + CLI | 3-way diff, verified per-action manifest commits, auto-creates remote subdirs, stale PID lock recovery, exits `4` (conflict) / `8` (failure) |
| `share` (`list`/`create`/`revoke`) | Complete | Confirmed (live folders + web bundle media sets) | Unit + CLI | Supports both media sets (`media/set`) and shared folders (`link/folder`, `link`) |
| `trash` (`ls`/`restore`/`empty`) | Complete | Confirmed (live list + web bundle restore/empty) | Unit + CLI | Cursor-paginated `POST /media/trash?action=get`, auto-dispatched media/folder `restore`, single-call `action=empty`, `--yes` guard |
| `config` (`get`/`set`) | Complete | N/A (local) | Unit + CLI | Per-profile TOML + `O2CLOUD_*` env precedence |
| Transport, errors, `--json`, redaction | Complete | Confirmed | High | Frozen exit codes `0..8`, stdout/stderr separation, redaction on logs & JSON errors, `request_rate_per_sec` rate limiter, redacted `--verbose` diagnostic logs |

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
- [ ] **P3.6 — Publish `v0.5.0` on GitHub Releases & PyPI** (version bump, `CHANGELOG.md`, and build verified on `main`; remaining step: register pending publisher on PyPI if not done yet and publish GitHub Release `v0.5.0`).
