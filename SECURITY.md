# Security Policy

## Reporting a vulnerability

If you believe you have found a security vulnerability in `o2cloud`, please report it privately.

- Preferred: open a private advisory through **GitHub Security Advisories** ("Report a vulnerability"
  on the repository's Security tab).
- Alternatively, contact the maintainers privately (see the repository's contact details).

Please do not open a public issue for security-sensitive reports. Include a clear description, steps to
reproduce, and the affected version. **Never include real credentials** (cookies, tokens,
`JSESSIONID`, passwords, or personal data) in a report; redact them.

We aim to acknowledge reports promptly and to coordinate a fix and disclosure timeline with you.

## Secrets and data handling

- **Scoped credential storage:** credentials are stored only in the OS keyring (scoped per profile,
  origin, and account — with no silent cross-origin legacy fallback, even when `session.json` is
  absent; a successful `login` retires the profile's superseded entries) or supplied through `O2CLOUD_*`
  environment variables (`O2CLOUD_COOKIE`, `O2CLOUD_TOKEN`, `O2CLOUD_WEBDAV_PASSWORD`, etc.). They
  are **never** written to files, logs, or this repository.
- **Private persistence:** config files (`config.toml`), `session.json`, SQLite `index.db`
  (WAL/SHM), sync manifests/journals/local trash, durable job stores, and daemon state are created
  atomically with user-only permissions (`0700` dirs / `0600` files via `o2cloud._fs_private`).
- **Avoid `argv` credential leaks:** passing secrets on the command line (`--import-cookie <value>`,
  `--auth-password`) emits a `stderr` warning. Always prefer `--import-cookie -` (reading from
  `stdin`) and `O2CLOUD_WEBDAV_PASSWORD`. With `--verify`, `login` validates sessions in memory
  before persisting.
- **Secret redaction & allow-listed DTOs:** log output, `RedactingFilter`, `O2CloudError`,
  `BatchItem`, human errors, and exception tracebacks scrub tokens, cookies, `Authorization`
  (`Basic`/`Bearer`/`OAuth`) headers, `Cookie`/`Set-Cookie` headers, and signed download `k=` query
  parameters. Public DTOs (`to_public_dict()` on `MediaItem`, `Account`, `Plan`, `ShareLink`,
  `TrashItem`, `Label`) strip signed URLs and unmodeled provider fields (`extra="allow"`).
- **HTTPS & SSRF protection:** `https://` and TLS certificate verification are mandatory for all
  configured SAPI/upload/OIDC endpoints and `browser_login()`. Session cookies are marked
  `secure=True`. Direct download URLs reject private, loopback, link-local, and off-origin targets,
  and HTTP redirects are capped at 3 hops with no HTTP downgrade and no cross-host `Cookie`
  forwarding.
- **Server-side logout:** `o2cloud logout` first ends the session on O2's server
  (`POST /sapi/login?action=logout`, confirmed live on 2026-12-09: the same `JSESSIONID` is
  answered with HTTP 401 afterwards), **confirms** that O2 now rejects the session, and then
  clears the locally stored keyring secrets (origin/account-scoped and legacy entries) and
  `session.json`. The JSON result reports what happened in `server_session`: `revoked` (only
  after O2 answers the old session with 401), `already_invalid` (it had expired), `none`
  (nothing stored) or `not_attempted`.
  - Local credentials are **always** removed, also on errors and interrupts. If the session
    could not be ended the command exits with the error's code (e.g. `5` network, `2` if a
    gateway refuses the logout with 403) and `detail.server_session = "not_revoked"`: the remote
    session then stays valid until it expires. `"unconfirmed"` means O2 answered the logout
    request but the follow-up check could not be completed.
  - A session bound to a different origin is never sent anywhere: it is removed locally and
    reported as `not_attempted` (`reason: "origin_mismatch"`). O2 needs both the
    `validationKey` and the `JSESSIONID` cookie; with only one stored (e.g. after
    `login --import-token`) nothing is sent and the result is `incomplete_credentials`.
  - The reported outcome is decided by a follow-up request on a fresh connection, not by the
    answer to the logout call: a gateway answering for O2 or a lost response cannot produce a
    false `revoked` or a false failure.
  - The credentials to end are snapshotted in memory, so a retry cannot end a session stored
    by a concurrent `login`.
  - `--local-only` skips the server call on purpose (`reason: "local_only"`).
  - With `O2CLOUD_TOKEN`/`O2CLOUD_COOKIE` set, the session ended is the one in the environment.
  - Logout ends **only that session**. Other sessions of the account (web portal, other devices)
    stay open, and signing out in the web portal does not end an `o2cloud` session. If you
    suspect credential compromise, also change your Mi O2 password.

## Hardened local surfaces & supply chain

For the full 22-finding audit and remediation matrix (`SEC-01` – `SEC-22`), see
[`docs/auditoria-seguridad.md`](docs/auditoria-seguridad.md). Key defense-in-depth controls:

- **MCP server (`o2cloud mcp`):** least-privilege read-only remote inspection by default. Local
  filesystem tools (`o2cloud_verify`, `o2cloud_sync_status`, `o2cloud_sync_plan`, `o2cloud_upload`,
  `o2cloud_download`) are disabled unless `--allow-local-root <dir>` is passed, and symlinks inside
  allowed roots are rejected. Public sharing (`--allow-share`) and signed URLs
  (`--allow-signed-urls`) are independent opt-in flags; `o2cloud_rm(permanent=True)` and
  `o2cloud_trash_empty` require `confirm: true`; `o2cloud_read_text` streams bounded HTTP `Range`
  bytes; `serve_stdio()` enforces a 1 MiB line cap and rejects non-nullable `null` tool arguments.
- **WebDAV bridge (`o2cloud serve webdav`):** binds `127.0.0.1` by default, enforces strict `Host`
  validation (anti-DNS-rebinding), emits `X-Content-Type-Options: nosniff` and
  `Content-Security-Policy: default-src 'none'; sandbox` on `GET`/`HEAD`, validates `Host` and auth
  before reading request bodies, caps non-PUT bodies at 64 KiB (HTTP 413) and `<D:prop>` at 64
  elements while rejecting `DOCTYPE`/`ENTITY`, bounds `_dir_cache` to 512 LRU entries, and requires
  both `--auth-user`/`O2CLOUD_WEBDAV_PASSWORD` **and** `--tls-cert`/`--tls-key` (TLS ≥ 1.2) for
  `--allow-remote` unless `--allow-insecure-http` is explicitly passed.
- **Local Web Console (`o2cloud serve web`):** strictly loopback-only, zero dynamic `innerHTML` or
  inline `onclick=`, safely escaped `<script id="o2cloud-boot" type="application/json">`,
  per-response cryptographic CSP nonces (no `'unsafe-inline'`), `X-Content-Type-Options`,
  `Referrer-Policy`, `Cross-Origin-Resource-Policy`, and `Permissions-Policy` headers, strict
  `Host` + exact `Origin` + `Sec-Fetch-Site` + `X-O2Cloud-Token` checks, and `verify=true` required
  on `POST /api/v1/session/import` (HTTP 403 in `--read-only`).
- **Daemon IPC, files & terminal hygiene:** POSIX Unix socket IPC prioritizes `XDG_RUNTIME_DIR`,
  verifies `lstat()` `0700` dir ownership, `S_ISSOCK`, `umask(0o077)` bind permissions, and client
  socket ownership before sending tokens; autostart generation uses `plistlib`, safely quoted
  systemd units, and anti-symlink checks; sync glob matching runs in linear $O(N \cdot M)$ time
  (anti-ReDoS); resumable `.part` downloads use `O_NOFOLLOW`/`mkstemp`; and CLI/TUI output
  sanitizes ANSI/OSC/BiDi sequences and Rich markup.
- **CI/CD & release supply chain:** Ruff enables Bandit (`"S"`) security checks, dependencies are
  installed with `uv sync --frozen`, all GitHub Actions are pinned to 40-char commit SHAs, CI runs
  `pip-audit` against the frozen dependency export, and releases generate SLSA build provenance
  attestations (`actions/attest-build-provenance`) alongside PyPI Trusted Publishing (OIDC).

## Legal and interoperability notice

`o2cloud` is an **unofficial, personal interoperability client**. It is not affiliated with,
endorsed by, or supported by O2, Telefónica, or Funambol.

- It is intended for an account owner to access **their own data** in their own O2 Cloud account.
- It communicates with **undocumented endpoints** that were reverse-engineered from observed traffic;
  these may change or break at any time without notice.
- You are responsible for ensuring that your use complies with **O2's Terms of Service** and any
  applicable law. Use it at your own risk.
- The tool performs no bulk or abusive access and stores no credentials in the repository. It operates
  at app-like request rates against a single account.
