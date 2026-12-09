"""Per-profile SQLite WAL metadata index with branch coverage & origin isolation (P0-05/P11.1).

Stores **only non-secret** folder and file metadata (paths, ids, sizes, etags,
dates, mediatypes — **never** signed download URLs or credentials) under
``<state_dir>/<profile>/index.db`` with user-only permissions (``0700`` dir /
``0600`` DB + WAL/SHM).

Schema v2 tracks per-branch coverage (``branches`` table) with generation,
completeness status (``complete`` | ``partial``), timestamp, ``base_url``, and
``account_id`` so callers clearly distinguish:
* ``missing``   — index DB does not exist
* ``uncovered`` — requested branch was never indexed (never silently returns ``[]``!)
* ``empty``     — branch is covered and genuinely contains zero items
* ``complete``  — branch is covered, complete, and fresh
* ``partial``   — branch was indexed from an incomplete SAPI walk
* ``stale``     — branch exceeds caller's freshness threshold
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import sqlite3
import tempfile
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._fs_private import precreate_private_file
from .api.models import DiskUsage, MediaItem
from .config import DEFAULT_PROFILE, AppConfig, state_dir
from .errors import ConflictError, NotFoundError, UsageError
from .output import matches_size
from .pagination import (
    DEFAULT_PAGE_LIMIT,
    PageResult,
    compute_filters_hash,
    decode_cursor,
    encode_cursor,
    validate_limit,
)
from .paths import normalize_remote, remote_join, remote_parent
from .secrets import normalize_profile
from .service import (
    _VALID_LS_TYPES,
    _VALID_MEDIA_TYPES,
    _VALID_SORT_KEYS,
    O2CloudService,
    _sort_entries,
    compute_dedupe_report,
)

INDEX_SCHEMA_VERSION = 2

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS branches (
    root_path TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    reasons TEXT NOT NULL,
    refreshed_at TEXT NOT NULL,
    base_url TEXT,
    account_id TEXT
);
CREATE TABLE IF NOT EXISTS entries (
    path TEXT PRIMARY KEY,
    id TEXT NOT NULL,
    parent_path TEXT NOT NULL,
    folder_id TEXT,
    name TEXT,
    mediatype TEXT NOT NULL,
    size INTEGER,
    etag TEXT,
    date INTEGER
);
CREATE INDEX IF NOT EXISTS idx_entries_parent ON entries(parent_path);
CREATE INDEX IF NOT EXISTS idx_entries_parent_path ON entries(parent_path, path);
CREATE INDEX IF NOT EXISTS idx_entries_parent_size ON entries(parent_path, size, path);
CREATE INDEX IF NOT EXISTS idx_entries_parent_date ON entries(parent_path, date, path);
CREATE INDEX IF NOT EXISTS idx_entries_type ON entries(mediatype);
CREATE INDEX IF NOT EXISTS idx_entries_type_size ON entries(mediatype, size, path);
CREATE INDEX IF NOT EXISTS idx_entries_etag ON entries(etag);
CREATE INDEX IF NOT EXISTS idx_entries_name ON entries(name COLLATE NOCASE);
"""


def _norm_fold(value: str | None) -> str:
    if not value:
        return ""
    return unicodedata.normalize("NFC", value).casefold()


def _sql_match_sub(name: str | None, item_id: str | None, path: str | None, needle: str) -> int:
    n = _norm_fold(needle)
    for hay in (name, item_id, path):
        if hay and n in _norm_fold(hay):
            return 1
    return 0


def _sql_match_glob(name: str | None, item_id: str | None, path: str | None, pattern: str) -> int:
    p = _norm_fold(pattern)
    for hay in (name, item_id, path):
        if hay and fnmatch.fnmatchcase(_norm_fold(hay), p):
            return 1
    return 0


