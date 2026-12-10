"""Typed pydantic models for SAPI entities.

Field sets mirror the **observed** Funambol OneMediaHub / SAPI response shapes
captured in ``docs/api-reference.md``. Extra fields are tolerated
(``extra="allow"``) so a sparse or slightly-richer real response never crashes
parsing, and ``populate_by_name`` lets a JSON key and a Pythonic alias coexist.

Bytes are integers. Timestamps that SAPI returns as epoch-milliseconds are kept
as raw ``int`` (``*_epoch_ms``) — converting them is a presentation concern and
avoids lossy round-trips.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

_Provisional = ConfigDict(extra="allow", populate_by_name=True)


class _IdCoercingModel(BaseModel):
    """Base that coerces numeric SAPI ids to ``str`` for uniform handling.

    Folder ids, parent ids, and media folder references arrive as JSON numbers
    while media ids arrive as strings; coercing to ``str`` lets them all flow
    through the same path/id machinery.
    """

    model_config = _Provisional

    @field_validator("id", "parent_id", "folder_id", mode="before", check_fields=False)
    @classmethod
    def _coerce_id(cls, value: object) -> object:
        if isinstance(value, (int, float)):
            return str(int(value))
        return value


class AuthToken(BaseModel):
    """SAPI session credential descriptor (the secret VALUE is never stored here).

    Only non-secret metadata belongs in persisted models; the ``validationKey``
    string itself lives in the keyring. Used transiently in memory during login.
    """

    model_config = _Provisional

    token_type: str = "validationKey"  # noqa: S105 - credential kind label, not a secret
    expires_at: datetime | None = None
    account_id: str | None = None


class Individual(BaseModel):
    """Per-user slice of the storage-space envelope (``data.individual``)."""

    model_config = _Provisional

    used: int = 0
    softdeleted: int = 0


class Quota(BaseModel):
    """Storage-space usage & limits.

    Shape: ``GET /sapi/media?action=get-storage-space&softdeleted=true`` →
    ``data{quota, free, used, softdeleted, nolimit, individual}`` (bytes).
    """

    model_config = _Provisional

    quota: int = 0  # total capacity in bytes (observed 10 TiB)
    free: int = 0
    used: int = 0
    softdeleted: int = 0
    nolimit: bool = False
    individual: Individual | None = None

    @property
    def total_bytes(self) -> int:
        return self.quota

    @property
    def used_bytes(self) -> int:
        return self.used

    @property
    def free_bytes(self) -> int:
        if self.nolimit:
            return -1  # sentinel: unlimited
        return self.free if self.free else max(self.quota - self.used, 0)


class Account(BaseModel):
    """Account identity / profile (``GET /sapi/profile?action=get`` → ``data``).

    The exact profile field set is not fully pinned in the memo; the common
    Funambol profile keys are declared and everything else is preserved via
    ``extra="allow"``.
    """

    model_config = _Provisional

    account_id: str | None = Field(default=None, alias="userid")
    username: str | None = None
    email: str | None = None
    firstname: str | None = None
    lastname: str | None = None
    msisdn: str | None = None
    active: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _flatten_sapi_user(cls, value: object) -> object:
        """Unpack live SAPI ``data.user.generic`` / ``data.user.phones`` shape (F-032).

        Flat responses used by unit tests pass through unchanged. Nested fields
        never override explicit top-level values.
        """
        if not isinstance(value, dict):
            return value
        user = value.get("user")
        if not isinstance(user, dict):
            return value
        merged: dict[str, Any] = dict(value)
        generic = user.get("generic")
        if isinstance(generic, dict):
            if not merged.get("userid") and not merged.get("account_id"):
                uid = generic.get("userid")
                # Only scalar ids: an object or list here must never become a credential scope.
                if isinstance(uid, (str, int)) and not isinstance(uid, bool) and str(uid).strip():
                    merged["userid"] = str(uid).strip()
            if not merged.get("email"):
                uemail = generic.get("useremail") or generic.get("email")
                if isinstance(uemail, str) and uemail.strip():
                    merged["email"] = uemail.strip()
            if not merged.get("username"):
                uname = generic.get("username") or generic.get("useremail")
                if isinstance(uname, str) and uname.strip():
                    merged["username"] = uname.strip()
            for k in ("firstname", "lastname", "msisdn"):
                if not merged.get(k) and isinstance(generic.get(k), str):
                    merged[k] = generic[k]
            if merged.get("active") is None and isinstance(generic.get("active"), bool):
                merged["active"] = generic["active"]
        if not merged.get("msisdn"):
            phones = user.get("phones")
            if isinstance(phones, list):
                for entry in phones:
                    if isinstance(entry, dict):
                        for pkey in ("number", "phonenumber", "msisdn", "value"):
                            pval = entry.get(pkey)
                            if isinstance(pval, str) and pval.strip():
                                merged["msisdn"] = pval.strip()
                                break
                        if merged.get("msisdn"):
                            break
        return merged

    def to_public_dict(self) -> dict[str, Any]:
        """Allow-listed public DTO excluding arbitrary ``extra="allow"`` SAPI fields."""
        return {
            "userid": self.account_id,
            "username": self.username,
            "email": self.email,
            "firstname": self.firstname,
            "lastname": self.lastname,
            "msisdn": self.msisdn,
            "active": self.active,
        }


class Plan(BaseModel):
    """A subscription plan (``subscription/plan?action=get`` → ``data.plans[]``)."""

    model_config = _Provisional

    name: str | None = None
    price: float | None = None
    currency: str | None = None
    period: str | None = None
    quota: int | str | None = None  # human string ("10T") or byte count, per plan
    nolimit: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Allow-listed public DTO excluding unexpected ``extra="allow"`` SAPI fields."""
        return {
            "name": self.name,
            "price": self.price,
            "currency": self.currency,
            "period": self.period,
            "quota": self.quota,
            "nolimit": self.nolimit,
        }


