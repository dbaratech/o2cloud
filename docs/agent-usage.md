# Driving `o2cloud` from an AI agent (or any script)

`o2cloud` is built to be driven programmatically: a stable JSON contract, frozen exit codes,
env-var auth, and no interactive prompts under `--json`. This is the reference for consuming it.

## 1. Golden rules
- Always pass **`--json`**. It forces non-interactive mode and emits one JSON object on **stdout**;
  logs/progress go to **stderr**. Parse stdout, branch on the **exit code**.
- Provide credentials via **environment variables** (below) so nothing is interactive.
- Treat exit codes as the primary signal; the JSON `error.code` is the secondary, finer signal.

## 2. Output envelopes (stdout, with `--json`)
**Single success**
```json
{ "ok": true, "command": "quota", "data": { … } }
```
**Single error**
```json
{ "ok": false, "command": "ls", "error": { "code": "auth", "message": "…", "detail": { … } } }
```
**Batch** (upload/download/rm of several items) — `data` is always present, even on failure:
```json
{ "ok": false, "command": "upload",
  "data": [ { "target": "a.txt", "status": "ok",      "id": "…", "etag": "…" },
            { "target": "b.txt", "status": "conflict" },
            { "target": "c.txt", "status": "failed", "code": "network", "message": "…" } ],
  "error": { "code": "partial_failure", "message": "…", "counts": { … } } }
```
Per-item `status` ∈ `ok | skipped | conflict | failed`. `skipped` = intentional (`--skip`);
`conflict` = an unresolved destination collision (use `--force`/`--rename`/`--skip`).

## 3. Exit codes (frozen — safe to hard-code)
| Code | Meaning | Typical agent reaction |
|---|---|---|
| `0` | success | continue |
| `1` | usage / generic | fix the invocation |
| `2` | **auth** | session expired → trigger human re-login (see §5) |
| `3` | not found | the remote path/id doesn't exist |
| `4` | destination conflict | retry with `--force` / `--rename` / `--skip` |
| `5` | network / transport | retry with backoff |
| `6` | rate-limited (HTTP 429) | back off, retry later |
| `7` | insufficient quota | stop; free space |
| `8` | partial batch failure | inspect per-item `status` in `data` |

Batch aggregation: homogeneous all-failed → that cause's code; mixed failures → `8`; worst-case
conflict → `4`; all ok/skipped → `0`.

## 4. Invocation example
```python
import json, subprocess, os

def o2(*args, cookie, token):
    env = {**os.environ, "O2CLOUD_COOKIE": cookie, "O2CLOUD_TOKEN": token}
    p = subprocess.run(["o2cloud", *args, "--json"], env=env,
                       capture_output=True, text=True, encoding="utf-8")
    out = json.loads(p.stdout) if p.stdout.strip() else {}
    return p.returncode, out

code, res = o2("ls", "/", cookie=COOKIE, token=TOKEN)
if code == 2:
    request_human_relogin()          # auth expired
elif code == 0:
    for item in res["data"]:
        print(item.get("name") or item["id"], item["mediatype"])
```

## 5. Auth for agents (the one human-in-the-loop)
O2's session is a `JSESSIONID` cookie + `validationKey`, behind **SMS 2FA**, and there is **no
silent refresh** (the app's OAuth-refresh path needs a runtime-fetched client secret and SIM-based
MobileConnect — not reproducible headless; see `apk-analysis.md`). So:

- **Headless while valid:** inject the captured session and run fully unattended:
  - `O2CLOUD_COOKIE` = the full `Cookie` header (`JSESSIONID=…; validationKey=…`)
  - `O2CLOUD_TOKEN`  = the `validationKey` (32 hex)
  These override the keyring; nothing touches disk.
- **On `exit 2`:** the session expired. A **human** must re-authenticate once (`o2cloud login`
  opens a browser for credentials + SMS), then the new cookie/token is re-injected. A servlet
  session typically lasts hours, so this is periodic, not per-call — but it is **not**
  fire-and-forget forever.

Pattern: human logs in → export `O2CLOUD_COOKIE`/`O2CLOUD_TOKEN` into the agent's environment →
agent runs until it sees `exit 2` → agent signals for a fresh login.

## 6. Native MCP server (`o2cloud mcp`)

For MCP-capable clients (Claude Desktop/Code, Cursor, Gemini CLI, Codex, etc.), `o2cloud` includes a
zero-dependency JSON-RPC 2.0 `stdio` MCP server that talks directly to `O2CloudService` in-process:

```json
{
  "mcpServers": {
    "o2cloud": {
      "command": "o2cloud",
      "args": ["mcp"]
    }
  }
}
```

- **Read-only remote inspection by default:** with no extra flags, only remote inspection tools
  (`whoami`, `account`, `quota`, `ls`, `tree`, `stat`, `du`, `search`, `dedupe`, `index_status`,
  `read_text`, `labels`, `share_list`, `trash_ls`, `doctor`, `jobs_list`, `jobs_show`) and
  resources (`o2cloud://quota`, `o2cloud://root`, `o2cloud://labels`) are exposed. Local filesystem
  tools, signed URLs, public share creation, writes, and deletes are all **disabled by default**.
