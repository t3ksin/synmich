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


def test_macos_nfd_crc32_dedup_cross_extension_and_truncated_numbered(tmp_path):
    import unicodedata

    nfd_edited = unicodedata.normalize("NFD", "DSC001-modifié.JPG")
    long_num_media = "IMG_20240715_very_long_vacation_filename_123456(1).jpg"
    long_base = "IMG_20240715_very_long_vacation_filename_123456.jpg"
    trunc_num_json = f"{(long_base + '.supplemental-metadata')[:43]}(1).json"

    _make_zip(
        tmp_path / "takeout-a.zip",
        {
            # NFD accent filename (as produced on macOS)
            "Takeout/Google Photos/Photos de 2024/DSC001.JPG": b"\xff\xd8\xffORIG",
            f"Takeout/Google Photos/Photos de 2024/{nfd_edited}": b"\xff\xd8\xffEDIT",
            "Takeout/Google Photos/Photos de 2024/DSC001.JPG.json": {
                "photoTakenTime": {"timestamp": "1710000000"},
            },
            # Cross-extension sidecar: HEIC paired with JPG.json
            "Takeout/Google Photos/Photos from 2024/IMG_5000.HEIC": b"\x00\x00\x00\x18ftypheic",
            "Takeout/Google Photos/Photos from 2024/IMG_5000.JPG.json": {
                "photoTakenTime": {"timestamp": "1715000000"},
            },
            # Truncated 46-char + numbered (1)
            f"Takeout/Google Photos/Photos from 2024/{long_num_media}": b"\xff\xd8\xffLONG",
            f"Takeout/Google Photos/Photos from 2024/{trunc_num_json}": {
                "photoTakenTime": {"timestamp": "1716000000"},
            },
            # Same filename + EXACT same byte size (10 bytes), DIFFERENT content (different CRC32)
            "Takeout/Google Photos/Photos from 2022/IMG_0001.JPG": b"\xff\xd8\xffAAAAAAA",
            "Takeout/Google Photos/Photos from 2023/IMG_0001.JPG": b"\xff\xd8\xffBBBBBBB",
        },
    )

    # edited-only mode must recognize NFD "-modifié" and drop original DSC001.JPG
    summary = scan_takeout([tmp_path], edited_mode="edited-only")
    assert summary.edited_skipped == 1
    # 5 items: edited DSC001, IMG_5000.HEIC, long_num_media, and BOTH distinct IMG_0001.JPG!
    assert summary.total_media == 5
    by_name = {}
    for it in summary.items:
        by_name.setdefault(it.filename, []).append(it)
    assert len(by_name["IMG_0001.JPG"]) == 2
    assert by_name["IMG_5000.HEIC"][0].metadata.taken_timestamp == 1715000000.0
    assert by_name[long_num_media][0].metadata.taken_timestamp == 1716000000.0


