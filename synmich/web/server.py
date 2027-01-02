"""FastAPI backend for Synmich v3.0.0 Web UI (Docker & local desktop)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import signal
import string
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from synmich import __version__
from synmich.config import (
    DEFAULT_CONFIG,
    get_config_dir,
    load_config,
    save_config,
    validate_config,
)
from synmich.core.audit import run_audit
from synmich.core.checkpoint import Checkpoint
from synmich.core.device_tokens import _tokens_path
from synmich.core.immich import ImmichClient
from synmich.core.migrator import album_key
from synmich.core.synology import SynologyClient
from synmich.logging_setup import setup_logging
from synmich.sources.folder import scan_folder
from synmich.sources.takeout_matcher import scan_takeout
from synmich.web.jobs import JobManager, SyncScheduler, build_sessions_for_web
from synmich.web.otp_bridge import OTPBridge

log = logging.getLogger("synmich")

_SYSTEM_DSM_USERS = {"admin", "guest", "anonymous", "root"}


def _resource_root() -> Path:
    """Resolve package root both from source and from a PyInstaller bundle."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "synmich"
    return Path(__file__).resolve().parent.parent


def _normalize_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if u and "://" not in u:
        u = "http://" + u
    return u


def _load_or_default_config() -> Dict[str, Any]:
    cfg = load_config()
    if not cfg:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.setdefault("backup_accounts", [])
    return cfg


def _redact_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Return config safe for browser rendering (secrets masked, presence flagged)."""
    out = copy.deepcopy(cfg)
    for key in ("users", "backup_accounts"):
        masked = []
        for u in out.get(key, []) or []:
            item = dict(u)
            item["has_syno_password"] = bool(item.get("syno_password"))
            item["has_immich_api_key"] = bool(item.get("immich_api_key"))
            item["syno_password"] = ""
            item["immich_api_key"] = ""
            masked.append(item)
        out[key] = masked
    return out


def _merge_secrets(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Preserve existing passwords/API keys when the client submits blank fields."""
    merged = copy.deepcopy(incoming)
    for key in ("users", "backup_accounts"):
        old_by_name = {
            (u.get("name") or u.get("syno_username") or ""): u
            for u in (existing.get(key) or [])
        }
        updated_list = []
        for u in merged.get(key, []) or []:
            item = dict(u)
            item.pop("has_syno_password", None)
            item.pop("has_immich_api_key", None)
            lookup = item.get("name") or item.get("syno_username") or ""
            prev = old_by_name.get(lookup, {})
            if not item.get("syno_password") and prev.get("syno_password"):
                item["syno_password"] = prev["syno_password"]
            if not item.get("immich_api_key") and prev.get("immich_api_key"):
                item["immich_api_key"] = prev["immich_api_key"]
            updated_list.append(item)
        merged[key] = updated_list
    if "synology" in merged:
        merged["synology"]["url"] = _normalize_url(merged["synology"].get("url", ""))
    if "immich" in merged:
        merged["immich"]["url"] = _normalize_url(merged["immich"].get("url", ""))
    return merged


# ------------------------------------------------------------------ schemas
class LoginRequest(BaseModel):
    password: str


class OTPSubmitRequest(BaseModel):
    code: str


class UserTestRequest(BaseModel):
    mode: str = "migrate"  # "migrate" | "backup" | "manage"
    syno_url: str = ""
    verify_ssl: bool = False
    immich_url: str = ""
    name: str = ""
    syno_username: str = ""
    syno_password: str = ""
    immich_api_key: str = ""


class SynologyMigrateRequest(BaseModel):
    retry_failed_only: bool = False
    dry_run: bool = False
    sync_mode: bool = False


class TakeoutScanRequest(BaseModel):
    paths: List[str]
    edited_mode: str = "both"
    include_trash: bool = False


class TakeoutMigrateRequest(BaseModel):
    paths: List[str]
    user_name: str
    workers: int = 4
    edited_mode: str = "both"
    include_trash: bool = False
    dry_run: bool = False
    retry_failed_only: bool = False
    share_with: List[str] = []


