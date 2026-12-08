"""Tests for P12: interactive Rich TUI explorer & disk-usage analyzer (o2cloud tui)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import respx
from rich.console import Console
from typer.testing import CliRunner

from o2cloud.api.models import MediaItem
from o2cloud.cli import app
from o2cloud.secrets import SecretStore
from o2cloud.tui import TuiNode, TuiState, build_tree_index, render_tui

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _sample_entries() -> list[MediaItem]:
    return [
        MediaItem(id="10", name="Photos", path="/Photos", mediatype="folder", date=200),
        MediaItem(id="11", name="2026", path="/Photos/2026", mediatype="folder", date=300),
        MediaItem(
            id="p1",
            name="sunset.jpg",
            path="/Photos/2026/sunset.jpg",
            mediatype="picture",
            size=800,
            etag="ep1",
            date=300,
        ),
        MediaItem(
            id="p2",
            name="cover.jpg",
            path="/Photos/cover.jpg",
            mediatype="picture",
            size=200,
            etag="ep2",
            date=250,
        ),
        MediaItem(
            id="f1",
            name="readme.txt",
            path="/readme.txt",
            mediatype="file",
            size=100,
            etag="ef1",
            date=100,
        ),
    ]


def _render_text(state: TuiState) -> str:
    buf = io.StringIO()
    Console(file=buf, force_terminal=False, width=100).print(render_tui(state))
    return buf.getvalue()


def test_build_tree_index_rolls_up_recursive_totals() -> None:
    root = build_tree_index("/", _sample_entries())
    assert root.recursive_bytes == 1100
    assert root.recursive_files == 3
    assert root.recursive_folders == 2

    photos = root.children["Photos"]
    assert photos.recursive_bytes == 1000
    assert photos.recursive_files == 2
    assert photos.recursive_folders == 1

    y2026 = photos.children["2026"]
    assert y2026.recursive_bytes == 800
    assert y2026.recursive_files == 1


def test_tui_state_navigation_sort_filter_inspector_help_and_actions() -> None:
    root = build_tree_index("/", _sample_entries())
    st = TuiState(root, source_label="live")

    # Initial sort is size desc -> Photos (1000 B) then readme.txt (100 B).
    assert [n.name for n in st.visible_children()] == ["Photos", "readme.txt"]
    assert st.selected_node() is not None and st.selected_node().name == "Photos"

    # Navigate down/up, home/end, pgup/pgdn.
    st.handle_key("j")
    assert st.selected_node() is not None and st.selected_node().name == "readme.txt"
    st.handle_key("k")
    assert st.selected_node() is not None and st.selected_node().name == "Photos"
    st.handle_key("G")
    assert st.selected_node() is not None and st.selected_node().name == "readme.txt"
    st.handle_key("g")
    assert st.selected_node() is not None and st.selected_node().name == "Photos"

    # Enter Photos -> sees 2026 (800 B) and cover.jpg (200 B).
    st.handle_key("ENTER")
    assert st.current_path == "/Photos"
    assert [n.name for n in st.visible_children()] == ["2026", "cover.jpg"]

    # Go back up -> cursor remembers Photos!
    st.handle_key("BACKSPACE")
    assert st.current_path == "/"
    assert st.selected_node() is not None and st.selected_node().name == "Photos"

    # Sort cycling: size -> name -> date -> size; reverse toggles.
    st.handle_key("s")
    assert st.sort_by == "name" and st.reverse is False
    st.handle_key("r")
    assert st.reverse is True
    st.handle_key("s")
    assert st.sort_by == "date"
    st.handle_key("s")
    assert st.sort_by == "size" and st.reverse is True

    # Live filter typing + Enter + Esc clear.
    st.handle_key("/")
    assert st.filter_mode is True
    for ch in "read":
        st.handle_key(ch)
    assert [n.name for n in st.visible_children()] == ["readme.txt"]
    st.handle_key("ENTER")
    assert st.filter_mode is False and st.filter_text == "read"
    st.handle_key("ESC")
    assert st.filter_text == "" and len(st.visible_children()) == 2

    # Inspector & help overlays render cleanly.
    st.handle_key("i")
    assert st.show_inspector is True
    st.handle_key("?")
    assert st.show_help is True
    rendered = _render_text(st)
    assert "o2cloud TUI" in rendered
    assert "Photos/" in rendered
    assert "Inspector" in rendered
    assert "Keybindings" in rendered

    # Download, URL, and Refresh callbacks work.
    downloaded: list[str] = []
    st.handle_key("d", on_download=lambda n: downloaded.append(n.path) or f"ok {n.name}")
    assert downloaded == ["/Photos"]
    st.handle_key("j")  # readme.txt
    st.handle_key("u", on_url=lambda n: f"URL: https://example/{n.item_id}")
    assert "https://example/f1" in st.status_message

    st.handle_key("R", on_refresh=lambda: build_tree_index("/", _sample_entries()))
    assert "Refreshed" in st.status_message

    # Quit sets quit_requested.
    st.handle_key("q")
    assert st.quit_requested is True


def test_tui_trash_confirmation_and_read_only_guard() -> None:
    # Read-only mode blocks D/x completely.
    st_ro = TuiState(build_tree_index("/", _sample_entries()), read_only=True)
    st_ro.handle_key("D")
    assert st_ro.confirm_delete is False
    assert "read-only" in st_ro.status_message

    # Normal mode requires 'y' confirmation; 'n' cancels; 'y' removes node & recalculates totals.
    st = TuiState(build_tree_index("/", _sample_entries()), read_only=False)
    st.handle_key("j")  # select readme.txt (100 B)
    st.handle_key("D")
    assert st.confirm_delete is True
    assert "Move 'readme.txt' to O2 Cloud trash" in _render_text(st)

    # Cancel with 'n'.
    st.handle_key("n")
    assert st.confirm_delete is False
    assert st.root_node.recursive_bytes == 1100

    # Confirm with 'y'.
    trashed: list[str] = []
    st.handle_key("x")
    assert st.confirm_delete is True

    def _trash(node: TuiNode) -> str:
        trashed.append(node.path)
        return f"Trashed {node.name}"

    st.handle_key("y", on_trash=_trash)
    assert trashed == ["/readme.txt"]
    assert st.root_node.recursive_bytes == 1000
    assert [n.name for n in st.visible_children()] == ["Photos"]


@respx.mock
def test_cli_tui_snapshot_live_cache_and_validation() -> None:
    store = SecretStore("default")
    store.set("token", TOKEN)

    # Rejects --json and invalid --sort cleanly.
    r_json = runner.invoke(app, ["tui", "/", "--json"])
    assert r_json.exit_code == 1
    assert json.loads(r_json.stdout)["error"]["code"] == "usage"

    assert runner.invoke(app, ["tui", "/", "--sort", "bogus"]).exit_code == 1

    # Mock live tree for --snapshot and index refresh -> --cache --snapshot.
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [{"id": "1", "mediatype": "file"}]}))
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "1", "name": "demo.bin", "size": 2048, "mediatype": "file"}]}
        )
    )

    r_live = runner.invoke(app, ["tui", "/", "--snapshot", "--read-only"])
    assert r_live.exit_code == 0, r_live.stdout
    assert "o2cloud TUI" in r_live.stdout
    assert "demo.bin" in r_live.stdout
    assert "2.0 KiB" in r_live.stdout

    # Populate SQLite index then launch TUI offline with --cache --snapshot.
    assert runner.invoke(app, ["index", "refresh", "/", "--json"]).exit_code == 0
    respx.clear()
    r_cache = runner.invoke(app, ["tui", "/", "--cache", "--snapshot"])
    assert r_cache.exit_code == 0, r_cache.stdout
    assert "[cache]" in r_cache.stdout
    assert "demo.bin" in r_cache.stdout


def test_tui_edge_cases_scrolling_filter_errors_and_empty_dir() -> None:
    from o2cloud.errors import NetworkError

    # Duplicate sibling filenames are disambiguated cleanly without crashing.
    dups = [
        MediaItem(id="1", name="dup.txt", path="/dup.txt", mediatype="file", size=10, date=1),
        MediaItem(id="2", name="dup.txt", path="/dup.txt", mediatype="file", size=20, date=2),
    ]
    dup_root = build_tree_index("/", dups)
    assert dup_root.recursive_bytes == 30
    assert len(dup_root.children) == 2

    # Empty directory rendering and safe no-op actions.
    empty_state = TuiState(build_tree_index("/", []))
    assert "(empty directory or no filter matches)" in _render_text(empty_state)
    empty_state.handle_key("ENTER")
    empty_state.handle_key("BACKSPACE")
    empty_state.handle_key("D")
    empty_state.handle_key("d")
    empty_state.handle_key("u")
    assert empty_state.selected_node() is None

    # Viewport scrolling with PGUP / PGDN / j / k across 25 items.
    many = [
        MediaItem(id=str(i), name=f"f{i:02d}.bin", path=f"/f{i:02d}.bin", mediatype="file", size=i)
        for i in range(1, 26)
    ]
    st = TuiState(build_tree_index("/", many), viewport_rows=5)
    st.handle_key("PGDN")
    assert st.selected_index == 5 and st.scroll_offset >= 1
    st.handle_key("G")
    assert st.selected_index == 24
    st.handle_key("PGUP")
    assert st.selected_index == 19
    st.handle_key("g")
    assert st.selected_index == 0 and st.scroll_offset == 0

    # Filter typing with BACKSPACE and ESC cancels cleanly.
    st.handle_key("/")
    st.handle_key("f")
    st.handle_key("2")
    st.handle_key("BACKSPACE")
    assert st.filter_text == "f"
    assert "filter: /f" in _render_text(st)
    st.handle_key("ESC")
    assert st.filter_mode is False and st.filter_text == ""

    # Inspector on file shows ETag & Date; ENTER on file toggles inspector without navigating.
    st.handle_key("i")
    assert st.show_inspector is True
    assert "ETag:" in _render_text(st)
    st.handle_key("ENTER")
    assert st.current_path == "/" and st.show_inspector is False

    # Missing callbacks and O2CloudError handling in download/url/trash/refresh.
    st.handle_key("d")
    assert "unavailable" in st.status_message
    st.handle_key("u")
    assert "unavailable" in st.status_message
    st.handle_key("R")
    assert "unavailable" in st.status_message

    def _boom(_: object = None) -> str:
        raise NetworkError("offline")

    st.handle_key("d", on_download=_boom)
    assert "Download failed" in st.status_message
    st.handle_key("u", on_url=_boom)
    assert "URL error" in st.status_message
    st.handle_key("R", on_refresh=_boom)  # type: ignore[arg-type]
    assert "Refresh failed" in st.status_message
    st.handle_key("D")
    st.handle_key("y", on_trash=_boom)
    assert "offline" in st.status_message

    # CTRL_C exits cleanly.
    st.handle_key("CTRL_C")
    assert st.quit_requested is True

    # Missing SQLite cache returns exit 3 via CLI.
    assert runner.invoke(app, ["tui", "/", "--cache", "--snapshot"]).exit_code == 3


@respx.mock
def test_cli_tui_interactive_callbacks_wiring(monkeypatch: object, tmp_path: Path) -> None:
    import o2cloud.commands.tui_cmd as tui_cmd

    store = SecretStore("default")
    store.set("token", TOKEN)

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [{"id": "1", "mediatype": "file"}]}))
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "1",
                        "name": "demo.bin",
                        "size": 5,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=tui1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=tui1").mock(
        return_value=httpx.Response(200, content=b"hello")
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))

    captured: dict[str, object] = {}

    def _fake_run_tui(
        state: TuiState,
        *,
        on_download: object = None,
        on_trash: object = None,
        on_url: object = None,
        on_refresh: object = None,
    ) -> None:
        node = state.selected_node()
        assert node is not None
        captured["dl"] = on_download(node)  # type: ignore[operator]
        captured["url"] = on_url(node)  # type: ignore[operator]
        captured["trash"] = on_trash(node)  # type: ignore[operator]
        captured["refresh"] = on_refresh()  # type: ignore[operator]

    monkeypatch.setattr(tui_cmd, "_is_interactive_tty", lambda: True)  # type: ignore[attr-defined]
    monkeypatch.setattr(tui_cmd, "run_tui", _fake_run_tui)  # type: ignore[attr-defined]

    res = runner.invoke(app, ["tui", "/", "--download-dir", str(tmp_path)])
    assert res.exit_code == 0
    assert (tmp_path / "demo.bin").read_bytes() == b"hello"
    assert "Downloaded demo.bin" in str(captured["dl"])
    assert "k=tui1" in str(captured["url"])
    assert "trash" in str(captured["trash"])
    assert captured["refresh"] is not None
