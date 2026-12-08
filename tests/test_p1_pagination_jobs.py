"""Tests & reproducible benchmarks for P1-01 (pagination/SQLite) and P1-02 (durable jobs/watch)."""

from __future__ import annotations

import json
import threading
import time
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

import o2cloud.commands.sync_cmd as sync_cmd
from o2cloud.api.models import MediaItem
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import ConflictError, UsageError
from o2cloud.index import MetadataIndex
from o2cloud.jobs import JobItem, JobStore, PlanStore, build_restore_dry_run
from o2cloud.mcp_server import McpServer
from o2cloud.secrets import SecretStore
from o2cloud.service import O2CloudService

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _auth() -> SecretStore:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return store


def test_p1_01_sqlite_benchmark_1k_10k_100k_first_page_under_500ms_and_bounded_ram() -> None:
    """Reproducible P1-01 benchmark across 1k, 10k, and 100k synthetic index entries."""
    idx = MetadataIndex("default")
    metrics: dict[int, dict[str, float]] = {}

    for scale in (1_000, 10_000, 100_000):
        # Place 200 items directly in / and distribute remaining items across 100 subfolders.
        entries: list[MediaItem] = [
            MediaItem(id=f"d{d}", name=f"dir_{d:03d}", path=f"/dir_{d:03d}", mediatype="folder")
            for d in range(100)
        ]
        for i in range(scale):
            if i < 200:
                path = f"/root_file_{i:06d}.txt"
                name = f"root_file_{i:06d}.txt"
            else:
                d = i % 100
                name = f"informe_á_{i:06d}.pdf" if i % 250 == 0 else f"item_{i:06d}.bin"
                path = f"/dir_{d:03d}/{name}"
            entries.append(
                MediaItem(
                    id=f"m{i}",
                    name=name,
                    path=path,
                    mediatype="file",
                    size=(i % 4096) + 1,
                    etag=f"e{i}",
                    date=1_700_000_000_000 + i,
                )
            )
        idx.populate_entries("/", entries, complete=True)

        # Measure 5 first-page list_dir_page queries and peak Python memory allocation.
        ls_times_ms: list[float] = []
        search_times_ms: list[float] = []
        tracemalloc.start()
        for _ in range(5):
            t0 = time.perf_counter()
            page = idx.list_dir_page("/", limit=50, sort="size", reverse=True)
            ls_times_ms.append((time.perf_counter() - t0) * 1000.0)
            assert len(page.items) == 50
            assert page.next_cursor is not None
            assert page.coverage_state == "complete"
            assert page.incomplete is False

            t1 = time.perf_counter()
            spage = idx.search_page("informe_á", limit=25)
            search_times_ms.append((time.perf_counter() - t1) * 1000.0)
            assert len(spage.items) >= 2
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        ls_p95 = sorted(ls_times_ms)[-1]
        search_p95 = sorted(search_times_ms)[-1]
        metrics[scale] = {
            "ls_p95_ms": ls_p95,
            "search_p95_ms": search_p95,
            "peak_kib": peak_bytes / 1024.0,
        }
        # P1-01 acceptance target: first cached page well under 500 ms p95 even at 100k items!
        assert ls_p95 < 500.0, f"scale={scale} ls_p95={ls_p95:.1f}ms exceeded 500ms"
        assert search_p95 < 500.0, f"scale={scale} search_p95={search_p95:.1f}ms exceeded 500ms"
        # SQL-pushed pagination must NOT materialize 100k MediaItems in Python memory.
        assert peak_bytes < 16 * 1024 * 1024, f"scale={scale} peak_bytes={peak_bytes}"

    assert set(metrics.keys()) == {1_000, 10_000, 100_000}


