"""Tests for P11.2: RFC 4918 local WebDAV bridge (WebDavApp + serve webdav CLI)."""

from __future__ import annotations

import base64
import xml.etree.ElementTree as ET

import httpx
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.secrets import SecretStore
from o2cloud.service import O2CloudService
from o2cloud.webdav import WebDavApp

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _factory() -> O2CloudService:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return O2CloudService(AppConfig(), store)


def _basic(user: str, password: str) -> str:
    raw = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return f"Basic {raw}"


def test_webdav_options_auth_read_only_and_traversal_guards() -> None:
    dav = WebDavApp(_factory, read_only=True, auth_user="admin", auth_password="secret")

    # Missing or wrong credentials -> 401 with WWW-Authenticate.
    r_noauth = dav.handle("OPTIONS", "/")
    assert r_noauth.status == 401
    assert "Basic" in r_noauth.headers["WWW-Authenticate"]

    r_bad = dav.handle("OPTIONS", "/", {"Authorization": _basic("admin", "wrong")})
    assert r_bad.status == 401

    hdrs = {"Authorization": _basic("admin", "secret")}
    r_opt = dav.handle("OPTIONS", "/", hdrs)
    assert r_opt.status == 200
    assert r_opt.headers["DAV"] == "1"
    assert "PUT" not in r_opt.headers["Allow"]

    # Path traversal rejected with 400.
    assert dav.handle("GET", "/../etc/passwd", hdrs).status == 400

    # Mutating verbs blocked in read-only mode.
    for verb in ("PUT", "MKCOL", "DELETE", "MOVE", "COPY"):
        assert dav.handle(verb, "/file.txt", hdrs).status == 403


@respx.mock
def test_webdav_propfind_get_head_range_and_ttl_cache() -> None:
    now = [100.0]
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True, "date": 1000}]})
    )
    folder_route = respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok(
            {"folders": [{"id": 10, "name": "My Photos", "parentid": 1, "date": 2000}]}
        )
    )
    media_route = respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "f1", "mediatype": "file", "date": 3000}]})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "f1",
                        "name": "hello.txt",
                        "size": 11,
                        "etag": "e11",
                        "date": 3000,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=dav1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=dav1").mock(
        return_value=httpx.Response(200, content=b"hello world")
    )

    dav = WebDavApp(_factory, cache_ttl_s=60.0, _clock=lambda: now[0])

    # Depth: infinity rejected per RFC 4918.
    assert dav.handle("PROPFIND", "/", {"Depth": "infinity"}).status == 403

    # Depth: 1 returns 207 XML containing root, percent-encoded folder, and file.
    r_pf = dav.handle("PROPFIND", "/", {"Depth": "1"})
    assert r_pf.status == 207
    root_xml = ET.fromstring(r_pf.body)
    hrefs = [el.text for el in root_xml.findall(".//{DAV:}href")]
    assert hrefs == ["/", "/My%20Photos/", "/hello.txt"]

    # Second PROPFIND within TTL hits directory cache (no extra /media call).
    calls_before = media_route.call_count
    r_pf2 = dav.handle("PROPFIND", "/", {"Depth": "1"})
    assert r_pf2.status == 207
    assert media_route.call_count == calls_before
    assert folder_route.call_count == 1

    # HEAD returns metadata with empty body.
    r_head = dav.handle("HEAD", "/hello.txt")
    assert r_head.status == 200
    assert r_head.body == b""
    assert r_head.headers["Content-Length"] == "11"
    assert r_head.headers["ETag"] == '"e11"'

    # GET full content and GET HTTP Range (206 + 416).
    r_get = dav.handle("GET", "/hello.txt")
    assert r_get.status == 200 and r_get.body == b"hello world"

    r_rng = dav.handle("GET", "/hello.txt", {"Range": "bytes=6-10"})
    assert r_rng.status == 206
    assert r_rng.body == b"world"
    assert r_rng.headers["Content-Range"] == "bytes 6-10/11"

    r_bad_rng = dav.handle("GET", "/hello.txt", {"Range": "bytes=99-120"})
    assert r_bad_rng.status == 416

    # GET on folder returns 405.
    assert dav.handle("GET", "/").status == 405


@respx.mock
def test_webdav_mutations_mkcol_put_move_copy_delete() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    children: dict[str, list[dict]] = {"1": [{"id": 10, "name": "Existing", "parentid": 1}]}

    respx.get(f"{SAPI}/media/folder").mock(
        side_effect=lambda req: _ok(
            {"folders": children.get(req.url.params.get("parentid", "1"), [])}
        )
    )
    respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 11, "name": "Created", "parentid": 1}})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "m1", "name": "note.txt", "size": 3, "mediatype": "file"}]}
        )
    )
    respx.post(UPLOAD).mock(return_value=_ok({"success": True, "id": "m2", "etag": "e2"}))
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))
    respx.post(f"{SAPI}/upload/file").mock(return_value=_ok({"success": True}))
    respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": [{"id": "m3"}]}))

    dav = WebDavApp(_factory, read_only=False)

    # MKCOL on existing -> 405; missing parent -> 409; valid -> 201.
    assert dav.handle("MKCOL", "/Existing").status == 405
    assert dav.handle("MKCOL", "/NoSuch/Child").status == 409
    assert dav.handle("MKCOL", "/Created").status == 201

    # PUT uploads bytes and returns 201.
    assert dav.handle("PUT", "/new.txt", body=b"abc").status == 201
    assert dav.handle("PUT", "/NoSuch/new.txt", body=b"abc").status == 409

    # MOVE and COPY parse Destination header.
    r_mv = dav.handle(
        "MOVE",
        "/note.txt",
        {
            "Host": "127.0.0.1:8080",
            "Destination": "http://127.0.0.1:8080/renamed.txt",
            "Overwrite": "T",
        },
    )
    assert r_mv.status == 201

    r_cp = dav.handle(
        "COPY",
        "/note.txt",
        {"Destination": "/copy.txt", "Overwrite": "T"},
    )
    assert r_cp.status == 201

    # Missing Destination header -> 400.
    assert dav.handle("MOVE", "/note.txt").status == 400

    # DELETE root -> 403; DELETE file -> 204 (soft-delete).
    assert dav.handle("DELETE", "/").status == 403
    assert dav.handle("DELETE", "/note.txt").status == 204


