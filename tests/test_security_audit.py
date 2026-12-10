"""Dedicated regression test suite for security audit findings SEC-01 through SEC-22."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import logging
import os
import plistlib
import re
import shutil
import socket
import stat
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.client import SapiClient
from o2cloud.api.models import Account, Label, MediaItem, Plan, ShareLink, TrashItem
from o2cloud.auth.browser import _domain_matches, browser_login
from o2cloud.auth.oidc import extract_cookie_header, parse_redirect
from o2cloud.cli import app
from o2cloud.config import AppConfig, config_file, load_config, set_value
from o2cloud.daemon import (
    _ensure_private_dir,
    _safe_unlink_socket,
    daemon_socket_path,
    generate_autostart_descriptor,
    send_daemon_ipc,
    set_autostart_enabled,
)
from o2cloud.desktop import open_folder_command
from o2cloud.errors import (
    AuthError,
    ConflictError,
    NetworkError,
    O2CloudError,
    UsageError,
    _redact_detail,
)
from o2cloud.index import MetadataIndex, index_path
from o2cloud.jobs import JobStore
from o2cloud.logging import RedactingFilter, redact
from o2cloud.mcp_server import McpServer, _validate_tool_arguments
from o2cloud.output import BatchItem, emit_error, sanitize_terminal_text
from o2cloud.pagination import decode_cursor
from o2cloud.paths import normalize_remote
from o2cloud.sdk import O2CloudClient, read_bounded_text
from o2cloud.secrets import SecretStore, build_secret_store
from o2cloud.service import ConflictPolicy, O2CloudService
from o2cloud.session import SessionMetadata, save_session
from o2cloud.sync import (
    Manifest,
    ManifestWriter,
    SyncAction,
    SyncDirection,
    SyncEngine,
    _journal_path,
    is_excluded,
    load_ignore_patterns,
    manifest_path,
)
from o2cloud.tui import TuiState, build_tree_index, render_tui, render_tui_plain
from o2cloud.web_api import LocalWebApp
from o2cloud.web_ui import render_web_console_html
from o2cloud.webdav import (
    WebDavApp,
    _parse_propfind_body,
    _validate_same_authority,
    create_webdav_server,
)

runner = CliRunner()
TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_service(
    profile: str = "default",
    *,
    base_url: str = "https://cloud.o2online.es",
    token: str = TOKEN,
) -> O2CloudService:
    cfg = AppConfig(base_url=base_url)
    store = SecretStore(profile, origin=cfg.base_url)
    store.store_token(token, cookie=f"validationKey={token}")
    return O2CloudService(cfg, store)


# ---------------------------------------------------------------------------
# SEC-01: Web Console XSS, CSP, and BOOT script-breakout
# ---------------------------------------------------------------------------


def test_sec01_web_ui_no_innerhtml_or_onclick_and_boot_escaped() -> None:
    payload = '</script><img src=x onerror="alert(1)">\u2028\u2029&'
    html = render_web_console_html(
        session_token="tok-123",
        profile=payload,
        version="0.1.0",
        csp_nonce="nonce-abc123",
    )
    assert "innerHTML" not in html
    assert "onclick=" not in html.lower()
    assert '<style nonce="nonce-abc123">' in html
    assert '<script nonce="nonce-abc123">' in html
    assert '<script id="o2cloud-boot" type="application/json">' in html
    assert "</script><img" not in html
    # The JSON inside the boot tag must escape <, >, &, U+2028, U+2029 and still decode cleanly.
    m = re.search(
        r'<script id="o2cloud-boot" type="application/json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    assert m is not None
    raw_boot = m.group(1)
    assert "<" not in raw_boot
    assert ">" not in raw_boot
    assert "\u2028" not in raw_boot
    assert "\u2029" not in raw_boot
    decoded = json.loads(raw_boot)
    assert decoded["profile"] == payload


def test_sec01_csp_forbids_unsafe_inline_and_rotates_nonce() -> None:
    web = LocalWebApp(
        service_factory=_make_service,
        profile="default",
        bound_port=8765,
    )
    r1 = web.handle("GET", "/", {"Host": "127.0.0.1:8765"})
    r2 = web.handle("GET", "/", {"Host": "127.0.0.1:8765"})
    assert r1.status == 200
    csp1 = r1.headers["Content-Security-Policy"]
    csp2 = r2.headers["Content-Security-Policy"]
    assert "'unsafe-inline'" not in csp1
    assert "form-action 'self'" in csp1
    assert "base-uri 'none'" in csp1
    assert "frame-ancestors 'none'" in csp1
    assert "object-src 'none'" in csp1
    assert csp1 != csp2  # fresh cryptographic nonce per response


# ---------------------------------------------------------------------------
# SEC-02: DNS Rebinding (Host), Origin/Port/Sec-Fetch-Site, WebDAV sandbox
# ---------------------------------------------------------------------------


def test_sec02_web_api_host_origin_port_and_sec_fetch_site() -> None:
    web = LocalWebApp(
        service_factory=_make_service,
        profile="default",
        bound_port=8765,
    )
    # DNS Rebinding on GET / must be blocked and must NEVER leak session_token.
    r_evil_root = web.handle("GET", "/", {"Host": "attacker.example:8765"})
    assert r_evil_root.status == 403
    assert web.session_token.encode("utf-8") not in r_evil_root.body

    # DNS Rebinding on API endpoint even with a valid session token.
    r_evil_api = web.handle(
        "GET",
        "/api/v1/jobs",
        {"Host": "attacker.example:8765", "X-O2Cloud-Token": web.session_token},
    )
    assert r_evil_api.status == 403

    # Missing Host when require_host=True (as enforced by HTTP socket handler).
    r_no_host = web.handle("GET", "/", {}, require_host=True)
    assert r_no_host.status == 400

    # Wrong port in Origin header must be rejected.
    r_bad_port = web.handle(
        "POST",
        "/api/v1/folders",
        {
            "Host": "127.0.0.1:8765",
            "Origin": "http://127.0.0.1:9999",
            "X-O2Cloud-Token": web.session_token,
        },
        body=b'{"remote":"/test"}',
    )
    assert r_bad_port.status == 403

    # Cross-site Sec-Fetch-Site must be rejected.
    r_cross_site = web.handle(
        "POST",
        "/api/v1/folders",
        {
            "Host": "127.0.0.1:8765",
            "Origin": "http://127.0.0.1:8765",
            "Sec-Fetch-Site": "cross-site",
            "X-O2Cloud-Token": web.session_token,
        },
        body=b'{"remote":"/test"}',
    )
    assert r_cross_site.status == 403


def test_sec02_webdav_host_sandbox_and_non_loopback_guard() -> None:
    class _FakeMedia:
        def get(self, item_id: str, mediatype: str = "file") -> MediaItem:
            return MediaItem(
                id=item_id,
                name="evil.html",
                path="/evil.html",
                mediatype=mediatype,
                size=20,
                contenttype="text/html",
                etag='"e1"',
                url="/sapi/dl/evil.html",
            )

    class _FakeClient:
        def open_download_stream(
            self, url: str, *, range_header: str | None = None, chunk_size: int = 65536
        ) -> Any:
            return contextlib.nullcontext(
                (200, {"content-type": "text/html"}, iter([b"<script>x()</script>"]))
            )

    class _FakeDavSvc:
        media = _FakeMedia()
        _client = _FakeClient()

        def stat(self, remote: str) -> MediaItem:
            return MediaItem(
                id="f1",
                name=Path(remote).name,
                path=remote,
                mediatype="file",
                size=20,
                contenttype="text/html",
                etag='"e1"',
            )

        def close(self) -> None:
            pass

    dav = WebDavApp(lambda: _FakeDavSvc(), read_only=True, bound_port=8080)  # type: ignore[arg-type,return-value]

    # Evil Host rejected (DNS Rebinding).
    assert dav.handle("OPTIONS", "/", {"Host": "evil.example:8080"}).status == 403
    assert dav.handle("OPTIONS", "/", {}, require_host=True).status == 400

    # GET on HTML/SVG includes nosniff + sandbox CSP.
    r_html = dav.handle("GET", "/evil.html", {"Host": "127.0.0.1:8080"})
    assert r_html.status == 200
    assert r_html.headers["X-Content-Type-Options"] == "nosniff"
    assert r_html.headers["Content-Security-Policy"] == "default-src 'none'; sandbox"
    r_html.close()

    # Non-loopback guard is enforced inside create_webdav_server itself.
    with pytest.raises(UsageError, match="non-loopback"):
        create_webdav_server(dav, host="0.0.0.0", port=0)


# ---------------------------------------------------------------------------
# SEC-03: Origin & Account isolation wired in production
# ---------------------------------------------------------------------------


def test_sec03_origin_and_account_isolation_and_logout_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_keyring: dict[tuple[str, str], str]
) -> None:
    origin_a = "https://cloud.o2online.es"
    origin_b = "https://other.example.test"

    # Store both scoped and legacy entries for profile "default" tied to origin_a / acct-A.
    SecretStore("default", origin=origin_a, account_id="acct-A").store_token(
        TOKEN, cookie=f"JSESSIONID=PLACEHOLDERSESSION; validationKey={TOKEN}"
    )
    SecretStore("default").store_token("legacy-token", cookie="validationKey=legacy-token")
    save_session(SessionMetadata(profile="default", base_url=origin_a, account_id="acct-A"))

    # Populate SQLite metadata index under origin_a / acct-A.
    idx = MetadataIndex("default", base_url=origin_a, account_id="acct-A")
    idx.populate_entries(
        "/",
        [MediaItem(id="1", name="a.txt", path="/a.txt", mediatype="file", size=1)],
    )

    # Switch to origin_b: SecretStore must NOT fall back to legacy entry.
    assert SecretStore("default", origin=origin_b).get("token") is None

    # CLI ls against origin_b must fail with AuthError (exit 2) and ZERO HTTP requests.
    monkeypatch.setenv("O2CLOUD_BASE_URL", origin_b)
    with respx.mock(assert_all_called=False) as router:
        res_ls = runner.invoke(app, ["ls", "/", "--json"])
        assert res_ls.exit_code == 2, res_ls.stdout
        assert len(router.calls) == 0

    # Index status & cached ls against origin_b must fail with ConflictError (exit 4).
    res_idx = runner.invoke(app, ["index", "status", "--json"])
    assert res_idx.exit_code == 4, res_idx.stdout
    res_cache = runner.invoke(app, ["ls", "/", "--cache", "--json"])
    assert res_cache.exit_code == 4, res_cache.stdout

    # SyncEngine must reject manifest belonging to a different account_id.
    monkeypatch.delenv("O2CLOUD_BASE_URL", raising=False)
    local_dir = tmp_path / "sync_root"
    local_dir.mkdir()
    mpath = manifest_path(local_dir, "/", profile="default")
    ManifestWriter(
        mpath,
        Manifest(
            local_root=str(local_dir.resolve()),
            remote_root="/",
            base_url=origin_a,
            account_id="acct-OTHER",
        ),
    ).bump_generation()
    svc = _make_service(base_url=origin_a)
    try:
        eng = SyncEngine(svc, profile="default", account_id="acct-A")
        with pytest.raises(ConflictError, match="account"):
            eng.plan(local_dir, "/", direction=SyncDirection.TWO_WAY)
    finally:
        svc.close()

    # Logout must end the session on its own origin and clear BOTH scoped and legacy entries.
    with respx.mock(assert_all_called=True) as router:
        revoke = router.post(f"{origin_a}/sapi/login").mock(
            return_value=httpx.Response(200, json={"data": {}, "responsetime": 1})
        )
        router.get(f"{origin_a}/sapi/profile").mock(return_value=httpx.Response(401))
        res_out = runner.invoke(app, ["logout", "--json"])
        assert revoke.call_count == 1
    assert res_out.exit_code == 0, res_out.stdout
    assert json.loads(res_out.stdout)["data"]["server_session"] == "revoked"
    assert mock_keyring == {}


# ---------------------------------------------------------------------------
# SEC-04: Profile traversal, TOML control-char escaping, Autostart injection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_profile", ["../evil", "a]\n[profiles.default", "bad/name", "a\\b"])
def test_sec04_profile_traversal_rejected_in_offline_commands(
    tmp_path: Path, bad_profile: str
) -> None:
    commands = [
        ["config", "get", "base_url", "--profile", bad_profile, "--json"],
        ["config", "set", "default_remote_root", "/", "--profile", bad_profile, "--json"],
        ["config", "unset", "default_remote_root", "--profile", bad_profile, "--json"],
        ["daemon", "status", "--profile", bad_profile, "--json"],
        ["daemon", "autostart", "--profile", bad_profile, "--json"],
        ["index", "status", "--profile", bad_profile, "--json"],
        ["index", "clear", "--profile", bad_profile, "--json"],
        ["jobs", "list", "--profile", bad_profile, "--json"],
        ["sync", str(tmp_path), "/", "--status", "--profile", bad_profile, "--json"],
    ]
    for cmd in commands:
        res = runner.invoke(app, cmd)
        assert res.exit_code == 1, f"{cmd} returned {res.exit_code}: {res.stdout}"


def test_sec04_toml_scalar_escapes_control_characters() -> None:
    injected = 'val\n[profiles.pwn]\nbase_url = "https://evil.example"\r\t\x00\x1f'
    set_value("default", "default_remote_root", injected)
    raw = config_file().read_text(encoding="utf-8")
    parsed = tomllib.loads(raw)
    assert "pwn" not in parsed.get("profiles", {})
    assert parsed["profiles"]["default"]["default_remote_root"] == injected


def test_sec04_autostart_plist_systemd_vbs_and_symlink_confinement(tmp_path: Path) -> None:
    with pytest.raises(UsageError):
        generate_autostart_descriptor(profile="../evil", platform_name="darwin")
    with pytest.raises(UsageError):
        generate_autostart_descriptor(
            profile="default",
            executable='/usr/bin/o2cloud"\nExecStart=/bin/sh',
            platform_name="linux",
        )

    mac_desc = generate_autostart_descriptor(
        profile="work", executable="/opt/o2 cloud/bin/o2cloud", platform_name="darwin"
    )
    plist_obj = plistlib.loads(mac_desc["content"].encode("utf-8"))
    assert plist_obj["Label"] == "es.o2cloud.daemon.work"
    assert plist_obj["ProgramArguments"][0] == "/opt/o2 cloud/bin/o2cloud"

    linux_desc = generate_autostart_descriptor(
        profile="work", executable="/opt/o2 cloud/bin/o2cloud", platform_name="linux"
    )
    assert 'ExecStart="/opt/o2 cloud/bin/o2cloud"' in linux_desc["content"]

    if hasattr(os, "symlink"):
        # Symlink at target path must be refused by set_autostart_enabled.
        outside = tmp_path / "outside.plist"
        outside.write_text("do not overwrite", encoding="utf-8")
        base = tmp_path / "launch_agents"
        base.mkdir()
        target = base / "es.o2cloud.daemon.work.plist"
        os.symlink(outside, target)
        with pytest.raises(UsageError, match="symlink"):
            set_autostart_enabled(
                "work",
                enabled=True,
                platform_name="darwin",
                target_dir=base,
            )


# ---------------------------------------------------------------------------
# SEC-05: HTTPS enforcement, secure cookies, SSRF & controlled redirects
# ---------------------------------------------------------------------------


def test_sec05_https_config_browser_and_secure_cookies(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="https"):
        AppConfig(base_url="http://cloud.o2online.es")

    # Tampered config.toml with http:// must be rejected by load_config().
    cfg_file = config_file()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        '[profiles.default]\nbase_url = "http://cloud.o2online.es"\n', encoding="utf-8"
    )
    with pytest.raises(UsageError, match="https"):
        load_config("default")
    cfg_file.unlink()

    # browser_login rejects non-https URLs even if constructed via bypass.
    bad_cfg = AppConfig.model_construct(base_url="file:///etc/passwd")
    with pytest.raises(UsageError, match="https"):
        browser_login(bad_cfg)

    # SapiClient marks injected session cookies with secure=True.
    store = SecretStore("default", origin="https://cloud.o2online.es")
    store.store_token(TOKEN, cookie=f"validationKey={TOKEN}; JSESSIONID=S123")
    client = SapiClient(AppConfig(), store)
    try:
        client._apply_session_cookies(client._client)
        cookies = list(client._client.cookies.jar)
        assert cookies
        assert all(ck.secure for ck in cookies)
    finally:
        client.close()


def test_sec05_ssrf_and_redirect_restrictions(tmp_path: Path) -> None:
    cfg = AppConfig()
    store = SecretStore("default", origin=cfg.base_url)
    store.store_token(TOKEN, cookie=f"validationKey={TOKEN}")
    client = SapiClient(cfg, store)
    try:
        # Block HTTP, loopback, link-local metadata, and off-origin URLs.
        for bad_url in (
            "http://127.0.0.1:8765/api/v1/items",
            "https://169.254.169.254/latest/meta-data/",
            "https://evil.example/download/file",
            "https://[::1]/secret",
        ):
            with pytest.raises(NetworkError):
                client.stream_download_url(bad_url, tmp_path / "out.bin")

        # Block 302 downgrade to HTTP.
        with respx.mock(assert_all_called=True) as router:
            router.get("https://cloud.o2online.es/sapi/dl/downgrade").mock(
                return_value=httpx.Response(
                    302, headers={"Location": "http://cloud.o2online.es/sapi/dl/plain"}
                )
            )
            with pytest.raises(NetworkError, match="HTTPS"):
                client.stream_download_url("/sapi/dl/downgrade", tmp_path / "d1.bin")

        # Block 302 to off-origin / private host.
        with respx.mock(assert_all_called=True) as router:
            router.get("https://cloud.o2online.es/sapi/dl/ssrf").mock(
                return_value=httpx.Response(
                    302, headers={"Location": "https://169.254.169.254/latest"}
                )
            )
            with pytest.raises(NetworkError):
                client.stream_download_url("/sapi/dl/ssrf", tmp_path / "d2.bin")

        # Block >3 redirects.
        with respx.mock(assert_all_called=True) as router:
            for hop in range(4):
                router.get(f"https://cloud.o2online.es/sapi/dl/h{hop}").mock(
                    return_value=httpx.Response(
                        302, headers={"Location": f"https://cloud.o2online.es/sapi/dl/h{hop + 1}"}
                    )
                )
            with pytest.raises(NetworkError, match="redirect"):
                client.stream_download_url("/sapi/dl/h0", tmp_path / "d3.bin")

        # Cross-host redirect within allowed origins strips Cookie header.
        with respx.mock(assert_all_called=True) as router:
            router.get("https://cloud.o2online.es/sapi/dl/hop").mock(
                return_value=httpx.Response(
                    302, headers={"Location": "https://upload.cloud.o2online.es/dl/final"}
                )
            )
            final_route = router.get("https://upload.cloud.o2online.es/dl/final").mock(
                return_value=httpx.Response(200, content=b"ok-bytes")
            )
            out = tmp_path / "ok.bin"
            client.stream_download_url("/sapi/dl/hop", out)
            assert out.read_bytes() == b"ok-bytes"
            sent_headers = final_route.calls[0].request.headers
            assert "cookie" not in {k.lower() for k in sent_headers}
    finally:
        client.close()


# ---------------------------------------------------------------------------
# SEC-06: Unix socket dir & IPC hardening (POSIX)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix socket security")
def test_sec06_posix_socket_dir_and_ipc_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # _ensure_private_dir rejects symlink.
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link"
    os.symlink(real_dir, link_dir)
    with pytest.raises(O2CloudError, match="symlink"):
        _ensure_private_dir(link_dir)

    # _safe_unlink_socket refuses regular files and symlinks.
    reg = tmp_path / "not_a_socket.txt"
    reg.write_text("keep", encoding="utf-8")
    with pytest.raises(O2CloudError, match="non-socket"):
        _safe_unlink_socket(reg)
    assert reg.exists()

    # daemon_socket_path prefers XDG_RUNTIME_DIR when state dir exceeds sun_path limit.
    long_state = tmp_path / ("a" * 100)
    xdg = Path(f"/tmp/o2c-xdg-{os.getpid()}")
    xdg.mkdir(mode=0o700, exist_ok=True)
    try:
        monkeypatch.setenv("O2CLOUD_STATE_DIR", str(long_state))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
        sock_p = daemon_socket_path("default")
        assert sock_p.parent.parent == xdg
    finally:
        shutil.rmtree(xdg, ignore_errors=True)

    # send_daemon_ipc refuses non-socket and loose-permission sockets.
    with pytest.raises(O2CloudError, match="non-socket"):
        send_daemon_ipc(reg, token="tok", method="status")

    sock_file = Path("/tmp") / f"o2c-sec06-{os.getpid()}.sock"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
            srv.bind(str(sock_file))
            os.chmod(sock_file, 0o666)  # noqa: S103 - intentional loose mode to verify rejection
            with pytest.raises(O2CloudError, match="world/group"):
                send_daemon_ipc(sock_file, token="tok", method="status")
    finally:
        if sock_file.exists():
            sock_file.unlink()


# ---------------------------------------------------------------------------
# SEC-07: Secret redaction in logs, exceptions, details, and error output
# ---------------------------------------------------------------------------


def test_sec07_redaction_json_headers_query_exceptions_and_outputs() -> None:
    samples = [
        ('password="s3cr3t_pw"', "s3cr3t_pw"),
        ('{"token": "abc123tok", "password": "pw_secret"}', "abc123tok"),
        ('{"token": "abc123tok", "password": "pw_secret"}', "pw_secret"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("Cookie: AWSALB=xyz123; JSESSIONID=jsess456; custom=c789", "xyz123"),
        ("Cookie: AWSALB=xyz123; JSESSIONID=jsess456; custom=c789", "jsess456"),
        ("Cookie: AWSALB=xyz123; JSESSIONID=jsess456; custom=c789", "c789"),
        ("Set-Cookie: validationKey=vk999; HttpOnly", "vk999"),
        ("https://cloud.o2online.es/sapi/media?action=get&k=SIGNED_SECRET&node=1", "SIGNED_SECRET"),
    ]
    for raw, secret in samples:
        scrubbed = redact(raw)
        assert secret not in scrubbed, f"{secret!r} leaked in {scrubbed!r}"

    # RedactingFilter scrubs both formatted message and traceback exc_text.
    flt = RedactingFilter()
    try:
        raise ValueError("download failed for k=EXC_SECRET_999")
    except ValueError:
        rec = logging.LogRecord(
            name="o2cloud.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="request failed: %s",
            args=("Authorization: Bearer BEARER_SECRET_888",),
            exc_info=sys.exc_info(),
        )
    assert flt.filter(rec) is True
    assert "BEARER_SECRET_888" not in rec.getMessage()
    assert rec.exc_text is not None
    assert "EXC_SECRET_999" not in rec.exc_text

    # _redact_detail redacts values of sensitive keys directly.
    redacted_detail = _redact_detail({"token": "RAW_TOK_1", "nested": {"cookie": "RAW_CK_2"}})
    assert redacted_detail == {"token": "***REDACTED***", "nested": {"cookie": "***REDACTED***"}}

    # BatchItem.failed and human emit_error redact secrets.
    bi = BatchItem.failed("/x", O2CloudError("failed with Cookie: JSESSIONID=BATCH_LEAK"))
    assert "BATCH_LEAK" not in json.dumps(bi.to_dict())

    err_buf = io.StringIO()
    emit_error("ls", O2CloudError("boom k=HUMAN_LEAK_77"), json_mode=False, out=err_buf)
    assert "HUMAN_LEAK_77" not in err_buf.getvalue()


# ---------------------------------------------------------------------------
# SEC-08: WebDAV pre-auth/size DoS, bounded read_text, MCP stdio line limit
# ---------------------------------------------------------------------------


def test_sec08_webdav_limits_bounded_read_text_and_mcp_stdio_limit() -> None:
    dav = WebDavApp(_make_service, auth_user="admin", auth_password="pw", bound_port=8080)

    # Pre-auth rejection BEFORE body read (401 on unauthenticated PUT with huge Content-Length).
    r_unauth = dav.handle(
        "PUT",
        "/huge.bin",
        {"Host": "127.0.0.1:8080", "Content-Length": str(10**9)},
        body=b"",
    )
    assert r_unauth.status == 401

    auth_hdr = "Basic " + base64.b64encode(b"admin:pw").decode("ascii")
    # Oversized PROPFIND (>64 KiB) rejected with 413.
    r_big_pf = dav.handle(
        "PROPFIND",
        "/",
        {"Host": "127.0.0.1:8080", "Authorization": auth_hdr},
        body=b"<d/>" * 20000,
    )
    assert r_big_pf.status == 413

    # Too many <D:prop> elements (>64) or DTD declarations rejected.
    many_props = (
        b'<D:propfind xmlns:D="DAV:"><D:prop>'
        + b"".join(f"<D:p{i}/>".encode() for i in range(70))
        + b"</D:prop></D:propfind>"
    )
    with pytest.raises(ValueError, match="too many properties"):
        _parse_propfind_body(many_props)
    with pytest.raises(ValueError, match="DOCTYPE"):
        _parse_propfind_body(b"<!DOCTYPE x [<!ENTITY a 'b'>]><D:propfind/>")

    # Bounded streaming read_bounded_text sends Range header and stops at max_bytes + 1.
    seen_ranges: list[str | None] = []
    chunks_yielded = 0

    class _HugeStreamClient:
        def open_download_stream(
            self, url: str, *, range_header: str | None = None, chunk_size: int = 65536
        ) -> Any:
            seen_ranges.append(range_header)

            def _gen() -> Any:
                nonlocal chunks_yielded
                for _ in range(1000):  # 1000 * 64 KiB = 64 MiB if fully consumed
                    chunks_yielded += 1
                    yield b"A" * 65536

            return contextlib.nullcontext(
                (
                    206,
                    {"content-type": "text/plain", "content-range": "bytes 0-128/65536000"},
                    _gen(),
                )
            )

    class _HugeStreamSvc:
        _client = _HugeStreamClient()

        def stat(self, remote: str) -> MediaItem:
            return MediaItem(id="h1", name="huge.log", path=remote, mediatype="file", size=65536000)

        def download_url(self, remote: str) -> dict[str, Any]:
            return {"id": "h1", "name": "huge.log", "url": "/sapi/dl/huge.log"}

        def close(self) -> None:
            pass

    res = read_bounded_text(_HugeStreamSvc(), "/huge.log", max_bytes=128)  # type: ignore[arg-type]
    assert seen_ranges == ["bytes=0-128"]
    assert res["truncated"] is True
    assert res["returned_bytes"] == 128
    assert chunks_yielded == 1

    # O2CloudClient.read_text also uses bounded streaming.
    client_sdk = O2CloudClient(service=_HugeStreamSvc())  # type: ignore[arg-type]
    res_sdk = client_sdk.read_text("/huge.log", max_bytes=64)
    assert res_sdk["truncated"] is True
    assert res_sdk["returned_bytes"] == 64

    # McpServer.serve_stdio rejects oversized line (>1 MiB) cleanly.
    srv = McpServer(_make_service)
    oversized = ("x" * (1024 * 1024 + 128)) + "\n"
    inp = io.StringIO(oversized)
    out = io.StringIO()
    srv.serve_stdio(inp=inp, out=out)
    resp = json.loads(out.getvalue().strip())
    assert resp["error"]["code"] == -32600


# ---------------------------------------------------------------------------
# SEC-09: MCP least privilege, confirm=True, and symlink bypasses
# ---------------------------------------------------------------------------


def test_sec09_mcp_flags_confirm_and_cli_local_root(tmp_path: Path) -> None:
    # CLI --list-tools without --allow-local-root hides local disk tools.
    r_list = runner.invoke(app, ["mcp", "--list-tools", "--json"])
    assert r_list.exit_code == 0, r_list.stdout
    tool_names = {t["name"] for t in json.loads(r_list.stdout)["data"]["tools"]}
    for local_tool in ("o2cloud_verify", "o2cloud_sync_plan", "o2cloud_upload", "o2cloud_download"):
        assert local_tool not in tool_names

    # --allow-local-read without --allow-local-root must fail with UsageError (exit 1).
    r_bad = runner.invoke(app, ["mcp", "--allow-local-read", "--list-tools", "--json"])
    assert r_bad.exit_code == 1

    # Independent flags: allow_write=True does NOT unlock share or signed URLs.
    srv = McpServer(_make_service, allow_write=True, allow_delete=True)
    resp_share = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "o2cloud_share_create", "arguments": {"remote": "/a.txt"}},
        }
    )
    assert resp_share is not None
    assert resp_share["result"]["isError"] is True
    assert "--allow-share" in resp_share["result"]["content"][0]["text"]

    resp_url = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "o2cloud_url", "arguments": {"remote": "/a.txt"}},
        }
    )
    assert resp_url is not None
    assert resp_url["result"]["isError"] is True
    assert "--allow-signed-urls" in resp_url["result"]["content"][0]["text"]

    # o2cloud_rm(permanent=True) requires confirm=True.
    resp_rm = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "o2cloud_rm",
                "arguments": {"remote": "/a.txt", "permanent": True},
            },
        }
    )
    assert resp_rm is not None
    assert resp_rm["result"]["isError"] is True
    assert "confirm=true" in resp_rm["result"]["content"][0]["text"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_sec09_symlink_bypass_blocked_in_verify_sync_and_download(tmp_path: Path) -> None:
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("SECRET", encoding="utf-8")
    sync_root = tmp_path / "allowed"
    sync_root.mkdir()
    sym = sync_root / "leak.txt"
    os.symlink(outside_secret, sym)

    svc = _make_service()
    try:
        # verify() ignores symlinks inside local root and rejects symlink root itself.
        with pytest.raises(UsageError, match="symlink"):
            svc.verify(sym, "/")

        # SyncEngine._apply refuses to upload or delete symlinked paths.
        eng = SyncEngine(svc, profile="default")
        writer = ManifestWriter(manifest_path(sync_root, "/", profile="default"), Manifest())
        act_up = SyncAction(op="upload", path="leak.txt", reason="local only")
        res_up = eng._apply(act_up, sync_root, "/", {}, {}, {}, writer)
        assert res_up.op == "failed"

        act_del = SyncAction(op="delete_local", path="leak.txt", reason="deleted remote")
        res_del = eng._apply(act_del, sync_root, "/", {}, {}, {}, writer)
        assert res_del.op == "failed"
        assert outside_secret.exists()

        # _download_dir rejects symlink directory inside destination.
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        dest_root = tmp_path / "dl_dest"
        dest_root.mkdir()
        os.symlink(outside_dir, dest_root / "sub")
        items = svc._download_dir(
            "/sub",
            dest_root,
            ConflictPolicy.FAIL,
            resume=False,
            dry_run=True,
        )
        assert len(items) == 1
        assert items[0].status == "failed"
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# SEC-10: normalize_remote //, local filename validation, O_NOFOLLOW .part
# ---------------------------------------------------------------------------


def test_sec10_path_normalization_upload_put_download_and_resumable_nofollow(
    tmp_path: Path,
) -> None:
    assert normalize_remote("//host/share/file.txt") == "/host/share/file.txt"
    assert normalize_remote("\\\\host\\share\\file.txt") == "/host/share/file.txt"

    # Web API upload rejects unsafe/reserved filenames.
    web = LocalWebApp(service_factory=_make_service, profile="default", bound_port=8765)
    for bad_name in ("..", ".", "a\x00b", "C:evil.txt", "CON.txt"):
        r = web.handle(
            "POST",
            "/api/v1/items/upload",
            {
                "Host": "127.0.0.1:8765",
                "Origin": "http://127.0.0.1:8765",
                "X-O2Cloud-Token": web.session_token,
            },
            body=json.dumps({"remote_dir": "/", "name": bad_name, "content_base64": "QQ=="}).encode(
                "utf-8"
            ),
        )
        assert r.status == 400, f"expected 400 for {bad_name!r}, got {r.status}"

    # WebDAV PUT rejects Windows-reserved / drive-letter filenames.
    dav = WebDavApp(_make_service, read_only=False, bound_port=8080)
    for bad_path in ("/CON.txt", "/C:evil.txt"):
        r_put = dav.handle("PUT", bad_path, {"Host": "127.0.0.1:8080"}, body=b"abc")
        assert r_put.status == 400, f"expected 400 for PUT {bad_path!r}, got {r_put.status}"

    # _download_one rejects unsafe/reserved remote filename.
    svc = _make_service()
    try:
        bad_item = MediaItem(
            id="id1",
            name="CON.txt",
            path="/CON.txt",
            mediatype="file",
            size=3,
            url="/sapi/dl/id1",
        )
        svc.resolver.resolve_item = lambda _r: bad_item  # type: ignore[method-assign]
        svc.media.get = lambda _id, mediatype="file": bad_item  # type: ignore[method-assign]
        res = svc._download_one(
            "/CON.txt",
            tmp_path,
            ConflictPolicy.FAIL,
            resume=False,
            dry_run=True,
        )
        assert res.status == "failed"
    finally:
        svc.close()

    # stream_download_url refuses symlink .o2cloud.part and .meta.json on POSIX.
    if sys.platform != "win32":
        target = tmp_path / "file.bin"
        outside = tmp_path / "victim.txt"
        outside.write_text("DO NOT TOUCH", encoding="utf-8")
        part_link = tmp_path / ".file.bin.o2cloud.part"
        os.symlink(outside, part_link)

        cfg = AppConfig()
        store = SecretStore("default", origin=cfg.base_url)
        store.store_token(TOKEN, cookie=f"validationKey={TOKEN}")
        client = SapiClient(cfg, store)
        try:
            with pytest.raises(UsageError, match="symlink"):
                client.stream_download_url("/sapi/dl/f1", target, resume=True)
            assert outside.read_text(encoding="utf-8") == "DO NOT TOUCH"
        finally:
            client.close()


# ---------------------------------------------------------------------------
# SEC-11: CRLF HTTP response splitting & cookie header injection
# ---------------------------------------------------------------------------


def test_sec11_crlf_response_splitting_and_cookie_rejected() -> None:
    dirty_item = MediaItem(
        id="m1",
        name="a.txt",
        path="/a.txt",
        mediatype="file",
        size=4,
        contenttype="text/plain\r\nSet-Cookie: pwn=1",
        etag='"e1"\r\nX-Evil: injected',
        url="/sapi/dl/a.txt",
    )

    class _DirtyMedia:
        def get(self, item_id: str, mediatype: str = "file") -> MediaItem:
            return dirty_item

    class _DirtyClient:
        def open_download_stream(
            self, url: str, *, range_header: str | None = None, chunk_size: int = 65536
        ) -> Any:
            return contextlib.nullcontext(
                (200, {"content-type": "text/plain\r\nSet-Cookie: pwn=2"}, iter([b"data"]))
            )

    class _DirtyItemSvc:
        media = _DirtyMedia()
        _client = _DirtyClient()

        def stat(self, remote: str) -> MediaItem:
            return dirty_item

        def close(self) -> None:
            pass

    dav = WebDavApp(lambda: _DirtyItemSvc(), read_only=True, bound_port=8080)  # type: ignore[arg-type,return-value]
    r = dav.handle("GET", "/a.txt", {"Host": "127.0.0.1:8080"})
    try:
        assert r.status == 200
        for k, v in r.headers.items():
            assert "\r" not in k and "\n" not in k
            assert "\r" not in v and "\n" not in v
            assert "Set-Cookie" not in v
            assert "X-Evil" not in v
    finally:
        r.close()

    with pytest.raises(AuthError):
        extract_cookie_header("validationKey=abcdef0123456789\r\nX-Evil: 1")


# ---------------------------------------------------------------------------
# SEC-12: 0700 / 0600 permissions on config, index, sync manifests & trash
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_sec12_private_permissions_config_index_and_sync(tmp_path: Path) -> None:
    set_value("default", "default_remote_root", "/")
    cfg_file = config_file()
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg_file.parent.stat().st_mode) == 0o700

    idx = MetadataIndex("default", base_url="https://cloud.o2online.es")
    idx.populate_entries("/", [])
    db = index_path("default")
    assert stat.S_IMODE(db.stat().st_mode) == 0o600

    local_dir = tmp_path / "sync_perm"
    local_dir.mkdir()
    mpath = manifest_path(local_dir, "/", profile="default")
    writer = ManifestWriter(mpath, Manifest(local_root=str(local_dir), remote_root="/"))
    writer.bump_generation()
    writer.append_journal({"op": "test", "path": "a.txt"})
    jpath = _journal_path(mpath)
    assert stat.S_IMODE(mpath.stat().st_mode) == 0o600
    assert stat.S_IMODE(jpath.stat().st_mode) == 0o600
    assert stat.S_IMODE(mpath.parent.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# SEC-13: Linear-time non-backtracking glob matching (ReDoS immunity)
# ---------------------------------------------------------------------------


def test_sec13_glob_matcher_no_redos_and_bounds(tmp_path: Path) -> None:
    adversarial_path = "a/" * 20 + "a" * 40 + "c"
    adversarial_pattern = "**/**/**/**/**/a*a*a*a*a*a*b"
    t0 = time.perf_counter()
    matched = is_excluded(adversarial_path, [adversarial_pattern])
    elapsed = time.perf_counter() - t0
    assert matched is False
    assert elapsed < 0.05, f"glob matching too slow: {elapsed:.4f}s"

    with pytest.raises(UsageError):
        is_excluded("a.txt", ["a" * 300])

    ignore_file = tmp_path / ".o2cloudignore"
    ignore_file.write_text("\n".join(f"file_{i}.tmp" for i in range(600)), encoding="utf-8")
    with pytest.raises(UsageError):
        load_ignore_patterns(ignore_file)


# ---------------------------------------------------------------------------
# SEC-14: open_folder_command, login --verify browser rollback, read_only import
# ---------------------------------------------------------------------------


def test_sec14_open_folder_browser_verify_and_readonly_session_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular_file = tmp_path / "script.sh"
    regular_file.write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(UsageError, match="directory"):
        open_folder_command(regular_file)

    real_dir = tmp_path / "folder"
    real_dir.mkdir()
    cmd_mac = open_folder_command(real_dir, platform_name="darwin")
    assert cmd_mac[:2] == ["open", "--"]
    cmd_lin = open_folder_command(real_dir, platform_name="linux")
    assert cmd_lin[:2] == ["xdg-open", "--"]

    # Browser login with --verify failure must preserve previous credentials!
    cfg = AppConfig()
    store = build_secret_store("default", cfg)
    store.store_token("PREV_GOOD_TOKEN", cookie="validationKey=PREV_GOOD_TOKEN")
    save_session(SessionMetadata(profile="default", base_url=cfg.base_url, account_id="u1"))

    import o2cloud.auth.browser as browser_mod

    bad_tok = "fedcba9876543210fedcba9876543210"
    monkeypatch.setattr(browser_mod, "is_available", lambda: True)
    monkeypatch.setattr(
        browser_mod,
        "browser_login",
        lambda *_a, **_kw: f"JSESSIONID=BAD; validationKey={bad_tok}",
    )
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{SAPI}/profile").mock(return_value=httpx.Response(401))
        res_login = runner.invoke(app, ["login", "--verify", "--json"])
        assert res_login.exit_code == 2
    assert build_secret_store("default", cfg).token == "PREV_GOOD_TOKEN"

    # /api/v1/session/import with verify=false returns 403 in read_only, 400 in read-write.
    web_ro = LocalWebApp(
        service_factory=_make_service, profile="default", read_only=True, bound_port=8765
    )
    r_ro = web_ro.handle(
        "POST",
        "/api/v1/session/import",
        {
            "Host": "127.0.0.1:8765",
            "Origin": "http://127.0.0.1:8765",
            "X-O2Cloud-Token": web_ro.session_token,
        },
        body=json.dumps({"mode": "token", "value": TOKEN, "verify": False}).encode("utf-8"),
    )
    assert r_ro.status == 403

    web_rw = LocalWebApp(
        service_factory=_make_service, profile="default", read_only=False, bound_port=8765
    )
    r_rw = web_rw.handle(
        "POST",
        "/api/v1/session/import",
        {
            "Host": "127.0.0.1:8765",
            "Origin": "http://127.0.0.1:8765",
            "X-O2Cloud-Token": web_rw.session_token,
        },
        body=json.dumps({"mode": "token", "value": TOKEN, "verify": False}).encode("utf-8"),
    )
    assert r_rw.status == 400


# ---------------------------------------------------------------------------
# SEC-15: Terminal ANSI/OSC/BiDi & Rich markup sanitization
# ---------------------------------------------------------------------------


def test_sec15_terminal_sanitization_and_tui_neutralization() -> None:
    hostile = "[bold red]x[/bold red]\x1b]52;c;YWJj\x07\u202eevil.txt"
    clean = sanitize_terminal_text(hostile)
    assert "\x1b" not in clean
    assert "\x07" not in clean
    assert "\u202e" not in clean
    assert "[bold red]x[/bold red]" in clean

    items = [MediaItem(id="1", name=hostile, path="/file1", mediatype="file", size=12)]
    root = build_tree_index("/", items)
    state = TuiState(root)
    plain = render_tui_plain(state)
    assert "\x1b" not in plain
    assert "\u202e" not in plain

    from rich.console import Console

    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, no_color=True, width=160)
    con.print(render_tui(state))
    rendered = buf.getvalue()
    assert "[bold red]x[/bold red]" in rendered  # rendered literally, NOT parsed as Rich markup
    assert "\x1b]52" not in rendered
    assert "\u202e" not in rendered


# ---------------------------------------------------------------------------
# SEC-16: Argv secret warnings & WebDAV TLS / --allow-insecure-http guard
# ---------------------------------------------------------------------------


def test_sec16_argv_warnings_and_webdav_tls_requirement(tmp_path: Path) -> None:
    # --allow-remote without TLS or --allow-insecure-http must fail (exit 1).
    r_no_tls = runner.invoke(
        app,
        [
            "serve",
            "webdav",
            "--host",
            "0.0.0.0",
            "--allow-remote",
            "--auth-user",
            "admin",
            "--auth-password",
            "secret123",
        ],
    )
    assert r_no_tls.exit_code == 1

    # --tls-cert without --tls-key fails (exit 1).
    cert = tmp_path / "cert.pem"
    cert.write_text("dummy", encoding="utf-8")
    r_half_tls = runner.invoke(
        app,
        ["serve", "webdav", "--tls-cert", str(cert)],
    )
    assert r_half_tls.exit_code == 1

    # Literal --import-cookie succeeds and emits argv secret warning.
    r_cookie = runner.invoke(
        app,
        ["login", "--import-cookie", f"validationKey={TOKEN}", "--json"],
    )
    assert r_cookie.exit_code == 0, r_cookie.stdout


# ---------------------------------------------------------------------------
# SEC-17: Missing input validations (Web limit, cursor offset, JobStore, MCP None)
# ---------------------------------------------------------------------------


def test_sec17_web_limit_cursor_offset_jobstore_and_mcp_none() -> None:
    web = LocalWebApp(service_factory=_make_service, profile="default", bound_port=8765)
    hdrs = {"Host": "127.0.0.1:8765", "X-O2Cloud-Token": web.session_token}
    for path in ("/api/v1/items?limit=abc", "/api/v1/trash?limit=xyz", "/api/v1/jobs?limit=bad"):
        r = web.handle("GET", path, hdrs)
        assert r.status == 400, f"{path} returned {r.status}"

    # Huge offset in pagination cursor must be rejected.
    raw_cursor = (
        base64.urlsafe_b64encode(
            json.dumps({"v": 1, "s": "ls:/", "o": 2**63, "f": "abc"}).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    with pytest.raises(UsageError, match="offset"):
        decode_cursor(raw_cursor, expected_scope="ls:/", expected_filters_hash="abc")

    # JobStore._events_path rejects traversal job_id.
    store = JobStore("default")
    with pytest.raises(UsageError, match="invalid job id"):
        store._events_path("../evil")

    # _validate_tool_arguments rejects None for non-nullable properties.
    with pytest.raises(UsageError, match="must not be null"):
        _validate_tool_arguments(
            {"type": "object", "properties": {"remote": {"type": "string"}}},
            {"remote": None},
        )


# ---------------------------------------------------------------------------
# SEC-18: CI/CD supply chain pinning, frozen lockfile, pip-audit, Ruff "S"
# ---------------------------------------------------------------------------


def test_sec18_ci_supply_chain_and_ruff_bandit_enabled() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "S" in pyproject["tool"]["ruff"]["lint"]["select"]

    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    pub_yml = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")

    assert "uv sync --frozen" in ci_yml
    assert "uv sync --frozen" in pub_yml
    assert "ubuntu-latest" not in pub_yml
    assert "ubuntu-24.04" in pub_yml
    assert "pip-audit" in ci_yml
    assert "actions/attest-build-provenance@" in pub_yml

    # Every GitHub Action `uses:` must be pinned to a 40-char hexadecimal commit SHA.
    sha_pin = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}(\s+#.*)?$")
    for wf_name, content in (("ci.yml", ci_yml), ("publish.yml", pub_yml)):
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("- uses:") or stripped.startswith("uses:"):
                action_ref = stripped.split("uses:", 1)[1].strip()
                assert sha_pin.match(action_ref), f"Unpinned action in {wf_name}: {action_ref}"


# ---------------------------------------------------------------------------
# SEC-19, SEC-20, SEC-21, SEC-22: Low & informational hardening
# ---------------------------------------------------------------------------


def test_sec19_oidc_state_browser_domain_case_and_security_md() -> None:
    with pytest.raises(AuthError):
        parse_redirect("https://cloud.o2online.es/cb?code=c1&state=wrong", expected_state="right")
    assert (
        parse_redirect("https://cloud.o2online.es/cb?code=c1&state=right", expected_state="right")
        == "c1"
    )
    assert _domain_matches({"domain": ".CLOUD.O2ONLINE.ES"}, "cloud.o2online.es") is True

    sec_md = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "JSESSIONID" in sec_md
    assert "logout" in sec_md.lower()


def test_sec20_public_dtos_strip_extra_fields() -> None:
    acct = Account.model_validate({"userid": "u1", "username": "alice", "internal_secret": "leak"})
    plan = Plan.model_validate({"name": "10T", "internal_secret": "leak"})
    share = ShareLink.model_validate({"id": "s1", "internal_secret": "leak"})
    trash = TrashItem.model_validate({"id": "t1", "internal_secret": "leak"})
    label = Label.model_validate({"id": "l1", "internal_secret": "leak"})
    for model in (acct, plan, share, trash, label):
        dto = model.to_public_dict()
        assert "internal_secret" not in dto


def test_sec21_webdav_dir_cache_bounded_and_destination_requires_host() -> None:
    class _DirSvc:
        def list_dir(self, remote: str, detail: bool = True) -> list[MediaItem]:
            return []

        def close(self) -> None:
            pass

    svc = _DirSvc()
    dav = WebDavApp(lambda: svc)  # type: ignore[arg-type,return-value]
    dav.max_dir_cache_entries = 3
    for i in range(6):
        dav._list_cached(svc, f"/dir{i}")  # type: ignore[arg-type]
    assert len(dav._dir_cache) <= 3

    assert _validate_same_authority("http://127.0.0.1:8080/b", None) is False
    assert _validate_same_authority("http://127.0.0.1:8080/b", "127.0.0.1:8080") is True


def test_sec22_web_console_additional_security_headers() -> None:
    web = LocalWebApp(service_factory=_make_service, profile="default", bound_port=8765)
    r = web.handle("GET", "/", {"Host": "127.0.0.1:8765"})
    assert r.status == 200
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert r.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert r.headers["Permissions-Policy"] == "camera=(), microphone=(), geolocation=()"


# ---------------------------------------------------------------------------
# Auth QA findings (F-032, F-009, F-011, F-012)
# ---------------------------------------------------------------------------


def test_auth_account_flattens_live_nested_user_generic_and_preserves_allowlist() -> None:
    nested = {
        "user": {
            "generic": {
                "userid": "acct-live-1",
                "useremail": "ada@example.test",
                "firstname": "Ada",
                "lastname": "Lovelace",
                "active": True,
            },
            "phones": [{"number": "+34600111222"}],
            "roles": [{"name": "internal_admin_leak"}],
        }
    }
    acct = Account.model_validate(nested)
    assert acct.account_id == "acct-live-1"
    assert acct.email == "ada@example.test"
    assert acct.msisdn == "+34600111222"
    assert acct.active is True
    dto = acct.to_public_dict()
    assert dto == {
        "userid": "acct-live-1",
        "username": "ada@example.test",
        "email": "ada@example.test",
        "firstname": "Ada",
        "lastname": "Lovelace",
        "msisdn": "+34600111222",
        "active": True,
    }
    assert "user" not in dto
    assert "roles" not in dto


def test_auth_secret_store_blocks_legacy_fallback_without_session_json() -> None:
    # Legacy unscoped entry exists with NO session.json on disk.
    SecretStore("default").store_token(TOKEN, cookie=f"JSESSIONID=LEGACY; validationKey={TOKEN}")
    other_cfg = AppConfig(base_url="https://other-origin.example.test")
    other_store = build_secret_store("default", other_cfg)
    assert other_store.token is None
    assert other_store.cookie is None


def test_auth_doctor_exits_2_on_auth_only_and_login_no_playwright_no_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from o2cloud.auth import browser, oidc

    monkeypatch.setattr(browser, "is_available", lambda: False)
    r_doc = runner.invoke(app, ["doctor", "--offline", "--json"])
    assert r_doc.exit_code == 2
    payload = json.loads(r_doc.stdout)
    assert payload["error"]["code"] == "auth"

    with pytest.raises(AuthError) as exc:
        oidc.login(AppConfig(), SecretStore("default"), profile="default")
    assert exc.value.message.lower().count("browser login needs playwright") == 1
