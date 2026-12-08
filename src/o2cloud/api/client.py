"""SAPI HTTP transport wrapper.

Wraps an ``httpx.Client`` for the Funambol OneMediaHub SAPI. On **every**
``/sapi/*`` call the token (the Funambol ``validationKey``, 32 hex) is sent as
**both** the ``validationKey`` cookie **and** the ``?validationkey=`` query param
(memo § Token mechanism). Responses use the SAPI envelope — success
``{data, responsetime}`` / error ``{error{code,message,parameters,cause},
responsetime}`` — and an error body may arrive with HTTP 200, so the client
branches on ``data`` vs ``error`` rather than on status alone.

Retry policy (plan § api/client): automatic ``tenacity`` retry/backoff applies
**only to idempotent** requests (GET/HEAD). Non-idempotent mutations are never
blindly retried here; the service layer reconciles state before any replay.

Error mapping: transport failures → :class:`NetworkError`; HTTP 401/403 →
:class:`AuthError`; HTTP 429 → :class:`RateLimitedError`; a SAPI error envelope
is mapped by code/prefix to the typed taxonomy (unmapped → :class:`ServerError`,
carrying the raw SAPI code in ``detail``).
"""

from __future__ import annotations

import contextlib
import re
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import IO, Any

import httpx
from tenacity import (
    Retrying as _Retrying,
)
from tenacity import (
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from ..config import AppConfig
from ..errors import (
    AuthError,
    NetworkError,
    NotFoundError,
    O2CloudError,
    QuotaError,
    RateLimitedError,
    ServerError,
)
from ..logging import get_logger
from ..progress import ProgressCallback
from ..secrets import SecretStore

_log = get_logger()
_default_sleep: Callable[[float], None] = time.sleep

# Upload multipart part names — confirmed live against the real upload host:
# a "data" part carrying JSON metadata ({"data": {name, size, modificationdate, folderid?}})
# and a "file" part with the bytes.
UPLOAD_PART_FILE = "file"
UPLOAD_PART_METADATA = "data"

# Observed via live GET /sapi/system/information (`sapi.upload.max-size-in-mb = 4096`)
# and the web portal uploader (`acceptasynchronous=true` for large files).
MAX_UPLOAD_SIZE_BYTES = 4096 * 1024 * 1024  # 4 GiB
ASYNC_UPLOAD_THRESHOLD_BYTES = 50 * 1024 * 1024  # 50 MiB

_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+(?:\d+-\d+|\*)/(\d+)$", flags=re.IGNORECASE)


class BandwidthLimiter:
    """Thread-safe byte token-bucket limiter shared across concurrent transfers."""

    def __init__(
        self,
        bytes_per_sec: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._rate = float(bytes_per_sec) if bytes_per_sec > 0 else 0.0
        self._capacity = max(self._rate, 65536.0) if self._rate > 0 else 0.0
        self._tokens = self._capacity
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last: float | None = None

    @property
    def bytes_per_sec(self) -> int:
        return int(self._rate)

    def consume(self, nbytes: int) -> None:
        if self._rate <= 0 or nbytes <= 0:
            return
        wait = 0.0
        with self._lock:
            now = self._clock()
            if self._last is not None:
                elapsed = max(0.0, now - self._last)
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._last = now
            self._tokens -= float(nbytes)
            if self._tokens < 0:
                wait = -self._tokens / self._rate
        if wait > 0:
            self._sleep(wait)


class _ProgressReader:
    """Binary file wrapper reporting cumulative bytes read and enforcing bandwidth limits."""

    def __init__(
        self,
        fh: IO[bytes],
        total: int,
        callback: ProgressCallback | None = None,
        *,
        bw_limiter: BandwidthLimiter | None = None,
    ) -> None:
        self._fh = fh
        self._total = total
        self._callback = callback
        self._bw_limiter = bw_limiter
        self._read = 0
        if self._callback is not None:
            self._callback(0, total)

    def read(self, size: int = -1) -> bytes:
        read_size = size
        if self._bw_limiter is not None and self._bw_limiter.bytes_per_sec > 0:
            cap = max(8192, min(65536, self._bw_limiter.bytes_per_sec))
            read_size = cap if read_size < 0 else min(read_size, cap)
        chunk = self._fh.read(read_size)
        if chunk:
            if self._bw_limiter is not None:
                self._bw_limiter.consume(len(chunk))
            self._read += len(chunk)
            if self._callback is not None:
                self._callback(self._read, self._total)
        return chunk


def _parse_content_length(headers: httpx.Headers) -> int | None:
    raw = headers.get("content-length")
    if raw and raw.isdigit():
        return int(raw)
    return None


def _parse_content_range_total(headers: httpx.Headers) -> int | None:
    raw = headers.get("content-range")
    if not raw:
        return None
    match = _CONTENT_RANGE_TOTAL_RE.match(raw.strip())
    return int(match.group(1)) if match else None


# SAPI error-code → typed exception. Only the observed/likely codes are pinned;
# everything else falls through to a prefix rule then :class:`ServerError`.
_SAPI_CODE_MAP: dict[str, type[O2CloudError]] = {
    "MED-1000": NotFoundError,  # media not found / bad media request (memo)
    "MED-1001": NotFoundError,
}

# SAPI resource-prefix → typed exception (Funambol namespaces its codes by
# resource, e.g. ``SEC-*`` security, ``PRO-*`` profile, ``COM-*`` common).
_SAPI_PREFIX_MAP: dict[str, type[O2CloudError]] = {
    "SEC": AuthError,  # security / authorization
    "AUT": AuthError,
    "QUO": QuotaError,  # quota-related codes, if the backend emits them
}


def _map_sapi_error(
    code: str,
    message: str,
    *,
    parameters: Any = None,
    cause: Any = None,
) -> O2CloudError:
    """Map a SAPI error envelope to a typed :class:`O2CloudError`."""
    detail: dict[str, Any] = {"sapi_code": code}
    if cause:
        detail["sapi_cause"] = cause
    if parameters:
        detail["sapi_parameters"] = parameters

    exc_type: type[O2CloudError] | None = _SAPI_CODE_MAP.get(code)
    if exc_type is None and code:
        prefix = code.split("-", 1)[0].upper()
        exc_type = _SAPI_PREFIX_MAP.get(prefix)
    if exc_type is None:
        exc_type = ServerError
    return exc_type(message or f"SAPI error {code}", detail=detail)


class _RateLimiter:
    """Thread-safe minimum-interval throttle driven by ``request_rate_per_sec``."""

    def __init__(
        self,
        rate_per_sec: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._min_interval = (1.0 / rate_per_sec) if rate_per_sec > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last: float | None = None

    def acquire(self) -> None:
        if self._min_interval <= 0:
            return
        with self._lock:
            now = self._clock()
            if self._last is not None:
                wait = self._min_interval - (now - self._last)
                if wait > 0:
                    self._sleep(wait)
                    now = self._clock()
            self._last = now


class SapiClient:
    """Thin, injectable SAPI transport.

    The service layer receives an instance so the CLI stays thin and everything is
    unit-testable against ``respx``-mocked HTTP. Two ``httpx.Client``s are held:
    the SAPI client (``<base_url>/sapi``) and the dedicated upload-host client
    (``<upload_base_url>/sapi/upload``).
    """

    def __init__(
        self,
        config: AppConfig,
        secret_store: SecretStore,
        *,
        transport: httpx.BaseTransport | None = None,
        upload_transport: httpx.BaseTransport | None = None,
        bwlimit_bytes_per_sec: int | None = None,
        _clock: Callable[[], float] = time.monotonic,
        _sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self.secrets = secret_store
        self._sapi_base = config.base_url.rstrip("/") + "/sapi"
        self._upload_url = config.upload_base_url.rstrip("/") + "/sapi/upload"
        self._clock = _clock
        self._sleep_fn = _sleep if _sleep is not None else _default_sleep
        self._limiter = _RateLimiter(
            config.request_rate_per_sec,
            clock=_clock,
            sleep=self._sleep_fn,
        )
        self._bw_limiter: BandwidthLimiter | None = (
            BandwidthLimiter(bwlimit_bytes_per_sec, clock=_clock, sleep=self._sleep_fn)
            if bwlimit_bytes_per_sec and bwlimit_bytes_per_sec > 0
            else None
        )
        self._cookie_lock = threading.Lock()
        # HTTP/2 is intentionally OFF: the ``h2`` extra is not a hard dependency,
        # and SAPI is served fine over HTTP/1.1. Flip on once ``httpx[http2]`` is
        # pinned if connection multiplexing becomes worthwhile.
        self._client = httpx.Client(
            base_url=self._sapi_base,
            headers=self._default_headers(),
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=transport,
        )
        self._upload_client = httpx.Client(
            headers=self._default_headers(),
            timeout=httpx.Timeout(300.0, connect=10.0),
            transport=upload_transport,
        )

    def set_bandwidth_limit(self, bytes_per_sec: int | None) -> None:
        """Enable or clear shared byte-throughput throttling on transfers."""
        if bytes_per_sec is None or bytes_per_sec <= 0:
            self._bw_limiter = None
        else:
            self._bw_limiter = BandwidthLimiter(
                bytes_per_sec, clock=self._clock, sleep=self._sleep_fn
            )

    # --- headers / auth ---------------------------------------------------
    def _device_id_header(self) -> str:
        raw = self.config.device_id.strip() or "o2cloudcli"
        return raw if raw.startswith("web-") else f"web-{raw}"

    def _default_headers(self) -> dict[str, str]:
        return {"User-Agent": self.config.user_agent, "Accept": "application/json"}

    def validation_key(self) -> str:
        """Return the stored ``validationKey`` or raise :class:`AuthError`.

        The token is the sole auth credential; its absence is an auth failure so
        every endpoint returns the auth envelope + exit 2 when not logged in.
        """
        token = self.secrets.token
        if not token:
            raise AuthError(
                "not authenticated — run 'o2cloud login' or set O2CLOUD_TOKEN",
                detail={"hint": "validationKey missing"},
            )
        return token

    def _auth_params(self, params: dict[str, Any] | None) -> dict[str, Any]:
        merged = dict(params or {})
        merged["validationkey"] = self.validation_key()
        return merged

    def _session_cookies(self) -> dict[str, str]:
        """Parse the stored Cookie header into name=value pairs.

        O2's SAPI needs the ``JSESSIONID`` session cookie (httpOnly) in addition
        to ``validationKey``; the token alone returns 401. The full cookie header
        captured at login is replayed here. Falls back to just ``validationKey``.
        """
        raw = self.secrets.cookie
        pairs: dict[str, str] = {}
        if raw:
            for part in raw.split(";"):
                part = part.strip()
                if "=" in part:
                    name, value = part.split("=", 1)
                    if name.strip():
                        pairs[name.strip()] = value.strip()
        pairs.setdefault("validationKey", self.validation_key())
        return pairs

    def _apply_session_cookies(self, client: httpx.Client) -> None:
        """Set the stored session cookies on *client*'s jar (thread-safe)."""
        cookies = self._session_cookies()
        with self._cookie_lock:
            for name, value in cookies.items():
                client.cookies.set(name, value)

    # --- envelope handling ------------------------------------------------
    @staticmethod
    def _parse_envelope(response: httpx.Response) -> dict[str, Any]:
        """Return the ``data`` object, raising a typed error for an error body.

        Branches on ``data`` vs ``error`` (SAPI may return an error with HTTP
        200). HTTP transport statuses are mapped first so a 401/403/429 is typed
        even when the body is not the usual envelope.
        """
        status = response.status_code
        if status in (401, 403):
            raise AuthError(
                "SAPI rejected the session (re-authenticate with 'o2cloud login')",
                detail={"http_status": status},
            )
        if status == 429:
            raise RateLimitedError(
                "rate limited by SAPI (HTTP 429)", detail={"http_status": status}
            )

        # Confirmed live: some SAPI mutations (e.g. folder?action=delete) return
        # HTTP 200 with an empty body on success.
        if 200 <= status < 300 and not response.content.strip():
            return {}

        try:
            payload: Any = response.json()
        except ValueError:
            # Non-JSON (e.g. an SPA HTML shell) — treat 5xx as transient network,
            # everything else as an opaque server error.
            if status >= 500:
                raise NetworkError(
                    f"SAPI returned a non-JSON {status} response",
                    detail={"http_status": status},
                ) from None
            raise ServerError(
                "SAPI returned a non-JSON response",
                detail={"http_status": status},
            ) from None

        if isinstance(payload, dict) and "error" in payload and payload["error"]:
            err = payload["error"]
            raise _map_sapi_error(
                str(err.get("code", "")),
                str(err.get("message", "")),
                parameters=err.get("parameters"),
                cause=err.get("cause"),
            )

        if status >= 500:
            raise NetworkError(f"SAPI server error (HTTP {status})", detail={"http_status": status})
        if isinstance(payload, dict) and "data" in payload:
            data = payload["data"]
            return data if isinstance(data, dict) else {"value": data}
        # A bare object without the envelope (some actions return the object
        # directly, e.g. the upload host); hand it back verbatim.
        return payload if isinstance(payload, dict) else {"value": payload}

    # --- core request -----------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        form_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        """Perform a SAPI request and return the parsed ``data`` object.

        ``idempotent`` defaults to ``True`` for GET/HEAD (which are retried on a
        transient transport/5xx failure) and ``False`` otherwise (no blind
        replay). The ``validationkey`` query param and ``validationKey`` cookie
        are attached automatically.
        """
        if idempotent is None:
            idempotent = method.upper() in ("GET", "HEAD")

        def _do() -> dict[str, Any]:
            # Replay the full session cookie jar (JSESSIONID + validationKey + …);
            # set on the client (not per-request, which httpx deprecates).
            self._apply_session_cookies(self._client)
            self._limiter.acquire()
            _log.debug("SAPI %s %s action=%s", method, path, (params or {}).get("action", "-"))
            try:
                response = self._client.request(
                    method,
                    path,
                    params=self._auth_params(params),
                    json=json_body,
                    data=form_data,
                    headers=headers,
                )
            except httpx.TransportError as exc:
                raise NetworkError(
                    f"transport error talking to SAPI: {exc}",
                    detail={"path": path},
                ) from exc
            return self._parse_envelope(response)

        if not idempotent:
            return _do()

        retryer = _Retrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=0.5, max=4.0),
            retry=retry_if_exception_type((NetworkError, RateLimitedError)),
            reraise=True,
        )
        return retryer(_do)

    def get(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("GET", path, params=params)

    def post(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        form_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            path,
            params=params,
            json_body=json_body,
            form_data=form_data,
            headers=headers,
            idempotent=idempotent,
        )

    # --- upload host ------------------------------------------------------
    def upload_save(
        self,
        source: Path,
        *,
        remote_name: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        on_progress: ProgressCallback | None = None,
        max_size_bytes: int | None = MAX_UPLOAD_SIZE_BYTES,
    ) -> dict[str, Any]:
        """POST a file to the dedicated upload host (``action=save``).

        Multipart ``FormData`` (confirmed live against the upload host and the web
        portal bundle): a ``data`` part carrying JSON
        ``{"data": {name, size, modificationdate, folderid?}}`` and a ``file`` part
        with the bytes, ``X-deviceid: web-<id>``, ``Origin``/``Referer`` headers.
        Files larger than :data:`ASYNC_UPLOAD_THRESHOLD_BYTES` pass
        ``acceptasynchronous=true`` (matching the web uploader). Enforces SAPI's
        single-file limit (:data:`MAX_UPLOAD_SIZE_BYTES`, 4 GiB) before sending bytes.
        Returns ``{success, id, etag, status, type}``.
        """
        name = remote_name or source.name
        stat = source.stat()
        size = stat.st_size
        if max_size_bytes is not None and size > max_size_bytes:
            raise QuotaError(
                f"file {name!r} ({size} bytes) exceeds SAPI single-file upload limit "
                f"({max_size_bytes} bytes)",
                detail={"name": name, "size": size, "max_size_bytes": max_size_bytes},
            )
        # SAPI expects the compact UTC form "YYYYMMDDThhmmssZ" (confirmed live:
        # epoch-ms is rejected with COM-1008 on modificationdate/creationdate).
        ts = datetime.fromtimestamp(stat.st_mtime, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        origin = self.config.base_url.rstrip("/")
        headers = {
            "X-deviceid": self._device_id_header(),
            "Origin": origin,
            "Referer": origin + "/",
        }
        # Metadata JSON is wrapped in a "data" key (confirmed from real traffic).
        inner: dict[str, Any] = {
            "name": name,
            "size": size,
            "modificationdate": ts,
            "creationdate": ts,
        }
        if extra_metadata:
            inner.update(extra_metadata)

        params: dict[str, Any] = {"action": "save", "validationkey": self.validation_key()}
        if size > ASYNC_UPLOAD_THRESHOLD_BYTES:
            params["acceptasynchronous"] = "true"

        self._apply_session_cookies(self._upload_client)
        self._limiter.acquire()
        _log.debug("SAPI upload %s (%d bytes)", name, size)
        try:
            with source.open("rb") as fh:
                reader: Any = (
                    _ProgressReader(fh, size, on_progress, bw_limiter=self._bw_limiter)
                    if (on_progress is not None or self._bw_limiter is not None)
                    else fh
                )
                files = {UPLOAD_PART_FILE: (name, reader, "application/octet-stream")}
                data = {UPLOAD_PART_METADATA: _json_dumps({"data": inner})}
                response = self._upload_client.post(
                    self._upload_url,
                    params=params,
                    files=files,
                    data=data,
                    headers=headers,
                )
        except httpx.TransportError as exc:
            raise NetworkError(
                f"transport error during upload: {exc}", detail={"name": name}
            ) from exc
        return self._parse_envelope(response)

    # --- content download -------------------------------------------------
    @staticmethod
    def _safe_url(url: str) -> str:
        """Strip query string (tokens/signatures live there) before surfacing a URL."""
        return str(httpx.URL(url).copy_with(query=None))

    def resolve_download_url(self, url: str) -> str:
        """Turn a host-relative SAPI download path into an absolute URL."""
        return self._resolve_download_url(url)

    def _resolve_download_url(self, url: str) -> str:
        if url.startswith("/"):
            return self.config.base_url.rstrip("/") + url
        return url

    @classmethod
    def _check_download_status(cls, status: int, url: str) -> None:
        """Map non-2xx download HTTP statuses to the typed error taxonomy."""
        if 200 <= status < 300:
            return
        safe = cls._safe_url(url)
        if status in (401, 403):
            raise AuthError(
                "SAPI rejected the download request (re-authenticate with 'o2cloud login')",
                detail={"http_status": status, "url": safe},
            )
        if status == 404:
            raise NotFoundError(
                "remote download URL not found",
                detail={"http_status": status, "url": safe},
            )
        if status == 429:
            raise RateLimitedError(
                "rate limited by SAPI (HTTP 429)",
                detail={"http_status": status, "url": safe},
            )
        if status >= 500:
            raise NetworkError(
                f"SAPI server error during download (HTTP {status})",
                detail={"http_status": status, "url": safe},
            )
        raise ServerError(
            f"unexpected HTTP {status} during download",
            detail={"http_status": status, "url": safe},
        )

    def get_bytes(self, url: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
        """GET a URL, validate HTTP 2xx, and return the raw response."""
        self._limiter.acquire()
        _log.debug("SAPI GET bytes %s", self._safe_url(url))
        try:
            response = self._client.get(url, headers=headers, follow_redirects=True)
        except httpx.TransportError as exc:
            raise NetworkError(
                f"transport error downloading content: {exc}",
                detail={"url": self._safe_url(url)},
            ) from exc
        self._check_download_status(response.status_code, url)
        return response

    def download_url(self, url: str) -> httpx.Response:
        """Download a media item's ``url`` field (the direct download link).

        Confirmed live: the media-detail ``url`` is a **host-relative signed path**
        like ``/sapi/download/file?action=get&k=<signature>&node=<n>``. The ``k``
        token self-authenticates the request. It MUST be made absolute against the
        SAPI origin — passing the relative ``/sapi/...`` path to the base-url client
        makes httpx concatenate the base path (``/sapi``) and hit
        ``/sapi/sapi/...``, which the server answers with the SPA shell (HTML).
        """
        resolved = self._resolve_download_url(url)
        self._apply_session_cookies(self._client)
        return self.get_bytes(resolved)

    def stream_download_to(
        self,
        url: str,
        out: IO[bytes],
        *,
        chunk_size: int = 65536,
    ) -> int:
        """Stream a media item's ``url`` directly to binary stream *out* (for ``cat``)."""
        resolved = self._resolve_download_url(url)
        self._apply_session_cookies(self._client)
        self._limiter.acquire()
        _log.debug("SAPI stream cat %s", self._safe_url(resolved))
        written = 0
        try:
            with self._client.stream("GET", resolved, follow_redirects=True) as response:
                self._check_download_status(response.status_code, resolved)
                for chunk in response.iter_bytes(chunk_size=chunk_size):
                    if chunk:
                        if self._bw_limiter is not None:
                            self._bw_limiter.consume(len(chunk))
                        out.write(chunk)
                        written += len(chunk)
            out.flush()
        except httpx.HTTPError as exc:
            raise NetworkError(
                f"transport error downloading {self._safe_url(resolved)}: {exc}",
                detail={"url": self._safe_url(resolved)},
            ) from exc
        return written

    def stream_download_url(
        self,
        url: str,
        dest: Path,
        *,
        chunk_size: int = 65536,
        resume: bool = False,
        etag: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> int:
        """Stream a media item's ``url`` to *dest* via a temp file + atomic replace.

        Validates HTTP 2xx before writing and streams in chunks to avoid full-file
        RAM buffering. When ``resume=True``, keeps a deterministic sidecar ``.part``
        file, sends ``Range: bytes=<offset>-`` (plus ``If-Range: <etag>`` when given),
        appends on HTTP 206 (or restarts cleanly on HTTP 200), and preserves the
        ``.part`` file on mid-stream interruption so a retry continues where it stopped.
        Returns total bytes present in the finalized file.
        """
        resolved = self._resolve_download_url(url)
        self._apply_session_cookies(self._client)
        self._limiter.acquire()
        _log.debug(
            "SAPI stream download %s -> %s (resume=%s)", self._safe_url(resolved), dest, resume
        )
        dest.parent.mkdir(parents=True, exist_ok=True)

        if resume:
            return self._stream_resumable(
                resolved,
                dest,
                chunk_size=chunk_size,
                etag=etag,
                on_progress=on_progress,
            )

        tmp_path: Path | None = None
        written = 0
        try:
            with self._client.stream("GET", resolved, follow_redirects=True) as response:
                self._check_download_status(response.status_code, resolved)
                total = _parse_content_length(response.headers)
                if on_progress is not None:
                    on_progress(0, total)
                with tempfile.NamedTemporaryFile(
                    dir=dest.parent, prefix=".o2cloud-", suffix=".part", delete=False
                ) as tmp:
                    tmp_path = Path(tmp.name)
                    for chunk in response.iter_bytes(chunk_size=chunk_size):
                        if chunk:
                            if self._bw_limiter is not None:
                                self._bw_limiter.consume(len(chunk))
                            tmp.write(chunk)
                            written += len(chunk)
                            if on_progress is not None:
                                on_progress(written, total)
            if tmp_path is not None:
                tmp_path.replace(dest)
            return written
        except httpx.TransportError as exc:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise NetworkError(
                f"transport error downloading content: {exc}",
                detail={"url": self._safe_url(resolved)},
            ) from exc
        except BaseException:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise

    def _stream_resumable(
        self,
        resolved: str,
        dest: Path,
        *,
        chunk_size: int,
        etag: str | None,
        on_progress: ProgressCallback | None,
    ) -> int:
        part_path = dest.with_name(f".{dest.name}.o2cloud.part")
        existing = part_path.stat().st_size if part_path.exists() else 0
        req_headers: dict[str, str] = {}
        if existing > 0:
            req_headers["Range"] = f"bytes={existing}-"
            if etag:
                req_headers["If-Range"] = etag

        try:
            with self._client.stream(
                "GET", resolved, headers=req_headers or None, follow_redirects=True
            ) as response:
                if response.status_code == 416 and existing > 0:
                    range_total = _parse_content_range_total(response.headers)
                    if range_total is not None and range_total == existing:
                        if on_progress is not None:
                            on_progress(existing, existing)
                        part_path.replace(dest)
                        return existing
                    with contextlib.suppress(OSError):
                        part_path.unlink()
                    return self._stream_resumable(
                        resolved,
                        dest,
                        chunk_size=chunk_size,
                        etag=etag,
                        on_progress=on_progress,
                    )

                self._check_download_status(response.status_code, resolved)
                is_partial = response.status_code == 206 and existing > 0
                mode = "ab" if is_partial else "wb"
                written = existing if is_partial else 0
                content_len = _parse_content_length(response.headers)
                total = _parse_content_range_total(response.headers) or (
                    (written + content_len) if content_len is not None else None
                )
                if on_progress is not None:
                    on_progress(written, total)
                with part_path.open(mode) as fh:
                    for chunk in response.iter_bytes(chunk_size=chunk_size):
                        if chunk:
                            if self._bw_limiter is not None:
                                self._bw_limiter.consume(len(chunk))
                            fh.write(chunk)
                            written += len(chunk)
                            if on_progress is not None:
                                on_progress(written, total)
            part_path.replace(dest)
            return written
        except httpx.TransportError as exc:
            # Keep part_path on transport failure so a subsequent --resume continues.
            raise NetworkError(
                f"transport error downloading content: {exc}",
                detail={"url": self._safe_url(resolved)},
            ) from exc

    # --- lifecycle --------------------------------------------------------
    def close(self) -> None:
        self._client.close()
        self._upload_client.close()

    def __enter__(self) -> SapiClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def _json_dumps(value: dict[str, Any]) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


__all__ = [
    "SapiClient",
    "BandwidthLimiter",
    "UPLOAD_PART_FILE",
    "UPLOAD_PART_METADATA",
    "MAX_UPLOAD_SIZE_BYTES",
    "ASYNC_UPLOAD_THRESHOLD_BYTES",
]