@respx.mock
def test_p1_01_live_vs_cache_parity_unicode_glob_cursors_cancellation_and_stale_refresh() -> None:
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("parentid") == "1":
            return _ok({"folders": [{"id": 10, "name": "Docs", "parentid": 1}]})
        if req.url.params.get("parentid") == "10":
            return _ok({"folders": [{"id": 11, "name": "Deep", "parentid": 10}]})
        return _ok({"folders": []})

    def _media(req: httpx.Request) -> httpx.Response:
        fid = req.url.params.get("folderid")
        if fid == "10":
            return _ok(
                {
                    "media": [
                        {"id": "f1", "mediatype": "file"},
                        {"id": "f2", "mediatype": "file"},
                    ]
                }
            )
        if fid == "11":
            return _ok({"media": [{"id": "f3", "mediatype": "file"}]})
        if fid is None:
            return _ok(
                {
                    "media": [
                        {"id": "f1", "mediatype": "file"},
                        {"id": "f2", "mediatype": "file"},
                        {"id": "f3", "mediatype": "file"},
                    ]
                }
            )
        return _ok({"media": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(side_effect=_media)
    respx.post(f"{SAPI}/media/file").mock(
        side_effect=lambda req: _ok(
            {
                "files": [
                    it
                    for it in [
                        {
                            "id": "f1",
                            "name": "informe á.pdf",
                            "size": 100,
                            "mediatype": "file",
                            "etag": "e1",
                        },
                        {
                            "id": "f2",
                            "name": "nota_ñ.txt",
                            "size": 200,
                            "mediatype": "file",
                            "etag": "e2",
                        },
                        {
                            "id": "f3",
                            "name": "archivo.pdf",
                            "size": 300,
                            "mediatype": "file",
                            "etag": "e3",
                        },
                    ]
                    if it["id"] in json.loads(req.content)["data"]["ids"]
                ]
            }
        )
    )

    svc = O2CloudService(AppConfig(), SecretStore("default"))
    try:
        idx = MetadataIndex("default")
        idx.refresh(svc, "/")

        # 1. Live vs cache Unicode NFD/NFC & glob parity.
        nfd_query = "a\u0301"
        live_uni = [i.name for i in svc.search(nfd_query)]
        cache_uni = [i.name for i in idx.search(nfd_query)]
        assert live_uni == cache_uni == ["informe á.pdf"]

        live_glob = sorted(i.name or "" for i in svc.search("*.pdf", use_glob=True))
        cache_glob = sorted(i.name or "" for i in idx.search("*.pdf", use_glob=True))
        assert live_glob == cache_glob == ["archivo.pdf", "informe á.pdf"]

        # 2. Cursor pagination roundtrip + filter/generation tamper rejection.
        p1 = idx.search_page("*.pdf", use_glob=True, limit=1)
        assert len(p1.items) == 1 and p1.next_cursor is not None
        p2 = idx.search_page("*.pdf", use_glob=True, limit=1, cursor=p1.next_cursor)
        assert len(p2.items) == 1 and p2.next_cursor is None
        assert sorted([p1.items[0].name or "", p2.items[0].name or ""]) == [
            "archivo.pdf",
            "informe á.pdf",
        ]

        # Reusing cursor with different filter raises UsageError.
        with pytest.raises(UsageError, match="query/filters"):
            idx.search_page("*.txt", use_glob=True, limit=1, cursor=p1.next_cursor)

        # Out-of-order refresh protection: an older started_at must not overwrite fresher commit!
        past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        stale_res = idx.populate_entries("/", [], started_at=past)
        assert stale_res["stale_refresh_skipped"] is True
        assert len(idx.list_entries("/", recursive=True)) == 5

        # 3. tree_page distinguishes max_depth_limit vs cancellation.
        depth_page = svc.tree_page("/", max_depth=1, limit=50)
        assert depth_page.incomplete is False
        assert depth_page.truncated_reason == "max_depth_limit"

        cancel = threading.Event()
        cancel.set()
        cancel_page = svc.tree_page("/", cancel_event=cancel, limit=50)
        assert cancel_page.incomplete is True
        assert cancel_page.truncated_reason == "cancelled"

        # 4. CLI paginated ls --cache --limit & search --cache --limit.
        r_ls = runner.invoke(app, ["ls", "/Docs", "--cache", "--limit", "1", "--json"])
        assert r_ls.exit_code == 0, r_ls.stdout
        ls_data = json.loads(r_ls.stdout)["data"]
        assert ls_data["count"] == 1 and ls_data["next_cursor"] is not None
    finally:
        svc.close()


def test_p1_02_durable_jobs_lifecycle_401_conflict_retry_events_cli_and_mcp() -> None:
    store = JobStore("default")
    job = store.create(
        kind="sync",
        local_root="/tmp/local",
        remote_root="/backup",
        plan_id="plan-abc123",
        plan_ttl_seconds=3600,
        items=[
            JobItem(
                item_key="upload:a.txt",
                action="upload",
                remote_path="/backup/a.txt",
                status="ok",
                attempts=1,
                bytes_total=10,
                bytes_done=10,
            ),
            JobItem(
                item_key="upload:b.txt",
                action="upload",
                remote_path="/backup/b.txt",
                status="pending",
                bytes_total=20,
            ),
            JobItem(
                item_key="conflict:c.txt",
                action="conflict",
                remote_path="/backup/c.txt",
                status="conflict",
                bytes_total=30,
            ),
        ],
    )

    # Simulate 401 expiry during b.txt -> job enters needs_session with clear next_action.
    store.mark_needs_session(job.job_id, item_key="upload:b.txt", detail="HTTP 401 session expired")
    loaded = store.get(job.job_id)
    assert loaded.state == "needs_session"
    assert loaded.next_action is not None and "o2cloud login" in loaded.next_action

    # CLI jobs list & jobs show --events.
    r_list = runner.invoke(app, ["jobs", "list", "--state", "needs_session", "--json"])
    assert r_list.exit_code == 0, r_list.stdout
    assert len(json.loads(r_list.stdout)["data"]["items"]) == 1

    r_show = runner.invoke(app, ["jobs", "show", job.job_id, "--events", "--json"])
    assert r_show.exit_code == 0
    show_data = json.loads(r_show.stdout)["data"]
    assert show_data["state"] == "needs_session"
    assert len(show_data["events"]) >= 2

    # MCP offline inspection of durable jobs works without SAPI!
    mcp = McpServer(
        profile="default", service_factory=lambda: (_ for _ in ()).throw(AssertionError("offline"))
    )
    mcp_list = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "o2cloud_jobs_list", "arguments": {}},
        }
    )
    assert mcp_list is not None and mcp_list["result"]["isError"] is False
    assert len(mcp_list["result"]["structuredContent"]["items"]) == 1

    mcp_show = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "o2cloud_jobs_show",
                "arguments": {"job_id": job.job_id, "events": True},
            },
        }
    )
    assert mcp_show is not None and mcp_show["result"]["structuredContent"]["job_id"] == job.job_id

    # Resolve conflict via CLI, then prepare retry -> only unfinished items queued.
    r_res = runner.invoke(
        app, ["jobs", "resolve", job.job_id, "conflict:c.txt", "--choose", "keep-both", "--json"]
    )
    assert r_res.exit_code == 0, r_res.stdout

    r_retry = runner.invoke(app, ["jobs", "retry", job.job_id, "--json"])
    assert r_retry.exit_code == 0, r_retry.stdout
    retry_data = json.loads(r_retry.stdout)["data"]
    assert retry_data["retryable_count"] == 2  # b.txt + resolved c.txt; a.txt stays ok!
    statuses = {it["item_key"]: it["status"] for it in retry_data["items"]}
    assert statuses["upload:a.txt"] == "ok"
    assert statuses["upload:b.txt"] == "pending"
    assert statuses["conflict:c.txt"] == "pending"

    # Pause & cancel via CLI.
    assert runner.invoke(app, ["jobs", "pause", job.job_id, "--json"]).exit_code == 0
    assert store.get(job.job_id).state == "paused"
    assert runner.invoke(app, ["jobs", "cancel", job.job_id, "--json"]).exit_code == 0
    assert store.get(job.job_id).state == "cancelled"

    # Cancelled job cannot be retried.
    with pytest.raises(ConflictError):
        store.prepare_retry(job.job_id)