def test_takeout_end_to_end_over_real_http_immich_mock(tmp_path):
    """Full end-to-end HTTP pipeline: ZIP stream -> Immich upload -> PATCH fallback -> album -> SQLite resume."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from synmich.core.immich import ImmichClient

    _make_zip(
        tmp_path / "takeout-e2e.zip",
        {
            "Takeout/Google Photos/Alps Trip/IMG_9001.HEIC": b"\x00\x00\x00\x18ftypheicDATA",
            "Takeout/Google Photos/Alps Trip/IMG_9001.MP4": b"\x00\x00\x00\x18ftypqt  MOV",
            "Takeout/Google Photos/Alps Trip/IMG_9001.HEIC.supplemental-metadata.json": {
                "photoTakenTime": {"timestamp": "1720000000"},
                "description": "Matterhorn sunrise",
                "geoData": {"latitude": 45.9763, "longitude": 7.6586},
                "favorited": True,
                "archived": True,
            },
            "Takeout/Google Photos/Alps Trip/metadata.json": {"title": "Alps Trip"},
        },
    )

    recorded = {"uploads": [], "patches": [], "albums": [], "album_adds": []}

    class ImmichMockHandler(BaseHTTPRequestHandler):
        def _read_json(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8")) if raw else {}

        def _send(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/api/albums":
                self._send(200, [])
            else:
                self._send(200, {"id": "u1", "email": "test@local"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/api/assets":
                aid = f"asset-{len(recorded['uploads']) + 1}"
                recorded["uploads"].append({
                    "id": aid,
                    "checksum": self.headers.get("x-immich-checksum"),
                    "body_len": len(raw),
                    "has_live_link": b"livePhotoVideoId" in raw,
                    "has_hidden": b"hidden" in raw,
                })
                self._send(201, {"id": aid, "status": "created"})
            elif self.path == "/api/albums":
                payload = json.loads(raw.decode("utf-8"))
                recorded["albums"].append(payload["albumName"])
                self._send(201, {"id": "alb-99"})
            else:
                self._send(404, {})

        def do_PUT(self):
            if self.path.startswith("/api/assets/"):
                # Simulate Immich v2 rejecting PUT with 405 -> forces PATCH fallback!
                self._read_json()
                self._send(405, {"message": "Use PATCH"})
            elif self.path == "/api/albums/alb-99/assets":
                payload = self._read_json()
                recorded["album_adds"].extend(payload["ids"])
                self._send(200, [{"id": i, "success": True} for i in payload["ids"]])
            else:
                self._send(404, {})

        def do_PATCH(self):
            if self.path.startswith("/api/assets/"):
                recorded["patches"].append((self.path, self._read_json()))
                self._send(200, {"ok": True})
            else:
                self._send(404, {})

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), ImmichMockHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        cp = Checkpoint(path=tmp_path / "e2e.sqlite3")
        stats = MigrationStats()
        mig = TakeoutMigrator(
            [tmp_path / "takeout-e2e.zip"],
            "jeffrey",
            ImmichClient(url, "test-key", max_retries=1),
            cp,
            stats,
            MigrationControl(),
            workers=1,
        )
        mig.run()

        assert stats.uploaded == 1
        assert stats.failed == 0
        # 2 uploads: motion video (hidden) + still image (with livePhotoVideoId)
        assert len(recorded["uploads"]) == 2
        assert recorded["uploads"][0]["has_hidden"] is True
        assert recorded["uploads"][1]["has_live_link"] is True
        # PATCH fallback succeeded with modern visibility="archive" + GPS + description
        assert len(recorded["patches"]) == 1
        _, patch_body = recorded["patches"][0]
        assert patch_body["description"] == "Matterhorn sunrise"
        assert patch_body["latitude"] == 45.9763
        assert patch_body["visibility"] == "archive"
        assert patch_body["isFavorite"] is True
        # Album created and linked to still asset
        assert recorded["albums"] == ["Alps Trip"]
        assert recorded["album_adds"] == ["asset-2"]

        # Second run: SQLite skips everything with ZERO HTTP uploads!
        uploads_before = len(recorded["uploads"])
        stats2 = MigrationStats()
        mig2 = TakeoutMigrator(
            [tmp_path / "takeout-e2e.zip"],
            "jeffrey",
            ImmichClient(url, "test-key", max_retries=1),
            cp,
            stats2,
            MigrationControl(),
            workers=1,
        )
        mig2.run()
        assert len(recorded["uploads"]) == uploads_before
        assert stats2.skipped == 1
        cp.close()
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2)


def test_safari_extracted_takeout_2_3_and_nbsp_google_photos(tmp_path):
    """macOS Safari auto-extracts split zips into Takeout/, Takeout-2/, Takeout-3/
    and French exports use U+00A0 non-breaking space in 'Google\\xa0Photos'."""
    t1 = tmp_path / "Takeout" / "Google\xa0Photos" / "Summer 2019"
    t2 = tmp_path / "Takeout-2" / "Google\xa0Photos" / "Summer 2019"
    t1.mkdir(parents=True)
    t2.mkdir(parents=True)

    # Media in Takeout/, sidecar JSON in Takeout-2/
    (t1 / "IMG_1000.HEIC").write_bytes(b"\x00\x00\x00\x18ftypheic")
    (t2 / "IMG_1000.HEIC.supplemental-metadata.json").write_text(
        json.dumps({"photoTakenTime": {"timestamp": "1565000000"}}),
        encoding="utf-8",
    )
    (t2 / "IMG_1000.MP4").write_bytes(b"\x00\x00\x00\x18ftypqt  ")

    # Scanning the single parent directory merges Takeout + Takeout-2 cleanly!
    summary = scan_takeout([tmp_path])
    assert summary.total_media == 1
    assert summary.live_photos_paired == 1
    assert summary.json_matched == 1
    assert summary.albums == {"Summer 2019": 1}
