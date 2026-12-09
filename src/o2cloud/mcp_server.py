"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 server over ``stdio``.

Wraps :class:`~o2cloud.service.O2CloudService` directly in-process so AI agents
(Claude, Gemini CLI, Cursor, Codex, etc.) can inspect and manage O2 Cloud using
structured tool schemas and resources.

Safety defaults
---------------
* **Read-only by default:** only read-only inspection tools are exposed unless
  ``allow_write=True`` and/or ``allow_delete=True`` are explicitly enabled.
* **Guardrails enforced on execution:** calling a disabled tool returns an MCP
  error even if invoked directly by name.
* **Zero stdout pollution:** only newline-delimited JSON-RPC 2.0 messages go to
  ``stdout``; logs go strictly to ``stderr`` with secret redaction intact.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

from . import __version__
from .commands.doctor_cmd import run_doctor
from .config import AppConfig, load_config
from .errors import O2CloudError, UsageError
from .index import build_metadata_index
from .jobs import VALID_JOB_STATES, JobStore
from .logging import redact
from .output import parse_size
from .paths import normalize_remote
from .secrets import build_secret_store, normalize_profile
from .service import ConflictPolicy, O2CloudService
from .sync import ConflictResolution, SyncDirection, SyncEngine, sync_status

PermissionTier = Literal["read", "write", "delete"]

_SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
MAX_STDIO_LINE_BYTES = 1024 * 1024  # 1 MiB cap per JSON-RPC stdio line


@dataclass(frozen=True)
class McpToolSpec:
    """One MCP tool definition with its permission tier and JSON Schema."""

    name: str
    tier: PermissionTier
    description: str
    input_schema: dict[str, Any]


