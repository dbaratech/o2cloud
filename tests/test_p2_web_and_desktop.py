"""E2E, accessibility, latency & IPC tests for P2-02 (Web Console/API v1) and P2-03 (Desktop)."""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import time
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.daemon import (
    IPC_PROTOCOL_VERSION,
    UserDaemon,
    generate_autostart_descriptor,
    send_daemon_ipc,
    set_autostart_enabled,
)
from o2cloud.desktop import DesktopController, open_folder_command
from o2cloud.errors import ConflictError
from o2cloud.jobs import JobItem, JobStore
from o2cloud.secrets import SecretStore, build_secret_store
from o2cloud.service import O2CloudService
from o2cloud.web_api import LocalWebApp, build_openapi_spec, create_web_server

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _make_svc() -> O2CloudService:
    cfg = AppConfig()
    return O2CloudService(cfg, build_secret_store("default", cfg))


def test_p2_02_web_console_security_wcag_accessibility_and_openapi() -> None:
    # 1. Non-loopback host is strictly refused for local Web Console.
    web = LocalWebApp(_make_svc, profile="default", lang="es")
    with pytest.raises(Exception, match="loopback"):
        create_web_server(web, host="0.0.0.0", port=8765)
    assert runner.invoke(app, ["serve", "web", "--host", "0.0.0.0", "--json"]).exit_code == 1

    # 2. OpenAPI 3.1 contract exposes all versioned product paths.
    spec = build_openapi_spec()
    assert spec["openapi"] == "3.1.0"
    for route in (
        "/api/v1/session",
        "/api/v1/items",
        "/api/v1/storage",
        "/api/v1/jobs",
        "/api/v1/shares",
        "/api/v1/trash",
        "/api/v1/doctor",
    ):
        assert route in spec["paths"]
    assert web.handle("GET", "/api/v1/openapi.json").status == 200

    # 3. Token & cross-origin protection on /api/v1/*.
    assert web.handle("GET", "/api/v1/capabilities").status == 401
    assert (
        web.handle(
            "GET",
            "/api/v1/capabilities",
            {"X-O2Cloud-Token": web.session_token, "Origin": "https://evil.example"},
        ).status
        == 403
    )
    ok_cap = web.handle("GET", "/api/v1/capabilities", {"X-O2Cloud-Token": web.session_token})
    assert ok_cap.status == 200 and ok_cap.json()["api_version"] == "v1"

    # 4. WCAG 2.2 AA landmarks, 6 views, 320px/200% zoom CSS, and zero leaked secrets in HTML!
    SecretStore("default").set("token", TOKEN)
    page_resp = web.handle("GET", "/")
    assert page_resp.status == 200
    html_text = page_resp.body.decode("utf-8")
    assert TOKEN not in html_text  # O2 credential NEVER exposed to browser!
    for required in (
        'lang="es"',
        'class="skip-link" href="#main-content"',
        "<header>",
        'aria-label="Navegación principal"',
        '<main id="main-content"',
        'role="status" aria-live="polite"',
        'role="alert" aria-live="assertive"',
        ":focus-visible",
        "@media (max-width: 360px)",
        "prefers-color-scheme: dark",
        "prefers-contrast: more",
        'id="view-connect"',
        'id="view-files"',
        'id="view-storage"',
        'id="view-jobs"',
        'id="view-shares"',
        'id="view-prefs"',
        'aria-label="Breadcrumb"',
        '<th scope="col">',
        'id="upload-picker"',
    ):
        assert required in html_text, f"missing WCAG/view element: {required}"


