"""Migrator helpers: device_asset_id, album keys, download-fail stats."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from synmich.core.checkpoint import Checkpoint
from synmich.core.migrator import (
    Migrator,
    MigrationControl,
    MigrationStats,
    UserSession,
    album_key,
    device_asset_id,
)


def test_device_asset_id_is_stable_and_unique_per_syno_item():
    a = device_asset_id("cyrille", "435425")
    b = device_asset_id("cyrille", "435426")
    assert a == "cyrille_synoid435425"
    assert a != b
    # Same filename+size would previously collide; ids must not.
    assert "watch.jpg" not in a


def test_album_key_shared_uses_passphrase():
    album = {"id": 1, "name": "Trip", "passphrase": "abc"}
    assert album_key("alice", album) == "abc"


def test_album_key_personal_includes_owner():
    album = {"id": 5, "name": "Private"}
    assert album_key("alice", album) == "local-alice-5"
    assert album_key("bob", album) == "local-bob-5"


def _migrator(tmp_path: Path, syno) -> Migrator:
    cp = Checkpoint(path=tmp_path / "cp.json")
    session = UserSession(
        name="cyrille",
        syno=syno,
        immich=MagicMock(),
        syno_user_id=1,
        immich_user_id="immich-1",
    )
    return Migrator(
        config={"migration": {}, "execution": {"mode": "sequential"}},
        sessions=[session],
        checkpoint=cp,
        stats=MigrationStats(),
        control=MigrationControl(),
    )


def test_download_failure_increments_failed_and_logs(tmp_path):
    syno = MagicMock()
    syno.download.return_value = None
    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    item = {"id": 42, "filename": "watch.jpg", "type": "photo"}

    asset_id, name = mig._process_one_asset(item, tmp_path, uploader)

    assert asset_id is None
    assert name == "cyrille"
    assert mig.stats.failed == 1
    assert mig.checkpoint.data["failed_items"]["cyrille"]["42"] == "download_failed"
    assert any("download failed" in m for m in mig.stats.last_messages)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("mode", ["link", "duplicate"])
def test_shared_album_downloads_use_listing_account_and_upload_to_contributor(
    tmp_path, workers, mode
):
    source = MagicMock()
    mig = _migrator(tmp_path, source)
    owner = mig.sessions[0]
    mom = UserSession("mom", MagicMock(), MagicMock(), 2, "immich-2")
    mig.sessions.append(mom)
    mig.sessions_by_name["mom"] = mom
    mig.syno_id_to_session[2] = mom
    mig.shared_albums_mode = mode
    mig.workers = workers
    mig.work_dir = tmp_path
    item = {"id": 42, "filename": "mom.jpg", "owner_user_id": 2, "_synmich_album_id": 9}
    source.list_items.return_value = [item]
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"correct contributor photo")
    source.download.return_value = photo
    mom.immich.upload_asset.return_value = ("mom-photo", False, None)
    for session in (owner, mom):
        session.immich.create_album.return_value = "christmas"
        session.immich.add_assets_to_album.return_value = (1, 0)
    album = {
        "id": 9, "name": "Christmas", "shared": True, "passphrase": "christmas",
        "owner_user_id": 1,
        "additional": {"sharing_info": {
            "owner": {"id": 1}, "permission": [{"db_id": 2}],
        }},
    }

    mig._process_album(album)

    source.download.assert_called_once()
    assert source.download.call_args.args[0]["_synmich_album_id"] == 9
    mom.syno.download.assert_not_called()
    mom.immich.upload_asset.assert_called_once()
    owner.immich.upload_asset.assert_not_called()
    assert mig.checkpoint.is_uploaded("mom", "42") == "mom-photo"
    assert mig.checkpoint.is_album_done("christmas")


def test_date_filter_skips_out_of_range(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.min_ts = 1_700_000_000.0
    mig.max_ts = 1_800_000_000.0
    item = {"id": 1, "filename": "old.jpg", "time": 1_000_000_000}
    asset_id, _ = mig._process_one_asset(item, tmp_path, mig.sessions[0])
    assert asset_id is None
    assert mig.stats.skipped == 1
    syno.download.assert_not_called()


_LIVE_ITEM = {
    "id": 12534,
    "filename": "IMG_7688.HEIC",
    "type": "live",
    "time": 1_700_000_000,
    "additional": {
        "thumbnail": {
            "unit_id": 12542,
            "cache_key": "12542_1778357880",
        }
    },
}


def test_item_timestamp_normalizes_milliseconds(tmp_path):
    mig = _migrator(tmp_path, MagicMock())
    assert mig._item_timestamp({"time": 1_700_000_000}) == 1_700_000_000
    assert mig._item_timestamp({"time": 1_700_000_000_000}) == 1_700_000_000
    assert mig._item_timestamp({"indexed_time": 1_700_000_000_000}) == 1_700_000_000


def test_live_photo_uploads_motion_then_still_with_link(tmp_path):
    syno = MagicMock()
    still = tmp_path / "still.HEIC"
    motion = tmp_path / "motion.MOV"
    still.write_bytes(b"heic")
    motion.write_bytes(b"mov")
    syno.download_live_photo.return_value = (still, motion)

    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.side_effect = [
        ("motion-id", False, None),
        ("still-id", False, None),
    ]

    asset_id, name = mig._process_one_asset(_LIVE_ITEM, tmp_path, uploader)

    assert asset_id == "still-id"
    assert name == "cyrille"
    syno.download_live_photo.assert_called_once()
    syno.download.assert_not_called()
    calls = uploader.immich.upload_asset.call_args_list
    assert calls[0].kwargs["visibility"] == "hidden"
    assert calls[0].kwargs["device_asset_id"] == "cyrille_synoid12534_motion"
    assert calls[1].kwargs["live_photo_video_id"] == "motion-id"
    assert calls[1].kwargs["device_asset_id"] == "cyrille_synoid12534"
    assert calls[1].kwargs["file_created_at"] == 1_700_000_000
    assert mig.stats.uploaded == 1
    assert mig.checkpoint.is_uploaded("cyrille", "12534") == "still-id"


def test_duplicate_linked_jpeg_uses_regular_download(tmp_path):
    syno = MagicMock()
    jpeg = tmp_path / "watch.jpg"
    jpeg.write_bytes(b"jpeg")
    syno.download.return_value = jpeg

    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.return_value = ("imm-1", False, None)
    item = {
        "id": 435425,
        "filename": "watch.jpg",
        "type": "photo",
        "time": 1_700_000_000,
        "additional": {"thumbnail": {"unit_id": 435419}},
    }

    asset_id, _ = mig._process_one_asset(item, tmp_path, uploader)

    assert asset_id == "imm-1"
    syno.download.assert_called_once()
    syno.download_live_photo.assert_not_called()


def test_live_photo_not_skipped_when_videos_disabled(tmp_path):
    syno = MagicMock()
    still = tmp_path / "still.HEIC"
    still.write_bytes(b"heic")
    motion = tmp_path / "motion.MOV"
    motion.write_bytes(b"mov")
    syno.download_live_photo.return_value = (still, motion)

    mig = _migrator(tmp_path, syno)
    mig.include_videos = False
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.side_effect = [
        ("motion-id", False, None), ("still-id", False, None)
    ]

    asset_id, _ = mig._process_one_asset(_LIVE_ITEM, tmp_path, uploader)
    assert asset_id == "still-id"
    syno.download_live_photo.assert_called_once()


def test_video_skipped_when_videos_disabled(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.include_videos = False
    item = {"id": 9, "filename": "clip.mp4", "type": "video"}
    asset_id, _ = mig._process_one_asset(item, tmp_path, mig.sessions[0])
    assert asset_id is None
    assert mig.stats.skipped == 1
    syno.download.assert_not_called()
    syno.download_live_photo.assert_not_called()


def test_live_still_download_failure_counts_as_failed(tmp_path):
    syno = MagicMock()
    syno.download_live_photo.return_value = (None, None)
    mig = _migrator(tmp_path, syno)
    asset_id, _ = mig._process_one_asset(
        _LIVE_ITEM, tmp_path, mig.sessions[0]
    )
    assert asset_id is None
    assert mig.stats.failed == 1
    assert mig.checkpoint.data["failed_items"]["cyrille"]["12534"] == (
        "download_failed"
    )


def test_external_library_link_skips_download(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    mig._asset_index["cyrille"] = {
        "watch.jpg": [("imm-ext", None, "lib-1", "/homes/cyrille/watch.jpg")]
    }
    item = {"id": 42, "filename": "watch.jpg", "type": "photo"}

    asset_id, _ = mig._process_one_asset(item, tmp_path, mig.sessions[0])

    assert asset_id == "imm-ext"
    assert mig.stats.linked == 1
    assert mig.checkpoint.is_uploaded("cyrille", "42") == "imm-ext"
    syno.download.assert_not_called()
    syno.download_live_photo.assert_not_called()
    mig.sessions[0].immich.upload_asset.assert_not_called()


def test_external_library_falls_through_to_upload_when_no_match(tmp_path):
    syno = MagicMock()
    jpeg = tmp_path / "watch.jpg"
    jpeg.write_bytes(b"jpeg")
    syno.download.return_value = jpeg

    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    mig._asset_index["cyrille"] = {}
    mig.sessions[0].immich.find_assets_by_filename.return_value = []
    mig.external_library_fallback_upload = True
    mig.sessions[0].immich.upload_asset.return_value = ("imm-new", False, None)
    item = {"id": 42, "filename": "watch.jpg", "type": "photo"}

    asset_id, _ = mig._process_one_asset(item, tmp_path, mig.sessions[0])

    assert asset_id == "imm-new"
    syno.download.assert_called_once()
    assert mig.stats.uploaded == 1
    assert mig.stats.linked == 0


def test_external_match_accepts_millisecond_synology_time(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    mig._asset_index["cyrille"] = {
        "a.jpg": [
            ("ext-old", "2023-10-01T00:00:00+00:00", "lib-a", "/a-old.jpg"),
            ("ext-hit", "2023-11-14T22:13:20+00:00", "lib-a", "/a.jpg"),
        ]
    }
    mig.sessions[0].immich.find_assets_by_filename.return_value = []
    item = {
        "id": 7,
        "filename": "a.jpg",
        "type": "photo",
        "time": 1_700_000_000_000,  # ms for 2023-11-14 22:13:20 UTC
    }

    asset_id, _ = mig._process_one_asset(item, tmp_path, mig.sessions[0])
    assert asset_id == "ext-hit"
    syno.download.assert_not_called()


def test_shared_space_skipped_when_disabled(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.include_shared_space = False
    mig.run_shared_space()
    syno.list_shared_space_items.assert_not_called()


def test_already_uploaded_is_resumed_without_redownload(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.checkpoint.mark_uploaded("cyrille", "42", "imm-old")
    item = {"id": 42, "filename": "watch.jpg", "type": "photo"}
    asset_id, _ = mig._process_one_asset(item, tmp_path, mig.sessions[0])
    assert asset_id == "imm-old"
    syno.download.assert_not_called()


@pytest.mark.parametrize("lookup_error", [False, True])
def test_external_library_no_match_never_uploads_by_default(tmp_path, lookup_error):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    uploader = mig.sessions[0]
    uploader.immich.build_filename_index.side_effect = RuntimeError("index unavailable")
    if lookup_error:
        uploader.immich.find_assets_by_filename.side_effect = RuntimeError("search unavailable")
    else:
        uploader.immich.find_assets_by_filename.return_value = []
    item = {"id": 42, "filename": "IMG_0018.JPG", "type": "photo"}

    assert mig._process_one_asset(item, tmp_path, uploader)[0] is None
    assert mig.stats.failed == 1
    assert mig.checkpoint.data["failed_items"]["cyrille"]["42"] == "external_match_not_found"
    assert mig.checkpoint.is_uploaded("cyrille", "42") is None
    syno.download.assert_not_called()
    uploader.immich.upload_asset.assert_not_called()


def test_external_library_targeted_lookup_recovers_index_miss(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    mig._asset_index["cyrille"] = {}
    uploader = mig.sessions[0]
    uploader.immich.find_assets_by_filename.return_value = [("ext", None, "lib", "/a.jpg")]
    item = {"id": 42, "filename": "a.jpg", "type": "photo"}
    assert mig._process_one_asset(item, tmp_path, uploader)[0] == "ext"
    syno.download.assert_not_called()
    uploader.immich.upload_asset.assert_not_called()


@pytest.mark.parametrize("duplicate", [False, True])
def test_album_with_unmatched_external_asset_is_retried(tmp_path, duplicate):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    if duplicate:
        mig.shared_albums_mode = "duplicate"
    uploader = mig.sessions[0]
    uploader.immich.create_album.return_value = "album-id"
    uploader.immich.find_assets_by_filename.return_value = []
    uploader.immich.build_filename_index.return_value = {}
    uploader.immich.add_assets_to_album.return_value = (1, 0)
    syno.list_items.return_value = [
        {"id": 42, "filename": "a.jpg", "type": "photo", "owner_user_id": 1}
    ]
    album = {"id": 3, "name": "Trip", "owner_user_id": 1, "shared": duplicate}
    mig._process_album(album)
    assert not mig.checkpoint.is_album_done("local-cyrille-3")

    # A completed library scan makes the next run succeed without uploading.
    mig._fallback_cache.clear()
    uploader.immich.find_assets_by_filename.return_value = [("ext", None, "lib", "/a.jpg")]
    mig._process_album(album)
    assert mig.checkpoint.is_album_done("local-cyrille-3")
    assert mig.checkpoint.is_uploaded("cyrille", "42") == "ext"
    uploader.immich.upload_asset.assert_not_called()


def test_ambiguous_external_filename_is_reported_without_upload(tmp_path):
    mig = _migrator(tmp_path, MagicMock())
    mig.external_library_mode = True
    candidates = [
        ("old", "2020-01-01T00:00:00Z", "lib"),
        ("new", "2025-01-01T00:00:00Z", "lib"),
    ]
    mig._asset_index["cyrille"] = {"a.jpg": candidates}
    uploader = mig.sessions[0]
    uploader.immich.find_assets_by_filename.return_value = candidates
    item = {"id": 42, "filename": "a.jpg", "type": "photo", "time": 1_700_000_000}
    assert mig._process_one_asset(item, tmp_path, uploader)[0] is None
    assert mig.stats.failed == 1
    uploader.immich.upload_asset.assert_not_called()


def test_missing_live_motion_remains_retryable(tmp_path):
    syno = MagicMock()
    still = tmp_path / "still.HEIC"
    still.write_bytes(b"heic")
    syno.download_live_photo.return_value = (still, None)
    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    assert mig._process_one_asset(_LIVE_ITEM, tmp_path, uploader)[0] is None
    assert mig.stats.failed == 1
    assert mig.checkpoint.is_uploaded("cyrille", "12534") is None
    assert still.exists()
    uploader.immich.upload_asset.assert_not_called()


def test_failed_motion_upload_does_not_complete_or_delete_live_photo(tmp_path):
    syno = MagicMock()
    still = tmp_path / "still.HEIC"
    motion = tmp_path / "motion.MOV"
    still.write_bytes(b"heic")
    motion.write_bytes(b"mov")
    syno.download_live_photo.return_value = (still, motion)
    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.return_value = (None, False, "duplicate_type_mismatch")
    assert mig._process_one_asset(_LIVE_ITEM, tmp_path, uploader)[0] is None
    assert mig.stats.failed == 1
    assert mig.checkpoint.is_uploaded("cyrille", "12534") is None
    assert uploader.immich.upload_asset.call_count == 1
    assert uploader.immich.upload_asset.call_args.kwargs["expected_type"] == "VIDEO"
    assert still.exists() and motion.exists()


def test_failed_live_photo_in_old_completed_album_is_retried(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    uploader = mig.sessions[0]
    uploader.immich.create_album.return_value = "album"
    uploader.immich.add_assets_to_album.return_value = (1, 0)
    mig._asset_index["cyrille"] = {"a.jpg": [("ext", None, "lib")]}
    syno.list_items.return_value = [
        {"id": 42, "filename": "a.jpg", "owner_user_id": 1}
    ]
    mig.checkpoint.mark_failed("cyrille", "42", "download_failed")
    mig.checkpoint.mark_album_done("local-cyrille-3")
    mig._process_album({"id": 3, "name": "Trip", "owner_user_id": 1})
    assert mig.checkpoint.is_uploaded("cyrille", "42") == "ext"
    assert not mig.checkpoint.has_failed_items()
    assert mig.stats.linked == 1


def test_live_item_named_mov_uploads_still_with_image_extension(tmp_path):
    syno = MagicMock()
    still = tmp_path / "12534_IMG_7688.HEIC"
    motion = tmp_path / "12534_IMG_7688.MOV"
    still.write_bytes(b"heic")
    motion.write_bytes(b"mov")
    syno.download_live_photo.return_value = (still, motion)
    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.side_effect = [("motion", False, None), ("still", False, None)]
    mig._process_one_asset({**_LIVE_ITEM, "filename": "IMG_7688.MOV"}, tmp_path, uploader)
    assert uploader.immich.upload_asset.call_args.kwargs["original_filename"] == "IMG_7688.HEIC"


def test_transfer_timing_covers_download_and_upload(tmp_path):
    from unittest.mock import patch
    syno = MagicMock()
    path = tmp_path / "image.JPG"
    path.write_bytes(b"jpeg")
    syno.download.return_value = path
    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.return_value = ("id", False, None)
    with patch("synmich.core.migrator.time.perf_counter", side_effect=[1.0, 3.0, 4.0, 9.0]):
        mig._process_one_asset({"id": 42, "filename": "image.JPG"}, tmp_path, uploader)
    assert mig.stats.download_seconds == 2.0
    assert mig.stats.upload_seconds == 5.0
    assert mig.stats.downloaded_bytes == 4


def test_migration_closes_connections_even_on_failure(tmp_path):
    from unittest.mock import patch
    mig = _migrator(tmp_path, MagicMock())
    with patch.object(mig, "run_albums", side_effect=RuntimeError("failed")):
        with pytest.raises(RuntimeError):
            mig.run()
    mig.sessions[0].syno.close_downloads.assert_called_once()
    mig.sessions[0].immich.close.assert_called_once()
    assert any("Transfer totals" in msg for msg in mig.stats.last_messages)


def test_eta_and_rate_reset_when_starting_another_album():
    from unittest.mock import patch
    stats = MigrationStats(start_time=1.0, items_total=100, items_done=100)
    with patch("synmich.core.migrator.time.time", return_value=3600.0):
        stats.begin_items(100)
    stats.items_done = 10
    with patch("synmich.core.migrator.time.time", return_value=3601.0):
        assert stats.elapsed_seconds() == 3600.0
        assert stats.eta_seconds() == 9.0
        assert stats.rate_per_minute() == 600.0


def test_external_mode_links_same_named_copy_by_synology_folder(tmp_path):
    syno = MagicMock()
    syno.get_folder_path.return_value = "/PhotoLibrary/2026/05"
    mig = _migrator(tmp_path, syno)
    mig.external_library_mode = True
    candidates = [
        ("lib-copy", "2026-05-22T14:59:08+00:00", "lib",
         "/mnt/syno/u/PhotoLibrary/2026/05/38-26-062.jpg", "2026-05-22T14:59:08.000Z"),
        ("req-copy", "2026-05-22T12:59:08+00:00", "lib",
         "/mnt/syno/u/PhotoRequest/Reportage/38-26-062.jpg", "2026-05-22T12:59:08.000Z"),
    ]
    mig._asset_index["cyrille"] = {"38-26-062.jpg": candidates}
    uploader = mig.sessions[0]
    uploader.immich.find_assets_by_filename.return_value = candidates
    uploader.syno = syno
    item = {"id": 264264, "filename": "38-26-062.jpg", "type": "photo",
            "time": 1779469148, "folder_id": 6380, "owner_user_id": 2}
    assert mig._process_one_asset(item, tmp_path, uploader)[0] == "lib-copy"
    assert mig.stats.linked == 1
    syno.get_folder_path.assert_called_once_with(6380, team=False)
    uploader.immich.upload_asset.assert_not_called()


def test_timeline_with_failure_is_not_marked_done_and_retries_only_failed(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.work_dir = tmp_path
    uploader = mig.sessions[0]
    ok_file = tmp_path / "ok.jpg"
    ok_file.write_bytes(b"ok")
    retry_file = tmp_path / "retry.jpg"
    retry_file.write_bytes(b"retry")
    items = [
        {"id": 1, "filename": "ok.jpg", "type": "photo", "owner_user_id": 1},
        {"id": 2, "filename": "retry.jpg", "type": "photo", "owner_user_id": 1},
    ]
    syno.list_items.return_value = items
    syno.download.side_effect = [ok_file, None]
    uploader.immich.upload_asset.return_value = ("imm-1", False, None)

    mig.run_timeline()

    assert mig.checkpoint.is_timeline_done("cyrille") is False
    assert mig.checkpoint.is_uploaded("cyrille", "1") == "imm-1"
    assert mig.checkpoint.has_failed_items(["2"], user="cyrille") is True

    # Second run retries only item 2 and marks timeline done.
    syno.download.reset_mock()
    syno.download.side_effect = [retry_file]
    uploader.immich.upload_asset.return_value = ("imm-2", False, None)

    mig.run_timeline()

    syno.download.assert_called_once()
    assert syno.download.call_args.args[0]["id"] == 2
    assert mig.checkpoint.is_timeline_done("cyrille") is True
    assert mig.checkpoint.is_uploaded("cyrille", "2") == "imm-2"
    assert mig.checkpoint.has_failed_items(user="cyrille") is False


def test_previously_completed_timeline_reopens_when_failed_items_exist(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.work_dir = tmp_path
    uploader = mig.sessions[0]
    retry_file = tmp_path / "retry.jpg"
    retry_file.write_bytes(b"retry")
    syno.list_items.return_value = [
        {"id": 1, "filename": "ok.jpg", "type": "photo", "owner_user_id": 1},
        {"id": 2, "filename": "retry.jpg", "type": "photo", "owner_user_id": 1},
    ]
    syno.download.return_value = retry_file
    uploader.immich.upload_asset.return_value = ("imm-2", False, None)

    # Simulate a v2.4.2 checkpoint that marked timeline done despite a failure.
    mig.checkpoint.mark_uploaded("cyrille", "1", "imm-1")
    mig.checkpoint.mark_failed("cyrille", "2", "download_failed")
    mig.checkpoint.mark_timeline_done("cyrille")

    mig.run_timeline()

    syno.download.assert_called_once()
    assert syno.download.call_args.args[0]["id"] == 2
    assert mig.checkpoint.is_uploaded("cyrille", "2") == "imm-2"
    assert mig.checkpoint.is_timeline_done("cyrille") is True
    assert mig.checkpoint.has_failed_items(user="cyrille") is False

    # Subsequent run skips immediately without listing items again.
    syno.list_items.reset_mock()
    mig.run_timeline()
    syno.list_items.assert_not_called()


def test_shared_space_with_failure_is_not_marked_done_and_reopens_old_checkpoint(tmp_path):
    syno = MagicMock()
    mig = _migrator(tmp_path, syno)
    mig.work_dir = tmp_path
    mig.include_shared_space = True
    uploader = mig.sessions[0]
    retry_file = tmp_path / "team.jpg"
    retry_file.write_bytes(b"team")
    items = [
        {"id": 90, "filename": "team.jpg", "type": "photo", "owner_user_id": 0},
    ]
    syno.list_shared_space_items.return_value = items
    syno.download.return_value = None

    mig.run_shared_space()

    assert mig.checkpoint.is_shared_space_done() is False
    assert mig.checkpoint.has_failed_items(["90"]) is True

    # Simulate a v2.4.2 checkpoint where shared_space_done was already True.
    mig.checkpoint.mark_shared_space_done()
    syno.download.return_value = retry_file
    uploader.immich.upload_asset.return_value = ("imm-90", False, None)

    mig.run_shared_space()

    assert mig.checkpoint.is_shared_space_done() is True
    assert mig.checkpoint.is_uploaded("cyrille", "90") == "imm-90"
    assert mig.checkpoint.has_failed_items() is False

    # Subsequent run skips without listing shared space again.
    syno.list_shared_space_items.reset_mock()
    mig.run_shared_space()
    syno.list_shared_space_items.assert_not_called()


def test_duplicate_upload_is_logged(tmp_path, caplog):
    import logging

    syno = MagicMock()
    photo = tmp_path / "dup.jpg"
    photo.write_bytes(b"jpeg")
    syno.download.return_value = photo
    mig = _migrator(tmp_path, syno)
    uploader = mig.sessions[0]
    uploader.immich.upload_asset.return_value = ("imm-dup", True, None)

    with caplog.at_level(logging.INFO, logger="synmich"):
        asset_id, _ = mig._process_one_asset(
            {"id": 77, "filename": "dup.jpg", "type": "photo"}, tmp_path, uploader
        )

    assert asset_id == "imm-dup"
    assert mig.stats.duplicate == 1
    assert any(
        "Duplicate (already in Immich): dup.jpg" in rec.message and "imm-dup" in rec.message
        for rec in caplog.records
    )


def test_completed_timeline_not_reopened_by_another_users_failure(tmp_path):
    syno_a = MagicMock()
    syno_b = MagicMock()
    mig = _migrator(tmp_path, syno_a)
    bob = UserSession("bob", syno_b, MagicMock(), 2, "immich-2")
    mig.sessions.append(bob)
    mig.sessions_by_name["bob"] = bob
    mig.syno_id_to_session[2] = bob

    mig.checkpoint.mark_timeline_done("cyrille")
    mig.checkpoint.mark_timeline_done("bob")
    mig.checkpoint.mark_failed("bob", "55", "http_502")
    syno_b.list_items.return_value = [
        {"id": 55, "filename": "b.jpg", "type": "photo", "owner_user_id": 2}
    ]
    photo = tmp_path / "b.jpg"
    photo.write_bytes(b"jpeg")
    syno_b.download.return_value = photo
    bob.immich.upload_asset.return_value = ("imm-55", False, None)

    mig.run_timeline()

    syno_a.list_items.assert_not_called()
    syno_b.list_items.assert_called_once()
    assert mig.checkpoint.is_uploaded("bob", "55") == "imm-55"
