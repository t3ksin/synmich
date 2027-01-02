"""Background job manager for Synology migrations, Google Takeout, and backups."""

from __future__ import annotations

import copy
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from synmich.core.backup import run_backup
from synmich.core.checkpoint import Checkpoint
from synmich.core.immich import ImmichClient
from synmich.core.migrator import (
    MigrationControl,
    MigrationStats,
    Migrator,
    UserSession,
)
from synmich.core.synology import SynologyClient
from synmich.logging_setup import redact_secrets
from synmich.sources.folder import FolderMigrator
from synmich.sources.takeout import TakeoutMigrator
from synmich.web.otp_bridge import OTPBridge

log = logging.getLogger("synmich")


def _normalize_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if u and "://" not in u:
        u = "http://" + u
    return u


def _close_sessions(sessions: Sequence[UserSession]) -> None:
    for s in sessions:
        try:
            s.syno.logout()
        except Exception:  # noqa: BLE001
            pass
        if getattr(s, "immich", None) is not None:
            try:
                s.immich.close()
            except Exception:  # noqa: BLE001
                pass


@dataclass
class JobRecord:
    job_id: str
    kind: str  # "synology_migrate" | "takeout_migrate" | "folder_migrate" | "synology_backup"
    stats: MigrationStats = field(default_factory=MigrationStats)
    control: MigrationControl = field(default_factory=MigrationControl)
    status: str = "running"  # "running" | "paused" | "completed" | "stopped" | "failed"
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None


def build_sessions_for_web(
    cfg: Dict[str, Any],
    otp_bridge: OTPBridge,
    *,
    with_immich: bool = True,
    accounts_key: str = "users",
    otp_provider: Optional[Callable[[str], str]] = None,
) -> List[UserSession]:
    """Authenticate configured accounts for Synology and (optionally) Immich."""
    syno_url = _normalize_url(cfg.get("synology", {}).get("url") or "")
    verify_ssl = bool(cfg.get("synology", {}).get("verify_ssl", False))
    immich_url = _normalize_url(cfg.get("immich", {}).get("url") or "")
    exec_cfg = cfg.get("execution", {}) or {}
    max_retries = int(exec_cfg.get("max_retries", 5))
    backoff = int(exec_cfg.get("retry_backoff_seconds", 3))

    accounts = cfg.get(accounts_key) or []
    if not accounts:
        raise ValueError(f"No accounts configured under '{accounts_key}'")
    if not syno_url:
        raise ValueError("Synology URL is not configured")
    if with_immich and not immich_url:
        raise ValueError("Immich URL is not configured")

    provider = otp_provider if otp_provider is not None else otp_bridge.request_otp
    sessions: List[UserSession] = []
    try:
        for idx, u in enumerate(accounts):
            name = u.get("name") or u.get("syno_username") or f"user{idx + 1}"
            syno = SynologyClient(
                syno_url,
                verify_ssl=verify_ssl,
                max_retries=max_retries,
                retry_backoff_s=backoff,
            )
            ok = syno.login(
                u.get("syno_username", ""),
                u.get("syno_password", ""),
                otp_provider=provider,
            )
            if not ok:
                syno.logout()
                detail = syno.last_login_error or "invalid credentials or OTP"
                raise RuntimeError(f"Synology login failed for '{name}': {redact_secrets(detail)}")
            syno_uid = syno.me()
            if syno_uid is None:
                syno_uid = idx + 1

            immich_client = None
            immich_uid = ""
            if with_immich:
                api_key = (u.get("immich_api_key") or "").strip()
                if not api_key:
                    syno.logout()
                    raise ValueError(f"Missing Immich API key for '{name}'")
                immich_client = ImmichClient(
                    immich_url,
                    api_key,
                    max_retries=max_retries,
                    retry_backoff_s=backoff,
                )
                try:
                    me = immich_client.me()
                    immich_uid = me.get("id", "")
                except Exception:
                    immich_client.close()
                    syno.logout()
                    raise

            sessions.append(
                UserSession(
                    name=name,
                    syno=syno,
                    immich=immich_client,  # type: ignore[arg-type]
                    syno_user_id=syno_uid,
                    immich_user_id=immich_uid,
                )
            )
    except Exception:
        _close_sessions(sessions)
        raise
    return sessions


