"""Client Synology Photos API."""

import io
import json
import logging
import random
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from synmich.core.http_pool import SessionPool
from synmich.core.throttle import AdaptiveThrottle
from synmich.core.synology_auth import (
    login_with_2fa,
    cli_otp_prompt,
    fetch_user_id,
    OTPRequired,
    LoginFailed,
)
from synmich.logging_setup import redact_secrets

import urllib3

urllib3.disable_warnings()

log = logging.getLogger("synmich")

_DOWNLOAD_CHUNK_SIZE = 1024 * 1024
_OVERLOAD_STATUS_CODES = {429, 502, 503, 504}
_SESSION_EXPIRED_CODES = {106, 107, 119}
_WIN_RESERVED_STEMS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _safe_local_filename(name: str, fallback: str = "item") -> str:
    """Sanitize a remote NAS filename for safe local disk storage across OSes."""
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    bad = '\\/:*?"<>|'
    p = Path(raw)
    ext = "".join(
        c for c in p.suffix if c not in bad and c not in "\r\n\t" and c.isprintable()
    )[:20]
    stem_src = p.stem if ext else raw
    stem = "".join(
        " " if c in "\r\n\t" else c
        for c in stem_src
        if c not in bad and (c.isprintable() or c in "\r\n\t")
    ).strip().rstrip(" .")
    stem = stem[: max(1, 180 - len(ext))].rstrip(" .")
    if not stem or stem in (".", ".."):
        stem = fallback
    if stem.split(".", 1)[0].upper() in _WIN_RESERVED_STEMS:
        stem = f"_{stem}"
    return f"{stem}{ext}"


class SynologyError(Exception):
    pass


def _is_shared_space(item: Dict[str, Any]) -> bool:
    """Return True if item belongs to the Synology Shared Space.

    Items in the Shared Space have owner_user_id=0 and must be
    accessed via the SYNO.FotoTeam.* APIs instead of SYNO.Foto.*.
    """
    return item.get("owner_user_id") == 0


def live_photo_parts(
    item: Dict[str, Any],
) -> Optional[Tuple[Any, str, Any, str]]:
    """If this is a two-file Live Photo, return still/motion download ids.

    Returns ``(still_id, still_cache_key, motion_id, motion_cache_key)``
    or ``None`` when the item is a normal photo (including duplicate-linked
    JPEGs, which also have thumbnail.unit_id != id).

    On older Synology Photos, ``item.id`` is the motion MOV and
    ``additional.thumbnail.unit_id`` is the HEIC still, while ``filename``
    stays ``IMG_xxxx.HEIC``. Downloading ``item.id`` as a regular asset
    therefore saved MOV bytes under a HEIC name.
    """
    if item.get("type") != "live":
        return None
    thumb = (item.get("additional") or {}).get("thumbnail") or {}
    still_id = thumb.get("unit_id")
    motion_id = item.get("id")
    if still_id is None or motion_id is None or still_id == motion_id:
        return None
    indexed = item.get("indexed_time", 0) // 1000
    still_cache = thumb.get("cache_key") or f"{still_id}_{indexed}"
    motion_cache = f"{motion_id}_{indexed}"
    return still_id, str(still_cache), motion_id, str(motion_cache)


_STILL_EXTS = {
    ".heic", ".heif", ".jpg", ".jpeg", ".png", ".webp", ".dng", ".tif", ".tiff",
}
_MOTION_EXTS = {".mov", ".mp4", ".m4v"}


def media_kind(path: Path) -> Optional[str]:
    """Identify Live Photo image/video bytes without trusting NAS filenames.

    HEIF stills and QuickTime movies both use ISO BMFF containers; inspect
    the ftyp brands so a HEIC returned under a .MOV name is not linked as video.
    Only a small header is read, including for large motion clips.
    """
    with path.open("rb") as stream:
        header = stream.read(256)
    if header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"II*\x00", b"MM\x00*")):
        return "image"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image"
    if header[4:8] == b"ftyp":
        box_size = int.from_bytes(header[:4], "big")
        brands = [header[8:12]] + [
            header[i:i + 4] for i in range(16, min(box_size, len(header)), 4)
        ]
        if set(brands) & {
            b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis",
            b"mif1", b"msf1", b"avif", b"avis",
        }:
            return "image"
        if set(brands) & {b"qt  ", b"isom", b"iso2", b"mp41", b"mp42", b"M4V "}:
            return "video"
    # Older QuickTime MOV files can omit ftyp entirely.
    if header[4:8] in {b"moov", b"mdat", b"wide"}:
        return "video"
    return None


