"""Checkpoint v2 (v1.1.0): one checkpoint per unique configuration.

Before v1.1.0:
    ~/.config/synmich/checkpoint.json   ← shared across all configs

After v1.1.0:
    ~/.config/synmich/checkpoints/
    ├── <hash>.json                     ← one checkpoint per config
    ├── index.json                      ← user-friendly metadata
    └── <hash>.lock                     ← (optional, future multi-process)

The hash is derived from the tuple (synology_url, immich_url, sorted_user_names).
Changing a user, the Synology URL, or the Immich URL → new checkpoint.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("synmich")


CHECKPOINTS_DIR_NAME = "checkpoints"
INDEX_FILE_NAME = "index.json"
LEGACY_CHECKPOINT_NAME = "checkpoint.json"


def _config_hash(config: Dict[str, Any]) -> str:
    """Compute a stable hash identifying this config.

    Based on:
    - Synology URL
    - Immich URL
    - Sorted list of user names

    These 3 dimensions are the "axes" of a migration. Changing them
    means we're migrating something different, hence a new checkpoint.
    """
    syno_url = (
        config.get("synology", {}).get("url")
        or config.get("synology", {}).get("base_url", "")
    )
    immich_url = (
        config.get("immich", {}).get("url")
        or config.get("immich", {}).get("base_url", "")
    )
    user_names = sorted([
        u.get("name", "") for u in config.get("users", [])
    ])

    payload = json.dumps({
        "synology": syno_url.rstrip("/"),
        "immich": immich_url.rstrip("/"),
        "users": user_names,
    }, sort_keys=True).encode("utf-8")

    return hashlib.sha256(payload).hexdigest()[:12]


def _config_description(config: Dict[str, Any]) -> str:
    """User-friendly description of a config (for the index)."""
    syno_url = (
        config.get("synology", {}).get("url")
        or config.get("synology", {}).get("base_url", "?")
    )
    user_names = [u.get("name", "") for u in config.get("users", [])]
    return f"{syno_url} → {', '.join(user_names)}"


def get_checkpoints_dir() -> Path:
    """Directory where checkpoints are stored."""
    from synmich.config import get_config_dir
    d = get_config_dir() / CHECKPOINTS_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_checkpoint_path_for_config(config: Dict[str, Any]) -> Path:
    """Return the SQLite checkpoint path for this config (v3.0.0)."""
    h = _config_hash(config)
    return get_checkpoints_dir() / f"{h}.sqlite3"


def get_legacy_json_checkpoint_path_for_config(config: Dict[str, Any]) -> Path:
    """Return the v2.x JSON checkpoint path for this config."""
    h = _config_hash(config)
    return get_checkpoints_dir() / f"{h}.json"


def _load_index() -> Dict[str, Any]:
    """Load the checkpoint index."""
    p = get_checkpoints_dir() / INDEX_FILE_NAME
    if not p.exists():
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Cannot load checkpoint index: %s", e)
        return {}


def _save_index(index: Dict[str, Any]) -> None:
    """Save the checkpoint index atomically in UTF-8."""
    p = get_checkpoints_dir() / INDEX_FILE_NAME
    fd, tmp_name = tempfile.mkstemp(
        dir=str(p.parent), prefix=".index-", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2, ensure_ascii=False)
        os.replace(str(tmp), str(p))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def update_index_for_config(config: Dict[str, Any]) -> None:
    """Update the index with this config's info."""
    h = _config_hash(config)
    index = _load_index()
    index[h] = {
        "description": _config_description(config),
        "synology_url": (
            config.get("synology", {}).get("url")
            or config.get("synology", {}).get("base_url", "")
        ),
        "immich_url": (
            config.get("immich", {}).get("url")
            or config.get("immich", {}).get("base_url", "")
        ),
        "users": [u.get("name", "") for u in config.get("users", [])],
        "last_used": datetime.now().isoformat(timespec="seconds"),
    }
    _save_index(index)


