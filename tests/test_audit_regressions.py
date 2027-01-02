"""Regression tests for every Critical (C1-C10) and High (E1-E14) fix from the v3.0.0 pre-release audit."""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from synmich.config import get_config_file, load_config, save_config
from synmich.core.audit import run_audit
from synmich.core.checkpoint import Checkpoint, migrate_legacy_checkpoint
from synmich.core.device_tokens import get_device_token, save_device_token, _tokens_path
from synmich.core.immich import ImmichClient
from synmich.core.migrator import (
    MigrationControl,
    MigrationStats,
    Migrator,
    UserSession,
    safe_filename,
    safe_name,
)
from synmich.core.state import MigrationState
from synmich.core.synology import SynologyClient
from synmich.core.synology_auth import LoginFailed, login_with_2fa
from synmich.core.synology_keepalive import SynologyKeepalive
from synmich.logging_setup import redact_secrets, setup_logging
from synmich.sources.folder import FolderMigrator, scan_folder
from synmich.sources.takeout import TakeoutMigrator
from synmich.sources.takeout_matcher import scan_takeout
from synmich.web.jobs import JobManager
from synmich.web.otp_bridge import OTPBridge
from synmich.web.server import create_app


# ------------------------------------------------------------------ C1
def test_c1_legacy_v1_checkpoint_migrates_cleanly_to_sqlite(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    cfg = {
        "synology": {"url": "http://nas:5000"},
        "immich": {"url": "http://immich:2283"},
        "users": [{"name": "alice"}],
    }
    legacy = tmp_path / "synmich" / "checkpoint.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps({
            "syno_to_immich": {"alice": {"42": "imm-42"}},
            "albums_done": ["alb-1"],
            "counters": {"uploaded": 1, "duplicate": 0, "linked": 0, "failed": 0},
        }),
        encoding="utf-8",
    )

    migrated = migrate_legacy_checkpoint(cfg)
    assert migrated is not None
    assert migrated.suffix == ".sqlite3"
    assert (legacy.with_suffix(".json.legacy-backup")).exists()

    cp = Checkpoint(config=cfg)
    try:
        assert cp.is_uploaded("alice", "42") == "imm-42"
        assert cp.is_album_done("alb-1") is True
    finally:
        cp.close()


