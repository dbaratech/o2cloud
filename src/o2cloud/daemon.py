"""Per-user session daemon, single-instance lock, versioned local IPC & autostart (P2-03).

Coordinates persistent jobs, sync pairs, and state per profile with user-only
permissions (``0700`` dir / ``0600`` state & Unix domain socket) so CLI, MCP,
Local Web Console, and Desktop/Tray share one coordinator without duplicate
processes or lock races.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from . import __version__
from .config import DEFAULT_PROFILE, AppConfig, load_config, state_dir
from .errors import AuthError, ConflictError, NotFoundError, O2CloudError, UsageError
from .jobs import VALID_CONFLICT_CHOICES, ConflictChoice, JobStore
from .logging import get_logger
from .secrets import SecretStore
from .service import O2CloudService
from .sync import ConflictResolution, SyncDirection, SyncEngine

_log = get_logger()

IPC_PROTOCOL_VERSION = 1


def daemon_lock_path(profile: str = DEFAULT_PROFILE) -> Path:
    return state_dir(profile) / "daemon.lock"


def daemon_state_path(profile: str = DEFAULT_PROFILE) -> Path:
    return state_dir(profile) / "daemon.json"


def daemon_socket_path(profile: str = DEFAULT_PROFILE) -> Path:
    """Return a user-only Unix socket path fitting within macOS's 104-byte sun_path limit."""
    preferred = state_dir(profile) / "daemon.sock"
    if len(str(preferred).encode("utf-8")) <= 96:
        return preferred
    uid = os.getuid() if hasattr(os, "getuid") else 0
    digest = hashlib.sha256(str(preferred).encode("utf-8")).hexdigest()[:12]
    runtime_dir = Path(tempfile.gettempdir()) / f"o2cloud-{uid}"
    return runtime_dir / f"{digest}.sock"


@dataclass
class SyncPairConfig:
    """One local <-> remote sync pair managed by the user daemon."""

    local_root: str
    remote_root: str = "/"
    direction: str = "two-way"
    delete: bool = False
    conflict_policy: str = "none"
    interval_s: float = 300.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "local_root": self.local_root,
            "remote_root": self.remote_root,
            "direction": self.direction,
            "delete": self.delete,
            "conflict_policy": self.conflict_policy,
            "interval_s": self.interval_s,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SyncPairConfig:
        return cls(
            local_root=str(data["local_root"]),
            remote_root=str(data.get("remote_root", "/")),
            direction=str(data.get("direction", "two-way")),
            delete=bool(data.get("delete", False)),
            conflict_policy=str(data.get("conflict_policy", "none")),
            interval_s=float(data.get("interval_s", 300.0)),
        )


