"""Unit tests for v3.0.0 full-edition features:
- AdaptiveThrottle on HTTP 502/503/429
- Synology description & favorite metadata sync
- Incremental Sync mode (sync_mode=True)
- Synology <-> Immich Audit (run_audit)
- Local Folder / Apple Photos importer (scan_folder & FolderMigrator + Live Photos + sharing)
- Takeout album sharing + /api/folder/scan endpoint
"""

from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from synmich.core.audit import run_audit
from synmich.core.checkpoint import Checkpoint
from synmich.core.migrator import Migrator, MigrationControl, MigrationStats, UserSession
from synmich.core.throttle import AdaptiveThrottle
from synmich.sources.folder import FolderMigrator, scan_folder
from synmich.sources.takeout import TakeoutMigrator
from synmich.web.server import create_app


def test_adaptive_throttle_scales_up_and_recovers():
    th = AdaptiveThrottle(enabled=True, initial_delay_s=0.5, max_delay_s=4.0, recovery_threshold=2)
    assert th.current_delay_s == 0.0
    assert th.on_overload(502) == 0.5
    assert th.on_overload(502) == 1.0
    assert th.on_overload(503) == 2.0
    assert th.on_overload(504) == 4.0
    assert th.on_overload(502) == 4.0  # capped

    # 2 consecutive successes halve delay
    th.on_success()
    assert th.current_delay_s == 4.0
    th.on_success()
    assert th.current_delay_s == 2.0
    for _ in range(10):
        th.on_success()
    assert th.current_delay_s == 0.0


def test_synology_metadata_sync_transfers_description_and_favorite(tmp_path):
    syno = MagicMock()
    photo = tmp_path / "sunset.jpg"
    photo.write_bytes(b"\xff\xd8\xffJPEG")
    syno.download.return_value = photo
    immich = MagicMock()
    immich.upload_asset.return_value = ("imm-1", False, None)
    immich.update_asset.return_value = True

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    session = UserSession("alice", syno, immich, 1, "u-1")
    mig = Migrator(
        config={"migration": {"sync_metadata": True}, "execution": {"mode": "sequential"}},
        sessions=[session],
        checkpoint=cp,
        stats=MigrationStats(),
        control=MigrationControl(),
    )
    item = {
        "id": 99,
        "filename": "sunset.jpg",
        "type": "photo",
        "owner_user_id": 1,
        "additional": {"description": "Lake Geneva sunset", "rating": 5},
    }
    aid, _ = mig._process_one_asset(item, tmp_path, session)
    assert aid == "imm-1"
    assert immich.upload_asset.call_args.kwargs["is_favorite"] is True
    immich.update_asset.assert_called_once_with(
        "imm-1", description="Lake Geneva sunset", is_favorite=True
    )
    cp.close()


def test_sync_mode_scans_completed_timeline_and_uploads_only_new_items(tmp_path):
    syno = MagicMock()
    immich = MagicMock()
    new_photo = tmp_path / "new.jpg"
    new_photo.write_bytes(b"\xff\xd8\xffNEW")
    syno.list_items.return_value = [
        {"id": 1, "filename": "old.jpg", "type": "photo", "owner_user_id": 1},
        {"id": 2, "filename": "new.jpg", "type": "photo", "owner_user_id": 1},
    ]
    syno.download.return_value = new_photo
    immich.upload_asset.return_value = ("imm-2", False, None)

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    cp.mark_uploaded("alice", "1", "imm-1", filename="old.jpg")
    cp.mark_timeline_done("alice")

    session = UserSession("alice", syno, immich, 1, "u-1")
    mig = Migrator(
        config={"migration": {}, "execution": {"mode": "sequential"}},
        sessions=[session],
        checkpoint=cp,
        stats=MigrationStats(),
        control=MigrationControl(),
        sync_mode=True,
    )
    mig.work_dir = tmp_path
    mig.run_timeline()

    syno.download.assert_called_once()
    assert syno.download.call_args.args[0]["id"] == 2
    assert cp.is_uploaded("alice", "2") == "imm-2"
    cp.close()


