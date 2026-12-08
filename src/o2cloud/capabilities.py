"""Machine-readable registry of SAPI capabilities and pending live-capture evidence (P1-04).

Distinguishes:
* ``supported``       — confirmed live or via verified SAPI contract and covered by tests.
* ``composed``        — safe multi-step workflow built from confirmed SAPI primitives.
* ``pending_capture`` — seen in web-portal JS bundle only; blocked from claiming support
                        until sanitized live HAR request/response evidence is recorded.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

CapabilityStatus = Literal["supported", "composed", "pending_capture"]


@dataclass(frozen=True)
class SapiCapability:
    """One tracked provider capability with its verification status and required evidence."""

    name: str
    status: CapabilityStatus
    endpoint: str
    summary: str
    missing_evidence: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "endpoint": self.endpoint,
            "summary": self.summary,
            "missing_evidence": self.missing_evidence,
        }


SAPI_CAPABILITIES: tuple[SapiCapability, ...] = (
    SapiCapability(
        name="file_crud_and_metadata_move",
        status="supported",
        endpoint="POST /sapi/upload/<type>?action=save-metadata, POST /sapi/media/file?action=copy",
        summary="Upload, download, rename, move across folders, copy, and soft/hard delete files.",
    ),
    SapiCapability(
        name="folder_same_parent_rename",
        status="supported",
        endpoint="POST /sapi/media/folder?action=save",
        summary="Create folders and rename a folder within the same parent.",
    ),
    SapiCapability(
        name="folder_cross_parent_move_native",
        status="pending_capture",
        endpoint="POST /sapi/media/folder?action=save (parentid mutation unverified)",
        summary="Native SAPI move of a folder to a different parent folder.",
        missing_evidence=(
            "Sanitized live portal HAR showing exact request/response payload and overwrite "
            "semantics when moving a folder across parents."
        ),
    ),
    SapiCapability(
        name="folder_cross_parent_move_safe_workflow",
        status="composed",
        endpoint="copy_detailed -> verify_tree -> soft-delete source",
        summary=(
            "Recoverable 3-step workflow (copy -> verify -> trash source) gated behind "
            "explicit confirmation (--copy-and-trash)."
        ),
    ),
    SapiCapability(
        name="share_media_set_and_folder_links",
        status="supported",
        endpoint=(
            "POST /sapi/media/set?action=save|update|delete, POST /sapi/link/folder?action=save"
        ),
        summary=(
            "Create single or multi-item media-set links and folder links, list, revoke, "
            "and verify server-confirmed expiry."
        ),
    ),
    SapiCapability(
        name="share_password_or_recipient_acls",
        status="pending_capture",
        endpoint="unverified",
        summary="Password-protected links, named recipients, and write permissions.",
        missing_evidence="Live portal capture confirming SAPI parameters for passwords/ACLs.",
    ),
    SapiCapability(
        name="trash_list_restore_empty",
        status="supported",
        endpoint=(
            "POST /sapi/media/trash?action=get|empty, "
            "POST /sapi/media?action=restore, POST /sapi/trash/folder?action=restore"
        ),
        summary="Paginated trash listing, single/batch restore, and confirmed full empty.",
    ),
    SapiCapability(
        name="trash_selective_permanent_delete_or_custom_restore_path",
        status="pending_capture",
        endpoint="unverified",
        summary="Permanent deletion of a single trashed item or restoring to a custom destination.",
        missing_evidence=(
            "Live portal capture proving selective permanent purge / target-path payload."
        ),
    ),
    SapiCapability(
        name="albums_read",
        status="supported",
        endpoint="POST /sapi/label?action=get",
        summary="Read-only listing of albums and labels.",
    ),
    SapiCapability(
        name="albums_write_and_membership",
        status="pending_capture",
        endpoint="POST /sapi/label?action=save|delete (bundle-observed only)",
        summary="Create/rename/delete albums and add/remove item membership.",
        missing_evidence="Sanitized live capture of album CRUD and item membership payloads.",
    ),
    SapiCapability(
        name="file_revisions_and_history",
        status="pending_capture",
        endpoint="/sapi/media/file revisions (bundle-observed only)",
        summary="List historical file versions, download historical revision, restore version.",
        missing_evidence=(
            "Sanitized live fixture with two benign versions of a test file capturing list, "
            "download, and restore requests/responses."
        ),
    ),
    SapiCapability(
        name="thumbnails_and_zip_download",
        status="pending_capture",
        endpoint="bundle-observed only",
        summary="Server-generated thumbnails and server-side multi-file ZIP downloads.",
        missing_evidence="Sanitized live capture of thumbnail and ZIP request/response headers.",
    ),
    SapiCapability(
        name="email_export",
        status="pending_capture",
        endpoint="bundle-observed only",
        summary=(
            "External email export action (distinct from local export; requires explicit "
            "external-action permission once contract is verified)."
        ),
        missing_evidence="Sanitized live capture and explicit opt-in permission model.",
    ),
)


def list_capabilities(*, status: CapabilityStatus | None = None) -> list[dict[str, Any]]:
    """Return the capability registry as JSON-serializable dicts."""
    items = (
        [c for c in SAPI_CAPABILITIES if c.status == status]
        if status is not None
        else list(SAPI_CAPABILITIES)
    )
    return [c.to_dict() for c in items]


__all__ = ["CapabilityStatus", "SAPI_CAPABILITIES", "SapiCapability", "list_capabilities"]
