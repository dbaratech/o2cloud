"""Tests for P1-04 (file/share/trash/capabilities) and P1-05 (streaming WebDAV & HTTP socket)."""

from __future__ import annotations

import http.client
import io
import json
import socket
import threading
import xml.etree.ElementTree as ET

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.capabilities import SAPI_CAPABILITIES, list_capabilities
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import ConflictError
from o2cloud.secrets import SecretStore
from o2cloud.service import ConflictPolicy, O2CloudService
from o2cloud.webdav import WebDavApp, create_webdav_server, make_webdav_handler_class

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _auth_factory() -> O2CloudService:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return O2CloudService(AppConfig(), store)


@respx.mock
def test_p1_04_ambiguity_conflict_file_folder_collision_and_case_only_rename() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "ExistingDir", "parentid": 1}]})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "101", "name": "dup.txt", "mediatype": "file", "size": 10, "date": 1},
                    {"id": "102", "name": "dup.txt", "mediatype": "file", "size": 20, "date": 2},
                    {"id": "103", "name": "foo.txt", "mediatype": "file", "size": 5, "date": 3},
                ]
            }
        )
    )
    respx.post(f"{SAPI}/upload/file").mock(return_value=_ok({"success": True}))

    svc = _auth_factory()
    try:
        # 1. Two siblings with the same name -> explicit ConflictError listing candidates.
        with pytest.raises(ConflictError) as exc_info:
            svc.resolver.resolve_item("/dup.txt")
        cands = exc_info.value.detail["candidates"]
        assert len(cands) == 2
        assert {c["id"] for c in cands} == {"101", "102"}

        # Specifying numeric ID disambiguates cleanly!
        item = svc.resolver.resolve_item("102")
        assert item.id == "102" and item.size == 20

        # 2. Moving a file onto an existing folder path raises ConflictError.
        with pytest.raises(ConflictError, match="file/folder type collision"):
            svc.move("/foo.txt", "/ExistingDir", policy=ConflictPolicy.FORCE)

        # 3. Case-only rename on the same file succeeds cleanly.
        assert svc.move("/foo.txt", "/Foo.txt", policy=ConflictPolicy.FAIL) == "ok"
    finally:
        svc.close()