def list_all_checkpoints() -> List[Dict[str, Any]]:
    """List all available checkpoints with their metadata."""
    from synmich.core.state import MigrationState

    index = _load_index()
    out = []
    for h, meta in index.items():
        sqlite_path = get_checkpoints_dir() / f"{h}.sqlite3"
        json_path = get_checkpoints_dir() / f"{h}.json"
        if sqlite_path.exists():
            try:
                st = MigrationState(sqlite_path)
                summary = st.get_summary()
                st.close()
                counters = {
                    "uploaded": summary["uploaded"],
                    "duplicate": summary["duplicate"],
                    "linked": summary["linked"],
                    "failed": summary["unresolved_failed"],
                }
                albums_done = summary["albums_done"]
            except Exception:
                counters = {}
                albums_done = 0
            out.append({
                "hash": h,
                "path": str(sqlite_path),
                "description": meta.get("description", "?"),
                "synology_url": meta.get("synology_url", ""),
                "immich_url": meta.get("immich_url", ""),
                "users": meta.get("users", []),
                "last_used": meta.get("last_used", "?"),
                "counters": counters,
                "albums_done": albums_done,
            })
        elif json_path.exists():
            try:
                with open(json_path, encoding="utf-8") as f:
                    data = json.load(f)
                counters = data.get("counters", {})
                albums_done = len(data.get("albums_done", []))
            except Exception:
                counters = {}
                albums_done = 0
            out.append({
                "hash": h,
                "path": str(json_path),
                "description": meta.get("description", "?"),
                "synology_url": meta.get("synology_url", ""),
                "immich_url": meta.get("immich_url", ""),
                "users": meta.get("users", []),
                "last_used": meta.get("last_used", "?"),
                "counters": counters,
                "albums_done": albums_done,
            })
    return sorted(out, key=lambda x: x["last_used"], reverse=True)


def delete_checkpoint(hash_or_prefix: str) -> bool:
    """Delete a checkpoint by its hash (or prefix)."""
    cps = list_all_checkpoints()
    matches = [c for c in cps if c["hash"].startswith(hash_or_prefix)]
    if not matches:
        return False
    if len(matches) > 1:
        log.warning("Ambiguous hash prefix '%s', matches: %s",
                    hash_or_prefix, [m["hash"] for m in matches])
        return False

    cp = matches[0]
    p = Path(cp["path"])
    p.unlink(missing_ok=True)
    for ext in ("-wal", "-shm"):
        Path(str(p) + ext).unlink(missing_ok=True)
    (get_checkpoints_dir() / f"{cp['hash']}.json").unlink(missing_ok=True)
    (get_checkpoints_dir() / f"{cp['hash']}.sqlite3").unlink(missing_ok=True)
    # Remove from index
    index = _load_index()
    index.pop(cp["hash"], None)
    _save_index(index)
    return True