def test_run_audit_reports_matched_incomplete_missing_and_empty(tmp_path):
    syno = MagicMock()
    syno.list_albums.return_value = [
        {"id": 1, "name": "Complete", "item_count": 10},
        {"id": 2, "name": "Partial", "item_count": 20},
        {"id": 3, "name": "Missing", "item_count": 5},
    ]
    syno.count_items.return_value = 35

    immich = MagicMock()
    immich.list_albums.side_effect = [
        [
            {"id": "a1", "albumName": "Complete", "assetCount": 10},
            {"id": "a2", "albumName": "Partial", "assetCount": 15},
            {"id": "a3", "albumName": "EmptyAlbum", "assetCount": 0},
        ],
        [],
    ]
    immich.search_assets.return_value = {"assets": {"total": 25}}

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    cp.mark_failed("alice", "99", "http_502", filename="x.jpg")
    session = UserSession("alice", syno, immich, 1, "u-1")

    report = run_audit([session], checkpoint=cp)
    t = report["totals"]
    assert t["matched_albums"] == 1
    assert t["mismatch_albums"] == 1
    assert t["missing_albums"] == 1
    assert t["empty_immich_albums"] == 1
    assert t["unresolved_failures"] == 1
    by_name = {a["name"]: a for a in report["users"][0]["albums"]}
    assert by_name["Partial"]["delta"] == 5
    assert by_name["Missing"]["status"] == "missing"
    cp.close()


def test_folder_importer_pairs_live_photos_creates_albums_and_shares(tmp_path):
    alb_dir = tmp_path / "AppleExport" / "Ski 2026"
    alb_dir.mkdir(parents=True)
    (alb_dir / "IMG_1001.HEIC").write_bytes(b"\x00\x00\x00\x18ftypheic")
    (alb_dir / "IMG_1001.MOV").write_bytes(b"\x00\x00\x00\x18ftypqt  ")
    (alb_dir / "IMG_1002.JPG").write_bytes(b"\xff\xd8\xffJPEG")

    summary = scan_folder([tmp_path / "AppleExport"])
    assert summary.total_media == 2
    assert summary.live_photos_paired == 1
    assert summary.albums == {"Ski 2026": 2}

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    immich = MagicMock()
    immich.upload_asset.side_effect = [
        ("vid-1", False, None),
        ("still-1", False, None),
        ("img-2", False, None),
    ]
    immich.create_album.return_value = "alb-ski"
    immich.add_assets_to_album.return_value = (2, 0)
    immich.share_album.return_value = True

    stats = MigrationStats()
    mig = FolderMigrator(
        [tmp_path / "AppleExport"],
        "jeffrey",
        immich,
        cp,
        stats,
        MigrationControl(),
        workers=1,
        share_with=[("roberta", "uid-roberta")],
    )
    mig.run()

    assert stats.uploaded == 2
    assert stats.albums_done == 1
    immich.create_album.assert_called_once_with("Ski 2026")
    immich.share_album.assert_called_once_with("alb-ski", "uid-roberta", role="editor")
    cp.close()


def test_takeout_album_sharing_and_folder_scan_api(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "cfg"))
    # Takeout album sharing
    tk_dir = tmp_path / "Takeout" / "Google Photos" / "SharedTrip"
    tk_dir.mkdir(parents=True)
    (tk_dir / "p1.jpg").write_bytes(b"\xff\xd8\xffDATA")

    cp = Checkpoint(path=tmp_path / "tk.sqlite3")
    immich = MagicMock()
    immich.upload_asset.return_value = ("a1", False, None)
    immich.create_album.return_value = "alb-1"
    immich.add_assets_to_album.return_value = (1, 0)
    immich.share_album.return_value = True

    mig = TakeoutMigrator(
        [tmp_path / "Takeout"],
        "jeffrey",
        immich,
        cp,
        MigrationStats(),
        MigrationControl(),
        workers=1,
        share_with=[("roberta", "uid-roberta")],
    )
    mig.run()
    immich.share_album.assert_called_once_with("alb-1", "uid-roberta", role="editor")
    cp.close()

    # FastAPI /api/folder/scan
    app = create_app(require_auth=False)
    client = TestClient(app)
    res = client.post("/api/folder/scan", json={"paths": [str(tmp_path / "Takeout")]})
    assert res.status_code == 200
    assert res.json()["total_media"] == 1

    # Schedule & Backup Presets endpoints
    sched = client.put("/api/schedule", json={"enabled": True, "interval_hours": 12})
    assert sched.status_code == 200
    assert sched.json()["enabled"] is True
    assert sched.json()["interval_hours"] == 12.0
    client.put("/api/schedule", json={"enabled": False, "interval_hours": 12})

    pr = client.post(
        "/api/backup/presets",
        json={
            "name": "Family Albums",
            "dest": "/data/family",
            "all_mode": False,
            "selected_albums": ["alb-1", "alb-2"],
            "owner_only": False,
            "include_timeline": False,
        },
    )
    assert pr.status_code == 200
    assert len(pr.json()["presets"]) == 1
    assert client.get("/api/backup/presets").json()["presets"][0]["name"] == "Family Albums"
    assert client.delete("/api/backup/presets/Family Albums").json()["presets"] == []