class DaemonSingleInstanceLock:
    """OS-enforced non-blocking single-instance lock for a profile's user daemon."""

    _HELD: set[Path] = set()
    _HELD_GUARD = threading.Lock()

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            self.path.parent.chmod(0o700)
        with self._HELD_GUARD:
            if self.path in self._HELD:
                raise ConflictError(
                    f"user daemon is already running (lock held: {self.path})",
                    detail={"lock": str(self.path)},
                )
            self._HELD.add(self.path)

        fd: int | None = None
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
            if sys.platform == "win32":  # pragma: no cover
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode())
            self._fd = fd
        except OSError as exc:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with self._HELD_GUARD:
                self._HELD.discard(self.path)
            raise ConflictError(
                f"user daemon is already running for this profile ({self.path})",
                detail={"lock": str(self.path)},
            ) from exc

    def release(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                if sys.platform == "win32":  # pragma: no cover
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            with contextlib.suppress(OSError):
                os.close(fd)
        with self._HELD_GUARD:
            self._HELD.discard(self.path)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.parent.chmod(0o700)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@dataclass
class UserDaemon:
    """In-process + local-IPC coordinator for one profile's background jobs and sync pairs."""

    profile: str = DEFAULT_PROFILE
    service_factory: Callable[[], O2CloudService] | None = None
    config: AppConfig | None = None
    pairs: list[SyncPairConfig] = field(default_factory=list)
    paused: bool = False
    ipc_token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    last_sync_at: str | None = None
    last_status: str = "idle"
    last_error: str | None = None
    _started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    _stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: DaemonSingleInstanceLock | None = field(default=None, init=False, repr=False)
    _ipc_sock: socket.socket | None = field(default=None, init=False, repr=False)
    _bound_socket: Path | None = field(default=None, init=False, repr=False)
    _ipc_thread: threading.Thread | None = field(default=None, init=False, repr=False)

    def _effective_config(self) -> AppConfig:
        return self.config if self.config is not None else load_config(self.profile)

    def _make_service(self) -> O2CloudService:
        if self.service_factory is not None:
            return self.service_factory()
        return O2CloudService(self._effective_config(), SecretStore(self.profile))

    def status_dict(self) -> dict[str, Any]:
        store = JobStore(self.profile)
        jobs = store.list(limit=100).items
        pending = sum(1 for j in jobs if j.state in ("queued", "active", "paused"))
        conflicts = sum(1 for j in jobs if j.state == "conflict")
        needs_sess = sum(1 for j in jobs if j.state == "needs_session")
        return {
            "running": self._lock is not None and not self._stop_event.is_set(),
            "pid": os.getpid(),
            "version": __version__,
            "protocol_version": IPC_PROTOCOL_VERSION,
            "profile": self.profile,
            "paused": self.paused,
            "last_status": self.last_status,
            "last_sync_at": self.last_sync_at,
            "last_error": self.last_error,
            "started_at": self._started_at,
            "pairs": [p.to_dict() for p in self.pairs],
            "pending_jobs": pending,
            "conflict_jobs": conflicts,
            "needs_session_jobs": needs_sess,
            "socket_path": str(daemon_socket_path(self.profile)),
        }

    def _write_state_file(self, *, endpoint: str | None = None) -> None:
        payload = self.status_dict()
        payload["ipc_token"] = self.ipc_token
        payload["ipc_endpoint"] = endpoint or str(daemon_socket_path(self.profile))
        _atomic_write_json(daemon_state_path(self.profile), payload)

    def start(self, *, bind_ipc: bool = True, socket_override: Path | None = None) -> Path | None:
        """Acquire single-instance lock and optionally bind user-only local Unix socket IPC."""
        lock = DaemonSingleInstanceLock(daemon_lock_path(self.profile))
        lock.acquire()
        self._lock = lock
        self._stop_event.clear()

        bound_path: Path | None = None
        if bind_ipc and hasattr(socket, "AF_UNIX") and sys.platform != "win32":
            sock_path = (
                socket_override if socket_override is not None else daemon_socket_path(self.profile)
            )
            if len(str(sock_path).encode("utf-8")) > 96:
                uid = os.getuid() if hasattr(os, "getuid") else 0
                digest = hashlib.sha256(str(sock_path).encode("utf-8")).hexdigest()[:12]
                sock_path = Path(tempfile.gettempdir()) / f"o2cloud-{uid}" / f"{digest}.sock"
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                sock_path.parent.chmod(0o700)
            if sock_path.exists():
                with contextlib.suppress(OSError):
                    sock_path.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            with contextlib.suppress(OSError):
                os.chmod(sock_path, 0o600)
            srv.listen(8)
            srv.settimeout(0.2)
            self._ipc_sock = srv
            self._bound_socket = sock_path
            bound_path = sock_path
            self._ipc_thread = threading.Thread(
                target=self._serve_ipc_loop, daemon=True, name=f"o2cloud-daemon-{self.profile}"
            )
            self._ipc_thread.start()

        self._write_state_file(endpoint=str(bound_path) if bound_path else None)
        return bound_path

    def stop(self) -> None:
        """Gracefully shut down IPC listener, remove socket/state, and release OS lock."""
        self._stop_event.set()
        if self._ipc_sock is not None:
            sock = self._ipc_sock
            self._ipc_sock = None
            with contextlib.suppress(OSError):
                sock.close()
        if self._ipc_thread is not None:
            self._ipc_thread.join(timeout=2.0)
            self._ipc_thread = None
        for sock_path in {daemon_socket_path(self.profile), self._bound_socket}:
            if sock_path is not None and sock_path.exists():
                with contextlib.suppress(OSError):
                    sock_path.unlink()
        self._bound_socket = None
        st_path = daemon_state_path(self.profile)
        if st_path.exists():
            with contextlib.suppress(OSError):
                st_path.unlink()
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def _handle_ipc_connection(self, conn: socket.socket) -> None:
        with conn:
            try:
                raw = b""
                while not raw.endswith(b"\n") and len(raw) < 65536:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                if not raw:
                    return
                req = json.loads(raw.decode("utf-8"))
                resp = self.handle_ipc_request(req)
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            except Exception as exc:
                err = {"ok": False, "error": {"code": "server", "message": str(exc)}}
                with contextlib.suppress(OSError):
                    conn.sendall((json.dumps(err) + "\n").encode("utf-8"))

    def _serve_ipc_loop(self) -> None:
        while not self._stop_event.is_set() and self._ipc_sock is not None:
            try:
                conn, _ = self._ipc_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._handle_ipc_connection(conn)

    def handle_ipc_request(self, req: dict[str, Any]) -> dict[str, Any]:
        """Validate version + token and dispatch one local daemon IPC request."""
        if not isinstance(req, dict):
            return {"ok": False, "error": {"code": "usage", "message": "request must be object"}}
        if req.get("protocol_version") != IPC_PROTOCOL_VERSION:
            return {
                "ok": False,
                "error": {
                    "code": "usage",
                    "message": f"unsupported protocol_version {req.get('protocol_version')!r}",
                },
            }
        token = str(req.get("token") or "")
        if not token or not hmac.compare_digest(token, self.ipc_token):
            return {"ok": False, "error": {"code": "auth", "message": "invalid daemon IPC token"}}

        method = str(req.get("method") or "")
        params = dict(req.get("params") or {})
        try:
            data = self._dispatch_ipc(method, params)
            return {"ok": True, "protocol_version": IPC_PROTOCOL_VERSION, "data": data}
        except O2CloudError as exc:
            return {
                "ok": False,
                "protocol_version": IPC_PROTOCOL_VERSION,
                "error": exc.to_error_dict(),
            }

    def _dispatch_ipc(self, method: str, params: dict[str, Any]) -> Any:
        store = JobStore(self.profile)
        if method == "ping":
            return {"pong": True, "version": __version__, "profile": self.profile}
        if method == "status":
            return self.status_dict()
        if method == "pause":
            self.paused = True
            self.last_status = "paused"
            self._write_state_file()
            return self.status_dict()
        if method == "resume":
            self.paused = False
            self.last_status = "idle"
            self._write_state_file()
            return self.status_dict()
        if method == "jobs_list":
            page = store.list(state=params.get("state"), limit=int(params.get("limit", 50)))
            return page.to_dict(item_serializer=lambda j: j.to_dict(include_items=False))
        if method == "jobs_show":
            return store.get(str(params["job_id"])).to_dict(include_items=True)
        if method == "job_retry":
            job, retryable = store.prepare_retry(str(params["job_id"]))
            out = job.to_dict(include_items=True)
            out["retryable_count"] = len(retryable)
            return out
        if method == "resolve_conflict":
            choice = str(params.get("choice", "")).strip().lower().replace("-", "_")
            if choice not in VALID_CONFLICT_CHOICES:
                raise UsageError(f"invalid conflict choice {choice!r}")
            return store.resolve_conflict(
                str(params["job_id"]), str(params["item_key"]), cast(ConflictChoice, choice)
            ).to_dict(include_items=True)
        if method == "sync_now":
            return self.run_sync_cycle(
                local_root=params.get("local_root"),
                remote_root=params.get("remote_root"),
                dry_run=bool(params.get("dry_run", False)),
            )
        if method == "shutdown":
            self._stop_event.set()
            return {"stopping": True}
        raise NotFoundError(f"unknown daemon IPC method: {method}")

    def run_sync_cycle(
        self,
        *,
        local_root: str | None = None,
        remote_root: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute one sync cycle (honoring pause state and recording durable jobs)."""
        if self.paused:
            return {"skipped": True, "reason": "daemon_paused"}
        pair = (
            SyncPairConfig(local_root=local_root, remote_root=remote_root or "/")
            if local_root is not None
            else (self.pairs[0] if self.pairs else None)
        )
        if pair is None:
            raise UsageError("no sync pair configured on daemon")

        direction = {
            "up": SyncDirection.UP,
            "down": SyncDirection.DOWN,
            "two-way": SyncDirection.TWO_WAY,
        }.get(pair.direction, SyncDirection.TWO_WAY)
        resolution = {
            "prefer_local": ConflictResolution.PREFER_LOCAL,
            "prefer_remote": ConflictResolution.PREFER_REMOTE,
        }.get(pair.conflict_policy, ConflictResolution.NONE)

        svc = self._make_service()
        store = JobStore(self.profile)
        try:
            engine = SyncEngine(svc, profile=self.profile)
            plan = engine.run(
                Path(pair.local_root),
                pair.remote_root,
                direction=direction,
                delete=pair.delete,
                dry_run=dry_run,
                resolution=resolution,
            )
            self.last_sync_at = datetime.now(UTC).isoformat()
            self.last_error = None
            self.last_status = "conflict" if plan.conflicts else "synced"
            out = plan.to_dict()
            out["dry_run"] = dry_run
            if not dry_run:
                from .commands.sync_cmd import _record_sync_job

                out["job_id"] = _record_sync_job(
                    self.profile,
                    local=Path(pair.local_root),
                    remote=pair.remote_root,
                    base_url=svc.config.base_url,
                    result=out,
                )
            self._write_state_file()
            return out
        except AuthError as exc:
            self.last_status = "needs_session"
            self.last_error = exc.message
            j = store.create(
                kind="sync",
                local_root=pair.local_root,
                remote_root=pair.remote_root,
                state="needs_session",
            )
            store.mark_needs_session(j.job_id, detail=exc.message)
            self._write_state_file()
            return {
                "state": "needs_session",
                "job_id": j.job_id,
                "error": exc.to_error_dict(),
                "next_action": j.next_action,
            }
        finally:
            svc.close()


def send_daemon_ipc(
    socket_path: Path,
    *,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Send one versioned JSON IPC request to a running Unix-socket user daemon."""
    if not hasattr(socket, "AF_UNIX"):  # pragma: no cover - Windows
        raise UsageError("Unix domain socket IPC is POSIX-only")
    req = {
        "protocol_version": IPC_PROTOCOL_VERSION,
        "token": token,
        "method": method,
        "params": dict(params or {}),
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(timeout)
        cli.connect(str(socket_path))
        cli.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = cli.recv(4096)
            if not chunk:
                break
            buf += chunk
    return cast(dict[str, Any], json.loads(buf.decode("utf-8")))


def read_daemon_state(profile: str = DEFAULT_PROFILE) -> dict[str, Any] | None:
    """Read the persisted user-daemon state file if present."""
    p = daemon_state_path(profile)
    if not p.is_file():
        return None
    try:
        return cast(dict[str, Any], json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return None


def generate_autostart_descriptor(
    profile: str = DEFAULT_PROFILE,
    *,
    platform_name: str | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Generate the OS-native user autostart file content (explicit opt-in only)."""
    plat = (platform_name or sys.platform).lower()
    exe = executable or "o2cloud"
    if plat.startswith("darwin"):
        label = f"es.o2cloud.daemon.{profile}"
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            f"  <key>Label</key><string>{label}</string>\n"
            "  <key>ProgramArguments</key>\n  <array>\n"
            f"    <string>{exe}</string><string>daemon</string><string>start</string>"
            f"<string>--profile</string><string>{profile}</string>\n"
            "  </array>\n"
            "  <key>RunAtLoad</key><true/>\n"
            "  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n"
            "</dict>\n</plist>\n"
        )
        return {
            "platform": "macos",
            "filename": f"{label}.plist",
            "default_dir": str(Path.home() / "Library" / "LaunchAgents"),
            "content": content,
        }
    if plat.startswith("win"):
        content = (
            f'Set WshShell = CreateObject("WScript.Shell")\n'
            f'WshShell.Run """{exe}"" daemon start --profile {profile}", 0, False\n'
        )
        return {
            "platform": "windows",
            "filename": f"o2cloud-daemon-{profile}.vbs",
            "default_dir": str(
                Path(os.environ.get("APPDATA", str(Path.home())))
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / "Startup"
            ),
            "content": content,
        }
    content = (
        "[Unit]\n"
        f"Description=o2cloud user sync daemon (profile: {profile})\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        f"ExecStart={exe} daemon start --profile {profile}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    return {
        "platform": "linux",
        "filename": f"o2cloud-daemon-{profile}.service",
        "default_dir": str(Path.home() / ".config" / "systemd" / "user"),
        "content": content,
    }


def set_autostart_enabled(
    profile: str = DEFAULT_PROFILE,
    *,
    enabled: bool,
    platform_name: str | None = None,
    target_dir: Path | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Install or remove the user-level autostart descriptor cleanly."""
    desc = generate_autostart_descriptor(
        profile, platform_name=platform_name, executable=executable
    )
    base_dir = target_dir if target_dir is not None else Path(str(desc["default_dir"]))
    target = base_dir / str(desc["filename"])
    if enabled:
        base_dir.mkdir(parents=True, exist_ok=True)
        target.write_text(str(desc["content"]), encoding="utf-8")
        with contextlib.suppress(OSError):
            target.chmod(0o600)
        return {"enabled": True, "platform": desc["platform"], "path": str(target)}
    removed = False
    if target.exists():
        target.unlink()
        removed = True
    return {"enabled": False, "platform": desc["platform"], "path": str(target), "removed": removed}


__all__ = [
    "DaemonSingleInstanceLock",
    "IPC_PROTOCOL_VERSION",
    "SyncPairConfig",
    "UserDaemon",
    "daemon_lock_path",
    "daemon_socket_path",
    "daemon_state_path",
    "generate_autostart_descriptor",
    "read_daemon_state",
    "send_daemon_ipc",
    "set_autostart_enabled",
]
