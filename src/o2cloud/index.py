"""Per-profile SQLite WAL metadata index for sub-millisecond offline queries.

Stores **only non-secret** folder and file metadata (paths, ids, sizes, etags,
dates, mediatypes) under ``<state_dir>/<profile>/index.db`` so ``search``,
``du``, ``dedupe``, ``tui --cache``, and WebDAV ``PROPFIND`` can run locally
without hammering SAPI on large accounts.
"""

from __future__ import annotations

import contextlib
import fnmatch
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .api.models import DiskUsage, MediaItem
from .config import DEFAULT_PROFILE, state_dir
from .errors import NotFoundError, UsageError
from .output import matches_size
from .paths import normalize_remote, remote_join, remote_parent
from .service import (
    _VALID_LS_TYPES,
    _VALID_MEDIA_TYPES,
    _VALID_SORT_KEYS,
    O2CloudService,
    _sort_entries,
    compute_dedupe_report,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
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
CREATE INDEX IF NOT EXISTS idx_entries_type ON entries(mediatype);
CREATE INDEX IF NOT EXISTS idx_entries_etag ON entries(etag);
CREATE INDEX IF NOT EXISTS idx_entries_name ON entries(name COLLATE NOCASE);
"""


def _like_prefix(norm: str) -> str:
    """Escape SQL LIKE wildcards in *norm* and return a subtree prefix pattern."""
    escaped = norm.rstrip("/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "/%"


def index_path(profile: str = DEFAULT_PROFILE) -> Path:
    """Path to the per-profile SQLite WAL metadata index."""
    return state_dir(profile) / "index.db"


class MetadataIndex:
    """SQLite WAL-backed local metadata cache for one o2cloud profile."""

    def __init__(self, profile: str = DEFAULT_PROFILE, *, path: Path | None = None) -> None:
        self.profile = profile
        self.path = path if path is not None else index_path(profile)

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.exists():
            raise NotFoundError(
                "local metadata index not found — run 'o2cloud index refresh' first",
                detail={"index": str(self.path)},
            )
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        if create:
            conn.executescript(_SCHEMA_SQL)
            with contextlib.suppress(OSError):
                self.path.chmod(0o600)
        return conn

    def refresh(self, service: O2CloudService, remote: str = "/") -> dict[str, Any]:
        """Crawl *remote* via *service* and atomically update the SQLite WAL index."""
        norm = normalize_remote(remote)
        entries = service.tree(norm, detail=True)
        refreshed_at = datetime.now(UTC).isoformat()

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
            if norm == "/":
                conn.execute("DELETE FROM entries")
            else:
                conn.execute(
                    "DELETE FROM entries WHERE path LIKE ? ESCAPE '\\'",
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
                ("profile", self.profile),
                ("base_url", service.config.base_url),
                ("last_remote", norm),
                ("refreshed_at", refreshed_at),
                ("files", str(file_count)),
                ("folders", str(folder_count)),
                ("total_bytes", str(total_bytes)),
            ]
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                meta_pairs,
            )

        return {
            "profile": self.profile,
            "remote": norm,
            "db_path": str(self.path),
            "refreshed_at": refreshed_at,
            "files": file_count,
            "folders": folder_count,
            "total_bytes": total_bytes,
        }

    def status(self) -> dict[str, Any]:
        """Inspect local index metadata without touching the network."""
        if not self.path.exists():
            return {
                "profile": self.profile,
                "db_path": str(self.path),
                "initialized": False,
                "db_bytes": 0,
                "files": 0,
                "folders": 0,
                "total_bytes": 0,
                "refreshed_at": None,
                "base_url": None,
            }
        with contextlib.closing(self._connect(create=False)) as conn:
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
        return {
            "profile": self.profile,
            "db_path": str(self.path),
            "initialized": True,
            "db_bytes": self.path.stat().st_size,
            "files": int(meta.get("files", "0")),
            "folders": int(meta.get("folders", "0")),
            "total_bytes": int(meta.get("total_bytes", "0")),
            "refreshed_at": meta.get("refreshed_at"),
            "base_url": meta.get("base_url"),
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

    def list_entries(self, remote: str = "/", *, recursive: bool = True) -> list[MediaItem]:
        """Read indexed items under *remote* directly from SQLite."""
        norm = normalize_remote(remote)
        with contextlib.closing(self._connect(create=False)) as conn:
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
        """Offline SQLite search across indexed media items."""
        if mediatype is not None and mediatype not in _VALID_MEDIA_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} (choose from: file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")

        entries = self.list_entries(folder or "/", recursive=True)
        needle = query.casefold()
        out: list[MediaItem] = []
        for item in entries:
            if item.mediatype == "folder":
                continue
            if mediatype is not None and item.mediatype != mediatype:
                continue
            if not matches_size(item.size, min_size=min_size, max_size=max_size):
                continue
            haystacks = [item.name or "", item.id, item.path or ""]
            if use_glob:
                matched = any(fnmatch.fnmatchcase(h.casefold(), needle) for h in haystacks if h)
            else:
                matched = any(needle in h.casefold() for h in haystacks)
            if matched:
                out.append(item)
        return out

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


__all__ = ["MetadataIndex", "index_path"]