@respx.mock
def test_p2_02_full_e2e_user_journey_and_under_100ms_local_latency() -> None:
    """E2E: connect -> browse -> copy -> progress -> resolve conflict -> 401 expiry -> recover."""
    respx.get(f"{SAPI}/profile").mock(
        side_effect=lambda req: (
            _ok({"userid": "u1", "username": "maria@o2.es"})
            if req.url.params.get("validationkey") == TOKEN
            else httpx.Response(401, json={"error": {"code": "AUTH_01", "message": "expired"}})
        )
    )
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        side_effect=lambda req: _ok(
            {"folders": [{"id": 10, "name": "Copias", "parentid": 1}]}
            if req.url.params.get("parentid") == "1"
            else {"folders": []}
        )
    )
    respx.get(f"{SAPI}/media").mock(
        side_effect=lambda req: _ok(
            {
                "media": [
                    {
                        "id": "1",
                        "name": "a.txt",
                        "mediatype": "file",
                        "size": 10,
                        "url": "/sapi/download/file?k=SECRET_URL",
                    },
                    {"id": "2", "name": "conflict.txt", "mediatype": "file", "size": 20},
                ]
            }
            if req.url.params.get("folderid") == "1"
            else {"media": [{"id": "99", "name": "conflict.txt", "mediatype": "file", "size": 99}]}
        )
    )
    respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"file": {"id": "55"}}))
    respx.post(UPLOAD).mock(
        return_value=_ok({"success": True, "id": "66", "etag": "e66", "status": "U"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"statuses": [{"id": "66", "status": "U"}]}))
    respx.get(f"{SAPI}/media/space").mock(
        return_value=_ok({"space": {"used": 100, "free": 900, "total": 1000}})
    )
    respx.get(f"{SAPI}/media/set").mock(return_value=_ok({"links": []}))
    respx.post(f"{SAPI}/link").mock(return_value=_ok({"links": []}))
    respx.post(f"{SAPI}/media/trash").mock(
        return_value=_ok(
            {"entries": [{"id": "700", "type": "media", "mediatype": "file", "name": "old.txt"}]}
        )
    )

    web = LocalWebApp(_make_svc, profile="default")
    hdrs = {"X-O2Cloud-Token": web.session_token}

    # 1. Connect account (bad token rejected cleanly; good token verified & saved!).
    r_bad = web.handle(
        "POST",
        "/api/v1/session/import",
        hdrs,
        json.dumps({"mode": "token", "value": "badtoken", "verify": True}).encode(),
    )
    assert r_bad.status == 401

    r_conn = web.handle(
        "POST",
        "/api/v1/session/import",
        hdrs,
        json.dumps({"mode": "token", "value": TOKEN, "verify": True}).encode(),
    )
    assert r_conn.status == 200
    assert r_conn.json()["data"]["account"]["username"] == "maria@o2.es"

    # 2. Browse paginated items (and confirm signed URLs are stripped!).
    r_p1 = web.handle("GET", "/api/v1/items?remote=/&limit=1", hdrs)
    assert r_p1.status == 200
    p1 = r_p1.json()["data"]
    assert p1["count"] == 1 and p1["next_cursor"] is not None
    assert "SECRET_URL" not in r_p1.body.decode("utf-8")

    # Upload via browser API endpoint.
    r_up = web.handle(
        "POST",
        "/api/v1/items/upload",
        hdrs,
        json.dumps(
            {
                "remote": "/",
                "name": "web.txt",
                "content_base64": base64.b64encode(b"hi web").decode(),
            }
        ).encode(),
    )
    assert r_up.status == 200 and r_up.json()["data"][0]["status"] == "ok"

    # 3. Launch copy job: a.txt succeeds, conflict.txt hits conflict!
    r_cp = web.handle(
        "POST",
        "/api/v1/items/copy",
        hdrs,
        json.dumps({"sources": ["/a.txt", "/conflict.txt"], "destination": "/Copias"}).encode(),
    )
    assert r_cp.status == 200
    job = r_cp.json()["data"]
    job_id = job["job_id"]
    assert job["state"] == "conflict"
    assert job["progress"]["done"] == 1 and job["progress"]["conflicts"] == 1

    # 4. Inspect job & events, then resolve conflict via API!
    assert web.handle("GET", f"/api/v1/jobs/{job_id}/events", hdrs).status == 200
    r_res = web.handle(
        "POST",
        f"/api/v1/jobs/{job_id}/conflicts/copy%3A%2Fconflict.txt",
        hdrs,
        json.dumps({"choice": "keep_both"}).encode(),
    )
    assert r_res.status == 200
    assert r_res.json()["data"]["state"] in ("queued", "active")

    # 5. Simulate session expiry leaving job in needs_session -> reconnect -> retry!
    JobStore("default").mark_needs_session(
        job_id, item_key="copy:/conflict.txt", detail="401 expired"
    )
    assert (
        web.handle("GET", f"/api/v1/jobs/{job_id}", hdrs).json()["data"]["state"] == "needs_session"
    )
    r_reconn = web.handle(
        "POST",
        "/api/v1/session/import",
        hdrs,
        json.dumps({"mode": "token", "value": TOKEN, "verify": True}).encode(),
    )
    assert r_reconn.status == 200
    r_retry = web.handle("POST", f"/api/v1/jobs/{job_id}/retry", hdrs)
    assert r_retry.status == 200
    assert r_retry.json()["data"]["retryable_count"] == 1  # only conflict.txt, NOT a.txt!

    # 6. Storage, shares, trash, and offline doctor endpoints.
    assert web.handle("POST", "/api/v1/index/refresh", hdrs, b'{"remote":"/"}').status == 200
    assert web.handle("GET", "/api/v1/storage", hdrs).status == 200
    assert web.handle("GET", "/api/v1/shares", hdrs).status == 200
    assert web.handle("GET", "/api/v1/trash", hdrs).status == 200
    assert web.handle("GET", "/api/v1/doctor?online=0", hdrs).status == 200

    # 7. Latency check: 20 cached local API requests well under 100 ms p95!
    latencies_ms: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        resp = web.handle("GET", "/api/v1/items?remote=/&cache=1&limit=50", hdrs)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert resp.status == 200
    p95 = sorted(latencies_ms)[int(len(latencies_ms) * 0.95) - 1]
    assert p95 < 100.0, f"local API p95={p95:.1f}ms exceeded 100ms"


