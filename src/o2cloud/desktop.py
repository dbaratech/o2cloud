"""Desktop window, menu-bar/tray state model, and OS folder/notification integration (P2-03).

The pure :class:`DesktopController` synchronizes state between the compact
menu-bar/tray menu (:class:`TrayMenuModel`) and the main desktop window so all
critical user journeys (connect, configure sync pair, preview, run backup,
pause/resume, resolve conflict, recover from 401 session expiry, restore from
trash, open local folder, toggle autostart) are 100% deterministic and testable
without requiring a live X11/Aqua/Win32 display server.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .auth.oidc import extract_cookie_header, extract_validation_key
from .config import DEFAULT_PROFILE, AppConfig, load_config
from .daemon import SyncPairConfig, UserDaemon, set_autostart_enabled
from .errors import AuthError, O2CloudError, UsageError
from .fs_mapping import classify_local_entry
from .jobs import ConflictChoice, JobStore
from .logging import redact
from .secrets import SecretStore, build_secret_store, normalize_profile
from .service import O2CloudService
from .session import SessionMetadata, load_session, save_session, verify_session_scope


@dataclass(frozen=True)
class DesktopNotification:
    """User-facing desktop notification linked to an actionable recovery step."""

    severity: str  # "info" | "warning" | "error"
    title: str
    body: str
    action_id: str | None = None
    job_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "title": self.title,
            "body": self.body,
            "action_id": self.action_id,
            "job_id": self.job_id,
        }


@dataclass(frozen=True)
class TrayMenuModel:
    """Synchronized menu-bar (macOS) / system-tray (Windows/Linux) presentation model."""

    status_icon: str
    status_text: str
    account_label: str
    last_sync_text: str
    pending_count: int
    conflict_count: int
    needs_session: bool
    paused: bool
    primary_action_id: str
    primary_action_label: str
    quick_actions: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_icon": self.status_icon,
            "status_text": self.status_text,
            "account_label": self.account_label,
            "last_sync_text": self.last_sync_text,
            "pending_count": self.pending_count,
            "conflict_count": self.conflict_count,
            "needs_session": self.needs_session,
            "paused": self.paused,
            "primary_action_id": self.primary_action_id,
            "primary_action_label": self.primary_action_label,
            "quick_actions": list(self.quick_actions),
        }


def open_folder_command(path: Path, *, platform_name: str | None = None) -> list[str]:
    """Return the native OS command to reveal real directory *path* in the file manager."""
    if classify_local_entry(path) != "dir":
        raise UsageError(
            f"refusing to open non-directory path: {path}",
            detail={"path": str(path)},
        )
    plat = (platform_name or sys.platform).lower()
    target = str(path.resolve())
    if plat.startswith("darwin"):
        return ["open", "--", target]
    if plat.startswith("win"):
        return ["explorer", target]
    return ["xdg-open", "--", target]


class DesktopController:
    """Shared domain controller backing both the desktop main window and menu-bar/tray."""

    def __init__(
        self,
        *,
        profile: str = DEFAULT_PROFILE,
        service_factory: Callable[[], O2CloudService] | None = None,
        config: AppConfig | None = None,
        secrets_store: SecretStore | None = None,
        folder_launcher: Callable[[list[str]], int] | None = None,
    ) -> None:
        self.profile = normalize_profile(profile)
        self.config = config if config is not None else load_config(self.profile)
        self._custom_secrets = secrets_store is not None
        self.secrets_store = (
            secrets_store
            if secrets_store is not None
            else build_secret_store(self.profile, self.config)
        )
        self._service_factory = service_factory
        self._folder_launcher = folder_launcher
        self.daemon = UserDaemon(
            profile=self.profile,
            service_factory=service_factory,
            config=self.config,
        )
        self.account_label = f"profile:{self.profile} (disconnected)"
        self.notifications: list[DesktopNotification] = []

    def _make_service(self) -> O2CloudService:
        if self._service_factory is not None:
            return self._service_factory()
        if not self.secrets_store.is_env_injected:
            verify_session_scope(load_session(self.profile), expected_base_url=self.config.base_url)
        return O2CloudService(self.config, self.secrets_store)

    def refresh_account_status(self) -> dict[str, Any]:
        """Check current session status without losing local pairs or jobs."""
        svc = self._make_service()
        try:
            acct = svc.whoami()
            name = acct.username or acct.email or str(acct.account_id or "") or self.profile
            self.account_label = f"{name} ({self.profile})"
            if self.daemon.last_status == "needs_session":
                self.daemon.last_status = "idle"
                self.daemon.last_error = None
            return {
                "connected": True,
                "account": acct.to_public_dict(),
                "account_label": self.account_label,
            }
        except AuthError as exc:
            safe_msg = redact(exc.message)
            self.daemon.last_status = "needs_session"
            self.daemon.last_error = safe_msg
            self.account_label = f"profile:{self.profile} (session expired)"
            return {"connected": False, "state": "needs_session", "error": safe_msg}
        finally:
            svc.close()

    def connect_account(
        self,
        *,
        mode: str = "token",
        secret_value: str,
        verify: bool = True,
    ) -> dict[str, Any]:
        """Validate-before-persist account connection for first-run wizard or re-auth."""
        val = secret_value.strip()
        if not val:
            raise UsageError("session token or cookie header cannot be empty")
        if mode == "cookie":
            token = extract_validation_key(val)
            cookie_header = extract_cookie_header(val)
        elif mode == "token":
            token = extract_validation_key(val)
            cookie_header = f"validationKey={token}"
        else:
            raise UsageError("mode must be 'token' or 'cookie'")

        acct_id: str | None = None
        if verify:

            class _MemStore(SecretStore):
                def __init__(self, tok: str, ck: str) -> None:
                    self._data = {"token": tok, "cookie": ck}

                def get(self, key: str) -> str | None:
                    return self._data.get(key)

                def set(self, key: str, v: str) -> None:
                    self._data[key] = v

            probe = O2CloudService(self.config, _MemStore(token, cookie_header))
            try:
                acct = probe.whoami()
                acct_id = str(acct.account_id or acct.username or acct.email or "") or None
                self.account_label = (
                    f"{acct.username or acct.email or self.profile} ({self.profile})"
                )
            finally:
                probe.close()

        if not self._custom_secrets:
            self.secrets_store = SecretStore(
                self.profile, origin=self.config.base_url, account_id=acct_id
            )
        self.secrets_store.store_token(token, cookie=cookie_header)
        save_session(
            SessionMetadata(
                profile=self.profile,
                base_url=self.config.base_url,
                account_id=acct_id,
            )
        )
        self.daemon.last_status = "idle"
        self.daemon.last_error = None
        return {"connected": True, "profile": self.profile, "account_label": self.account_label}

    def configure_sync_pair(
        self,
        local_dir: Path,
        remote_dir: str = "/",
        *,
        direction: str = "two-way",
        delete: bool = False,
        conflict_policy: str = "none",
    ) -> SyncPairConfig:
        """Configure the local <-> remote folder pair in the first-run wizard."""
        if not local_dir.exists() or not local_dir.is_dir():
            raise UsageError(f"local folder does not exist: {local_dir}")
        pair = SyncPairConfig(
            local_root=str(local_dir.resolve()),
            remote_root=remote_dir,
            direction=direction,
            delete=delete,
            conflict_policy=conflict_policy,
        )
        self.daemon.pairs = [pair]
        return pair

    def preview_sync(self) -> dict[str, Any]:
        """Run a non-mutating dry-run preview showing account, direction, and planned actions."""
        plan = self.daemon.run_sync_cycle(dry_run=True)
        plan["account_label"] = self.account_label
        plan["profile"] = self.profile
        return plan

    def run_sync(self) -> dict[str, Any]:
        """Run the configured sync/backup pair and emit actionable notifications on issues."""
        result = self.daemon.run_sync_cycle(dry_run=False)
        if result.get("state") == "needs_session":
            self.notifications.append(
                DesktopNotification(
                    severity="error",
                    title="O2 Cloud session expired",
                    body="Reconnect your account to resume pending transfers.",
                    action_id="reconnect",
                    job_id=str(result.get("job_id") or "") or None,
                )
            )
        elif result.get("conflicts"):
            self.notifications.append(
                DesktopNotification(
                    severity="warning",
                    title="Sync conflicts need attention",
                    body=f"{len(result['conflicts'])} file conflict(s) detected.",
                    action_id="resolve_conflicts",
                    job_id=str(result.get("job_id") or "") or None,
                )
            )
        return result

    def pause(self) -> TrayMenuModel:
        self.daemon.paused = True
        self.daemon.last_status = "paused"
        return self.tray_model()

    def resume(self) -> TrayMenuModel:
        self.daemon.paused = False
        self.daemon.last_status = "idle"
        return self.tray_model()

    def resolve_conflict(
        self, job_id: str, item_key: str, choice: ConflictChoice
    ) -> dict[str, Any]:
        job = JobStore(self.profile).resolve_conflict(job_id, item_key, choice)
        if job.state != "conflict" and self.daemon.last_status == "conflict":
            self.daemon.last_status = "idle"
        return job.to_dict(include_items=True)

    def reauthenticate_and_resume(
        self,
        job_id: str,
        *,
        mode: str = "token",
        secret_value: str,
        verify: bool = True,
    ) -> dict[str, Any]:
        """Recover from session expiry directly from a notification and re-queue the job."""
        self.connect_account(mode=mode, secret_value=secret_value, verify=verify)
        job, retryable = JobStore(self.profile).prepare_retry(job_id, check_expiry=False)
        return {
            "reconnected": True,
            "job_id": job.job_id,
            "job_state": job.state,
            "retryable_count": len(retryable),
        }

    def restore_from_trash(
        self, item_ids: list[str], *, item_type: str | None = None
    ) -> list[dict[str, Any]]:
        """Restore one or more trashed files/folders directly from the desktop UI."""
        svc = self._make_service()
        try:
            items = svc.trash.restore_many(item_ids, item_type=item_type)
            return [i.to_dict() for i in items]
        finally:
            svc.close()

    def open_local_folder(self, path: Path | None = None) -> dict[str, Any]:
        """Reveal the configured local sync folder in the native OS file manager."""
        target = path
        if target is None:
            if not self.daemon.pairs:
                raise UsageError("no local sync folder configured")
            target = Path(self.daemon.pairs[0].local_root)
        cmd = open_folder_command(target)
        if self._folder_launcher is not None:
            rc = self._folder_launcher(cmd)
        else:  # pragma: no cover - GUI shell launch
            rc = subprocess.Popen(cmd).pid  # noqa: S603 - validated OS launcher + real dir + '--'
        return {"command": cmd, "target": str(target), "launched": rc >= 0}

    def toggle_autostart(self, enabled: bool, *, target_dir: Path | None = None) -> dict[str, Any]:
        return set_autostart_enabled(self.profile, enabled=enabled, target_dir=target_dir)

    def tray_model(self) -> TrayMenuModel:
        """Build the current synchronized menu-bar / system-tray status & action list."""
        st = self.daemon.status_dict()
        pending = int(st["pending_jobs"])
        conflicts = int(st["conflict_jobs"])
        needs_sess = int(st["needs_session_jobs"]) > 0 or st["last_status"] == "needs_session"
        paused = bool(st["paused"])

        if needs_sess:
            icon, text = "!", "Session expired — reconnect required"
            prim_id, prim_lbl = "reconnect", "Reconnect O2 Cloud account"
        elif conflicts > 0:
            icon, text = "⚠", f"{conflicts} conflict(s) pending resolution"
            prim_id, prim_lbl = "open_jobs", "Resolve conflicts"
        elif paused:
            icon, text = "⏸", "Sync paused"
            prim_id, prim_lbl = "resume", "Resume sync"
        elif pending > 0:
            icon, text = "↻", f"{pending} job(s) active/queued"
            prim_id, prim_lbl = "open_jobs", "View active jobs"
        else:
            icon, text = "✓", "Up to date"
            prim_id, prim_lbl = "sync_now", "Sync now"

        quick = [
            {
                "id": "resume" if paused else "pause",
                "label": "Resume sync" if paused else "Pause sync",
            },
            {"id": "reconnect", "label": "Reconnect account"},
            {"id": "open_local", "label": "Open local folder"},
            {"id": "open_web", "label": "Open local web console"},
            {"id": "open_jobs", "label": "Jobs & conflicts"},
            {"id": "preferences", "label": "Preferences & autostart"},
            {"id": "quit", "label": "Quit o2cloud"},
        ]
        return TrayMenuModel(
            status_icon=icon,
            status_text=text,
            account_label=self.account_label,
            last_sync_text=str(st["last_sync_at"] or "Never"),
            pending_count=pending,
            conflict_count=conflicts,
            needs_session=needs_sess,
            paused=paused,
            primary_action_id=prim_id,
            primary_action_label=prim_lbl,
            quick_actions=quick,
        )


def launch_desktop_window(controller: DesktopController) -> None:  # pragma: no cover - native GUI
    """Launch an accessible native tkinter desktop window backed by *controller*."""
    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception as exc:
        raise O2CloudError(
            f"desktop GUI toolkit (tkinter) is unavailable in this Python environment: {exc}. "
            "Use 'o2cloud serve web --open' for the browser console or 'o2cloud tui' in terminal."
        ) from exc

    root = tk.Tk()
    root.title(f"o2cloud Desktop — {controller.profile}")
    root.minsize(520, 380)

    model = controller.tray_model()
    status_var = tk.StringVar(value=f"[{model.status_icon}] {model.status_text}")
    acct_var = tk.StringVar(value=f"Account: {model.account_label}")

    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)

    ttk.Label(frame, text="o2cloud Desktop", font=("TkDefaultFont", 16, "bold")).pack(anchor="w")
    ttk.Label(frame, textvariable=acct_var).pack(anchor="w", pady=(4, 2))
    ttk.Label(frame, textvariable=status_var).pack(anchor="w", pady=(0, 12))

    def _refresh() -> None:
        m = controller.tray_model()
        status_var.set(f"[{m.status_icon}] {m.status_text} (pending={m.pending_count})")
        acct_var.set(f"Account: {m.account_label}")

    def _toggle_pause() -> None:
        if controller.daemon.paused:
            controller.resume()
        else:
            controller.pause()
        _refresh()

    btns = ttk.Frame(frame)
    btns.pack(fill="x", pady=8)
    ttk.Button(btns, text="Pause / Resume", command=_toggle_pause).pack(side="left", padx=(0, 8))
    ttk.Button(btns, text="Refresh Status", command=_refresh).pack(side="left", padx=(0, 8))
    ttk.Button(btns, text="Quit", command=root.destroy).pack(side="right")

    root.mainloop()


__all__ = [
    "DesktopController",
    "DesktopNotification",
    "TrayMenuModel",
    "launch_desktop_window",
    "open_folder_command",
]