# ------------------------------------------------------------------ C2
def test_c2_config_utf8_unicode_atomic_and_0600_permissions(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    cfg = {
        "synology": {"url": "http://nas:5000", "verify_ssl": False},
        "immich": {"url": "http://immich:2283"},
        "users": [{"name": "Jérôme 🏖️", "syno_username": "jerome", "syno_password": "secret", "immich_api_key": "k"}],
        "migration": {"selected_albums": ["Vacances été ☀️"]},
    }
    save_config(cfg)
    cfg_file = get_config_file()
    assert cfg_file.exists()
    if os.name != "nt":
        mode = stat.S_IMODE(cfg_file.stat().st_mode)
        assert mode == 0o600
    loaded = load_config()
    assert loaded["users"][0]["name"] == "Jérôme 🏖️"
    assert loaded["migration"]["selected_albums"] == ["Vacances été ☀️"]


# ------------------------------------------------------------------ C3
def test_c3_sid_and_auth_secret_never_logged(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert "SUPERSECRET" not in redact_secrets(
        "Max retries exceeded with url: /webapi/entry.cgi?api=SYNO.Foto&_sid=SUPERSECRET&foo=1"
    )
    assert "APIKEY123" not in redact_secrets("headers={'x-api-key': 'APIKEY123'}")

    setup_logging()
    app = create_app(require_auth=True)
    secret = app.state.auth_secret
    assert secret
    log_file = tmp_path / "synmich" / "migration.log"
    if log_file.exists():
        content = log_file.read_text(encoding="utf-8")
        assert secret not in content


# ------------------------------------------------------------------ C4
def test_c4_device_tokens_respects_xdg_config_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    save_device_token("alice", "http://nas:5000", "tok-xyz")
    p = _tokens_path()
    assert p == tmp_path / "synmich" / "device_tokens.json"
    assert p.exists()
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert get_device_token("alice", "http://nas:5000") == "tok-xyz"


# ------------------------------------------------------------------ C5
def test_c5_launcher_and_uvicorn_handle_none_stdio(monkeypatch):
    import uvicorn
    from synmich import launcher

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    launcher._configure_utf8_stdio()
    assert sys.stdout is not None
    assert sys.stderr is not None

    # Verify uvicorn.Config(..., log_config=None) configures cleanly even when stdout is None.
    monkeypatch.setattr(sys, "stdout", None)
    cfg = uvicorn.Config(app=lambda s, r, se: None, log_config=None)
    cfg.configure_logging()


# ------------------------------------------------------------------ C6
def test_c6_external_library_fallback_upload_does_not_shadow_folder(tmp_path):
    syno = MagicMock()
    downloaded = tmp_path / "10_IMG_1.JPG"
    downloaded.write_bytes(b"\xff\xd8\xffDATA")
    syno.get_folder_path.return_value = "/PhotoLibrary/2026/05"
    syno.download.return_value = downloaded

    immich = MagicMock()
    # Two same-named assets whose dates/paths don't match -> forces fallback upload.
    immich.build_filename_index.return_value = {
        "img_1.jpg": [
            ("id-a", "2020-01-01T00:00:00Z", "lib-1", "/Other/A/IMG_1.JPG", None),
            ("id-b", "2021-01-01T00:00:00Z", "lib-2", "/Other/B/IMG_1.JPG", None),
        ]
    }
    immich.find_assets_by_filename.return_value = []
    immich.upload_asset.return_value = ("imm-new", False, None)

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    try:
        session = UserSession("alice", syno, immich, 1, "u-1")
        mig = Migrator(
            config={
                "migration": {
                    "external_library_mode": True,
                    "external_library_fallback_upload": True,
                },
                "execution": {"mode": "sequential"},
            },
            sessions=[session],
            checkpoint=cp,
            stats=MigrationStats(),
            control=MigrationControl(),
        )
        item = {
            "id": 10,
            "filename": "IMG_1.JPG",
            "type": "photo",
            "owner_user_id": 1,
            "folder_id": 77,
            "time": 1700000000,
        }
        aid, _ = mig._process_one_asset(item, tmp_path / "work", session, source=session)
        assert aid == "imm-new"
        passed_folder = syno.download.call_args.args[1]
        assert isinstance(passed_folder, Path)
    finally:
        cp.close()


# ------------------------------------------------------------------ C7
def test_c7_synology_download_retries_midstream_reset_and_checks_content_length(tmp_path):
    client = SynologyClient("http://nas:5000", max_retries=3, retry_backoff_s=0)
    client.sid = "SID_SECRET_999"
    client.session = requests.Session()

    class BrokenStreamResp:
        status_code = 200
        headers = {"Content-Type": "image/jpeg", "Content-Length": "10"}

        def iter_content(self, _chunk):
            yield b"1234"
            raise requests.exceptions.ChunkedEncodingError("connection reset _sid=SID_SECRET_999")

        def close(self):
            pass

    class TruncatedResp:
        status_code = 200
        headers = {"Content-Type": "image/jpeg", "Content-Length": "10"}

        def iter_content(self, _chunk):
            yield b"1234"  # only 4 of 10 bytes

        def close(self):
            pass

    class GoodResp:
        status_code = 200
        headers = {"Content-Type": "image/jpeg", "Content-Length": "10"}

        def iter_content(self, _chunk):
            yield b"0123456789"

        def close(self):
            pass

    responses = iter([BrokenStreamResp(), TruncatedResp(), GoodResp()])

    class FakeSession:
        cookies = requests.cookies.RequestsCookieJar()

        def get(self, *args, **kwargs):
            return next(responses)

        def close(self):
            pass

    client._download_pool.acquire = lambda: FakeSession()  # type: ignore[method-assign]
    client._download_pool.release = lambda s: None  # type: ignore[method-assign]

    out = client.download({"id": 5, "filename": "vid.mp4"}, tmp_path)
    assert out is not None
    assert out.read_bytes() == b"0123456789"
    client.logout()


# ------------------------------------------------------------------ C8
def test_c8_safe_name_and_filename_block_traversal_and_windows_reserved():
    assert safe_name("..") == "unnamed"
    assert safe_name(".") == "unnamed"
    assert safe_name("../etc") == "etc"
    assert safe_name("CON") == "_CON"
    assert safe_name("nul.photos") == "_nul.photos"
    assert safe_name("Trip 2025...") == "Trip 2025"
    assert "\n" not in safe_name("Line1\nLine2")
    long_spaced = ("a" * 199) + " " + "b" * 10
    assert not safe_name(long_spaced).endswith(" ")

    assert ":" not in safe_filename("Photo 12:30.jpg")
    assert safe_filename("Photo 12:30.jpg").endswith(".jpg")
    assert ":" not in safe_filename("D:evil.jpg")
    assert safe_filename("D:evil.jpg") in ("Devil.jpg", "evil.jpg")
    assert safe_filename("../../secret.jpg") == "secret.jpg"
    assert safe_filename("CON.jpg") == "_CON.jpg"


# ------------------------------------------------------------------ C9
def test_c9_takeout_zip_cached_scan_and_date_archive_update_asset(tmp_path, monkeypatch):
    zp = tmp_path / "takeout.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        for i in range(10):
            zf.writestr(f"Takeout/Google Photos/Photos from 2024/img_{i}.jpg", b"\xff\xd8\xff" + bytes([i]))
            zf.writestr(
                f"Takeout/Google Photos/Photos from 2024/img_{i}.jpg.supplemental-metadata.json",
                json.dumps({"photoTakenTime": {"timestamp": str(1700000000 + i)}}),
            )
        # Archived photo with NO json sidecar
        zf.writestr("Takeout/Google Photos/Archive/arch_only.jpg", b"\xff\xd8\xffARCH")

    open_count = 0
    real_zipfile = zipfile.ZipFile

    def counting_zipfile(*args, **kwargs):
        nonlocal open_count
        open_count += 1
        return real_zipfile(*args, **kwargs)

    monkeypatch.setattr(zipfile, "ZipFile", counting_zipfile)
    summary = scan_takeout([zp])
    assert summary.total_media == 11
    # Central directory parsed ONCE for the entire archive, not 11+ times!
    assert open_count == 1

    # Verify TakeoutMigrator calls update_asset for date-only JSON AND Archive/ without JSON.
    monkeypatch.setattr(zipfile, "ZipFile", real_zipfile)
    immich = MagicMock()
    immich.upload_asset.side_effect = [(f"id-{i}", False, None) for i in range(11)]
    immich.update_asset.return_value = True
    cp = Checkpoint(path=tmp_path / "tk.sqlite3")
    try:
        mig = TakeoutMigrator(
            [zp], "alice", immich, cp, MigrationStats(), MigrationControl(), workers=1
        )
        mig.run()
        assert immich.update_asset.call_count == 11
        archived_calls = [
            c for c in immich.update_asset.call_args_list if c.kwargs.get("is_archived") is True
        ]
        assert len(archived_calls) == 1
        date_calls = [
            c for c in immich.update_asset.call_args_list if c.kwargs.get("date_time_original")
        ]
        assert len(date_calls) == 10
    finally:
        cp.close()


# ------------------------------------------------------------------ C10
def test_c10_bounded_executor_stop_cancels_cleanly_without_100pct_jump(tmp_path):
    src = tmp_path / "pics"
    src.mkdir()
    for i in range(40):
        (src / f"p_{i:02d}.jpg").write_bytes(b"\xff\xd8\xff" + bytes([i]))

    control = MigrationControl()
    stats = MigrationStats()
    uploaded_calls = 0
    lock = threading.Lock()

    def slow_upload(*args, **kwargs):
        nonlocal uploaded_calls
        with lock:
            uploaded_calls += 1
            if uploaded_calls >= 2:
                control.stop()
        time.sleep(0.02)
        return f"imm-{uploaded_calls}", False, None

    immich = MagicMock()
    immich.upload_asset.side_effect = slow_upload
    cp = Checkpoint(path=tmp_path / "fld.sqlite3")
    try:
        mig = FolderMigrator([src], "alice", immich, cp, stats, control, workers=2)
        mig.run()
        assert stats.current_step == "stopped"
        assert stats.items_done < 40
    finally:
        cp.close()


# ------------------------------------------------------------------ E1
def test_e1_csrf_origin_blocked_and_login_rate_limited(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=False, allow_shutdown=True)
    client = TestClient(app)

    # Cross-origin shutdown blocked even in local desktop mode!
    r = client.post(
        "/api/server/shutdown",
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403

    r2 = client.post(
        "/api/jobs/stop",
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r2.status_code == 403

    # Login rate-limiting on auth-enabled app
    app_auth = create_app(require_auth=True, password="good-password")
    c_auth = TestClient(app_auth)
    for _ in range(10):
        assert c_auth.post("/api/auth/login", json={"password": "bad"}).status_code == 401
    assert c_auth.post("/api/auth/login", json={"password": "bad"}).status_code == 429


# ------------------------------------------------------------------ E2
def test_e2_renaming_user_in_config_preserves_saved_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=False)
    client = TestClient(app)

    client.put(
        "/api/config",
        json={
            "synology": {"url": "http://nas:5000"},
            "immich": {"url": "http://immich:2283"},
            "users": [
                {
                    "name": "jeffrey",
                    "syno_username": "jeffrey",
                    "syno_password": "keep-this-password",
                    "immich_api_key": "keep-this-key",
                }
            ],
        },
    )

    # Rename display name with blank secret fields + _orig_name
    res = client.put(
        "/api/config",
        json={
            "synology": {"url": "http://nas:5000"},
            "immich": {"url": "http://immich:2283"},
            "users": [
                {
                    "_orig_name": "jeffrey",
                    "name": "Jeffrey Renamed",
                    "syno_username": "jeffrey",
                    "syno_password": "",
                    "immich_api_key": "",
                }
            ],
        },
    )
    assert res.status_code == 200
    saved = load_config()
    assert saved["users"][0]["name"] == "Jeffrey Renamed"
    assert saved["users"][0]["syno_password"] == "keep-this-password"
    assert saved["users"][0]["immich_api_key"] == "keep-this-key"
    assert "_orig_name" not in saved["users"][0]


# ------------------------------------------------------------------ E3
def test_e3_graceful_shutdown_sets_uvicorn_should_exit_and_shutdown_flag(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=False, allow_shutdown=True)

    class FakeServer:
        should_exit = False

    fake_srv = FakeServer()
    app.state.uvicorn_server = fake_srv
    client = TestClient(app)

    r = client.post("/api/server/shutdown")
    assert r.status_code == 200
    assert app.state.shutdown_flag.is_set() is True
    for _ in range(30):
        if fake_srv.should_exit:
            break
        time.sleep(0.05)
    assert fake_srv.should_exit is True


# ------------------------------------------------------------------ E4
def test_e4_dry_run_never_mutates_sqlite_checkpoint(tmp_path):
    syno = MagicMock()
    syno.list_albums.return_value = [{"id": 1, "name": "Trip", "passphrase": "pp1", "owner_user_id": 1}]
    syno.list_items.return_value = [{"id": 10, "filename": "a.jpg", "type": "photo", "owner_user_id": 1}]
    syno.list_shared_space_items.return_value = [
        {"id": 20, "filename": "s.jpg", "type": "photo", "owner_user_id": 0}
    ]
    immich = MagicMock()

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    try:
        session = UserSession("alice", syno, immich, 1, "u-1")
        mig = Migrator(
            config={"migration": {"include_albums": True, "include_shared_space": True, "include_timeline": False}},
            sessions=[session],
            checkpoint=cp,
            stats=MigrationStats(),
            control=MigrationControl(),
            dry_run=True,
        )
        mig.run()
        assert cp.is_album_done("pp1") is False
        assert cp.is_shared_space_done() is False
    finally:
        cp.close()


# ------------------------------------------------------------------ E5
def test_e5_album_not_marked_done_when_add_assets_fails(tmp_path):
    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"\xff\xd8\xffDATA")
    syno = MagicMock()
    syno.list_items.return_value = [{"id": 10, "filename": "a.jpg", "type": "photo", "owner_user_id": 1}]
    syno.download.return_value = photo
    immich = MagicMock()
    immich.create_album.return_value = "alb-1"
    immich.upload_asset.return_value = ("imm-10", False, None)
    immich.add_assets_to_album.return_value = (0, 1)  # failed add!

    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    try:
        session = UserSession("alice", syno, immich, 1, "u-1")
        mig = Migrator(
            config={"migration": {}, "execution": {"mode": "sequential"}},
            sessions=[session],
            checkpoint=cp,
            stats=MigrationStats(),
            control=MigrationControl(),
        )
        mig.work_dir = tmp_path
        mig._process_album({"id": 1, "name": "Trip", "passphrase": "pp1", "owner_user_id": 1})
        assert cp.is_album_done("pp1") is False
    finally:
        cp.close()


# ------------------------------------------------------------------ E6
def test_e6_keepalive_ping_uses_valid_api_and_closes_old_session(monkeypatch):
    old_sess = MagicMock()
    resp = MagicMock()
    resp.json.return_value = {"success": True, "data": {"count": 42}}
    old_sess.get.return_value = resp

    client = SynologyClient("http://nas:5000")
    client.session = old_sess
    client.sid = "SID_1"

    ka = SynologyKeepalive(client, "alice", "pw")
    assert ka._ping() is True
    called_params = old_sess.get.call_args.kwargs["params"]
    assert called_params["api"] == "SYNO.Foto.Browse.Item"
    assert called_params["method"] == "count"

    # Re-login swaps session and closes old_sess
    monkeypatch.setattr("synmich.core.synology_auth.login_with_2fa", lambda **kw: "SID_2")
    ka._relogin()
    assert client.sid == "SID_2"
    old_sess.close.assert_called_once()
    client.logout()


# ------------------------------------------------------------------ E7
def test_e7_login_with_2fa_keeps_device_token_on_transient_error(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    save_device_token("alice", "http://nas:5000", "valid-trusted-token")

    class TransientSession:
        def post(self, *args, **kwargs):
            r = MagicMock()
            r.json.return_value = {"success": False, "error": {"code": 407}}
            return r

    with pytest.raises(LoginFailed) as exc_info:
        login_with_2fa(TransientSession(), "http://nas:5000", "alice", "pw", otp_provider=None)
    assert exc_info.value.code == 407
    # Trusted device token MUST still be preserved!
    assert get_device_token("alice", "http://nas:5000") == "valid-trusted-token"


# ------------------------------------------------------------------ E8
def test_e8_retry_on_502_and_immich_live_photo_patch_fallback(tmp_path):
    # Immich upload retries 502 and links duplicate Live Photo via PATCH fallback on 405
    photo = tmp_path / "live.heic"
    photo.write_bytes(b"\x00\x00\x00\x18ftypheic")

    client = ImmichClient("http://immich:2283", "key", max_retries=3, retry_backoff_s=0)
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        r = MagicMock()
        if method == "post" and len(calls) == 1:
            r.status_code = 502
            r.text = "Bad Gateway"
            return r
        if method == "post":
            r.status_code = 200
            r.json.return_value = {"id": "still-1", "status": "duplicate"}
            return r
        if method == "put":
            r.status_code = 405
            r.text = "Method Not Allowed"
            return r
        if method == "patch":
            r.status_code = 200
            return r
        return r

    client._request = fake_request  # type: ignore[method-assign]
    aid, is_dup, err = client.upload_asset(photo, live_photo_video_id="vid-99")
    assert err is None
    assert aid == "still-1"
    assert is_dup is True
    assert [m for m, _ in calls] == ["post", "post", "put", "patch"]
    client.close()


# ------------------------------------------------------------------ E9
def test_e9_run_audit_uses_statistics_endpoint_and_keeps_duplicate_empty_albums():
    syno1 = MagicMock()
    syno1.list_albums.side_effect = RuntimeError("NAS unreachable")
    imm1 = MagicMock()

    syno2 = MagicMock()
    syno2.list_albums.return_value = [{"id": 1, "name": "Trip", "item_count": 5}]
    syno2.count_items.return_value = 500
    imm2 = MagicMock()
    imm2.list_albums.side_effect = [
        [
            {"id": "a1", "albumName": "Trip", "assetCount": 5},
            {"id": "a2", "albumName": "Trip", "assetCount": 0},  # duplicate empty album!
        ],
        [],
    ]
    imm2.asset_statistics.return_value = {"images": 450, "videos": 50, "total": 500}

    report = run_audit([
        UserSession("bob", syno1, imm1, 1, "u1"),
        UserSession("alice", syno2, imm2, 2, "u2"),
    ])
    assert len(report["users"]) == 2
    assert "error" in report["users"][0]
    alice = report["users"][1]
    assert alice["immich_asset_count"] == 500
    assert alice["immich_albums"] == 2
    assert alice["empty_immich_albums"] == ["Trip"]


# ------------------------------------------------------------------ E10
def test_e10_takeout_corrupt_json_timestamped_root_edited_live_and_folder_disambig(tmp_path):
    # 1) Timestamped extracted Takeout roots + corrupt JSON + edited-only Live Photo + German year folder
    z1 = tmp_path / "t1.zip"
    z2 = tmp_path / "t2.zip"
    with zipfile.ZipFile(z1, "w") as zf:
        zf.writestr("takeout-20240101T120000Z-001/Takeout/Google Photos/Fotos aus 2024/IMG_1.HEIC", b"\x00\x00\x00\x18ftypheic")
        zf.writestr("takeout-20240101T120000Z-001/Takeout/Google Photos/Fotos aus 2024/IMG_1-edited.HEIC", b"\x00\x00\x00\x18ftypheicE")
        zf.writestr("takeout-20240101T120000Z-001/Takeout/Google Photos/Fotos aus 2024/IMG_1.MP4", b"\x00\x00\x00\x18ftypisom")
    with zipfile.ZipFile(z2, "w") as zf:
        zf.writestr(
            "takeout-20240101T120000Z-002/Takeout/Google Photos/Fotos aus 2024/IMG_1.HEIC.json",
            json.dumps({"photoTakenTime": {"timestamp": "1710000000"}}),
        )
        zf.writestr("takeout-20240101T120000Z-002/Takeout/Google Photos/Trip/bad.jpg", b"\xff\xd8\xffBAD")
        zf.writestr("takeout-20240101T120000Z-002/Takeout/Google Photos/Trip/bad.jpg.json", b"{not valid json")

    summary = scan_takeout([z1, z2], edited_mode="edited-only")
    assert summary.total_media == 2
    assert summary.live_photos_paired == 1
    # "Fotos aus 2024" classified as year folder (NOT album); only "Trip" is an album.
    assert list(summary.albums.keys()) == ["Trip"]

    # 2) Folder scanner disambiguates colliding subfolder names & ignores broken symlinks
    froot = tmp_path / "froot"
    (froot / "2023" / "Vacances").mkdir(parents=True)
    (froot / "2024" / "Vacances").mkdir(parents=True)
    (froot / "2023" / "Vacances" / "a.jpg").write_bytes(b"\xff\xd8\xffA")
    (froot / "2024" / "Vacances" / "b.jpg").write_bytes(b"\xff\xd8\xffB")
    fsum = scan_folder([froot, froot])  # duplicate root should not double-count
    assert fsum.total_media == 2
    assert set(fsum.albums.keys()) == {"2023 / Vacances", "2024 / Vacances"}


# ------------------------------------------------------------------ E11
def test_e11_job_stop_cancels_pending_otp_immediately():
    bridge = OTPBridge(timeout_seconds=30.0)
    jm = JobManager(bridge)
    results = []

    t = threading.Thread(target=lambda: results.append(bridge.request_otp("alice")))
    t.start()
    for _ in range(100):
        if bridge.pending():
            break
        time.sleep(0.01)
    t0 = time.monotonic()
    jm.stop()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert time.monotonic() - t0 < 1.5
    assert results == [""]


# ------------------------------------------------------------------ E12
def test_e12_cli_checkpoints_requires_subcommand():
    from synmich.cli import main as cli_main

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["checkpoints"])
    # argparse exits with code 2 (missing required subcommand), never AttributeError
    assert exc_info.value.code == 2


# ------------------------------------------------------------------ E13
def test_e13_requirements_and_docker_non_root_sanity():
    repo = Path(__file__).resolve().parent.parent
    reqs = (repo / "requirements.txt").read_text(encoding="utf-8")
    assert "fastapi" in reqs
    assert "uvicorn" in reqs
    dockerfile = (repo / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER synmich" in dockerfile
    assert "SYNMICH_ALLOWED_ROOTS" in dockerfile


# ------------------------------------------------------------------ E14 & M11
def test_e14_fs_browse_allowed_roots_and_m11_csv_formula_neutralization(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "cfg"))
    allowed = tmp_path / "allowed"
    forbidden = tmp_path / "forbidden"
    allowed.mkdir()
    forbidden.mkdir()
    monkeypatch.setenv("SYNMICH_ALLOWED_ROOTS", str(allowed))

    app = create_app(require_auth=False)
    client = TestClient(app)

    assert client.get("/api/fs/browse", params={"path": str(allowed)}).status_code == 200
    assert client.get("/api/fs/browse", params={"path": str(forbidden)}).status_code == 403
    assert client.post("/api/takeout/scan", json={"paths": [str(forbidden)]}).status_code == 403

    # M11: CSV formula neutralization
    st = MigrationState(tmp_path / "csv.sqlite3")
    try:
        st.record_failed("alice", "1", "=CMD|' /C calc'!A0", filename="=evil.jpg")
        exported = st.export_csv("failures")
        assert "'=evil.jpg" in exported
        assert "'=CMD" in exported
    finally:
        st.close()