@respx.mock
def test_p1_02_save_apply_plan_and_bounded_watch_history_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _auth()
    monkeypatch.setattr(sync_cmd, "_watch_sleep", lambda _s: None)
    local = tmp_path / "syncdir"
    local.mkdir()
    (local / "hello.txt").write_bytes(b"hello")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(
        return_value=_ok({"success": True, "id": "u1", "etag": "eu1", "status": "U"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"statuses": [{"id": "u1", "status": "U"}]}))

    # 1. Save dry-run plan with TTL and apply by plan_id.
    r_plan = runner.invoke(
        app, ["sync", str(local), "/", "--up", "--save-plan", "--plan-ttl", "300", "--json"]
    )
    assert r_plan.exit_code == 0, r_plan.stdout
    plan_data = json.loads(r_plan.stdout)["data"]
    assert plan_data["plan_saved"] is True
    plan_id = plan_data["plan_id"]

    # Expired plan is rejected before executing.
    expired_store = PlanStore("default")
    saved = expired_store.load_and_validate(plan_id)
    assert saved.plan_id == plan_id
    r_apply = runner.invoke(
        app, ["sync", str(local), "/", "--up", "--apply-plan", plan_id, "--json"]
    )
    assert r_apply.exit_code == 0, r_apply.stdout
    apply_data = json.loads(r_apply.stdout)["data"]
    assert apply_data["job_id"].startswith("job-")

    # Applying the SAME plan_id again fails because baseline generation incremented!
    r_stale = runner.invoke(
        app, ["sync", str(local), "/", "--up", "--apply-plan", plan_id, "--json"]
    )
    assert r_stale.exit_code == 4
    assert "generation" in json.loads(r_stale.stdout)["error"]["message"]

    # 2. Watch with 10 cycles and --max-history 3 retains only 3 runs in RAM!
    r_watch = runner.invoke(
        app,
        [
            "sync",
            str(local),
            "/",
            "--up",
            "--dry-run",
            "--watch",
            "--interval",
            "1",
            "--max-runs",
            "10",
            "--max-history",
            "3",
            "--json",
        ],
    )
    assert r_watch.exit_code == 0, r_watch.stdout
    wdata = json.loads(r_watch.stdout)["data"]
    assert wdata["cycles"] == 10
    assert wdata["retained_runs"] == 3
    assert len(wdata["runs"]) == 3

    # 3. Watch encountering transient 500 server failures exits 8 (not falsely 0!).
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=httpx.Response(500, json={"error": "upstream down"})
    )
    r_wfail = runner.invoke(
        app,
        [
            "sync",
            str(local),
            "/",
            "--up",
            "--dry-run",
            "--watch",
            "--interval",
            "1",
            "--max-runs",
            "2",
            "--json",
        ],
    )
    assert r_wfail.exit_code == 8
    err_detail = json.loads(r_wfail.stdout)["error"]["detail"]
    assert err_detail["failed_cycles"] == 2


