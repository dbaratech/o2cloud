"""Zero-dependency RFC 4918 local WebDAV bridge backed by :class:`O2CloudService` (P1-05).

Capability profile:
* ``read-supported`` (``--read-only``): ``OPTIONS``, ``PROPFIND``, ``GET``, ``HEAD``
  with streaming upstream reads, HTTP ``Range`` forwarding (or O(chunk) stream
  slicing fallback), ETag/conditional headers (``If-Match``/``If-None-Match``),
  and TTL directory caching.
* ``write-experimental`` (default / ``--read-write``): adds ``PUT`` (bounded-spool
  streaming body with ``max_body_bytes`` enforcement and ``201`` vs ``204`` status),
  ``MKCOL``, ``DELETE`` (soft-delete to trash), ``MOVE``, and ``COPY`` with
  same-authority ``Destination`` validation, ``Overwrite``/``Depth`` checks,
  process-wide shared ``BandwidthLimiter``, concurrency limit, and subtree cache
  invalidation. ``LOCK``/``UNLOCK``/``PROPPATCH`` are intentionally not advertised
  (WebDAV Class 1).
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import mimetypes
import shutil
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO

from .api.client import BandwidthLimiter
from .api.models import MediaItem
from .errors import (
    AuthError,
    ConflictError,
    NotFoundError,
    O2CloudError,
    QuotaError,
    RateLimitedError,
    UsageError,
)
from .logging import get_logger
from .paths import normalize_remote, remote_basename, remote_join, remote_parent
from .service import ConflictPolicy, O2CloudService

_log = get_logger()

_DAV_NS = "DAV:"
ET.register_namespace("D", _DAV_NS)

DEFAULT_MAX_BODY_BYTES = 256 * 1024 * 1024  # 256 MiB per PUT unless configured
DEFAULT_SPOOL_MEMORY_BYTES = 2 * 1024 * 1024  # spill PUT bodies > 2 MiB to disk
DEFAULT_MAX_CONCURRENT_TRANSFERS = 8
_STREAM_CHUNK_SIZE = 65536


@dataclass
class WebDavResponse:
    """HTTP response returned by :meth:`WebDavApp.handle`.

    When ``stream`` is non-None (streaming GET), callers MUST iterate it and invoke
    :meth:`close` in a ``finally`` block so upstream HTTP streams and services close
    cleanly even if the client disconnects mid-transfer.
    """

    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    stream: Iterator[bytes] | None = None
    _on_close: Callable[[], None] | None = field(default=None, repr=False)

    def close(self) -> None:
        if self._on_close is not None:
            cb = self._on_close
            self._on_close = None
            with contextlib.suppress(Exception):
                cb()


def _format_http_date(epoch_ms: int | None) -> str | None:
    if epoch_ms is None:
        return None
    try:
        dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return format_datetime(dt, usegmt=True)


def _encode_href(path: str, *, is_dir: bool) -> str:
    norm = normalize_remote(path)
    if norm == "/":
        return "/"
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in norm.split("/") if seg)
    return f"/{encoded}/" if is_dir else f"/{encoded}"


def _clean_dav_path(raw_path: str) -> str | None:
    """Decode a URL path and reject ``..`` traversal segments. Returns ``None`` if invalid."""
    parsed = urllib.parse.urlsplit(raw_path)
    unquoted = urllib.parse.unquote(parsed.path or "/")
    segments = [seg for seg in unquoted.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        return None
    return "/" + "/".join(segments) if segments else "/"


def _validate_same_authority(raw_dest: str, host_header: str | None) -> bool:
    """Verify RFC 4918 same-authority requirement when Destination is an absolute URI."""
    parsed = urllib.parse.urlsplit(raw_dest)
    if not parsed.scheme and not parsed.netloc:
        return True
    if not host_header:
        return True
    return parsed.netloc.lower() == host_header.strip().lower()


def _parse_single_range(header: str, total: int) -> tuple[int, int] | None:
    """Parse ``bytes=start-end`` into inclusive ``(start, end)`` or ``None`` if invalid."""
    text = header.strip()
    if not text.lower().startswith("bytes="):
        return None
    spec = text[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0 or total <= 0:
                return None
            return max(0, total - suffix), total - 1
        start = int(start_s)
        end = total - 1 if end_s == "" else int(end_s)
    except ValueError:
        return None
    if start < 0 or end < start or start >= total:
        return None
    return start, min(end, total - 1)


def _strip_etag(token: str) -> str:
    t = token.strip()
    if t.startswith("W/"):
        t = t[2:].strip()
    return t.strip('"')


def _etag_matches_header(header_val: str, current_etag: str | None) -> bool:
    """Evaluate RFC 9110 weak/strong ETag header list against *current_etag*."""
    items = [part.strip() for part in header_val.split(",") if part.strip()]
    if "*" in items:
        return current_etag is not None
    if current_etag is None:
        return False
    cur = _strip_etag(current_etag)
    return any(_strip_etag(tok) == cur for tok in items)


def _parse_propfind_body(body: bytes) -> tuple[str, set[str] | None]:
    """Parse optional PROPFIND XML body. Returns ``(mode, requested_localnames)``.

    ``mode`` is ``"allprop"``, ``"propname"``, or ``"prop"``. Raises ``ValueError``
    on malformed XML so the handler returns HTTP 400.
    """
    if not body or not body.strip():
        return "allprop", None
    root = ET.fromstring(body)
    for child in root:
        tag = child.tag.split("}", 1)[-1].lower()
        if tag == "propname":
            return "propname", None
        if tag == "allprop":
            return "allprop", None
        if tag == "prop":
            names = {el.tag.split("}", 1)[-1].lower() for el in child}
            return "prop", names
    return "allprop", None


def _build_multistatus_xml(
    entries: list[tuple[str, MediaItem]],
    *,
    mode: str = "allprop",
    requested_props: set[str] | None = None,
) -> bytes:
    root = ET.Element(f"{{{_DAV_NS}}}multistatus")
    known_file_props = {
        "displayname",
        "resourcetype",
        "getcontentlength",
        "getcontenttype",
        "getetag",
        "getlastmodified",
    }
    for path, item in entries:
        is_dir = item.mediatype == "folder"
        resp = ET.SubElement(root, f"{{{_DAV_NS}}}response")
        href = ET.SubElement(resp, f"{{{_DAV_NS}}}href")
        href.text = _encode_href(path, is_dir=is_dir)

        propstat = ET.SubElement(resp, f"{{{_DAV_NS}}}propstat")
        prop = ET.SubElement(propstat, f"{{{_DAV_NS}}}prop")

        def _want(prop_name: str) -> bool:
            if mode == "prop" and requested_props is not None:
                return prop_name in requested_props
            return True

        if _want("displayname"):
            display = ET.SubElement(prop, f"{{{_DAV_NS}}}displayname")
            if mode != "propname":
                display.text = "/" if path == "/" else (item.name or remote_basename(path))

        if _want("resourcetype"):
            rtype = ET.SubElement(prop, f"{{{_DAV_NS}}}resourcetype")
            if mode != "propname" and is_dir:
                ET.SubElement(rtype, f"{{{_DAV_NS}}}collection")

        if not is_dir:
            if _want("getcontentlength"):
                clen = ET.SubElement(prop, f"{{{_DAV_NS}}}getcontentlength")
                if mode != "propname":
                    clen.text = str(item.size or 0)
            ctype = item.contenttype or mimetypes.guess_type(item.name or path)[0]
            if ctype and _want("getcontenttype"):
                ct_el = ET.SubElement(prop, f"{{{_DAV_NS}}}getcontenttype")
                if mode != "propname":
                    ct_el.text = ctype

        if item.etag and _want("getetag"):
            etag_el = ET.SubElement(prop, f"{{{_DAV_NS}}}getetag")
            if mode != "propname":
                etag_el.text = f'"{item.etag}"'
        last_mod = _format_http_date(item.date)
        if last_mod and _want("getlastmodified"):
            lm_el = ET.SubElement(prop, f"{{{_DAV_NS}}}getlastmodified")
            if mode != "propname":
                lm_el.text = last_mod

        status_el = ET.SubElement(propstat, f"{{{_DAV_NS}}}status")
        status_el.text = "HTTP/1.1 200 OK"

        if mode == "prop" and requested_props is not None:
            missing = sorted(requested_props - known_file_props)
            if missing:
                miss_ps = ET.SubElement(resp, f"{{{_DAV_NS}}}propstat")
                miss_p = ET.SubElement(miss_ps, f"{{{_DAV_NS}}}prop")
                for m in missing:
                    ET.SubElement(miss_p, f"{{{_DAV_NS}}}{m}")
                miss_st = ET.SubElement(miss_ps, f"{{{_DAV_NS}}}status")
                miss_st.text = "HTTP/1.1 404 Not Found"

    payload: bytes = ET.tostring(root, encoding="utf-8")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + payload


def _slice_chunk_stream(chunks: Iterator[bytes], start: int, end: int) -> Iterator[bytes]:
    """Slice a streaming byte iterator to inclusive ``[start, end]`` in O(chunk) memory."""
    pos = 0
    for chunk in chunks:
        c_end = pos + len(chunk) - 1
        if c_end < start:
            pos += len(chunk)
            continue
        if pos > end:
            break
        s_idx = max(0, start - pos)
        e_idx = min(len(chunk), end - pos + 1)
        yield chunk[s_idx:e_idx]
        pos += len(chunk)
        if pos > end:
            break


class WebDavApp:
    """Protocol handler translating RFC 4918 WebDAV requests onto :class:`O2CloudService`."""

    def __init__(
        self,
        service_factory: Callable[[], O2CloudService],
        *,
        read_only: bool = False,
        auth_user: str | None = None,
        auth_password: str | None = None,
        cache_ttl_s: float = 30.0,
        bwlimit_bytes_per_sec: int | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_concurrent_transfers: int = DEFAULT_MAX_CONCURRENT_TRANSFERS,
        spool_memory_bytes: int = DEFAULT_SPOOL_MEMORY_BYTES,
        _clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service_factory = service_factory
        self.read_only = read_only
        self.auth_user = auth_user
        self.auth_password = auth_password
        self.cache_ttl_s = max(0.0, cache_ttl_s)
        self.bwlimit_bytes_per_sec = bwlimit_bytes_per_sec
        self.max_body_bytes = max(1, max_body_bytes)
        self.spool_memory_bytes = max(4096, spool_memory_bytes)
        self.max_concurrent_transfers = max(1, max_concurrent_transfers)
        self._clock = _clock
        self._cache_lock = threading.Lock()
        self._dir_cache: dict[str, tuple[float, list[MediaItem]]] = {}
        # Process-wide shared bandwidth limiter & concurrency gate across all requests.
        self._shared_bw_limiter: BandwidthLimiter | None = (
            BandwidthLimiter(bwlimit_bytes_per_sec, clock=_clock)
            if bwlimit_bytes_per_sec and bwlimit_bytes_per_sec > 0
            else None
        )
        self._transfer_sem = threading.BoundedSemaphore(self.max_concurrent_transfers)

    @property
    def capability_profile(self) -> str:
        return "read-supported" if self.read_only else "write-experimental"

    def _make_service(self) -> O2CloudService:
        svc = self._service_factory()
        if self._shared_bw_limiter is not None:
            if hasattr(svc, "set_shared_bandwidth_limiter"):
                svc.set_shared_bandwidth_limiter(self._shared_bw_limiter)
            elif self.bwlimit_bytes_per_sec:
                svc.set_bandwidth_limit(self.bwlimit_bytes_per_sec)
        return svc

    def _invalidate(self, *paths: str) -> None:
        """Invalidate directory cache for *paths*, their parents, AND cached subtrees."""
        with self._cache_lock:
            for p in paths:
                norm = normalize_remote(p)
                prefix = "/" if norm == "/" else norm.rstrip("/") + "/"
                self._dir_cache.pop(norm, None)
                self._dir_cache.pop(remote_parent(norm), None)
                for key in list(self._dir_cache):
                    if norm == "/" or key == norm or key.startswith(prefix):
                        self._dir_cache.pop(key, None)

    def _list_cached(self, svc: O2CloudService, folder_path: str) -> list[MediaItem]:
        norm = normalize_remote(folder_path)
        now = self._clock()
        if self.cache_ttl_s > 0:
            with self._cache_lock:
                cached = self._dir_cache.get(norm)
                if cached is not None and (now - cached[0]) <= self.cache_ttl_s:
                    return list(cached[1])
        entries = svc.list_dir(norm, detail=True)
        if self.cache_ttl_s > 0:
            with self._cache_lock:
                self._dir_cache[norm] = (now, list(entries))
        return entries

    def _check_auth(self, headers: dict[str, str]) -> WebDavResponse | None:
        if not self.auth_user and not self.auth_password:
            return None
        auth_header = headers.get("authorization", "")
        if not auth_header.lower().startswith("basic "):
            return WebDavResponse(
                401,
                b"Unauthorized",
                {"WWW-Authenticate": 'Basic realm="o2cloud"'},
            )
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            user, password = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return WebDavResponse(
                401,
                b"Unauthorized",
                {"WWW-Authenticate": 'Basic realm="o2cloud"'},
            )
        user_ok = hmac.compare_digest(user, self.auth_user or "")
        pass_ok = hmac.compare_digest(password, self.auth_password or "")
        if not (user_ok and pass_ok):
            return WebDavResponse(
                401,
                b"Unauthorized",
                {"WWW-Authenticate": 'Basic realm="o2cloud"'},
            )
        return None

    def handle(
        self,
        method: str,
        raw_path: str,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        *,
        body_stream: IO[bytes] | None = None,
        stream_response: bool = False,
    ) -> WebDavResponse:
        """Handle one WebDAV HTTP request and return a :class:`WebDavResponse`."""
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        auth_fail = self._check_auth(hdrs)
        if auth_fail is not None:
            return auth_fail

        verb = method.upper()
        if verb == "OPTIONS":
            allow = (
                "OPTIONS, GET, HEAD, PROPFIND"
                if self.read_only
                else "OPTIONS, GET, HEAD, PROPFIND, PUT, DELETE, MKCOL, MOVE, COPY"
            )
            return WebDavResponse(
                200,
                b"",
                {
                    "DAV": "1",
                    "MS-Author-Via": "DAV",
                    "Allow": allow,
                    "X-O2Cloud-DAV-Profile": self.capability_profile,
                },
            )

        path = _clean_dav_path(raw_path)
        if path is None:
            return WebDavResponse(400, b"Invalid path")

        if self.read_only and verb in ("PUT", "MKCOL", "DELETE", "MOVE", "COPY"):
            return WebDavResponse(403, b"WebDAV server is running in --read-only mode")

        svc = self._make_service()
        keep_open = False
        try:
            if verb == "PROPFIND":
                return self._do_propfind(svc, path, hdrs, body)
            if verb in ("GET", "HEAD"):
                resp = self._do_get(
                    svc, path, hdrs, head_only=(verb == "HEAD"), stream_response=stream_response
                )
                if resp.stream is not None:
                    keep_open = True
                return resp
            if verb == "MKCOL":
                return self._do_mkcol(svc, path)
            if verb == "PUT":
                return self._do_put(svc, path, hdrs, body=body, body_stream=body_stream)
            if verb == "DELETE":
                return self._do_delete(svc, path, hdrs)
            if verb in ("MOVE", "COPY"):
                return self._do_move_or_copy(svc, verb, path, hdrs)
            return WebDavResponse(405, b"Method Not Allowed")
        except NotFoundError as exc:
            return WebDavResponse(404, exc.message.encode("utf-8"))
        except ConflictError as exc:
            return WebDavResponse(412, exc.message.encode("utf-8"))
        except QuotaError as exc:
            return WebDavResponse(507, exc.message.encode("utf-8"))
        except RateLimitedError as exc:
            return WebDavResponse(429, exc.message.encode("utf-8"))
        except AuthError as exc:
            return WebDavResponse(502, exc.message.encode("utf-8"))
        except UsageError as exc:
            return WebDavResponse(400, exc.message.encode("utf-8"))
        except O2CloudError as exc:
            return WebDavResponse(502, exc.message.encode("utf-8"))
        finally:
            if not keep_open:
                svc.close()

    def _do_propfind(
        self,
        svc: O2CloudService,
        path: str,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> WebDavResponse:
        depth = headers.get("depth", "1").strip().lower()
        if depth not in ("0", "1"):
            return WebDavResponse(403, b"PROPFIND Depth: infinity is not supported")
        try:
            mode, requested = _parse_propfind_body(body)
        except ET.ParseError:
            return WebDavResponse(400, b"Malformed PROPFIND XML body")

        item = svc.stat(path)
        rows: list[tuple[str, MediaItem]] = [(path, item)]
        if depth == "1" and item.mediatype == "folder":
            for child in self._list_cached(svc, path):
                child_path = remote_join(path, child.name or child.id)
                rows.append((child_path, child))
        xml_bytes = _build_multistatus_xml(rows, mode=mode, requested_props=requested)
        return WebDavResponse(
            207,
            xml_bytes,
            {"Content-Type": "application/xml; charset=utf-8"},
        )

    def _do_get(
        self,
        svc: O2CloudService,
        path: str,
        headers: dict[str, str],
        *,
        head_only: bool,
        stream_response: bool = False,
    ) -> WebDavResponse:
        item = svc.stat(path)
        if item.mediatype == "folder":
            return WebDavResponse(405, b"Cannot GET a folder; use PROPFIND")
        ctype = (
            item.contenttype
            or mimetypes.guess_type(item.name or path)[0]
            or "application/octet-stream"
        )
        resp_headers: dict[str, str] = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
        }
        if item.etag:
            resp_headers["ETag"] = f'"{item.etag}"'
        last_mod = _format_http_date(item.date)
        if last_mod:
            resp_headers["Last-Modified"] = last_mod

        # Conditional preconditions (RFC 9110).
        if_match = headers.get("if-match")
        if if_match and not _etag_matches_header(if_match, item.etag):
            return WebDavResponse(412, b"Precondition Failed", resp_headers)
        if_none_match = headers.get("if-none-match")
        if if_none_match and _etag_matches_header(if_none_match, item.etag):
            return WebDavResponse(304, b"", resp_headers)

        if head_only:
            resp_headers["Content-Length"] = str(item.size or 0)
            return WebDavResponse(200, b"", resp_headers)

        detail = svc.media.get(item.id, mediatype=item.mediatype or "file")
        if not detail.url:
            return WebDavResponse(502, b"Media detail returned no download url")

        range_hdr = headers.get("range")
        expected_total = detail.size if detail.size is not None else item.size

        if range_hdr and expected_total is not None and expected_total >= 0:
            parsed_pre = _parse_single_range(range_hdr, expected_total)
            if parsed_pre is None:
                return WebDavResponse(
                    416,
                    b"",
                    {**resp_headers, "Content-Range": f"bytes */{expected_total}"},
                )

        # Acquire transfer slot and open upstream stream (forwarding Range header).
        self._transfer_sem.acquire()
        cm = svc._client.open_download_stream(
            detail.url,
            range_header=range_hdr,
            chunk_size=_STREAM_CHUNK_SIZE,
        )
        entered = False
        try:
            up_status, up_hdrs, up_chunks = cm.__enter__()
            entered = True
        except Exception:
            self._transfer_sem.release()
            raise

        def _cleanup() -> None:
            try:
                if entered:
                    cm.__exit__(None, None, None)
            finally:
                svc.close()
                self._transfer_sem.release()

        try:
            if up_status == 416:
                total_label = str(expected_total) if expected_total is not None else "*"
                _cleanup()
                return WebDavResponse(
                    416,
                    b"",
                    {**resp_headers, "Content-Range": f"bytes */{total_label}"},
                )

            if range_hdr and up_status == 206:
                # Upstream honored HTTP Range directly — stream without buffering!
                if "content-range" in up_hdrs:
                    resp_headers["Content-Range"] = up_hdrs["content-range"]
                if "content-length" in up_hdrs:
                    resp_headers["Content-Length"] = up_hdrs["content-length"]
                if stream_response:
                    return WebDavResponse(
                        206, headers=resp_headers, stream=up_chunks, _on_close=_cleanup
                    )
                data = b"".join(up_chunks)
                resp_headers["Content-Length"] = str(len(data))
                _cleanup()
                return WebDavResponse(206, data, resp_headers)

            if range_hdr:
                # Upstream ignored Range (sent 200) -> slice stream in O(chunk) memory!
                total_from_hdr = (
                    int(up_hdrs["content-length"])
                    if up_hdrs.get("content-length", "").isdigit()
                    else expected_total
                )
                if total_from_hdr is not None:
                    parsed = _parse_single_range(range_hdr, total_from_hdr)
                    if parsed is None:
                        _cleanup()
                        return WebDavResponse(
                            416,
                            b"",
                            {**resp_headers, "Content-Range": f"bytes */{total_from_hdr}"},
                        )
                    start, end = parsed
                    resp_headers["Content-Range"] = f"bytes {start}-{end}/{total_from_hdr}"
                    resp_headers["Content-Length"] = str(end - start + 1)
                    sliced = _slice_chunk_stream(up_chunks, start, end)
                    if stream_response:
                        return WebDavResponse(
                            206, headers=resp_headers, stream=sliced, _on_close=_cleanup
                        )
                    data = b"".join(sliced)
                    resp_headers["Content-Length"] = str(len(data))
                    _cleanup()
                    return WebDavResponse(206, data, resp_headers)
                # Unknown length fallback: collect to determine total length safely.
                full_data = b"".join(up_chunks)
                _cleanup()
                total = len(full_data)
                parsed = _parse_single_range(range_hdr, total)
                if parsed is None:
                    return WebDavResponse(
                        416,
                        b"",
                        {**resp_headers, "Content-Range": f"bytes */{total}"},
                    )
                start, end = parsed
                slice_bytes = full_data[start : end + 1]
                resp_headers["Content-Range"] = f"bytes {start}-{end}/{total}"
                resp_headers["Content-Length"] = str(len(slice_bytes))
                return WebDavResponse(206, slice_bytes, resp_headers)

            # Full 200 GET.
            if up_hdrs.get("content-length"):
                resp_headers["Content-Length"] = up_hdrs["content-length"]
            elif expected_total is not None:
                resp_headers["Content-Length"] = str(expected_total)
            if stream_response:
                return WebDavResponse(
                    200, headers=resp_headers, stream=up_chunks, _on_close=_cleanup
                )
            data = b"".join(up_chunks)
            resp_headers["Content-Length"] = str(len(data))
            _cleanup()
            return WebDavResponse(200, data, resp_headers)
        except Exception:
            _cleanup()
            raise

    def _do_mkcol(self, svc: O2CloudService, path: str) -> WebDavResponse:
        if path == "/" or svc._safe_folder_exists(path):
            return WebDavResponse(405, b"Collection already exists")
        parent = remote_parent(path)
        if not svc._safe_folder_exists(parent):
            return WebDavResponse(409, b"Parent collection does not exist")
        svc.mkdir(path, parents=False)
        self._invalidate(path, parent)
        return WebDavResponse(201, b"")

    def _do_put(
        self,
        svc: O2CloudService,
        path: str,
        headers: dict[str, str],
        *,
        body: bytes = b"",
        body_stream: IO[bytes] | None = None,
    ) -> WebDavResponse:
        if path == "/":
            return WebDavResponse(405, b"Cannot PUT to root collection")
        parent = remote_parent(path)
        name = remote_basename(path)
        if not svc._safe_folder_exists(parent):
            return WebDavResponse(409, b"Parent collection does not exist")

        # Check existence + conditional headers for RFC 4918 201 vs 204 & If-Match / If-None-Match.
        existing: MediaItem | None = None
        try:
            existing = svc.resolver.resolve_item(path)
        except NotFoundError:
            existing = None
        if_match = headers.get("if-match")
        if if_match and not _etag_matches_header(if_match, existing.etag if existing else None):
            return WebDavResponse(412, b"Precondition Failed")
        if_none_match = headers.get("if-none-match")
        if (
            if_none_match
            and existing is not None
            and (if_none_match.strip() == "*" or _etag_matches_header(if_none_match, existing.etag))
        ):
            return WebDavResponse(412, b"Precondition Failed")

        with self._transfer_sem, tempfile.TemporaryDirectory(prefix="o2cloud-dav-") as tmpdir:
            tmp_file = Path(tmpdir) / name
            written = 0
            if body_stream is not None:
                with tmp_file.open("wb") as fh:
                    while True:
                        chunk = body_stream.read(_STREAM_CHUNK_SIZE)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > self.max_body_bytes:
                            msg = f"Payload exceeds WebDAV max_body_bytes ({self.max_body_bytes})"
                            return WebDavResponse(413, msg.encode("utf-8"))
                        fh.write(chunk)
            else:
                if len(body) > self.max_body_bytes:
                    return WebDavResponse(
                        413,
                        f"Payload exceeds WebDAV max_body_bytes ({self.max_body_bytes})".encode(),
                    )
                tmp_file.write_bytes(body)
            results = svc.upload([tmp_file], parent, policy=ConflictPolicy.FORCE)
        outcome = results[0] if results else None
        if outcome is None or outcome.status != "ok":
            msg = outcome.message if outcome and outcome.message else "upload failed"
            code = 507 if (outcome and outcome.code == "quota") else 502
            return WebDavResponse(code, msg.encode("utf-8"))
        self._invalidate(path, parent)
        return WebDavResponse(204 if existing is not None else 201, b"")

    def _do_delete(self, svc: O2CloudService, path: str, headers: dict[str, str]) -> WebDavResponse:
        if path == "/":
            return WebDavResponse(403, b"Cannot delete root collection")
        if_match = headers.get("if-match")
        if if_match:
            cur = svc.stat(path)
            if not _etag_matches_header(if_match, cur.etag):
                return WebDavResponse(412, b"Precondition Failed")
        svc.remove(path, permanent=False)
        self._invalidate(path, remote_parent(path))
        return WebDavResponse(204, b"")

    def _do_move_or_copy(
        self,
        svc: O2CloudService,
        verb: str,
        src: str,
        headers: dict[str, str],
    ) -> WebDavResponse:
        raw_dest = headers.get("destination")
        if not raw_dest:
            return WebDavResponse(400, b"Missing Destination header")
        if not _validate_same_authority(raw_dest, headers.get("host")):
            return WebDavResponse(502, b"Destination URI must match request Host authority")
        dst = _clean_dav_path(raw_dest)
        if dst is None:
            return WebDavResponse(400, b"Invalid Destination path")
        if verb == "COPY":
            depth = headers.get("depth", "infinity").strip().lower()
            if depth not in ("0", "infinity"):
                return WebDavResponse(400, b"Invalid Depth header for COPY")
            recursive = depth != "0"
        else:
            recursive = True

        overwrite = headers.get("overwrite", "T").strip().upper() != "F"
        policy = ConflictPolicy.FORCE if overwrite else ConflictPolicy.FAIL
        dest_existed = svc._remote_exists(dst) or svc._safe_folder_exists(dst)
        if verb == "MOVE":
            svc.move(src, dst, policy=policy)
        else:
            svc.copy(src, dst, policy=policy, recursive=recursive)
        self._invalidate(src, dst)
        return WebDavResponse(204 if (dest_existed and overwrite) else 201, b"")


def make_webdav_handler_class(app: WebDavApp) -> type[BaseHTTPRequestHandler]:
    """Return a streaming ``BaseHTTPRequestHandler`` subclass bound to *app*."""

    class _RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _dispatch(self) -> None:
            req_headers = dict(self.headers.items())
            verb = self.command.upper()
            raw_len = self.headers.get("Content-Length")
            content_len = int(raw_len) if (raw_len and raw_len.isdigit()) else 0

            if content_len > app.max_body_bytes and verb == "PUT":
                msg = f"Payload exceeds max_body_bytes ({app.max_body_bytes})".encode()
                self.send_response(413)
                self.send_header("Content-Length", str(len(msg)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(msg)
                self.close_connection = True
                return

            resp: WebDavResponse | None = None
            with contextlib.ExitStack() as stack:
                try:
                    if verb == "PUT":
                        # Bounded spool stream: spills to disk past spool_memory_bytes!
                        spool = stack.enter_context(
                            tempfile.SpooledTemporaryFile(max_size=app.spool_memory_bytes)
                        )
                        remaining = content_len
                        while remaining > 0:
                            chunk = self.rfile.read(min(_STREAM_CHUNK_SIZE, remaining))
                            if not chunk:
                                break
                            spool.write(chunk)
                            remaining -= len(chunk)
                        spool.seek(0)
                        resp = app.handle(
                            verb,
                            self.path,
                            req_headers,
                            body_stream=spool,
                            stream_response=True,
                        )
                    else:
                        body = self.rfile.read(content_len) if content_len > 0 else b""
                        resp = app.handle(
                            verb,
                            self.path,
                            req_headers,
                            body=body,
                            stream_response=True,
                        )

                    self.send_response(resp.status)
                    has_len = any(k.lower() == "content-length" for k in resp.headers)
                    for k, v in resp.headers.items():
                        self.send_header(k, v)
                    if resp.stream is not None:
                        if not has_len:
                            # Streaming without known length -> close after EOF cleanly.
                            self.send_header("Connection", "close")
                            self.close_connection = True
                        self.end_headers()
                        if verb != "HEAD":
                            for chunk in resp.stream:
                                if chunk:
                                    self.wfile.write(chunk)
                            self.wfile.flush()
                    else:
                        if not has_len:
                            self.send_header("Content-Length", str(len(resp.body)))
                        self.end_headers()
                        if verb != "HEAD" and resp.body:
                            self.wfile.write(resp.body)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                finally:
                    if resp is not None:
                        resp.close()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _log.debug("webdav: " + format, *args)

        do_OPTIONS = _dispatch
        do_PROPFIND = _dispatch
        do_GET = _dispatch
        do_HEAD = _dispatch
        do_PUT = _dispatch
        do_MKCOL = _dispatch
        do_DELETE = _dispatch
        do_MOVE = _dispatch
        do_COPY = _dispatch

    _ = shutil  # keep module utilities available if extended
    return _RequestHandler


def create_webdav_server(
    app: WebDavApp,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """Create a streaming ``ThreadingHTTPServer`` serving *app* over RFC 4918 WebDAV."""
    return ThreadingHTTPServer((host, port), make_webdav_handler_class(app))


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_CONCURRENT_TRANSFERS",
    "DEFAULT_SPOOL_MEMORY_BYTES",
    "WebDavApp",
    "WebDavResponse",
    "create_webdav_server",
    "make_webdav_handler_class",
]
