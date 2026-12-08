"""Regression & PTY tests for P1-07 (portable accessible TUI) and P2-01 (CI/platform)."""

from __future__ import annotations

import io
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from o2cloud.api.models import MediaItem
from o2cloud.cli import app
from o2cloud.errors import AuthError, NetworkError
from o2cloud.index import MetadataIndex
from o2cloud.tui import (
    TuiNode,
    TuiState,
    build_tree_index,
    decode_posix_bytes,
    decode_windows_key,
    format_tui_timestamp,
    read_key_posix,
    render_tui,
    render_tui_plain,
    run_tui,
)

runner = CliRunner()


def _unicode_entries() -> list[MediaItem]:
    return [
        MediaItem(
            id="u1",
            name="informe á.txt",
            path="/informe á.txt",
            mediatype="file",
            size=4096,
            etag="eu1",
            date=1_700_000_000_000,  # 2023-11-14 22:13 UTC
        ),
        MediaItem(
            id="u2",
            name="niño_ñandú.pdf",
            path="/niño_ñandú.pdf",
            mediatype="file",
            size=2048,
            etag="eu2",
            date=1_700_086_400_000,
        ),
        MediaItem(
            id="u3",
            name="plain.log",
            path="/plain.log",
            mediatype="file",
            size=512,
            etag="eu3",
            date=1_700_172_800_000,
        ),
    ]


def _render_str(state: TuiState, *, width: int = 100) -> str:
    buf = io.StringIO()
    Console(file=buf, force_terminal=False, width=width).print(render_tui(state, width=width))
    return buf.getvalue()


def test_decode_posix_bytes_handles_utf8_combining_paste_csi_ss3_and_f10() -> None:
    # Full UTF-8 accents, euro sign, and split trailing byte preserved in remainder.
    raw = "áñ€".encode()
    toks, rem = decode_posix_bytes(raw[:-1])
    assert toks == ["á", "ñ"]
    assert rem == raw[-3:-1]
    toks2, rem2 = decode_posix_bytes(rem + raw[-1:])
    assert toks2 == ["€"]
    assert rem2 == b""

    # Combining accent (NFD a + combining acute).
    nfd = "a\u0301".encode()
    toks_nfd, rem_nfd = decode_posix_bytes(nfd)
    assert toks_nfd == ["a", "\u0301"]
    assert rem_nfd == b""

    # Bracketed paste strips wrapper markers and preserves UTF-8 content.
    pasted = b"\x1b[200~caf\xc3\xa9\x1b[201~"
    toks_p, rem_p = decode_posix_bytes(pasted)
    assert "".join(toks_p) == "café"
    assert rem_p == b""

    # CSI, SS3, F10, Ctrl-C, Enter, Backspace, standalone ESC.
    seq = b"\x1b[A\x1bOB\x1b[21~\x03\r\x7f"
    toks_s, _ = decode_posix_bytes(seq)
    assert toks_s == ["UP", "DOWN", "F10", "CTRL_C", "ENTER", "BACKSPACE"]
    toks_esc, rem_esc = decode_posix_bytes(b"\x1b", final_esc=False)
    assert toks_esc == [] and rem_esc == b"\x1b"
    toks_esc_final, rem_esc_final = decode_posix_bytes(b"\x1b", final_esc=True)
    assert toks_esc_final == ["ESC"] and rem_esc_final == b""


