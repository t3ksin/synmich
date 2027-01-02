"""Config-hashed checkpoints."""

from synmich.core.checkpoint import (
    Checkpoint,
    _config_hash,
    get_checkpoint_path_for_config,
)


def test_config_hash_stable_for_same_axes():
    cfg = {
        "synology": {"url": "http://nas:5000/"},
        "immich": {"url": "http://immich:2283"},
        "users": [{"name": "b"}, {"name": "a"}],
    }
    cfg2 = {
        "synology": {"url": "http://nas:5000"},
        "immich": {"url": "http://immich:2283"},
        "users": [{"name": "a"}, {"name": "b"}],
    }
    assert _config_hash(cfg) == _config_hash(cfg2)


def test_config_hash_changes_when_user_added():
    cfg = {
        "synology": {"url": "http://nas:5000"},
        "immich": {"url": "http://immich:2283"},
        "users": [{"name": "a"}],
    }
    cfg2 = {**cfg, "users": [{"name": "a"}, {"name": "b"}]}
    assert _config_hash(cfg) != _config_hash(cfg2)


def test_checkpoint_path_uses_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    cfg = {
        "synology": {"url": "http://nas:5000"},
        "immich": {"url": "http://immich:2283"},
        "users": [{"name": "a"}],
    }
    path = get_checkpoint_path_for_config(cfg)
    assert path.parent.name == "checkpoints"
    assert path.suffix == ".sqlite3"
    assert _config_hash(cfg) in path.name


def test_mark_uploaded_accepts_was_duplicate(tmp_path):
    cp = Checkpoint(path=tmp_path / "cp.json")
    cp.mark_uploaded("u", "1", "imm-1", was_duplicate=True)
    cp.mark_uploaded("u", "2", "imm-2", was_duplicate=False)
    summary = cp.get_summary()
    assert summary["duplicate"] == 1
    assert summary["uploaded"] == 1
    assert cp.is_uploaded("u", "1") == "imm-1"


def test_mark_linked_is_resumable_like_upload(tmp_path):
    cp = Checkpoint(path=tmp_path / "cp.json")
    cp.mark_linked("u", "9", "imm-ext")
    assert cp.is_uploaded("u", "9") == "imm-ext"
    assert cp.get_summary()["linked"] == 1
    assert cp.get_summary().get("uploaded", 0) == 0


def test_shared_space_done_flag(tmp_path):
    cp = Checkpoint(path=tmp_path / "cp.json")
    assert cp.is_shared_space_done() is False
    cp.mark_shared_space_done()
    assert cp.is_shared_space_done() is True
    cp.save()
    cp2 = Checkpoint(path=tmp_path / "cp.json")
    assert cp2.is_shared_space_done() is True
    cp2.clear_shared_space_done()
    assert cp2.is_shared_space_done() is False


def test_mark_uploaded_and_linked_clear_failed_items(tmp_path):
    cp = Checkpoint(path=tmp_path / "cp.json")
    cp.mark_failed("alice", "10", "http_502")
    cp.mark_failed("alice", "11", "external_match_not_found")
    cp.mark_failed("bob", "20", "http_502")

    assert cp.has_failed_items(user="alice") is True
    assert cp.has_failed_items(user="bob") is True
    assert cp.has_failed_items(user="charlie") is False

    cp.mark_uploaded("alice", "10", "imm-10")
    cp.mark_linked("alice", "11", "imm-11")

    assert cp.has_failed_items(user="alice") is False
    assert "alice" not in cp.data["failed_items"]
    assert cp.unresolved_failed_items() == {"bob": {"20": "http_502"}}


def test_unresolved_failed_items_filters_stale_records(tmp_path):
    cp = Checkpoint(path=tmp_path / "cp.json")
    # Simulate a legacy checkpoint where failed_items was not pruned on retry.
    cp.data["failed_items"] = {"alice": {"1": "http_502", "2": "http_502"}}
    cp.data["syno_to_immich"] = {"alice": {"1": "imm-1"}}
    assert cp.unresolved_failed_items() == {"alice": {"2": "http_502"}}


def test_clear_timeline_done(tmp_path):
    cp = Checkpoint(path=tmp_path / "cp.json")
    cp.mark_timeline_done("alice")
    assert cp.is_timeline_done("alice") is True
    cp.clear_timeline_done("alice")
    assert cp.is_timeline_done("alice") is False