class PlanList(BaseModel):
    """The ``data`` of the subscription-plan endpoint."""

    model_config = _Provisional

    plans: list[Plan] = Field(default_factory=list)


class Folder(_IdCoercingModel):
    """A folder / Funambol auto-folder.

    Shape: ``POST /sapi/media/folder?action=get`` →
    ``data.folders[]{name, id, status, magic, offline, creationdate, date}``.
    ``id`` is a SAPI number; it is coerced to ``str`` for uniform path handling.
    """

    id: str
    name: str
    status: str | None = None
    magic: bool = False  # Funambol auto-folder (Pictures/Videos)
    offline: bool = False
    creationdate: int | str | None = None  # epoch-ms or formatted "YYYYMMDDThhmmssZ"
    date: int | None = None  # epoch-ms
    parent_id: str | None = Field(
        default=None, validation_alias=AliasChoices("parentid", "parent_id")
    )
    path: str | None = None


class MediaItem(_IdCoercingModel):
    """A stored media object.

    Listing (``GET /sapi/media?action=get&limit=N``) returns **sparse** items:
    ``{id, date, mediatype, status, userid}``. The richer per-item metadata
    (``name``/``size``/``contenttype``) comes from a per-type detail call and is
    optional here so a sparse listing parses cleanly.
    """

    id: str
    date: int | None = None  # epoch-ms
    mediatype: Literal["file", "picture", "video", "audio"] | str | None = None
    status: str | None = None  # "U" = uploaded/valid
    userid: str | None = None
    # Detail fields (populated by POST /sapi/media/file?action=get {data:{files:[{id}]}}).
    name: str | None = None
    size: int | None = None
    contenttype: str | None = None
    folder_id: str | None = Field(
        default=None, validation_alias=AliasChoices("folder", "folder_id")
    )
    url: str | None = None  # direct download link (host-relative signed path)
    path: str | None = None
    etag: str | None = None  # remote validator for resumable download

    def to_public_dict(self) -> dict[str, Any]:
        """Allow-listed metadata DTO stripping signed capability ``url`` (P0-05)."""
        data: dict[str, Any] = {
            "id": self.id,
            "mediatype": self.mediatype,
        }
        if self.name is not None:
            data["name"] = self.name
        if self.path is not None:
            data["path"] = self.path
        if self.size is not None:
            data["size"] = self.size
        if self.etag is not None:
            data["etag"] = self.etag
        if self.date is not None:
            data["date"] = self.date
        if self.folder_id is not None:
            data["folder_id"] = self.folder_id
        if self.contenttype is not None:
            data["contenttype"] = self.contenttype
        if self.status is not None:
            data["status"] = self.status
        return data