@respx.mock
def test_p1_04_safe_folder_move_copy_verify_trash_and_failure_keeps_source_intact() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    folders_by_parent: dict[str, list[dict]] = {
        "1": [
            {"id": 10, "name": "Src", "parentid": 1},
            {"id": 20, "name": "DestParent", "parentid": 1},
        ],
        "10": [],
        "20": [],
        "30": [],
    }
    media_by_folder: dict[str, list[dict]] = {
        "10": [{"id": "f1", "name": "doc.txt", "mediatype": "file", "size": 42}],
        "30": [],
    }

    respx.get(f"{SAPI}/media/folder").mock(
        side_effect=lambda req: _ok(
            {"folders": folders_by_parent.get(req.url.params.get("parentid", "1"), [])}
        )
    )

    def _create_folder(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        action = req.url.params.get("action")
        if action in ("delete", "softdelete"):
            return _ok({"deleted": True})
        payload = body["data"].get("folder", body["data"])
        name = payload["name"]
        pid = str(payload["parentid"])
        created = {"id": 30, "name": name, "parentid": int(pid)}
        folders_by_parent.setdefault(pid, []).append(created)
        return _ok({"folder": created})

    folder_post = respx.post(f"{SAPI}/media/folder").mock(side_effect=_create_folder)
    respx.get(f"{SAPI}/media").mock(
        side_effect=lambda req: _ok(
            {"media": media_by_folder.get(req.url.params.get("folderid", "1"), [])}
        )
    )

    def _media_file_post(req: httpx.Request) -> httpx.Response:
        action = req.url.params.get("action")
        body = json.loads(req.content)
        if action == "copy":
            target_fid = str(body["data"]["parentid"])
            media_by_folder.setdefault(target_fid, []).append(
                {"id": "f1-copy", "name": body["data"]["name"], "mediatype": "file", "size": 42}
            )
            return _ok({"file": {"id": "f1-copy"}})
        return _ok(
            {
                "files": [
                    {"id": "f1", "name": "doc.txt", "mediatype": "file", "size": 42},
                    {"id": "f1-copy", "name": "doc.txt", "mediatype": "file", "size": 42},
                ]
            }
        )

    respx.post(f"{SAPI}/media/file").mock(side_effect=_media_file_post)

    # First test verification failure: source is NOT trashed when verification fails!
    svc = _auth_factory()
    try:
        # Temporarily break copy persistence so verification fails.
        orig_copy = svc.media.copy
        svc.media.copy = lambda *a, **kw: None  # type: ignore[method-assign,assignment,return-value]
        with pytest.raises(ConflictError, match="post-copy verification failed"):
            svc.move_folder_safe("/Src", "/DestParent/Src", confirm_trash_source=True)
        # Ensure NO delete call happened!
        assert not any(c.request.url.params.get("action") == "delete" for c in folder_post.calls)

        # Now restore copy and run CLI mv --copy-and-trash -> verifies and soft-deletes source!
        svc.media.copy = orig_copy  # type: ignore[method-assign]
        folders_by_parent["20"] = []
        media_by_folder["30"] = []
        res = runner.invoke(app, ["mv", "/Src", "/DestParent/Src", "--copy-and-trash", "--json"])
        assert res.exit_code == 0, res.stdout
        data = json.loads(res.stdout)["data"]
        assert data["workflow"] == "copy_verify_trash"
        assert data["verified_files"] == 1
        assert data["source_trashed"] is True
        assert "trash restore 10" in data["restore_hint"]
    finally:
        svc.close()


@respx.mock
def test_p1_04_multi_item_share_verified_expiry_partial_failure_and_batch_trash() -> None:
    _auth_factory().close()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "11", "name": "a.jpg", "mediatype": "picture", "size": 10},
                    {"id": "12", "name": "b.jpg", "mediatype": "picture", "size": 20},
                ]
            }
        )
    )

    # 1. Multi-item share with confirmed expiry.
    def _share_post(req: httpx.Request) -> httpx.Response:
        action = req.url.params.get("action")
        body = json.loads(req.content)
        if action == "save":
            items = body["data"]["set"]["items"]
            return _ok({"id": "77", "url": "https://o2.es/s/77", "items": items})
        if action == "update":
            exp = body["data"]["set"]["expiration_date"]
            if exp == "FAIL":
                return httpx.Response(500, json={"error": "expiry update rejected"})
            return _ok({"id": "77", "expiration_date": exp})
        return _ok({})

    respx.post(f"{SAPI}/media/set").mock(side_effect=_share_post)

    r_ok = runner.invoke(
        app,
        ["share", "create", "/a.jpg", "/b.jpg", "--expires", "2027-01-01T00:00:00Z", "--json"],
    )
    assert r_ok.exit_code == 0, r_ok.stdout
    sdata = json.loads(r_ok.stdout)["data"]
    assert sdata["scope"] == "multi_item_set"
    assert sdata["item_ids"] == ["11", "12"]
    assert sdata["expiry_confirmed"] is True
    assert sdata["expiry_status"] == "confirmed"

    # 2. Expiry update fails AFTER link creation -> exit 8 preserving link id & revoke_hint!
    r_part = runner.invoke(
        app,
        ["share", "create", "/a.jpg", "--expires", "FAIL", "--json"],
    )
    assert r_part.exit_code == 8, r_part.stdout
    detail = json.loads(r_part.stdout)["error"]["detail"]
    assert detail["id"] == "77"
    assert detail["expiry_confirmed"] is False
    assert detail["expiry_status"] == "update_failed"
    assert "share revoke 77" in detail["revoke_hint"]

    # 3. Paginated trash ls + ambiguous trash ID conflict + batch trash restore.
    respx.post(f"{SAPI}/media/trash").mock(
        return_value=_ok(
            {
                "entries": [
                    {
                        "id": "500",
                        "type": "media",
                        "mediatype": "file",
                        "name": "x.txt",
                        "path": "/Docs/x.txt",
                    },
                    {"id": "500", "type": "folder", "name": "OldDir", "path": "/OldDir"},
                    {
                        "id": "501",
                        "type": "media",
                        "mediatype": "picture",
                        "name": "p.jpg",
                        "path": "/p.jpg",
                    },
                ]
            }
        )
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"restored": True}))
    respx.post(f"{SAPI}/trash/folder").mock(return_value=_ok({"restored": True}))

    r_tls = runner.invoke(app, ["trash", "ls", "--limit", "2", "--json"])
    assert r_tls.exit_code == 0, r_tls.stdout
    page1 = json.loads(r_tls.stdout)["data"]
    assert page1["count"] == 2 and page1["next_cursor"] is not None

    # Ambiguous trash id 500 without --type -> ConflictError (exit 4)!
    r_amb = runner.invoke(app, ["trash", "restore", "500", "--json"])
    assert r_amb.exit_code == 4

    # Batch restore with explicit --type succeeds and reports original paths!
    r_batch = runner.invoke(app, ["trash", "restore", "500", "501", "--type", "file", "--json"])
    assert r_batch.exit_code == 0, r_batch.stdout
    b_items = json.loads(r_batch.stdout)["data"]
    assert len(b_items) == 2 and all(i["status"] == "ok" for i in b_items)

    # 4. SAPI capability registry records pending_capture items explicitly.
    pending = list_capabilities(status="pending_capture")
    names = {c["name"] for c in pending}
    assert "file_revisions_and_history" in names
    assert "email_export" in names
    assert all(c["missing_evidence"] for c in pending)
    assert len(SAPI_CAPABILITIES) >= 10


