"""Google Takeout -> Immich streaming migrator (v3.0.0)."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict, List, Optional, Sequence, Tuple

from synmich.core.checkpoint import Checkpoint
from synmich.core.immich import ImmichClient, iso_utc
from synmich.core.migrator import MigrationControl, MigrationStats
from synmich.sources.takeout_matcher import (
    TakeoutMediaItem,
    TakeoutScanSummary,
    scan_takeout,
)

log = logging.getLogger("synmich")


class TakeoutMigrator:
    """Stream Google Takeout media (multi-ZIP or folder) into an Immich user account."""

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
        edited_mode: str = "both",
        include_trash: bool = False,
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
        self.edited_mode = edited_mode
        self.include_trash = include_trash
        self.dry_run = dry_run
        self.retry_failed_only = retry_failed_only
        self.share_with = list(share_with or [])
        self.share_role = share_role or "editor"

    def _log(self, msg: str) -> None:
        log.info(msg)
        self.stats.log_message(msg)

    def scan(self) -> TakeoutScanSummary:
        return scan_takeout(
            self.paths,
            edited_mode=self.edited_mode,
            include_trash=self.include_trash,
        )

    def _process_one(
        self, item: TakeoutMediaItem
    ) -> Tuple[Optional[str], List[str]]:
        if not self.control.check():
            return None, []

        scope = next(iter(sorted(item.albums)), "takeout")

        existing = self.checkpoint.is_uploaded(
            self.user_name, item.item_id, source="takeout"
        )
        if existing:
            self.checkpoint.mark_skipped_already_done()
            self.stats.bump("skipped")
            return existing, sorted(item.albums)

        if self.dry_run:
            self.stats.bump("uploaded")
            return f"dry-run-{item.item_id}", sorted(item.albums)

        with TemporaryDirectory(prefix="synmich-takeout-") as tmp:
            tmp_dir = Path(tmp)
            try:
                media_path = item.entry.extract_to(tmp_dir / item.filename)
            except Exception as e:  # noqa: BLE001
                err = f"extract_failed: {e}"
                self.checkpoint.mark_failed(
                    self.user_name,
                    item.item_id,
                    err,
                    filename=item.filename,
                    scope_key=scope,
                    source="takeout",
                )
                self.stats.bump("failed")
                self._log(f"✖ Extract failed {item.filename}: {e}")
                return None, []

            motion_path: Optional[Path] = None
            live_video_id: Optional[str] = None
            if item.motion_entry is not None:
                motion_name = f"{Path(item.filename).stem}.MOV"
                try:
                    motion_path = item.motion_entry.extract_to(tmp_dir / motion_name)
                except Exception as e:  # noqa: BLE001
                    err = f"motion_extract_failed: {e}"
                    self.checkpoint.mark_failed(
                        self.user_name,
                        item.item_id,
                        err,
                        filename=item.filename,
                        scope_key=scope,
                        source="takeout",
                    )
                    self.stats.bump("failed")
                    self._log(f"✖ Motion extract failed {item.filename}: {e}")
                    return None, []

                started = time.perf_counter()
                live_video_id, _, motion_err = self.immich.upload_asset(
                    motion_path,
                    device_id=f"takeout-{self.user_name}",
                    device_asset_id=f"takeout_{self.user_name}_{item.item_id}_motion",
                    file_created_at=item.metadata.taken_timestamp,
                    original_filename=motion_name,
                    visibility="hidden",
                    expected_type="VIDEO",
                )
                self.stats.bump("upload_seconds", time.perf_counter() - started)
                if not live_video_id:
                    err = motion_err or "motion_upload_failed"
                    self.checkpoint.mark_failed(
                        self.user_name,
                        item.item_id,
                        err,
                        filename=item.filename,
                        scope_key=scope,
                        source="takeout",
                    )
                    self.stats.bump("failed")
                    self._log(f"✖ Motion upload failed {item.filename}: {err}")
                    return None, []

            started = time.perf_counter()
            asset_id, was_dup, err = self.immich.upload_asset(
                media_path,
                device_id=f"takeout-{self.user_name}",
                device_asset_id=f"takeout_{self.user_name}_{item.item_id}",
                file_created_at=item.metadata.taken_timestamp,
                is_favorite=item.metadata.is_favorite,
                original_filename=item.filename,
                live_photo_video_id=live_video_id,
            )
            self.stats.bump("upload_seconds", time.perf_counter() - started)
            self.stats.bump("downloaded_bytes", item.entry.size)

            if not asset_id:
                err_msg = err or "upload_failed"
                self.checkpoint.mark_failed(
                    self.user_name,
                    item.item_id,
                    err_msg,
                    filename=item.filename,
                    scope_key=scope,
                    source="takeout",
                )
                self.stats.bump("failed")
                self._log(f"✖ {item.filename}: {err_msg}")
                return None, []

            # Apply rich Takeout JSON metadata (description, GPS, archived, timestamp).
            meta = item.metadata
            if meta.has_json and (
                meta.description
                or (meta.latitude is not None and meta.longitude is not None)
                or meta.is_archived
                or meta.is_favorite
            ):
                self.immich.update_asset(
                    asset_id,
                    description=meta.description or None,
                    latitude=meta.latitude,
                    longitude=meta.longitude,
                    is_favorite=meta.is_favorite if meta.is_favorite else None,
                    is_archived=meta.is_archived if meta.is_archived else None,
                    date_time_original=(
                        iso_utc(meta.taken_timestamp) if meta.taken_timestamp else None
                    ),
                )

            self.checkpoint.mark_uploaded(
                self.user_name,
                item.item_id,
                asset_id,
                was_duplicate=was_dup,
                filename=item.filename,
                scope_key=scope,
                source="takeout",
            )
            if was_dup:
                self.stats.bump("duplicate")
                log.info(
                    "Duplicate (already in Immich): %s (source=takeout, user=%s, id=%s, immich_id=%s)",
                    item.filename,
                    self.user_name,
                    item.item_id,
                    asset_id,
                )
            else:
                self.stats.bump("uploaded")

            return asset_id, sorted(item.albums)

    def run(self) -> TakeoutScanSummary:
        self.stats.current_step = "takeout_scan"
        self.stats.current_album = "Scanning Google Takeout..."
        self._log(f"🔎 Scanning Google Takeout for {self.user_name}...")

        summary = self.scan()
        items = summary.items
        self._log(
            f"📦 Found {summary.total_media} media ({summary.live_photos_paired} Live Photos, "
            f"{len(summary.albums)} albums, {summary.json_matched} JSON matched)"
        )

        if self.retry_failed_only:
            failed_ids = self.checkpoint.failed_item_ids(
                source="takeout", user=self.user_name
            )
            items = [it for it in items if it.item_id in failed_ids]
            self._log(f"↻ Retry failed only: {len(items)} item(s) to retry")

        self.stats.current_step = "takeout_upload"
        self.stats.current_album = "Google Takeout"
        self.stats.albums_total = len(summary.albums)
        self.stats.begin_items(len(items))

        album_assets: Dict[str, List[str]] = {}
        try:
            if self.workers <= 1:
                for it in items:
                    if not self.control.check():
                        break
                    asset_id, albums = self._process_one(it)
                    if asset_id:
                        for alb in albums:
                            album_assets.setdefault(alb, []).append(asset_id)
                    self.stats.items_done += 1
            else:
                with ThreadPoolExecutor(max_workers=self.workers) as ex:
                    futs = {}
                    for it in items:
                        if not self.control.check():
                            break
                        futs[ex.submit(self._process_one, it)] = it
                    for fut in as_completed(futs):
                        it = futs[fut]
                        try:
                            asset_id, albums = fut.result()
                        except Exception as e:  # noqa: BLE001
                            self._log(f"✖ {it.filename}: {e}")
                            self.stats.bump("failed")
                            asset_id, albums = None, []
                        if asset_id:
                            for alb in albums:
                                album_assets.setdefault(alb, []).append(asset_id)
                        self.stats.items_done += 1

            # Create albums and assign uploaded assets in batches.
            if self.control.check() and not self.dry_run and album_assets:
                self.stats.current_step = "takeout_albums"
                for alb_name, asset_ids in sorted(album_assets.items()):
                    if not self.control.check():
                        break
                    self.stats.current_album = alb_name
                    try:
                        alb_id = self.immich.create_album(alb_name)
                        # Batch in chunks of 500 to avoid oversized requests.
                        added_total = 0
                        for i in range(0, len(asset_ids), 500):
                            ok, _ = self.immich.add_assets_to_album(
                                alb_id, asset_ids[i : i + 500]
                            )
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
        finally:
            self.immich.close()

        return summary
