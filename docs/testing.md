# Testing

The stack is **Python 3.11+** with **pytest**. Tests live in the top-level `tests/` directory and run
against the `o2cloud` package installed in editable mode. No live network is used in CI — the SAPI
client is mocked with `respx`, and the browser login is mocked with a fake session and clock.

## Test framework

- **Runner:** [`pytest`](https://docs.pytest.org/) (>= 8.0), configured in `pyproject.toml` under
  `[tool.pytest.ini_options]`.
- **Coverage:** [`pytest-cov`](https://pytest-cov.readthedocs.io/) (`[tool.coverage.*]`).
- **HTTP mocking:** [`respx`](https://lundberg.github.io/respx/) for the SAPI client (no live traffic
  in CI).
- **CLI testing:** Typer's `CliRunner` (`typer.testing.CliRunner`) for end-to-end command invocation,
  asserting exit codes and JSON envelopes.

## Running tests

Using `uv` (recommended):

```bash
# Run all tests
uv run pytest -q

# Run a single test file / test
uv run pytest tests/test_output.py
uv run pytest tests/test_output.py::test_aggregate_mixed_failed_is_partial_batch

# With coverage (terminal report with missing lines)
uv run pytest --cov --cov-report=term-missing
```

Without `uv` (activated virtual environment):

```bash
pytest -q
```

The opt-in read-only live smoke test (`whoami` + `quota` + root `ls` in `tests/test_live_smoke.py`)
is marked `live` and gated behind `O2CLOUD_LIVE=1`; it is skipped by default and never runs in CI.

## Test organization

- All tests live in the top-level `tests/` directory.
- File naming: `test_<module>.py` (e.g. `test_output.py`, `test_errors.py`, `test_config.py`,
  `test_secrets.py`, `test_cli.py`).
- Tests that need isolated config/state set `O2CLOUD_CONFIG_DIR` / `O2CLOUD_STATE_DIR` to a
  `tmp_path` (see `tests/conftest.py`).
- Keyring is mocked in-memory (see `tests/conftest.py`) so no OS keychain is touched.
- The **browser login** (`tests/test_browser_login.py`) uses a **fake session** and fake clock — no
  real Chromium/Playwright runs in CI. The real end-to-end login (which needs a human for the SMS
  step) is a manual verification, not a CI test.

## Writing tests

- Prefer testing the **pure functions** in `output.py` (envelope builders, exit-code aggregation)
  directly — they are decoupled from Typer.
- For CLI behaviour, use `CliRunner().invoke(app, [...])` and assert `result.exit_code` and the
  parsed JSON on stdout.
- Never write real secrets in tests; use the in-memory keyring fixture and `monkeypatch`.

## The full gate

```bash
uv lock --check                # frozen lockfile consistency
uv run ruff check .            # lint + Bandit ("S") security rules
uv run ruff format --check .   # formatting
uv run mypy src                # static typing (strict, 60 modules)
uv run pytest -q               # tests (394 passed, 1 skipped live smoke)
```

In CI (`.github/workflows/ci.yml`), all GitHub Actions are pinned to 40-character commit SHAs,
dependencies are installed via `uv sync --frozen`, and a dedicated `security-audit` job runs
`pip-audit` against `uv export --frozen`. Releases (`.github/workflows/publish.yml`, pinned to
`ubuntu-24.04`) also generate SLSA build provenance attestations via
`actions/attest-build-provenance`.

## Verification evidence categories (combined vs per-platform vs live)

Following [`docs/auditoria-producto.md`](auditoria-producto.md) and
[`docs/auditoria-seguridad.md`](auditoria-seguridad.md), test results and coverage are tracked
across four distinct layers — **combined coverage is never conflated with native-OS or live O2
certification**:

1. **Offline unit, integration, contract, benchmark, security & real-OS primitives (CI & local):**
   - HTTP SAPI mocked with `respx`; keyring mocked in-memory (`tests/conftest.py`).
   - Real OS primitives verified in tests: cross-process `subprocess` OS file locks & `SIGKILL`
     recovery (`test_p0_sync.py`), real CLI & UTF-8 MCP `subprocess` pipes
     (`test_p1_contracts_onboarding.py`), real macOS/POSIX `pty.openpty()` raw multibyte UTF-8
     input (`test_p1_tui_pty_and_pkg.py`), reproducible 1k/10k/100k SQLite pagination & `tracemalloc`
     benchmarks (`test_p1_pagination_jobs.py`), real HTTP/1.1 streaming WebDAV socket/socketpair
     exchanges (`test_p1_flows_webdav_stream.py`), and WCAG/OpenAPI/Unix-socket daemon IPC E2E
     (`test_p2_web_and_desktop.py`).
   - Dedicated security audit regression suite (`tests/test_security_audit.py`, 31 tests covering
     all 22 findings `SEC-01` – `SEC-22`): Web Console zero-`innerHTML` & CSP nonces, `Host`/
     `Origin`/`Sec-Fetch-Site` anti-DNS-rebinding, WebDAV `Host`/sandbox/TLS/64 KiB & 64-prop XML
     limits/512-entry LRU cache, origin/account isolation, eager profile & autostart hardening,
     HTTPS/SSRF/redirect bounds, POSIX Unix socket IPC checks, secret redaction, MCP least-privilege
     flags (`--allow-local-root`, `--allow-share`, `--allow-signed-urls`, `confirm: true`) &
     Range-streaming `read_text`, symlink & `O_NOFOLLOW` guards, linear-time anti-ReDoS globbing,
     ANSI/OSC/BiDi & Rich markup sanitization, `argv` warnings, CI supply-chain pinning, and
     allow-listed `to_public_dict()` DTOs.
2. **Installed-package smoke (clean wheel/sdist in isolated venv):**
   - Built via `uv build`, installed into a fresh isolated virtualenv outside the repo, and verified
     against `o2cloud --version`, `--help`, `doctor --offline --json`, `mcp --list-tools --json`,
     and parser exit-1 JSON envelopes (automated in `.github/workflows/ci.yml` `package-smoke` job
     using `uv sync --frozen` and SHA-40 pinned Actions across `ubuntu-24.04`, `macos-14`,
     `windows-2022`).
3. **Native OS & hardware matrix (WSL counts as Linux):**
   - Locally verified on **macOS ARM64 (`darwin`, Python 3.11)**.
   - Pending external certification on native **Linux (`ubuntu-24.04`)**, **Windows 11**,
     **Windows 10 22H2** (record OS build + login/import mode), **macOS Intel**, real OS
     keychains (Keychain / Credential Manager / Secret Service), removable drive unmount, and
     sleep/wake autostart lifecycle.
4. **Live O2 Cloud & external clients (opt-in manual/segregated session):**
   - `O2CLOUD_LIVE=1 pytest -m live` against a segregated test account & disposable prefix.
   - External WebDAV clients (Finder, Nautilus, Windows Explorer/WebClient, `rclone`), two external
     MCP hosts, multi-browser Web Console E2E (Chromium/Edge, Firefox, Safari), and manual screen
     reader review (VoiceOver, NVDA/Narrator, Orca).

## Black-box QA battery (`qa/`)

Separate from the unit gate (`testpaths = ["tests"]`), `qa/` holds a black-box battery that runs
the CLI as a subprocess through the declared console entry point. It has three layers selected by
markers: `offline` (fake `HOME`, null keyring, no network), `net` (`O2CLOUD_QA_NET=1`: the real
O2 server with synthetic, invalid credentials) and `live` (`O2CLOUD_QA_LIVE=1`: the real session;
it only creates and deletes a disposable `/_qa_o2cloud_<date>` folder and never runs
`share create`, `trash empty` or `logout`). Tests marked `finding("F-NNN")` document open
defects and are expected to fail until those are fixed, which is why the battery is not part of
the gate. See [`docs/auditoria-qa.md`](auditoria-qa.md) for commands, results and findings.

```bash
uv run pytest -c qa/pytest.ini qa -q -p no:cacheprovider
```

## Coverage

Run `uv run pytest --cov --cov-report=term-missing` to inspect branch/line coverage across
`src/o2cloud`. Platform-specific branches (e.g., Windows `msvcrt` paths when running on macOS/Linux,
native `tkinter` mainloop, live `O2CLOUD_LIVE=1` smoke) are reported separately from combined suite
coverage.
