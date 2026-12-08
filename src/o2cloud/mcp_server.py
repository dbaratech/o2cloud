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

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

from . import __version__
from .commands.doctor_cmd import run_doctor
from .errors import O2CloudError, UsageError
from .index import MetadataIndex
from .output import parse_size
from .paths import normalize_remote
from .secrets import SecretStore
from .service import ConflictPolicy, O2CloudService

PermissionTier = Literal["read", "write", "delete"]

_SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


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
            "Inspect local SQLite WAL metadata index status (offline, never contacts SAPI)."
        ),
        input_schema=_obj_schema({}),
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
        description="Read-only comparison of a local file or directory against a remote path.",
        input_schema=_obj_schema(
            {
                "local": {"type": "string"},
                "remote": {"type": "string"},
                "exclude": {"type": "array", "items": {"type": "string"}},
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
        input_schema=_obj_schema({}),
    ),
    McpToolSpec(
        name="o2cloud_doctor",
        tier="read",
        description="Run read-only diagnostics on config, credentials, browser extra, and session.",
        input_schema=_obj_schema({"online": {"type": "boolean", "default": True}}),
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
        description="Delete a remote file or folder (soft-delete to trash by default).",
        input_schema=_obj_schema(
            {
                "remote": {"type": "string"},
                "permanent": {"type": "boolean", "default": False},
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


class McpServer:
    """In-process JSON-RPC 2.0 MCP server backed by :class:`O2CloudService`."""

    def __init__(
        self,
        service_factory: Callable[[], O2CloudService],
        *,
        profile: str = "default",
        allow_write: bool = False,
        allow_delete: bool = False,
    ) -> None:
        self._service_factory = service_factory
        self.profile = profile
        self.allow_write = allow_write
        self.allow_delete = allow_delete

    def _is_allowed(self, tier: PermissionTier) -> bool:
        if tier == "read":
            return True
        if tier == "write":
            return self.allow_write
        return self.allow_delete

    def enabled_tools(self) -> list[dict[str, Any]]:
        """Return MCP-formatted tool definitions enabled for the active permission tier."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in ALL_TOOLS
            if self._is_allowed(tool.tier)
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
                return _rpc_error(msg_id, -32000, exc.message, data=exc.to_error_dict())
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
        if not self._is_allowed(spec.tier):
            flag = "--allow-write" if spec.tier == "write" else "--allow-delete"
            return _tool_error(
                {
                    "code": "permission_denied",
                    "message": (
                        f"tool '{name}' requires {spec.tier} permission "
                        f"(restart 'o2cloud mcp' with {flag})"
                    ),
                }
            )

        try:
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
            return _tool_error({"code": "usage", "message": f"invalid arguments: {exc}"})

        return {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
            "isError": False,
        }

    def _try_execute_offline_tool(self, name: str, args: dict[str, Any]) -> Any | None:
        if name == "o2cloud_index_status":
            return MetadataIndex(self.profile).status()
        if not args.get("cache"):
            return None
        idx = MetadataIndex(self.profile)
        if name == "o2cloud_du":
            return idx.du(
                str(args.get("remote", "/")),
                max_depth=args.get("max_depth"),
            ).model_dump(mode="json")
        if name == "o2cloud_search":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            return [
                i.model_dump(mode="json")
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
                return [i.model_dump(mode="json") for i in svc.list_dir("/", detail=True)]
            if uri == "o2cloud://labels":
                return [lbl.model_dump(mode="json") for lbl in svc.list_labels()]
            raise KeyError(uri)
        finally:
            svc.close()

    def _execute_tool(self, svc: O2CloudService, name: str, args: dict[str, Any]) -> Any:
        if name == "o2cloud_whoami":
            return svc.whoami().model_dump(mode="json", by_alias=True)
        if name == "o2cloud_quota":
            payload: dict[str, Any] = svc.storage_quota().model_dump(mode="json")
            if args.get("counts"):
                payload["counts"] = svc.media_counts()
            return payload
        if name == "o2cloud_ls":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            return [
                i.model_dump(mode="json")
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
                i.model_dump(mode="json")
                for i in svc.tree(
                    str(args.get("remote", "/")),
                    detail=bool(args.get("detail", True)),
                    max_depth=args.get("max_depth"),
                    mediatype=args.get("type"),
                )
            ]
        if name == "o2cloud_stat":
            return svc.stat(str(args["remote"])).model_dump(mode="json")
        if name == "o2cloud_du":
            return svc.du(
                str(args.get("remote", "/")),
                max_depth=args.get("max_depth"),
            ).model_dump(mode="json")
        if name == "o2cloud_search":
            min_b = parse_size(str(args["min_size"])) if args.get("min_size") else None
            max_b = parse_size(str(args["max_size"])) if args.get("max_size") else None
            return [
                i.model_dump(mode="json")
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
                lbl.model_dump(mode="json")
                for lbl in svc.list_labels(shared_items=bool(args.get("shared_items", True)))
            ]
        if name == "o2cloud_url":
            return svc.download_url(str(args["remote"]))
        if name == "o2cloud_verify":
            return svc.verify(
                Path(str(args["local"])),
                str(args["remote"]),
                exclude=args.get("exclude") or (),
            )
        if name == "o2cloud_share_list":
            return [s.model_dump(mode="json") for s in svc.share.list(kind=args.get("type"))]
        if name == "o2cloud_trash_ls":
            return [t.model_dump(mode="json") for t in svc.trash.list()]
        if name == "o2cloud_doctor":
            items = run_doctor(
                self.profile,
                svc.config,
                SecretStore(self.profile),
                online=bool(args.get("online", True)),
                service=svc,
            )
            return [it.to_dict() for it in items]

        # --- write tools --------------------------------------------------
        if name == "o2cloud_mkdir":
            remote = str(args["remote"])
            svc.mkdir(remote, parents=bool(args.get("parents", False)))
            return {"created": remote}
        if name == "o2cloud_upload":
            sources = [Path(str(p)) for p in args["sources"]]
            items = svc.upload(
                sources,
                str(args.get("to", "/")),
                policy=_parse_policy(args.get("policy")),
                recursive=bool(args.get("recursive", False)),
                dry_run=bool(args.get("dry_run", False)),
                exclude=args.get("exclude") or (),
            )
            return [it.to_dict() for it in items]
        if name == "o2cloud_download":
            remotes = [str(r) for r in args["remotes"]]
            items = svc.download(
                remotes,
                Path(str(args["to"])),
                policy=_parse_policy(args.get("policy")),
                recursive=bool(args.get("recursive", False)),
                resume=bool(args.get("resume", False)),
                dry_run=bool(args.get("dry_run", False)),
                exclude=args.get("exclude") or (),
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
            return link.model_dump(mode="json")
        if name == "o2cloud_trash_restore":
            item_id = str(args["item_id"])
            svc.trash.restore(item_id)
            return {"restored": item_id}

        # --- delete tools -------------------------------------------------
        if name == "o2cloud_rm":
            remote = str(args["remote"])
            permanent = bool(args.get("permanent", False))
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
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                resp: dict[str, Any] | None = _rpc_error(None, -32700, f"parse error: {exc}")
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
