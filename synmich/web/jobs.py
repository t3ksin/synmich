"""Background job manager for Synology migrations, Google Takeout, and backups."""

from __future__ import annotations

import copy
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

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
from synmich.sources.takeout import TakeoutMigrator
from synmich.web.otp_bridge import OTPBridge

log = logging.getLogger("synmich")


@dataclass
class JobRecord:
    job_id: str
    kind: str  # "synology_migrate" | "takeout_migrate" | "synology_backup"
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
) -> List[UserSession]:
    """Authenticate configured accounts for Synology and (optionally) Immich."""
    syno_url = (cfg.get("synology", {}).get("url") or "").strip()
    verify_ssl = bool(cfg.get("synology", {}).get("verify_ssl", False))
    immich_url = (cfg.get("immich", {}).get("url") or "").strip()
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

    sessions: List[UserSession] = []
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
            otp_provider=otp_bridge.request_otp,
        )
        if not ok:
            detail = syno.last_login_error or "invalid credentials or OTP"
            raise RuntimeError(f"Synology login failed for '{name}': {detail}")
        syno_uid = syno.me()
        if syno_uid is None:
            syno_uid = idx + 1

        immich_client = None
        immich_uid = ""
        if with_immich:
            api_key = (u.get("immich_api_key") or "").strip()
            if not api_key:
                raise ValueError(f"Missing Immich API key for '{name}'")
            immich_client = ImmichClient(
                immich_url,
                api_key,
                max_retries=max_retries,
                retry_backoff_s=backoff,
            )
            me = immich_client.me()
            immich_uid = me.get("id", "")

        sessions.append(
            UserSession(
                name=name,
                syno=syno,
                immich=immich_client,  # type: ignore[arg-type]
                syno_user_id=syno_uid,
                immich_user_id=immich_uid,
            )
        )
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
            "logs": list(s.last_messages[-80:]),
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
        with self._lock:
            if not self._current or self._current.status not in ("running", "paused"):
                return False
            self._current.control.stop()
            return True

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
    ) -> JobRecord:
        cfg_copy = copy.deepcopy(cfg)

        def _worker(job: JobRecord) -> None:
            cp: Optional[Checkpoint] = None
            try:
                job.stats.current_step = "connecting"
                job.stats.log_message("Connecting to Synology and Immich...")
                sessions = build_sessions_for_web(cfg_copy, self.otp_bridge, with_immich=True)
                cp = Checkpoint(config=cfg_copy)
                migrator = Migrator(
                    config=cfg_copy,
                    sessions=sessions,
                    checkpoint=cp,
                    stats=job.stats,
                    control=job.control,
                    dry_run=dry_run,
                    retry_failed_only=retry_failed_only,
                )
                migrator.run()
                job.status = "completed" if job.control.check() else "stopped"
            except Exception as e:  # noqa: BLE001
                log.exception("Synology migration failed in Web UI")
                job.error = str(e)
                job.stats.log_message(f"Migration error: {e}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()
                if cp is not None:
                    cp.close()

        return self._register_and_start("synology_migrate", _worker)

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
    ) -> JobRecord:
        cfg_copy = copy.deepcopy(cfg)
        path_objs = [Path(p).expanduser() for p in paths if p]

        def _worker(job: JobRecord) -> None:
            cp: Optional[Checkpoint] = None
            try:
                immich_url = (cfg_copy.get("immich", {}).get("url") or "").strip()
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
                )
                mig.run()
                job.status = "completed" if job.control.check() else "stopped"
            except Exception as e:  # noqa: BLE001
                log.exception("Takeout migration failed in Web UI")
                job.error = str(e)
                job.stats.log_message(f"Takeout error: {e}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()
                if cp is not None:
                    cp.close()

        return self._register_and_start("takeout_migrate", _worker)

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
                job.error = str(e)
                job.stats.log_message(f"Backup error: {e}")
                job.status = "failed"
            finally:
                job.finished_at = time.time()

        return self._register_and_start("synology_backup", _worker)