class FolderScanRequest(BaseModel):
    paths: List[str]
    albums_from_subfolders: bool = True


class FolderMigrateRequest(BaseModel):
    paths: List[str]
    user_name: str
    workers: int = 4
    albums_from_subfolders: bool = True
    dry_run: bool = False
    retry_failed_only: bool = False
    share_with: List[str] = []


class BackupStartRequest(BaseModel):
    dest: str
    selected: List[str] = []
    all_mode: bool = True
    owner_only: bool = False
    include_timeline: bool = True


class RenameAlbumRequest(BaseModel):
    user_name: str
    new_name: str


class ResetRequest(BaseModel):
    scope: str  # "progress" | "tokens" | "config" | "everything"


class ScheduleRequest(BaseModel):
    enabled: bool = False
    interval_hours: float = 24.0


class BackupPresetRequest(BaseModel):
    name: str
    dest: str = ""
    all_mode: bool = True
    selected_albums: List[str] = []
    owner_only: bool = False
    include_timeline: bool = True


# ------------------------------------------------------------------ app factory
def create_app(
    *,
    require_auth: bool = False,
    password: Optional[str] = None,
    allow_shutdown: bool = False,
) -> FastAPI:
    setup_logging()
    app = FastAPI(title="Synmich", version=__version__)

    auth_secret = password or os.environ.get("SYNMICH_PASSWORD") or ""
    auth_enabled = bool(require_auth or auth_secret)
    if auth_enabled and not auth_secret:
        auth_secret = secrets.token_urlsafe(18)
        log.warning("Synmich Web UI auth token generated: %s", auth_secret)
        print(f"\n  Synmich Web UI access password: {auth_secret}\n", flush=True)

    signing_key = secrets.token_bytes(32)
    session_token = (
        hmac.new(signing_key, auth_secret.encode("utf-8"), hashlib.sha256).hexdigest()
        if auth_enabled
        else ""
    )

    otp_bridge = OTPBridge()
    jobs = JobManager(otp_bridge)
    scheduler = SyncScheduler(jobs, _load_or_default_config)
    initial_cfg = _load_or_default_config()
    sched_cfg = initial_cfg.get("schedule") or {}
    env_hours = os.environ.get("SYNMICH_SYNC_INTERVAL_HOURS", "").strip()
    if env_hours:
        try:
            scheduler.configure(True, float(env_hours))
        except ValueError:
            pass
    elif sched_cfg.get("enabled"):
        scheduler.configure(True, float(sched_cfg.get("interval_hours", 24)))
    app.state.otp_bridge = otp_bridge
    app.state.jobs = jobs
    app.state.scheduler = scheduler
    app.state.auth_enabled = auth_enabled
    app.state.auth_secret = auth_secret

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if not auth_enabled:
            return await call_next(request)
        path = request.url.path
        if (
            path in ("/", "/api/health", "/api/auth/login", "/api/auth/status")
            or path.startswith("/static/")
            or path.startswith("/assets/")
        ):
            return await call_next(request)
        cookie = request.cookies.get("synmich_session", "")
        header_pw = request.headers.get("x-synmich-password", "")
        if hmac.compare_digest(cookie, session_token) or (
            header_pw and hmac.compare_digest(header_pw, auth_secret)
        ):
            return await call_next(request)
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    # -------------------------------------------------------------- auth/health
    @app.get("/api/health")
    def api_health():
        return {
            "status": "ok",
            "version": __version__,
            "auth_required": auth_enabled,
            "allow_shutdown": allow_shutdown,
        }

    @app.post("/api/server/shutdown")
    def api_server_shutdown():
        if not allow_shutdown:
            raise HTTPException(
                status_code=403,
                detail="Shutdown is only available in local desktop mode.",
            )
        if jobs.is_running():
            jobs.stop()

        def _stop_soon():
            time.sleep(0.35)
            try:
                os.kill(os.getpid(), signal.SIGINT)
            except Exception:  # noqa: BLE001
                os._exit(0)

        threading.Thread(target=_stop_soon, daemon=True).start()
        return {"ok": True}

    @app.get("/api/auth/status")
    def api_auth_status(request: Request):
        if not auth_enabled:
            return {"auth_required": False, "authenticated": True}
        cookie = request.cookies.get("synmich_session", "")
        return {
            "auth_required": True,
            "authenticated": hmac.compare_digest(cookie, session_token),
        }

    @app.post("/api/auth/login")
    def api_auth_login(body: LoginRequest, response: Response):
        if not auth_enabled:
            return {"ok": True}
        if not hmac.compare_digest(body.password or "", auth_secret):
            raise HTTPException(status_code=401, detail="Invalid password")
        response.set_cookie(
            key="synmich_session",
            value=session_token,
            httponly=True,
            samesite="lax",
        )
        return {"ok": True}

    @app.post("/api/auth/otp/{challenge_id}")
    def api_submit_otp(challenge_id: str, body: OTPSubmitRequest):
        if not otp_bridge.submit_otp(challenge_id, body.code):
            raise HTTPException(status_code=404, detail="OTP challenge expired or not found")
        return {"ok": True}

    @app.delete("/api/auth/otp/{challenge_id}")
    def api_cancel_otp(challenge_id: str):
        otp_bridge.cancel_otp(challenge_id)
        return {"ok": True}

    # ------------------------------------------------------------------ config
    @app.get("/api/config")
    def api_get_config():
        cfg = _load_or_default_config()
        return {
            "config": _redact_config(cfg),
            "errors": validate_config(cfg),
        }

    @app.put("/api/config")
    def api_put_config(payload: Dict[str, Any]):
        existing = _load_or_default_config()
        merged = _merge_secrets(existing, payload)
        save_config(merged)
        return {
            "ok": True,
            "config": _redact_config(merged),
            "errors": validate_config(merged),
        }

    @app.post("/api/users/test")
    async def api_test_user(body: UserTestRequest):
        def _do():
            cfg = _load_or_default_config()
            syno_url = _normalize_url(body.syno_url or cfg.get("synology", {}).get("url", ""))
            immich_url = _normalize_url(body.immich_url or cfg.get("immich", {}).get("url", ""))
            syno_pw = body.syno_password
            immich_key = body.immich_api_key
            # Allow testing an already-saved user without re-entering secrets.
            lookup = body.name or body.syno_username
            if lookup and (not syno_pw or not immich_key):
                for group in ("users", "backup_accounts"):
                    for prev in cfg.get(group, []) or []:
                        if (prev.get("name") or prev.get("syno_username")) == lookup:
                            syno_pw = syno_pw or prev.get("syno_password", "")
                            immich_key = immich_key or prev.get("immich_api_key", "")

            result: Dict[str, Any] = {"ok": True}
            if body.mode in ("migrate", "backup"):
                if not syno_url:
                    return {"ok": False, "error": "Enter Synology URL first."}
                syno = SynologyClient(syno_url, verify_ssl=body.verify_ssl, max_retries=2)
                ok = syno.login(
                    body.syno_username,
                    syno_pw,
                    otp_provider=otp_bridge.request_otp,
                )
                if not ok:
                    return {
                        "ok": False,
                        "error": syno.last_login_error or "Synology login failed.",
                    }
                result["syno_user_id"] = syno.me()
                syno.logout()

            if body.mode in ("migrate", "manage"):
                if not immich_url:
                    return {"ok": False, "error": "Enter Immich URL first."}
                if not immich_key:
                    return {"ok": False, "error": "Enter Immich API key."}
                immich = ImmichClient(immich_url, immich_key, max_retries=2)
                try:
                    me = immich.me()
                    result["immich_email"] = me.get("email") or me.get("name") or ""
                    result["immich_user_id"] = me.get("id", "")
                except Exception as e:  # noqa: BLE001
                    return {"ok": False, "error": f"Immich check failed: {e}"}
                finally:
                    immich.close()
            return result

        return await asyncio.to_thread(_do)

    @app.get("/api/nas/users")
    async def api_nas_users():
        def _do():
            cfg = _load_or_default_config()
            key = "users" if cfg.get("users") else "backup_accounts"
            sessions = build_sessions_for_web(cfg, otp_bridge, with_immich=False, accounts_key=key)
            names: List[str] = []
            try:
                for s in sessions:
                    try:
                        raw = s.syno.list_dsm_users()
                    except Exception:  # noqa: BLE001
                        raw = []
                    for u in raw:
                        n = u.get("name", "")
                        uid = u.get("uid", 0)
                        if not n or n.lower() in _SYSTEM_DSM_USERS:
                            continue
                        if isinstance(uid, int) and uid and uid < 1026:
                            continue
                        names.append(n)
                    if names:
                        break
            finally:
                for s in sessions:
                    s.syno.logout()
            return {"users": sorted(set(names), key=str.lower)}

        try:
            return await asyncio.to_thread(_do)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/reset")
    def api_reset(body: ResetRequest):
        if jobs.is_running():
            raise HTTPException(status_code=409, detail="Stop the running job before resetting.")
        cfg = _load_or_default_config()
        scope = body.scope
        if scope in ("progress", "everything"):
            cp = Checkpoint(config=cfg)
            cp.reset()
            cp.close()
        if scope in ("tokens", "everything"):
            _tokens_path().unlink(missing_ok=True)
        if scope in ("config", "everything"):
            fresh = copy.deepcopy(DEFAULT_CONFIG)
            fresh["backup_accounts"] = []
            save_config(fresh)
        return {"ok": True, "scope": scope}

    # ---------------------------------------------------------------- synology
    @app.get("/api/synology/albums")
    async def api_synology_albums(accounts_key: str = "users"):
        def _do():
            cfg = _load_or_default_config()
            key = accounts_key if cfg.get(accounts_key) else "users"
            sessions = build_sessions_for_web(cfg, otp_bridge, with_immich=False, accounts_key=key)
            try:
                sessions_by_uid = {s.syno_user_id: s for s in sessions}
                seen = set()
                grouped: Dict[str, List[Dict[str, Any]]] = {}
                total = 0
                for s in sessions:
                    try:
                        albums = s.syno.list_albums()
                    except Exception:  # noqa: BLE001
                        continue
                    for a in albums:
                        key = album_key(s.name, a)
                        if key in seen:
                            continue
                        seen.add(key)
                        sharing = a.get("additional", {}).get("sharing_info", {}) or {}
                        oid = sharing.get("owner", {}).get("id")
                        owner_syno_id = oid if (oid is not None and oid > 0) else a.get("owner_user_id")
                        owner_sess = sessions_by_uid.get(owner_syno_id)
                        owner = (
                            (owner_sess.name if owner_sess else None)
                            or sharing.get("owner", {}).get("name")
                            or s.name
                        )
                        is_shared = bool(a.get("shared")) or bool(sharing.get("permission"))
                        shared_with = [
                            (p.get("name") or f"uid:{p.get('db_id')}")
                            for p in (sharing.get("permission") or [])
                        ]
                        grouped.setdefault(owner, []).append({
                            "key": key,
                            "name": a.get("name", ""),
                            "item_count": int(a.get("item_count", 0) or 0),
                            "shared": is_shared,
                            "shared_with": shared_with,
                        })
                        total += 1
                for owner in grouped:
                    grouped[owner].sort(key=lambda a: a["name"].lower())
                return {"groups": grouped, "total": total}
            finally:
                for s in sessions:
                    s.syno.logout()

        try:
            return await asyncio.to_thread(_do)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(e))

    # ----------------------------------------------------------------- takeout
    @app.post("/api/takeout/scan")
    async def api_takeout_scan(body: TakeoutScanRequest):
        paths = [Path(p).expanduser() for p in body.paths if p.strip()]
        if not paths:
            raise HTTPException(status_code=400, detail="Provide at least one folder or ZIP path.")
        missing = [str(p) for p in paths if not p.exists()]
        if missing:
            raise HTTPException(status_code=404, detail=f"Path not found: {', '.join(missing)}")

        def _do():
            summary = scan_takeout(
                paths,
                edited_mode=body.edited_mode,
                include_trash=body.include_trash,
            )
            return summary.to_dict()

        return await asyncio.to_thread(_do)

    # ------------------------------------------------------------------ folder
    @app.post("/api/folder/scan")
    async def api_folder_scan(body: FolderScanRequest):
        paths = [Path(p).expanduser() for p in body.paths if p.strip()]
        if not paths:
            raise HTTPException(status_code=400, detail="Provide at least one folder path.")
        missing = [str(p) for p in paths if not p.exists()]
        if missing:
            raise HTTPException(status_code=404, detail=f"Path not found: {', '.join(missing)}")

        def _do():
            return scan_folder(
                paths, albums_from_subfolders=body.albums_from_subfolders
            ).to_dict()

        return await asyncio.to_thread(_do)

    # ------------------------------------------------------------------- audit
    @app.get("/api/audit")
    async def api_audit():
        def _do():
            cfg = _load_or_default_config()
            sessions = build_sessions_for_web(cfg, otp_bridge, with_immich=True)
            cp = Checkpoint(config=cfg)
            try:
                return run_audit(sessions, checkpoint=cp)
            finally:
                cp.close()
                for s in sessions:
                    s.syno.logout()
                    s.immich.close()

        try:
            return await asyncio.to_thread(_do)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(e))

    # ------------------------------------------------------------------ immich
    @app.get("/api/immich/albums")
    async def api_immich_albums():
        def _do():
            cfg = _load_or_default_config()
            immich_url = _normalize_url(cfg.get("immich", {}).get("url", ""))
            if not immich_url:
                raise ValueError("Immich URL is not configured")
            groups: Dict[str, Any] = {}
            for u in cfg.get("users", []) or []:
                uname = u.get("name") or u.get("syno_username") or "user"
                key = (u.get("immich_api_key") or "").strip()
                if not key:
                    groups[uname] = {"email": "", "missing_key": True, "albums": []}
                    continue
                client = ImmichClient(immich_url, key, max_retries=2)
                try:
                    me = client.me()
                    seen = set()
                    albums_out = []
                    lists = [client.list_albums()]
                    try:
                        lists.append(client.list_albums(shared=True))
                    except Exception:  # noqa: BLE001
                        pass
                    for lst in lists:
                        for a in lst or []:
                            aid = a.get("id")
                            if not aid or aid in seen:
                                continue
                            seen.add(aid)
                            albums_out.append({
                                "id": aid,
                                "name": a.get("albumName", ""),
                                "asset_count": a.get("assetCount", 0),
                                "shared": bool(a.get("shared")),
                            })
                    albums_out.sort(key=lambda a: a["name"].lower())
                    groups[uname] = {
                        "email": me.get("email") or me.get("name") or "",
                        "missing_key": False,
                        "albums": albums_out,
                    }
                finally:
                    client.close()
            return {"groups": groups}

        try:
            return await asyncio.to_thread(_do)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(e))

    @app.patch("/api/immich/albums/{album_id}")
    async def api_rename_immich_album(album_id: str, body: RenameAlbumRequest):
        def _do():
            cfg = _load_or_default_config()
            immich_url = _normalize_url(cfg.get("immich", {}).get("url", ""))
            user = next(
                (
                    u for u in cfg.get("users", [])
                    if (u.get("name") or u.get("syno_username")) == body.user_name
                ),
                None,
            )
            if not user or not user.get("immich_api_key"):
                raise ValueError(f"User '{body.user_name}' missing Immich API key")
            client = ImmichClient(immich_url, user["immich_api_key"], max_retries=2)
            try:
                ok = client.rename_album(album_id, body.new_name.strip())
                return {"ok": ok, "id": album_id, "name": body.new_name.strip()}
            finally:
                client.close()

        try:
            return await asyncio.to_thread(_do)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(e))

    # ------------------------------------------------------------ state/doctor
    @app.get("/api/state/summary")
    def api_state_summary():
        cfg = _load_or_default_config()
        cp = Checkpoint(config=cfg)
        try:
            return {
                "summary": cp.get_summary(),
                "failure_breakdown": cp.state.failure_breakdown(),
            }
        finally:
            cp.close()

    @app.get("/api/state/failures")
    def api_state_failures(
        source: Optional[str] = None,
        user: Optional[str] = None,
        error_code: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        cfg = _load_or_default_config()
        cp = Checkpoint(config=cfg)
        try:
            data = cp.state.list_failures(
                source=source or None,
                user=user or None,
                error_code=error_code or None,
                search=search or None,
                limit=limit,
                offset=offset,
            )
            data["breakdown"] = cp.state.failure_breakdown(source=source or None)
            return data
        finally:
            cp.close()

    @app.get("/api/state/duplicates")
    def api_state_duplicates(
        source: Optional[str] = None,
        user: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        cfg = _load_or_default_config()
        cp = Checkpoint(config=cfg)
        try:
            return cp.state.list_duplicates(
                source=source or None,
                user=user or None,
                search=search or None,
                limit=limit,
                offset=offset,
            )
        finally:
            cp.close()

    @app.get("/api/state/export.csv")
    def api_state_export_csv(
        kind: str = Query("failures", pattern="^(failures|duplicates)$"),
        source: Optional[str] = None,
    ):
        cfg = _load_or_default_config()
        cp = Checkpoint(config=cfg)
        try:
            csv_body = cp.state.export_csv(kind=kind, source=source or None)
        finally:
            cp.close()
        return PlainTextResponse(
            csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="synmich-{kind}.csv"'},
        )

    @app.get("/api/doctor")
    async def api_doctor():
        def _do():
            cfg = _load_or_default_config()
            checks: List[Dict[str, Any]] = []
            errs = validate_config(cfg)
            checks.append({
                "name": "Configuration",
                "ok": len(errs) == 0,
                "detail": "Valid" if not errs else "; ".join(errs),
            })

            cfg_dir = get_config_dir()
            try:
                usage = shutil.disk_usage(cfg_dir)
                free_gb = usage.free / (1024 ** 3)
                checks.append({
                    "name": "Disk space",
                    "ok": free_gb >= 2.0,
                    "detail": f"{free_gb:.1f} GB free at {cfg_dir}",
                })
            except OSError as e:
                checks.append({"name": "Disk space", "ok": False, "detail": str(e)})

            immich_url = _normalize_url(cfg.get("immich", {}).get("url", ""))
            if immich_url:
                first_key = next(
                    (u.get("immich_api_key", "") for u in cfg.get("users", []) if u.get("immich_api_key")),
                    "",
                )
                client = ImmichClient(immich_url, first_key, max_retries=1)
                ok = client.ping()
                client.close()
                checks.append({
                    "name": "Immich server",
                    "ok": ok,
                    "detail": f"Reachable ({immich_url})" if ok else f"Unreachable ({immich_url})",
                })
            else:
                checks.append({"name": "Immich server", "ok": False, "detail": "URL not set"})

            syno_url = _normalize_url(cfg.get("synology", {}).get("url", ""))
            if syno_url:
                import requests as req
                try:
                    r = req.get(
                        f"{syno_url}/webapi/query.cgi",
                        params={"api": "SYNO.API.Info", "version": "1", "method": "query", "query": "SYNO.API.Auth"},
                        verify=bool(cfg.get("synology", {}).get("verify_ssl", False)),
                        timeout=6,
                    )
                    ok = r.status_code == 200
                    checks.append({
                        "name": "Synology NAS",
                        "ok": ok,
                        "detail": f"Reachable ({syno_url})" if ok else f"HTTP {r.status_code}",
                    })
                except Exception as e:  # noqa: BLE001
                    checks.append({"name": "Synology NAS", "ok": False, "detail": str(e)})
            else:
                checks.append({"name": "Synology NAS", "ok": False, "detail": "URL not set"})

            return {"checks": checks}

        return await asyncio.to_thread(_do)

    @app.get("/api/fs/browse")
    def api_fs_browse(path: str = "", context: str = ""):
        roots: List[Dict[str, str]] = []
        if os.name == "nt":
            for letter in string.ascii_uppercase:
                drive = Path(f"{letter}:\\")
                if drive.exists():
                    roots.append({"name": f"{letter}:\\", "path": str(drive)})
        else:
            for label, cand in (
                ("Home", Path.home()),
                ("/takeout", Path("/takeout")),
                ("/data", Path("/data")),
                ("/", Path("/")),
            ):
                if cand.exists() and cand.is_dir():
                    roots.append({"name": label, "path": str(cand.resolve())})

        if path.strip():
            target = Path(path).expanduser()
        elif context == "takeout" and Path("/takeout").is_dir():
            target = Path("/takeout")
        elif context == "backup" and Path("/data").is_dir():
            target = Path("/data")
        else:
            target = Path.home()

        if not target.exists():
            target = Path.home()
        if target.is_file():
            target = target.parent
        target = target.resolve()

        dirs = []
        zips = []
        try:
            for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    dirs.append({"name": entry.name, "path": str(entry)})
                elif entry.is_file() and entry.suffix.lower() == ".zip":
                    try:
                        sz = entry.stat().st_size
                    except OSError:
                        sz = 0
                    zips.append({"name": entry.name, "path": str(entry), "size": sz})
        except PermissionError:
            pass

        free_gb: Optional[float] = None
        try:
            free_gb = round(shutil.disk_usage(target).free / (1024 ** 3), 1)
        except OSError:
            pass

        parent = str(target.parent) if target.parent != target else None
        return {
            "path": str(target),
            "parent": parent,
            "free_gb": free_gb,
            "roots": roots,
            "dirs": dirs[:200],
            "zips": zips[:200],
        }

    # ------------------------------------------------------- schedule & presets
    @app.get("/api/schedule")
    def api_get_schedule():
        return scheduler.status()

    @app.put("/api/schedule")
    def api_put_schedule(body: ScheduleRequest):
        cfg = _load_or_default_config()
        status = scheduler.configure(body.enabled, body.interval_hours)
        cfg["schedule"] = {
            "enabled": status["enabled"],
            "interval_hours": status["interval_hours"],
        }
        save_config(cfg)
        return status

    @app.get("/api/backup/presets")
    def api_list_backup_presets():
        cfg = _load_or_default_config()
        return {"presets": cfg.get("backup_presets") or []}

    @app.post("/api/backup/presets")
    def api_save_backup_preset(body: BackupPresetRequest):
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Preset name is required.")
        cfg = _load_or_default_config()
        presets = [
            p for p in (cfg.get("backup_presets") or [])
            if (p.get("name") or "").lower() != name.lower()
        ]
        preset = {
            "name": name,
            "dest": body.dest.strip(),
            "all_mode": bool(body.all_mode),
            "selected_albums": list(body.selected_albums),
            "owner_only": bool(body.owner_only),
            "include_timeline": bool(body.include_timeline),
        }
        presets.append(preset)
        presets.sort(key=lambda p: p["name"].lower())
        cfg["backup_presets"] = presets
        save_config(cfg)
        return {"ok": True, "preset": preset, "presets": presets}

    @app.delete("/api/backup/presets/{name}")
    def api_delete_backup_preset(name: str):
        cfg = _load_or_default_config()
        presets = [
            p for p in (cfg.get("backup_presets") or [])
            if (p.get("name") or "").lower() != name.strip().lower()
        ]
        cfg["backup_presets"] = presets
        save_config(cfg)
        return {"ok": True, "presets": presets}

    # -------------------------------------------------------------------- jobs
    @app.post("/api/jobs/synology-migrate")
    def api_start_synology_migrate(body: SynologyMigrateRequest):
        cfg = _load_or_default_config()
        try:
            job = jobs.start_synology_migrate(
                cfg,
                retry_failed_only=body.retry_failed_only,
                dry_run=body.dry_run,
                sync_mode=body.sync_mode,
            )
            return {"ok": True, "job_id": job.job_id}
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post("/api/jobs/takeout-migrate")
    def api_start_takeout_migrate(body: TakeoutMigrateRequest):
        cfg = _load_or_default_config()
        try:
            job = jobs.start_takeout_migrate(
                cfg,
                paths=body.paths,
                user_name=body.user_name,
                workers=body.workers,
                edited_mode=body.edited_mode,
                include_trash=body.include_trash,
                dry_run=body.dry_run,
                retry_failed_only=body.retry_failed_only,
                share_with_users=body.share_with,
            )
            return {"ok": True, "job_id": job.job_id}
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post("/api/jobs/folder-migrate")
    def api_start_folder_migrate(body: FolderMigrateRequest):
        cfg = _load_or_default_config()
        try:
            job = jobs.start_folder_migrate(
                cfg,
                paths=body.paths,
                user_name=body.user_name,
                workers=body.workers,
                albums_from_subfolders=body.albums_from_subfolders,
                dry_run=body.dry_run,
                retry_failed_only=body.retry_failed_only,
                share_with_users=body.share_with,
            )
            return {"ok": True, "job_id": job.job_id}
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post("/api/jobs/synology-backup")
    def api_start_synology_backup(body: BackupStartRequest):
        if not body.dest.strip():
            raise HTTPException(status_code=400, detail="Destination folder is required.")
        cfg = _load_or_default_config()
        try:
            job = jobs.start_synology_backup(
                cfg,
                dest=body.dest.strip(),
                selected=body.selected,
                all_mode=body.all_mode,
                owner_only=body.owner_only,
                include_timeline=body.include_timeline,
            )
            return {"ok": True, "job_id": job.job_id}
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post("/api/jobs/pause")
    def api_pause_job():
        return {"ok": jobs.pause()}

    @app.post("/api/jobs/resume")
    def api_resume_job():
        return {"ok": jobs.resume()}

    @app.post("/api/jobs/stop")
    def api_stop_job():
        return {"ok": jobs.stop()}

    @app.get("/api/jobs/status")
    def api_job_status():
        return jobs.snapshot()

    @app.get("/api/jobs/stream")
    async def api_job_stream(request: Request):
        async def event_gen():
            last_payload = ""
            while True:
                if await request.is_disconnected():
                    break
                snap = jobs.snapshot()
                payload = json.dumps(snap)
                if payload != last_payload:
                    last_payload = payload
                    yield f"data: {payload}\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------ static files
    root = _resource_root()
    static_dir = root / "web" / "static"
    assets_dir = root / "gui" / "assets"

    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/")
    def index():
        idx = static_dir / "index.html"
        if not idx.exists():
            return PlainTextResponse("Synmich Web UI static files not found.", status_code=500)
        return FileResponse(str(idx))

    return app


def run_web_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    password: Optional[str] = None,
) -> int:
    """Run the Synmich Web UI via Uvicorn."""
    import threading
    import time
    import webbrowser
    import uvicorn

    is_local = host in ("127.0.0.1", "localhost")
    require_auth = bool(password or os.environ.get("SYNMICH_PASSWORD") or not is_local)
    app = create_app(
        require_auth=require_auth,
        password=password,
        allow_shutdown=is_local,
    )

    url = f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}"
    print(f"Synmich v{__version__} Web UI listening on {url}", flush=True)

    if open_browser:
        def _open():
            time.sleep(0.8)
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