def _validate_live_pair(
    still: Optional[Path], motion: Optional[Path]
) -> Tuple[Optional[Path], Optional[Path]]:
    still_kind = media_kind(still) if still else None
    motion_kind = media_kind(motion) if motion else None
    if still and motion and still_kind == "video" and motion_kind == "image":
        # Some Photos versions reverse the presumed item/thumbnail roles.
        # Swap the bytes so local backups also retain the correct extensions.
        swap = still.with_name(still.name + ".swap")
        still.replace(swap)
        motion.replace(still)
        swap.replace(motion)
        still_kind, motion_kind = "image", "video"
    if still_kind != "image":
        log.warning("Live Photo still is not a recognized image: %s", still)
        return None, None
    if still and still.suffix.lower() not in _STILL_EXTS:
        with still.open("rb") as stream:
            header = stream.read(12)
        extension = ".HEIC"
        if header.startswith(b"\xff\xd8\xff"):
            extension = ".JPG"
        elif header.startswith(b"\x89PNG"):
            extension = ".PNG"
        elif header.startswith((b"II*\x00", b"MM\x00*")):
            extension = ".TIFF"
        elif header[8:12] == b"WEBP":
            extension = ".webp"
        still = still.replace(still.with_suffix(extension))
    if motion_kind != "video":
        log.warning("Live Photo motion is missing or is not a video: %s", motion)
        return still, None
    return still, motion


def extract_live_bundle(
    data: bytes,
) -> Optional[Tuple[str, bytes, str, bytes]]:
    """If ``data`` is a Synology Live Photo zip, return still + motion.

    Photos 1.9+ often stores a Live Photo as one item whose ``unit_id``
    equals ``item.id``. Downloading by ``unit_id`` then yields only the
    HEIC; downloading by ``item_id`` yields a zip with the HEIC and MOV.
    """
    if not data.startswith(b"PK"):
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None
    still: Optional[Tuple[str, bytes]] = None
    motion: Optional[Tuple[str, bytes]] = None
    for info in zf.infolist():
        if info.is_dir() or info.file_size <= 0:
            continue
        name = _safe_local_filename(info.filename, fallback="live")
        if not name or name.startswith("."):
            continue
        ext = Path(name).suffix.lower()
        payload = zf.read(info.filename)
        if ext in _MOTION_EXTS and motion is None:
            motion = (name, payload)
        elif ext in _STILL_EXTS and still is None:
            still = (name, payload)
    if still and motion:
        return still[0], still[1], motion[0], motion[1]
    return None


def download_unit(item: Dict[str, Any]) -> Tuple[Any, str]:
    """Return the (unit_id, cache_key) to pass to SYNO.Foto.Download.

    Duplicate-linked items (Synology Photos stores one physical file and
    points other items at it) cannot be downloaded with the item's own
    `id`: the NAS returns error 117. The real storage unit is exposed as
    `additional.thumbnail.unit_id` / `cache_key`, which `list_items`
    requests via additional=["thumbnail"].
    """
    item_id = item["id"]
    thumb = (item.get("additional") or {}).get("thumbnail") or {}
    unit_id = thumb.get("unit_id") if thumb.get("unit_id") is not None else item_id
    cache_key = thumb.get("cache_key") or (
        f"{item_id}_{item.get('indexed_time', 0) // 1000}"
    )
    return unit_id, str(cache_key)


