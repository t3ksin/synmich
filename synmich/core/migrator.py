"""Migrator — orchestrateur de la migration."""

import logging
import re
import threading
import time
from concurrent.futures import (
    FIRST_COMPLETED,
    ThreadPoolExecutor,
    wait,
)
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from synmich.core.synology import SynologyClient
from synmich.core.immich import ImmichClient
from synmich.core.checkpoint import Checkpoint
from synmich.logging_setup import redact_secrets

log = logging.getLogger("synmich")

_STATS_LOCK = threading.Lock()

# Tolerance (seconds) when disambiguating same-named photos by capture date
# in external-library mode. Generous enough to absorb rounding / sub-second
# differences between Synology's capture time and Immich's dateTimeOriginal,
# tight enough that two genuinely different shots won't be confused.
_DATE_MATCH_TOLERANCE_S = 120

_ISO_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?"
)


def _iso_to_epoch(value: Optional[str]) -> Optional[float]:
    """Parse an Immich `dateTimeOriginal` into a UTC epoch.

    Hand-rolled rather than datetime.fromisoformat because Python 3.9/3.10
    reject offsets like `+00:00` combined with 2-digit fractional seconds
    (`...:48.41+00:00`), which is exactly the shape Immich returns.
    """
    if not value:
        return None
    m = _ISO_RE.match(value.strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(m.group(i)) for i in range(1, 7))
    tz = m.group(8)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        tz = tz[1:].replace(":", "")
        offset = timedelta(hours=int(tz[:2]), minutes=int(tz[2:4]))
        tzinfo = timezone(sign * offset)
    else:
        tzinfo = timezone.utc
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=tzinfo).timestamp()
    except ValueError:
        return None


def match_existing_asset(
    index: Dict[str, List[Tuple]],
    filename: str,
    capture_epoch: Optional[float],
    owner_name: Optional[str] = None,
    folder_path: Optional[str] = None,
) -> Optional[str]:
    """Find an Immich asset already holding this Synology photo.

    `index` is ImmichClient.build_filename_index() output:
    {filename.lower(): [(asset_id, dateTimeOriginal, libraryId, originalPath,
    localDateTime), ...]}.
    Plain 2-, 3- and 4-tuples from older indexes/tests are also accepted.

    A single same-named asset is taken as the match (filename is the strong
    key — e.g. nino's `2025-09-18_12-54-48_IMG_6054.HEIC` prefix is unique).
    When several assets share the filename, we disambiguate by capture date
    and require a hit within _DATE_MATCH_TOLERANCE_S; if none qualifies we
    return None so the caller uploads rather than risk linking the wrong shot.

    When more than one asset qualifies — e.g. the photo exists both as an
    external-library asset and as a leftover copy in the upload library from
    an earlier run — the external one (`libraryId` set) is preferred, so we
    link to the media kept external rather than to a re-uploaded duplicate.

    If multiple external-library assets still qualify (same filename and
    capture date in more than one external library), prefer the one whose
    originalPath contains the current Synology user's name as a path segment.

    `folder_path` is the item's Synology folder (e.g. `/PhotoLibrary/2026/05`).
    When given, a candidate whose originalPath ends with that folder plus the
    filename identifies the exact copy, even when capture dates don't help
    (same shot stored twice with differing or timezone-less EXIF times).
    """
    candidates = index.get(filename.lower())
    if not candidates:
        return None

    # Normalise to (asset_id, dateTimeOriginal, library_id, original_path).
    # library_id is None for upload-library assets and set for external ones.
    # The optional 5th element is Immich's `localDateTime` (wall-clock time
    # at the capture location, serialised with a `Z` suffix).
    norm = [
        (
            c[0],
            c[1] if len(c) > 1 else None,
            c[2] if len(c) > 2 else None,
            c[3] if len(c) > 3 else None,
            c[4] if len(c) > 4 else None,
        )
        for c in candidates
    ]

    if len(norm) == 1:
        return norm[0][0]

    if folder_path:
        def norm_path(path: str) -> str:
            return "/" + "/".join(p for p in re.split(r"[\\/]+", path) if p)

        suffix = norm_path(f"{folder_path}/{filename}")
        by_path = [
            c
            for c in norm
            if c[3] and norm_path(str(c[3])).lower().endswith(suffix.lower())
        ]
        if len(by_path) > 1:
            # Names differing only in case can live side by side in one
            # folder; the exact spelling then picks the right file.
            exact = [c for c in by_path if norm_path(str(c[3])).endswith(suffix)]
            if exact:
                by_path = exact
        if len(by_path) == 1:
            return by_path[0][0]
        by_path_ext = [c for c in by_path if c[2] is not None]
        if len(by_path_ext) == 1:
            return by_path_ext[0][0]

    # If exactly one external-library asset has this exact filename, prefer it
    # even when video metadata timestamps disagree. Some cameras/containers
    # expose video capture times in a different zone than Synology's album item
    # time; the exact filename is still stronger than leftover upload copies.
    external = [c for c in norm if c[2] is not None]
    if len(external) == 1:
        return external[0][0]

    if capture_epoch is None:
        return None

    owner = (owner_name or "").strip().lower()

    def owner_path_match(path: Optional[str]) -> bool:
        if not owner or not path:
            return False
        parts = [p.lower() for p in re.split(r"[\\/]+", str(path)) if p]
        return owner in parts

    # Keep every same-named asset whose capture date is within tolerance, then
    # prefer external assets. If date proximity ties, prefer the external path
    # that belongs to the current Synology user.
    qualifying = []  # (is_upload_copy, date_diff, not_owner_path, asset_id)
    for aid, dto, lib, path, local_dt in norm:
        # Synology Photos reports `time` as the local wall-clock time at the
        # capture location encoded as if it were UTC, while Immich's
        # dateTimeOriginal is true UTC. Compare against both dateTimeOriginal
        # and Immich's localDateTime (same "local as UTC" convention) so
        # photos taken outside UTC aren't off by their timezone offset.
        diffs = [
            abs(ep - capture_epoch)
            for ep in (_iso_to_epoch(dto), _iso_to_epoch(local_dt))
            if ep is not None
        ]
        if not diffs:
            continue
        diff = min(diffs)
        if diff <= _DATE_MATCH_TOLERANCE_S:
            qualifying.append(
                (lib is None, diff, not owner_path_match(path), aid)
            )
    if not qualifying:
        return None
    qualifying.sort(key=lambda q: (q[0], q[1], q[2]))
    return qualifying[0][3]


