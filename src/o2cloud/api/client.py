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
import errno
import hashlib
import ipaddress
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import IO, Any
from urllib.parse import urljoin, urlsplit

import httpx
from tenacity import (
    Retrying as _Retrying,
)
from tenacity import (
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from ..config import AppConfig, validate_https_url
from ..errors import (
    AuthError,
    NetworkError,
    NotFoundError,
    O2CloudError,
    QuotaError,
    RateLimitedError,
    ServerError,
    UsageError,
)
from ..logging import get_logger, redact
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
MAX_DOWNLOAD_REDIRECTS = 3

_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+(?:\d+-\d+|\*)/(\d+)$", flags=re.IGNORECASE)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _is_disallowed_ip_or_local_host(hostname: str) -> bool:
    """Return True if *hostname* is localhost/local or a private/loopback/link-local/reserved IP."""
    h = hostname.strip().lower().rstrip(".")
    if (
        not h
        or h == "localhost"
        or h.endswith(".localhost")
        or h.endswith(".local")
        or h.endswith(".internal")
    ):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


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


_CONTENT_RANGE_FULL_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def _parse_content_range(headers: httpx.Headers) -> tuple[int, int, int | None] | None:
    """Parse ``Content-Range: bytes start-end/total`` into ``(start, end, total)``."""
    raw = headers.get("content-range")
    if not raw:
        return None
    match = _CONTENT_RANGE_FULL_RE.match(raw.strip())
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total = int(match.group(3)) if match.group(3) != "*" else None
    if end < start or (total is not None and end >= total):
        return None
    return start, end, total


def _norm_etag(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip()
    if v.startswith("W/"):
        v = v[2:].strip()
    return v.strip('"')


def _etags_match(a: str | None, b: str | None) -> bool:
    na, nb = _norm_etag(a), _norm_etag(b)
    if na is None or nb is None:
        return True
    return na == nb


def _part_meta_path(dest: Path) -> Path:
    return dest.with_name(f".{dest.name}.o2cloud.part.meta.json")


def _read_part_meta(meta_path: Path) -> dict[str, Any] | None:
    if not meta_path.exists():
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_part_meta(meta_path: Path, payload: dict[str, Any]) -> None:
    if meta_path.is_symlink():
        raise UsageError(f"refusing to write download metadata through symlink: {meta_path}")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(meta_path.parent),
        prefix=f".{meta_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps(payload, indent=2).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o600)
        os.replace(tmp_path, meta_path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _open_part_nofollow(part_path: Path, mode: str) -> IO[bytes]:
    """Open *part_path* for resumable writing without following symlinks."""
    if part_path.is_symlink():
        raise UsageError(f"refusing to write resumable part through symlink: {part_path}")
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "ab" else os.O_TRUNC)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(part_path), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UsageError(
                f"refusing to write resumable part through symlink: {part_path}"
            ) from exc
        raise
    return os.fdopen(fd, mode)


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
        allowed_download_hosts: Sequence[str] | None = None,
        _clock: Callable[[], float] = time.monotonic,
        _sleep: Callable[[float], None] | None = None,
    ) -> None:
        validate_https_url(config.base_url, field_name="base_url")
        validate_https_url(config.upload_base_url, field_name="upload_base_url")
        self.config = config
        self.secrets = secret_store
        self._sapi_base = config.base_url.rstrip("/") + "/sapi"
        self._upload_url = config.upload_base_url.rstrip("/") + "/sapi/upload"
        self._extra_download_hosts: frozenset[str] = frozenset(
            h.strip().lower().rstrip(".") for h in (allowed_download_hosts or ()) if h.strip()
        )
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

    def set_shared_bandwidth_limiter(self, limiter: BandwidthLimiter | None) -> None:
        """Attach an existing process-wide :class:`BandwidthLimiter` instance."""
        self._bw_limiter = limiter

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

    def _host_for_client(self, client: httpx.Client) -> str | None:
        base = (
            self.config.upload_base_url if client is self._upload_client else self.config.base_url
        )
        return urlsplit(base).hostname

    def _apply_session_cookies(self, client: httpx.Client, *, host: str | None = None) -> None:
        """Set stored session cookies scoped to the explicit SAPI host with Secure=True (P0-05)."""
        cookies = self._session_cookies()
        domain = host or self._host_for_client(client)
        base_url = (
            self.config.upload_base_url if client is self._upload_client else self.config.base_url
        )
        is_secure = urlsplit(base_url).scheme.lower() == "https"
        with self._cookie_lock:
            for name, value in cookies.items():
                if domain:
                    client.cookies.set(name, value, domain=domain)
                else:
                    client.cookies.set(name, value)
            if is_secure:
                for ck in client.cookies.jar:
                    if ck.name in cookies and (not domain or ck.domain == domain):
                        ck.secure = True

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
            if isinstance(err, dict):
                raise _map_sapi_error(
                    str(err.get("code", "")),
                    str(err.get("message", "")),
                    parameters=err.get("parameters"),
                    cause=err.get("cause"),
                )
            if status >= 500:
                raise NetworkError(
                    f"SAPI server error (HTTP {status}): {err}",
                    detail={"http_status": status},
                )
            raise ServerError(f"SAPI error: {err}", detail={"http_status": status})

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
                    f"transport error talking to SAPI: {redact(str(exc))}",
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
                f"transport error during upload: {redact(str(exc))}", detail={"name": name}
            ) from exc
        return self._parse_envelope(response)

    # --- content download -------------------------------------------------
    @staticmethod
    def _safe_url(url: str) -> str:
        """Strip query string (tokens/signatures live there) before surfacing a URL."""
        return str(httpx.URL(url).copy_with(query=None))

    def resolve_download_url(self, url: str) -> str:
        """Turn a host-relative SAPI download path into a validated absolute HTTPS URL."""
        return self._resolve_download_url(url)

    def _is_allowed_download_host(self, hostname: str) -> bool:
        h = hostname.strip().lower().rstrip(".")
        if _is_disallowed_ip_or_local_host(h):
            return False
        base_host = (urlsplit(self.config.base_url).hostname or "").strip().lower().rstrip(".")
        upload_host = (
            (urlsplit(self.config.upload_base_url).hostname or "").strip().lower().rstrip(".")
        )
        if h in {base_host, upload_host} or h in self._extra_download_hosts:
            return True
        # Allow sibling subdomains under the registrable parent of base_url (e.g. *.o2online.es).
        parts = base_host.split(".")
        if len(parts) >= 3:
            parent = ".".join(parts[1:])
            if h == parent or h.endswith("." + parent):
                return True
        elif len(parts) == 2:
            if h.endswith("." + base_host):
                return True
        return False

    def _validate_download_url(self, url: str) -> str:
        """Reject non-HTTPS, private/loopback/link-local IPs, and off-origin download URLs."""
        cleaned = url.strip()
        if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
            raise UsageError("invalid download URL")
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise NetworkError(
                f"refusing non-HTTPS download URL (scheme={parsed.scheme!r})",
                detail={"url": self._safe_url(cleaned)},
            )
        if parsed.username is not None or parsed.password is not None:
            raise NetworkError(
                "refusing download URL with embedded credentials",
                detail={"url": self._safe_url(cleaned)},
            )
        if not self._is_allowed_download_host(parsed.hostname):
            raise NetworkError(
                f"refusing download URL targeting disallowed host {parsed.hostname!r}",
                detail={"host": parsed.hostname, "url": self._safe_url(cleaned)},
            )
        return cleaned

    def _resolve_download_url(self, url: str) -> str:
        if url.startswith("//"):
            raise NetworkError(
                "refusing protocol-relative download URL",
                detail={"url": self._safe_url(url)},
            )
        resolved = self.config.base_url.rstrip("/") + url if url.startswith("/") else url
        return self._validate_download_url(resolved)

    def _send_download_request(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        max_redirects: int = MAX_DOWNLOAD_REDIRECTS,
    ) -> httpx.Response:
        """Issue a GET download request following at most *max_redirects* validated HTTPS hops."""
        current_url = self._validate_download_url(url)
        base_host = (urlsplit(self.config.base_url).hostname or "").strip().lower().rstrip(".")
        for hop in range(max_redirects + 1):
            hop_host = (urlsplit(current_url).hostname or "").strip().lower().rstrip(".")
            hop_headers = dict(headers) if headers else {}
            if hop_host == base_host:
                self._apply_session_cookies(self._client)
                req = self._client.build_request("GET", current_url, headers=hop_headers or None)
            else:
                hop_headers = {k: v for k, v in hop_headers.items() if k.lower() != "cookie"}
                req = self._client.build_request("GET", current_url, headers=hop_headers or None)
                req.headers.pop("cookie", None)
            response = self._client.send(req, stream=stream, follow_redirects=False)
            if response.status_code in _REDIRECT_STATUSES:
                loc = response.headers.get("location")
                response.close()
                if hop >= max_redirects:
                    raise NetworkError(
                        f"too many redirects during download (max {max_redirects})",
                        detail={"max_redirects": max_redirects, "url": self._safe_url(current_url)},
                    )
                if not loc:
                    raise NetworkError(
                        "redirect response missing Location header",
                        detail={"url": self._safe_url(current_url)},
                    )
                current_url = self._validate_download_url(urljoin(current_url, loc.strip()))
                continue
            return response
        raise NetworkError("redirect handling exceeded limit")  # pragma: no cover

    @contextlib.contextmanager
    def _stream_download_response(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> Iterator[httpx.Response]:
        response = self._send_download_request(url, headers=headers, stream=True)
        try:
            yield response
        finally:
            response.close()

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
        validated = self._resolve_download_url(url)
        self._limiter.acquire()
        _log.debug("SAPI GET bytes %s", self._safe_url(validated))
        try:
            response = self._send_download_request(validated, headers=headers, stream=False)
        except httpx.TransportError as exc:
            raise NetworkError(
                f"transport error downloading content: {redact(str(exc))}",
                detail={"url": self._safe_url(validated)},
            ) from exc
        self._check_download_status(response.status_code, validated)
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
            with self._stream_download_response(resolved) as response:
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
                f"transport error downloading {self._safe_url(resolved)}: {redact(str(exc))}",
                detail={"url": self._safe_url(resolved)},
            ) from exc
        return written

    @contextlib.contextmanager
    def open_download_stream(
        self,
        url: str,
        *,
        range_header: str | None = None,
        chunk_size: int = 65536,
    ) -> Iterator[tuple[int, dict[str, str], Iterator[bytes]]]:
        """Open a true streaming upstream GET (forwarding optional ``Range``) without buffering."""
        resolved = self._resolve_download_url(url)
        self._apply_session_cookies(self._client)
        self._limiter.acquire()
        req_headers = {"Range": range_header} if range_header else None
        _log.debug("SAPI open_download_stream %s range=%s", self._safe_url(resolved), range_header)
        try:
            with self._stream_download_response(resolved, headers=req_headers) as response:
                if response.status_code == 416:
                    hdrs = {k.lower(): v for k, v in response.headers.items()}
                    yield 416, hdrs, iter(())
                    return
                self._check_download_status(response.status_code, resolved)
                hdrs = {k.lower(): v for k, v in response.headers.items()}

                def _chunks() -> Iterator[bytes]:
                    for chunk in response.iter_bytes(chunk_size=chunk_size):
                        if chunk:
                            if self._bw_limiter is not None:
                                self._bw_limiter.consume(len(chunk))
                            yield chunk

                yield response.status_code, hdrs, _chunks()
        except httpx.HTTPError as exc:
            raise NetworkError(
                f"transport error streaming {self._safe_url(resolved)}: {redact(str(exc))}",
                detail={"url": self._safe_url(resolved)},
            ) from exc

    def stream_sha256_url(
        self,
        url: str,
        *,
        chunk_size: int = 65536,
        max_bytes: int | None = None,
    ) -> tuple[str, int]:
        """Stream a media item's ``url`` and return ``(sha256_hex, byte_count)``."""
        resolved = self._resolve_download_url(url)
        self._apply_session_cookies(self._client)
        self._limiter.acquire()
        _log.debug("SAPI stream sha256 %s", self._safe_url(resolved))
        digest = hashlib.sha256()
        total = 0
        try:
            with self._stream_download_response(resolved) as response:
                self._check_download_status(response.status_code, resolved)
                for chunk in response.iter_bytes(chunk_size=chunk_size):
                    if chunk:
                        if self._bw_limiter is not None:
                            self._bw_limiter.consume(len(chunk))
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            raise QuotaError(
                                f"remote content exceeds verification limit ({max_bytes} bytes)",
                                detail={"max_bytes": max_bytes},
                            )
                        digest.update(chunk)
        except httpx.HTTPError as exc:
            raise NetworkError(
                f"transport error hashing {self._safe_url(resolved)}: {redact(str(exc))}",
                detail={"url": self._safe_url(resolved)},
            ) from exc
        return digest.hexdigest(), total

    def stream_download_url(
        self,
        url: str,
        dest: Path,
        *,
        chunk_size: int = 65536,
        resume: bool = False,
        etag: str | None = None,
        item_id: str | None = None,
        expected_size: int | None = None,
        origin: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> int:
        """Stream a media item's ``url`` to *dest* via a temp file + atomic replace.

        Validates HTTP 2xx, response completeness, and (when ``resume=True``)
        persisted sidecar identity metadata (``origin``, ``item_id``, ``etag``,
        ``expected_size``), HTTP ``Content-Range``, and version consistency before
        atomically publishing *dest*. Preserves any existing *dest* on failure.
        """
        resolved = self._resolve_download_url(url)
        self._apply_session_cookies(self._client)
        self._limiter.acquire()
        _log.debug(
            "SAPI stream download %s -> %s (resume=%s)", self._safe_url(resolved), dest, resume
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink():
            raise UsageError(f"refusing to overwrite symlink download target: {dest}")

        if resume:
            return self._stream_resumable(
                resolved,
                dest,
                chunk_size=chunk_size,
                etag=etag,
                item_id=item_id,
                expected_size=expected_size,
                origin=origin or self.config.base_url,
                on_progress=on_progress,
            )

        tmp_path: Path | None = None
        written = 0
        try:
            with self._stream_download_response(resolved) as response:
                self._check_download_status(response.status_code, resolved)
                total = _parse_content_length(response.headers)
                if on_progress is not None:
                    on_progress(0, total if total is not None else expected_size)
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
                                on_progress(written, total if total is not None else expected_size)
            if total is not None and written != total:
                raise NetworkError(
                    f"incomplete download: received {written} of {total} bytes",
                    detail={"written": written, "expected": total},
                )
            if expected_size is not None and written != expected_size:
                raise NetworkError(
                    f"download size mismatch: received {written} bytes, expected {expected_size}",
                    detail={"written": written, "expected": expected_size},
                )
            if tmp_path is not None:
                tmp_path.replace(dest)
            return written
        except httpx.TransportError as exc:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise NetworkError(
                f"transport error downloading content: {redact(str(exc))}",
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
        item_id: str | None,
        expected_size: int | None,
        origin: str | None,
        on_progress: ProgressCallback | None,
        _restarts: int = 0,
    ) -> int:
        part_path = dest.with_name(f".{dest.name}.o2cloud.part")
        meta_path = _part_meta_path(dest)
        if part_path.is_symlink() or meta_path.is_symlink() or dest.is_symlink():
            raise UsageError(f"refusing to write resumable download through symlink: {part_path}")
        existing = part_path.stat().st_size if part_path.exists() else 0
        meta_verified = False

        if existing > 0:
            meta = _read_part_meta(meta_path)
            if meta is not None:
                id_ok = item_id is None or meta.get("item_id") == item_id
                origin_ok = origin is None or meta.get("origin") == origin
                etag_ok = _etags_match(meta.get("etag"), etag)
                size_ok = (
                    expected_size is None
                    or meta.get("expected_size") is None
                    or meta.get("expected_size") == expected_size
                )
                if id_ok and origin_ok and etag_ok and size_ok:
                    meta_verified = True
                else:
                    # Identity or version changed -> discard stale partial safely.
                    with contextlib.suppress(OSError):
                        part_path.unlink()
                    with contextlib.suppress(OSError):
                        meta_path.unlink()
                    existing = 0
            elif item_id is not None:
                # Orphan partial without identity sidecar cannot be trusted for an item_id.
                with contextlib.suppress(OSError):
                    part_path.unlink()
                existing = 0

        if expected_size is not None and existing > expected_size:
            with contextlib.suppress(OSError):
                part_path.unlink()
            with contextlib.suppress(OSError):
                meta_path.unlink()
            existing = 0
            meta_verified = False

        def _persist_meta(bytes_so_far: int) -> None:
            _write_part_meta(
                meta_path,
                {
                    "origin": origin,
                    "item_id": item_id,
                    "etag": _norm_etag(etag),
                    "dest": str(dest),
                    "expected_size": expected_size,
                    "bytes_written": bytes_so_far,
                },
            )

        def _restart_fresh() -> int:
            with contextlib.suppress(OSError):
                part_path.unlink()
            with contextlib.suppress(OSError):
                meta_path.unlink()
            if _restarts >= 1:
                raise NetworkError(
                    "resumable download failed verification after fresh restart",
                    detail={"url": self._safe_url(resolved)},
                )
            return self._stream_resumable(
                resolved,
                dest,
                chunk_size=chunk_size,
                etag=etag,
                item_id=item_id,
                expected_size=expected_size,
                origin=origin,
                on_progress=on_progress,
                _restarts=_restarts + 1,
            )

        req_headers: dict[str, str] = {}
        if existing > 0:
            req_headers["Range"] = f"bytes={existing}-"
            if etag:
                req_headers["If-Range"] = etag

        written = existing
        try:
            with self._stream_download_response(resolved, headers=req_headers or None) as response:
                resp_etag = response.headers.get("etag")
                if response.status_code == 416 and existing > 0:
                    range_total = _parse_content_range_total(response.headers)
                    can_finalize = (
                        range_total is not None
                        and range_total == existing
                        and (expected_size is None or range_total == expected_size)
                        and _etags_match(resp_etag, etag)
                        and (item_id is None or meta_verified)
                    )
                    if can_finalize:
                        if on_progress is not None:
                            on_progress(existing, existing)
                        part_path.replace(dest)
                        with contextlib.suppress(OSError):
                            meta_path.unlink()
                        return existing
                    return _restart_fresh()

                self._check_download_status(response.status_code, resolved)
                if not _etags_match(resp_etag, etag):
                    if existing > 0 and _restarts < 1:
                        return _restart_fresh()
                    raise NetworkError(
                        "remote object version (ETag) changed during download",
                        detail={"expected_etag": etag, "observed_etag": resp_etag},
                    )

                is_partial = response.status_code == 206 and existing > 0
                expected_chunk_len: int | None = None
                expected_total: int | None = expected_size
                if is_partial:
                    parsed_range = _parse_content_range(response.headers)
                    if parsed_range is None or parsed_range[0] != existing:
                        return _restart_fresh()
                    r_start, r_end, r_total = parsed_range
                    if (
                        expected_size is not None
                        and r_total is not None
                        and r_total != expected_size
                    ):
                        return _restart_fresh()
                    expected_chunk_len = r_end - r_start + 1
                    expected_total = r_total if r_total is not None else expected_total
                    mode = "ab"
                    written = existing
                else:
                    if response.status_code == 206:
                        return _restart_fresh()
                    mode = "wb"
                    written = 0
                    content_len = _parse_content_length(response.headers)
                    expected_chunk_len = content_len
                    if content_len is not None:
                        expected_total = content_len

                if on_progress is not None:
                    on_progress(written, expected_total)
                _persist_meta(written)
                received_this_req = 0
                with _open_part_nofollow(part_path, mode) as fh:
                    for chunk in response.iter_bytes(chunk_size=chunk_size):
                        if chunk:
                            if self._bw_limiter is not None:
                                self._bw_limiter.consume(len(chunk))
                            fh.write(chunk)
                            written += len(chunk)
                            received_this_req += len(chunk)
                            if on_progress is not None:
                                on_progress(written, expected_total)

                if expected_chunk_len is not None and received_this_req != expected_chunk_len:
                    _persist_meta(written)
                    raise NetworkError(
                        f"incomplete download segment: received {received_this_req} of "
                        f"{expected_chunk_len} bytes",
                        detail={"received": received_this_req, "expected": expected_chunk_len},
                    )
                if expected_total is not None and written != expected_total:
                    _persist_meta(written)
                    raise NetworkError(
                        f"incomplete download: have {written} of {expected_total} bytes",
                        detail={"written": written, "expected": expected_total},
                    )

            part_path.replace(dest)
            with contextlib.suppress(OSError):
                meta_path.unlink()
            return written
        except httpx.TransportError as exc:
            if part_path.exists():
                with contextlib.suppress(OSError):
                    _persist_meta(part_path.stat().st_size)
            raise NetworkError(
                f"transport error downloading content: {redact(str(exc))}",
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