class SynologyClient:
    """Synology Photos API client (DSM 7+).

    Thread-safe: all HTTP calls are serialized via an internal lock
    to avoid `requests.Session` corruption when used from multiple
    threads (which is unsafe per requests docs).
    """

    def __init__(
        self,
        base_url: str,
        verify_ssl: bool = False,
        max_retries: int = 5,
        retry_backoff_s: int = 3,
        timeout: int = 60,
    ):
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.max_retries = max_retries
        self.retry_backoff_s = retry_backoff_s
        self.timeout = timeout
        self.session: Optional[requests.Session] = None
        self.sid: Optional[str] = None
        self.username: Optional[str] = None
        self.user_id: Optional[int] = None
        self.last_login_error: Optional[str] = None
        # Lock to serialize HTTP requests on the same Session
        # (requests.Session is NOT thread-safe).
        self._lock = threading.Lock()
        self._relogin_lock = threading.Lock()
        # Max supported API versions, queried once per API via SYNO.API.Info.
        self._api_versions: Dict[str, int] = {}
        self._download_pool = SessionPool()
        self._throttle = AdaptiveThrottle(enabled=retry_backoff_s > 0)
        self._supports_desc_additional: bool = True

    def _try_relogin(self) -> bool:
        """Silently re-authenticate with saved device_token when SID expires (code 119)."""
        username = self.username
        password = getattr(self, "_password", None)
        if not username or not password:
            return False
        with self._relogin_lock:
            new_session = requests.Session()
            try:
                new_sid = login_with_2fa(
                    session=new_session,
                    base_url=self.base_url,
                    username=username,
                    password=password,
                    verify_ssl=self.verify_ssl,
                    otp_provider=None,
                )
            except Exception as e:  # noqa: BLE001
                new_session.close()
                log.warning("Synology silent re-login failed: %s", redact_secrets(str(e)))
                return False
            with self._lock:
                old_session = self.session
                self.session = new_session
                self.sid = new_sid
            if old_session is not None:
                try:
                    old_session.close()
                except Exception:  # noqa: BLE001
                    pass
            log.info("Synology session refreshed automatically for %s", username)
            return True

    def close_downloads(self) -> None:
        self._download_pool.close()

    def _retry_delay(
        self,
        attempt: int,
        status_code: Optional[int] = None,
        retry_after: Optional[str] = None,
    ) -> float:
        """Compute retry delay, using exponential backoff with jitter on 5xx/429."""
        if self.retry_backoff_s <= 0:
            return 0.0
        if status_code in (429, 502, 503, 504):
            if retry_after:
                try:
                    parsed = float(retry_after)
                    if parsed > 0:
                        return min(60.0, parsed)
                except ValueError:
                    pass
            base = min(60.0, float(self.retry_backoff_s) * (2 ** (attempt - 1)))
            return base + random.uniform(0.0, base * 0.25)
        return float(self.retry_backoff_s * attempt)

    def _retry(self, fn, *args, **kwargs):
        last = None
        for i in range(1, self.max_retries + 1):
            try:
                return fn(*args, **kwargs)
            except (
                requests.exceptions.RequestException,
                ConnectionError,
            ) as e:
                last = e
                if i < self.max_retries:
                    time.sleep(self.retry_backoff_s * i)
        raise last

    def login(self, username: str, password: str, otp_provider=None) -> bool:
        """Synology login with 2FA support (v1.0.4).

        If the account has 2FA enabled, otp_provider is called to enter
        the OTP. Default: CLI prompt via click.

        The returned device_token is saved (~/.config/synmich/
        device_tokens.json, 600) to skip the OTP on future
        connections as long as Synology considers the device trusted.
        """
        self.last_login_error = None
        if otp_provider is None:
            otp_provider = cli_otp_prompt

        # v1.0.4 fix: create session if needed
        if self.session is None:
            import requests
            self.session = requests.Session()

        try:
            self.sid = login_with_2fa(
                session=self.session,
                base_url=self.base_url,
                username=username,
                password=password,
                verify_ssl=self.verify_ssl,
                otp_provider=otp_provider,
            )
            self.username = username
            self._password = password
            # v1.1.0 fix: re-populate user_id right after auth. The v1.0.4
            # 2FA rewrite dropped this; without it the Migrator's
            # syno_id_to_session owner mapping misses and albums are marked
            # done with 0 items uploaded.
            self.user_id = fetch_user_id(
                self.session, self.base_url, self.sid, self.verify_ssl
            )
            if self.user_id is None:
                logging.getLogger("synmich").warning(
                    "Synology: user_id unavailable after login for %s "
                    "(SYNO.Foto.UserInfo/me failed)",
                    username,
                )
            return True
        except (LoginFailed, OTPRequired) as e:
            self.last_login_error = str(e)
            logging.getLogger("synmich").error("Synology login failed: %s", e)
            return False


    def logout(self) -> None:
        if self.session and self.sid:
            try:
                self.session.get(
                    f"{self.base_url}/webapi/auth.cgi",
                    params={
                        "api": "SYNO.API.Auth",
                        "version": "6",
                        "method": "logout",
                        "session": "SynoPhoto",
                        "_sid": self.sid,
                    },
                    verify=self.verify_ssl,
                    timeout=self.timeout,
                )
            except Exception:
                pass
        if self.session is not None:
            self.session.close()
        self.session = None
        self.sid = None
        self.close_downloads()

    def _api_get(
        self,
        api: str,
        method: str,
        version: str,
        extra: Optional[Dict[str, Any]] = None,
        stream: bool = False,
    ):
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            if attempt == 1:
                self._throttle.before_request()
            try:
                with self._lock:
                    if not self.sid or not self.session:
                        raise SynologyError("Not logged in")
                    params = {
                        "api": api,
                        "method": method,
                        "version": version,
                        "_sid": self.sid,
                    }
                    if extra:
                        params.update(extra)
                    r = self.session.get(
                        f"{self.base_url}/webapi/entry.cgi",
                        params=params,
                        verify=self.verify_ssl,
                        timeout=self.timeout,
                        stream=stream,
                    )
            except (requests.exceptions.RequestException, ConnectionError) as e:
                last_exc = e
                if attempt < self.max_retries:
                    time.sleep(self._retry_delay(attempt))
                    continue
                raise SynologyError(
                    f"{api}.{method}: network error: {redact_secrets(str(e))}"
                ) from e

            if r.status_code in _OVERLOAD_STATUS_CODES:
                status = r.status_code
                retry_after = r.headers.get("Retry-After")
                r.close()
                self._throttle.on_overload(status)
                if attempt < self.max_retries:
                    time.sleep(
                        self._retry_delay(
                            attempt, status_code=status, retry_after=retry_after
                        )
                    )
                    continue
                raise SynologyError(f"{api}.{method}: HTTP {status}")

            self._throttle.on_success()
            return r

        if last_exc is not None:
            raise SynologyError(
                f"{api}.{method}: {redact_secrets(str(last_exc))}"
            ) from last_exc
        raise SynologyError(f"{api}.{method}: request failed")

    def _best_version(self, api: str, known_max: int) -> int:
        """Highest API version this NAS supports for `api`, capped at
        `known_max` (the highest the code is written for).

        Requesting a version above the NAS's maxVersion returns
        `success:false` (error 104) with HTTP 200. synmich previously used
        version "7" for SYNO.Foto.Browse.Item, which caps at 6 on most
        DSM 7.x / Photos 1.9 boxes — list/count came back empty and albums
        were created with zero photos migrated.
        """
        with self._lock:
            cached = self._api_versions.get(api)
        if cached is not None:
            return min(cached, known_max)

        maxv = known_max
        # Photos 1.9 / DSM 7.x commonly cap Browse.Item at 6, not 7.
        # If SYNO.API.Info is unreachable we still prefer 6 over 7.
        if api.endswith(".Browse.Item") and known_max >= 6:
            maxv = 6
        try:
            def _do():
                if not self.session:
                    raise SynologyError("Not logged in")
                with self._lock:
                    return self.session.get(
                        f"{self.base_url}/webapi/query.cgi",
                        params={
                            "api": "SYNO.API.Info",
                            "version": "1",
                            "method": "query",
                            "query": api,
                        },
                        verify=self.verify_ssl,
                        timeout=self.timeout,
                    )

            r = self._retry(_do)
            payload = r.json()
            if payload.get("success"):
                reported = (
                    (payload.get("data") or {}).get(api, {}) or {}
                ).get("maxVersion")
                if reported:
                    maxv = int(reported)
        except Exception:  # noqa: BLE001
            pass

        chosen = max(1, min(maxv, known_max))
        with self._lock:
            self._api_versions[api] = chosen
        return chosen

    def _api_json(
        self,
        api: str,
        method: str,
        version: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """GET an API and return its inner `data` object, raising on errors.

        The Synology web API always answers HTTP 200 and signals failures
        via `success:false` in the body. Automatically re-authenticates once
        if the session SID expired (error 106/107/119).
        """
        for auth_attempt in range(2):
            r = self._api_get(api, method, version, extra)
            try:
                payload = r.json()
            except ValueError as e:
                raise SynologyError(f"{api}.{method}: invalid JSON: {e}") from e
            if payload.get("success"):
                return payload.get("data") or {}
            code = (payload.get("error") or {}).get("code")
            if code in _SESSION_EXPIRED_CODES and auth_attempt == 0 and self._try_relogin():
                continue
            raise SynologyError(f"{api}.{method}: API error {code}")
        raise SynologyError(f"{api}.{method}: session expired")

    def me(self) -> Optional[int]:
        """Return the syno_user_id of the logged-in user (cached).

        login() populates user_id at auth time; this is the lazy
        fallback if it's still unset (e.g. user_id was cleared).
        """
        if self.user_id is None and self.sid and self.session:
            self.user_id = fetch_user_id(
                self.session, self.base_url, self.sid, self.verify_ssl
            )
        return self.user_id

    def list_albums(self) -> List[Dict[str, Any]]:
        """List all visible albums with sharing_info."""
        all_albums = []
        offset = 0
        version = str(self._best_version("SYNO.Foto.Browse.Album", 5))
        while True:
            data = self._api_json(
                "SYNO.Foto.Browse.Album",
                "list",
                version,
                {
                    "offset": offset,
                    "limit": 500,
                    "additional": json.dumps(
                        ["sharing_info", "provider_count"]
                    ),
                },
            )
            chunk = data.get("list") or []
            if not chunk:
                break
            all_albums.extend(chunk)
            if len(chunk) < 500:
                break
            offset += len(chunk)
        return all_albums

    def list_items(
        self,
        album_id: Optional[int] = None,
        limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        """List items in an album or full timeline.

        Requests additional=["thumbnail"] so each item carries the real
        download unit_id/cache_key (needed for duplicate-linked items).
        """
        all_items = []
        offset = 0
        version = str(self._best_version("SYNO.Foto.Browse.Item", 7))
        while True:
            additional = (
                ["thumbnail", "description"]
                if self._supports_desc_additional
                else ["thumbnail"]
            )
            extra: Dict[str, Any] = {
                "offset": offset,
                "limit": limit,
                "additional": json.dumps(additional),
            }
            if album_id is not None:
                extra["album_id"] = album_id
            try:
                data = self._api_json(
                    "SYNO.Foto.Browse.Item",
                    "list",
                    version,
                    extra,
                )
            except SynologyError:
                if self._supports_desc_additional and offset == 0:
                    self._supports_desc_additional = False
                    extra["additional"] = json.dumps(["thumbnail"])
                    data = self._api_json(
                        "SYNO.Foto.Browse.Item",
                        "list",
                        version,
                        extra,
                    )
                else:
                    raise
            chunk = data.get("list") or []
            if not chunk:
                break
            # Album item/unit IDs must be downloaded in the same album
            # context. Without it, another user's ID can resolve to an
            # unrelated photo in the authenticated user's personal library.
            if album_id is not None:
                chunk = [{**item, "_synmich_album_id": album_id} for item in chunk]
            all_items.extend(chunk)
            if len(chunk) < limit:
                break
            offset += len(chunk)
        return all_items

    def list_shared_space_items(
        self, limit: int = 5000
    ) -> List[Dict[str, Any]]:
        """List items in the Synology Shared Space (Team library).

        Uses the SYNO.FotoTeam.Browse.Item API to enumerate photos and
        videos in the shared/team space. These items have owner_user_id=0
        and must be downloaded via SYNO.FotoTeam.Download.
        """
        all_items = []
        offset = 0
        version = str(self._best_version("SYNO.FotoTeam.Browse.Item", 7))
        while True:
            data = self._api_json(
                "SYNO.FotoTeam.Browse.Item",
                "list",
                version,
                {
                    "offset": offset,
                    "limit": limit,
                    "additional": json.dumps(["thumbnail"]),
                },
            )
            chunk = data.get("list") or []
            if not chunk:
                break
            all_items.extend(chunk)
            if len(chunk) < limit:
                break
            offset += len(chunk)
        return all_items

    def count_items(
        self, album_id: Optional[int] = None
    ) -> int:
        """Count total items."""
        extra: Dict[str, Any] = {}
        if album_id:
            extra["album_id"] = album_id
        data = self._api_json(
            "SYNO.Foto.Browse.Item",
            "count",
            str(self._best_version("SYNO.Foto.Browse.Item", 7)),
            extra,
        )
        return data.get("count", 0)

    def get_folder_path(self, folder_id: int, team: bool = False) -> Optional[str]:
        """Return a folder's path (e.g. `/PhotoLibrary/2026/05`).

        `team=True` resolves a Shared Space folder via SYNO.FotoTeam.*.
        """
        api = "SYNO.FotoTeam.Browse.Folder" if team else "SYNO.Foto.Browse.Folder"
        data = self._api_json(
            api,
            "get",
            str(self._best_version(api, 2)),
            {"id": folder_id},
        )
        name = (data.get("folder") or {}).get("name")
        return name or None

    def count_shared_space_items(self) -> int:
        """Count items in Shared Space."""
        data = self._api_json(
            "SYNO.FotoTeam.Browse.Item",
            "count",
            str(self._best_version("SYNO.FotoTeam.Browse.Item", 7)),
        )
        return data.get("count", 0)

    def download(
        self,
        item: Dict[str, Any],
        folder: Path,
        unit_id: Optional[Any] = None,
        cache_key: Optional[str] = None,
        _by_item_id: bool = False,
    ) -> Optional[Path]:
        """Download an item. Returns local path or None.

        Leases a reusable session exclusively for the full streamed response,
        seeded with current login cookies. Parallel downloads never share a
        Session concurrently, while TCP/TLS connections remain reusable.

        Shared Space items (owner_user_id=0) go through
        SYNO.FotoTeam.Download. Duplicate-linked items use
        additional.thumbnail.unit_id rather than the item's own id,
        unless ``unit_id`` / ``cache_key`` are passed explicitly (Live
        Photo motion component).
        """
        folder.mkdir(parents=True, exist_ok=True)
        original_filename = item["filename"]
        item_id = item["id"]
        safe_orig = _safe_local_filename(original_filename, fallback="photo")
        filepath = folder / f"{item_id}_{safe_orig}"

        explicit_unit = unit_id is not None
        if unit_id is None:
            unit_id, cache_key = download_unit(item)
        download_api = (
            "SYNO.FotoTeam.Download"
            if _is_shared_space(item)
            else "SYNO.Foto.Download"
        )

        last_error = None
        for attempt in range(1, self.max_retries + 1):
            with self._lock:
                sid = self.sid
                cookie_dict = (
                    requests.utils.dict_from_cookiejar(self.session.cookies)
                    if self.session is not None
                    else {}
                )
            if not sid:
                log.warning("Download skipped %s: not logged in", original_filename)
                return None

            params = {
                "api": download_api,
                "method": "download",
                "version": "1",
                "unit_id": json.dumps([unit_id]),
                "cache_key": cache_key,
                "_sid": sid,
            }
            if item.get("_synmich_album_id") is not None:
                params.update(version="2", album_id=item["_synmich_album_id"])
            if _by_item_id:
                params.pop("unit_id")
                params.pop("cache_key")
                params["item_id"] = json.dumps([item_id])

            if attempt == 1:
                self._throttle.before_request()
            sess = self._download_pool.acquire()
            sess.cookies.clear()
            if cookie_dict:
                sess.cookies.update(cookie_dict)
            try:
                r = sess.get(
                    f"{self.base_url}/webapi/entry.cgi",
                    params=params,
                    verify=self.verify_ssl,
                    timeout=self.timeout,
                    stream=True,
                )
            except (
                requests.exceptions.RequestException,
                ConnectionError,
            ) as e:
                last_error = f"network: {redact_secrets(str(e))}"
                self._download_pool.release(sess)
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Download failed %s (id=%s unit=%s): %s",
                    original_filename, item_id, unit_id, last_error,
                )
                return None

            if r.status_code != 200:
                status = r.status_code
                retry_after = r.headers.get("Retry-After")
                last_error = f"http_{status}"
                r.close()
                self._download_pool.release(sess)
                if status in _OVERLOAD_STATUS_CODES:
                    self._throttle.on_overload(status)
                if attempt < self.max_retries:
                    time.sleep(
                        self._retry_delay(
                            attempt, status_code=status, retry_after=retry_after
                        )
                    )
                    continue
                log.warning(
                    "Download failed %s (id=%s unit=%s): %s",
                    original_filename, item_id, unit_id, last_error,
                )
                return None

            ctype = r.headers.get("Content-Type", "").lower()
            if "json" in ctype or "html" in ctype or "text" in ctype:
                error_code = None
                body = ""
                try:
                    body = r.text[:300]
                    err = r.json()
                    error_code = (err.get("error") or {}).get("code")
                    last_error = (
                        f"api_error {error_code} "
                        f"{redact_secrets(body)}"
                    )
                except Exception:  # noqa: BLE001
                    last_error = f"non-binary {ctype}: {redact_secrets(body[:200])}"
                r.close()
                self._download_pool.release(sess)
                if error_code in _SESSION_EXPIRED_CODES:
                    self._try_relogin()
                if error_code == 117 and not _by_item_id and not explicit_unit:
                    return self.download(item, folder, _by_item_id=True)
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Download failed %s (id=%s unit=%s): %s",
                    original_filename, item_id, unit_id, last_error,
                )
                return None

            expected_len: Optional[int] = None
            raw_cl = r.headers.get("Content-Length")
            if raw_cl:
                try:
                    parsed_cl = int(raw_cl)
                    if parsed_cl > 0:
                        expected_len = parsed_cl
                except ValueError:
                    pass

            stream_err: Optional[str] = None
            try:
                with open(filepath, "wb") as f:
                    for chunk in r.iter_content(_DOWNLOAD_CHUNK_SIZE):
                        if chunk:
                            f.write(chunk)
            except (requests.exceptions.RequestException, ConnectionError, OSError) as e:
                stream_err = f"stream_error: {redact_secrets(str(e))}"
            finally:
                r.close()
                self._download_pool.release(sess)

            if stream_err is not None:
                try:
                    filepath.unlink(missing_ok=True)
                except OSError:
                    pass
                last_error = stream_err
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Download failed %s (id=%s unit=%s): %s",
                    original_filename, item_id, unit_id, last_error,
                )
                return None

            actual_size = filepath.stat().st_size if filepath.exists() else 0
            if actual_size == 0 or (expected_len is not None and actual_size < expected_len):
                try:
                    filepath.unlink(missing_ok=True)
                except OSError:
                    pass
                last_error = (
                    "empty_file"
                    if actual_size == 0
                    else f"truncated_file ({actual_size}/{expected_len} bytes)"
                )
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Download failed %s (id=%s): %s",
                    original_filename, item_id, last_error,
                )
                return None

            self._throttle.on_success()
            return filepath

        log.warning(
            "Download failed %s (id=%s unit=%s): %s",
            original_filename, item_id, unit_id, last_error,
        )
        return None

    def download_live_photo(
        self,
        item: Dict[str, Any],
        folder: Path,
    ) -> Tuple[Optional[Path], Optional[Path]]:
        """Download a Live Photo as ``(still, motion)``.

        Prefer the explicit item bundle even when thumbnail.unit_id differs:
        that difference can also mean a duplicate-linked still, not a motion id.
        Older NAS versions without bundles fall back to the two-unit layout,
        with content validation before either file is used.
        """
        if item.get("type") == "live":
            bundled = self._download_live_zip(item, folder)
            if bundled[0] is not None and bundled[1] is not None:
                return bundled

        parts = live_photo_parts(item)
        if parts:
            still_id, still_cache, motion_id, motion_cache = parts
            original_name = Path(item["filename"])
            motion_name = f"{original_name.stem}.MOV"
            if original_name.suffix.lower() in _MOTION_EXTS:
                motion_name = f"{original_name.stem}.motion.MOV"
            motion = self.download(
                {**item, "filename": motion_name}, folder,
                unit_id=motion_id, cache_key=motion_cache,
            )
            still = self.download(
                item, folder, unit_id=still_id, cache_key=still_cache,
            )
            return _validate_live_pair(still, motion)

        return _validate_live_pair(self.download(item, folder), None)

    def _download_live_zip(
        self,
        item: Dict[str, Any],
        folder: Path,
    ) -> Tuple[Optional[Path], Optional[Path]]:
        """Download a Live Photo via ``item_id`` and extract HEIC + MOV."""
        raw = self._download_item_id_bytes(item)
        if not raw:
            return None, None
        extracted = extract_live_bundle(raw)
        if not extracted:
            return None, None
        still_name, still_bytes, motion_name, motion_bytes = extracted
        folder.mkdir(parents=True, exist_ok=True)
        item_id = item["id"]
        still_path = folder / f"{item_id}_{_safe_local_filename(still_name, fallback='still')}"
        motion_path = folder / f"{item_id}_{_safe_local_filename(motion_name, fallback='motion')}"
        still_path.write_bytes(still_bytes)
        motion_path.write_bytes(motion_bytes)
        return _validate_live_pair(still_path, motion_path)

    def _download_item_id_bytes(self, item: Dict[str, Any]) -> Optional[bytes]:
        """GET SYNO.Foto.Download with ``item_id`` (zip for Live Photos)."""
        item_id = item["id"]
        download_api = (
            "SYNO.FotoTeam.Download"
            if _is_shared_space(item)
            else "SYNO.Foto.Download"
        )
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            with self._lock:
                sid = self.sid
                cookie_dict = (
                    requests.utils.dict_from_cookiejar(self.session.cookies)
                    if self.session is not None
                    else {}
                )
                hdr_copy = {
                    hdr: self.session.headers[hdr]
                    for hdr in ("Origin", "Referer", "User-Agent")
                    if self.session is not None and hdr in self.session.headers
                }
            if not sid:
                return None

            params = {
                "api": download_api,
                "method": "download",
                "version": "1",
                "item_id": json.dumps([item_id]),
                "_sid": sid,
            }
            if item.get("_synmich_album_id") is not None:
                params.update(version="2", album_id=item["_synmich_album_id"])

            if attempt == 1:
                self._throttle.before_request()
            sess = self._download_pool.acquire()
            sess.cookies.clear()
            if cookie_dict:
                sess.cookies.update(cookie_dict)
            if hdr_copy:
                sess.headers.update(hdr_copy)
            try:
                r = sess.get(
                    f"{self.base_url}/webapi/entry.cgi",
                    params=params,
                    verify=self.verify_ssl,
                    timeout=self.timeout,
                    stream=True,
                )
            except (
                requests.exceptions.RequestException,
                ConnectionError,
            ) as e:
                last_error = f"network: {redact_secrets(str(e))}"
                self._download_pool.release(sess)
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Live zip download failed %s (id=%s): %s",
                    item.get("filename"), item_id, last_error,
                )
                return None

            if r.status_code != 200:
                status = r.status_code
                retry_after = r.headers.get("Retry-After")
                last_error = f"http_{status}"
                r.close()
                self._download_pool.release(sess)
                if status in _OVERLOAD_STATUS_CODES:
                    self._throttle.on_overload(status)
                if attempt < self.max_retries:
                    time.sleep(
                        self._retry_delay(
                            attempt, status_code=status, retry_after=retry_after
                        )
                    )
                    continue
                log.warning(
                    "Live zip download failed %s (id=%s): %s",
                    item.get("filename"), item_id, last_error,
                )
                return None

            ctype = r.headers.get("Content-Type", "").lower()
            buf = io.BytesIO()
            stream_err: Optional[str] = None
            try:
                for chunk in r.iter_content(_DOWNLOAD_CHUNK_SIZE):
                    if chunk:
                        buf.write(chunk)
            except (requests.exceptions.RequestException, ConnectionError, OSError) as e:
                stream_err = f"stream_error: {redact_secrets(str(e))}"
            finally:
                r.close()
                self._download_pool.release(sess)
            if stream_err is not None:
                last_error = stream_err
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Live zip download failed %s (id=%s): %s",
                    item.get("filename"), item_id, last_error,
                )
                return None
            data = buf.getvalue()
            if "json" in ctype or "html" in ctype or "text" in ctype:
                try:
                    err_code = (json.loads(data.decode("utf-8", errors="replace")).get("error") or {}).get("code")
                except Exception:  # noqa: BLE001
                    err_code = None
                if err_code in _SESSION_EXPIRED_CODES:
                    self._try_relogin()
                last_error = f"non-binary {ctype}"
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                log.warning(
                    "Live zip download failed %s (id=%s): %s",
                    item.get("filename"), item_id, last_error,
                )
                return None
            if not data:
                last_error = "empty_file"
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_s * attempt)
                    continue
                return None
            self._throttle.on_success()
            return data

        log.warning(
            "Live zip download failed %s (id=%s): %s",
            item.get("filename"), item_id, last_error,
        )
        return None

    # === Admin / Detection ===

    def list_dsm_users(self) -> List[Dict[str, Any]]:
        """
        List DSM users (requires admin account).
        Returns [{name, uid, ...}].
        """
        def _do():
            with self._lock:
                if not self.sid or not self.session:
                    raise SynologyError("Not logged in")
                return self.session.get(
                    f"{self.base_url}/webapi/entry.cgi",
                    params={
                        "api": "SYNO.Core.User",
                        "version": "1",
                        "method": "list",
                        "type": "local",
                        "offset": 0,
                        "limit": 500,
                        "_sid": self.sid,
                    },
                    verify=self.verify_ssl,
                    timeout=self.timeout,
                )

        r = self._retry(_do)
        d = r.json()
        if not d.get("success"):
            return []
        return d.get("data", {}).get("users", [])
