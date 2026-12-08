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
import hmac
import json
import secrets
import tempfile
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
from .index import MetadataIndex
from .jobs import VALID_CONFLICT_CHOICES, ConflictChoice, JobItem, JobStore
from .logging import get_logger
from .paths import normalize_remote, remote_basename, remote_join
from .secrets import SecretStore
from .service import ConflictPolicy, O2CloudService
from .session import SessionMetadata, save_session
from .web_ui import render_web_console_html

_log = get_logger()

DEFAULT_MAX_UPLOAD_BYTES = 64 * 1024 * 1024  # 64 MiB per local web upload


@dataclass
class WebApiResponse:
    """HTTP response returned by :meth:`LocalWebApp.handle`."""

    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.body.decode("utf-8")))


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
    ) -> None:
        self._service_factory = service_factory
        self.profile = profile
        self.config = config if config is not None else load_config(profile)
        self.secrets_store = secrets_store if secrets_store is not None else SecretStore(profile)
        self.read_only = read_only
        self.lang = lang
        self.session_token = session_token or secrets.token_urlsafe(32)
        self.max_upload_bytes = max(1024, max_upload_bytes)

    def _check_token(self, headers: dict[str, str]) -> WebApiResponse | None:
        origin = headers.get("origin")
        if origin:
            parsed = urllib.parse.urlsplit(origin)
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return _json_response(
                    403,
                    {
                        "ok": False,
                        "error": {"code": "forbidden", "message": "cross-origin request blocked"},
                    },
                )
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
    ) -> WebApiResponse:
        """Route one HTTP request and return a :class:`WebApiResponse`."""
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        verb = method.upper()
        parsed = urllib.parse.urlsplit(raw_target)
        path = parsed.path or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        # Public local shell & OpenAPI document.
        if verb == "GET" and path in ("/", "/index.html"):
            page = render_web_console_html(
                session_token=self.session_token,
                profile=self.profile,
                version=__version__,
                lang=self.lang,
                read_only=self.read_only,
            ).encode("utf-8")
            return WebApiResponse(
                200,
                page,
                {
                    "Content-Type": "text/html; charset=utf-8",
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": (
                        "default-src 'self'; script-src 'unsafe-inline'; "
                        "style-src 'unsafe-inline'; connect-src 'self'"
                    ),
                    "X-Frame-Options": "DENY",
                },
            )

        if verb == "GET" and path == "/api/v1/openapi.json":
            return _json_response(200, build_openapi_spec())

        if not path.startswith("/api/v1/"):
            return _json_response(
                404,
                {"ok": False, "error": {"code": "not_found", "message": f"unknown route: {path}"}},
            )

        auth_err = self._check_token(hdrs)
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
            svc = self._service_factory()
            try:
                acct = svc.whoami()
                return {
                    "state": "authenticated",
                    "profile": self.profile,
                    "base_url": self.config.base_url,
                    "account": acct.model_dump(mode="json", by_alias=True),
                    "next_action": None,
                }
            except AuthError as exc:
                return {
                    "state": "needs_session",
                    "profile": self.profile,
                    "base_url": self.config.base_url,
                    "account": None,
                    "error": exc.message,
                    "next_action": "Import a valid session token/cookie or run 'o2cloud login'.",
                }
            except NetworkError as exc:
                return {
                    "state": "offline",
                    "profile": self.profile,
                    "base_url": self.config.base_url,
                    "account": None,
                    "error": exc.message,
                    "next_action": "Check network connection or browse offline via SQLite cache.",
                }
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/session/import":
            payload = self._parse_json_body(body)
            mode = str(payload.get("mode", "token")).strip().lower()
            value = str(payload.get("value", "")).strip()
            verify = bool(payload.get("verify", True))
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

            if verify:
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
                self.secrets_store.store_token(token, cookie=cookie_header)
                acct_id = str(acct.account_id or acct.username or acct.email or "") or None
                save_session(
                    SessionMetadata(
                        profile=self.profile,
                        base_url=self.config.base_url,
                        account_id=acct_id,
                    )
                )
                return {
                    "state": "authenticated",
                    "verified": True,
                    "profile": self.profile,
                    "account": acct.model_dump(mode="json", by_alias=True),
                }

            self.secrets_store.store_token(token, cookie=cookie_header)
            save_session(SessionMetadata(profile=self.profile, base_url=self.config.base_url))
            return {"state": "saved_unverified", "verified": False, "profile": self.profile}

        # 3. Items (paginated list/search + detail + copy job + upload)
        if verb == "GET" and path == "/api/v1/items":
            remote = normalize_remote(_q1("remote", "/") or "/")
            limit = int(_q1("limit", "50") or "50")
            cursor = _q1("cursor")
            sort = _q1("sort")
            reverse = (_q1("reverse", "0") or "0") in ("1", "true", "yes")
            mtype = _q1("type")
            query = _q1("q")
            use_cache = (_q1("cache", "0") or "0") in ("1", "true", "yes")

            if use_cache:
                idx = MetadataIndex(self.profile)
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

            svc = self._service_factory()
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
            svc = self._service_factory()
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
                        ji.error_message = exc.message
                        job.recompute_state()
                        store.save(job)
                        store.append_event(job.job_id, "needs_session", {"item_key": ji.item_key})
                        return job.to_dict(include_items=True)
                    except ConflictError as exc:
                        ji.status = "conflict"
                        ji.error_code = "conflict"
                        ji.error_message = exc.message
                    except O2CloudError as exc:
                        ji.status = "failed"
                        ji.error_code = exc.code
                        ji.error_message = exc.message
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
            name = str(payload.get("name", "")).strip()
            b64 = str(payload.get("content_base64", ""))
            if not name or "/" in name or "\\" in name:
                raise UsageError("invalid upload filename")
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                raise UsageError("content_base64 must be valid base64") from exc
            if len(raw_bytes) > self.max_upload_bytes:
                raise UsageError(f"upload exceeds max_upload_bytes ({self.max_upload_bytes})")
            svc = self._service_factory()
            try:
                with tempfile.TemporaryDirectory(prefix="o2cloud-web-up-") as td:
                    src_file = Path(td) / name
                    src_file.write_bytes(raw_bytes)
                    res = svc.upload([src_file], remote_dir, policy=ConflictPolicy.RENAME)
                return [r.to_dict() for r in res]
            finally:
                svc.close()

        if verb == "GET" and path.startswith("/api/v1/items/"):
            target_id = urllib.parse.unquote(path[len("/api/v1/items/") :])
            svc = self._service_factory()
            try:
                return svc.stat(target_id).to_public_dict()
            finally:
                svc.close()

        # 4. Storage & Index refresh
        if verb == "GET" and path == "/api/v1/storage":
            remote = normalize_remote(_q1("remote", "/") or "/")
            svc = self._service_factory()
            try:
                quota = svc.storage_quota().model_dump(mode="json")
                du = svc.du(remote, max_depth=1).model_dump(mode="json")
                idx = MetadataIndex(self.profile)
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
            svc = self._service_factory()
            try:
                return MetadataIndex(self.profile).refresh(svc, remote)
            finally:
                svc.close()

        # 5. Durable Jobs & Conflicts
        if verb == "GET" and path == "/api/v1/jobs":
            state_f = _q1("state")
            limit = int(_q1("limit", "50") or "50")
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
            svc = self._service_factory()
            try:
                return [s.model_dump(mode="json") for s in svc.share.list(kind=kind)]
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/shares":
            payload = self._parse_json_body(body)
            remotes = payload.get("remotes")
            expires = payload.get("expires")
            desc = str(payload.get("description", ""))
            if not isinstance(remotes, list) or not remotes:
                raise UsageError("'remotes' must be a non-empty list")
            svc = self._service_factory()
            try:
                if len(remotes) == 1 and svc._safe_folder_exists(normalize_remote(str(remotes[0]))):
                    fid = svc.resolver.resolve_folder(normalize_remote(str(remotes[0])))
                    link = svc.share.create(
                        fid, expires_at=expires, description=desc, is_folder=True
                    )
                else:
                    ids = [svc.resolver.resolve_item(str(r)).id for r in remotes]
                    link = svc.share.create_media_set(ids, expires_at=expires, description=desc)
                return link.model_dump(mode="json")
            finally:
                svc.close()

        if verb == "DELETE" and path.startswith("/api/v1/shares/"):
            share_id = urllib.parse.unquote(path[len("/api/v1/shares/") :])
            is_folder = (_q1("folder", "0") or "0") in ("1", "true", "yes")
            svc = self._service_factory()
            try:
                svc.share.revoke(share_id, is_folder=is_folder)
                return {"revoked": share_id, "kind": "folder" if is_folder else "media"}
            finally:
                svc.close()

        if verb == "GET" and path == "/api/v1/trash":
            item_type = _q1("type")
            limit = int(_q1("limit", "50") or "50")
            cursor = _q1("cursor")
            svc = self._service_factory()
            try:
                trash_page = svc.trash.list_page(item_type=item_type, limit=limit, cursor=cursor)
                return trash_page.to_dict(item_serializer=lambda t: t.model_dump(mode="json"))
            finally:
                svc.close()

        if verb == "POST" and path == "/api/v1/trash/restore":
            payload = self._parse_json_body(body)
            restore_ids = payload.get("ids")
            if not isinstance(restore_ids, list) or not restore_ids:
                raise UsageError("'ids' must be a non-empty list of trashed item IDs")
            svc = self._service_factory()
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
            svc = self._service_factory()
            try:
                removed = svc.trash.empty()
                return {"emptied": True, "removed": removed, "profile": self.profile}
            finally:
                svc.close()

        # 7. Diagnostics & Preferences
        if verb == "GET" and path == "/api/v1/doctor":
            online = (_q1("online", "0") or "0") in ("1", "true", "yes")
            doc_svc: O2CloudService | None = self._service_factory() if online else None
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

        def _dispatch(self) -> None:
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
            resp = app.handle(self.command, self.path, dict(self.headers.items()), body)
            self.send_response(resp.status)
            for k, v in resp.headers.items():
                self.send_header(k, v)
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


def create_web_server(
    app: LocalWebApp,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a loopback-only ``ThreadingHTTPServer`` for the local Web Console."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise UsageError(
            f"o2cloud serve web is strictly loopback-only (got host={host!r}); "
            "bind to 127.0.0.1 or localhost"
        )
    return ThreadingHTTPServer((host, port), make_web_handler_class(app))


__all__ = [
    "DEFAULT_MAX_UPLOAD_BYTES",
    "LocalWebApp",
    "WebApiResponse",
    "build_openapi_spec",
    "create_web_server",
    "make_web_handler_class",
]
