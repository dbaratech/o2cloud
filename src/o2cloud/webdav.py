"""Zero-dependency RFC 4918 local WebDAV bridge backed by :class:`O2CloudService`.

Exposes O2 Cloud over standard WebDAV (``OPTIONS``, ``PROPFIND``, ``GET``,
``HEAD``, ``PUT``, ``MKCOL``, ``DELETE``, ``MOVE``, ``COPY``) so macOS Finder,
GNOME Nautilus, Cyberduck, Duplicati, NAS backup tools, and ``rclone`` (including
``rclone crypt`` and ``rclone chunker``) can talk to O2 Cloud seamlessly.

The core :class:`WebDavApp` is completely decoupled from sockets/HTTPServer so
every WebDAV verb, XML response, Range request, auth check, and read-only guard
is deterministically unit-testable without opening a TCP port.
"""

from __future__ import annotations

import base64
import hmac
import io
import mimetypes
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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


@dataclass
class WebDavResponse:
    """HTTP response returned by :meth:`WebDavApp.handle`."""

    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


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


def _build_multistatus_xml(entries: list[tuple[str, MediaItem]]) -> bytes:
    root = ET.Element(f"{{{_DAV_NS}}}multistatus")
    for path, item in entries:
        is_dir = item.mediatype == "folder"
        resp = ET.SubElement(root, f"{{{_DAV_NS}}}response")
        href = ET.SubElement(resp, f"{{{_DAV_NS}}}href")
        href.text = _encode_href(path, is_dir=is_dir)

        propstat = ET.SubElement(resp, f"{{{_DAV_NS}}}propstat")
        prop = ET.SubElement(propstat, f"{{{_DAV_NS}}}prop")

        display = ET.SubElement(prop, f"{{{_DAV_NS}}}displayname")
        display.text = "/" if path == "/" else (item.name or remote_basename(path))

        rtype = ET.SubElement(prop, f"{{{_DAV_NS}}}resourcetype")
        if is_dir:
            ET.SubElement(rtype, f"{{{_DAV_NS}}}collection")
        else:
            clen = ET.SubElement(prop, f"{{{_DAV_NS}}}getcontentlength")
            clen.text = str(item.size or 0)
            ctype = item.contenttype or mimetypes.guess_type(item.name or path)[0]
            if ctype:
                ct_el = ET.SubElement(prop, f"{{{_DAV_NS}}}getcontenttype")
                ct_el.text = ctype

        if item.etag:
            etag_el = ET.SubElement(prop, f"{{{_DAV_NS}}}getetag")
            etag_el.text = f'"{item.etag}"'
        last_mod = _format_http_date(item.date)
        if last_mod:
            lm_el = ET.SubElement(prop, f"{{{_DAV_NS}}}getlastmodified")
            lm_el.text = last_mod

        status_el = ET.SubElement(propstat, f"{{{_DAV_NS}}}status")
        status_el.text = "HTTP/1.1 200 OK"

    payload: bytes = ET.tostring(root, encoding="utf-8")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + payload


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
        _clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service_factory = service_factory
        self.read_only = read_only
        self.auth_user = auth_user
        self.auth_password = auth_password
        self.cache_ttl_s = max(0.0, cache_ttl_s)
        self.bwlimit_bytes_per_sec = bwlimit_bytes_per_sec
        self._clock = _clock
        self._cache_lock = threading.Lock()
        self._dir_cache: dict[str, tuple[float, list[MediaItem]]] = {}

    def _make_service(self) -> O2CloudService:
        svc = self._service_factory()
        if self.bwlimit_bytes_per_sec:
            svc.set_bandwidth_limit(self.bwlimit_bytes_per_sec)
        return svc

    def _invalidate(self, *paths: str) -> None:
        with self._cache_lock:
            for p in paths:
                norm = normalize_remote(p)
                self._dir_cache.pop(norm, None)
                self._dir_cache.pop(remote_parent(norm), None)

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
                {"DAV": "1", "MS-Author-Via": "DAV", "Allow": allow},
            )

        path = _clean_dav_path(raw_path)
        if path is None:
            return WebDavResponse(400, b"Invalid path")

        if self.read_only and verb in ("PUT", "MKCOL", "DELETE", "MOVE", "COPY"):
            return WebDavResponse(403, b"WebDAV server is running in --read-only mode")

        svc = self._make_service()
        try:
            if verb == "PROPFIND":
                return self._do_propfind(svc, path, hdrs)
            if verb in ("GET", "HEAD"):
                return self._do_get(svc, path, hdrs, head_only=(verb == "HEAD"))
            if verb == "MKCOL":
                return self._do_mkcol(svc, path)
            if verb == "PUT":
                return self._do_put(svc, path, body)
            if verb == "DELETE":
                return self._do_delete(svc, path)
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
            svc.close()

    def _do_propfind(
        self, svc: O2CloudService, path: str, headers: dict[str, str]
    ) -> WebDavResponse:
        depth = headers.get("depth", "1").strip().lower()
        if depth not in ("0", "1"):
            return WebDavResponse(403, b"PROPFIND Depth: infinity is not supported")

        item = svc.stat(path)
        rows: list[tuple[str, MediaItem]] = [(path, item)]
        if depth == "1" and item.mediatype == "folder":
            for child in self._list_cached(svc, path):
                child_path = remote_join(path, child.name or child.id)
                rows.append((child_path, child))
        xml_bytes = _build_multistatus_xml(rows)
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

        if head_only:
            resp_headers["Content-Length"] = str(item.size or 0)
            return WebDavResponse(200, b"", resp_headers)

        buf = io.BytesIO()
        svc.cat(path, buf)
        data = buf.getvalue()
        total = len(data)

        range_hdr = headers.get("range")
        if range_hdr:
            parsed = _parse_single_range(range_hdr, total)
            if parsed is None:
                return WebDavResponse(
                    416,
                    b"",
                    {**resp_headers, "Content-Range": f"bytes */{total}"},
                )
            start, end = parsed
            slice_bytes = data[start : end + 1]
            resp_headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            resp_headers["Content-Length"] = str(len(slice_bytes))
            return WebDavResponse(206, slice_bytes, resp_headers)

        resp_headers["Content-Length"] = str(total)
        return WebDavResponse(200, data, resp_headers)

    def _do_mkcol(self, svc: O2CloudService, path: str) -> WebDavResponse:
        if path == "/" or svc._safe_folder_exists(path):
            return WebDavResponse(405, b"Collection already exists")
        parent = remote_parent(path)
        if not svc._safe_folder_exists(parent):
            return WebDavResponse(409, b"Parent collection does not exist")
        svc.mkdir(path, parents=False)
        self._invalidate(path, parent)
        return WebDavResponse(201, b"")

    def _do_put(self, svc: O2CloudService, path: str, body: bytes) -> WebDavResponse:
        if path == "/":
            return WebDavResponse(405, b"Cannot PUT to root collection")
        parent = remote_parent(path)
        name = remote_basename(path)
        if not svc._safe_folder_exists(parent):
            return WebDavResponse(409, b"Parent collection does not exist")

        with tempfile.TemporaryDirectory(prefix="o2cloud-dav-") as tmpdir:
            tmp_file = Path(tmpdir) / name
            tmp_file.write_bytes(body)
            results = svc.upload([tmp_file], parent, policy=ConflictPolicy.FORCE)
        outcome = results[0] if results else None
        if outcome is None or outcome.status != "ok":
            msg = outcome.message if outcome and outcome.message else "upload failed"
            code = 507 if (outcome and outcome.code == "quota") else 502
            return WebDavResponse(code, msg.encode("utf-8"))
        self._invalidate(path, parent)
        return WebDavResponse(201, b"")

    def _do_delete(self, svc: O2CloudService, path: str) -> WebDavResponse:
        if path == "/":
            return WebDavResponse(403, b"Cannot delete root collection")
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
        dst = _clean_dav_path(raw_dest)
        if dst is None:
            return WebDavResponse(400, b"Invalid Destination path")
        overwrite = headers.get("overwrite", "T").strip().upper() != "F"
        policy = ConflictPolicy.FORCE if overwrite else ConflictPolicy.FAIL
        if verb == "MOVE":
            svc.move(src, dst, policy=policy)
        else:
            svc.copy(src, dst, policy=policy, recursive=True)
        self._invalidate(src, dst)
        return WebDavResponse(201, b"")


def create_webdav_server(
    app: WebDavApp,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """Create a ``ThreadingHTTPServer`` serving *app* over RFC 4918 WebDAV."""

    class _RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            req_headers = dict(self.headers.items())
            resp = app.handle(self.command, self.path, req_headers, body)
            self.send_response(resp.status)
            has_len = any(k.lower() == "content-length" for k in resp.headers)
            for k, v in resp.headers.items():
                self.send_header(k, v)
            if not has_len:
                self.send_header("Content-Length", str(len(resp.body)))
            self.end_headers()
            if self.command.upper() != "HEAD" and resp.body:
                self.wfile.write(resp.body)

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

    return ThreadingHTTPServer((host, port), _RequestHandler)


__all__ = ["WebDavApp", "WebDavResponse", "create_webdav_server"]