- **Opt-in local filesystem access & confinement:** local disk tools (`o2cloud_verify`,
  `o2cloud_sync_status`, `o2cloud_sync_plan`, `o2cloud_upload`, `o2cloud_download`) are only
  enabled when at least one `--allow-local-root <dir>` (repeatable) is passed. Passing
  `--allow-local-root` enables `--allow-local-read` by default (`verify`, `sync_status`,
  `sync_plan`, and `upload` when combined with `--allow-write`); local writes (`download`) also
  require `--allow-write` and `--allow-local-write` (enabled by default when both `--allow-write`
  and `--allow-local-root` are set). Use `--no-allow-local-read` / `--no-allow-local-write` to
  narrow access further. Symlinks inside allowed roots are rejected.
- **Independent capability opt-ins:**
  - `--allow-write` unlocks `mkdir`, `index_refresh`, `mv`, `cp`, `trash_restore` (plus `upload` /
    `download` when `--allow-local-root` is also provided). It does **not** unlock public sharing.
  - `--allow-share` independently unlocks `o2cloud_share_create`.
  - `--allow-signed-urls` independently unlocks `o2cloud_url`.
  - `--allow-delete` unlocks `rm`, `share_revoke`, and `trash_empty`. Both `o2cloud_trash_empty`
    and `o2cloud_rm(permanent=True)` still require explicit `confirm: true`.
- **Strict validation, bounded streaming & framing limits:** arguments are validated against each
  tool's `inputSchema` before touching disk or SAPI, rejecting `null` values for non-nullable
  properties (`UsageError`). `o2cloud_read_text` streams bounded bytes via HTTP `Range` (max 1 MiB)
  without loading entire files into RAM, and `serve_stdio()` enforces a 1 MiB max line limit.
- **Batch & verify error propagation:** partial batch failures/conflicts and failed `o2cloud_verify`
  checks set `isError: true` while preserving full per-item JSON in `content` and
  `structuredContent` (MCP 2025-03-26).
- **Allow-listed public DTOs:** `to_public_dict()` strips signed download `url`s and unmodeled
  provider fields across `MediaItem`, `Account`, `Plan`, `ShareLink`, `TrashItem`, and `Label`;
  enable `--allow-signed-urls` and call `o2cloud_url` explicitly only when a signed URL is needed.
- **Offline cache & pagination:** pass `"cache": true` and optional `"limit"` / `"cursor"` to
  `o2cloud_ls` or `o2cloud_search` (and `"cache": true` to `du`/`dedupe`) to query SQLite offline.
- **Inspect active tools:** `o2cloud mcp --list-tools --json` prints the exact schema, active
  capability booleans, and MCP annotations enabled for the selected flags.
- **Clean UTF-8 stdio stream:** stdout carries only newline-delimited UTF-8 JSON-RPC 2.0 messages;
  all logs go to stderr with secret redaction active.

## 7. Command cheatsheet (all except `cat`, `tui`, `mcp`, `serve webdav`, `serve web` accept `--json`)

- **Auth & diagnostics:** `login [--import-cookie <hdr|->] [--verify]` · `logout [--local-only]` · `whoami` ·
  `doctor [--online|--offline]`
- **Account & usage:** `account` · `quota [--counts]` · `du [remote] [-L N] [--cache]` ·
  `dedupe [remote] [--by etag|name-size|name|size] [--keep …] [--cache] [--trash-duplicates --yes --plan-id …] [--dry-run]` ·
  `labels [--shared/--no-shared]`
- **Browse & inspect:** `ls [remote] [--sort …] [--reverse] [--type …] [--min-size …] [--max-size …] [--cache] [--limit N] [--cursor C]` ·
  `tree [remote] [-L N] [--type …] [--no-detail]` · `stat <remote>` · `url <remote>` ·
  `cat <remote>` *(raw bytes to stdout; rejects `--json`)* ·
  `search <query> [--in <folder>] [--type …] [--glob] [--min-size …] [--max-size …] [--cache] [--limit N] [--cursor C]` ·
  `verify <local> <remote> [--verify-content] [-x <glob>…]` *(metadata default, SHA-256 with `--verify-content`; exit `4` on diff)*
- **Transfers & mutations:** `upload <local…> [--to <remote>] [-r] [--dry-run] [-x <glob>…] [-j 1..8] [--bwlimit 10M]` ·
  `download <remote…> [--to <local>] [-r] [--resume] [--dry-run] [-x <glob>…] [-j 1..8] [--bwlimit 10M]` ·
  `mkdir <remote> [-p]` · `mv <src> <dst> [--copy-and-trash]` · `cp <src> <dst> [-r]` · `rm <remote> [--permanent --yes]`
- **Sync & durable jobs:** `sync <local> <remote> [--up|--down|--two-way] [--dry-run] [--save-plan|--apply-plan <id>] [--delete] [--max-deletes N --confirm-deletes <plan_id>] [--verify-content] [--watch --interval 60 --max-runs N --max-history 50 --events]` ·
  `jobs list|show|pause|cancel|retry|resolve|restore-dry-run`