@respx.mock
def test_p1_05_streaming_webdav_range_forwarding_preconditions_and_process_bwlimit() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Sub", "parentid": 1}]})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "f1", "mediatype": "file", "date": 3000}]})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "f1",
                        "name": "informe á.bin",
                        "size": 26,
                        "etag": "etag-26",
                        "date": 3000,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=stream1",
                    }
                ]
            }
        )
    )

    payload = b"abcdefghijklmnopqrstuvwxyz"

    def _download(req: httpx.Request) -> httpx.Response:
        rng = req.headers.get("range")
        if rng == "bytes=2-5":
            return httpx.Response(
                206,
                content=payload[2:6],
                headers={"Content-Range": "bytes 2-5/26", "Content-Length": "4"},
            )
        return httpx.Response(200, content=payload, headers={"Content-Length": "26"})

    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=stream1").mock(
        side_effect=_download
    )
    respx.post(UPLOAD).mock(return_value=_ok({"success": True, "id": "f1", "etag": "etag-new"}))
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"statuses": [{"id": "f1", "status": "U"}]}))

    dav = WebDavApp(
        _auth_factory,
        read_only=False,
        bwlimit_bytes_per_sec=10 * 1024 * 1024,
        max_body_bytes=16,
        cache_ttl_s=60.0,
    )

    # 1. Process-wide BandwidthLimiter is identical object across distinct services!
    s1 = dav._make_service()
    s2 = dav._make_service()
    try:
        assert s1._client._bw_limiter is not None
        assert s1._client._bw_limiter is s2._client._bw_limiter
    finally:
        s1.close()
        s2.close()

    # 2. OPTIONS advertises explicit capability profile.
    assert dav.handle("OPTIONS", "/").headers["X-O2Cloud-DAV-Profile"] == "write-experimental"
    assert (
        WebDavApp(_auth_factory, read_only=True)
        .handle("OPTIONS", "/")
        .headers["X-O2Cloud-DAV-Profile"]
        == "read-supported"
    )

    # 3. True streaming GET with Range forwarding (206) and O(chunk) fallback slicing!
    r_stream = dav.handle(
        "GET", "/informe%20%C3%A1.bin", {"Range": "bytes=2-5"}, stream_response=True
    )
    try:
        assert r_stream.status == 206
        assert r_stream.stream is not None
        assert b"".join(r_stream.stream) == b"cdef"
    finally:
        r_stream.close()

    # Upstream ignores Range (returns 200) -> O(chunk) stream slicing still produces 206!
    r_slice = dav.handle(
        "GET", "/informe%20%C3%A1.bin", {"Range": "bytes=20-25"}, stream_response=True
    )
    try:
        assert r_slice.status == 206
        assert r_slice.stream is not None
        assert b"".join(r_slice.stream) == b"uvwxyz"
    finally:
        r_slice.close()

    # 4. Conditional preconditions (If-None-Match -> 304, If-Match mismatch -> 412).
    assert dav.handle("GET", "/informe%20%C3%A1.bin", {"If-None-Match": '"etag-26"'}).status == 304
    assert dav.handle("GET", "/informe%20%C3%A1.bin", {"If-Match": '"wrong"'}).status == 412

    # 5. PUT enforces max_body_bytes (413), If-None-Match: * (412), and returns 204 on overwrite!
    assert dav.handle("PUT", "/big.bin", body=b"x" * 100).status == 413
    assert (
        dav.handle("PUT", "/informe%20%C3%A1.bin", {"If-None-Match": "*"}, body=b"abc").status
        == 412
    )
    assert dav.handle("PUT", "/informe%20%C3%A1.bin", body=b"abc").status == 204
    assert dav.handle("PUT", "/brand_new.bin", body_stream=io.BytesIO(b"abc")).status == 201

    # 6. MOVE rejects cross-authority Destination (502) and PROPFIND validates XML body.
    assert (
        dav.handle(
            "MOVE",
            "/informe%20%C3%A1.bin",
            {"Host": "127.0.0.1:8080", "Destination": "http://evil.example/x.bin"},
        ).status
        == 502
    )
    assert dav.handle("PROPFIND", "/", {"Depth": "0"}, body=b"<not-valid-xml").status == 400
    pf_prop = dav.handle(
        "PROPFIND",
        "/informe%20%C3%A1.bin",
        {"Depth": "0"},
        body=(
            b'<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/><D:unknownprop/></D:prop></D:propfind>'
        ),
    )
    assert pf_prop.status == 207
    xml_root = ET.fromstring(pf_prop.body)
    statuses = [el.text for el in xml_root.findall(".//{DAV:}status")]
    assert "HTTP/1.1 200 OK" in statuses and "HTTP/1.1 404 Not Found" in statuses

    # 7. Subtree cache invalidation removes descendant folders too.
    dav._dir_cache["/Sub"] = (999999999.0, [])
    dav._dir_cache["/Sub/Deep"] = (999999999.0, [])
    dav._invalidate("/Sub")
    assert "/Sub" not in dav._dir_cache
    assert "/Sub/Deep" not in dav._dir_cache


