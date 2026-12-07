"""SAPI transport: envelope branching, error mapping, auth injection, retry.

All HTTP is mocked with ``respx``; no live network. The token below is a
placeholder 32-hex string, never a real secret.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from o2cloud.api.client import SapiClient
from o2cloud.config import AppConfig
from o2cloud.errors import (
    AuthError,
    NetworkError,
    NotFoundError,
    RateLimitedError,
    ServerError,
)
from o2cloud.secrets import SecretStore

TOKEN = "0123456789abcdef0123456789abcdef"  # placeholder validationKey (not real)
SAPI = "https://cloud.o2online.es/sapi"


def _client(with_token: bool = True) -> SapiClient:
    store = SecretStore("default")
    if with_token:
        store.set("token", TOKEN)
    return SapiClient(AppConfig(), store)


@respx.mock
def test_success_envelope_returns_data() -> None:
    route = respx.get(f"{SAPI}/media").mock(
        return_value=httpx.Response(200, json={"data": {"used": 42}, "responsetime": 1})
    )
    with _client() as client:
        data = client.get("/media", params={"action": "get-storage-space"})
    assert data == {"used": 42}
    assert route.called


@respx.mock
def test_validation_key_sent_as_query_and_cookie() -> None:
    route = respx.get(f"{SAPI}/profile").mock(
        return_value=httpx.Response(200, json={"data": {}, "responsetime": 1})
    )
    with _client() as client:
        client.get("/profile", params={"action": "get"})
    request = route.calls.last.request
    assert request.url.params["validationkey"] == TOKEN
    assert f"validationKey={TOKEN}" in request.headers.get("cookie", "")


@respx.mock
def test_error_envelope_with_http_200_is_branched() -> None:
    respx.get(f"{SAPI}/media").mock(
        return_value=httpx.Response(
            200,
            json={
                "error": {
                    "code": "MED-1000",
                    "message": "bad media",
                    "parameters": [],
                    "cause": "",
                },
                "responsetime": 1,
            },
        )
    )
    with _client() as client, pytest.raises(NotFoundError) as exc:
        client.get("/media", params={"action": "get"})
    assert exc.value.detail["sapi_code"] == "MED-1000"


@respx.mock
def test_unknown_sapi_code_maps_to_server_error() -> None:
    respx.get(f"{SAPI}/x").mock(
        return_value=httpx.Response(
            200, json={"error": {"code": "ZZZ-9", "message": "weird"}, "responsetime": 1}
        )
    )
    with _client() as client, pytest.raises(ServerError) as exc:
        client.get("/x")
    assert exc.value.detail["sapi_code"] == "ZZZ-9"


@respx.mock
def test_security_prefix_maps_to_auth_error() -> None:
    respx.get(f"{SAPI}/x").mock(
        return_value=httpx.Response(
            200, json={"error": {"code": "SEC-1001", "message": "denied"}, "responsetime": 1}
        )
    )
    with _client() as client, pytest.raises(AuthError):
        client.get("/x")


@respx.mock
def test_http_401_maps_to_auth_error() -> None:
    respx.get(f"{SAPI}/x").mock(return_value=httpx.Response(401, text="nope"))
    with _client() as client, pytest.raises(AuthError):
        client.get("/x")


@respx.mock
def test_http_429_maps_to_rate_limited_after_retries() -> None:
    route = respx.get(f"{SAPI}/x").mock(return_value=httpx.Response(429, text="slow"))
    with _client() as client, pytest.raises(RateLimitedError):
        client.get("/x")
    # Idempotent GET is retried: 3 total attempts.
    assert route.call_count == 3


@respx.mock
def test_transport_error_maps_to_network_error() -> None:
    respx.get(f"{SAPI}/x").mock(side_effect=httpx.ConnectError("boom"))
    with _client() as client, pytest.raises(NetworkError):
        client.get("/x")


@respx.mock
def test_non_json_response_maps_to_server_error() -> None:
    respx.get(f"{SAPI}/x").mock(return_value=httpx.Response(200, text="<html>SPA shell</html>"))
    with _client() as client, pytest.raises(ServerError):
        client.get("/x")


def test_missing_token_raises_auth_error_without_network() -> None:
    with _client(with_token=False) as client, pytest.raises(AuthError):
        client.get("/media")


@respx.mock
def test_post_is_not_retried() -> None:
    route = respx.post(f"{SAPI}/media/file").mock(return_value=httpx.Response(429, text="slow"))
    with _client() as client, pytest.raises(RateLimitedError):
        client.post("/media/file", params={"action": "delete"})
    # Non-idempotent POST must not be blindly replayed.
    assert route.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    ("status", "exc_cls"),
    [
        (401, AuthError),
        (403, AuthError),
        (404, NotFoundError),
        (429, RateLimitedError),
        (502, NetworkError),
        (418, ServerError),
    ],
)
def test_download_url_maps_http_error_statuses(
    status: int, exc_cls: type[Exception], tmp_path: Path
) -> None:
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=sig").mock(
        return_value=httpx.Response(status, text="nope")
    )
    dest = tmp_path / "out.bin"
    with _client() as client:
        with pytest.raises(exc_cls):
            client.download_url("/sapi/download/file?action=get&k=sig")
        with pytest.raises(exc_cls):
            client.stream_download_url("/sapi/download/file?action=get&k=sig", dest)
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


@respx.mock
def test_stream_download_writes_atomically_and_preserves_existing_on_error(tmp_path: Path) -> None:
    dest = tmp_path / "data.bin"
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=ok").mock(
        return_value=httpx.Response(200, content=b"abcdef123456")
    )
    with _client() as client:
        written = client.stream_download_url(
            "/sapi/download/file?action=get&k=ok", dest, chunk_size=4
        )
    assert written == 12
    assert dest.read_bytes() == b"abcdef123456"
    assert [p.name for p in tmp_path.iterdir()] == ["data.bin"]

    # On failure, existing target must remain intact and no .part file left behind.
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=bad").mock(
        return_value=httpx.Response(500, text="boom")
    )
    with _client() as client, pytest.raises(NetworkError):
        client.stream_download_url("/sapi/download/file?action=get&k=bad", dest)
    assert dest.read_bytes() == b"abcdef123456"
    assert [p.name for p in tmp_path.iterdir()] == ["data.bin"]


@respx.mock
def test_rate_limiter_enforces_min_interval() -> None:
    respx.get(f"{SAPI}/media").mock(
        return_value=httpx.Response(200, json={"data": {}, "responsetime": 1})
    )
    now = [10.0]
    sleeps: list[float] = []

    def _clock() -> float:
        return now[0]

    def _sleep(delta: float) -> None:
        sleeps.append(delta)
        now[0] += delta

    store = SecretStore("default")
    store.set("token", TOKEN)
    with SapiClient(
        AppConfig(request_rate_per_sec=4.0),
        store,
        _clock=_clock,
        _sleep=_sleep,
    ) as client:
        client.get("/media")
        client.get("/media")
        client.get("/media")
    assert sleeps == pytest.approx([0.25, 0.25])

    # Disabled when <= 0.
    sleeps.clear()
    with SapiClient(
        AppConfig(request_rate_per_sec=0.0),
        store,
        _clock=_clock,
        _sleep=_sleep,
    ) as client:
        client.get("/media")
        client.get("/media")
    assert sleeps == []


@respx.mock
def test_client_emits_redacted_debug_logs(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from o2cloud.logging import LOGGER_NAME

    respx.get(f"{SAPI}/profile").mock(
        return_value=httpx.Response(200, json={"data": {}, "responsetime": 1})
    )
    logger = logging.getLogger(LOGGER_NAME)
    logger.propagate = True
    try:
        with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME), _client() as client:
            client.get("/profile", params={"action": "get"})
    finally:
        logger.propagate = False
    assert any("SAPI GET /profile" in rec.getMessage() for rec in caplog.records)
    assert all(TOKEN not in rec.getMessage() for rec in caplog.records)


@respx.mock
def test_empty_200_response_is_accepted_as_empty_dict() -> None:
    """Confirmed live: POST /media/folder?action=delete returns HTTP 200 with 0 bytes."""
    respx.post(f"{SAPI}/media/folder").mock(return_value=httpx.Response(200, content=b""))
    with _client() as client:
        assert client.post("/media/folder", params={"action": "delete"}) == {}


@respx.mock
def test_upload_sends_web_prefixed_device_id_header_not_regular_sapi(tmp_path: Path) -> None:
    """Regular /sapi/* must NOT send X-deviceid (O2 returns 403); upload host must."""
    prof_route = respx.get(f"{SAPI}/profile").mock(
        return_value=httpx.Response(200, json={"data": {}, "responsetime": 1})
    )
    src = tmp_path / "f.txt"
    src.write_text("hi")
    up_route = respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(
        return_value=httpx.Response(200, json={"success": True, "id": "u1"})
    )
    with _client() as client:
        client.get("/profile", params={"action": "get"})
        client.upload_save(src)
    assert "x-deviceid" not in {k.lower() for k in prof_route.calls.last.request.headers}
    assert up_route.calls.last.request.headers["x-deviceid"].startswith("web-")
