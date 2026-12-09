"""Private user-only filesystem persistence helpers (``0700`` dirs / ``0600`` files)."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def ensure_private_dir(path: Path) -> Path:
    """Create *path* (and parents) and tighten directory mode to ``0700`` on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.chmod(0o700)
    return path


def atomic_write_private_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Atomically write *content* to *path* with ``0700`` parent dir and ``0600`` file mode."""
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content.encode(encoding))
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def append_private_line(path: Path, line: str, *, encoding: str = "utf-8") -> None:
    """Append one UTF-8 line to *path* ensuring ``0700`` parent dir and ``0600`` file mode."""
    ensure_private_dir(path.parent)
    fd = os.open(str(path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "ab") as fh:
            fh.write((line + "\n").encode(encoding))
            fh.flush()
        with contextlib.suppress(OSError):
            path.chmod(0o600)
    except Exception:
        raise


def precreate_private_file(path: Path) -> None:
    """Ensure *path* exists with ``0700`` parent dir and ``0600`` file mode before opening."""
    ensure_private_dir(path.parent)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    with contextlib.suppress(OSError):
        path.chmod(0o600)


__all__ = [
    "append_private_line",
    "atomic_write_private_text",
    "ensure_private_dir",
    "precreate_private_file",
]