def _escape_like_contains(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _like_prefix(norm: str) -> str:
    """Escape SQL LIKE wildcards in *norm* and return a subtree prefix pattern."""
    escaped = norm.rstrip("/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "/%"


def _path_is_within(child: str, ancestor: str) -> bool:
    c = normalize_remote(child)
    a = normalize_remote(ancestor)
    if a == "/":
        return True
    return c == a or c.startswith(a.rstrip("/") + "/")


def index_path(profile: str = DEFAULT_PROFILE) -> Path:
    """Path to the per-profile SQLite WAL metadata index."""
    return state_dir(profile) / "index.db"


class MetadataIndex:
    """SQLite WAL-backed local metadata cache for one o2cloud profile."""

    def __init__(
        self,
        profile: str = DEFAULT_PROFILE,
        *,
        path: Path | None = None,
        base_url: str | None = None,
        account_id: str | None = None,
    ) -> None:
        self.profile = normalize_profile(profile)
        self.path = path if path is not None else index_path(self.profile)
        self.base_url = base_url.rstrip("/").lower() if base_url else None
        self.account_id = account_id.strip() if account_id else None

    def _harden_permissions(self) -> None:
        with contextlib.suppress(OSError):
            self.path.parent.chmod(0o700)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                with contextlib.suppress(OSError):
                    p.chmod(0o600)

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        if create:
            precreate_private_file(self.path)
        elif not self.path.exists():
            raise NotFoundError(
                "local metadata index not found — run 'o2cloud index refresh' first",
                detail={"index": str(self.path), "coverage_state": "missing"},
            )
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        if create:
            conn.executescript(_SCHEMA_SQL)
        else:
            # Non-destructive v1 -> v2 migration if 'branches' table doesn't exist yet.
            self._ensure_v2_migrated(conn)
        self._harden_permissions()
        return conn

    def _ensure_v2_migrated(self, conn: sqlite3.Connection) -> None:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='branches'"
        ).fetchone()
        if tbl is not None:
            return
        with conn:
            conn.executescript(_SCHEMA_SQL)
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            last_remote = normalize_remote(meta.get("last_remote", "/"))
            refreshed_at = meta.get("refreshed_at") or datetime.now(UTC).isoformat()
            conn.execute(
                """
                INSERT OR REPLACE INTO branches
                    (root_path, generation, status, reasons, refreshed_at, base_url, account_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    last_remote,
                    1,
                    "complete",
                    "[]",
                    refreshed_at,
                    meta.get("base_url"),
                    meta.get("account_id"),
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(INDEX_SCHEMA_VERSION)),
            )

    def _verify_origin_scope(self, conn: sqlite3.Connection) -> None:
        """Refuse reading/merging an index belonging to a different origin or account (P0-05)."""
        meta = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM meta").fetchall()
        }
        stored_origin = (meta.get("base_url") or "").rstrip("/").lower()
        if self.base_url and stored_origin and stored_origin != self.base_url:
            raise ConflictError(
                f"local index for profile '{self.profile}' belongs to origin {stored_origin!r}, "
                f"not {self.base_url!r} — run 'o2cloud index clear' or use a separate --profile",
                detail={
                    "profile": self.profile,
                    "stored_base_url": stored_origin,
                    "expected_base_url": self.base_url,
                },
            )
        stored_acct = (meta.get("account_id") or "").strip()
        if self.account_id and stored_acct and stored_acct != self.account_id:
            raise ConflictError(
                f"local index for profile '{self.profile}' belongs to account {stored_acct!r}, "
                f"not {self.account_id!r} — run 'o2cloud index clear' or use a separate --profile",
                detail={
                    "profile": self.profile,
                    "stored_account_id": stored_acct,
                    "expected_account_id": self.account_id,
                },
            )

    def refresh(
        self,
        service: O2CloudService,
        remote: str = "/",
        *,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """Crawl *remote* via *service* and atomically update the SQLite WAL index."""
        started_at = datetime.now(UTC).isoformat()
        norm = normalize_remote(remote)
        entries, complete, issues = service.tree_with_status(norm, detail=True)
        eff_base_url = service.config.base_url.rstrip("/").lower()
        return self.populate_entries(
            norm,
            entries,
            complete=complete,
            issues=issues,
            base_url=eff_base_url,
            account_id=account_id,
            started_at=started_at,
        )

    def populate_entries(
        self,
        remote: str,
        entries: Sequence[MediaItem],
        *,
        complete: bool = True,
        issues: list[str] | None = None,
        base_url: str | None = None,
        account_id: str | None = None,
        started_at: str | None = None,
    ) -> dict[str, Any]:
        """Atomically persist *entries* for *remote* into SQLite with out-of-order guard."""
        norm = normalize_remote(remote)
        refreshed_at = datetime.now(UTC).isoformat()
        eff_started = started_at or refreshed_at
        eff_base_url = (base_url or self.base_url or AppConfig().base_url).rstrip("/").lower()
        eff_acct = (account_id or self.account_id or "").strip() or None
        eff_issues = list(issues or [])

        rows: list[tuple[Any, ...]] = []
        for entry in entries:
            full_path = normalize_remote(entry.path or remote_join(norm, entry.name or entry.id))
            parent = remote_parent(full_path)
            rows.append(
                (
                    full_path,
                    entry.id,
                    parent,
                    entry.folder_id,
                    entry.name,
                    entry.mediatype or "file",
                    entry.size,
                    entry.etag,
                    entry.date,
                )
            )

        with contextlib.closing(self._connect(create=True)) as conn, conn:
            # Guard against silently mixing two different origins/accounts in one index DB.
            existing_meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            stored_origin = (existing_meta.get("base_url") or "").rstrip("/").lower()
            stored_acct = (existing_meta.get("account_id") or "").strip()
            if (stored_origin and stored_origin != eff_base_url) or (
                stored_acct and eff_acct and stored_acct != eff_acct
            ):
                raise ConflictError(
                    f"local index for profile '{self.profile}' belongs to a different "
                    "origin/account — run 'o2cloud index clear' or switch --profile first",
                    detail={
                        "stored_base_url": stored_origin,
                        "new_base_url": eff_base_url,
                        "stored_account_id": stored_acct or None,
                        "new_account_id": eff_acct,
                    },
                )

            prev_row = conn.execute(
                "SELECT generation, refreshed_at, status FROM branches WHERE root_path = ?",
                (norm,),
            ).fetchone()
            # Out-of-order refresh protection: an older refresh must never replace a newer commit.
            if prev_row is not None and str(prev_row["refreshed_at"]) > eff_started:
                return {
                    "profile": self.profile,
                    "remote": norm,
                    "db_path": str(self.path),
                    "refreshed_at": str(prev_row["refreshed_at"]),
                    "generation": int(prev_row["generation"]),
                    "coverage_state": str(prev_row["status"]),
                    "incomplete_reasons": eff_issues,
                    "stale_refresh_skipped": True,
                    "files": int(existing_meta.get("files", "0")),
                    "folders": int(existing_meta.get("folders", "0")),
                    "total_bytes": int(existing_meta.get("total_bytes", "0")),
                }
            generation = (int(prev_row["generation"]) + 1) if prev_row is not None else 1

            if norm == "/":
                conn.execute("DELETE FROM entries")
                conn.execute("DELETE FROM branches")
            else:
                conn.execute(
                    "DELETE FROM entries WHERE path LIKE ? ESCAPE '\\'",
                    (_like_prefix(norm),),
                )
                # Remove narrower child branches now subsumed by this fresher ancestor refresh.
                conn.execute(
                    "DELETE FROM branches WHERE root_path LIKE ? ESCAPE '\\'",
                    (_like_prefix(norm),),
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO entries
                    (path, id, parent_path, folder_id, name, mediatype, size, etag, date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            branch_status = "complete" if complete else "partial"
            conn.execute(
                """
                INSERT OR REPLACE INTO branches
                    (root_path, generation, status, reasons, refreshed_at, base_url, account_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm,
                    generation,
                    branch_status,
                    json.dumps(eff_issues),
                    refreshed_at,
                    eff_base_url,
                    eff_acct,
                ),
            )
            totals = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN mediatype = 'folder' THEN 1 ELSE 0 END) AS folders,
                    SUM(CASE WHEN mediatype != 'folder' THEN 1 ELSE 0 END) AS files,
                    COALESCE(
                        SUM(CASE WHEN mediatype != 'folder' THEN size ELSE 0 END), 0
                    ) AS bytes
                FROM entries
                """
            ).fetchone()
            folder_count = int(totals["folders"] or 0)
            file_count = int(totals["files"] or 0)
            total_bytes = int(totals["bytes"] or 0)
            meta_pairs = [
                ("schema_version", str(INDEX_SCHEMA_VERSION)),
                ("profile", self.profile),
                ("base_url", eff_base_url),
                ("last_remote", norm),
                ("refreshed_at", refreshed_at),
                ("files", str(file_count)),
                ("folders", str(folder_count)),
                ("total_bytes", str(total_bytes)),
            ]
            if eff_acct:
                meta_pairs.append(("account_id", eff_acct))
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                meta_pairs,
            )

        self._harden_permissions()
        return {
            "profile": self.profile,
            "remote": norm,
            "db_path": str(self.path),
            "refreshed_at": refreshed_at,
            "generation": generation,
            "coverage_state": branch_status,
            "incomplete_reasons": eff_issues,
            "stale_refresh_skipped": False,
            "files": file_count,
            "folders": folder_count,
            "total_bytes": total_bytes,
        }

    def coverage(self, remote: str = "/", *, max_age_s: float | None = None) -> dict[str, Any]:
        """Inspect branch coverage, completeness, and staleness for *remote* (offline)."""
        norm = normalize_remote(remote)
        if not self.path.exists():
            return {
                "remote": norm,
                "state": "missing",
                "covered": False,
                "branch_root": None,
                "generation": 0,
                "refreshed_at": None,
                "reasons": [],
            }
        with contextlib.closing(self._connect(create=False)) as conn:
            self._verify_origin_scope(conn)
            branches = conn.execute(
                "SELECT root_path, generation, status, reasons, refreshed_at FROM branches"
            ).fetchall()
            covering = [b for b in branches if _path_is_within(norm, str(b["root_path"]))]
            if not covering:
                return {
                    "remote": norm,
                    "state": "uncovered",
                    "covered": False,
                    "branch_root": None,
                    "generation": 0,
                    "refreshed_at": None,
                    "reasons": ["branch_not_indexed"],
                }
            # Pick the most specific covering branch (longest root_path).
            best = max(covering, key=lambda b: len(str(b["root_path"])))
            refreshed_at = str(best["refreshed_at"])
            status = str(best["status"])
            reasons: list[str] = json.loads(str(best["reasons"] or "[]"))
            state = status
            if max_age_s is not None and max_age_s >= 0:
                try:
                    dt = datetime.fromisoformat(refreshed_at)
                    age_s = (datetime.now(UTC) - dt).total_seconds()
                    if age_s > max_age_s:
                        state = "stale"
                except ValueError:
                    pass
            if state == "complete":
                if norm == "/":
                    cnt = int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
                else:
                    cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM entries WHERE path LIKE ? ESCAPE '\\'",
                            (_like_prefix(norm),),
                        ).fetchone()[0]
                    )
                if cnt == 0:
                    state = "empty"
            return {
                "remote": norm,
                "state": state,
                "covered": True,
                "branch_root": str(best["root_path"]),
                "generation": int(best["generation"]),
                "refreshed_at": refreshed_at,
                "reasons": reasons,
            }

    def status(self) -> dict[str, Any]:
        """Inspect local index metadata & branch coverage without touching the network."""
        if not self.path.exists():
            return {
                "profile": self.profile,
                "db_path": str(self.path),
                "initialized": False,
                "coverage_state": "missing",
                "db_bytes": 0,
                "files": 0,
                "folders": 0,
                "total_bytes": 0,
                "refreshed_at": None,
                "base_url": None,
                "account_id": None,
                "branches": [],
            }
        with contextlib.closing(self._connect(create=False)) as conn:
            self._verify_origin_scope(conn)
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            branches = [
                {
                    "root_path": str(r["root_path"]),
                    "generation": int(r["generation"]),
                    "status": str(r["status"]),
                    "reasons": json.loads(str(r["reasons"] or "[]")),
                    "refreshed_at": str(r["refreshed_at"]),
                }
                for r in conn.execute(
                    "SELECT root_path, generation, status, reasons, refreshed_at "
                    "FROM branches ORDER BY root_path"
                ).fetchall()
            ]
        has_root = any(b["root_path"] == "/" for b in branches)
        any_partial = any(b["status"] != "complete" for b in branches)
        cov_state = "partial" if (any_partial or not has_root) else "complete"
        return {
            "profile": self.profile,
            "db_path": str(self.path),
            "initialized": True,
            "schema_version": int(meta.get("schema_version", str(INDEX_SCHEMA_VERSION))),
            "coverage_state": cov_state,
            "db_bytes": self.path.stat().st_size,
            "files": int(meta.get("files", "0")),
            "folders": int(meta.get("folders", "0")),
            "total_bytes": int(meta.get("total_bytes", "0")),
            "refreshed_at": meta.get("refreshed_at"),
            "base_url": meta.get("base_url"),
            "account_id": meta.get("account_id"),
            "branches": branches,
        }

    def clear(self) -> dict[str, Any]:
        """Delete the local SQLite index (never touches remote files)."""
        removed = False
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            if candidate.exists():
                candidate.unlink()
                if suffix == "":
                    removed = True
        return {"profile": self.profile, "db_path": str(self.path), "removed": removed}

    def _assert_covered(self, conn: sqlite3.Connection, norm: str) -> None:
        branches = conn.execute("SELECT root_path FROM branches").fetchall()
        if not any(_path_is_within(norm, str(b["root_path"])) for b in branches):
            indexed = [str(b["root_path"]) for b in branches]
            raise NotFoundError(
                f"remote path '{norm}' is not covered by the local index "
                f"(indexed branches: {indexed or ['none']}) — run 'o2cloud index refresh {norm}'",
                detail={"remote": norm, "coverage_state": "uncovered", "indexed_branches": indexed},
            )

    def list_entries(self, remote: str = "/", *, recursive: bool = True) -> list[MediaItem]:
        """Read indexed items under *remote* directly from SQLite (enforcing coverage)."""
        norm = normalize_remote(remote)
        with contextlib.closing(self._connect(create=False)) as conn:
            self._verify_origin_scope(conn)
            self._assert_covered(conn, norm)
            if not recursive:
                rows = conn.execute(
                    "SELECT * FROM entries WHERE parent_path = ? ORDER BY path",
                    (norm,),
                ).fetchall()
            elif norm == "/":
                rows = conn.execute("SELECT * FROM entries ORDER BY path").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM entries WHERE path LIKE ? ESCAPE '\\' ORDER BY path",
                    (_like_prefix(norm),),
                ).fetchall()
        return [_row_to_item(r) for r in rows]

    def list_dir(
        self,
        remote: str = "/",
        *,
        sort: str | None = None,
        reverse: bool = False,
        mediatype: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> list[MediaItem]:
        """List direct children of *remote* from the SQLite index."""
        if sort is not None and sort not in _VALID_SORT_KEYS:
            raise UsageError(f"invalid --sort value {sort!r} (choose from: name, size, date)")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        entries = self.list_entries(remote, recursive=False)
        if mediatype is not None:
            entries = [e for e in entries if e.mediatype == mediatype]
        if min_size is not None or max_size is not None:
            entries = [
                e for e in entries if matches_size(e.size, min_size=min_size, max_size=max_size)
            ]
        return _sort_entries(entries, sort=sort, reverse=reverse)

    def list_dir_page(
        self,
        remote: str = "/",
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
        sort: str | None = None,
        reverse: bool = False,
        mediatype: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        max_age_s: float | None = None,
    ) -> PageResult[MediaItem]:
        """SQL-pushed paginated directory listing with opaque cursor and coverage metadata."""
        eff_limit = validate_limit(limit)
        if sort is not None and sort not in _VALID_SORT_KEYS:
            raise UsageError(f"invalid --sort value {sort!r} (choose from: name, size, date)")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")

        norm = normalize_remote(remote)
        cov = self.coverage(norm, max_age_s=max_age_s)
        if not cov["covered"]:
            raise NotFoundError(
                f"remote path '{norm}' is not covered by the local index — "
                f"run 'o2cloud index refresh {norm}'",
                detail={"remote": norm, "coverage_state": cov["state"]},
            )
        gen = int(cov["generation"])
        scope = f"index:ls:{self.profile}:{norm}"
        fhash = compute_filters_hash(
            {
                "sort": sort,
                "reverse": reverse,
                "mediatype": mediatype,
                "min_size": min_size,
                "max_size": max_size,
            }
        )
        tok = decode_cursor(
            cursor,
            expected_scope=scope,
            expected_filters_hash=fhash,
            expected_generation=gen,
        )

        clauses = ["parent_path = ?"]
        params: list[Any] = [norm]
        if mediatype is not None:
            clauses.append("mediatype = ?")
            params.append(mediatype)
        if min_size is not None:
            clauses.append("size IS NOT NULL AND size >= ?")
            params.append(min_size)
        if max_size is not None:
            clauses.append("size IS NOT NULL AND size <= ?")
            params.append(max_size)

        direction = "DESC" if reverse else "ASC"
        if sort == "size":
            order_sql = f"COALESCE(size, -1) {direction}, LOWER(COALESCE(name, '')) ASC, path ASC"
        elif sort == "date":
            order_sql = f"COALESCE(date, -1) {direction}, LOWER(COALESCE(name, '')) ASC, path ASC"
        elif sort == "name":
            order_sql = f"LOWER(COALESCE(name, '')) {direction}, path {direction}"
        else:
            order_sql = (
                "CASE WHEN mediatype = 'folder' THEN 0 ELSE 1 END ASC, "
                f"LOWER(COALESCE(name, '')) {direction}, path {direction}"
            )

        sql = (
            f"SELECT * FROM entries WHERE {' AND '.join(clauses)} "  # noqa: S608 - fixed ? clauses
            f"ORDER BY {order_sql} LIMIT ? OFFSET ?"
        )
        params.extend([eff_limit + 1, tok.offset])

        with contextlib.closing(self._connect(create=False)) as conn:
            self._verify_origin_scope(conn)
            rows = conn.execute(sql, params).fetchall()

        has_more = len(rows) > eff_limit
        page_items = [_row_to_item(r) for r in rows[:eff_limit]]
        next_cur = (
            encode_cursor(
                offset=tok.offset + eff_limit,
                scope=scope,
                filters_hash=fhash,
                generation=gen,
            )
            if has_more
            else None
        )
        is_partial = cov["state"] == "partial"
        return PageResult(
            items=page_items,
            next_cursor=next_cur,
            limit=eff_limit,
            incomplete=is_partial,
            truncated_reason=(
                "provider_incomplete" if is_partial else ("page_limit" if has_more else None)
            ),
            coverage_state=str(cov["state"]),
            generation=gen,
            reasons=list(cov.get("reasons") or []),
        )

    def search_page(
        self,
        query: str,
        *,
        folder: str | None = None,
        mediatype: str | None = None,
        use_glob: bool = False,
        min_size: int | None = None,
        max_size: int | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
        max_age_s: float | None = None,
    ) -> PageResult[MediaItem]:
        """SQL-pushed paginated offline search with Unicode/glob parity and opaque cursor."""
        eff_limit = validate_limit(limit)
        if mediatype is not None and mediatype not in _VALID_MEDIA_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} (choose from: file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")

        norm_folder = normalize_remote(folder or "/")
        cov = self.coverage(norm_folder, max_age_s=max_age_s)
        if not cov["covered"]:
            raise NotFoundError(
                f"remote path '{norm_folder}' is not covered by the local index — "
                f"run 'o2cloud index refresh {norm_folder}'",
                detail={"remote": norm_folder, "coverage_state": cov["state"]},
            )
        gen = int(cov["generation"])
        scope = f"index:search:{self.profile}:{norm_folder}"
        fhash = compute_filters_hash(
            {
                "query": query,
                "mediatype": mediatype,
                "use_glob": use_glob,
                "min_size": min_size,
                "max_size": max_size,
            }
        )
        tok = decode_cursor(
            cursor,
            expected_scope=scope,
            expected_filters_hash=fhash,
            expected_generation=gen,
        )

        clauses: list[str] = ["mediatype != 'folder'"]
        params: list[Any] = []
        if norm_folder != "/":
            clauses.append("path LIKE ? ESCAPE '\\'")
            params.append(_like_prefix(norm_folder))
        if mediatype is not None:
            clauses.append("mediatype = ?")
            params.append(mediatype)
        if min_size is not None:
            clauses.append("size IS NOT NULL AND size >= ?")
            params.append(min_size)
        if max_size is not None:
            clauses.append("size IS NOT NULL AND size <= ?")
            params.append(max_size)

        if use_glob:
            clauses.append("o2_match_glob(name, id, path, ?) = 1")
            params.append(query)
        elif query.isascii():
            # Fast pure-SQL case-insensitive substring prefilter for ASCII (exact parity!).
            pat = _escape_like_contains(query)
            clauses.append(
                "(COALESCE(name, '') LIKE ? ESCAPE '\\' "
                "OR id LIKE ? ESCAPE '\\' "
                "OR path LIKE ? ESCAPE '\\')"
            )
            params.extend([pat, pat, pat])
        else:
            clauses.append("o2_match_sub(name, id, path, ?) = 1")
            params.append(query)

        sql = (
            f"SELECT * FROM entries WHERE {' AND '.join(clauses)} "  # noqa: S608 - fixed ? clauses
            "ORDER BY path ASC LIMIT ? OFFSET ?"
        )
        params.extend([eff_limit + 1, tok.offset])

        with contextlib.closing(self._connect(create=False)) as conn:
            self._verify_origin_scope(conn)
            conn.create_function("o2_match_sub", 4, _sql_match_sub, deterministic=True)
            conn.create_function("o2_match_glob", 4, _sql_match_glob, deterministic=True)
            rows = conn.execute(sql, params).fetchall()

        has_more = len(rows) > eff_limit
        page_items = [_row_to_item(r) for r in rows[:eff_limit]]
        next_cur = (
            encode_cursor(
                offset=tok.offset + eff_limit,
                scope=scope,
                filters_hash=fhash,
                generation=gen,
            )
            if has_more
            else None
        )
        is_partial = cov["state"] == "partial"
        return PageResult(
            items=page_items,
            next_cursor=next_cur,
            limit=eff_limit,
            incomplete=is_partial,
            truncated_reason=(
                "provider_incomplete" if is_partial else ("page_limit" if has_more else None)
            ),
            coverage_state=str(cov["state"]),
            generation=gen,
            reasons=list(cov.get("reasons") or []),
        )

    def search(
        self,
        query: str,
        *,
        folder: str | None = None,
        mediatype: str | None = None,
        use_glob: bool = False,
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> list[MediaItem]:
        """Offline SQLite search pushed into SQL across indexed media items."""
        if mediatype is not None and mediatype not in _VALID_MEDIA_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} (choose from: file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")

        norm_folder = normalize_remote(folder or "/")
        clauses: list[str] = ["mediatype != 'folder'"]
        params: list[Any] = []
        if norm_folder != "/":
            clauses.append("path LIKE ? ESCAPE '\\'")
            params.append(_like_prefix(norm_folder))
        if mediatype is not None:
            clauses.append("mediatype = ?")
            params.append(mediatype)
        if min_size is not None:
            clauses.append("size IS NOT NULL AND size >= ?")
            params.append(min_size)
        if max_size is not None:
            clauses.append("size IS NOT NULL AND size <= ?")
            params.append(max_size)

        if use_glob:
            clauses.append("o2_match_glob(name, id, path, ?) = 1")
            params.append(query)
        elif query.isascii():
            pat = _escape_like_contains(query)
            clauses.append(
                "(COALESCE(name, '') LIKE ? ESCAPE '\\' "
                "OR id LIKE ? ESCAPE '\\' "
                "OR path LIKE ? ESCAPE '\\')"
            )
            params.extend([pat, pat, pat])
        else:
            clauses.append("o2_match_sub(name, id, path, ?) = 1")
            params.append(query)

        sql = (
            f"SELECT * FROM entries WHERE {' AND '.join(clauses)} "  # noqa: S608 - fixed ? clauses
            "ORDER BY path ASC"
        )
        with contextlib.closing(self._connect(create=False)) as conn:
            self._verify_origin_scope(conn)
            self._assert_covered(conn, norm_folder)
            conn.create_function("o2_match_sub", 4, _sql_match_sub, deterministic=True)
            conn.create_function("o2_match_glob", 4, _sql_match_glob, deterministic=True)
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_item(r) for r in rows]

    def export_inventory(self, output_path: Path, remote: str = "/") -> dict[str, Any]:
        """Export a portable, non-secret inventory snapshot JSON for backup/restore dry-run."""
        norm = normalize_remote(remote)
        cov = self.coverage(norm)
        if not cov["covered"]:
            raise NotFoundError(
                f"remote path '{norm}' is not covered by the local index — "
                f"run 'o2cloud index refresh {norm}'",
                detail={"remote": norm, "coverage_state": cov["state"]},
            )
        st = self.status()
        entries = self.list_entries(norm, recursive=True)
        files = sum(1 for e in entries if e.mediatype != "folder")
        folders = sum(1 for e in entries if e.mediatype == "folder")
        total_bytes = sum((e.size or 0) for e in entries if e.mediatype != "folder")
        payload = {
            "schema_version": 1,
            "exported_at": datetime.now(UTC).isoformat(),
            "profile": self.profile,
            "base_url": st.get("base_url"),
            "account_id": st.get("account_id"),
            "remote": norm,
            "coverage": cov,
            "files": files,
            "folders": folders,
            "total_bytes": total_bytes,
            "entries": [e.to_public_dict() for e in entries],
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(output_path.parent), prefix=".inv.", suffix=".tmp")
        tmp_path = Path(tmp)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            with contextlib.suppress(OSError):
                tmp_path.chmod(0o600)
            os.replace(tmp_path, output_path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
        return {
            "output": str(output_path),
            "profile": self.profile,
            "remote": norm,
            "coverage_state": cov["state"],
            "files": files,
            "folders": folders,
            "total_bytes": total_bytes,
        }

    def du(self, remote: str = "/", *, max_depth: int | None = None) -> DiskUsage:
        """Offline recursive disk-usage summary from the SQLite index."""
        if max_depth is not None and max_depth < 1:
            raise UsageError("--max-depth must be >= 1")
        norm = normalize_remote(remote)
        entries = self.list_entries(norm, recursive=True)
        prefix = norm.rstrip("/")
        depth_limit = max_depth if max_depth is not None else 1

        total_bytes = 0
        file_count = 0
        folder_count = 0
        by_type: dict[str, dict[str, int]] = {}
        folder_totals: dict[str, dict[str, int]] = {}

        for entry in entries:
            full = entry.path or remote_join(norm, entry.name or entry.id)
            rel = (
                full[len(prefix) + 1 :]
                if prefix and full.startswith(prefix + "/")
                else full.lstrip("/")
            )
            parts = [p for p in rel.split("/") if p]
            if entry.mediatype == "folder":
                folder_count += 1
                if parts:
                    folder_totals.setdefault("/".join(parts), {"bytes": 0, "files": 0})
                continue

            size = entry.size or 0
            total_bytes += size
            file_count += 1
            mtype = entry.mediatype or "file"
            bucket = by_type.setdefault(mtype, {"count": 0, "bytes": 0})
            bucket["count"] += 1
            bucket["bytes"] += size
            for idx in range(1, len(parts)):
                sub = "/".join(parts[:idx])
                agg = folder_totals.setdefault(sub, {"bytes": 0, "files": 0})
                agg["bytes"] += size
                agg["files"] += 1

        children: list[dict[str, object]] = [
            {
                "path": remote_join(norm, sub),
                "bytes": stats["bytes"],
                "files": stats["files"],
            }
            for sub, stats in sorted(
                (
                    (sub, stats)
                    for sub, stats in folder_totals.items()
                    if len(sub.split("/")) <= depth_limit
                ),
                key=lambda kv: (-kv[1]["bytes"], remote_join(norm, kv[0])),
            )
        ]

        return DiskUsage(
            path=norm,
            total_bytes=total_bytes,
            files=file_count,
            folders=folder_count,
            by_type=dict(sorted(by_type.items())),
            children=children,
        )

    def dedupe(
        self,
        remote: str = "/",
        *,
        by: str = "etag",
        keep: str = "oldest",
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> dict[str, Any]:
        """Offline duplicate audit over the SQLite index."""
        norm = normalize_remote(remote)
        entries = self.list_entries(norm, recursive=True)
        return compute_dedupe_report(
            entries,
            remote=norm,
            by=by,
            keep=keep,
            min_size=min_size,
            max_size=max_size,
        )


def _row_to_item(row: sqlite3.Row) -> MediaItem:
    return MediaItem(
        id=str(row["id"]),
        name=row["name"],
        path=row["path"],
        folder_id=row["folder_id"],
        mediatype=row["mediatype"],
        size=row["size"],
        etag=row["etag"],
        date=row["date"],
    )


def build_metadata_index(
    profile: str,
    config: AppConfig,
    *,
    account_id: str | None = None,
) -> MetadataIndex:
    """Build an origin/account-scoped :class:`MetadataIndex` for *profile* and *config*."""
    from .session import load_session

    norm = normalize_profile(profile)
    eff_origin = config.base_url.rstrip("/").lower()
    eff_acct = account_id.strip() if account_id else None
    if eff_acct is None:
        meta = load_session(norm)
        if (
            meta is not None
            and meta.account_id
            and (not meta.base_url or meta.base_url.rstrip("/").lower() == eff_origin)
        ):
            eff_acct = meta.account_id.strip() or None
    return MetadataIndex(norm, base_url=config.base_url, account_id=eff_acct)


__all__ = ["INDEX_SCHEMA_VERSION", "MetadataIndex", "build_metadata_index", "index_path"]
