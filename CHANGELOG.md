# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
  deletion (`rm`), reject unsupported in-place file renames clearly, and iterate `--rename` suffixes
  safely (including dotfiles and multi-dot names).
- `tree` now tracks visited folder ids to prevent infinite recursion if the backend ignores
  `parent_id`.
- `TrashApi.empty()` now dispatches permanent deletion using each item's `mediatype` instead of
  hardcoding `/media/file`.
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

[Unreleased]: https://github.com/dbaratech/o2cloud/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.4.0
[0.3.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.3.0
[0.2.0]: https://github.com/dbaratech/o2cloud/releases/tag/v0.2.0