class JobManager:
    """Runs one migration/backup job at a time and exposes live state for SSE."""

    def __init__(self, otp_bridge: OTPBridge):
        self.otp_bridge = otp_bridge
        self._lock = threading.Lock()
        self._current: Optional[JobRecord] = None
        self._thread: Optional[threading.Thread] = None

    def is_running(self) -> bool:
        with self._lock:
            return self._current is not None and self._current.status in ("running", "paused")

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            job = self._current
        pending_otps = self.otp_bridge.pending()
        if job is None:
            return {
                "active": False,
                "status": "idle",
                "pending_otps": pending_otps,
            }
        s = job.stats
        status = job.status
        if status == "running" and job.control.is_paused():
            status = "paused"
        logs_fn = getattr(s, "snapshot_logs", None)
        logs = logs_fn(80) if callable(logs_fn) else list(s.last_messages[-80:])
        return {
            "active": status in ("running", "paused"),
            "job_id": job.job_id,
            "kind": job.kind,
            "status": status,
            "error": job.error,
            "paused": job.control.is_paused(),
            "current_step": s.current_step,
            "current_album": s.current_album,
            "uploaded": s.uploaded,
            "linked": s.linked,
            "duplicate": s.duplicate,
            "failed": s.failed,
            "skipped": s.skipped,
            "albums_done": s.albums_done,
            "albums_total": s.albums_total,
            "items_done": s.items_done,
            "items_total": s.items_total,
            "elapsed_seconds": round(s.elapsed_seconds(), 1),
            "eta_seconds": round(s.eta_seconds(), 1),
            "rate_per_minute": round(s.rate_per_minute(), 1),
            "total_messages_logged": s.total_messages_logged,
            "logs": logs,
            "pending_otps": pending_otps,
        }

    def pause(self) -> bool:
        with self._lock:
            if not self._current or self._current.status not in ("running", "paused"):
                return False
            self._current.control.pause()
            self._current.status = "paused"
            return True

    def resume(self) -> bool:
        with self._lock:
            if not self._current or self._current.status not in ("running", "paused"):
                return False
            self._current.control.resume()
            self._current.status = "running"
            return True

    def stop(self) -> bool:
        stopped = False
        with self._lock:
            if self._current and self._current.status in ("running", "paused"):
                self._current.control.stop()
                stopped = True
        # Always unblock any Synology login waiting on 2FA OTP.
        self.otp_bridge.cancel_all()
        return stopped

    def _register_and_start(self, kind: str, target) -> JobRecord:
        with self._lock:
            if self._current is not None and self._current.status in ("running", "paused"):
                raise RuntimeError("A job is already running")
            job = JobRecord(job_id=uuid.uuid4().hex[:10], kind=kind)
            job.stats.start_time = time.time()
            self._current = job
            t = threading.Thread(target=target, args=(job,), daemon=True)
            self._thread = t
            t.start()
            return job

    def start_synology_migrate(
        self,
        cfg: Dict[str, Any],
        *,
        retry_failed_only: bool = False,
        dry_run: bool = False,
        sync_mode: bool = False,
        unattended: bool = False,
    ) -> JobRecord:
        cfg_copy = copy.deepcopy(cfg)

        def _worker(job: JobRecord) -> None:
            cp: Optional[Checkpoint] = None
            sessions: List[UserSession] = []
            try:
                job.stats.current_step = "connecting"
                job.stats.log_message(
                    "Connecting to Synology and Immich"
                    + (" (incremental sync)..." if sync_mode else "...")
                )
                otp_prov = (lambda _u: "") if unattended else self.otp_bridge.request_otp
                sessions = build_sessions_for_web(
                    cfg_copy,
                    self.otp_bridge,
                    with_immich=True,
                    otp_provider=otp_prov,
                )
                if not job.control.check():
                    job.status = "stopped"
                    return
                cp = Checkpoint(config=cfg_copy)
                migrator = Migrator(
                    config=cfg_copy,
                    sessions=sessions,
                    checkpoint=cp,
                    stats=job.stats,
                    control=job.control,
                    dry_run=dry_run,
                    retry_failed_only=retry_failed_only,
                    sync_mode=sync_mode,
                )
                migrator.run()
                job.status = "completed" if job.control.check() else "stopped"
            except Exception as e:  # noqa: BLE001
                log.exception("Synology migration failed in Web UI")
                msg = redact_secrets(str(e))
                job.error = msg
                job.stats.log_message(f"Migration error: {msg}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()
                _close_sessions(sessions)
                if cp is not None:
                    cp.close()

        return self._register_and_start("synology_migrate", _worker)

    @staticmethod
    def _resolve_share_targets(
        cfg: Dict[str, Any], immich_url: str, owner_name: str, share_with_users: Sequence[str]
    ) -> List[tuple]:
        out = []
        wanted = {u for u in share_with_users if u and u != owner_name}
        if not wanted:
            return out
        for u in cfg.get("users", []) or []:
            uname = u.get("name") or u.get("syno_username") or ""
            if uname not in wanted or not u.get("immich_api_key"):
                continue
            c = ImmichClient(immich_url, u["immich_api_key"], max_retries=2)
            try:
                me = c.me()
                if me.get("id"):
                    out.append((uname, me["id"]))
            except Exception:  # noqa: BLE001
                pass
            finally:
                c.close()
        return out

    def start_takeout_migrate(
        self,
        cfg: Dict[str, Any],
        paths: Sequence[str],
        user_name: str,
        *,
        workers: int = 4,
        edited_mode: str = "both",
        include_trash: bool = False,
        dry_run: bool = False,
        retry_failed_only: bool = False,
        share_with_users: Optional[Sequence[str]] = None,
    ) -> JobRecord:
        cfg_copy = copy.deepcopy(cfg)
        path_objs = [Path(p).expanduser() for p in paths if p]

        def _worker(job: JobRecord) -> None:
            cp: Optional[Checkpoint] = None
            immich: Optional[ImmichClient] = None
            try:
                immich_url = _normalize_url(cfg_copy.get("immich", {}).get("url") or "")
                if not immich_url:
                    raise ValueError("Immich URL is not configured")
                user_entry = next(
                    (
                        u for u in cfg_copy.get("users", [])
                        if (u.get("name") or u.get("syno_username")) == user_name
                    ),
                    None,
                )
                if not user_entry or not user_entry.get("immich_api_key"):
                    raise ValueError(f"User '{user_name}' not found or missing Immich API key")
                exec_cfg = cfg_copy.get("execution", {}) or {}
                immich = ImmichClient(
                    immich_url,
                    user_entry["immich_api_key"],
                    max_retries=int(exec_cfg.get("max_retries", 5)),
                    retry_backoff_s=int(exec_cfg.get("retry_backoff_seconds", 3)),
                )
                immich.me()
                share_targets = self._resolve_share_targets(
                    cfg_copy, immich_url, user_name, share_with_users or []
                )
                share_role = (cfg_copy.get("migration") or {}).get("share_role", "editor")
                cp = Checkpoint(config=cfg_copy)
                mig = TakeoutMigrator(
                    paths=path_objs,
                    user_name=user_name,
                    immich=immich,
                    checkpoint=cp,
                    stats=job.stats,
                    control=job.control,
                    workers=workers,
                    edited_mode=edited_mode,
                    include_trash=include_trash,
                    dry_run=dry_run,
                    retry_failed_only=retry_failed_only,
                    share_with=share_targets,
                    share_role=share_role,
                )
                mig.run()
                job.status = "completed" if job.control.check() else "stopped"
            except Exception as e:  # noqa: BLE001
                log.exception("Takeout migration failed in Web UI")
                msg = redact_secrets(str(e))
                job.error = msg
                job.stats.log_message(f"Takeout error: {msg}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()
                if immich is not None:
                    immich.close()
                if cp is not None:
                    cp.close()

        return self._register_and_start("takeout_migrate", _worker)

    def start_folder_migrate(
        self,
        cfg: Dict[str, Any],
        paths: Sequence[str],
        user_name: str,
        *,
        workers: int = 4,
        albums_from_subfolders: bool = True,
        dry_run: bool = False,
        retry_failed_only: bool = False,
        share_with_users: Optional[Sequence[str]] = None,
    ) -> JobRecord:
        cfg_copy = copy.deepcopy(cfg)
        path_objs = [Path(p).expanduser() for p in paths if p]

        def _worker(job: JobRecord) -> None:
            cp: Optional[Checkpoint] = None
            immich: Optional[ImmichClient] = None
            try:
                immich_url = _normalize_url(cfg_copy.get("immich", {}).get("url") or "")
                if not immich_url:
                    raise ValueError("Immich URL is not configured")
                user_entry = next(
                    (
                        u for u in cfg_copy.get("users", [])
                        if (u.get("name") or u.get("syno_username")) == user_name
                    ),
                    None,
                )
                if not user_entry or not user_entry.get("immich_api_key"):
                    raise ValueError(f"User '{user_name}' not found or missing Immich API key")
                exec_cfg = cfg_copy.get("execution", {}) or {}
                immich = ImmichClient(
                    immich_url,
                    user_entry["immich_api_key"],
                    max_retries=int(exec_cfg.get("max_retries", 5)),
                    retry_backoff_s=int(exec_cfg.get("retry_backoff_seconds", 3)),
                )
                immich.me()
                share_targets = self._resolve_share_targets(
                    cfg_copy, immich_url, user_name, share_with_users or []
                )
                share_role = (cfg_copy.get("migration") or {}).get("share_role", "editor")
                cp = Checkpoint(config=cfg_copy)
                mig = FolderMigrator(
                    paths=path_objs,
                    user_name=user_name,
                    immich=immich,
                    checkpoint=cp,
                    stats=job.stats,
                    control=job.control,
                    workers=workers,
                    albums_from_subfolders=albums_from_subfolders,
                    dry_run=dry_run,
                    retry_failed_only=retry_failed_only,
                    share_with=share_targets,
                    share_role=share_role,
                )
                mig.run()
                job.status = "completed" if job.control.check() else "stopped"
            except Exception as e:  # noqa: BLE001
                log.exception("Folder migration failed in Web UI")
                msg = redact_secrets(str(e))
                job.error = msg
                job.stats.log_message(f"Folder import error: {msg}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()
                if immich is not None:
                    immich.close()
                if cp is not None:
                    cp.close()

        return self._register_and_start("folder_migrate", _worker)

    def start_synology_backup(
        self,
        cfg: Dict[str, Any],
        dest: str,
        *,
        selected: Optional[List[str]] = None,
        all_mode: bool = True,
        owner_only: bool = False,
        include_timeline: bool = True,
    ) -> JobRecord:
        cfg_copy = copy.deepcopy(cfg)

        def _worker(job: JobRecord) -> None:
            sessions: List[UserSession] = []
            try:
                job.stats.current_step = "connecting"
                job.stats.log_message("Connecting to Synology for local backup...")
                accounts_key = (
                    "backup_accounts"
                    if cfg_copy.get("backup_accounts")
                    else "users"
                )
                sessions = build_sessions_for_web(
                    cfg_copy, self.otp_bridge, with_immich=False, accounts_key=accounts_key
                )
                if not job.control.check():
                    job.status = "stopped"
                    return
                run_backup(
                    sessions=sessions,
                    selected=set(selected or []),
                    all_mode=all_mode,
                    owner_only=owner_only,
                    dest=dest,
                    stats=job.stats,
                    control=job.control,
                    include_timeline=include_timeline,
                )
                if job.stats.current_step == "error":
                    job.status = "failed"
                elif job.stats.current_step == "stopped":
                    job.status = "stopped"
                else:
                    job.status = "completed"
            except Exception as e:  # noqa: BLE001
                log.exception("Local backup failed in Web UI")
                msg = redact_secrets(str(e))
                job.error = msg
                job.stats.log_message(f"Backup error: {msg}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()
                _close_sessions(sessions)

        return self._register_and_start("synology_backup", _worker)


class SyncScheduler:
    """Lightweight periodic incremental-sync scheduler for Docker & Web UI."""

    def __init__(self, jobs: JobManager, config_loader):
        self.jobs = jobs
        self.config_loader = config_loader
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.enabled: bool = False
        self.interval_hours: float = 24.0
        self.last_run_at: Optional[float] = None
        self.next_run_at: Optional[float] = None
        self.last_error: str = ""
        self._last_job: Optional[JobRecord] = None
        self._last_job_checked: bool = False
        self._thread: Optional[threading.Thread] = None

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="SynmichSyncScheduler"
            )
            self._thread.start()

    def configure(self, enabled: bool, interval_hours: float) -> Dict[str, Any]:
        hours = max(0.5, min(720.0, float(interval_hours or 24.0)))
        with self._lock:
            self.enabled = bool(enabled)
            self.interval_hours = hours
            self.next_run_at = (time.time() + hours * 3600.0) if self.enabled else None
            if self.enabled:
                self._ensure_thread()
            return self.status()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "interval_hours": self.interval_hours,
                "last_run_at": self.last_run_at,
                "next_run_at": self.next_run_at,
                "last_error": self.last_error,
            }

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_event.wait(timeout=30.0):
            now = time.time()
            with self._lock:
                # If the last scheduled job failed, retry in 15 min instead of waiting 24h.
                if (
                    self._last_job is not None
                    and not self._last_job_checked
                    and self._last_job.status in ("completed", "failed", "stopped")
                ):
                    self._last_job_checked = True
                    if self._last_job.status == "failed":
                        self.last_error = self._last_job.error or "Scheduled sync failed"
                        if self.enabled and self.next_run_at is not None:
                            self.next_run_at = min(self.next_run_at, now + 900.0)
                    else:
                        self.last_error = ""
                due = self.enabled and self.next_run_at is not None and now >= self.next_run_at
                interval = self.interval_hours
            if not due:
                continue
            if self.jobs.is_running():
                with self._lock:
                    self.next_run_at = now + 300.0
                continue
            try:
                cfg = self.config_loader()
                job = self.jobs.start_synology_migrate(
                    cfg, sync_mode=True, unattended=True
                )
                with self._lock:
                    self._last_job = job
                    self._last_job_checked = False
                    self.last_run_at = now
                    self.next_run_at = now + interval * 3600.0
            except Exception as e:  # noqa: BLE001
                log.warning("Scheduled sync skipped: %s", redact_secrets(str(e)))
                with self._lock:
                    self.last_error = redact_secrets(str(e))
                    self.next_run_at = now + 600.0