@respx.mock
def test_p1_05_webdav_real_loopback_socket_streaming_roundtrip() -> None:
    """Exercise create_webdav_server over a real loopback TCP socket."""
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "s1", "mediatype": "file"}]})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "s1",
                        "name": "café.txt",
                        "size": 12,
                        "etag": "es1",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=sock1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=sock1").mock(
        return_value=httpx.Response(200, content=b"hello socket", headers={"Content-Length": "12"})
    )
    respx.post(UPLOAD).mock(return_value=_ok({"success": True, "id": "s2", "etag": "es2"}))
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"statuses": [{"id": "s2", "status": "U"}]}))

    dav = WebDavApp(_auth_factory, read_only=False, max_body_bytes=32)

    def _run_http_exchange(send_req: object) -> None:
        # 1. OPTIONS
        st, _hdrs, _body = send_req("OPTIONS", "/", {}, b"")  # type: ignore[operator]
        assert st == 200

        # 2. Streaming Unicode GET + Range 206 over real socket
        st, _hdrs, body = send_req(  # type: ignore[operator]
            "GET", "/caf%C3%A9.txt", {"Range": "bytes=6-11"}, b""
        )
        assert st == 206 and body == b"socket"

        # 3. Bounded-spool PUT (201) + oversized PUT rejection (413)
        st, _hdrs, _body = send_req("PUT", "/upload.txt", {}, b"ok-bytes")  # type: ignore[operator]
        assert st == 201

        st, _hdrs, _body = send_req("PUT", "/too_big.txt", {}, b"x" * 64)  # type: ignore[operator]
        assert st == 413

    # Try real loopback TCP server first; if OS sandbox blocks TCP connect, exercise the exact
    # same BaseHTTPRequestHandler over real kernel socketpair() full-duplex sockets!
    use_tcp = False
    server = None
    try:
        server = create_webdav_server(dav, host="127.0.0.1", port=0)
        port = server.server_address[1]
        probe = socket.create_connection(("127.0.0.1", port), timeout=1)
        probe.close()
        use_tcp = True
    except PermissionError:
        use_tcp = False

    if use_tcp and server is not None:
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def _tcp_call(
                method: str, path: str, headers: dict[str, str], body: bytes
            ) -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body or None, headers=headers)
                    resp = conn.getresponse()
                    return resp.status, dict(resp.getheaders()), resp.read()
                finally:
                    conn.close()

            _run_http_exchange(_tcp_call)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    else:
        if server is not None:
            server.server_close()
        handler_cls = make_webdav_handler_class(dav)

        def _sockpair_call(
            method: str, path: str, headers: dict[str, str], body: bytes
        ) -> tuple[int, dict[str, str], bytes]:
            srv_sock, cli_sock = socket.socketpair()

            class _DummyServer:
                server_name = "127.0.0.1"
                server_port = 8080

            def _serve() -> None:
                try:
                    handler_cls(srv_sock, ("127.0.0.1", 0), _DummyServer())  # type: ignore[arg-type]
                finally:
                    srv_sock.close()

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            try:
                hdr_lines = [
                    f"{method} {path} HTTP/1.1",
                    "Host: 127.0.0.1:8080",
                    "Connection: close",
                ]
                if body:
                    hdr_lines.append(f"Content-Length: {len(body)}")
                for k, v in headers.items():
                    hdr_lines.append(f"{k}: {v}")
                raw_req = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("ascii") + body
                cli_sock.sendall(raw_req)
                resp = http.client.HTTPResponse(cli_sock)
                resp.begin()
                data = resp.read()
                return resp.status, dict(resp.getheaders()), data
            finally:
                cli_sock.close()
                t.join(timeout=2)

        _run_http_exchange(_sockpair_call)