class MediaListing(BaseModel):
    """``data`` of a media listing: ``{media[], more(bool)}`` (``more`` = paginate)."""

    model_config = _Provisional

    media: list[MediaItem] = Field(default_factory=list)
    more: bool = False


class FileItem(MediaItem):
    """Discriminated ``file`` variant of a remote item."""

    kind: Literal["file"] = "file"


class FolderItem(Folder):
    """Discriminated ``folder`` variant of a remote item."""

    kind: Literal["folder"] = "folder"


RemoteItem = Annotated[FileItem | FolderItem, Field(discriminator="kind")]
"""A remote entry, discriminated on ``kind`` (``file`` | ``folder``)."""


class UploadResult(BaseModel):
    """Response of the upload action: ``{success, id, etag, status, type}``.

    ``id`` = new item id; ``etag`` = integrity/resume validator;
    ``validation_state`` records the outcome of ``get-validation-status``
    (``validated`` | ``validation_pending`` | ``rejected`` | ``unknown``).
    """

    model_config = _Provisional

    success: bool = False
    id: str = ""
    etag: str | None = None
    status: str | None = None
    type: str | None = None
    validation_state: Literal["validated", "validation_pending", "rejected", "unknown"] = (
        "validated"
    )
    validation_detail: str | None = None

    @field_validator("success", mode="before")
    @classmethod
    def _coerce_success(cls, value: object) -> object:
        """The live upload host answers ``"success": "Media uploaded successfully"``.

        Captured fixtures used a JSON boolean, but the real service sends a human message.
        Failures never reach this model (they arrive as an ``error`` envelope and raise
        earlier), so any non-empty text that is not an explicit negative means accepted.
        """
        if isinstance(value, str):
            return value.strip().lower() not in {"", "false", "0", "no", "ko", "error", "failed"}
        return value

    @field_validator("id", mode="before")
    @classmethod
    def _coerce_id(cls, value: object) -> object:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(int(value))
        return value


class ValidationEntry(BaseModel):
    """One ``{id, status}`` from ``action=get-validation-status``."""

    model_config = _Provisional

    id: str
    status: str | None = None


class ShareLink(_IdCoercingModel):
    """A share link — media set (``media/set``) or shared folder (``link``)."""

    id: str
    kind: Literal["media", "folder"] = "media"
    name: str | None = None
    item_id: str | None = None
    item_ids: list[str] = Field(default_factory=list)
    folder_id: str | None = Field(
        default=None, validation_alias=AliasChoices("folderid", "folder_id")
    )
    url: str | None = None
    expires_at: datetime | None = None
    expiry_confirmed: bool = False
    expiry_status: Literal["not_requested", "confirmed", "unconfirmed", "update_failed"] = (
        "not_requested"
    )
    expiry_error: str | None = None
    scope: Literal["single_file", "multi_item_set", "folder"] | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Allow-listed public DTO excluding unexpected ``extra="allow"`` SAPI fields."""
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "item_id": self.item_id,
            "item_ids": list(self.item_ids),
            "folder_id": self.folder_id,
            "url": self.url,
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
            "expiry_confirmed": self.expiry_confirmed,
            "expiry_status": self.expiry_status,
            "expiry_error": self.expiry_error,
            "scope": self.scope,
        }


class TrashItem(_IdCoercingModel):
    """A soft-deleted (trashed) media item or folder from ``/media/trash?action=get``."""

    id: str
    kind: Literal["media", "folder"] = "media"
    name: str | None = None
    mediatype: str | None = None
    original_path: str | None = None
    deleted_at: datetime | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Allow-listed public DTO excluding unexpected ``extra="allow"`` SAPI fields."""
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "mediatype": self.mediatype,
            "original_path": self.original_path,
            "deleted_at": self.deleted_at.isoformat() if self.deleted_at is not None else None,
        }