@dataclass
class MigrationStats:
    """Real-time statistics."""

    uploaded: int = 0
    download_seconds: float = 0.0
    upload_seconds: float = 0.0
    downloaded_bytes: int = 0
    duplicate: int = 0
    # External-library mode: photo already present in Immich (matched by
    # filename + capture date), so we linked the existing asset to the album
    # instead of re-uploading it.
    linked: int = 0
    failed: int = 0
    skipped: int = 0
    albums_done: int = 0
    albums_total: int = 0
    items_done: int = 0
    items_total: int = 0
    current_album: str = ""
    current_step: str = "starting"  # starting | albums | timeline | done
    last_messages: List[str] = field(default_factory=list)
    total_messages_logged: int = 0
    start_time: float = 0.0  # set when migration actually begins
    items_start_time: float = 0.0

    def begin_items(self, total: int) -> None:
        """Start a batch so its ETA is not based on time spent in older albums."""
        with _STATS_LOCK:
            self.items_total = total
            self.items_done = 0
            self.items_start_time = time.time()

    def items_elapsed_seconds(self) -> float:
        if self.items_start_time:
            return max(0.0, time.time() - self.items_start_time)
        return self.elapsed_seconds()

    def bump(self, attr: str, n: int = 1) -> None:
        """Thread-safe increment of a numeric counter."""
        with _STATS_LOCK:
            setattr(self, attr, getattr(self, attr) + n)

    def elapsed_seconds(self) -> float:
        """v1.0.3: elapsed time since migration start."""
        import time
        if self.start_time == 0.0:
            return 0.0
        return time.time() - self.start_time

    def eta_seconds(self) -> float:
        """v1.0.3: estimated time remaining in seconds."""
        if self.items_done == 0 or self.items_total == 0:
            return 0.0
        elapsed = self.items_elapsed_seconds()
        if elapsed < 1:
            return 0.0
        rate = self.items_done / elapsed
        if rate <= 0:
            return 0.0
        return (self.items_total - self.items_done) / rate

    def rate_per_minute(self) -> float:
        """v1.0.3: current processing rate in items per minute."""
        elapsed = self.items_elapsed_seconds()
        if elapsed < 1:
            return 0.0
        return self.items_done / elapsed * 60

    def log_message(self, msg: str) -> None:
        safe_msg = redact_secrets(msg)
        with _STATS_LOCK:
            self.last_messages.append(safe_msg)
            self.total_messages_logged += 1
            if len(self.last_messages) > 100:
                self.last_messages = self.last_messages[-100:]

    def snapshot_logs(self, limit: int = 80) -> List[str]:
        with _STATS_LOCK:
            return list(self.last_messages[-limit:])


@dataclass
class MigrationControl:
    """Live control (pause / stop)."""

    pause_event: threading.Event = field(
        default_factory=threading.Event
    )
    stop_requested: bool = False

    def __post_init__(self):
        self.pause_event.set()  # set = NOT paused

    def pause(self) -> None:
        self.pause_event.clear()

    def resume(self) -> None:
        self.pause_event.set()

    def is_paused(self) -> bool:
        return not self.pause_event.is_set()

    def stop(self) -> None:
        self.stop_requested = True
        self.pause_event.set()  # release paused threads

    def check(self) -> bool:
        """Block if paused, return False if stop requested."""
        self.pause_event.wait()
        return not self.stop_requested


@dataclass
class UserSession:
    """Session pour un user."""

    name: str
    syno: SynologyClient
    immich: ImmichClient
    syno_user_id: int
    immich_user_id: str
    output_dir_name: str = ""


_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_name(name: str) -> str:
    """Sanitize a folder/album component safely across POSIX and Windows."""
    bad = '\\/:*?"<>|'
    chars = []
    for c in str(name or ""):
        if c in bad:
            continue
        if c in "\r\n\t":
            chars.append(" ")
        elif c.isprintable():
            chars.append(c)
    cleaned = "".join(chars).strip(" .")
    cleaned = cleaned[:200].strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return "unnamed"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def safe_filename(name: str, fallback: str = "unnamed") -> str:
    """Sanitize a filename while preserving its extension and preventing traversal."""
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    p = Path(raw)
    ext = "".join(
        c for c in p.suffix
        if c not in '\\/:*?"<>|\r\n\t' and c.isprintable()
    )[:20]
    stem = safe_name(p.stem if ext else raw)
    if stem == "unnamed" and fallback != "unnamed":
        stem = safe_name(fallback)
    max_stem = max(1, 200 - len(ext))
    stem = stem[:max_stem].rstrip(" .") or "unnamed"
    return f"{stem}{ext}"


def album_key(owner_name: str, album: Dict[str, Any]) -> str:
    """Stable key identifying an album for selection and dedup.

    Uses the real `passphrase` when it exists (shared albums: stable and
    identical on the owner and recipient sides), otherwise a local key
    `local-<owner>-<id>` for personal, non-shared albums.

    The selector (ui.album_selector) and run_albums MUST use this same
    function, otherwise the keys saved in selected_albums would not match
    the ones tested at migration time.
    """
    return album.get("passphrase") or f"local-{owner_name}-{album['id']}"


def device_asset_id(uploader_name: str, syno_id: str) -> str:
    """Immich (deviceId, deviceAssetId) uniqueness key for an asset.

    Must be unique per Synology item. Using filename+size collided when
    two photos shared a generic name and the same byte size (screenshots,
    IMG_xxxx.HEIC): Immich returned the existing asset as a "duplicate"
    and that unrelated photo was added to the current album.
    """
    return f"{uploader_name}_synoid{syno_id}"


