"""Public Python SDK entry point for ``o2cloud`` (P1-03).

Provides a context-managed :class:`O2CloudClient` sharing the exact same
domain logic, validators, allow-listed DTOs, and typed error taxonomy as the
CLI and MCP server:

.. code-block:: python

    from o2cloud import O2CloudClient, AuthError

    with O2CloudClient(profile="default") as client:
        quota = client.quota()
        items = client.ls("/")
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType
from typing import Any

from .config import DEFAULT_PROFILE, AppConfig, load_config
from .errors import (
    AuthError,
    ConflictError,
    NetworkError,
    NotFoundError,
    O2CloudError,
    PartialBatchError,
    QuotaError,
    RateLimitedError,
    ServerError,
    UsageError,
)
from .index import MetadataIndex
from .jobs import JobStore
from .output import BatchItem, parse_size
from .secrets import SecretStore, normalize_profile
from .service import ConflictPolicy, O2CloudService
from .sync import (
    ConflictResolution,
    SyncDirection,
    SyncEngine,
    reset_baseline,
    sync_status,
)

MAX_READ_TEXT_BYTES = 1024 * 1024  # 1 MiB hard cap for bounded text previews


def parse_conflict_policy(raw: str | ConflictPolicy | None) -> ConflictPolicy:
    """Shared conflict-policy validator used across SDK, CLI, and MCP."""
    if isinstance(raw, ConflictPolicy):
        return raw
    mapping = {
        "fail": ConflictPolicy.FAIL,
        "force": ConflictPolicy.FORCE,
        "skip": ConflictPolicy.SKIP,
        "rename": ConflictPolicy.RENAME,
    }
    key = (raw or "fail").strip().lower()
    if key not in mapping:
        raise UsageError(
            f"invalid conflict policy {raw!r} (choose from: fail, force, skip, rename)"
        )
    return mapping[key]


class O2CloudClient:
    """Context-managed public Python client for O2 Cloud."""

    def __init__(
        self,
        *,
        profile: str = DEFAULT_PROFILE,
        config: AppConfig | None = None,
        secrets: SecretStore | None = None,
        service: O2CloudService | None = None,
        bwlimit: str | int | None = None,
    ) -> None:
        self.profile = normalize_profile(profile)
        self.config = config if config is not None else load_config(self.profile)
        self.secrets = secrets if secrets is not None else SecretStore(self.profile)
        self._owns_service = service is None
        self.service = service if service is not None else O2CloudService(self.config, self.secrets)
        if bwlimit is not None:
            limit_bytes = parse_size(bwlimit) if isinstance(bwlimit, str) else int(bwlimit)
            if limit_bytes <= 0:
                raise UsageError("bwlimit must be > 0")
            self.service.set_bandwidth_limit(limit_bytes)

    def close(self) -> None:
        if self._owns_service:
            self.service.close()

    def __enter__(self) -> O2CloudClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # --- account & diagnostics --------------------------------------------
    def whoami(self) -> dict[str, Any]:
        return self.service.whoami().model_dump(mode="json", by_alias=True)

    def account(self) -> dict[str, Any]:
        acct = self.service.account()
        try:
            plans = self.service.plan()
        except O2CloudError:
            plans = []
        return {
            "account": acct.model_dump(mode="json", by_alias=True),
            "plans": [p.model_dump(mode="json") for p in plans],
        }

    def quota(self, *, counts: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = self.service.storage_quota().model_dump(mode="json")
        if counts:
            payload["counts"] = self.service.media_counts()
        return payload

    def doctor(self, *, online: bool = True) -> list[dict[str, Any]]:
        from .commands.doctor_cmd import run_doctor

        return [
            it.to_dict()
            for it in run_doctor(
                self.profile,
                self.config,
                self.secrets,
                online=online,
                service=self.service,
            )
        ]

    # --- read / inspect (allow-listed public DTOs; no signed URLs) --------
    def ls_page(
        self,
        remote: str = "/",
        *,
        limit: int = 100,
        cursor: str | None = None,
        cache: bool = False,
        detail: bool = True,
        sort: str | None = None,
        reverse: bool = False,
        mediatype: str | None = None,
        min_size: str | int | None = None,
        max_size: str | int | None = None,
    ) -> dict[str, Any]:
        min_b = parse_size(min_size) if isinstance(min_size, str) else min_size
        max_b = parse_size(max_size) if isinstance(max_size, str) else max_size
        if cache:
            page = MetadataIndex(self.profile).list_dir_page(
                remote,
                limit=limit,
                cursor=cursor,
                sort=sort,
                reverse=reverse,
                mediatype=mediatype,
                min_size=min_b,
                max_size=max_b,
            )
        else:
            page = self.service.list_dir_page(
                remote,
                limit=limit,
                cursor=cursor,
                detail=detail,
                sort=sort,
                reverse=reverse,
                mediatype=mediatype,
                min_size=min_b,
                max_size=max_b,
            )
        return page.to_dict(item_serializer=lambda i: i.to_public_dict())

    def jobs_list(
        self,
        *,
        state: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        page = JobStore(self.profile).list(state=state, limit=limit, cursor=cursor)
        return page.to_dict(item_serializer=lambda j: j.to_dict(include_items=False))

    def jobs_show(self, job_id: str, *, events: bool = False) -> dict[str, Any]:
        store = JobStore(self.profile)
        job = store.get(job_id)
        out = job.to_dict(include_items=True)
        if events:
            out["events"] = store.read_events(job_id)
        return out

    def ls(
        self,
        remote: str = "/",
        *,
        detail: bool = True,
        sort: str | None = None,
        reverse: bool = False,
        mediatype: str | None = None,
        min_size: str | int | None = None,
        max_size: str | int | None = None,
    ) -> list[dict[str, Any]]:
        min_b = parse_size(min_size) if isinstance(min_size, str) else min_size
        max_b = parse_size(max_size) if isinstance(max_size, str) else max_size
        return [
            i.to_public_dict()
            for i in self.service.list_dir(
                remote,
                detail=detail,
                sort=sort,
                reverse=reverse,
                mediatype=mediatype,
                min_size=min_b,
                max_size=max_b,
            )
        ]

    def tree(
        self,
        remote: str = "/",
        *,
        detail: bool = True,
        max_depth: int | None = None,
        mediatype: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            i.to_public_dict()
            for i in self.service.tree(
                remote, detail=detail, max_depth=max_depth, mediatype=mediatype
            )
        ]

    def stat(self, remote: str) -> dict[str, Any]:
        return self.service.stat(remote).to_public_dict()

    def du(
        self, remote: str = "/", *, max_depth: int | None = None, cache: bool = False
    ) -> dict[str, Any]:
        if cache:
            return (
                MetadataIndex(self.profile).du(remote, max_depth=max_depth).model_dump(mode="json")
            )
        return self.service.du(remote, max_depth=max_depth).model_dump(mode="json")

    def search(
        self,
        query: str,
        *,
        folder: str | None = None,
        mediatype: str | None = None,
        use_glob: bool = False,
        min_size: str | int | None = None,
        max_size: str | int | None = None,
        cache: bool = False,
    ) -> list[dict[str, Any]]:
        min_b = parse_size(min_size) if isinstance(min_size, str) else min_size
        max_b = parse_size(max_size) if isinstance(max_size, str) else max_size
        if cache:
            items = MetadataIndex(self.profile).search(
                query,
                folder=folder,
                mediatype=mediatype,
                use_glob=use_glob,
                min_size=min_b,
                max_size=max_b,
            )
        else:
            items = self.service.search(
                query,
                folder=folder,
                mediatype=mediatype,
                use_glob=use_glob,
                min_size=min_b,
                max_size=max_b,
            )
        return [i.to_public_dict() for i in items]

    def download_url(self, remote: str) -> dict[str, Any]:
        """Explicit capability action returning a signed download URL."""
        return self.service.download_url(remote)

    def read_text(
        self,
        remote: str,
        *,
        max_bytes: int = 65536,
        encoding: str = "utf-8",
    ) -> dict[str, Any]:
        """Bounded UTF-8 text preview of a remote file (rejects binary & oversized reads)."""
        if max_bytes < 1 or max_bytes > MAX_READ_TEXT_BYTES:
            raise UsageError(f"max_bytes must be between 1 and {MAX_READ_TEXT_BYTES}")
        info = self.service.stat(remote)
        if info.mediatype == "folder":
            raise UsageError(f"{remote} is a folder, not a file")
        buf = io.BytesIO()
        dl = self.service.download_url(remote)
        total_bytes = self.service._client.stream_download_to(str(dl["url"]), buf)
        raw = buf.getvalue()
        truncated = len(raw) > max_bytes
        snippet = raw[:max_bytes]
        if b"\x00" in snippet:
            raise UsageError(
                f"{remote} appears to be a binary file (contains NUL bytes); use download instead"
            )
        text = snippet.decode(encoding, errors="replace")
        return {
            "id": dl["id"],
            "name": dl.get("name"),
            "size": total_bytes,
            "returned_bytes": len(snippet),
            "truncated": truncated,
            "encoding": encoding,
            "text": text,
        }

    def verify(
        self,
        local: Path | str,
        remote: str,
        *,
        exclude: Sequence[str] = (),
        verify_content: bool = False,
        max_content_bytes: int | None = None,
    ) -> dict[str, Any]:
        return self.service.verify(
            Path(local),
            remote,
            exclude=exclude,
            verify_content=verify_content,
            max_content_bytes=max_content_bytes,
        )

    # --- transfers & mutations --------------------------------------------
    def upload(
        self,
        sources: Sequence[Path | str],
        remote_dest: str = "/",
        *,
        policy: str | ConflictPolicy = ConflictPolicy.FAIL,
        recursive: bool = False,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        jobs: int = 1,
    ) -> list[BatchItem]:
        return self.service.upload(
            [Path(s) for s in sources],
            remote_dest,
            policy=parse_conflict_policy(policy),
            recursive=recursive,
            dry_run=dry_run,
            exclude=exclude,
            jobs=jobs,
        )

    def download(
        self,
        remotes: Sequence[str],
        local_dest: Path | str,
        *,
        policy: str | ConflictPolicy = ConflictPolicy.FAIL,
        recursive: bool = False,
        resume: bool = False,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        jobs: int = 1,
    ) -> list[BatchItem]:
        return self.service.download(
            list(remotes),
            Path(local_dest),
            policy=parse_conflict_policy(policy),
            recursive=recursive,
            resume=resume,
            dry_run=dry_run,
            exclude=exclude,
            jobs=jobs,
        )

    def mkdir(self, remote: str, *, parents: bool = False) -> dict[str, Any]:
        self.service.mkdir(remote, parents=parents)
        return {"created": remote}

    def mv(
        self, src: str, dst: str, *, policy: str | ConflictPolicy = ConflictPolicy.FAIL
    ) -> dict[str, Any]:
        status = self.service.move(src, dst, policy=parse_conflict_policy(policy))
        return {"moved": src, "to": dst, "status": status}

    def cp(
        self,
        src: str,
        dst: str,
        *,
        policy: str | ConflictPolicy = ConflictPolicy.FAIL,
        recursive: bool = False,
    ) -> dict[str, Any]:
        status = self.service.copy(
            src, dst, policy=parse_conflict_policy(policy), recursive=recursive
        )
        return {"copied": src, "to": dst, "status": status}

    def rm(self, remote: str, *, permanent: bool = False) -> dict[str, Any]:
        self.service.remove(remote, permanent=permanent)
        return {"removed": remote, "permanent": permanent, "recoverable": not permanent}

    # --- index & sync -----------------------------------------------------
    def index_refresh(self, remote: str = "/") -> dict[str, Any]:
        return MetadataIndex(self.profile).refresh(self.service, remote)

    def index_status(self) -> dict[str, Any]:
        return MetadataIndex(self.profile).status()

    def index_coverage(
        self, remote: str = "/", *, max_age_s: float | None = None
    ) -> dict[str, Any]:
        return MetadataIndex(self.profile).coverage(remote, max_age_s=max_age_s)

    def sync_status(self, local: Path | str, remote: str) -> dict[str, Any]:
        return sync_status(Path(local), remote, profile=self.profile)

    def sync_reset_baseline(self, local: Path | str, remote: str) -> dict[str, Any]:
        return reset_baseline(Path(local), remote, profile=self.profile)

    def sync_plan(
        self,
        local: Path | str,
        remote: str,
        *,
        direction: SyncDirection = SyncDirection.TWO_WAY,
        delete: bool = False,
        resolution: ConflictResolution = ConflictResolution.NONE,
        exclude: Sequence[str] = (),
        verify_content: bool = False,
    ) -> dict[str, Any]:
        engine = SyncEngine(self.service, profile=self.profile)
        return engine.plan(
            Path(local),
            remote,
            direction=direction,
            delete=delete,
            resolution=resolution,
            exclude=exclude,
            verify_content=verify_content,
        ).to_dict()

    def sync_run(
        self,
        local: Path | str,
        remote: str,
        *,
        direction: SyncDirection = SyncDirection.TWO_WAY,
        delete: bool = False,
        dry_run: bool = False,
        resolution: ConflictResolution = ConflictResolution.NONE,
        exclude: Sequence[str] = (),
        jobs: int = 1,
        verify_content: bool = False,
        bootstrap_local: bool = False,
        confirm_deletes: str | None = None,
    ) -> dict[str, Any]:
        engine = SyncEngine(self.service, profile=self.profile)
        return engine.run(
            Path(local),
            remote,
            direction=direction,
            delete=delete,
            dry_run=dry_run,
            resolution=resolution,
            exclude=exclude,
            jobs=jobs,
            verify_content=verify_content,
            bootstrap_local=bootstrap_local,
            confirm_deletes=confirm_deletes,
        ).to_dict()


__all__ = [
    "O2CloudClient",
    "ConflictPolicy",
    "SyncDirection",
    "ConflictResolution",
    "BatchItem",
    "O2CloudError",
    "UsageError",
    "AuthError",
    "NotFoundError",
    "ConflictError",
    "NetworkError",
    "RateLimitedError",
    "QuotaError",
    "ServerError",
    "PartialBatchError",
    "parse_conflict_policy",
    "MAX_READ_TEXT_BYTES",
]