def test_p2_03_user_daemon_single_instance_unix_ipc_and_autostart(tmp_path: Path) -> None:
    d1 = UserDaemon(profile="default")
    sock_path = d1.start(bind_ipc=True, socket_override=tmp_path / "daemon.sock")
    try:
        # 1. Duplicate daemon on the same profile is blocked by OS single-instance lock!
        d2 = UserDaemon(profile="default")
        with pytest.raises(ConflictError, match="already running"):
            d2.start(bind_ipc=False)

        # 2. Versioned user-only IPC over real Unix socket (socketpair fallback in sandbox).
        if sys.platform != "win32" and sock_path is not None:
            import socket as _sock
            import threading as _threading

            mode = stat.S_IMODE(os.stat(sock_path).st_mode)
            assert (mode & 0o077) == 0, f"socket permissions too open: {oct(mode)}"

            def _ipc_call(token: str, method: str) -> dict:
                try:
                    return send_daemon_ipc(sock_path, token=token, method=method)
                except PermissionError:
                    s_srv, s_cli = _sock.socketpair()
                    t = _threading.Thread(
                        target=d1._handle_ipc_connection, args=(s_srv,), daemon=True
                    )
                    t.start()
                    try:
                        req = {
                            "protocol_version": IPC_PROTOCOL_VERSION,
                            "token": token,
                            "method": method,
                            "params": {},
                        }
                        s_cli.sendall((json.dumps(req) + "\n").encode("utf-8"))
                        buf = b""
                        while not buf.endswith(b"\n"):
                            chunk = s_cli.recv(4096)
                            if not chunk:
                                break
                            buf += chunk
                        return json.loads(buf.decode("utf-8"))
                    finally:
                        s_cli.close()
                        t.join(timeout=2)

            pong = _ipc_call(d1.ipc_token, "ping")
            assert pong["ok"] is True and pong["data"]["pong"] is True

            bad_tok = _ipc_call("wrong", "status")
            assert bad_tok["ok"] is False and bad_tok["error"]["code"] == "auth"

            paused = _ipc_call(d1.ipc_token, "pause")
            assert paused["ok"] is True and paused["data"]["paused"] is True

            resumed = _ipc_call(d1.ipc_token, "resume")
            assert resumed["ok"] is True and resumed["data"]["paused"] is False

        # Wrong protocol version rejected cleanly.
        bad_ver = d1.handle_ipc_request(
            {"protocol_version": 999, "token": d1.ipc_token, "method": "ping"}
        )
        assert bad_ver["ok"] is False
        assert IPC_PROTOCOL_VERSION == 1
    finally:
        d1.stop()

    # 3. Opt-in autostart descriptors across macOS, Linux, and Windows + clean removal!
    for plat, expected_ext in (("darwin", ".plist"), ("linux", ".service"), ("win32", ".vbs")):
        desc = generate_autostart_descriptor("work", platform_name=plat)
        assert desc["filename"].endswith(expected_ext)
        assert "daemon" in desc["content"] and "work" in desc["content"]

    en = set_autostart_enabled("work", enabled=True, platform_name="darwin", target_dir=tmp_path)
    assert en["enabled"] is True and Path(en["path"]).is_file()
    dis = set_autostart_enabled("work", enabled=False, platform_name="darwin", target_dir=tmp_path)
    assert dis["enabled"] is False and dis["removed"] is True and not Path(en["path"]).exists()

    # CLI daemon start --once & daemon autostart --enable/--disable.
    r_once = runner.invoke(app, ["daemon", "start", "--once", "--json"])
    assert r_once.exit_code == 0, r_once.stdout
    r_auto_en = runner.invoke(
        app, ["daemon", "autostart", "--enable", "--dir", str(tmp_path), "--json"]
    )
    assert r_auto_en.exit_code == 0
    r_auto_dis = runner.invoke(
        app, ["daemon", "autostart", "--disable", "--dir", str(tmp_path), "--json"]
    )
    assert r_auto_dis.exit_code == 0