def test_decode_windows_key_supports_unicode_and_extended_keys() -> None:
    assert decode_windows_key("á") == "á"
    assert decode_windows_key("€") == "€"
    assert decode_windows_key("\r") == "ENTER"
    assert decode_windows_key("\x08") == "BACKSPACE"
    assert decode_windows_key("\x1b") == "ESC"
    assert decode_windows_key("\x03") == "CTRL_C"
    assert decode_windows_key("\xe0", "H") == "UP"
    assert decode_windows_key("\xe0", "P") == "DOWN"
    assert decode_windows_key("\xe0", "M") == "RIGHT"
    assert decode_windows_key("\xe0", "K") == "LEFT"
    assert decode_windows_key("\x00", "D") == "F10"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_real_posix_pty_multibyte_utf8_filter_keeps_accented_match() -> None:
    """Reproduces the audit PTY bug: typing '/' + 'á' + Enter must keep 'informe á.txt'."""
    import pty
    import termios
    import tty

    master_fd, slave_fd = pty.openpty()
    old_settings = termios.tcgetattr(slave_fd)
    try:
        tty.setraw(slave_fd)
        st = TuiState(build_tree_index("/", _unicode_entries()), source_label="live")

        # Write '/' then split UTF-8 bytes of 'á' (0xc3, 0xa1) across writes, then Enter.
        os.write(master_fd, b"/")
        k1 = read_key_posix(slave_fd, timeout=0.2)
        assert k1 == "/"
        st.handle_key(k1)
        assert st.filter_mode is True

        utf8_a_acute = "á".encode()
        assert len(utf8_a_acute) == 2
        os.write(master_fd, utf8_a_acute[:1])
        time.sleep(0.01)
        os.write(master_fd, utf8_a_acute[1:])
        k2 = read_key_posix(slave_fd, timeout=0.2)
        assert k2 == "á"
        st.handle_key(k2)

        os.write(master_fd, b"\r")
        k3 = read_key_posix(slave_fd, timeout=0.2)
        assert k3 == "ENTER"
        st.handle_key(k3)

        assert st.filter_mode is False
        assert st.filter_text == "á"
        assert "Filter active" in st.status_message
        assert "Filter cleared" not in st.status_message
        assert [n.name for n in st.visible_children()] == ["informe á.txt"]

        # NFD decomposed input ('a' + combining acute) also matches NFC 'informe á.txt'!
        st.handle_key("ESC")
        st.handle_key("/")
        st.handle_key("a")
        st.handle_key("\u0301")
        st.handle_key("ENTER")
        assert [n.name for n in st.visible_children()] == ["informe á.txt"]
    finally:
        termios.tcsetattr(slave_fd, termios.TCSADRAIN, old_settings)
        os.close(master_fd)
        os.close(slave_fd)


def test_responsive_render_48_cols_human_dates_distinct_states_and_plain_snapshot() -> None:
    st = TuiState(
        build_tree_index("/", _unicode_entries()),
        read_only=True,
        source_label="cache",
        cache_status="stale",
        profile="work",
    )
    st.show_inspector = True

    # 48-column narrow layout remains readable, preserves focus marker, hides D:trash.
    narrow = _render_str(st, width=48)
    assert "▸" in narrow
    assert "informe á.txt" in narrow
    assert "[cache]" in narrow
    assert "[stale]" in narrow
    assert "D:del" not in narrow
    assert "D:trash" not in narrow

    # Inspector displays human-readable UTC date instead of raw ms timestamp.
    wide = _render_str(st, width=100)
    assert format_tui_timestamp(1_700_000_000_000) == "2023-11-14 22:13 UTC"
    assert "2023-11-14 22:13 UTC" in wide
    assert "Date(ms):" not in wide

    # Separate empty-directory vs no-filter-matches states.
    st.filter_text = "nonexistent-xyz"
    no_match = _render_str(st, width=100)
    assert "no items match filter '/nonexistent-xyz'" in no_match

    empty_st = TuiState(build_tree_index("/", []))
    empty_txt = _render_str(empty_st, width=100)
    assert "(empty directory)" in empty_txt
    assert "no filter matches" not in empty_txt

    # Plain screen-reader snapshot has no ANSI escape sequences and includes readable metadata.
    st.filter_text = ""
    plain = render_tui_plain(st)
    assert "\x1b[" not in plain
    assert "profile=work" in plain
    assert "source=cache:stale" in plain
    assert "informe á.txt" in plain
    assert "2023-11-14 22:13 UTC" in plain