def _obj_schema(properties: dict[str, Any], *, required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


_POLICY_PROP = {
    "type": "string",
    "enum": ["fail", "force", "skip", "rename"],
    "default": "fail",
    "description": "Conflict policy when destination already exists.",
}

ALL_TOOLS: tuple[McpToolSpec, ...] = (
    # --- read-only tools (enabled by default) ------------------------------
    McpToolSpec(
        name="o2cloud_whoami",
        tier="read",
        description="Show authenticated O2 Cloud account identity.",
        input_schema=_obj_schema({}),
    ),
    McpToolSpec(
        name="o2cloud_account",
        tier="read",
        description="Show authenticated O2 Cloud account profile and subscription plans.",
        input_schema=_obj_schema({}),
    ),
    McpToolSpec(
        name="o2cloud_quota",
        tier="read",
        description="Show O2 Cloud storage quota, free space, and optional per-type counts.",
        input_schema=_obj_schema(
            {"counts": {"type": "boolean", "default": False, "description": "Include item counts."}}
        ),
    ),
    McpToolSpec(
        name="o2cloud_ls",
        tier="read",
        description=(
            "List entries in a remote folder with optional sorting, type, and size filters."
        ),
        input_schema=_obj_schema(
            {
                "remote": {"type": "string", "default": "/"},
                "detail": {"type": "boolean", "default": True},
                "sort": {"type": "string", "enum": ["name", "size", "date"]},
                "reverse": {"type": "boolean", "default": False},
                "type": {"type": "string", "enum": ["folder", "file", "picture", "video", "audio"]},
                "min_size": {"type": "string", "description": "e.g. '100K', '10M'"},
                "max_size": {"type": "string", "description": "e.g. '50M', '2GiB'"},
                "cache": {
                    "type": "boolean",
                    "default": False,
                    "description": "Read listing offline from the local SQLite index.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "cursor": {"type": "string"},
            }
        ),
    ),
    McpToolSpec(
        name="o2cloud_tree",
        tier="read",
        description="Recursively list a remote folder with optional max_depth and type filter.",
        input_schema=_obj_schema(
            {
                "remote": {"type": "string", "default": "/"},
                "detail": {"type": "boolean", "default": True},
                "max_depth": {"type": "integer", "minimum": 1},
                "type": {"type": "string", "enum": ["folder", "file", "picture", "video", "audio"]},
            }
        ),
    ),
    McpToolSpec(
        name="o2cloud_stat",
        tier="read",
        description="Show metadata for a remote file, folder, or numeric item id.",
        input_schema=_obj_schema({"remote": {"type": "string"}}, required=["remote"]),
    ),
    McpToolSpec(
        name="o2cloud_du",
        tier="read",
        description="Compute recursive storage usage breakdown for a remote folder.",
        input_schema=_obj_schema(
            {
                "remote": {"type": "string", "default": "/"},
                "max_depth": {"type": "integer", "minimum": 1},
                "cache": {
                    "type": "boolean",
                    "default": False,
                    "description": "Query the local SQLite index offline instead of SAPI.",
                },
            }
        ),
    ),
    McpToolSpec(
        name="o2cloud_search",
        tier="read",
        description=(
            "Search remote files by substring or glob, optionally scoped to folder/type/size."
        ),
        input_schema=_obj_schema(
            {
                "query": {"type": "string"},
                "folder": {"type": "string"},
                "type": {"type": "string", "enum": ["file", "picture", "video", "audio"]},
                "glob": {"type": "boolean", "default": False},
                "min_size": {"type": "string"},
                "max_size": {"type": "string"},
                "cache": {
                    "type": "boolean",
                    "default": False,
                    "description": "Query the local SQLite index offline instead of SAPI.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "cursor": {"type": "string"},
            },
            required=["query"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_dedupe",
        tier="read",
        description=(
            "Read-only audit of duplicate remote files grouped by etag, name-size, name, or size."
        ),
        input_schema=_obj_schema(
            {
                "remote": {"type": "string", "default": "/"},
                "by": {
                    "type": "string",
                    "enum": ["etag", "name-size", "name", "size"],
                    "default": "etag",
                },
                "keep": {
                    "type": "string",
                    "enum": ["oldest", "newest", "shortest", "first"],
                    "default": "oldest",
                },
                "min_size": {"type": "string"},
                "max_size": {"type": "string"},
                "cache": {
                    "type": "boolean",
                    "default": False,
                    "description": "Audit the local SQLite index offline instead of SAPI.",
                },
            }
        ),
    ),
    McpToolSpec(
        name="o2cloud_index_status",
        tier="read",
        description=(
            "Inspect local SQLite WAL metadata index status and branch coverage (offline)."
        ),
        input_schema=_obj_schema(
            {
                "remote": {
                    "type": "string",
                    "description": "Optional remote path to check coverage.",
                },
                "max_age_s": {"type": "integer", "minimum": 0},
            }
        ),
    ),
    McpToolSpec(
        name="o2cloud_read_text",
        tier="read",
        description=(
            "Read a bounded UTF-8 text preview of a remote file (rejects binary files; max 1 MiB)."
        ),
        input_schema=_obj_schema(
            {
                "remote": {"type": "string"},
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1048576,
                    "default": 65536,
                },
            },
            required=["remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_sync_status",
        tier="read",
        description=(
            "Inspect offline sync manifest, generation, and lock status for a local/remote pair."
        ),
        input_schema=_obj_schema(
            {"local": {"type": "string"}, "remote": {"type": "string"}},
            required=["local", "remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_sync_plan",
        tier="read",
        description="Compute a read-only three-way sync dry-run plan without mutating files.",
        input_schema=_obj_schema(
            {
                "local": {"type": "string"},
                "remote": {"type": "string"},
                "direction": {
                    "type": "string",
                    "enum": ["up", "down", "two-way"],
                    "default": "two-way",
                },
                "delete": {"type": "boolean", "default": False},
                "exclude": {"type": "array", "items": {"type": "string"}},
                "verify_content": {"type": "boolean", "default": False},
            },
            required=["local", "remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_labels",
        tier="read",
        description="List remote albums and labels.",
        input_schema=_obj_schema({"shared_items": {"type": "boolean", "default": True}}),
    ),
    McpToolSpec(
        name="o2cloud_url",
        tier="read",
        description="Resolve the direct self-authenticated download URL for a remote file.",
        input_schema=_obj_schema({"remote": {"type": "string"}}, required=["remote"]),
    ),
    McpToolSpec(
        name="o2cloud_verify",
        tier="read",
        description=(
            "Read-only comparison of a local file or directory against a remote path "
            "(metadata-only by default, or streaming SHA-256 with verify_content=true)."
        ),
        input_schema=_obj_schema(
            {
                "local": {"type": "string"},
                "remote": {"type": "string"},
                "exclude": {"type": "array", "items": {"type": "string"}},
                "verify_content": {"type": "boolean", "default": False},
            },
            required=["local", "remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_share_list",
        tier="read",
        description="List active share links (media sets and/or shared folders).",
        input_schema=_obj_schema({"type": {"type": "string", "enum": ["media", "folder"]}}),
    ),
    McpToolSpec(
        name="o2cloud_trash_ls",
        tier="read",
        description="List trashed (soft-deleted) remote items and folders.",
        input_schema=_obj_schema(
            {"type": {"type": "string", "enum": ["folder", "file", "picture", "video", "audio"]}}
        ),
    ),
    McpToolSpec(
        name="o2cloud_doctor",
        tier="read",
        description="Run read-only diagnostics on config, credentials, browser extra, and session.",
        input_schema=_obj_schema({"online": {"type": "boolean", "default": True}}),
    ),
    McpToolSpec(
        name="o2cloud_jobs_list",
        tier="read",
        description="List durable jobs for this profile with pagination and optional state filter.",
        input_schema=_obj_schema(
            {
                "state": {"type": "string", "enum": sorted(VALID_JOB_STATES)},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 50},
                "cursor": {"type": "string"},
            }
        ),
    ),
    McpToolSpec(
        name="o2cloud_jobs_show",
        tier="read",
        description="Inspect a durable job's per-item status, progress, and recent events.",
        input_schema=_obj_schema(
            {
                "job_id": {"type": "string"},
                "events": {"type": "boolean", "default": False},
            },
            required=["job_id"],
        ),
    ),
    # --- write tools (require --allow-write) -------------------------------
    McpToolSpec(
        name="o2cloud_mkdir",
        tier="write",
        description="Create a remote folder (optionally with intermediate parents).",
        input_schema=_obj_schema(
            {
                "remote": {"type": "string"},
                "parents": {"type": "boolean", "default": False},
            },
            required=["remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_index_refresh",
        tier="write",
        description="Crawl a remote folder and update the local SQLite WAL metadata cache.",
        input_schema=_obj_schema({"remote": {"type": "string", "default": "/"}}),
    ),
    McpToolSpec(
        name="o2cloud_upload",
        tier="write",
        description="Upload local file(s) or directory(s) to a remote folder.",
        input_schema=_obj_schema(
            {
                "sources": {"type": "array", "items": {"type": "string"}},
                "to": {"type": "string", "default": "/"},
                "recursive": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
                "exclude": {"type": "array", "items": {"type": "string"}},
                "jobs": {"type": "integer", "minimum": 1, "maximum": 8, "default": 1},
                "bwlimit": {"type": "string"},
                "policy": _POLICY_PROP,
            },
            required=["sources"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_download",
        tier="write",
        description="Download remote file(s) or directory(s) to a local path.",
        input_schema=_obj_schema(
            {
                "remotes": {"type": "array", "items": {"type": "string"}},
                "to": {"type": "string"},
                "recursive": {"type": "boolean", "default": False},
                "resume": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
                "exclude": {"type": "array", "items": {"type": "string"}},
                "jobs": {"type": "integer", "minimum": 1, "maximum": 8, "default": 1},
                "bwlimit": {"type": "string"},
                "policy": _POLICY_PROP,
            },
            required=["remotes", "to"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_mv",
        tier="write",
        description="Move or rename a remote file, or rename a folder in place.",
        input_schema=_obj_schema(
            {
                "src": {"type": "string"},
                "dst": {"type": "string"},
                "policy": _POLICY_PROP,
            },
            required=["src", "dst"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_cp",
        tier="write",
        description="Server-side copy a remote file or folder.",
        input_schema=_obj_schema(
            {
                "src": {"type": "string"},
                "dst": {"type": "string"},
                "recursive": {"type": "boolean", "default": False},
                "policy": _POLICY_PROP,
            },
            required=["src", "dst"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_share_create",
        tier="write",
        description="Create a share link for a remote file or folder.",
        input_schema=_obj_schema(
            {
                "remote": {"type": "string"},
                "description": {"type": "string", "default": ""},
                "expires": {"type": "string"},
            },
            required=["remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_trash_restore",
        tier="write",
        description="Restore a soft-deleted file or folder from trash by id.",
        input_schema=_obj_schema({"item_id": {"type": "string"}}, required=["item_id"]),
    ),
    # --- delete tools (require --allow-delete) -----------------------------
    McpToolSpec(
        name="o2cloud_rm",
        tier="delete",
        description=(
            "Delete a remote file or folder (soft-delete to trash by default; "
            "permanent=true requires confirm=true)."
        ),
        input_schema=_obj_schema(
            {
                "remote": {"type": "string"},
                "permanent": {"type": "boolean", "default": False},
                "confirm": {"type": "boolean", "default": False},
            },
            required=["remote"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_share_revoke",
        tier="delete",
        description="Revoke an active share link by id.",
        input_schema=_obj_schema(
            {
                "share_id": {"type": "string"},
                "is_folder": {"type": "boolean", "default": False},
            },
            required=["share_id"],
        ),
    ),
    McpToolSpec(
        name="o2cloud_trash_empty",
        tier="delete",
        description="Permanently empty the trash (requires confirm=true).",
        input_schema=_obj_schema(
            {"confirm": {"type": "boolean", "default": False}},
            required=["confirm"],
        ),
    ),
)

_TOOLS_BY_NAME: dict[str, McpToolSpec] = {t.name: t for t in ALL_TOOLS}

RESOURCES: tuple[dict[str, str], ...] = (
    {
        "uri": "o2cloud://quota",
        "name": "O2 Cloud Storage Quota",
        "description": "Current storage usage, free bytes, soft-deleted bytes, and limits.",
        "mimeType": "application/json",
    },
    {
        "uri": "o2cloud://root",
        "name": "O2 Cloud Root Directory",
        "description": "Enriched listing of the root '/' directory.",
        "mimeType": "application/json",
    },
    {
        "uri": "o2cloud://labels",
        "name": "O2 Cloud Labels & Albums",
        "description": "List of albums and labels in the account.",
        "mimeType": "application/json",
    },
)


def _parse_policy(raw: str | None) -> ConflictPolicy:
    mapping = {
        "fail": ConflictPolicy.FAIL,
        "force": ConflictPolicy.FORCE,
        "skip": ConflictPolicy.SKIP,
        "rename": ConflictPolicy.RENAME,
    }
    key = (raw or "fail").lower()
    if key not in mapping:
        raise UsageError(
            f"invalid conflict policy {raw!r} (choose from: fail, force, skip, rename)"
        )
    return mapping[key]


def _validate_tool_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """Validate MCP tool arguments strictly against *schema* before touching disk or SAPI."""
    props: dict[str, Any] = schema.get("properties", {})
    required: list[str] = list(schema.get("required", ()))

    for req in required:
        if req not in arguments or arguments[req] is None:
            raise UsageError(f"missing required argument {req!r}")

    if schema.get("additionalProperties") is False:
        extra = sorted(k for k in arguments if k not in props)
        if extra:
            raise UsageError(f"unexpected argument(s): {', '.join(extra)}")

    for key, val in arguments.items():
        if key not in props:
            continue
        spec = props[key]
        if val is None:
            if spec.get("nullable") is True:
                continue
            raise UsageError(f"argument {key!r} must not be null")
        expected = spec.get("type")
        if expected == "string" and not isinstance(val, str):
            raise UsageError(f"argument {key!r} must be a string")
        if expected == "boolean" and not isinstance(val, bool):
            raise UsageError(f"argument {key!r} must be a boolean")
        if expected == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            raise UsageError(f"argument {key!r} must be an integer")
        if expected == "array":
            if not isinstance(val, list):
                raise UsageError(f"argument {key!r} must be an array")
            item_type = (spec.get("items") or {}).get("type")
            if item_type == "string" and not all(isinstance(x, str) for x in val):
                raise UsageError(f"argument {key!r} items must be strings")
        enum_vals = spec.get("enum")
        if enum_vals is not None and val not in enum_vals:
            raise UsageError(f"argument {key!r} must be one of: {', '.join(map(str, enum_vals))}")
        if isinstance(val, int) and not isinstance(val, bool):
            if "minimum" in spec and val < int(spec["minimum"]):
                raise UsageError(f"argument {key!r} must be >= {spec['minimum']}")
            if "maximum" in spec and val > int(spec["maximum"]):
                raise UsageError(f"argument {key!r} must be <= {spec['maximum']}")


def _tool_annotations(tool: McpToolSpec) -> dict[str, bool]:
    return {
        "readOnlyHint": tool.tier == "read",
        "destructiveHint": tool.tier == "delete",
        "idempotentHint": tool.tier == "read"
        or tool.name in ("o2cloud_mkdir", "o2cloud_index_refresh"),
        "openWorldHint": True,
    }


class McpServer:
    """In-process JSON-RPC 2.0 MCP server backed by :class:`O2CloudService`."""

    def __init__(
        self,
        service_factory: Callable[[], O2CloudService],
        *,
        profile: str = "default",
        config: AppConfig | None = None,
        allow_write: bool = False,
        allow_delete: bool = False,
        allowed_local_roots: Sequence[Path] | None = None,
        allow_local_read: bool | None = None,
        allow_local_write: bool | None = None,
        allow_share: bool = False,
        allow_signed_urls: bool = False,
    ) -> None:
        self._service_factory = service_factory
        self.profile = normalize_profile(profile)
        self._config = config
        self.allow_write = allow_write
        self.allow_delete = allow_delete
        self.allowed_local_roots: tuple[Path, ...] | None = (
            tuple(Path(r).resolve() for r in allowed_local_roots)
            if allowed_local_roots is not None
            else None
        )
        self.allow_local_read = (
            (self.allowed_local_roots is not None) if allow_local_read is None else allow_local_read
        )
        self.allow_local_write = (
            (allow_write and self.allowed_local_roots is not None)
            if allow_local_write is None
            else allow_local_write
        )
        self.allow_share = bool(allow_share)
        self.allow_signed_urls = bool(allow_signed_urls)
        self._protocol_version: str = _SUPPORTED_PROTOCOL_VERSIONS[0]

    def _is_allowed(self, tier: PermissionTier, tool_name: str = "") -> bool:
        if tool_name == "o2cloud_url":
            return self.allow_signed_urls
        if tool_name == "o2cloud_share_create":
            return self.allow_share
        if (
            tool_name in ("o2cloud_verify", "o2cloud_sync_status", "o2cloud_sync_plan")
            and not self.allow_local_read
        ):
            return False
        if tool_name == "o2cloud_upload" and not (self.allow_write and self.allow_local_read):
            return False
        if tool_name == "o2cloud_download" and not (self.allow_write and self.allow_local_write):
            return False
        if tier == "read":
            return True
        if tier == "write":
            return self.allow_write
        return self.allow_delete

    @staticmethod
    def _required_flag_for_tool(tool_name: str, tier: PermissionTier) -> str:
        if tool_name == "o2cloud_url":
            return "--allow-signed-urls"
        if tool_name == "o2cloud_share_create":
            return "--allow-share"
        if tool_name in ("o2cloud_verify", "o2cloud_sync_status", "o2cloud_sync_plan"):
            return "--allow-local-root"
        if tool_name == "o2cloud_upload":
            return "--allow-write --allow-local-root"
        if tool_name == "o2cloud_download":
            return "--allow-write --allow-local-root"
        if tier == "write":
            return "--allow-write"
        return "--allow-delete"

    def _check_local_path_allowed(self, path: Path, *, action: str) -> None:
        """Confine local filesystem tools to configured ``allowed_local_roots`` (P0-05)."""
        if self.allowed_local_roots is None:
            return
        resolved = path.resolve()
        for root in self.allowed_local_roots:
            if resolved == root or resolved.is_relative_to(root):
                return
        raise UsageError(
            f"permission_denied: local path {path} for '{action}' is outside allowed roots",
            detail={"path": str(path), "action": action},
        )

    def enabled_tools(self) -> list[dict[str, Any]]:
        """Return MCP-formatted tool definitions enabled for the active permission tier."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "annotations": _tool_annotations(tool),
            }
            for tool in ALL_TOOLS
            if self._is_allowed(tool.tier, tool.name)
        ]

    # --- JSON-RPC dispatch ------------------------------------------------
    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 message; return response dict or ``None`` for notifications."""
        method = msg.get("method")
        msg_id = msg.get("id")
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        # Notifications have no `id` and expect no reply.
        if msg_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            proto = (
                req_ver
                if isinstance(req_ver, str) and req_ver in _SUPPORTED_PROTOCOL_VERSIONS
                else _SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            self._protocol_version = proto
            return _rpc_result(
                msg_id,
                {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "o2cloud", "version": __version__},
                },
            )

        if method == "ping":
            return _rpc_result(msg_id, {})

        if method == "tools/list":
            return _rpc_result(msg_id, {"tools": self.enabled_tools()})

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str):
                return _rpc_error(msg_id, -32602, "missing tool 'name'")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return _rpc_error(msg_id, -32602, "'arguments' must be a JSON object")
            return _rpc_result(msg_id, self.call_tool(name, arguments))

        if method == "resources/list":
            return _rpc_result(msg_id, {"resources": list(RESOURCES)})

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str):
                return _rpc_error(msg_id, -32602, "missing resource 'uri'")
            try:
                data = self._read_resource(uri)
            except KeyError:
                return _rpc_error(msg_id, -32002, f"unknown resource uri: {uri}")
            except O2CloudError as exc:
                return _rpc_error(msg_id, -32000, redact(exc.message), data=exc.to_error_dict())
            return _rpc_result(
                msg_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(data, ensure_ascii=False, indent=2),
                        }
                    ]
                },
            )

        return _rpc_error(msg_id, -32601, f"method not found: {method}")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute a tool with permission checks and typed error handling."""
        spec = _TOOLS_BY_NAME.get(name)
        if spec is None:
            return _tool_error({"code": "not_found", "message": f"unknown tool: {name}"})
        if not self._is_allowed(spec.tier, spec.name):
            flag = self._required_flag_for_tool(spec.name, spec.tier)
            return _tool_error(
                {
                    "code": "permission_denied",
                    "message": (
                        f"tool '{name}' is disabled in current MCP configuration "
                        f"(restart 'o2cloud mcp' with {flag})"
                    ),
                }
            )

        try:
            _validate_tool_arguments(spec.input_schema, arguments)
            offline = self._try_execute_offline_tool(name, arguments)
            if offline is not None:
                result = offline
            else:
                svc = self._service_factory()
                try:
                    result = self._execute_tool(svc, name, arguments)
                finally:
                    svc.close()
        except O2CloudError as exc:
            return _tool_error(exc.to_error_dict())
        except (KeyError, TypeError, ValueError) as exc:
            return _tool_error({"code": "usage", "message": redact(f"invalid arguments: {exc}")})

        # Propagate batch failures/conflicts as isError=True while keeping full per-item data.
        is_error = False
        if name in ("o2cloud_upload", "o2cloud_download") and isinstance(result, list):
            is_error = any(
                isinstance(it, dict) and it.get("status") in ("failed", "conflict") for it in result
            )
        elif name == "o2cloud_verify" and isinstance(result, dict):
            is_error = not bool(result.get("verified", True))

        reply: dict[str, Any] = {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
            "isError": is_error,
        }
        if self._protocol_version >= "2025-03-26":
            reply["structuredContent"] = result if isinstance(result, dict) else {"items": result}
        return reply

    def _effective_config(self) -> AppConfig:
        return self._config if self._config is not None else load_config(self.profile)

    def _try_execute_offline_tool(self, name: str, args: dict[str, Any]) -> Any | None:
        if name == "o2cloud_index_status":
            idx = build_metadata_index(self.profile, self._effective_config())
            st = idx.status()
            if args.get("remote") is not None:
                st["coverage"] = idx.coverage(
                    str(args["remote"]),
                    max_age_s=args.get("max_age_s"),
                )
            return st
        if name == "o2cloud_sync_status":
            local_p = Path(str(args["local"]))
            self._check_local_path_allowed(local_p, action=name)
            return sync_status(local_p, str(args["remote"]), profile=self.profile)
        if name == "o2cloud_jobs_list":
            page = JobStore(self.profile).list(
                state=args.get("state"),
                limit=int(args.get("limit", 50)),
                cursor=args.get("cursor"),
            )
            return page.to_dict(item_serializer=lambda j: j.to_dict(include_items=False))
        if name == "o2cloud_jobs_show":
            store = JobStore(self.profile)
            job = store.get(str(args["job_id"]))
            out = job.to_dict(include_items=True)
            if args.get("events"):
                out["events"] = store.read_events(job.job_id)
            return out
        if not args.get("cache"):
            return None
        idx = build_metadata_index(self.profile, self._effective_config())
        if name == "o2cloud_ls":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            if args.get("limit") is not None or args.get("cursor") is not None:
                return idx.list_dir_page(
                    str(args.get("remote", "/")),
                    limit=int(args.get("limit", 100)),
                    cursor=args.get("cursor"),
                    sort=args.get("sort"),
                    reverse=bool(args.get("reverse", False)),
                    mediatype=args.get("type"),
                    min_size=min_b,
                    max_size=max_b,
                ).to_dict(item_serializer=lambda i: i.to_public_dict())
            return [
                i.to_public_dict()
                for i in idx.list_dir(
                    str(args.get("remote", "/")),
                    sort=args.get("sort"),
                    reverse=bool(args.get("reverse", False)),
                    mediatype=args.get("type"),
                    min_size=min_b,
                    max_size=max_b,
                )
            ]
        if name == "o2cloud_du":
            return idx.du(
                str(args.get("remote", "/")),
                max_depth=args.get("max_depth"),
            ).model_dump(mode="json")
        if name == "o2cloud_search":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            if args.get("limit") is not None or args.get("cursor") is not None:
                return idx.search_page(
                    str(args["query"]),
                    folder=args.get("folder"),
                    mediatype=args.get("type"),
                    use_glob=bool(args.get("glob", False)),
                    min_size=min_b,
                    max_size=max_b,
                    limit=int(args.get("limit", 100)),
                    cursor=args.get("cursor"),
                ).to_dict(item_serializer=lambda i: i.to_public_dict())
            return [
                i.to_public_dict()
                for i in idx.search(
                    str(args["query"]),
                    folder=args.get("folder"),
                    mediatype=args.get("type"),
                    use_glob=bool(args.get("glob", False)),
                    min_size=min_b,
                    max_size=max_b,
                )
            ]
        if name == "o2cloud_dedupe":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            return idx.dedupe(
                str(args.get("remote", "/")),
                by=str(args.get("by", "etag")),
                keep=str(args.get("keep", "oldest")),
                min_size=min_b,
                max_size=max_b,
            )
        return None

    def _read_resource(self, uri: str) -> Any:
        svc = self._service_factory()
        try:
            if uri == "o2cloud://quota":
                return svc.storage_quota().model_dump(mode="json")
            if uri == "o2cloud://root":
                return [i.to_public_dict() for i in svc.list_dir("/", detail=True)]
            if uri == "o2cloud://labels":
                return [lbl.to_public_dict() for lbl in svc.list_labels()]
            raise KeyError(uri)
        finally:
            svc.close()

    def _execute_tool(self, svc: O2CloudService, name: str, args: dict[str, Any]) -> Any:
        if name == "o2cloud_whoami":
            return svc.whoami().to_public_dict()
        if name == "o2cloud_account":
            acct = svc.account()
            try:
                plans = svc.plan()
            except O2CloudError:
                plans = []
            return {
                "account": acct.to_public_dict(),
                "plans": [p.to_public_dict() for p in plans],
            }
        if name == "o2cloud_quota":
            payload: dict[str, Any] = svc.storage_quota().model_dump(mode="json")
            if args.get("counts"):
                payload["counts"] = svc.media_counts()
            return payload
        if name == "o2cloud_ls":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            if args.get("limit") is not None or args.get("cursor") is not None:
                return svc.list_dir_page(
                    str(args.get("remote", "/")),
                    limit=int(args.get("limit", 100)),
                    cursor=args.get("cursor"),
                    detail=bool(args.get("detail", True)),
                    sort=args.get("sort"),
                    reverse=bool(args.get("reverse", False)),
                    mediatype=args.get("type"),
                    min_size=min_b,
                    max_size=max_b,
                ).to_dict(item_serializer=lambda i: i.to_public_dict())
            return [
                i.to_public_dict()
                for i in svc.list_dir(
                    str(args.get("remote", "/")),
                    detail=bool(args.get("detail", True)),
                    sort=args.get("sort"),
                    reverse=bool(args.get("reverse", False)),
                    mediatype=args.get("type"),
                    min_size=min_b,
                    max_size=max_b,
                )
            ]
        if name == "o2cloud_tree":
            return [
                i.to_public_dict()
                for i in svc.tree(
                    str(args.get("remote", "/")),
                    detail=bool(args.get("detail", True)),
                    max_depth=args.get("max_depth"),
                    mediatype=args.get("type"),
                )
            ]
        if name == "o2cloud_stat":
            return svc.stat(str(args["remote"])).to_public_dict()
        if name == "o2cloud_du":
            return svc.du(
                str(args.get("remote", "/")),
                max_depth=args.get("max_depth"),
            ).model_dump(mode="json")
        if name == "o2cloud_search":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            if args.get("limit") is not None or args.get("cursor") is not None:
                return svc.search_page(
                    str(args["query"]),
                    folder=args.get("folder"),
                    mediatype=args.get("type"),
                    use_glob=bool(args.get("glob", False)),
                    min_size=min_b,
                    max_size=max_b,
                    limit=int(args.get("limit", 100)),
                    cursor=args.get("cursor"),
                ).to_dict(item_serializer=lambda i: i.to_public_dict())
            return [
                i.to_public_dict()
                for i in svc.search(
                    str(args["query"]),
                    folder=args.get("folder"),
                    mediatype=args.get("type"),
                    use_glob=bool(args.get("glob", False)),
                    min_size=min_b,
                    max_size=max_b,
                )
            ]
        if name == "o2cloud_dedupe":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            return svc.dedupe(
                str(args.get("remote", "/")),
                by=str(args.get("by", "etag")),
                keep=str(args.get("keep", "oldest")),
                trash_duplicates=False,
                min_size=min_b,
                max_size=max_b,
            )
        if name == "o2cloud_labels":
            return [
                lbl.to_public_dict()
                for lbl in svc.list_labels(shared_items=bool(args.get("shared_items", True)))
            ]
        if name == "o2cloud_url":
            return svc.download_url(str(args["remote"]))
        if name == "o2cloud_read_text":
            from .sdk import read_bounded_text

            max_bytes = int(args.get("max_bytes", 65536))
            remote = str(args["remote"])
            return read_bounded_text(svc, remote, max_bytes=max_bytes)
        if name == "o2cloud_sync_plan":
            local_p = Path(str(args["local"]))
            self._check_local_path_allowed(local_p, action=name)
            dir_map = {
                "up": SyncDirection.UP,
                "down": SyncDirection.DOWN,
                "two-way": SyncDirection.TWO_WAY,
            }
            direction = dir_map[str(args.get("direction", "two-way"))]
            return (
                SyncEngine(svc, profile=self.profile)
                .plan(
                    local_p,
                    str(args["remote"]),
                    direction=direction,
                    delete=bool(args.get("delete", False)),
                    resolution=ConflictResolution.NONE,
                    exclude=args.get("exclude") or (),
                    verify_content=bool(args.get("verify_content", False)),
                )
                .to_dict()
            )
        if name == "o2cloud_verify":
            local_p = Path(str(args["local"]))
            self._check_local_path_allowed(local_p, action=name)
            return svc.verify(
                local_p,
                str(args["remote"]),
                exclude=args.get("exclude") or (),
                verify_content=bool(args.get("verify_content", False)),
            )
        if name == "o2cloud_share_list":
            return [s.to_public_dict() for s in svc.share.list(kind=args.get("type"))]
        if name == "o2cloud_trash_ls":
            entries = svc.trash.list()
            kind_filter = args.get("type")
            if kind_filter == "folder":
                entries = [e for e in entries if e.kind == "folder"]
            elif kind_filter is not None:
                entries = [e for e in entries if e.kind != "folder" and e.mediatype == kind_filter]
            return [t.to_public_dict() for t in entries]
        if name == "o2cloud_doctor":
            items = run_doctor(
                self.profile,
                svc.config,
                build_secret_store(self.profile, svc.config),
                online=bool(args.get("online", True)),
                service=svc,
            )
            return [it.to_dict() for it in items]

        # --- write tools --------------------------------------------------
        if name == "o2cloud_index_refresh":
            return build_metadata_index(self.profile, svc.config).refresh(
                svc, str(args.get("remote", "/"))
            )
        if name == "o2cloud_mkdir":
            remote = str(args["remote"])
            svc.mkdir(remote, parents=bool(args.get("parents", False)))
            return {"created": remote}
        if name == "o2cloud_upload":
            sources = [Path(str(p)) for p in args["sources"]]
            for src in sources:
                self._check_local_path_allowed(src, action=name)
            if args.get("bwlimit"):
                bw_b = parse_size(str(args["bwlimit"]))
                if bw_b <= 0:
                    raise UsageError("bwlimit must be > 0")
                svc.set_bandwidth_limit(bw_b)
            items = svc.upload(
                sources,
                str(args.get("to", "/")),
                policy=_parse_policy(args.get("policy")),
                recursive=bool(args.get("recursive", False)),
                dry_run=bool(args.get("dry_run", False)),
                exclude=args.get("exclude") or (),
                jobs=int(args.get("jobs", 1)),
            )
            return [it.to_dict() for it in items]
        if name == "o2cloud_download":
            remotes = [str(r) for r in args["remotes"]]
            dest_p = Path(str(args["to"]))
            self._check_local_path_allowed(dest_p, action=name)
            if args.get("bwlimit"):
                bw_b = parse_size(str(args["bwlimit"]))
                if bw_b <= 0:
                    raise UsageError("bwlimit must be > 0")
                svc.set_bandwidth_limit(bw_b)
            items = svc.download(
                remotes,
                dest_p,
                policy=_parse_policy(args.get("policy")),
                recursive=bool(args.get("recursive", False)),
                resume=bool(args.get("resume", False)),
                dry_run=bool(args.get("dry_run", False)),
                exclude=args.get("exclude") or (),
                jobs=int(args.get("jobs", 1)),
            )
            return [it.to_dict() for it in items]
        if name == "o2cloud_mv":
            status = svc.move(
                str(args["src"]),
                str(args["dst"]),
                policy=_parse_policy(args.get("policy")),
            )
            return {"moved": args["src"], "to": args["dst"], "status": status}
        if name == "o2cloud_cp":
            status = svc.copy(
                str(args["src"]),
                str(args["dst"]),
                policy=_parse_policy(args.get("policy")),
                recursive=bool(args.get("recursive", False)),
            )
            return {"copied": args["src"], "to": args["dst"], "status": status}
        if name == "o2cloud_share_create":
            remote = str(args["remote"])
            norm = normalize_remote(remote)
            if norm != "/" and svc._safe_folder_exists(norm):
                fid = svc.resolver.resolve_folder(norm)
                link = svc.share.create(
                    fid,
                    expires_at=args.get("expires"),
                    description=str(args.get("description", "")),
                    is_folder=True,
                )
            else:
                item = svc.resolver.resolve_item(remote)
                link = svc.share.create(
                    item.id,
                    expires_at=args.get("expires"),
                    description=str(args.get("description", "")),
                    is_folder=False,
                )
            return link.to_public_dict()
        if name == "o2cloud_trash_restore":
            item_id = str(args["item_id"])
            svc.trash.restore(item_id)
            return {"restored": item_id}

        # --- delete tools -------------------------------------------------
        if name == "o2cloud_rm":
            remote = str(args["remote"])
            permanent = bool(args.get("permanent", False))
            if permanent and args.get("confirm") is not True:
                raise UsageError("o2cloud_rm with permanent=true requires confirm=true")
            svc.remove(remote, permanent=permanent)
            return {"removed": remote, "permanent": permanent}
        if name == "o2cloud_share_revoke":
            sid = str(args["share_id"])
            svc.share.revoke(sid, is_folder=bool(args.get("is_folder", False)))
            return {"revoked": sid}
        if name == "o2cloud_trash_empty":
            if not args.get("confirm"):
                raise UsageError("o2cloud_trash_empty requires confirm=true")
            removed = svc.trash.empty()
            return {"emptied": True, "removed": removed}
        raise UsageError(f"unhandled tool: {name}")  # pragma: no cover

    # --- stdio loop -------------------------------------------------------
    def serve_stdio(
        self,
        inp: IO[str] | None = None,
        out: IO[str] | None = None,
    ) -> None:
        """Read newline-delimited JSON-RPC 2.0 requests from *inp* and write replies to *out*."""
        in_stream = inp if inp is not None else sys.stdin
        out_stream = out if out is not None else sys.stdout
        if inp is None and out is None:
            for s in (in_stream, out_stream):
                reconf = getattr(s, "reconfigure", None)
                if callable(reconf):
                    with contextlib.suppress(OSError, ValueError):
                        reconf(encoding="utf-8", errors="replace")
        while True:
            raw_line = in_stream.readline(MAX_STDIO_LINE_BYTES + 1)
            if not raw_line:
                break
            if len(raw_line) > MAX_STDIO_LINE_BYTES and not raw_line.endswith("\n"):
                # Drain the remainder of the oversized line without buffering it.
                while True:
                    discard = in_stream.readline(65536)
                    if not discard or discard.endswith("\n"):
                        break
                resp: dict[str, Any] | None = _rpc_error(
                    None,
                    -32600,
                    f"request exceeds maximum line size ({MAX_STDIO_LINE_BYTES} bytes)",
                )
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = _rpc_error(None, -32700, f"parse error: {exc}")
            else:
                if not isinstance(msg, dict):
                    resp = _rpc_error(None, -32600, "invalid request: expected JSON object")
                else:
                    resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()


def _rpc_result(msg_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id: Any, code: int, message: str, *, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _tool_error(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": True,
    }


__all__ = ["McpServer", "McpToolSpec", "ALL_TOOLS", "RESOURCES"]
