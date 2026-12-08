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
                       capture_output=True, text=True)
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

- **Read-only by default:** only inspection tools (`whoami`, `quota`, `ls`, `tree`, `stat`, `du`,
  `search`, `dedupe`, `index_status`, `labels`, `url`, `verify`, `share_list`, `trash_ls`, `doctor`)
  and resources (`o2cloud://quota`, `o2cloud://root`, `o2cloud://labels`) are exposed.
- **Opt-in mutations:** pass `--allow-write` to unlock `mkdir`, `upload`, `download`, `mv`, `cp`,
  `share_create`, and `trash_restore`; pass `--allow-delete` to unlock `rm`, `share_revoke`, and
  `trash_empty` (which still requires `confirm: true`).
- **Offline cache support:** pass `"cache": true` to `o2cloud_search`, `o2cloud_du`, or
  `o2cloud_dedupe` (or call `o2cloud_index_status`) to query the local SQLite index with zero SAPI
  traffic.
- **Inspect active tools:** `o2cloud mcp --list-tools --json` prints the exact schema list enabled
  for the selected flags.
- **Clean stdio stream:** stdout carries only newline-delimited JSON-RPC 2.0 messages; all logs go
  to stderr with secret redaction active.

## 7. Command cheatsheet (all except `cat`, `tui`, `mcp`, `serve webdav` accept `--json`)

- **Auth & diagnostics:** `login [--import-cookie <hdr|->] [--verify]` · `logout` · `whoami` ·
  `doctor [--online|--offline]`
- **Account & usage:** `account` · `quota [--counts]` · `du [remote] [-L N] [--cache]` ·
  `dedupe [remote] [--by etag|name-size|name|size] [--keep …] [--cache] [--trash-duplicates --yes] [--dry-run]` ·
  `labels [--shared/--no-shared]`
- **Browse & inspect:** `ls [remote] [--sort name|size|date] [--reverse] [--type …] [--min-size …] [--max-size …] [--no-detail]` ·
  `tree [remote] [-L N] [--type …] [--no-detail]` · `stat <remote>` · `url <remote>` ·
  `cat <remote>` *(raw bytes to stdout; rejects `--json`)* ·
  `search <query> [--in <folder>] [--type …] [--glob] [--min-size …] [--max-size …] [--cache]` ·
  `verify <local> <remote> [-x <glob>…]` *(read-only diff; exit `4` on mismatch)*
- **Transfers & mutations:** `upload <local…> [--to <remote>] [-r] [--dry-run] [-x <glob>…] [-j 1..8] [--bwlimit 10M]` ·
  `download <remote…> [--to <local>] [-r] [--resume] [--dry-run] [-x <glob>…] [-j 1..8] [--bwlimit 10M]` ·
  `mkdir <remote> [-p]` · `mv <src> <dst>` · `cp <src> <dst> [-r]` · `rm <remote> [--permanent]`
- **Sync:** `sync <local> <remote> [--up|--down|--two-way] [--dry-run] [--delete] [--prefer-local|--prefer-remote] [-x <glob>…] [--ignore-file …|--no-ignore-file] [--min-size …] [--max-size …] [-j 1..8] [--bwlimit 10M] [--watch --interval 60 --max-runs N] [--status|--reset-baseline]`
- **Index, TUI, WebDAV & MCP:** `index refresh [remote] | status | clear | search | du | dedupe` ·
  `tui [remote] [--cache] [--read-only] [--sort size|name|date] [--snapshot]` ·
  `serve webdav [--host 127.0.0.1] [--port 8080] [--read-only] [--auth-user …] [--bwlimit …]` ·
  `mcp [--allow-write] [--allow-delete] [--list-tools]`
- **Share, trash & config:** `share create <remote> [-d <desc>] [--expires …] | list [-t media|folder] | revoke <id>` ·
  `trash ls [-t …] | restore <id> | empty --yes` ·
  `config get [key] | set <key> <val> | unset <key> | profiles`

Multi-source `upload`/`download` require `--to`. Conflict flags: `--force` / `--skip` / `--rename`.

## 8. Gotchas
- **`ls` names:** `ls`/`tree` resolve file names by default (a batch detail call). For maximum
  speed on huge folders where you only need ids, pass **`--no-detail`** (files then list by `id`).
- **Pre-flight health check:** run `o2cloud doctor --json` before long unattended pipelines to verify
  that both `JSESSIONID` and `validationKey` are present and the session is still active.
- **Avoid shell-history leaks:** prefer `O2CLOUD_COOKIE` / `O2CLOUD_TOKEN` env vars, or pipe into
  `o2cloud login --import-cookie - --verify`.
- **Safe previews:** use `--dry-run` on `upload`, `download`, and `sync`, and `o2cloud verify` to
  confirm backups without mutating anything.
- **Eventual consistency:** after `upload`, a file may take a few seconds to appear in `ls`. Poll.
- **Operate by id when unsure:** `download`/`rm`/`stat`/`mv`/`cp`/`url`/`cat` accept a remote path
  **or** bare numeric item `id`; ids are unambiguous and always resolvable.
- **`search`:** confirmed client-side filter (O2 Cloud has no server search endpoint); combine
  `--in <folder>` and `--type <mediatype>` to minimize detail API calls on large accounts.
