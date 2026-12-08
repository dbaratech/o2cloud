"""Portable, deterministic filesystem preflight and collision mapping (P0-06).

Shared across ``upload``, ``download``, ``sync``, and WebDAV so every surface
validates filenames, reserved Windows device names, forbidden characters,
case/Unicode (NFC/NFD) equivalence collisions, path-length bounds, and
symlink/reparse-point/special-file policies consistently.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

FsProfileName = Literal["auto", "posix", "macos_apfs", "windows_ntfs", "exfat"]
SymlinkPolicy = Literal["skip", "error", "follow"]
LocalEntryKind = Literal["file", "dir", "symlink", "reparse_point", "special", "missing"]

_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_WINDOWS_FORBIDDEN_CHARS: frozenset[str] = frozenset('<>:"/\\|?*')


@dataclass(frozen=True)
class PathIssue:
    """One portability or safety issue detected during filesystem preflight."""

    code: Literal[
        "traversal_segment",
        "reserved_name",
        "forbidden_char",
        "trailing_dot_or_space",
        "component_too_long",
        "path_too_long",
        "case_or_unicode_collision",
        "symlink_or_special",
    ]
    message: str
    component: str
    suggested_name: str | None = None


@dataclass
class PreflightResult:
    """Outcome of validating a remote relative path against a target local root."""

    remote_path: str
    local_rel_parts: list[str]
    target_path: Path | None
    issues: list[PathIssue] = field(default_factory=list)
    mapped: bool = False

    @property
    def ok(self) -> bool:
        return not self.issues


def resolve_fs_profile(profile: FsProfileName = "auto", *, root: Path | None = None) -> str:
    """Resolve ``"auto"`` into a concrete filesystem profile name."""
    if profile != "auto":
        return profile
    if sys.platform == "win32":
        return "windows_ntfs"
    if sys.platform == "darwin":
        if root is not None and _is_case_sensitive_dir(root):
            return "posix"
        return "macos_apfs"
    return "posix"


def _is_case_sensitive_dir(root: Path) -> bool:
    """Best-effort probe whether *root* distinguishes case (e.g. APFS case-sensitive)."""
    try:
        target = (root if root.exists() else root.parent).resolve()
        if not target.name:
            return False
        upper = target.with_name(target.name.upper())
        lower = target.with_name(target.name.lower())
        if upper != lower and upper.exists() and lower.exists():
            return not os.path.samefile(upper, lower)
    except (OSError, ValueError):
        pass
    return False


def equivalence_segment_key(segment: str, profile: str) -> str:
    """Return canonical equivalence key for one path segment under *profile*.

    Two distinct remote segments with the same equivalence key WOULD collide
    (silently overwrite each other) on the target filesystem.
    """
    if profile == "macos_apfs":
        return unicodedata.normalize("NFD", segment).casefold()
    if profile in ("windows_ntfs", "exfat"):
        return unicodedata.normalize("NFC", segment.rstrip(" .")).casefold()
    return segment


def equivalence_path_key(rel_parts: Sequence[str], profile: str) -> tuple[str, ...]:
    """Return canonical equivalence key for a relative path under *profile*."""
    return tuple(equivalence_segment_key(seg, profile) for seg in rel_parts)


def validate_local_component(
    name: str,
    *,
    profile: FsProfileName = "auto",
    item_id: str | None = None,
) -> list[PathIssue]:
    """Validate one path component against *profile* rules (NTFS/exFAT/APFS/POSIX)."""
    eff = resolve_fs_profile(profile)
    issues: list[PathIssue] = []

    if name in ("", ".", "..") or "/" in name or "\\" in name or "\x00" in name:
        issues.append(
            PathIssue(
                code="traversal_segment",
                message=f"unsafe path segment {name!r}",
                component=name,
                suggested_name=safe_map_component(name, item_id=item_id, profile=eff),
            )
        )
        return issues

    if eff in ("windows_ntfs", "exfat"):
        if any(ch in _WINDOWS_FORBIDDEN_CHARS or ord(ch) < 32 for ch in name):
            issues.append(
                PathIssue(
                    code="forbidden_char",
                    message=f"character forbidden on {eff} in {name!r}",
                    component=name,
                    suggested_name=safe_map_component(name, item_id=item_id, profile=eff),
                )
            )
        if name.endswith((" ", ".")):
            issues.append(
                PathIssue(
                    code="trailing_dot_or_space",
                    message=f"trailing dot or space disallowed on {eff}: {name!r}",
                    component=name,
                    suggested_name=safe_map_component(name, item_id=item_id, profile=eff),
                )
            )
        stem = name.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED_STEMS:
            issues.append(
                PathIssue(
                    code="reserved_name",
                    message=f"reserved device name on {eff}: {name!r}",
                    component=name,
                    suggested_name=safe_map_component(name, item_id=item_id, profile=eff),
                )
            )

    max_comp = 255
    comp_len = (
        len(name.encode("utf-16-le")) // 2
        if eff in ("windows_ntfs", "exfat")
        else len(name.encode("utf-8"))
    )
    if comp_len > max_comp:
        issues.append(
            PathIssue(
                code="component_too_long",
                message=f"component exceeds {max_comp} units on {eff}: {name!r}",
                component=name,
                suggested_name=safe_map_component(name, item_id=item_id, profile=eff),
            )
        )
    return issues


def safe_map_component(
    name: str,
    *,
    item_id: str | None = None,
    profile: str = "windows_ntfs",
) -> str:
    """Deterministically map an incompatible component to a safe, reversible filename."""
    suffix_seed = item_id or hashlib.sha256(name.encode("utf-8", errors="replace")).hexdigest()
    tag = re_safe_tag(suffix_seed)

    cleaned = "".join(
        "_" if (ch in _WINDOWS_FORBIDDEN_CHARS or ch in ("/", "\\", "\x00") or ord(ch) < 32) else ch
        for ch in name
    )
    cleaned = cleaned.rstrip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = f"item_{tag}"

    stem, dot, ext = cleaned.rpartition(".")
    if not dot or not stem:
        stem, ext = cleaned, ""

    if (
        profile in ("windows_ntfs", "exfat") and stem.upper() in _WINDOWS_RESERVED_STEMS
    ) or cleaned != name:
        stem = f"{stem}_o2_{tag}"

    ext_part = f".{ext}" if ext else ""
    max_stem = max(16, 240 - len(ext_part.encode("utf-8")))
    while len(stem.encode("utf-8")) > max_stem:
        stem = stem[:-1]
    mapped = f"{stem}{ext_part}"
    if mapped == name and (
        name.upper().split(".", 1)[0] in _WINDOWS_RESERVED_STEMS or len(name.encode("utf-8")) > 255
    ):
        mapped = f"{stem[:200]}_o2_{tag}{ext_part}"
    return mapped


def re_safe_tag(seed: str) -> str:
    alnum = "".join(ch for ch in seed if ch.isalnum())
    if len(alnum) >= 6:
        return alnum[:6]
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:6]


def preflight_local_path(
    local_root: Path,
    rel_parts: Sequence[str],
    *,
    remote_path: str,
    item_id: str | None = None,
    profile: FsProfileName = "auto",
    auto_map: bool = False,
    max_path_len: int | None = None,
) -> PreflightResult:
    """Validate and optionally map *rel_parts* under *local_root* safely before I/O."""
    eff = resolve_fs_profile(profile, root=local_root)
    issues: list[PathIssue] = []
    mapped_parts: list[str] = []
    did_map = False

    for seg in rel_parts:
        seg_issues = validate_local_component(seg, profile=eff, item_id=item_id)  # type: ignore[arg-type]
        if seg_issues:
            if auto_map and all(i.code != "traversal_segment" for i in seg_issues):
                mapped = safe_map_component(seg, item_id=item_id, profile=eff)
                mapped_parts.append(mapped)
                did_map = True
            else:
                issues.extend(seg_issues)
                mapped_parts.append(seg)
        else:
            mapped_parts.append(seg)

    if any(i.code == "traversal_segment" for i in issues):
        return PreflightResult(
            remote_path=remote_path,
            local_rel_parts=mapped_parts,
            target_path=None,
            issues=issues,
            mapped=did_map,
        )

    resolved_root = local_root.resolve()
    candidate = (resolved_root / Path(*mapped_parts)) if mapped_parts else resolved_root
    # Confinement check BEFORE touching the filesystem (uses lexically normalized path + resolve).
    try:
        resolved_candidate = candidate.resolve()
    except OSError:
        resolved_candidate = candidate
    if not resolved_candidate.is_relative_to(resolved_root):
        issues.append(
            PathIssue(
                code="traversal_segment",
                message="target path escapes destination root",
                component="/".join(rel_parts),
            )
        )
        return PreflightResult(
            remote_path=remote_path,
            local_rel_parts=mapped_parts,
            target_path=None,
            issues=issues,
            mapped=did_map,
        )

    limit = max_path_len
    if limit is None:
        limit = 248 if eff in ("windows_ntfs", "exfat") else 4096
    if len(str(resolved_candidate)) > limit:
        issues.append(
            PathIssue(
                code="path_too_long",
                message=f"destination path exceeds {limit} chars on {eff}",
                component="/".join(mapped_parts),
            )
        )

    return PreflightResult(
        remote_path=remote_path,
        local_rel_parts=mapped_parts,
        target_path=resolved_candidate,
        issues=issues,
        mapped=did_map,
    )


def detect_fs_collisions(
    remote_rel_paths: Sequence[str],
    *,
    profile: FsProfileName = "auto",
) -> dict[tuple[str, ...], list[str]]:
    """Return groups of distinct *remote_rel_paths* that collide on *profile*.

    Detects case-insensitive collisions (``Foto.jpg`` vs ``foto.jpg``),
    APFS Unicode NFC/NFD collisions (``café.txt`` vs ``cafe\\u0301.txt``),
    and Windows trailing dot/space collisions.
    """
    eff = resolve_fs_profile(profile)
    buckets: dict[tuple[str, ...], list[str]] = {}
    for rel in remote_rel_paths:
        parts = [p for p in rel.replace("\\", "/").split("/") if p]
        key = equivalence_path_key(parts, eff)
        bucket = buckets.setdefault(key, [])
        if rel not in bucket:
            bucket.append(rel)
    return {k: v for k, v in buckets.items() if len(v) > 1}


def classify_local_entry(path: Path) -> LocalEntryKind:
    """Classify a local filesystem entry without following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return "missing"
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        return "symlink"
    # Windows reparse point / junction detection when exposed by os.lstat.
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if file_attrs and (file_attrs & reparse_flag):
        return "reparse_point"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    return "special"


class NameMappingTable:
    """Reversible remote-id <-> local mapped relative-path mapping table."""

    def __init__(self) -> None:
        self._by_id: dict[str, dict[str, str]] = {}

    def record(self, item_id: str, remote_path: str, local_rel: str) -> None:
        self._by_id[item_id] = {"remote_path": remote_path, "local_rel": local_rel}

    def lookup(self, item_id: str) -> dict[str, str] | None:
        return self._by_id.get(item_id)

    def to_dict(self) -> dict[str, Any]:
        return dict(self._by_id)


__all__ = [
    "FsProfileName",
    "SymlinkPolicy",
    "LocalEntryKind",
    "PathIssue",
    "PreflightResult",
    "NameMappingTable",
    "resolve_fs_profile",
    "equivalence_segment_key",
    "equivalence_path_key",
    "validate_local_component",
    "safe_map_component",
    "preflight_local_path",
    "detect_fs_collisions",
    "classify_local_entry",
]
