"""Local folder / Apple Photos export -> Immich importer (v3.0.0)."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from synmich.core.checkpoint import Checkpoint
from synmich.core.immich import ImmichClient
from synmich.core.migrator import MigrationControl, MigrationStats
from synmich.logging_setup import redact_secrets
from synmich.sources.takeout_matcher import (
    LIVE_STILL_EXTS,
    LIVE_VIDEO_EXTS,
    MAX_LIVE_MOTION_BYTES,
    MEDIA_EXTS,
    VIDEO_EXTS,
)

log = logging.getLogger("synmich")


@dataclass
class FolderMediaItem:
    item_id: str
    filename: str
    path: Path
    size: int
    created_ts: float
    motion_path: Optional[Path] = None
    album: Optional[str] = None


@dataclass
class FolderScanSummary:
    items: List[FolderMediaItem]
    total_media: int
    total_videos: int
    live_photos_paired: int
    albums: Dict[str, int]
    total_bytes: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_media": self.total_media,
            "total_videos": self.total_videos,
            "live_photos_paired": self.live_photos_paired,
            "albums_count": len(self.albums),
            "albums": [
                {"name": name, "count": count}
                for name, count in sorted(self.albums.items(), key=lambda kv: kv[0].lower())
            ],
            "total_bytes": self.total_bytes,
        }


def _file_created_ts(fp: Path) -> float:
    st = fp.stat()
    birth = getattr(st, "st_birthtime", None)
    if birth and birth > 0:
        return float(min(birth, st.st_mtime))
    return float(st.st_mtime)


def scan_folder(
    paths: Sequence[Path],
    *,
    albums_from_subfolders: bool = True,
) -> FolderScanSummary:
    """Scan local folders (e.g. Apple Photos export, external HDD) for media & Live Photos."""
    by_dir: Dict[Tuple[Path, Path], List[Path]] = {}
    seen_files: Set[Path] = set()

    for raw_root in paths:
        try:
            root = Path(raw_root).expanduser().resolve()
            if not root.exists():
                continue
            is_file = root.is_file()
        except OSError:
            continue
        if is_file:
            if root.suffix.lower() in MEDIA_EXTS and not root.name.startswith("."):
                if root not in seen_files:
                    seen_files.add(root)
                    by_dir.setdefault((root.parent, root.parent), []).append(root)
            continue

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            # Prune hidden directories (.git, .Spotlight-V100, .Trashes, ...) early.
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            parent = Path(dirpath)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fp = parent / fname
                if fp.suffix.lower() not in MEDIA_EXTS:
                    continue
                try:
                    if not fp.is_file():
                        continue
                    resolved_fp = fp.resolve()
                except OSError:
                    continue
                if resolved_fp in seen_files:
                    continue
                seen_files.add(resolved_fp)
                by_dir.setdefault((root, parent), []).append(fp)

    # Disambiguate colliding subfolder leaf names (e.g. 2023/Vacances vs 2024/Vacances).
    leaf_counts: Dict[str, int] = {}
    for root, parent in by_dir:
        if albums_from_subfolders and parent != root:
            leaf_counts[parent.name] = leaf_counts.get(parent.name, 0) + 1

    items: List[FolderMediaItem] = []
    live_paired = 0
    total_videos = 0
    total_bytes = 0
    albums: Dict[str, int] = {}

    for (root, parent), files in sorted(by_dir.items(), key=lambda kv: str(kv[0][1])):
        album_name: Optional[str] = None
        if albums_from_subfolders and parent != root:
            if leaf_counts.get(parent.name, 0) > 1:
                album_name = " / ".join(parent.relative_to(root).parts)
            else:
                album_name = parent.name

        stills_by_stem: Dict[str, Path] = {}
        videos_by_stem: Dict[str, Path] = {}
        for fp in files:
            ext = fp.suffix.lower()
            stem = fp.stem.lower()
            if ext in LIVE_STILL_EXTS and stem not in stills_by_stem:
                stills_by_stem[stem] = fp
            elif ext in LIVE_VIDEO_EXTS and stem not in videos_by_stem:
                videos_by_stem[stem] = fp

        paired_videos: Set[Path] = set()
        motion_for_still: Dict[Path, Path] = {}
        for stem, still_fp in stills_by_stem.items():
            vid_fp = videos_by_stem.get(stem)
            if vid_fp is None:
                continue
            try:
                vsz = vid_fp.stat().st_size
            except OSError:
                continue
            if 0 < vsz <= MAX_LIVE_MOTION_BYTES:
                paired_videos.add(vid_fp)
                motion_for_still[still_fp] = vid_fp

        for fp in files:
            if fp in paired_videos:
                continue
            try:
                sz = fp.stat().st_size
                ts = _file_created_ts(fp)
            except OSError:
                continue
            motion = motion_for_still.get(fp)
            motion_sz = 0
            if motion is not None:
                try:
                    motion_sz = motion.stat().st_size
                except OSError:
                    motion = None
            if motion is not None:
                live_paired += 1
            if fp.suffix.lower() in VIDEO_EXTS:
                total_videos += 1

            rel = fp.relative_to(root).as_posix() if parent != root else fp.name
            item_id = hashlib.sha1(
                f"{rel}|{sz}|{int(ts)}".encode("utf-8", errors="surrogateescape")
            ).hexdigest()[:20]
            items.append(
                FolderMediaItem(
                    item_id=item_id,
                    filename=fp.name,
                    path=fp,
                    size=sz,
                    created_ts=ts,
                    motion_path=motion,
                    album=album_name,
                )
            )
            total_bytes += sz + motion_sz
            if album_name:
                albums[album_name] = albums.get(album_name, 0) + 1

    return FolderScanSummary(
        items=items,
        total_media=len(items),
        total_videos=total_videos,
        live_photos_paired=live_paired,
        albums=albums,
        total_bytes=total_bytes,
    )


class FolderMigrator:
    """Import local folders / Apple Photos exports into an Immich user account."""

    def __init__(
        self,
        paths: Sequence[Path],
        user_name: str,
        immich: ImmichClient,
        checkpoint: Checkpoint,
        stats: MigrationStats,
        control: MigrationControl,
        *,
        workers: int = 4,
        albums_from_subfolders: bool = True,
        dry_run: bool = False,
        retry_failed_only: bool = False,
        share_with: Optional[List[Tuple[str, str]]] = None,
        share_role: str = "editor",
    ):
        self.paths = [Path(p) for p in paths]
        self.user_name = user_name
        self.immich = immich
        self.checkpoint = checkpoint
        self.stats = stats
        self.control = control
        self.workers = max(1, int(workers))
        self.albums_from_subfolders = albums_from_subfolders
        self.dry_run = dry_run
        self.retry_failed_only = retry_failed_only
        self.share_with = list(share_with or [])
        self.share_role = share_role or "editor"

    def _log(self, msg: str) -> None:
        safe_msg = redact_secrets(msg)
        log.info(safe_msg)
        self.stats.log_message(safe_msg)

    def scan(self) -> FolderScanSummary:
        return scan_folder(self.paths, albums_from_subfolders=self.albums_from_subfolders)

    def _process_one(self, item: FolderMediaItem) -> Tuple[Optional[str], Optional[str]]:
        if not self.control.check():
            return None, None
        scope = item.album or "folder"
        existing = self.checkpoint.is_uploaded(self.user_name, item.item_id, source="folder")
        if existing:
            if not self.dry_run:
                self.checkpoint.mark_skipped_already_done()
            self.stats.bump("skipped")
            return existing, item.album
        if self.dry_run:
            self.stats.bump("uploaded")
            return f"dry-run-{item.item_id}", item.album

        live_video_id: Optional[str] = None
        if item.motion_path is not None:
            motion_ext = item.motion_path.suffix or ".MOV"
            started = time.perf_counter()
            live_video_id, _, motion_err = self.immich.upload_asset(
                item.motion_path,
                device_id=f"folder-{self.user_name}",
                device_asset_id=f"folder_{self.user_name}_{item.item_id}_motion",
                file_created_at=item.created_ts,
                original_filename=f"{Path(item.filename).stem}{motion_ext}",
                visibility="hidden",
                expected_type="VIDEO",
            )
            self.stats.bump("upload_seconds", time.perf_counter() - started)
            if not live_video_id:
                err = motion_err or "motion_upload_failed"
                self.checkpoint.mark_failed(
                    self.user_name, item.item_id, err,
                    filename=item.filename, scope_key=scope, source="folder",
                )
                self.stats.bump("failed")
                self._log(f"✖ Motion upload failed {item.filename}: {err}")
                return None, None

        started = time.perf_counter()
        asset_id, was_dup, err = self.immich.upload_asset(
            item.path,
            device_id=f"folder-{self.user_name}",
            device_asset_id=f"folder_{self.user_name}_{item.item_id}",
            file_created_at=item.created_ts,
            original_filename=item.filename,
            live_photo_video_id=live_video_id,
        )
        self.stats.bump("upload_seconds", time.perf_counter() - started)
        self.stats.bump("downloaded_bytes", item.size)

        if not asset_id:
            err_msg = err or "upload_failed"
            self.checkpoint.mark_failed(
                self.user_name, item.item_id, err_msg,
                filename=item.filename, scope_key=scope, source="folder",
            )
            self.stats.bump("failed")
            self._log(f"✖ {item.filename}: {err_msg}")
            return None, None

        self.checkpoint.mark_uploaded(
            self.user_name, item.item_id, asset_id,
            was_duplicate=was_dup, filename=item.filename, scope_key=scope, source="folder",
        )
        if was_dup:
            self.stats.bump("duplicate")
            log.info(
                "Duplicate (already in Immich): %s (source=folder, user=%s, id=%s, immich_id=%s)",
                item.filename, self.user_name, item.item_id, asset_id,
            )
        else:
            self.stats.bump("uploaded")
        return asset_id, item.album

    def run(self) -> FolderScanSummary:
        self.stats.current_step = "folder_scan"
        self.stats.current_album = "Scanning local folder..."
        self._log(f"🔎 Scanning local folder(s) for {self.user_name}...")

        album_assets: Dict[str, List[str]] = {}
        try:
            summary = self.scan()
            items = summary.items
            self._log(
                f"📁 Found {summary.total_media} media ({summary.live_photos_paired} Live Photos, "
                f"{len(summary.albums)} subfolder albums)"
            )

            if self.retry_failed_only:
                failed_ids = self.checkpoint.failed_item_ids(source="folder", user=self.user_name)
                items = [it for it in items if it.item_id in failed_ids]
                self._log(f"↻ Retry failed only: {len(items)} item(s)")

            self.stats.current_step = "folder_upload"
            self.stats.current_album = "Local Folder Import"
            self.stats.albums_total = len(summary.albums)
            self.stats.begin_items(len(items))

            if self.workers <= 1:
                for it in items:
                    if not self.control.check():
                        break
                    aid, alb = self._process_one(it)
                    if aid and alb:
                        album_assets.setdefault(alb, []).append(aid)
                    if not self.control.stop_requested or aid is not None:
                        self.stats.items_done += 1
            else:
                max_in_flight = max(self.workers * 4, 8)
                ex = ThreadPoolExecutor(max_workers=self.workers)
                in_flight: Dict[object, FolderMediaItem] = {}
                idx = 0
                try:
                    while idx < len(items) or in_flight:
                        while idx < len(items) and len(in_flight) < max_in_flight:
                            if not self.control.check():
                                break
                            it = items[idx]
                            idx += 1
                            in_flight[ex.submit(self._process_one, it)] = it
                        if not in_flight:
                            break
                        done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                        for fut in done:
                            it = in_flight.pop(fut)
                            try:
                                aid, alb = fut.result()
                            except Exception as e:  # noqa: BLE001
                                self._log(f"✖ {it.filename}: {e}")
                                self.checkpoint.mark_failed(
                                    self.user_name,
                                    it.item_id,
                                    str(e),
                                    filename=it.filename,
                                    scope_key=it.album or "folder",
                                    source="folder",
                                )
                                self.stats.bump("failed")
                                aid, alb = None, None
                            if aid and alb:
                                album_assets.setdefault(alb, []).append(aid)
                            if not self.control.stop_requested or aid is not None:
                                self.stats.items_done += 1
                        if self.control.stop_requested:
                            for pending_fut in list(in_flight.keys()):
                                pending_fut.cancel()
                            break
                except KeyboardInterrupt:
                    self.control.stop()
                    raise
                finally:
                    ex.shutdown(wait=True, cancel_futures=True)

            if self.control.check() and not self.dry_run and album_assets:
                self.stats.current_step = "folder_albums"
                for alb_name, asset_ids in sorted(album_assets.items()):
                    if not self.control.check():
                        break
                    self.stats.current_album = alb_name
                    try:
                        alb_id = self.immich.create_album(alb_name)
                        added_total = 0
                        for i in range(0, len(asset_ids), 500):
                            ok, _ = self.immich.add_assets_to_album(alb_id, asset_ids[i : i + 500])
                            added_total += ok
                        for target_name, target_uid in self.share_with:
                            if target_uid and self.immich.share_album(
                                alb_id, target_uid, role=self.share_role
                            ):
                                self._log(f"   🤝 Shared '{alb_name}' with {target_name}")
                        self.stats.albums_done += 1
                        self._log(f"📂 Album '{alb_name}': {added_total} asset(s) added")
                    except Exception as e:  # noqa: BLE001
                        self._log(f"✖ Album '{alb_name}': {e}")

            self.stats.current_step = "done" if self.control.check() else "stopped"
            return summary
        finally:
            self.immich.close()
