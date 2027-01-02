"""Tests for Synmich v3.0.0 FastAPI Web UI backend."""

import json
import threading
import zipfile

from fastapi.testclient import TestClient

from synmich.core.checkpoint import Checkpoint
from synmich.web.otp_bridge import OTPBridge
from synmich.web.server import create_app


def test_health_and_static_index(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=False)
    client = TestClient(app)

    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    idx = client.get("/")
    assert idx.status_code == 200
    assert "Synmich" in idx.text


def test_auth_middleware_enforces_password(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=True, password="secret-password")
    client = TestClient(app)

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/config").status_code == 401

    bad = client.post("/api/auth/login", json={"password": "wrong"})
    assert bad.status_code == 401

    ok = client.post("/api/auth/login", json={"password": "secret-password"})
    assert ok.status_code == 200
    assert client.get("/api/config").status_code == 200


def test_config_roundtrip_preserves_secrets_when_blank(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=False)
    client = TestClient(app)

    res = client.put(
        "/api/config",
        json={
            "synology": {"url": "192.168.0.2:5000", "verify_ssl": False},
            "immich": {"url": "192.168.0.2:2283"},
            "users": [
                {
                    "name": "jeffrey",
                    "syno_username": "jeffrey",
                    "syno_password": "my-secret-password",
                    "immich_api_key": "my-secret-key",
                }
            ],
        },
    )
    assert res.status_code == 200
    redacted = res.json()["config"]
    assert redacted["synology"]["url"] == "http://192.168.0.2:5000"
    assert redacted["users"][0]["syno_password"] == ""
    assert redacted["users"][0]["has_syno_password"] is True
    assert redacted["users"][0]["has_immich_api_key"] is True

    # Re-saving with blank secrets keeps the existing stored credentials.
    res2 = client.put("/api/config", json=redacted)
    assert res2.status_code == 200
    assert res2.json()["errors"] == []


def test_state_failures_duplicates_and_csv_endpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = create_app(require_auth=False)
    client = TestClient(app)

    # Seed config + SQLite checkpoint
    client.put(
        "/api/config",
        json={
            "synology": {"url": "http://nas:5000", "verify_ssl": False},
            "immich": {"url": "http://immich:2283"},
            "users": [{"name": "alice", "syno_username": "alice", "syno_password": "pw", "immich_api_key": "k"}],
        },
    )
    from synmich.config import load_config
    cp = Checkpoint(config=load_config())
    cp.mark_failed("alice", "100", "http_502: overload", filename="bad.jpg", scope_key="timeline:alice")
    cp.mark_uploaded("alice", "101", "imm-101", was_duplicate=True, filename="dup.jpg")
    cp.close()

    fails = client.get("/api/state/failures").json()
    assert fails["total"] == 1
    assert fails["breakdown"] == {"http_502": 1}

    dups = client.get("/api/state/duplicates").json()
    assert dups["total"] == 1
    assert dups["items"][0]["filename"] == "dup.jpg"

    csv_res = client.get("/api/state/export.csv?kind=failures")
    assert csv_res.status_code == 200
    assert "bad.jpg" in csv_res.text


def test_takeout_scan_and_fs_browse_endpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    zp = tmp_path / "takeout-001.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("Takeout/Google Photos/Trip/a.jpg", b"\xff\xd8\xffDATA")
        zf.writestr(
            "Takeout/Google Photos/Trip/a.jpg.json",
            json.dumps({"photoTakenTime": {"timestamp": "1700000000"}}),
        )

    app = create_app(require_auth=False)
    client = TestClient(app)

    br = client.get("/api/fs/browse", params={"path": str(tmp_path)})
    assert br.status_code == 200
    assert any(z["name"] == "takeout-001.zip" for z in br.json()["zips"])
    assert len(br.json()["roots"]) >= 1

    # Shutdown endpoint is blocked unless explicitly enabled for local desktop mode.
    assert client.post("/api/server/shutdown").status_code == 403

    scan = client.post("/api/takeout/scan", json={"paths": [str(tmp_path)]})
    assert scan.status_code == 200
    body = scan.json()
    assert body["total_media"] == 1
    assert body["albums_count"] == 1
    assert body["dates_restored"] == 1


def test_otp_bridge_unblocks_waiting_worker():
    import time

    bridge = OTPBridge(timeout_seconds=5.0)
    received = []

    worker = threading.Thread(target=lambda: received.append(bridge.request_otp("jeffrey")))
    worker.start()

    # Wait until challenge is registered
    for _ in range(200):
        pending = bridge.pending()
        if pending:
            cid = pending[0]["challenge_id"]
            assert bridge.submit_otp(cid, "654321") is True
            break
        time.sleep(0.01)
    worker.join(timeout=2)
    assert received == ["654321"]
    assert bridge.pending() == []