class Migrator:
    """Orchestrateur de migration."""

    def __init__(
        self,
        config: Dict[str, Any],
        sessions: List[UserSession],
        checkpoint: Checkpoint,
        stats: MigrationStats,
        control: MigrationControl,
        dry_run: bool = False,
        retry_failed_only: bool = False,
        sync_mode: bool = False,
    ):
        self.config = config
        self.sessions = sessions
        self.checkpoint = checkpoint
        self.stats = stats
        self.control = control
        self.dry_run = dry_run
        self.retry_failed_only = retry_failed_only
        self.sync_mode = sync_mode

        self.sessions_by_name: Dict[str, UserSession] = {
            s.name: s for s in sessions
        }
        self.syno_id_to_session: Dict[int, UserSession] = {
            s.syno_user_id: s for s in sessions
        }

        mig = config.get("migration", {})

        # Shared Space owner
        owner_name = mig.get("shared_space_owner", "")
        self.shared_owner: Optional[UserSession] = (
            self.sessions_by_name.get(owner_name)
            or (sessions[0] if sessions else None)
        )

        # Shared albums mode: link | duplicate | ignore
        # (the "how", for SHARED albums only)
        self.shared_albums_mode = mig.get(
            "shared_albums_mode", "link"
        )
        if self.shared_albums_mode not in (
            "link",
            "duplicate",
            "ignore",
        ):
            self.shared_albums_mode = "link"

        # Albums mode: all | select  (the "what": which albums to migrate)
        # Independent axis from shared_albums_mode. In select mode, only the
        # albums whose key (see album_key) is in selected_albums are
        # migrated; the include/exclude regex is then ignored (the
        # interactive selection wins).
        self.albums_mode = mig.get("albums_mode", "all")
        if self.albums_mode not in ("all", "select"):
            self.albums_mode = "all"
        self.selected_albums = set(
            mig.get("selected_albums", []) or []
        )

        self.include_shared_space = bool(
            mig.get("include_shared_space", True)
        )
        self.sync_metadata = bool(mig.get("sync_metadata", True))

        # Parallel mode
        exec_cfg = config.get("execution", {})
        if exec_cfg.get("mode") == "sequential":
            self.workers = 1
        else:
            self.workers = max(
                1, int(exec_cfg.get("workers", 4))
            )

        self.delete_after = bool(
            exec_cfg.get("delete_after_upload", True)
        )

        # External-library mode (v2.2.0). When the photos already live in
        # Immich via an *external library*, re-uploading them creates a second
        # copy in the upload library — Immich's content-checksum dedup can't
        # catch it because external assets carry a dummy path-based checksum
        # (immich-app/immich#7804). In this mode we instead match each Synology
        # photo to the existing asset by filename + capture date and just add
        # that asset to the album. Unmatched photos remain retryable failures
        # unless fallback uploads are explicitly enabled.
        self.external_library_mode = bool(
            mig.get("external_library_mode", False)
        )
        self.external_library_fallback_upload = bool(
            mig.get("external_library_fallback_upload", False)
        )
        # Lazily-built filename index per uploader (keyed by uploader name);
        # each Immich user sees a different set of assets, so indexes aren't
        # shared. Guarded because uploads run on a thread pool.
        self._asset_index: Dict[
            str, Dict[str, List[Tuple[str, Optional[str], Optional[str]]]]
        ] = {}
        self._asset_index_lock = threading.Lock()
        # Per-(uploader, filename) cache for the targeted fallback lookup we
        # run when the bulk index misses a name (the bulk scan can drop assets
        # at page boundaries). Caches negatives too, so a genuinely-absent
        # file is queried at most once.
        self._fallback_cache: Dict[
            Tuple[str, str], List[Tuple[str, Optional[str], Optional[str]]]
        ] = {}
        self._fallback_lock = threading.Lock()
        # Synology folder_id -> folder path, used to tell apart same-named
        # copies of a photo in external-library mode.
        self._folder_cache: Dict[Tuple[int, bool], Optional[str]] = {}
        self._folder_lock = threading.Lock()

        # Filters
        filters = config.get("filters", {})
        self.include_re = self._compile_re(
            filters.get("include_albums_regex", "")
        )
        self.exclude_re = self._compile_re(
            filters.get("exclude_albums_regex", "")
        )
        self.include_videos = bool(
            filters.get("include_videos", True)
        )
        self.min_ts = self._parse_date_bound(filters.get("min_date", ""), end=False)
        self.max_ts = self._parse_date_bound(filters.get("max_date", ""), end=True)

        # Work dir
        self.work_dir = Path(
            config.get("paths", {}).get(
                "work_dir", "./synmich_backup"
            )
        )

        # Defaults
        for s in self.sessions:
            s.output_dir_name = safe_name(s.name).lower()

    @staticmethod
    def _compile_re(pattern: str):
        if not pattern:
            return None
        try:
            return re.compile(pattern, re.IGNORECASE)
        except re.error:
            return None

    @staticmethod
    def _parse_date_bound(value: str, end: bool) -> Optional[float]:
        """Parse a YYYY-MM-DD (or datetime) filter into a unix timestamp."""
        if not value:
            return None
        value = str(value).strip()
        try:
            from datetime import datetime, timezone
            for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(value, fmt)
                    break
                except ValueError:
                    dt = None
            else:
                return None
            if end and fmt == "%Y-%m-%d":
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return None

    def _item_timestamp(self, item: Dict[str, Any]) -> Optional[float]:
        raw = item.get("time") or item.get("indexed_time")
        if raw is None:
            return None
        try:
            ts = float(raw)
        except (TypeError, ValueError):
            return None
        # Synology sometimes reports milliseconds.
        if ts > 1e12:
            ts = ts / 1000.0
        return ts

    def _in_date_range(self, item: Dict[str, Any]) -> bool:
        if self.min_ts is None and self.max_ts is None:
            return True
        ts = self._item_timestamp(item)
        if ts is None:
            return True
        if self.min_ts is not None and ts < self.min_ts:
            return False
        if self.max_ts is not None and ts > self.max_ts:
            return False
        return True

    def _log(self, msg: str) -> None:
        log.info(msg)
        self.stats.log_message(msg)

    def _filter_album(self, name: str) -> bool:
        # In select mode the selection (applied in run_albums) wins:
        # we don't additionally apply the include/exclude regex.
        if self.albums_mode == "select":
            return True
        if (
            self.exclude_re
            and self.exclude_re.search(name)
        ):
            return False
        if self.include_re and not self.include_re.search(
            name
        ):
            return False
        return True

    def _determine_uploader(
        self, owner_user_id: int
    ) -> Optional[UserSession]:
        if owner_user_id == 0:
            return self.shared_owner
        return self.syno_id_to_session.get(owner_user_id)

    def _get_asset_index(
        self, uploader: UserSession
    ) -> Dict[str, List[Tuple[str, Optional[str], Optional[str]]]]:
        """Return (building once) the filename index for an uploader.

        Built lazily and cached per uploader. The build is done under a lock
        so that, when the worker pool first hits external-library mode, we
        scan each user's library once instead of N times in parallel.
        """
        with self._asset_index_lock:
            idx = self._asset_index.get(uploader.name)
            if idx is not None:
                return idx
            self._log(
                f"🔎 Indexing existing Immich assets for "
                f"{uploader.name} (external-library mode)…"
            )
            try:
                idx = uploader.immich.build_filename_index()
            except Exception as e:
                self._log(
                    f"⚠ Could not index Immich assets for "
                    f"{uploader.name}: {e} — checking filenames individually"
                )
                idx = {}
            self._asset_index[uploader.name] = idx
            total = sum(len(v) for v in idx.values())
            self._log(
                f"   {total} existing asset(s) across "
                f"{len(idx)} filename(s)"
            )
            return idx

    def _lookup_by_filename(
        self, uploader: UserSession, filename: str
    ) -> List[Tuple[str, Optional[str], Optional[str], Optional[str]]]:
        """Targeted exact-name lookup, used when the bulk index misses.

        Result (including the empty list) is cached per (uploader, filename)
        so a name is queried against Immich at most once per run.
        """
        if not filename:
            return []
        key = (uploader.name, filename.lower())
        with self._fallback_lock:
            cached = self._fallback_cache.get(key)
        if cached is not None:
            return cached
        try:
            candidates = uploader.immich.find_assets_by_filename(
                filename
            )
        except Exception as e:
            log.exception(
                "Fallback lookup failed for %r", filename
            )
            self._log(
                f"⚠ Fallback lookup failed for {filename}: {e}"
            )
            candidates = []
        with self._fallback_lock:
            self._fallback_cache[key] = candidates
        return candidates

    def _folder_path(
        self, syno: SynologyClient, item: Dict[str, Any]
    ) -> Optional[str]:
        """Resolve (and cache) the Synology folder path of an item."""
        folder_id = item.get("folder_id")
        if folder_id is None:
            return None
        team = item.get("owner_user_id") == 0
        key = (int(folder_id), team)
        with self._folder_lock:
            if key in self._folder_cache:
                return self._folder_cache[key]
        try:
            path = syno.get_folder_path(int(folder_id), team=team)
        except Exception as e:
            log.debug("Folder lookup failed for %s: %s", folder_id, e)
            path = None
        with self._folder_lock:
            self._folder_cache[key] = path
        return path

    def _upload_asset(self, uploader: UserSession, filepath: Path, **kwargs):
        started = time.perf_counter()
        try:
            return uploader.immich.upload_asset(filepath, **kwargs)
        finally:
            self.stats.bump("upload_seconds", time.perf_counter() - started)

    def _process_one_asset(
        self,
        item: Dict[str, Any],
        folder: Path,
        uploader: UserSession,
        source: Optional[UserSession] = None,
        scope_key: str = "",
    ) -> Tuple[Optional[str], str]:
        """Returns (immich_asset_id or None, uploader_name)."""

        if not self.control.check():
            return None, uploader.name

        syno_id = str(item["id"])
        item_filename = item.get("filename", "")

        # Already uploaded?
        existing = self.checkpoint.is_uploaded(
            uploader.name, syno_id
        )
        if existing:
            return existing, uploader.name

        # Video filter — note that "live" type is an iPhone Live Photo
        # (HEIC photo + small associated video), NOT a regular video.
        # We only filter actual "video" type.
        if not self.include_videos and item.get("type") == "video":
            self._log(
                f"⏭ Video skipped (include_videos=false): "
                f"{item.get('filename')}"
            )
            self.stats.bump("skipped")
            return None, uploader.name

        if not self._in_date_range(item):
            self.stats.bump("skipped")
            return None, uploader.name

        # Dry-run: just log what would be done
        if self.dry_run:
            verb = (
                ("link-or-upload" if self.external_library_fallback_upload else "link-only")
                if self.external_library_mode
                else "download+upload"
            )
            self._log(
                f"  [DRY] Would {verb} "
                f"{item.get('filename')} (owner={uploader.name})"
            )
            self.stats.bump("uploaded")
            return f"dry-run-{syno_id}", uploader.name

        # External-library mode: if the photo already exists in Immich (it's
        # served from an external library), link that asset to the album
        # instead of downloading and re-uploading a duplicate copy.
        if self.external_library_mode:
            index = self._get_asset_index(uploader)
            filename = item.get("filename", "")
            capture = self._item_timestamp(item)
            existing_id = match_existing_asset(
                index, filename, capture, owner_name=uploader.name
            )
            if existing_id is None:
                # Bulk index miss isn't proof the asset is absent — the
                # full-library scan can drop rows at page boundaries. Confirm
                # with a targeted exact-name query before deciding to upload a
                # duplicate.
                candidates = self._lookup_by_filename(
                    uploader, filename
                )
                if candidates:
                    existing_id = match_existing_asset(
                        {filename.lower(): candidates},
                        filename,
                        capture,
                        owner_name=uploader.name,
                    )
            if existing_id is None:
                # Several same-named copies and the capture date can't tell
                # them apart: use the item's Synology folder path instead.
                candidates = list(index.get(filename.lower()) or [])
                for c in self._lookup_by_filename(uploader, filename):
                    if all(c[0] != x[0] for x in candidates):
                        candidates.append(c)
                if len(candidates) > 1:
                    syno_folder = self._folder_path(
                        (source or uploader).syno, item
                    )
                    if syno_folder:
                        existing_id = match_existing_asset(
                            {filename.lower(): candidates},
                            filename,
                            capture,
                            owner_name=uploader.name,
                            folder_path=syno_folder,
                        )
            if existing_id:
                self.checkpoint.mark_linked(
                    uploader.name, syno_id, existing_id,
                    filename=item_filename, scope_key=scope_key,
                )
                self.stats.bump("linked")
                self._log(f"🔗 Linked (external): {filename}")
                return existing_id, uploader.name
            if not self.external_library_fallback_upload:
                self.checkpoint.mark_failed(
                    uploader.name, syno_id, error="external_match_not_found",
                    filename=item_filename, scope_key=scope_key,
                )
                self.stats.bump("failed")
                self._log(
                    f"✖ No confident external match for {filename} (syno_id={syno_id}) — "
                    "not uploaded; check library scan/access and capture dates, then retry. "
                    "Set migration.external_library_fallback_upload=true to allow uploads."
                )
                return None, uploader.name
            self._log(
                f"↑ No external match for {filename} — "
                f"uploading"
            )

        # Download
        if not self.control.check():
            return None, uploader.name

        motion_path: Optional[Path] = None
        # Album IDs belong to the account that listed the album. Keep that
        # authenticated source while uploading to the contributor's Immich
        # account. Separate contributors' local files (their IDs can overlap).
        downloader = (source or uploader).syno
        if source is not None:
            folder = folder / safe_name(uploader.name)
        started = time.perf_counter()
        try:
            if item.get("type") == "live":
                filepath, motion_path = downloader.download_live_photo(item, folder)
            else:
                filepath = downloader.download(item, folder)
        finally:
            self.stats.bump("download_seconds", time.perf_counter() - started)
        self.stats.bump("downloaded_bytes", sum(
            path.stat().st_size for path in (filepath, motion_path) if path
        ))
        if not filepath:
            self.checkpoint.mark_failed(
                uploader.name, syno_id, error="download_failed",
                filename=item_filename, scope_key=scope_key,
            )
            self.stats.bump("failed")
            self._log(
                f"✖ download failed: {item.get('filename')} "
                f"(syno_id={syno_id})"
            )
            return None, uploader.name

        if item.get("type") == "live" and motion_path is None:
            self.checkpoint.mark_failed(
                uploader.name, syno_id, error="live_photo_motion_missing",
                filename=item_filename, scope_key=scope_key,
            )
            self.stats.bump("failed")
            self._log(
                f"✖ {item.get('filename')}: Live Photo motion missing or invalid — "
                "kept for retry; not marked complete as a still image"
            )
            return None, uploader.name

        # Check size limit
        max_mb = (
            self.config.get("filters", {})
            .get("max_file_size_mb", 0)
        )
        if max_mb and filepath.stat().st_size > (
            max_mb * 1024 * 1024
        ):
            for local_path in (filepath, motion_path):
                if local_path:
                    try:
                        local_path.unlink()
                    except Exception:
                        pass
            self.stats.bump("skipped")
            return None, uploader.name

        # Upload
        if not self.control.check():
            return None, uploader.name

        created_at = self._item_timestamp(item)

        live_photo_video_id = None
        if motion_path:
            motion_name = f"{Path(item['filename']).stem}.MOV"
            live_photo_video_id, _, motion_err = (
                self._upload_asset(
                    uploader, motion_path,
                    device_id=f"synology-{uploader.name}",
                    device_asset_id=device_asset_id(
                        uploader.name, f"{syno_id}_motion"
                    ),
                    file_created_at=created_at,
                    original_filename=motion_name,
                    visibility="hidden",
                    expected_type="VIDEO",
                )
            )
            if not live_photo_video_id:
                self._log(
                    f"⚠ {item.get('filename')}: motion upload failed "
                    f"({motion_err}) — kept for retry"
                )
                self.checkpoint.mark_failed(
                    uploader.name, syno_id, error=motion_err or "motion_upload_failed",
                    filename=item_filename, scope_key=scope_key,
                )
                self.stats.bump("failed")
                return None, uploader.name

        original_filename = item["filename"]
        if motion_path and Path(original_filename).suffix.lower() in {".mov", ".mp4", ".m4v"}:
            original_filename = filepath.name
            if original_filename.startswith(f"{syno_id}_"):
                original_filename = original_filename[len(syno_id) + 1:]

        additional = item.get("additional") or {}
        syno_desc = (additional.get("description") or "").strip() if self.sync_metadata else ""
        raw_rating = additional.get("rating", item.get("rating", 0))
        syno_fav = bool(
            self.sync_metadata
            and (
                item.get("favorite")
                or additional.get("favorite")
                or (isinstance(raw_rating, (int, float)) and raw_rating >= 4)
            )
        )

        asset_id, was_dup, err = self._upload_asset(
            uploader, filepath,
            device_id=f"synology-{uploader.name}",
            device_asset_id=device_asset_id(uploader.name, syno_id),
            file_created_at=created_at,
            is_favorite=syno_fav,
            original_filename=original_filename,
            live_photo_video_id=live_photo_video_id,
        )

        if asset_id and self.sync_metadata and (syno_desc or syno_fav):
            uploader.immich.update_asset(
                asset_id,
                description=syno_desc or None,
                is_favorite=syno_fav if syno_fav else None,
            )

        if self.delete_after and asset_id:
            for local_path in (filepath, motion_path):
                if local_path:
                    try:
                        local_path.unlink()
                    except Exception:
                        pass

        if asset_id:
            self.checkpoint.mark_uploaded(
                uploader.name, syno_id, asset_id,
                was_duplicate=was_dup,
                filename=original_filename,
                scope_key=scope_key,
            )
            if was_dup:
                self.stats.bump("duplicate")
                log.info(
                    "Duplicate (already in Immich): %s (user=%s, syno_id=%s, immich_id=%s)",
                    original_filename,
                    uploader.name,
                    syno_id,
                    asset_id,
                )
            else:
                self.stats.bump("uploaded")
        else:
            self.checkpoint.mark_failed(
                uploader.name, syno_id, error=err or "upload_failed",
                filename=original_filename,
                scope_key=scope_key,
            )
            self.stats.bump("failed")
            if err:
                self._log(
                    f"✖ {item.get('filename')}: {err}"
                )

        return asset_id, uploader.name

    def _process_album(
        self, album: Dict[str, Any]
    ) -> None:
        """Migrate a single album."""

        if not self.control.check():
            return

        name = album["name"]
        sharing = (
            album.get("additional", {}).get(
                "sharing_info", {}
            )
            or {}
        )
        # v1.0.3: Synology returns sharing.owner.id=-1 for non-shared
        # personal albums of non-admin users. Fall back to album.owner_user_id
        # whenever sharing.owner.id is missing OR <= 0 (invalid).
        _shared_oid = sharing.get("owner", {}).get("id")
        owner_syno_id = (
            _shared_oid
            if _shared_oid is not None and _shared_oid > 0
            else album.get("owner_user_id")
        )
        if owner_syno_id == 0:
            owner_guess = self.shared_owner
        else:
            owner_guess = self.syno_id_to_session.get(owner_syno_id)
        owner_name = owner_guess.name if owner_guess else ""
        passphrase = album_key(owner_name, album) if owner_name else (
            album.get("passphrase") or f"local-{album['id']}"
        )
        legacy_key = album.get("passphrase") or f"local-{album['id']}"

        # Filters
        if not self._filter_album(name):
            self._log(f"⏭ Filtered: {name}")
            return

        # Already done? Accept the legacy local-<id> key so resumed runs
        # after this fix don't re-migrate albums marked done by older builds.
        already_done = self.checkpoint.is_album_done(passphrase) or (
            legacy_key != passphrase and self.checkpoint.is_album_done(legacy_key)
        )
        if self.sync_mode:
            already_done = False
        elif self.retry_failed_only:
            if not self.checkpoint.has_failed_items(source="synology"):
                return
            try:
                probe_items = owner_guess.syno.list_items(album_id=album["id"]) if owner_guess else []
            except Exception as e:
                self._log(f"✖ Check failed items in '{name}': {e}")
                return
            if not self.checkpoint.has_failed_items([str(it["id"]) for it in probe_items]):
                return
            already_done = False
            self._log(f"↻ Retry failed only — album: {name}")
        elif already_done and owner_guess and self.checkpoint.has_failed_items():
            # Older versions marked albums done despite failed downloads.
            # Reopen only albums containing unresolved failures, without
            # forcing users to reset all of their migration progress.
            try:
                album_items = owner_guess.syno.list_items(album_id=album["id"])
            except Exception as e:
                self._log(f"✖ Check failed items in '{name}': {e}")
                return
            if self.checkpoint.has_failed_items([str(it["id"]) for it in album_items]):
                already_done = False
                self._log(f"↻ Retrying failed items in previously completed album: {name}")
        if already_done:
            self._log(f"⏭ Already done: {name}")
            self.stats.albums_done += 1
            return

        is_shared = bool(album.get("shared")) or bool(
            sharing.get("permission")
        )

        # Shared albums handling based on mode
        if is_shared:
            if self.shared_albums_mode == "ignore":
                self._log(
                    f"⏭ Shared album ignored "
                    f"(mode=ignore): {name}"
                )
                self.checkpoint.mark_album_done(passphrase)
                self.stats.albums_done += 1
                return
            if self.shared_albums_mode == "duplicate":
                # Each user who can see this shared album gets
                # their own separate copy, containing only the
                # photos they own.
                self._process_album_duplicate(
                    album, name, passphrase, sharing
                )
                return
            # else: link mode (default) - falls through

        if owner_syno_id == 0:
            owner = self.shared_owner
        else:
            owner = self.syno_id_to_session.get(
                owner_syno_id
            )

        if not owner:
            self._log(
                f"⚠ Skipping album \"{name}\": its owner (Synology user "
                f"id {owner_syno_id}) isn't part of this migration. "
                f"Add that user to your config to migrate this album."
            )
            return

        failures_before = self.stats.failed
        self.stats.current_album = name
        self._log(f"📂 Album: {name} (owner: {owner.name})")

        # Dry-run: skip Immich operations
        if self.dry_run:
            try:
                items = owner.syno.list_items(
                    album_id=album["id"]
                )
            except Exception as e:
                self._log(f"✖ List items '{name}': {e}")
                return
            self._log(
                f"  [DRY] Would create album with "
                f"{len(items)} items, share with "
                f"{len(sharing.get('permission', []))} users"
            )
            self.stats.items_total = len(items)
            self.stats.items_done = len(items)
            self.stats.bump("uploaded", len(items))
            self.stats.albums_done += 1
            return

        # Create album in Immich
        try:
            immich_album_id = (
                owner.immich.create_album(name)
            )
        except Exception as e:
            self._log(f"✖ Create album '{name}': {e}")
            return

        # Share per Syno permissions (only in link mode)
        if is_shared and self.shared_albums_mode == "link":
            self._share_album(
                owner,
                immich_album_id,
                sharing.get("permission", []),
            )

        # List items
        try:
            items = owner.syno.list_items(
                album_id=album["id"]
            )
        except Exception as e:
            self._log(f"✖ List items '{name}': {e}")
            return

        if not items:
            self.checkpoint.mark_album_done(passphrase)
            self.checkpoint.save()
            self.stats.albums_done += 1
            return

        # Process items (parallel or sequential)
        uploaded_by_uploader: Dict[str, List[str]] = {}
        folder = (
            self.work_dir
            / owner.output_dir_name
            / safe_name(name)
        )

        if self.retry_failed_only:
            failed_ids = self.checkpoint.failed_item_ids(source="synology")
            items = [it for it in items if str(it["id"]) in failed_ids]
            if not items:
                return

        self.stats.begin_items(len(items))

        if self.workers <= 1:
            self._process_items_sequential(
                items, folder, uploaded_by_uploader, source=owner, scope_key=passphrase
            )
        else:
            self._process_items_parallel(
                items, folder, uploaded_by_uploader, source=owner, scope_key=passphrase
            )

        if not self.control.check():
            self.checkpoint.save()
            return

        # Add to album per uploader (with their own API key), batched in chunks
        # of 500 to avoid oversized HTTP bodies.
        # v1.0.2: if a user's API key gets `no_permission` on some
        # assets (race condition in parallel attribution), retry the
        # failed adds using the album OWNER's key. The owner has full
        # admin rights on the shared album and can add any visible asset.
        album_add_failures = 0
        for uploader_name, ids in uploaded_by_uploader.items():
            if not ids:
                continue
            uploader = self.sessions_by_name.get(
                uploader_name
            )
            if not uploader:
                continue
            ok_total, fail_total = 0, 0
            recovered_total = 0
            for i in range(0, len(ids), 500):
                batch = ids[i : i + 500]
                ok, fail = uploader.immich.add_assets_to_album(
                    immich_album_id, batch
                )
                if fail > 0 and uploader.name != owner.name:
                    retry_ok, retry_fail = (
                        owner.immich.add_assets_to_album(
                            immich_album_id, batch
                        )
                    )
                    if retry_ok > 0:
                        recovered_total += retry_ok
                        ok_total += ok + retry_ok
                        fail_total += retry_fail
                    else:
                        ok_total += ok
                        fail_total += fail
                else:
                    ok_total += ok
                    fail_total += fail
            album_add_failures += fail_total
            if recovered_total > 0:
                self._log(
                    f"   {uploader_name}: {ok_total - recovered_total} added, "
                    f"{recovered_total} recovered via owner retry"
                    + (f", {fail_total} failed" if fail_total else "")
                )
            else:
                self._log(
                    f"   {uploader_name}: {ok_total} added"
                    + (f", {fail_total} failed" if fail_total else "")
                )

        if self.stats.failed == failures_before and album_add_failures == 0:
            self.checkpoint.mark_album_done(passphrase)
            self.stats.albums_done += 1
        else:
            self._log(f"⚠ Album '{name}' incomplete — failed items will be retried")
        self.checkpoint.save()

    def _process_album_duplicate(
        self,
        album: Dict[str, Any],
        name: str,
        passphrase: str,
        sharing: Dict[str, Any],
    ) -> None:
        """Create separate album copies, one per user that
        can see this shared album. Each user only gets the
        photos they own."""
        failures_before = self.stats.failed
        self.stats.current_album = name
        self._log(
            f"📂 Album (duplicate mode): {name}"
        )

        # Identify which users can see this album
        # v1.0.3: same fix as above for the second occurrence.
        _shared_oid = sharing.get("owner", {}).get("id")
        owner_syno_id = (
            _shared_oid
            if _shared_oid is not None and _shared_oid > 0
            else album.get("owner_user_id")
        )
        visible_user_ids = {owner_syno_id} if owner_syno_id is not None else set()
        for p in sharing.get("permission", []) or []:
            uid = p.get("db_id")
            if uid is not None and uid in self.syno_id_to_session:
                visible_user_ids.add(uid)
            else:
                syno_name = (p.get("name") or "").lower()
                if syno_name:
                    for s in self.sessions:
                        if s.name.lower() == syno_name:
                            visible_user_ids.add(s.syno_user_id)
                            break
                elif uid is not None:
                    visible_user_ids.add(uid)

        # Choose an owner to list items (any owner that can see)
        list_owner = self.syno_id_to_session.get(owner_syno_id)
        if not list_owner and owner_syno_id == 0:
            list_owner = self.shared_owner
        if not list_owner:
            self._log(
                f"⚠ {name}: no session to list items"
            )
            return

        if self.dry_run:
            try:
                items = list_owner.syno.list_items(
                    album_id=album["id"]
                )
            except Exception as e:
                self._log(f"✖ List items '{name}': {e}")
                return
            for user_id in visible_user_ids:
                user_items = [
                    it for it in items
                    if it.get("owner_user_id") == user_id
                ]
                user_session = (
                    self.syno_id_to_session.get(user_id)
                    or (self.shared_owner if user_id == 0 else None)
                )
                if user_session:
                    self._log(
                        f"  [DRY] Would create album "
                        f"'{name}' for {user_session.name} "
                        f"with {len(user_items)} items"
                    )
            self.stats.albums_done += 1
            return

        # List items once
        try:
            items = list_owner.syno.list_items(
                album_id=album["id"]
            )
        except Exception as e:
            self._log(f"✖ List items '{name}': {e}")
            return

        # For each visible user, create their own album
        # with only their own photos
        had_album_error = False
        for user_id in visible_user_ids:
            user_session = (
                self.syno_id_to_session.get(user_id)
                or (self.shared_owner if user_id == 0 else None)
            )
            if not user_session:
                continue

            user_items = [
                it for it in items
                if it.get("owner_user_id") == user_id
            ]
            if not user_items:
                continue

            try:
                user_album_id = (
                    user_session.immich.create_album(name)
                )
            except Exception as e:
                had_album_error = True
                self._log(
                    f"✖ Create album '{name}' for "
                    f"{user_session.name}: {e}"
                )
                continue

            self._log(
                f"   📂 {user_session.name}: "
                f"{len(user_items)} items"
            )

            uploaded_by_uploader: Dict[str, List[str]] = {}
            folder = (
                self.work_dir
                / user_session.output_dir_name
                / safe_name(name)
            )

            if self.retry_failed_only:
                failed_ids = self.checkpoint.failed_item_ids(
                    source="synology", user=user_session.name
                )
                user_items = [it for it in user_items if str(it["id"]) in failed_ids]
                if not user_items:
                    continue

            self.stats.begin_items(len(user_items))

            if self.workers <= 1:
                self._process_items_sequential(
                    user_items, folder, uploaded_by_uploader, source=list_owner, scope_key=passphrase
                )
            else:
                self._process_items_parallel(
                    user_items, folder, uploaded_by_uploader, source=list_owner, scope_key=passphrase
                )

            if not self.control.check():
                self.checkpoint.save()
                return

            ids = uploaded_by_uploader.get(
                user_session.name, []
            )
            if ids:
                ok_total, fail_total = 0, 0
                for i in range(0, len(ids), 500):
                    ok, fail = user_session.immich.add_assets_to_album(
                        user_album_id, ids[i : i + 500]
                    )
                    ok_total += ok
                    fail_total += fail
                if fail_total > 0:
                    had_album_error = True
                self._log(
                    f"     ✓ {ok_total} added"
                    + (f", {fail_total} failed" if fail_total else "")
                )

        if self.stats.failed == failures_before and not had_album_error:
            self.checkpoint.mark_album_done(passphrase)
            self.stats.albums_done += 1
        else:
            self._log(f"⚠ Album '{name}' incomplete — failed items will be retried")
        self.checkpoint.save()

    def _share_album(
        self,
        owner: UserSession,
        album_id: str,
        permissions: List[Dict[str, Any]],
    ) -> None:
        """Share an album with the listed users."""

        default_role = self.config.get(
            "migration", {}
        ).get("share_role", "editor")

        # Map Synology db_id → user
        # Note: Syno db_id != syno_user_id Photos.
        # Try by db_id, fallback by name.
        for p in permissions:
            db_id = p.get("db_id")
            syno_name = p.get("name")
            role_syno = p.get("role", "view")
            role_immich = (
                "editor"
                if role_syno == "upload"
                else default_role
            )

            target: Optional[UserSession] = None

            # 1) Match by db_id (sometimes = syno_user_id)
            if db_id is not None:
                target = self.syno_id_to_session.get(db_id)

            # 2) Match by name
            if not target and syno_name:
                for s in self.sessions:
                    if s.name.lower() == syno_name.lower():
                        target = s
                        break

            if not target:
                who = syno_name or f"Synology user (db_id={db_id})"
                self._log(
                    f"   ⚠ Shared on Synology with \"{who}\", who isn't "
                    f"part of this migration — the album won't be shared "
                    f"with them in Immich. Add them as a user in your "
                    f"config to replicate the share."
                )
                continue

            ok = owner.immich.share_album(
                album_id,
                target.immich_user_id,
                role=role_immich,
            )
            if ok:
                self._log(
                    f"   🤝 Shared with {target.name} "
                    f"({role_immich})"
                )

    def _process_items_sequential(
        self,
        items: List[Dict[str, Any]],
        folder: Path,
        uploaded_by_uploader: Dict[str, List[str]],
        source: Optional[UserSession] = None,
        scope_key: str = "",
    ) -> None:
        for item in items:
            if not self.control.check():
                return
            uploader = self._determine_uploader(
                item.get("owner_user_id")
            )
            if not uploader:
                continue
            asset_id, name = self._process_one_asset(
                item, folder, uploader, source=source, scope_key=scope_key
            )
            if asset_id:
                uploaded_by_uploader.setdefault(
                    name, []
                ).append(asset_id)
            self.stats.items_done += 1
            if self.stats.items_done % 25 == 0:
                self.checkpoint.save()

    def _process_items_parallel(
        self,
        items: List[Dict[str, Any]],
        folder: Path,
        uploaded_by_uploader: Dict[str, List[str]],
        source: Optional[UserSession] = None,
        scope_key: str = "",
    ) -> None:
        max_in_flight = max(self.workers * 4, 8)
        ex = ThreadPoolExecutor(max_workers=self.workers)
        in_flight: Dict[Any, Tuple[Dict[str, Any], UserSession]] = {}
        idx = 0
        try:
            while idx < len(items) or in_flight:
                while idx < len(items) and len(in_flight) < max_in_flight:
                    if not self.control.check():
                        break
                    item = items[idx]
                    idx += 1
                    uploader = self._determine_uploader(item.get("owner_user_id"))
                    if not uploader:
                        continue
                    fut = ex.submit(
                        self._process_one_asset,
                        item,
                        folder,
                        uploader,
                        source=source,
                        scope_key=scope_key,
                    )
                    in_flight[fut] = (item, uploader)

                if not in_flight:
                    break

                done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done:
                    item, uploader = in_flight.pop(fut)
                    try:
                        asset_id, name = fut.result()
                    except Exception as e:
                        asset_id, name = None, uploader.name
                        err_text = redact_secrets(str(e))
                        self._log(f"✖ {item.get('filename')}: {err_text}")
                        self.checkpoint.mark_failed(
                            uploader.name,
                            str(item.get("id", "")),
                            error=err_text,
                            filename=item.get("filename", ""),
                            scope_key=scope_key,
                        )
                        self.stats.bump("failed")
                    if asset_id:
                        uploaded_by_uploader.setdefault(name, []).append(asset_id)
                    if not self.control.stop_requested or asset_id is not None:
                        self.stats.items_done += 1
                    if self.stats.items_done % 25 == 0:
                        self.checkpoint.save()

                if self.control.stop_requested:
                    for pending_fut in list(in_flight.keys()):
                        pending_fut.cancel()
                    break
        except KeyboardInterrupt:
            self.control.stop()
            raise
        finally:
            ex.shutdown(wait=True, cancel_futures=True)

    def run_albums(self) -> None:
        """Migrate all albums."""

        self.stats.current_step = "albums"

        # Collect unique albums by passphrase
        seen = set()
        all_albums = []
        excluded_shared = 0  # shared albums not selected (select mode)
        timeline_off = not self.config.get("migration", {}).get(
            "include_timeline", True
        )
        for session in self.sessions:
            try:
                albums = session.syno.list_albums()
            except Exception as e:
                self._log(
                    f"✖ list_albums {session.name}: {e}"
                )
                continue
            self._log(
                f"📚 {session.name}: {len(albums)} albums"
            )
            for a in albums:
                pp = album_key(session.name, a)
                if pp in seen:
                    continue
                seen.add(pp)
                # Select mode: keep only the chosen albums.
                if (
                    self.albums_mode == "select"
                    and pp not in self.selected_albums
                ):
                    # A SHARED album not selected + timeline OFF => some
                    # contributor photos won't be migrated anywhere. Count
                    # them for a single summary line (see below).
                    if timeline_off:
                        sharing = (
                            a.get("additional", {}).get(
                                "sharing_info", {}
                            )
                            or {}
                        )
                        if bool(a.get("shared")) or bool(
                            sharing.get("permission")
                        ):
                            excluded_shared += 1
                    continue
                all_albums.append(a)

        self.stats.albums_total = len(all_albums)
        if self.albums_mode == "select":
            self._log(
                f"📚 Select mode: {len(all_albums)} album(s) "
                f"selected to migrate"
            )
            if excluded_shared:
                self._log(
                    f"⚠ {excluded_shared} shared album(s) not selected: "
                    f"their photos will not be migrated "
                    f"(timeline disabled)"
                )
        else:
            self._log(
                f"📚 Unique albums total: {len(all_albums)}"
            )

        for album in all_albums:
            if not self.control.check():
                break
            try:
                self._process_album(album)
            except Exception as e:
                self._log(
                    f"✖ Album '{album.get('name')}': {e}"
                )

        self.checkpoint.save()

    def run_timeline(self) -> None:
        """Migrate the timeline of each user."""

        self.stats.current_step = "timeline"

        for session in self.sessions:
            if not self.control.check():
                break

            if self.sync_mode:
                already_done = False
                reopening = False
            elif self.retry_failed_only:
                failed_ids = self.checkpoint.failed_item_ids(
                    source="synology", user=session.name
                )
                if not failed_ids:
                    continue
                reopening = True
                already_done = False
            else:
                already_done = self.checkpoint.is_timeline_done(session.name)
                reopening = already_done and self.checkpoint.has_failed_items(
                    user=session.name
                )
                if already_done and not reopening:
                    self._log(
                        f"⏭ Timeline {session.name} already done"
                    )
                    continue

            failures_before = self.stats.failed
            self.stats.current_album = (
                f"Timeline — {session.name}"
            )
            if not reopening:
                self._log(
                    f"🕐 Timeline {session.name}..."
                )

            try:
                items = session.syno.list_items()
            except Exception as e:
                self._log(
                    f"✖ Timeline {session.name}: {e}"
                )
                continue

            if self.retry_failed_only:
                failed_ids = self.checkpoint.failed_item_ids(
                    source="synology", user=session.name
                )
                items = [it for it in items if str(it["id"]) in failed_ids]
                if not items:
                    continue
                self._log(
                    f"↻ Retry failed only — timeline {session.name}: {len(items)} item(s)"
                )
            elif reopening:
                if not self.checkpoint.has_failed_items(
                    [str(it["id"]) for it in items], user=session.name
                ):
                    self._log(
                        f"⏭ Timeline {session.name} already done"
                    )
                    continue
                self._log(
                    f"↻ Retrying failed items in previously completed "
                    f"timeline: {session.name}"
                )

            self.stats.begin_items(len(items))
            self._log(
                f"   📸 {len(items)} items"
            )

            folder = (
                self.work_dir
                / session.output_dir_name
                / "_timeline"
            )

            uploaded_by_uploader: Dict[
                str, List[str]
            ] = {}

            if self.workers <= 1:
                self._process_items_sequential(
                    items, folder, uploaded_by_uploader, scope_key=f"timeline:{session.name}"
                )
            else:
                self._process_items_parallel(
                    items, folder, uploaded_by_uploader, scope_key=f"timeline:{session.name}"
                )

            if not self.control.check():
                self.checkpoint.save()
                return

            if self.stats.failed == failures_before:
                self.checkpoint.mark_timeline_done(
                    session.name
                )
            else:
                self.checkpoint.clear_timeline_done(
                    session.name
                )
                self._log(
                    f"⚠ Timeline '{session.name}' incomplete — "
                    f"failed items will be retried"
                )
            self.checkpoint.save()

    def run_shared_space(self) -> None:
        """Migrate Synology Shared Space (FotoTeam) items.

        `include_shared_space` was stored by the wizard but never used:
        items only live in the team library (not in a personal album or
        timeline) were skipped. Photos already uploaded via an album are
        skipped by the checkpoint.
        """
        if not self.include_shared_space:
            return
        owner = self.shared_owner
        if not owner:
            self._log("⚠ Shared Space: no owner session configured, skipping")
            return
        if self.sync_mode:
            already_done = False
            reopening = False
        elif self.retry_failed_only:
            failed_ids = self.checkpoint.failed_item_ids(source="synology")
            if not failed_ids:
                return
            already_done = False
            reopening = True
        else:
            already_done = self.checkpoint.is_shared_space_done()
            reopening = already_done and self.checkpoint.has_failed_items()
            if already_done and not reopening:
                self._log("⏭ Shared Space already done")
                return

        failures_before = self.stats.failed
        self.stats.current_step = "shared_space"
        self.stats.current_album = "Shared Space"
        if not reopening:
            self._log(f"🖼 Shared Space (owner: {owner.name})...")

        try:
            items = owner.syno.list_shared_space_items()
        except Exception as e:
            self._log(f"✖ Shared Space list: {e}")
            return

        if self.retry_failed_only:
            failed_ids = self.checkpoint.failed_item_ids(source="synology")
            items = [it for it in items if str(it["id"]) in failed_ids]
            if not items:
                return
            self._log(f"↻ Retry failed only — Shared Space: {len(items)} item(s)")
        elif reopening:
            if not self.checkpoint.has_failed_items(
                [str(it["id"]) for it in items]
            ):
                self._log("⏭ Shared Space already done")
                return
            self._log(
                "↻ Retrying failed items in previously completed Shared Space"
            )

        self._log(f"   📸 {len(items)} items")
        if self.dry_run:
            self.stats.items_total = len(items)
            self.stats.items_done = len(items)
            self.stats.bump("uploaded", len(items))
            return

        folder = (
            self.work_dir / owner.output_dir_name / "_shared_space"
        )
        uploaded_by_uploader: Dict[str, List[str]] = {}
        self.stats.begin_items(len(items))

        if self.workers <= 1:
            self._process_items_sequential(
                items, folder, uploaded_by_uploader, scope_key="shared_space"
            )
        else:
            self._process_items_parallel(
                items, folder, uploaded_by_uploader, scope_key="shared_space"
            )

        if not self.control.check():
            self.checkpoint.save()
            return

        if self.stats.failed == failures_before:
            self.checkpoint.mark_shared_space_done()
        else:
            self.checkpoint.clear_shared_space_done()
            self._log(
                "⚠ Shared Space incomplete — failed items will be retried"
            )
        self.checkpoint.save()

    def _start_keepalives(self):
        """Keep each user's Synology session alive for the whole migration.

        A Synology SID expires after ~60 min idle or ~6 h max lifetime. For
        long runs, a background thread per user pings every 30 min and, if the
        session has expired, silently re-logs in via the saved device token.
        Returns the started keepalives so run() can stop them at the end."""
        from synmich.core.synology_keepalive import SynologyKeepalive

        creds: Dict[str, Any] = {}
        for u in self.config.get("users", []):
            pair = (u.get("syno_username", ""), u.get("syno_password", ""))
            for key in (u.get("name"), u.get("syno_username")):
                if key:
                    creds[key] = pair

        keepalives = []
        for s in self.sessions:
            user, pw = creds.get(s.name, ("", ""))
            if not user or not pw:
                continue
            try:
                ka = SynologyKeepalive(
                    client=s.syno, username=user, password=pw,
                    ping_interval_seconds=1800)
                ka.start()
                keepalives.append(ka)
            except Exception:  # noqa: BLE001
                pass
        return keepalives

    def _stop_keepalives(self, keepalives) -> None:
        for ka in keepalives:
            try:
                ka.stop()
            except Exception:  # noqa: BLE001
                pass

    def run(self) -> None:
        """Run full migration based on config."""
        mig = self.config.get("migration", {})
        keepalives = self._start_keepalives()
        try:
            if mig.get("include_albums", True):
                self.run_albums()

            if (
                self.include_shared_space
                and self.control.check()
            ):
                self.run_shared_space()

            if (
                mig.get("include_timeline", True)
                and self.control.check()
            ):
                self.run_timeline()

            self.stats.current_step = "done"
            self.checkpoint.save()
        finally:
            self._stop_keepalives(keepalives)
            for session in self.sessions:
                session.syno.close_downloads()
                session.immich.close()
            self._log(
                f"Transfer totals: {self.stats.downloaded_bytes / (1024 * 1024):.1f} MiB "
                f"downloaded; download={self.stats.download_seconds:.2f} worker-s; "
                f"Immich upload/checksum={self.stats.upload_seconds:.2f} worker-s "
                "(parallel worker times overlap)"
            )