def migrate_legacy_checkpoint(config: Dict[str, Any]) -> Optional[Path]:
    """Migrate the old checkpoint.json (v1.0.x) to the v3 SQLite checkpoint.

    If ~/.config/synmich/checkpoint.json exists AND already contains
    data, import it into the SQLite checkpoint for the current config
    (via the per-config JSON staging path) without corrupting `.sqlite3`.
    """
    from synmich.config import get_checkpoint_file
    from synmich.core.state import MigrationState

    legacy = get_checkpoint_file()
    if not legacy.exists():
        return None

    try:
        with open(legacy, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    # Skip if truly empty
    has_data = (
        data.get("syno_to_immich")
        or data.get("albums_done")
        or data.get("counters", {}).get("uploaded", 0) > 0
    )
    if not has_data:
        return None

    # Compare users in the legacy checkpoint vs config
    legacy_users = set(data.get("syno_to_immich", {}).keys())
    config_users = set(u.get("name", "") for u in config.get("users", []))

    if not legacy_users.issubset(config_users) and legacy_users:
        log.warning(
            "Legacy checkpoint has users %s but current config has %s. "
            "Skipping auto-migration. Run 'synmich checkpoints migrate' manually.",
            legacy_users, config_users,
        )
        return None

    # Migrate into SQLite (never copy raw JSON onto a .sqlite3 path!)
    sqlite_path = get_checkpoint_path_for_config(config)
    if sqlite_path.exists():
        log.info("Checkpoint for current config already exists, skipping migration")
        return None

    legacy_json_target = get_legacy_json_checkpoint_path_for_config(config)
    backup = legacy.with_suffix(".json.legacy-backup")
    if not backup.exists():
        shutil.copy2(legacy, backup)
    if not legacy_json_target.exists():
        shutil.copy2(legacy, legacy_json_target)

    st = MigrationState(sqlite_path, legacy_json_path=legacy_json_target)
    st.close()
    update_index_for_config(config)

    log.info(
        "Migrated legacy checkpoint to %s (backup at %s)",
        sqlite_path.name, backup.name,
    )
    return sqlite_path


class Checkpoint:
    """SQLite-backed thread-safe checkpoint (v3.0.0) with v2 API compatibility."""

    def __init__(
        self,
        path: Optional[Path] = None,
        config: Optional[Dict[str, Any]] = None,
    ):
        """Init with an explicit path OR derived from the config.

        Automatically migrates any existing v2.x JSON checkpoint to SQLite.
        """
        from synmich.core.state import MigrationState

        legacy_json: Optional[Path] = None
        if config is not None:
            migrate_legacy_checkpoint(config)
            self.path = get_checkpoint_path_for_config(config)
            legacy_json = get_legacy_json_checkpoint_path_for_config(config)
            update_index_for_config(config)
            self._config_hash = _config_hash(config)
        elif path is not None:
            p = Path(path)
            if p.suffix == ".sqlite3":
                self.path = p
                cand = p.with_suffix(".json")
                if cand.exists():
                    legacy_json = cand
            else:
                self.path = p.with_suffix(".sqlite3")
                if p.exists():
                    legacy_json = p
            self._config_hash = None
        else:
            from synmich.config import get_checkpoint_file
            legacy_file = get_checkpoint_file()
            self.path = legacy_file.with_suffix(".sqlite3")
            if legacy_file.exists():
                legacy_json = legacy_file
            self._config_hash = None

        self.lock = threading.Lock()
        self.state = MigrationState(self.path, legacy_json_path=legacy_json)
        # Compatibility mirror for legacy callers/tests inspecting cp.data.
        self.data: Dict[str, Any] = self._build_compat_data()

    def _build_compat_data(self) -> Dict[str, Any]:
        summary = self.state.get_summary()
        return {
            "syno_to_immich": {},
            "albums_done": [],
            "timeline_done": {},
            "failed_items": self.state.unresolved_failed_by_user("synology"),
            "shared_space_done": self.state.is_scope_done("shared_space", "default"),
            "counters": {
                "uploaded": summary["uploaded"],
                "duplicate": summary["duplicate"],
                "linked": summary["linked"],
                "failed": summary["failed"],
                "skipped_already_done": summary["skipped"],
            },
        }

    def close(self) -> None:
        self.state.close()

    def save(self) -> None:
        """No-op flush: SQLite commits atomically on each mutation."""
        return None

    # Existing API (v1/v2 compat + v3 enriched metadata)
    def is_uploaded(
        self, user: str, syno_id: str, source: str = "synology"
    ) -> Optional[str]:
        return self.state.get_migrated_id(user, str(syno_id), source=source)

    def _clear_failed_locked(self, user: str, syno_id: str) -> None:
        failed_user = self.data.get("failed_items", {}).get(user)
        if failed_user is not None:
            failed_user.pop(str(syno_id), None)
            if not failed_user:
                self.data["failed_items"].pop(user, None)

    def mark_uploaded(
        self,
        user: str,
        syno_id: str,
        immich_id: str,
        was_duplicate: bool = False,
        *,
        filename: str = "",
        scope_key: str = "",
        source: str = "synology",
    ) -> None:
        """Record a syno_id -> immich_id mapping after a successful upload."""
        status = "duplicate" if was_duplicate else "uploaded"
        self.state.record_migrated(
            user,
            str(syno_id),
            immich_id,
            status=status,
            filename=filename,
            scope_key=scope_key,
            source=source,
        )
        with self.lock:
            self.data.setdefault("syno_to_immich", {}).setdefault(user, {})[
                str(syno_id)
            ] = immich_id
            self._clear_failed_locked(user, syno_id)
            self.data["counters"][status] = (
                self.data["counters"].get(status, 0) + 1
            )

    def mark_linked(
        self,
        user: str,
        syno_id: str,
        immich_id: str,
        *,
        filename: str = "",
        scope_key: str = "",
        source: str = "synology",
    ) -> None:
        """External-library mode: record matched Immich asset without upload."""
        self.state.record_migrated(
            user,
            str(syno_id),
            immich_id,
            status="linked",
            filename=filename,
            scope_key=scope_key,
            source=source,
        )
        with self.lock:
            self.data.setdefault("syno_to_immich", {}).setdefault(user, {})[
                str(syno_id)
            ] = immich_id
            self._clear_failed_locked(user, syno_id)
            self.data["counters"]["linked"] = (
                self.data["counters"].get("linked", 0) + 1
            )

    def mark_duplicate(
        self,
        user: str,
        syno_id: str,
        immich_id: str,
        *,
        filename: str = "",
        scope_key: str = "",
        source: str = "synology",
    ) -> None:
        self.mark_uploaded(
            user,
            syno_id,
            immich_id,
            was_duplicate=True,
            filename=filename,
            scope_key=scope_key,
            source=source,
        )

    def mark_failed(
        self,
        user: str,
        syno_id: str,
        error: str = "",
        *,
        filename: str = "",
        scope_key: str = "",
        error_code: str = "",
        source: str = "synology",
    ) -> None:
        self.state.record_failed(
            user,
            str(syno_id),
            error,
            filename=filename,
            scope_key=scope_key,
            error_code=error_code,
            source=source,
        )
        with self.lock:
            self.data.setdefault("failed_items", {}).setdefault(user, {})[
                str(syno_id)
            ] = error
            self.data["counters"]["failed"] = (
                self.data["counters"].get("failed", 0) + 1
            )

    def unresolved_failed_items(self) -> Dict[str, Dict[str, str]]:
        """Return failed items per user that have not since been migrated."""
        out = self.state.unresolved_failed_by_user()
        with self.lock:
            for user, failed in self.data.get("failed_items", {}).items():
                completed = self.data.get("syno_to_immich", {}).get(user, {})
                for item_id, err in failed.items():
                    if item_id not in completed:
                        out.setdefault(user, {}).setdefault(item_id, err)
        return out

    def has_failed_items(
        self,
        syno_ids: Optional[List[str]] = None,
        user: Optional[str] = None,
        source: Optional[str] = None,
        scope_key: Optional[str] = None,
    ) -> bool:
        """Whether unresolved failures exist, optionally restricted by user/ids/scope."""
        if self.state.has_failed_items(
            item_ids=syno_ids, user=user, source=source, scope_key=scope_key
        ):
            return True
        wanted = set(syno_ids) if syno_ids is not None else None
        with self.lock:
            failed_by_user = self.data.get("failed_items", {})
            users = [user] if user is not None else list(failed_by_user.keys())
            for u in users:
                failed = failed_by_user.get(u, {})
                completed = self.data.get("syno_to_immich", {}).get(u, {})
                if any(
                    item_id not in completed and (wanted is None or item_id in wanted)
                    for item_id in failed
                ):
                    return True
        return False

    def failed_item_ids(
        self,
        *,
        source: str = "synology",
        user: Optional[str] = None,
        scope_key: Optional[str] = None,
    ):
        return self.state.failed_item_ids(
            source=source, user=user, scope_key=scope_key
        )

    def is_album_done(self, passphrase: str) -> bool:
        return self.state.is_scope_done("album", passphrase)

    def mark_album_done(self, passphrase: str) -> None:
        self.state.mark_scope_done("album", passphrase)

    def is_timeline_done(self, user: str) -> bool:
        """Check if the timeline has been fully processed for this user."""
        return self.state.is_scope_done("timeline", user)

    def mark_timeline_done(self, user: str) -> None:
        """Mark the timeline as fully processed for this user."""
        self.state.mark_scope_done("timeline", user)

    def clear_timeline_done(self, user: str) -> None:
        """Mark a user's timeline incomplete so failed items are retried."""
        self.state.clear_scope_done("timeline", user)

    def is_shared_space_done(self) -> bool:
        return self.state.is_scope_done("shared_space", "default")

    def mark_shared_space_done(self) -> None:
        self.state.mark_scope_done("shared_space", "default")

    def clear_shared_space_done(self) -> None:
        self.state.clear_scope_done("shared_space", "default")

    def mark_skipped_already_done(self) -> None:
        """Increment the counter of skipped items (already migrated)."""
        self.state.bump_skipped(1)
        with self.lock:
            self.data["counters"]["skipped_already_done"] = (
                self.data["counters"].get("skipped_already_done", 0) + 1
            )

    def get_summary(self) -> Dict[str, Any]:
        """Return a summary for display."""
        return self.state.get_summary()

    def reset(self) -> None:
        """Reset the checkpoint to empty state."""
        self.state.reset()
        with self.lock:
            self.data = self._build_compat_data()


def detect_config_mismatch(
    config: Dict[str, Any],
    checkpoint_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Detect whether the current checkpoint does not match the config.

    Returns:
        None if everything is fine
        Dict with the mismatch details otherwise:
            {
                "type": "users_mismatch" | "urls_mismatch",
                "config_users": [...],
                "checkpoint_users": [...],
                ...
            }
    """
    if checkpoint_path is None:
        checkpoint_path = get_checkpoint_path_for_config(config)

    if not checkpoint_path.exists():
        return None

    try:
        if checkpoint_path.suffix == ".sqlite3":
            from synmich.core.state import MigrationState
            st = MigrationState(checkpoint_path)
            cp_users = set(st.get_summary().get("users", []))
            st.close()
        else:
            with open(checkpoint_path, encoding="utf-8") as f:
                cp_data = json.load(f)
            cp_users = set(cp_data.get("syno_to_immich", {}).keys())
    except Exception:
        return None

    config_users = set(u.get("name", "") for u in config.get("users", []))

    extra_in_cp = cp_users - config_users
    if extra_in_cp:
        return {
            "type": "extra_users_in_checkpoint",
            "config_users": sorted(list(config_users)),
            "checkpoint_users": sorted(list(cp_users)),
            "extra_in_checkpoint": sorted(list(extra_in_cp)),
        }

    return None