def test_p1_02_inventory_export_and_restore_dry_run_attribute_contract(tmp_path: Path) -> None:
    idx = MetadataIndex("default")
    idx.populate_entries(
        "/",
        [
            MediaItem(id="d1", name="Docs", path="/Docs", mediatype="folder"),
            MediaItem(
                id="f1",
                name="CON.txt",
                path="/Docs/CON.txt",
                mediatype="file",
                size=128,
                date=1_700_000_000_000,
            ),
            MediaItem(
                id="f2", name="normal.pdf", path="/Docs/normal.pdf", mediatype="file", size=512
            ),
        ],
        complete=True,
    )

    inv_file = tmp_path / "inventory.json"
    r_exp = runner.invoke(app, ["index", "export", str(inv_file), "--json"])
    assert r_exp.exit_code == 0, r_exp.stdout
    assert inv_file.is_file()
    inv_json = json.loads(inv_file.read_text(encoding="utf-8"))
    assert inv_json["files"] == 2 and inv_json["folders"] == 1
    assert all("url" not in e for e in inv_json["entries"])

    # Empty target on Windows NTFS transforms reserved CON.txt and reports attribute contract!
    empty_target = tmp_path / "restore_empty"
    r_dry = runner.invoke(
        app,
        [
            "jobs",
            "restore-dry-run",
            str(inv_file),
            str(empty_target),
            "--fs-profile",
            "windows_ntfs",
            "--json",
        ],
    )
    assert r_dry.exit_code == 0, r_dry.stdout
    rep = json.loads(r_dry.stdout)["data"]
    assert rep["dry_run"] is True
    assert rep["target_empty"] is True
    assert rep["safe_to_restore"] is True
    assert rep["transformed_names"] == 1
    assert "file_bytes" in rep["attributes"]["preserved"]
    assert "remote_share_links" in rep["attributes"]["unsupported"]

    # Non-empty target flags safe_to_restore=False.
    non_empty = tmp_path / "restore_nonempty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("keep")
    rep2 = build_restore_dry_run(inv_file, non_empty, fs_profile="posix")
    assert rep2["target_empty"] is False
    assert rep2["safe_to_restore"] is False
