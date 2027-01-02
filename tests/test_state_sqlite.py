"""Tests for the v3.0.0 SQLite MigrationState and retry-failed-only mode."""

import json
from unittest.mock import MagicMock

from synmich.core.checkpoint import Checkpoint
from synmich.core.migrator import Migrator, MigrationControl, MigrationStats, UserSession
from synmich.core.state import MigrationState, classify_error_code


def test_classify_error_code():
    assert classify_error_code("http_502: Bad Gateway") == "http_502"
    assert classify_error_code("api_error 117 {json}") == "api_error_117"
    assert classify_error_code("external_match_not_found") == "external_match_not_found"
    assert classify_error_code("download_failed") == "download_failed"
    assert classify_error_code("") == "unknown"


def test_v2_json_checkpoint_auto_migrates_to_sqlite(tmp_path):
    legacy = tmp_path / "abc123.json"
    legacy.write_text(
        json.dumps(
            {
                "syno_to_immich": {"alice": {"1": "imm-1", "2": "imm-2"}},
                "albums_done": ["alb-a"],
                "timeline_done": {"alice": True},
                "shared_space_done": True,
                "failed_items": {"alice": {"2": "http_502", "3": "http_502: overload"}},
                "counters": {"uploaded": 2, "duplicate": 1, "linked": 0, "failed": 2},
            }
        ),
        encoding="utf-8",
    )

    cp = Checkpoint(path=legacy)
    try:
        assert cp.path == tmp_path / "abc123.sqlite3"
        assert (tmp_path / "abc123.json.v2-backup").exists()
        assert cp.is_uploaded("alice", "1") == "imm-1"
        assert cp.is_album_done("alb-a") is True
        assert cp.is_timeline_done("alice") is True
        assert cp.is_shared_space_done() is True
        # Stale failure for item 2 (already uploaded) was dropped; item 3 kept.
        assert cp.unresolved_failed_items() == {"alice": {"3": "http_502: overload"}}
        summary = cp.get_summary()
        assert summary["uploaded"] == 2
        assert summary["duplicate"] == 1
        assert summary["unresolved_failed"] == 1
    finally:
        cp.close()


def test_failures_duplicates_queries_and_csv_export(tmp_path):
    st = MigrationState(tmp_path / "state.sqlite3")
    try:
        st.record_migrated(
            "alice", "10", "imm-10", status="duplicate", filename="dup.jpg", scope_key="alb1"
        )
        st.record_failed(
            "alice", "11", "http_502: bad gateway", filename="f1.jpg", scope_key="timeline:alice"
        )
        st.record_failed(
            "alice", "11", "http_502: still overloaded", filename="f1.jpg", scope_key="timeline:alice"
        )
        st.record_failed(
            "bob", "20", "external_match_not_found", filename="f2.heic", scope_key="alb2"
        )

        breakdown = st.failure_breakdown()
        assert breakdown == {"http_502": 1, "external_match_not_found": 1}

        fails = st.list_failures(error_code="http_502")
        assert fails["total"] == 1
        assert fails["items"][0]["attempts"] == 2
        assert fails["items"][0]["filename"] == "f1.jpg"

        dups = st.list_duplicates(user="alice")
        assert dups["total"] == 1
        assert dups["items"][0]["immich_id"] == "imm-10"

        csv_fail = st.export_csv("failures")
        assert "f1.jpg" in csv_fail and "http_502" in csv_fail
        csv_dup = st.export_csv("duplicates")
        assert "dup.jpg" in csv_dup and "imm-10" in csv_dup

        # Recovering item 11 clears it from failures.
        st.record_migrated("alice", "11", "imm-11", status="uploaded", filename="f1.jpg")
        assert st.list_failures(user="alice")["total"] == 0
    finally:
        st.close()


def test_migrator_retry_failed_only_targets_only_failed_items(tmp_path):
    syno = MagicMock()
    immich = MagicMock()
    cp = Checkpoint(path=tmp_path / "cp.sqlite3")
    session = UserSession("alice", syno, immich, 1, "imm-user-1")

    photo_fail = tmp_path / "fail.jpg"
    photo_fail.write_bytes(b"jpeg")
    items = [
        {"id": 1, "filename": "ok.jpg", "type": "photo", "owner_user_id": 1},
        {"id": 2, "filename": "fail.jpg", "type": "photo", "owner_user_id": 1},
        {"id": 3, "filename": "never_tried.jpg", "type": "photo", "owner_user_id": 1},
    ]
    syno.list_items.return_value = items
    syno.download.return_value = photo_fail
    immich.upload_asset.return_value = ("imm-2", False, None)

    cp.mark_uploaded("alice", "1", "imm-1", filename="ok.jpg")
    cp.mark_failed("alice", "2", "http_502", filename="fail.jpg", scope_key="timeline:alice")

    mig = Migrator(
        config={"migration": {}, "execution": {"mode": "sequential"}},
        sessions=[session],
        checkpoint=cp,
        stats=MigrationStats(),
        control=MigrationControl(),
        retry_failed_only=True,
    )
    mig.work_dir = tmp_path
    mig.run_timeline()

    # Only item 2 was downloaded & uploaded; item 3 (not failed) was skipped!
    syno.download.assert_called_once()
    assert syno.download.call_args.args[0]["id"] == 2
    assert cp.is_uploaded("alice", "2") == "imm-2"
    assert cp.is_uploaded("alice", "3") is None
    assert cp.has_failed_items(user="alice") is False
    cp.close()