@respx.mock
def test_p2_03_desktop_and_tray_full_journey_reauth_conflict_trash_and_folder_open(
    tmp_path: Path,
) -> None:
    """Desktop flow: connect -> pair -> preview -> sync -> pause -> 401 -> recover -> trash."""
    local = tmp_path / "MyBackup"
    local.mkdir()
    (local / "notes.txt").write_bytes(b"backup content")

    auth_valid = [True]
    respx.get(f"{SAPI}/profile").mock(
        side_effect=lambda _req: (
            _ok({"userid": "u1", "username": "ana@o2.es"})
            if auth_valid[0]
            else httpx.Response(401, json={"error": {"code": "AUTH_01", "message": "expired"}})
        )
    )
    respx.get(f"{SAPI}/media/folder/root").mock(
        side_effect=lambda _req: (
            _ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
            if auth_valid[0]
            else httpx.Response(401, json={"error": {"code": "AUTH_01", "message": "expired"}})
        )
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post(UPLOAD).mock(
        return_value=_ok({"success": True, "id": "d1", "etag": "ed1", "status": "U"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"statuses": [{"id": "d1", "status": "U"}]}))
    respx.post(f"{SAPI}/media/trash").mock(
        return_value=_ok(
            {
                "entries": [
                    {
                        "id": "901",
                        "type": "media",
                        "mediatype": "file",
                        "name": "deleted.txt",
                        "path": "/deleted.txt",
                    }
                ]
            }
        )
    )

    launched_cmds: list[list[str]] = []
    ctrl = DesktopController(
        profile="default",
        service_factory=_make_svc,
        folder_launcher=lambda cmd: launched_cmds.append(cmd) or 0,
    )

    # 1. Connect account & configure sync pair & preview dry-run.
    conn = ctrl.connect_account(mode="token", secret_value=TOKEN, verify=True)
    assert conn["connected"] is True and "ana@o2.es" in conn["account_label"]

    ctrl.configure_sync_pair(local, "/", direction="up")
    preview = ctrl.preview_sync()
    assert preview["dry_run"] is True and preview["account_label"] == ctrl.account_label
    assert any(a["path"] == "notes.txt" and a["op"] == "upload" for a in preview["actions"])

    # 2. Run backup sync -> tray shows synced!
    res = ctrl.run_sync()
    assert res["job_id"].startswith("job-")
    tray_ok = ctrl.tray_model()
    assert tray_ok.status_icon == "✓" and "Up to date" in tray_ok.status_text

    # 3. Pause & resume keep tray menu synchronized.
    tray_paused = ctrl.pause()
    assert tray_paused.paused is True and tray_paused.primary_action_id == "resume"
    assert ctrl.daemon.run_sync_cycle()["reason"] == "daemon_paused"
    tray_resumed = ctrl.resume()
    assert tray_resumed.paused is False and tray_resumed.primary_action_id == "sync_now"

    # 4. Simulate 401 session expiry -> emits notification + tray flips to reconnect -> recover!
    auth_valid[0] = False
    exp_res = ctrl.run_sync()
    assert exp_res["state"] == "needs_session"
    exp_job_id = exp_res["job_id"]
    assert ctrl.notifications[-1].action_id == "reconnect"
    assert ctrl.notifications[-1].job_id == exp_job_id
    tray_exp = ctrl.tray_model()
    assert tray_exp.needs_session is True and tray_exp.primary_action_id == "reconnect"

    # User clicks notification to reauthenticate & resume!
    auth_valid[0] = True
    rec = ctrl.reauthenticate_and_resume(exp_job_id, mode="token", secret_value=TOKEN, verify=True)
    assert rec["reconnected"] is True and rec["job_id"] == exp_job_id

    # 5. Conflict resolution from desktop controller.
    cjob = JobStore("default").create(
        kind="sync",
        items=[JobItem(item_key="conflict:a.txt", action="conflict", status="conflict")],
        state="conflict",
    )
    assert ctrl.tray_model().conflict_count >= 1
    resolved = ctrl.resolve_conflict(cjob.job_id, "conflict:a.txt", "keep_both")
    assert resolved["state"] == "queued"

    # 6. Restore from trash + open local folder in OS file manager.
    restored = ctrl.restore_from_trash(["901"], item_type="file")
    assert restored[0]["status"] == "ok"
    opened = ctrl.open_local_folder()
    assert opened["launched"] is True and len(launched_cmds) == 1
    assert open_folder_command(local, platform_name="darwin")[0] == "open"
    assert open_folder_command(local, platform_name="win32")[0] == "explorer"
    assert open_folder_command(local, platform_name="linux")[0] == "xdg-open"

    # 7. CLI `o2cloud desktop --status --json` returns the tray model.
    r_desk = runner.invoke(app, ["desktop", "--status", "--json"])
    assert r_desk.exit_code == 0, r_desk.stdout
    assert "primary_action_id" in json.loads(r_desk.stdout)["data"]
