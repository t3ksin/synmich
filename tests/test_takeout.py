"""Unit tests for Google Takeout multi-ZIP matching and streaming migration."""

import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

from synmich.core.checkpoint import Checkpoint
from synmich.core.migrator import MigrationControl, MigrationStats
from synmich.sources.takeout import TakeoutMigrator
from synmich.sources.takeout_matcher import scan_takeout


def _make_zip(path: Path, files: dict) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            if isinstance(content, dict):
                zf.writestr(name, json.dumps(content))
            elif isinstance(content, str):
                zf.writestr(name, content.encode("utf-8"))
            else:
                zf.writestr(name, content)
    return path


def test_cross_zip_sidecar_matching_and_46char_truncation(tmp_path):
    long_name = "IMG_20240715_very_long_vacation_filename_123456.jpg"
    trunc_json = f"{(long_name + '.supplemental-metadata')[:46]}.json"

    _make_zip(
        tmp_path / "takeout-001.zip",
        {
            f"Takeout/Google Photos/Photos de 2024/{long_name}": b"\xff\xd8\xffJPEG1",
            "Takeout/Google Photos/Photos from 2023/IMG_001(1).jpg": b"\xff\xd8\xffNUM1",
            "Takeout/Google Photos/Corbeille/deleted.jpg": b"\xff\xd8\xffDEL",
        },
    )
    _make_zip(
        tmp_path / "takeout-002.zip",
        {
            # Sidecar in a DIFFERENT zip!
            f"Takeout/Google Photos/Photos de 2024/{trunc_json}": {
                "photoTakenTime": {"timestamp": "1721040000"},
                "description": "Summer trip",
                "geoData": {"latitude": 46.5197, "longitude": 6.6323},
                "favorited": True,
            },
            "Takeout/Google Photos/Photos from 2023/IMG_001.jpg(1).json": {
                "photoTakenTime": {"timestamp": "1700000000"},
            },
            # Same photo also present in a named album with metadata.json title override
            f"Takeout/Google Photos/Vacances_2024/{long_name}": b"\xff\xd8\xffJPEG1",
            "Takeout/Google Photos/Vacances_2024/metadata.json": {"title": "Vacances 2024"},
        },
    )

    summary = scan_takeout([tmp_path])

    assert summary.archives_scanned == 2
    assert summary.trashed_skipped == 1
    assert summary.total_media == 2  # long_name deduplicated across year + album
    assert summary.json_matched == 2
    assert summary.dates_restored == 2
    assert summary.gps_restored == 1
    assert summary.favorites_count == 1
    assert summary.albums == {"Vacances 2024": 1}

    by_name = {it.filename: it for it in summary.items}
    assert by_name[long_name].metadata.description == "Summer trip"
    assert by_name[long_name].metadata.latitude == 46.5197
    assert by_name[long_name].albums == {"Vacances 2024"}
    assert by_name["IMG_001(1).jpg"].metadata.taken_timestamp == 1700000000.0


def test_edited_modes_and_multilingual_suffix(tmp_path):
    _make_zip(
        tmp_path / "takeout.zip",
        {
            "Takeout/Google Photos/Photos from 2024/DSC001.JPG": b"\xff\xd8\xffORIG",
            "Takeout/Google Photos/Photos from 2024/DSC001-modifié.JPG": b"\xff\xd8\xffEDIT",
            "Takeout/Google Photos/Photos from 2024/DSC001.JPG.supplemental-metadata.json": {
                "photoTakenTime": {"timestamp": "1710000000"},
            },
        },
    )

    both = scan_takeout([tmp_path], edited_mode="both")
    assert both.total_media == 2
    assert both.json_matched == 2  # edited inherits original sidecar

    edited_only = scan_takeout([tmp_path], edited_mode="edited-only")
    assert [it.filename for it in edited_only.items] == ["DSC001-modifié.JPG"]
    assert edited_only.edited_skipped == 1

    orig_only = scan_takeout([tmp_path], edited_mode="original-only")
    assert [it.filename for it in orig_only.items] == ["DSC001.JPG"]
    assert orig_only.edited_skipped == 1


def test_live_photo_pairing_and_takeout_migrator_upload_and_retry(tmp_path):
    _make_zip(
        tmp_path / "takeout.zip",
        {
            "Takeout/Google Photos/My Album/IMG_7688.HEIC": b"\x00\x00\x00\x18ftypheic",
            "Takeout/Google Photos/My Album/IMG_7688.MP4": b"\x00\x00\x00\x18ftypqt  ",
            "Takeout/Google Photos/My Album/IMG_7688.HEIC.json": {
                "photoTakenTime": {"timestamp": "1705000000"},
                "description": "Live beach",
                "geoData": {"latitude": 43.3, "longitude": 5.4},
                "favorited": True,
                "archived": True,
            },
            "Takeout/Google Photos/Photos from 2024/fail.jpg": b"\xff\xd8\xffFAIL",
        },
    )

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    immich = MagicMock()
    immich.create_album.return_value = "alb-1"
    immich.add_assets_to_album.return_value = (1, 0)
    # First run: motion + still succeed, fail.jpg fails
    immich.upload_asset.side_effect = [
        ("vid-1", False, None),
        ("still-1", False, None),
        (None, False, "http_502: overload"),
    ]
    immich.update_asset.return_value = True

    stats = MigrationStats()
    mig = TakeoutMigrator(
        [tmp_path],
        "jeffrey",
        immich,
        cp,
        stats,
        MigrationControl(),
        workers=1,
    )
    summary = mig.run()

    assert summary.live_photos_paired == 1
    assert stats.uploaded == 1
    assert stats.failed == 1
    assert stats.albums_done == 1
    immich.create_album.assert_called_once_with("My Album")
    immich.add_assets_to_album.assert_called_once_with("alb-1", ["still-1"])
    immich.update_asset.assert_called_once()
    upd_kwargs = immich.update_asset.call_args.kwargs
    assert upd_kwargs["description"] == "Live beach"
    assert upd_kwargs["latitude"] == 43.3
    assert upd_kwargs["is_archived"] is True

    # Retry failed only: should ONLY upload fail.jpg!
    immich.upload_asset.reset_mock()
    immich.upload_asset.side_effect = [("imm-fail-recovered", False, None)]
    stats2 = MigrationStats()
    mig2 = TakeoutMigrator(
        [tmp_path],
        "jeffrey",
        immich,
        cp,
        stats2,
        MigrationControl(),
        workers=1,
        retry_failed_only=True,
    )
    mig2.run()

    assert immich.upload_asset.call_count == 1
    assert immich.upload_asset.call_args.kwargs["original_filename"] == "fail.jpg"
    assert stats2.uploaded == 1
    assert stats2.failed == 0
    assert cp.has_failed_items(source="takeout", user="jeffrey") is False
    cp.close()