- **Index, TUI, WebDAV, Web, Daemon & MCP:** `index refresh|status|clear|search|du|dedupe|export` ·
  `tui [remote] [--cache] [--read-only] [--snapshot] [--plain] [--width N]` ·
  `serve webdav [--read-only] [--auth-user U] [--tls-cert C --tls-key K] [--allow-remote [--allow-insecure-http]] [--max-body-size …] [--bwlimit …]` *(set `O2CLOUD_WEBDAV_PASSWORD`)* ·
  `serve web` (`/api/v1/openapi.json`, loopback-only, nonce CSP, `POST /api/v1/session/import` requires `verify=true`) ·
  `daemon start|status|pause|resume|stop|autostart` · `desktop --status` ·
  `mcp [--allow-write] [--allow-delete] [--allow-share] [--allow-signed-urls] [--allow-local-root DIR] [--allow-local-read|--no-allow-local-read] [--allow-local-write|--no-allow-local-write] [--list-tools]`
- **Share, trash & config:** `share create <remote…> [-d <desc>] [--expires …] | list [-t media|folder] | revoke <id>` ·
  `trash ls [-t …] [--limit N] [--cursor C] | restore <id…> [-t …] | empty --yes` ·
  `config get [key] | set <key> <val> | unset <key> | profiles`

Multi-source `upload`/`download` require `--to`. Conflict flags: `--force` / `--skip` / `--rename`.
CLI parser/usage errors normalize to exit `1` (JSON envelope on stdout under `--json`); exit `2` is
strictly reserved for `AuthError`.

## 8. Identity, precedence, ambiguity & gotchas

- **Identity & resolution contract (replaces any assumption that IDs are always resolvable):**
  - **Format & precedence:** remote arguments accept either a POSIX path (`/Folder/name.ext`) or a
    bare numeric media ID (`1234567890`, without `/`). Inside a folder, an exact `item.id` match
    takes precedence over display `name`. A bare numeric ID falls back to batched
    `POST /media/<type>?action=get` across `file`, `picture`, `video`, `audio` — **not** folders
    (use a path for folders).
  - **Ambiguity (`ConflictError`, exit `4`):** if two or more items (or sibling folders) share the
    exact same name in one folder, resolution refuses to guess and raises `ConflictError` with
    `error.detail.candidates[]` (`id`, `name`, `mediatype`, `size`, `date`). Disambiguate by passing
    the chosen numeric `id`.
  - **Trash ID ambiguity:** if the same numeric ID exists in trash as both a folder and a media item,
    `trash restore <id>` raises `ConflictError` (exit `4`) unless `--type folder|file|picture|video|audio`
    is passed.
  - **Missing / unauthorized IDs:** an unknown or cross-account ID returns `NotFoundError` (exit `3`)
    or `AuthError` (exit `2`); IDs are only resolvable within the active authenticated account/origin.
- **`ls` names:** `ls`/`tree` resolve file names by default (a batch detail call). For maximum
  speed on huge folders where you only need ids, pass **`--no-detail`** (files then list by `id`).
- **Pre-flight health check:** run `o2cloud doctor --json` before long unattended pipelines to verify
  that both `JSESSIONID` and `validationKey` are present and the session is still active.
- **Avoid `argv` & shell-history leaks:** prefer `O2CLOUD_COOKIE`, `O2CLOUD_TOKEN`, and
  `O2CLOUD_WEBDAV_PASSWORD` env vars, or pipe into `o2cloud login --import-cookie - --verify`
  (validated in memory before persisting). Passing literal secrets via `argv`
  (`--import-cookie <value>`, `--auth-password`) emits a `stderr` warning.
- **Origin/account isolation & server-side `logout`:** credentials, `session.json`, `index.db`, and
  sync manifests are isolated by `(profile, base_url, account_id)` with no silent cross-origin
  fallback. `o2cloud logout` ends the session on O2's server and then clears local secrets and
  `session.json`. Read `data.server_session` (`revoked` · `already_invalid` · `none` ·
  `not_attempted` + `data.reason`); `revoked` is only reported after O2 rejects the old session.
  If the session cannot be ended the command fails with the error's exit code (e.g. `5`) and
  `error.detail.server_session = "not_revoked"` (or `"unconfirmed"`), with local
  credentials already removed (`error.detail.local_cleared = true`). `--local-only` never touches
  the network (see `SECURITY.md`).
- **HTTPS & SSRF guardrails:** configured URLs must use `https://`, session cookies are marked
  `secure=True`, direct download URLs reject private/loopback/link-local/off-origin hosts, and
  redirects are capped at 3 hops without HTTP downgrade or cross-host `Cookie` forwarding.
- **Safe previews:** use `--dry-run` / `--save-plan` on `sync`, `--dry-run` on `upload`/`download`,
  and `o2cloud verify --verify-content` when byte-level proof is needed.
- **Upload validation:** after `upload`, inspect `validation_state` (`validated`,
  `validation_pending`, `rejected`, `unknown`); eventual consistency can delay listing visibility.
- **`search`:** client-side filter live, or SQL-pushed via `--cache` (`o2cloud index refresh`).