def test_cli_serve_webdav_validates_options() -> None:
    assert runner.invoke(app, ["serve", "webdav", "--port", "99999", "--json"]).exit_code == 1
    assert runner.invoke(app, ["serve", "webdav", "--cache-ttl", "-1", "--json"]).exit_code == 1
    assert runner.invoke(app, ["serve", "webdav", "--bwlimit", "0", "--json"]).exit_code == 1
    assert (
        runner.invoke(app, ["serve", "webdav", "--auth-user", "onlyuser", "--json"]).exit_code == 1
    )
    # Check --help works cleanly.
    r_help = runner.invoke(app, ["serve", "webdav", "--help"])
    assert r_help.exit_code == 0
    assert "RFC 4918" in r_help.stdout


def test_webdav_edge_cases_error_mapping_and_range_parsing(monkeypatch: object) -> None:
    from o2cloud.errors import (
        AuthError,
        ConflictError,
        NotFoundError,
        QuotaError,
        RateLimitedError,
        UsageError,
    )
    from o2cloud.webdav import _format_http_date, _parse_single_range

    # Date helper edge cases
    assert _format_http_date(None) is None
    assert _format_http_date(10**20) is None

    # Range parser edge cases (suffix, open-ended, multi-range, malformed)
    assert _parse_single_range("bytes=-4", 10) == (6, 9)
    assert _parse_single_range("bytes=4-", 10) == (4, 9)
    assert _parse_single_range("items=0-5", 10) is None
    assert _parse_single_range("bytes=0-1,2-3", 10) is None
    assert _parse_single_range("bytes=-0", 10) is None
    assert _parse_single_range("bytes=abc-def", 10) is None

    # Malformed Basic auth header -> 401
    dav_auth = WebDavApp(_factory, auth_user="u", auth_password="p")
    assert dav_auth.handle("OPTIONS", "/", {"Authorization": "Basic !!!invalid!!!"}).status == 401

    # Error-to-HTTP status mapping
    for exc, expected_code in (
        (NotFoundError("gone"), 404),
        (ConflictError("exists"), 412),
        (AuthError("expired"), 502),
        (QuotaError("full"), 507),
        (RateLimitedError("slow"), 429),
        (UsageError("bad"), 400),
    ):

        class _BoomService:
            def __init__(self, err: Exception = exc) -> None:
                self._err = err

            def set_bandwidth_limit(self, _: int) -> None:
                pass

            def stat(self, *args: object, **kwargs: object) -> object:
                raise self._err

            def list_dir(self, *args: object, **kwargs: object) -> list[object]:
                raise self._err

            def close(self) -> None:
                pass

        dav_err = WebDavApp(_BoomService, bwlimit_bytes_per_sec=1024)  # type: ignore[arg-type]
        assert dav_err.handle("PROPFIND", "/", {"Depth": "1"}).status == expected_code

    # Unsupported HTTP verb -> 405; PUT root -> 405; invalid MOVE destination -> 400
    class _NoopService:
        def close(self) -> None:
            pass

    dav_noop = WebDavApp(lambda: _NoopService())  # type: ignore[arg-type,return-value]
    assert dav_noop.handle("PATCH", "/x").status == 405
    assert dav_noop.handle("PUT", "/", body=b"x").status == 405
    assert dav_noop.handle("MOVE", "/x", {"Destination": "/../escape"}).status == 400

    # CLI serve webdav startup wiring (mocked server to stay 100% socket-free in sandbox)
    import o2cloud.commands.serve_cmd as serve_cmd

    started: dict[str, object] = {}

    class _FakeServer:
        def serve_forever(self) -> None:
            started["served"] = True
            raise KeyboardInterrupt

        def server_close(self) -> None:
            started["closed"] = True

    def _fake_create(dav_app: WebDavApp, *, host: str, port: int) -> _FakeServer:
        started["host"] = host
        started["port"] = port
        started["bwlimit"] = dav_app.bwlimit_bytes_per_sec
        return _FakeServer()

    # Non-loopback bind without --allow-remote + auth MUST be refused (P0-05).
    r_refused = runner.invoke(app, ["serve", "webdav", "--host", "0.0.0.0", "--port", "9090"])
    assert r_refused.exit_code == 1

    monkeypatch.setattr(serve_cmd, "create_webdav_server", _fake_create)  # type: ignore[attr-defined]
    res = runner.invoke(
        app,
        [
            "serve",
            "webdav",
            "--host",
            "0.0.0.0",
            "--port",
            "9090",
            "--allow-remote",
            "--allow-insecure-http",
            "--auth-user",
            "lan",
            "--auth-password",
            "s3cret",
            "--bwlimit",
            "5M",
            "--read-only",
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert started == {
        "host": "0.0.0.0",
        "port": 9090,
        "bwlimit": 5 * 1024 * 1024,
        "served": True,
        "closed": True,
    }
