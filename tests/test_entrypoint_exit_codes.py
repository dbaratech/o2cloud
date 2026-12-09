"""The declared console entry point (``o2cloud.cli:entrypoint``) must exit with the frozen codes.

Regression for the exit-status bug where ``entrypoint()`` called
``app(standalone_mode=False)`` and discarded the exit code Typer *returns* in that mode, so
every domain error (auth, not found, usage raised by a command, ...) exited ``0``. The
existing subprocess tests only covered parser errors, which take a different branch.

The subprocess cases run exactly what an installed console script runs
(``sys.exit(entrypoint())``) with an isolated config/state dir and a null keyring, and none of
them reaches the network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from o2cloud.cli import entrypoint

_CONSOLE_SCRIPT = "import sys; from o2cloud.cli import entrypoint; sys.exit(entrypoint())"

# (id, argv, expected error slug, expected exit status)
_DOMAIN_ERRORS = [
    ("auth_no_session", ["whoami"], "auth", 2),
    ("usage_from_command", ["rm", "/x", "--permanent"], "usage", 1),
    ("usage_invalid_profile", ["--profile", "../evil", "config", "get"], "usage", 1),
    ("not_found_job", ["jobs", "show", "no-such-job"], "not_found", 3),
    ("not_found_daemon", ["daemon", "pause"], "not_found", 3),
]


def _run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("O2CLOUD_")},
        "O2CLOUD_CONFIG_DIR": str(tmp_path / "cfg"),
        "O2CLOUD_STATE_DIR": str(tmp_path / "state"),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    return subprocess.run(
        [sys.executable, "-c", _CONSOLE_SCRIPT, *args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


@pytest.mark.parametrize(
    ("argv", "code", "status"),
    [case[1:] for case in _DOMAIN_ERRORS],
    ids=[case[0] for case in _DOMAIN_ERRORS],
)
def test_console_script_exits_with_the_domain_error_code(
    tmp_path: Path, argv: list[str], code: str, status: int
) -> None:
    proc = _run(tmp_path, *argv, "--json")
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    assert proc.returncode == status


def test_console_script_batch_failure_exits_with_the_common_cause(tmp_path: Path) -> None:
    """A batch whose only item failed as ``not_found`` exits 3, not 0."""
    proc = _run(tmp_path, "upload", "missing.bin", "--to", "/", "--json")
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["data"][0]["status"] == "failed"
    assert payload["error"]["code"] == "not_found"
    assert proc.returncode == 3


def test_console_script_human_error_goes_to_stderr_with_its_code(tmp_path: Path) -> None:
    proc = _run(tmp_path, "whoami")
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "error [auth]" in proc.stderr


def test_console_script_parser_error_still_exits_1(tmp_path: Path) -> None:
    proc = _run(tmp_path, "ls", "--bogus-opt", "--json")
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["error"]["code"] == "usage"


@pytest.mark.parametrize("argv", [["--version"], ["config", "get", "--json"], ["--help"]])
def test_console_script_success_exits_0(tmp_path: Path, argv: list[str]) -> None:
    assert _run(tmp_path, *argv).returncode == 0


def test_entrypoint_raises_system_exit_with_the_command_code() -> None:
    """In-process: a command that fails through ``emit_fail`` surfaces its code."""
    with pytest.raises(SystemExit) as excinfo:
        entrypoint(["rm", "/x", "--permanent", "--json"])
    assert excinfo.value.code == 1

    with pytest.raises(SystemExit) as excinfo:
        entrypoint(["jobs", "show", "no-such-job", "--json"])
    assert excinfo.value.code == 3


def test_entrypoint_returns_normally_on_success() -> None:
    assert entrypoint(["config", "get", "--json"]) is None