class Label(_IdCoercingModel):
    """An album / label returned by ``POST /sapi/label?action=get``."""

    id: str
    name: str | None = None
    type: str | None = None
    count: int | None = None
    shared: bool | None = None
    date: int | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Allow-listed public DTO excluding unexpected ``extra="allow"`` SAPI fields."""
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "count": self.count,
            "shared": self.shared,
            "date": self.date,
        }


class DiskUsage(BaseModel):
    """Recursive storage summary for a remote folder (``o2cloud du``)."""

    model_config = _Provisional

    path: str
    total_bytes: int = 0
    files: int = 0
    folders: int = 0
    by_type: dict[str, dict[str, int]] = Field(default_factory=dict)
    children: list[dict[str, Any]] = Field(default_factory=list)


class UploadSession(BaseModel):
    """Resumable-upload session state (committed-offset).

    ``committed_offset`` is the server-reported byte offset already persisted, so a
    retried chunk resumes rather than duplicating.
    """

    model_config = _Provisional

    upload_id: str
    committed_offset: int = 0
    total_size: int = 0


class SyncAction(BaseModel):
    """One planned or executed action in a sync run."""

    model_config = _Provisional

    op: Literal[
        "upload",
        "download",
        "delete_local",
        "delete_remote",
        "conflict",
        "failed",
        "noop",
    ]
    path: str
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": self.op, "path": self.path}
        if self.reason:
            payload["reason"] = self.reason
        return payload


class SyncPlan(BaseModel):
    """The full set of actions a sync run would take (``--dry-run`` prints this)."""

    model_config = _Provisional

    actions: list[SyncAction] = Field(default_factory=list)
    generation: int | None = None
    plan_id: str | None = None
    inventory_complete: bool = True
    incomplete_reasons: list[str] = Field(default_factory=list)
    blocked_deletes: int = 0
    local_trash_dir: str | None = None

    @property
    def conflicts(self) -> list[SyncAction]:
        return [a for a in self.actions if a.op == "conflict"]

    @property
    def failures(self) -> list[SyncAction]:
        return [a for a in self.actions if a.op == "failed"]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "actions": [a.to_dict() for a in self.actions],
            "conflicts": len(self.conflicts),
            "failures": len(self.failures),
            "inventory_complete": self.inventory_complete,
        }
        if self.incomplete_reasons:
            payload["incomplete_reasons"] = list(self.incomplete_reasons)
        if self.blocked_deletes:
            payload["blocked_deletes"] = self.blocked_deletes
        if self.generation is not None:
            payload["generation"] = self.generation
        if self.plan_id is not None:
            payload["plan_id"] = self.plan_id
        if self.local_trash_dir is not None:
            payload["local_trash_dir"] = self.local_trash_dir
        return payload


__all__ = [
    "AuthToken",
    "Individual",
    "Quota",
    "Account",
    "Plan",
    "PlanList",
    "Folder",
    "MediaItem",
    "MediaListing",
    "FileItem",
    "FolderItem",
    "RemoteItem",
    "UploadResult",
    "ValidationEntry",
    "ShareLink",
    "TrashItem",
    "Label",
    "DiskUsage",
    "UploadSession",
    "SyncAction",
    "SyncPlan",
]