def test_run_tui_non_blocking_background_worker_and_focus_preservation() -> None:
    """Navigation stays responsive while a slow download executes in the background."""
    st = TuiState(build_tree_index("/", _unicode_entries()), source_label="live")
    started = threading.Event()
    release = threading.Event()

    def _slow_download(node: TuiNode) -> str:
        started.set()
        release.wait(timeout=2.0)
        return f"Downloaded {node.name}"

    scripted_keys = iter(["d", "j", "WAIT_DONE", "F10"])

    def _key_source(_timeout: float) -> str | None:
        try:
            tok = next(scripted_keys)
        except StopIteration:
            return "q"
        if tok == "j":
            assert started.wait(timeout=1.0), "download worker should have started"
            # While download is STILL blocked, user navigates down to item 1!
            return "j"
        if tok == "WAIT_DONE":
            # Verify navigation took effect while download was running!
            assert st.selected_node() is not None and st.selected_node().item_id == "u2"
            release.set()
            # Give worker thread a moment to post completion event.
            time.sleep(0.08)
            return None
        return tok

    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=80, height=24)
    run_tui(
        st,
        on_download=_slow_download,
        console=con,
        key_source=_key_source,
        screen=False,
    )
    assert st.quit_requested is True
    assert "Downloaded informe á.txt" in st.status_message
    # Focus stayed on u2 where user navigated during the background download!
    assert st.selected_node() is not None and st.selected_node().item_id == "u2"


def test_run_tui_background_error_preserves_selection_and_sets_recovery_hint() -> None:
    st = TuiState(build_tree_index("/", _unicode_entries()), source_label="live")
    st.handle_key("j")  # select u2
    assert st.selected_node() is not None and st.selected_node().item_id == "u2"

    def _fail_dl(_node: TuiNode) -> str:
        raise AuthError("session expired (401)")

    calls = 0

    def _keys(_timeout: float) -> str | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "d"
        if calls < 5:
            time.sleep(0.03)
            return None
        return "q"

    con = Console(file=io.StringIO(), force_terminal=False, width=80, height=24)
    run_tui(st, on_download=_fail_dl, console=con, key_source=_keys, screen=False)
    assert st.last_error == "session expired (401)"
    assert st.recovery_hint is not None and "o2cloud login" in st.recovery_hint
    assert st.selected_node() is not None and st.selected_node().item_id == "u2"


def test_replace_tree_preserves_selection_by_item_id_and_cli_plain_cache(tmp_path: Path) -> None:
    # item_id focus preservation across rename/reorder in replace_tree.
    st = TuiState(build_tree_index("/", _unicode_entries()), source_label="live")
    st.handle_key("j")
    assert st.selected_node() is not None and st.selected_node().item_id == "u2"

    updated = [
        MediaItem(id="u1", name="informe á.txt", path="/informe á.txt", mediatype="file", size=100),
        MediaItem(id="u3", name="plain.log", path="/plain.log", mediatype="file", size=9000),
        MediaItem(
            id="u2", name="niño_renamed.pdf", path="/niño_renamed.pdf", mediatype="file", size=500
        ),
    ]
    st.replace_tree(build_tree_index("/", updated))
    assert st.selected_node() is not None and st.selected_node().item_id == "u2"

    # CLI --cache --plain renders accessible linear output with cache coverage status.
    class _StubSvc:
        class config:
            base_url = "https://cloud.o2online.es/sapi"

        def tree_with_status(
            self, remote: str = "/", *, detail: bool = True
        ) -> tuple[list[MediaItem], bool, list[str]]:
            return _unicode_entries(), True, []

    idx = MetadataIndex("default")
    idx.refresh(_StubSvc(), "/")  # type: ignore[arg-type]
    res = runner.invoke(app, ["tui", "/", "--cache", "--plain"])
    assert res.exit_code == 0, res.stdout + res.stderr
    assert "\x1b[" not in res.stdout
    assert "source=cache:complete" in res.stdout
    assert "informe á.txt" in res.stdout

    # CLI --cache --snapshot --width 48 works without raw mode.
    res48 = runner.invoke(app, ["tui", "/", "--cache", "--snapshot", "--width", "48"])
    assert res48.exit_code == 0, res48.stdout + res48.stderr
    assert "informe á.txt" in res48.stdout

    # NetworkError recovery hint on sync error path.
    st2 = TuiState(build_tree_index("/", _unicode_entries()))
    st2.handle_key("R", on_refresh=lambda: (_ for _ in ()).throw(NetworkError("timeout")))
    assert st2.recovery_hint is not None and "network" in st2.recovery_hint.lower()
