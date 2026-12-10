"""Versioned local Product HTTP API v1 + Web Console server (P1-03 #5 & P2-02).

Cleanly separated from WebDAV and raw SAPI:
* Serves the accessible local Web Console at ``GET /``
* Serves OpenAPI 3.1 spec at ``GET /api/v1/openapi.json``
* Serves typed, paginated product endpoints under ``/api/v1/...`` protected by a
  per-session random capability token (``X-O2Cloud-Token``) and loopback-only binding.
* O2 Cloud session cookies / tokens remain strictly inside the local backend and are
  never returned to the browser.
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import json
import secrets
import tempfile
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

from . import __version__
from .auth.oidc import extract_cookie_header, extract_validation_key
from .capabilities import list_capabilities
from .commands.doctor_cmd import run_doctor
from .config import DEFAULT_PROFILE, AppConfig, load_config
from .errors import (
    AuthError,
    ConflictError,
    NetworkError,
    NotFoundError,
    O2CloudError,
    QuotaError,
    RateLimitedError,
    UsageError,
)
from .fs_mapping import validate_local_component
from .index import build_metadata_index
from .jobs import VALID_CONFLICT_CHOICES, ConflictChoice, JobItem, JobStore
from .logging import get_logger, redact
from .paths import normalize_remote, remote_basename, remote_join
from .secrets import (
    SecretStore,
    build_secret_store,
    clear_all_profile_secrets,
    normalize_profile,
)
from .service import ConflictPolicy, O2CloudService
from .session import SessionMetadata, load_session, save_session, verify_session_scope
from .web_ui import render_web_console_html

_log = get_logger()

DEFAULT_MAX_UPLOAD_BYTES = 64 * 1024 * 1024  # 64 MiB per local web upload
HTTP_SOCKET_TIMEOUT_S = 30.0
DEFAULT_MAX_HTTP_THREADS = 32
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _parse_host_header(raw_host: str) -> tuple[str, int | None] | None:
    """Parse an HTTP ``Host`` header into ``(hostname_lower, port)`` or ``None`` if malformed."""
    val = raw_host.strip()
    if not val or any(
        ch in val for ch in (" ", "\t", "\r", "\n", "\x00", "/", "\\", "?", "#", "@")
    ):
        return None
    try:
        parsed = urllib.parse.urlsplit(f"http://{val}")
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return parsed.hostname.lower(), port


@dataclass
class WebApiResponse:
    """HTTP response returned by :meth:`LocalWebApp.handle`."""

    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.body.decode("utf-8")))


def _sanitize_header_value(val: str) -> str:
    """Strip CR, LF, and NUL (and anything following them) to prevent HTTP header injection."""
    for sep in ("\r", "\n", "\x00"):
        if sep in val:
            val = val.split(sep, 1)[0]
    return val


def _parse_int_param(raw: str | None, *, name: str, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise UsageError(
            f"query parameter {name!r} must be an integer (got {raw!r})",
            detail={"parameter": name},
        ) from exc


def _json_response(status: int, payload: dict[str, Any]) -> WebApiResponse:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return WebApiResponse(
        status=status,
        body=raw,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _error_status(exc: O2CloudError) -> int:
    if isinstance(exc, UsageError):
        return 400
    if isinstance(exc, AuthError):
        return 401
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, ConflictError):
        return 409
    if isinstance(exc, RateLimitedError):
        return 429
    if isinstance(exc, QuotaError):
        return 507
    if isinstance(exc, NetworkError):
        return 503
    return 502


def build_openapi_spec(*, version: str = __version__) -> dict[str, Any]:
    """Return the OpenAPI 3.1 specification for the local o2cloud Product API v1."""
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "o2cloud Local Product API",
            "version": version,
            "description": (
                "Loopback-only versioned Product API shared by the o2cloud Local Web Console "
                "and Desktop clients. Separated from WebDAV and raw SAPI."
            ),
        },
        "servers": [{"url": "http://127.0.0.1:8765", "description": "Local loopback instance"}],
        "components": {
            "securitySchemes": {
                "SessionToken": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-O2Cloud-Token",
                }
            }
        },
        "security": [{"SessionToken": []}],
        "paths": {
            "/api/v1/openapi.json": {"get": {"summary": "OpenAPI 3.1 schema"}},
            "/api/v1/capabilities": {"get": {"summary": "Server and SAPI capability registry"}},
            "/api/v1/session": {"get": {"summary": "Current session, profile, and account status"}},
            "/api/v1/session/import": {
                "post": {"summary": "Validate and import cookie/token session without losing jobs"}
            },
            "/api/v1/items": {
                "get": {"summary": "Paginated remote or cached folder listing / search"}
            },
            "/api/v1/items/{id}": {"get": {"summary": "Public metadata detail for one item by ID"}},
            "/api/v1/items/copy": {
                "post": {"summary": "Launch a durable copy/backup job across selected items"}
            },
            "/api/v1/items/upload": {
                "post": {"summary": "Upload a file selected in browser to remote folder"}
            },
            "/api/v1/storage": {
                "get": {"summary": "Quota, folder breakdown, cache state, and duplicate candidates"}
            },
            "/api/v1/index/refresh": {
                "post": {"summary": "Refresh SQLite metadata index for a remote branch"}
            },
            "/api/v1/jobs": {"get": {"summary": "Paginated durable job queue"}},
            "/api/v1/jobs/{job_id}": {
                "get": {"summary": "Inspect durable job progress, per-item results, and conflicts"}
            },
            "/api/v1/jobs/{job_id}/events": {"get": {"summary": "Recent durable job event stream"}},
            "/api/v1/jobs/{job_id}/pause": {"post": {"summary": "Pause a durable job"}},
            "/api/v1/jobs/{job_id}/cancel": {"post": {"summary": "Cancel a durable job"}},
            "/api/v1/jobs/{job_id}/retry": {
                "post": {"summary": "Re-queue unfinished items after session recovery or error"}
            },
            "/api/v1/jobs/{job_id}/conflicts/{item_key}": {
                "post": {"summary": "Resolve one job conflict item"}
            },
            "/api/v1/shares": {
                "get": {"summary": "List managed share links"},
                "post": {"summary": "Create a single/multi-item or folder share link"},
            },
            "/api/v1/shares/{share_id}": {"delete": {"summary": "Revoke a managed share link"}},
            "/api/v1/trash": {"get": {"summary": "Paginated trash listing"}},
            "/api/v1/trash/restore": {"post": {"summary": "Batch restore trashed items"}},
            "/api/v1/trash/empty": {"post": {"summary": "Confirmed permanent trash empty"}},
            "/api/v1/doctor": {
                "get": {"summary": "Exportable redacted diagnostics and preferences"}
            },
        },
    }


class LocalWebApp:
    """Decoupled HTTP router for the local Web Console + Product API v1."""

    def __init__(
        self,
        service_factory: Callable[[], O2CloudService],
        *,
        profile: str = DEFAULT_PROFILE,
        config: AppConfig | None = None,
        secrets_store: SecretStore | None = None,
        read_only: bool = False,
        lang: str = "es",
        session_token: str | None = None,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        bound_host: str | None = None,
        bound_port: int | None = None,
        allowed_hosts: set[str] | frozenset[str] | None = None,
    ) -> None:
        self._service_factory = service_factory
        self.profile = normalize_profile(profile)
        self.config = config if config is not None else load_config(self.profile)
        self._custom_secrets = secrets_store is not None
        self.secrets_store = (
            secrets_store
            if secrets_store is not None
            else build_secret_store(self.profile, self.config)
        )
        self.read_only = read_only
        self.lang = lang
        self.session_token = session_token or secrets.token_urlsafe(32)
        self.max_upload_bytes = max(1024, max_upload_bytes)
        self.bound_host = bound_host
        self.bound_port = bound_port
        self.allowed_hosts: frozenset[str] = (
            frozenset(h.lower() for h in allowed_hosts)
            if allowed_hosts is not None
            else _LOOPBACK_HOSTS
        )

    def _check_host(
        self,
        headers: dict[str, str],
        *,
        require_host: bool = False,
        expected_port: int | None = None,
    ) -> WebApiResponse | None:
        raw_host = headers.get("host")
        if raw_host is None:
            if require_host:
                return _json_response(
                    400,
                    {"ok": False, "error": {"code": "usage", "message": "missing Host header"}},
                )
            return None
        parsed = _parse_host_header(raw_host)
        if parsed is None:
            return _json_response(
                403,
                {"ok": False, "error": {"code": "forbidden", "message": "invalid Host header"}},
            )
        hostname, port = parsed
        if hostname not in self.allowed_hosts:
            return _json_response(
                403,
                {
                    "ok": False,
                    "error": {"code": "forbidden", "message": "Host header not allowed"},
                },
            )
        eff_port = expected_port if expected_port is not None else self.bound_port
        if eff_port is not None and not (port == eff_port or (port is None and eff_port == 80)):
            return _json_response(
                403,
                {
                    "ok": False,
                    "error": {"code": "forbidden", "message": "Host port mismatch"},
                },
            )
        return None

    def _check_origin_and_fetch(
        self,
        headers: dict[str, str],
        *,
        expected_port: int | None = None,
    ) -> WebApiResponse | None:
        sec_fetch_site = headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site == "cross-site":
            return _json_response(
                403,
                {
                    "ok": False,
                    "error": {"code": "forbidden", "message": "cross-site request blocked"},
                },
            )
        if "origin" in headers:
            origin = headers["origin"].strip()
            try:
                parsed = urllib.parse.urlsplit(origin)
                origin_port = parsed.port
            except ValueError:
                return _json_response(
                    403,
                    {
                        "ok": False,
                        "error": {"code": "forbidden", "message": "cross-origin request blocked"},
                    },
                )
            eff_port = expected_port if expected_port is not None else self.bound_port
            port_ok = eff_port is None or (
                origin_port == eff_port or (origin_port is None and eff_port == 80)
            )
            if (
                parsed.scheme != "http"
                or not parsed.hostname
                or parsed.hostname.lower() not in self.allowed_hosts
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
                or parsed.username is not None
                or parsed.password is not None
                or not port_ok
            ):
                return _json_response(
                    403,
                    {
                        "ok": False,
                        "error": {"code": "forbidden", "message": "cross-origin request blocked"},
                    },
                )
        return None

    def _check_token(
        self,
        headers: dict[str, str],
        *,
        expected_port: int | None = None,
    ) -> WebApiResponse | None:
        origin_err = self._check_origin_and_fetch(headers, expected_port=expected_port)
        if origin_err is not None:
            return origin_err
        supplied = headers.get("x-o2cloud-token", "")
        if not supplied or not hmac.compare_digest(supplied, self.session_token):
            return _json_response(
                401,
                {
                    "ok": False,
                    "error": {
                        "code": "unauthorized",
                        "message": "missing or invalid X-O2Cloud-Token header",
                    },
                },
            )
        return None

    def _make_service(self) -> O2CloudService:
        if not self.secrets_store.is_env_injected:
            verify_session_scope(load_session(self.profile), expected_base_url=self.config.base_url)
        return self._service_factory()

    def _parse_json_body(self, body: bytes) -> dict[str, Any]:
        if not body or not body.strip():
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise UsageError("request body must be valid JSON") from exc
        if not isinstance(data, dict):
            raise UsageError("request body must be a JSON object")
        return data

    def handle(
        self,
        method: str,
        raw_target: str,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        *,
        require_host: bool = False,
        expected_port: int | None = None,
    ) -> WebApiResponse:
        """Route one HTTP request and return a :class:`WebApiResponse`."""
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        host_err = self._check_host(hdrs, require_host=require_host, expected_port=expected_port)
        if host_err is not None:
            return host_err
        verb = method.upper()
        parsed = urllib.parse.urlsplit(raw_target)
        path = parsed.path or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        # Public local shell & OpenAPI document.
        if verb == "GET" and path in ("/", "/index.html"):
            origin_err = self._check_origin_and_fetch(hdrs, expected_port=expected_port)
            if origin_err is not None:
                return origin_err
            nonce = secrets.token_urlsafe(16)
            page = render_web_console_html(
                session_token=self.session_token,
                profile=self.profile,
                version=__version__,
                lang=self.lang,
                read_only=self.read_only,
                csp_nonce=nonce,
            ).encode("utf-8")
            return WebApiResponse(
                200,
                page,
                {
                    "Content-Type": "text/html; charset=utf-8",
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": (
                        f"default-src 'none'; script-src 'self' 'nonce-{nonce}'; "
                        f"style-src 'self' 'nonce-{nonce}'; connect-src 'self'; "
                        "img-src 'self'; form-action 'self'; base-uri 'none'; "
                        "frame-ancestors 'none'; object-src 'none'"
                    ),
                    "X-Frame-Options": "DENY",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "Cross-Origin-Resource-Policy": "same-origin",
                    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
                },
            )

        if verb == "GET" and path == "/api/v1/openapi.json":
            return _json_response(200, build_openapi_spec())

        if not path.startswith("/api/v1/"):
            return _json_response(
                404,
                {"ok": False, "error": {"code": "not_found", "message": f"unknown route: {path}"}},
            )

        auth_err = self._check_token(hdrs, expected_port=expected_port)
        if auth_err is not None:
            return auth_err

        if (
            self.read_only
            and verb in ("POST", "PUT", "DELETE", "PATCH")
            and path not in ("/api/v1/session/import",)
        ):
            return _json_response(
                403,
                {
                    "ok": False,
                    "error": {
                        "code": "read_only",
                        "message": "local web console is running in --read-only mode",
                    },
                },
            )
        if self.read_only and verb == "POST" and path == "/api/v1/session/import":
            try:
                pre_payload = self._parse_json_body(body)
            except O2CloudError as exc:
                return _json_response(
                    _error_status(exc),
                    {"ok": False, "api_version": "v1", "error": exc.to_error_dict()},
                )
            if pre_payload.get("verify", True) is not True:
                return _json_response(
                    403,
                    {
                        "ok": False,
                        "error": {
                            "code": "read_only",
                            "message": (
                                "unverified session import (verify=false) is not allowed "
                                "in --read-only mode"
                            ),
                        },
                    },
                )

        try:
            data = self._route_api(verb, path, qs, body)
            return _json_response(200, {"ok": True, "api_version": "v1", "data": data})
        except O2CloudError as exc:
            return _json_response(
                _error_status(exc),
                {"ok": False, "api_version": "v1", "error": exc.to_error_dict()},
            )

    def _route_api(
        self,
        verb: str,
        path: str,
        qs: dict[str, list[str]],
        body: bytes,
    ) -> Any:
        def _q1(key: str, default: str | None = None) -> str | None:
            vals = qs.get(key)
            return vals[0] if vals else default

        # 1. Capabilities
        if verb == "GET" and path == "/api/v1/capabilities":
            return {
                "version": __version__,
                "profile": self.profile,
                "read_only": self.read_only,
                "lang": self.lang,
                "sapi_capabilities": list_capabilities(),
            }

        # 2. Session & reconnect (validate-before-persist)
        if verb == "GET" and path == "/api/v1/session":
            svc: O2CloudService | None = None
            try:
                svc = self._make_service()
                acct = svc.whoami()
                return {
                    "state": "authenticated",
                    "profile": self.profile,
                    "base_url": self.config.base_url,
                    "account": acct.to_public_dict(),
                    "next_action": None,
                }
            except AuthError as exc:
                return {
                    "state": "needs_session",
                    "profile": self.profile,
                    "base_url": self.config.base_url,
                    "account": None,
                    "error": redact(exc.message),
                    "next_action": "Import a valid session token/cookie or run 'o2cloud login'.",
                }
            except NetworkError as exc:
                return {
                    "state": "offline",
                    "profile": self.profile,
                    "base_url": self.config.base_url,
                    "account": None,
                    "error": redact(exc.message),
                    "next_action": "Check network connection or browse offline via SQLite cache.",
                }
            finally:
                if svc is not None:
                    svc.close()

        if verb == "POST" and path == "/api/v1/session/import":
            payload = self._parse_json_body(body)
            mode = str(payload.get("mode", "token")).strip().lower()
            value = str(payload.get("value", "")).strip()
            verify = payload.get("verify", True)
            if verify is not True:
                raise UsageError("session import via local Web API requires verify=true")
            if not value:
                raise UsageError("credential 'value' is required")
            if mode == "cookie":
                token = extract_validation_key(value)
                cookie_header = extract_cookie_header(value)
            elif mode == "token":
                token = extract_validation_key(value)
                cookie_header = f"validationKey={token}"
            else:
                raise UsageError("mode must be 'token' or 'cookie'")

            # Validate against SAPI BEFORE overwriting stored credentials!
            class _MemStore(SecretStore):
                def __init__(self, tok: str, ck: str) -> None:
                    self._data = {"token": tok, "cookie": ck}

                def get(self, key: str) -> str | None:
                    return self._data.get(key)

                def set(self, key: str, val: str) -> None:
                    self._data[key] = val

            cand_svc = O2CloudService(self.config, _MemStore(token, cookie_header))
            try:
                acct = cand_svc.whoami()
            finally:
                cand_svc.close()
            acct_id = str(acct.account_id or acct.username or acct.email or "") or None
            previous = load_session(self.profile)
            if not self._custom_secrets:
                self.secrets_store = SecretStore(
                    self.profile, origin=self.config.base_url, account_id=acct_id
                )
            self.secrets_store.store_token(token, cookie=cookie_header)
            save_session(
                SessionMetadata(
                    profile=self.profile,
                    base_url=self.config.base_url,
                    account_id=acct_id,
                )
            )
            if not self._custom_secrets:
                # Same rule as CLI ``login``: one stored session per profile and origin.
                clear_all_profile_secrets(
                    self.profile,
                    origin=self.config.base_url,
                    account_id=previous.account_id if previous is not None else None,
                    keep_service=self.secrets_store.service,
                )
            return {
                "state": "authenticated",
                "verified": True,
                "profile": self.profile,
                "account": acct.to_public_dict(),
            }

        # 3. Items (paginated list/search + detail + copy job + upload)
        if verb == "GET" and path == "/api/v1/items":
            remote = normalize_remote(_q1("remote", "/") or "/")
            limit = _parse_int_param(_q1("limit"), name="limit", default=50)
            cursor = _q1("cursor")
            sort = _q1("sort")
            reverse = (_q1("reverse", "0") or "0") in ("1", "true", "yes")
            mtype = _q1("type")
            query = _q1("q")
            use_cache = (_q1("cache", "0") or "0") in ("1", "true", "yes")

            if use_cache:
                idx = build_metadata_index(self.profile, self.config)
                if query:
                    page = idx.search_page(
                        query, folder=remote, mediatype=mtype, limit=limit, cursor=cursor
                    )
                else:
                    page = idx.list_dir_page(
                        remote,
                        limit=limit,
                        cursor=cursor,
                        sort=sort,
                        reverse=reverse,
                        mediatype=mtype,
                    )
                return page.to_dict(item_serializer=lambda i: i.to_public_dict())

            svc = self._make_service()
            try:
                if query:
                    page = svc.search_page(
                        query, folder=remote, mediatype=mtype, limit=limit, cursor=cursor
                    )
                else:
                    page = svc.list_dir_page(
                        remote,
                        limit=limit,
                        cursor=cursor,
                        sort=sort,
                        reverse=reverse,
                        mediatype=mtype,
                    )
                return page.to_dict(item_serializer=lambda i: i.to_public_dict())
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/items/copy":
            payload = self._parse_json_body(body)
            sources = payload.get("sources")
            dest = str(payload.get("destination", "")).strip()
            policy_raw = str(payload.get("policy", "fail")).strip().lower()
            if not isinstance(sources, list) or not sources:
                raise UsageError("'sources' must be a non-empty list of remote paths")
            if not dest:
                raise UsageError("'destination' folder is required")
            policy = {
                "fail": ConflictPolicy.FAIL,
                "force": ConflictPolicy.FORCE,
                "skip": ConflictPolicy.SKIP,
                "rename": ConflictPolicy.RENAME,
            }.get(policy_raw)
            if policy is None:
                raise UsageError(f"invalid policy {policy_raw!r}")

            store = JobStore(self.profile)
            job_items = [
                JobItem(
                    item_key=f"copy:{normalize_remote(str(s))}",
                    action="copy",
                    remote_path=remote_join(dest, remote_basename(str(s))),
                    detail={"source": normalize_remote(str(s))},
                )
                for s in sources
            ]
            job = store.create(
                kind="copy",
                items=job_items,
                remote_root=normalize_remote(dest),
                base_url=self.config.base_url,
                state="active",
            )
            svc = self._make_service()
            try:
                for ji in job.items:
                    ji.attempts += 1
                    src_p = str(ji.detail.get("source", ""))
                    dst_p = str(ji.remote_path or dest)
                    try:
                        st = svc.copy(src_p, dst_p, policy=policy, recursive=True)
                        ji.status = "skipped" if st == "skipped" else "ok"
                    except AuthError as exc:
                        ji.status = "needs_session"
                        ji.error_code = "auth"
                        ji.error_message = redact(exc.message)
                        job.recompute_state()
                        store.save(job)
                        store.append_event(job.job_id, "needs_session", {"item_key": ji.item_key})
                        return job.to_dict(include_items=True)
                    except ConflictError as exc:
                        ji.status = "conflict"
                        ji.error_code = "conflict"
                        ji.error_message = redact(exc.message)
                    except O2CloudError as exc:
                        ji.status = "failed"
                        ji.error_code = exc.code
                        ji.error_message = redact(exc.message)
            finally:
                svc.close()
            job.recompute_state()
            store.save(job)
            store.append_event(
                job.job_id, "job_updated", {"state": job.state, "progress": job.progress()}
            )
            return job.to_dict(include_items=True)

        if verb == "POST" and path == "/api/v1/items/upload":
            payload = self._parse_json_body(body)
            remote_dir = normalize_remote(str(payload.get("remote", "/")))
            raw_name = str(payload.get("name", ""))
            name = raw_name.strip()
            b64 = str(payload.get("content_base64", ""))
            if (
                not name
                or raw_name != name
                or validate_local_component(name, profile="windows_ntfs")
            ):
                raise UsageError("invalid upload filename")
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                raise UsageError("content_base64 must be valid base64") from exc
            if len(raw_bytes) > self.max_upload_bytes:
                raise UsageError(f"upload exceeds max_upload_bytes ({self.max_upload_bytes})")
            svc = self._make_service()
            try:
                with tempfile.TemporaryDirectory(prefix="o2cloud-web-up-") as td:
                    td_root = Path(td).resolve()
                    src_file = td_root / name
                    if src_file.resolve().parent != td_root:
                        raise UsageError("invalid upload filename")
                    src_file.write_bytes(raw_bytes)
                    res = svc.upload([src_file], remote_dir, policy=ConflictPolicy.RENAME)
                return [r.to_dict() for r in res]
            finally:
                svc.close()

        if verb == "GET" and path.startswith("/api/v1/items/"):
            target_id = urllib.parse.unquote(path[len("/api/v1/items/") :])
            svc = self._make_service()
            try:
                return svc.stat(target_id).to_public_dict()
            finally:
                svc.close()

        # 4. Storage & Index refresh
        if verb == "GET" and path == "/api/v1/storage":
            remote = normalize_remote(_q1("remote", "/") or "/")
            svc = self._make_service()
            try:
                quota = svc.storage_quota().model_dump(mode="json")
                du = svc.du(remote, max_depth=1).model_dump(mode="json")
                idx = build_metadata_index(self.profile, self.config)
                cov = idx.coverage(remote)
                dedupe = idx.dedupe(remote) if cov.get("covered") else None
                return {
                    "quota": quota,
                    "du": du,
                    "cache_coverage": cov,
                    "dedupe": dedupe,
                }
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/index/refresh":
            payload = self._parse_json_body(body)
            remote = normalize_remote(str(payload.get("remote", "/")))
            svc = self._make_service()
            try:
                return build_metadata_index(self.profile, self.config).refresh(svc, remote)
            finally:
                svc.close()

        # 5. Durable Jobs & Conflicts
        if verb == "GET" and path == "/api/v1/jobs":
            state_f = _q1("state")
            limit = _parse_int_param(_q1("limit"), name="limit", default=50)
            cursor = _q1("cursor")
            jobs_page = JobStore(self.profile).list(state=state_f, limit=limit, cursor=cursor)
            return jobs_page.to_dict(item_serializer=lambda j: j.to_dict(include_items=False))

        if path.startswith("/api/v1/jobs/"):
            sub = path[len("/api/v1/jobs/") :].split("/")
            job_id = urllib.parse.unquote(sub[0])
            store = JobStore(self.profile)
            if verb == "GET" and len(sub) == 1:
                return store.get(job_id).to_dict(include_items=True)
            if verb == "GET" and len(sub) == 2 and sub[1] == "events":
                return {"job_id": job_id, "events": store.read_events(job_id)}
            if verb == "POST" and len(sub) == 2 and sub[1] == "pause":
                return store.pause(job_id).to_dict(include_items=True)
            if verb == "POST" and len(sub) == 2 and sub[1] == "cancel":
                return store.cancel(job_id).to_dict(include_items=True)
            if verb == "POST" and len(sub) == 2 and sub[1] == "retry":
                job, retryable = store.prepare_retry(job_id)
                out = job.to_dict(include_items=True)
                out["retryable_count"] = len(retryable)
                return out
            if verb == "POST" and len(sub) == 3 and sub[1] == "conflicts":
                item_key = urllib.parse.unquote(sub[2])
                payload = self._parse_json_body(body)
                choice = str(payload.get("choice", "")).strip().lower().replace("-", "_")
                if choice not in VALID_CONFLICT_CHOICES:
                    raise UsageError(f"invalid conflict resolution choice {choice!r}")
                return store.resolve_conflict(
                    job_id, item_key, cast(ConflictChoice, choice)
                ).to_dict(include_items=True)

        # 6. Shares & Trash
        if verb == "GET" and path == "/api/v1/shares":
            kind = _q1("type")
            svc = self._make_service()
            try:
                return [s.to_public_dict() for s in svc.share.list(kind=kind)]
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/shares":
            payload = self._parse_json_body(body)
            remotes = payload.get("remotes")
            expires = payload.get("expires")
            desc = str(payload.get("description", ""))
            if not isinstance(remotes, list) or not remotes:
                raise UsageError("'remotes' must be a non-empty list")
            svc = self._make_service()
            try:
                if len(remotes) == 1 and svc._safe_folder_exists(normalize_remote(str(remotes[0]))):
                    fid = svc.resolver.resolve_folder(normalize_remote(str(remotes[0])))
                    link = svc.share.create(
                        fid, expires_at=expires, description=desc, is_folder=True
                    )
                else:
                    ids = [svc.resolver.resolve_item(str(r)).id for r in remotes]
                    link = svc.share.create_media_set(ids, expires_at=expires, description=desc)
                return link.to_public_dict()
            finally:
                svc.close()

        if verb == "DELETE" and path.startswith("/api/v1/shares/"):
            share_id = urllib.parse.unquote(path[len("/api/v1/shares/") :])
            is_folder = (_q1("folder", "0") or "0") in ("1", "true", "yes")
            svc = self._make_service()
            try:
                svc.share.revoke(share_id, is_folder=is_folder)
                return {"revoked": share_id, "kind": "folder" if is_folder else "media"}
            finally:
                svc.close()

        if verb == "GET" and path == "/api/v1/trash":
            item_type = _q1("type")
            limit = _parse_int_param(_q1("limit"), name="limit", default=50)
            cursor = _q1("cursor")
            svc = self._make_service()
            try:
                trash_page = svc.trash.list_page(item_type=item_type, limit=limit, cursor=cursor)
                return trash_page.to_dict(item_serializer=lambda t: t.to_public_dict())
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/trash/restore":
            payload = self._parse_json_body(body)
            restore_ids = payload.get("ids")
            if not isinstance(restore_ids, list) or not restore_ids:
                raise UsageError("'ids' must be a non-empty list of trashed item IDs")
            svc = self._make_service()
            try:
                items = svc.trash.restore_many(
                    [str(i) for i in restore_ids], item_type=payload.get("type")
                )
                return [i.to_dict() for i in items]
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/trash/empty":
            payload = self._parse_json_body(body)
            if payload.get("confirm") is not True:
                raise UsageError("permanent trash empty requires {'confirm': true}")
            svc = self._make_service()
            try:
                removed = svc.trash.empty()
                return {"emptied": True, "removed": removed, "profile": self.profile}
            finally:
                svc.close()

        # 7. Diagnostics & Preferences
        if verb == "GET" and path == "/api/v1/doctor":
            online = (_q1("online", "0") or "0") in ("1", "true", "yes")
            doc_svc: O2CloudService | None = self._make_service() if online else None
            try:
                checks = [
                    it.to_dict()
                    for it in run_doctor(
                        self.profile,
                        self.config,
                        self.secrets_store,
                        online=online,
                        service=doc_svc,
                    )
                ]
            finally:
                if doc_svc is not None:
                    doc_svc.close()
            return {
                "profile": self.profile,
                "version": __version__,
                "lang": self.lang,
                "read_only": self.read_only,
                "base_url": self.config.base_url,
                "default_download_dir": self.config.default_download_dir,
                "checks": checks,
            }

        raise NotFoundError(f"unsupported API endpoint: {verb} {path}")


def make_web_handler_class(app: LocalWebApp) -> type[BaseHTTPRequestHandler]:
    """Return a ``BaseHTTPRequestHandler`` subclass serving :class:`LocalWebApp`."""

    class _WebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            with contextlib.suppress(OSError, AttributeError):
                self.connection.settimeout(HTTP_SOCKET_TIMEOUT_S)

        def _dispatch(self) -> None:
            req_hdrs = dict(self.headers.items())
            srv_port = getattr(self.server, "server_port", None)
            expected_port = srv_port if isinstance(srv_port, int) and srv_port > 0 else None
            host_err = app._check_host(
                {k.lower(): v for k, v in req_hdrs.items()},
                require_host=True,
                expected_port=expected_port,
            )
            if host_err is not None:
                self.send_response(host_err.status)
                for k, v in host_err.headers.items():
                    if not any(ch in k for ch in ("\r", "\n", "\x00")):
                        self.send_header(k, _sanitize_header_value(v))
                self.send_header("Content-Length", str(len(host_err.body)))
                self.end_headers()
                if self.command.upper() != "HEAD" and host_err.body:
                    self.wfile.write(host_err.body)
                return
            raw_len = self.headers.get("Content-Length")
            content_len = int(raw_len) if (raw_len and raw_len.isdigit()) else 0
            if content_len > app.max_upload_bytes * 2:
                msg = b'{"ok":false,"error":{"code":"usage","message":"body too large"}}'
                self.send_response(413)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return
            body = self.rfile.read(content_len) if content_len > 0 else b""
            resp = app.handle(
                self.command,
                self.path,
                req_hdrs,
                body,
                require_host=True,
                expected_port=expected_port,
            )
            self.send_response(resp.status)
            for k, v in resp.headers.items():
                if not any(ch in k for ch in ("\r", "\n", "\x00")):
                    self.send_header(k, _sanitize_header_value(v))
            self.send_header("Content-Length", str(len(resp.body)))
            self.end_headers()
            if self.command.upper() != "HEAD" and resp.body:
                self.wfile.write(resp.body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _log.debug("web: " + format, *args)

        do_GET = _dispatch
        do_HEAD = _dispatch
        do_POST = _dispatch
        do_DELETE = _dispatch

    return _WebHandler


class _BoundedWebHTTPServer(ThreadingHTTPServer):
    """``ThreadingHTTPServer`` capping simultaneous request-handling threads."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        max_threads: int = DEFAULT_MAX_HTTP_THREADS,
    ) -> None:
        self._thread_sem = threading.BoundedSemaphore(max(1, max_threads))
        super().__init__(server_address, handler_cls)

    def process_request(self, request: object, client_address: object) -> None:
        self._thread_sem.acquire()
        try:
            super().process_request(request, client_address)  # type: ignore[arg-type]
        except Exception:
            self._thread_sem.release()
            raise

    def process_request_thread(self, request: object, client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)  # type: ignore[arg-type]
        finally:
            self._thread_sem.release()


def create_web_server(
    app: LocalWebApp,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a loopback-only ``ThreadingHTTPServer`` for the local Web Console."""
    if host not in _LOOPBACK_HOSTS:
        raise UsageError(
            f"o2cloud serve web is strictly loopback-only (got host={host!r}); "
            "bind to 127.0.0.1 or localhost"
        )
    server = _BoundedWebHTTPServer((host, port), make_web_handler_class(app))
    app.bound_host = host
    app.bound_port = int(server.server_address[1])
    return server


__all__ = [
    "DEFAULT_MAX_UPLOAD_BYTES",
    "LocalWebApp",
    "WebApiResponse",
    "build_openapi_spec",
    "create_web_server",
    "make_web_handler_class",
]
