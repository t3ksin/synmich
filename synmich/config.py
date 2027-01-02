"""synmich configuration management."""

import copy
import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

_CONFIG_LOCK = threading.RLock()


def get_config_dir(create: bool = True) -> Path:
    """Return the config dir based on OS."""
    if os.name == "nt":  # Windows
        base = Path(os.environ.get("APPDATA") or "~/.config")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config")
    path = base.expanduser() / "synmich"
    if create:
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, stat.S_IRWXU)
        except OSError:
            pass
    return path


def get_config_file() -> Path:
    return get_config_dir() / "config.yaml"


def get_checkpoint_file() -> Path:
    return get_config_dir() / "checkpoint.json"


def get_log_file() -> Path:
    return get_config_dir() / "migration.log"


DEFAULT_CONFIG: Dict[str, Any] = {
    "synology": {
        "url": "",
        "verify_ssl": False,
    },
    "immich": {
        "url": "",
    },
    # List of {name, syno_username, syno_password, immich_api_key}
    "users": [],
    "migration": {
        "include_albums": True,
        "include_timeline": True,
        # Which albums to migrate:
        #   all    - every album (default; still filtered by
        #            filters.include_albums_regex if set)
        #   select - only the albums chosen interactively, stored in
        #            selected_albums below (see `synmich migrate --select`)
        "albums_mode": "all",
        # Passphrases (or local-<user>-<id> keys) of the albums to migrate
        # when albums_mode == "select". Filled by the interactive selector.
        "selected_albums": [],
        # How to handle shared Synology albums:
        #   link      - one shared album in Immich, preserves owner +
        #               cross-user permissions (default, recommended)
        #   duplicate - each user gets their own copy of the album
        #               with only their own photos
        #   ignore    - skip shared albums entirely
        "shared_albums_mode": "link",
        # External-library mode: set True when your photos are already in
        # Immich through an *external library* (Immich reads them in place,
        # e.g. a mounted Synology share). synmich then matches each Synology
        # photo to the existing asset by filename + capture date and adds it
        # to the album WITHOUT re-uploading — avoiding the duplicate copy that
        # Immich's checksum dedup can't catch for external assets (see
        # immich-app/immich#7804). Unmatched photos are reported for retry.
        "external_library_mode": False,
        # Opt in to uploading unmatched photos (may create external duplicates).
        "external_library_fallback_upload": False,
        "include_shared_space": True,
        "sync_metadata": True,
        # Name of the user who becomes owner of Shared Space photos
        "shared_space_owner": "",
        # Default Immich role for users with "view" permission on Syno
        # (users with "upload" permission always become "editor")
        "share_role": "editor",
    },
    "execution": {
        "mode": "parallel",  # parallel | sequential
        "workers": 4,
        "max_retries": 5,
        "retry_backoff_seconds": 3,
        # Only deletes LOCAL temporary files after upload.
        # Synology NAS files are NEVER modified.
        "delete_after_upload": True,
        "verbose": False,
    },
    "filters": {
        "include_albums_regex": "",
        "exclude_albums_regex": "",
        "min_date": "",
        "max_date": "",
        "include_videos": True,
        "max_file_size_mb": 0,  # 0 = no limit
    },
    "paths": {
        "work_dir": "./synmich_backup",
    },
    "schedule": {
        "enabled": False,
        "interval_hours": 24,
    },
    "backup_presets": [],
}


def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge overlay onto a copy of base (dicts only)."""
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(out.get(k), dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load YAML config, merged with defaults.

    Missing file → {} so callers can detect first-run. A present file is
    deep-merged onto DEFAULT_CONFIG so older configs pick up new keys
    (execution, filters, albums_mode, …) instead of KeyError.
    """
    if path is None:
        path = get_config_dir(create=False) / "config.yaml"
    if not path.exists():
        return {}
    with _CONFIG_LOCK:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        return copy.deepcopy(DEFAULT_CONFIG)
    return _deep_merge(copy.deepcopy(DEFAULT_CONFIG), data)


def save_config(
    data: Dict[str, Any], path: Optional[Path] = None
) -> None:
    """Save config atomically as UTF-8 YAML with 0600 permissions."""
    if path is None:
        path = get_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = yaml.safe_dump(
        data,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )
    with _CONFIG_LOCK:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=".config-",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(serialized)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            try:
                os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            os.replace(str(tmp_path), str(path))
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def validate_config(data: Dict[str, Any]) -> List[str]:
    """Return the list of validation errors."""
    errors = []

    if not data.get("synology", {}).get("url"):
        errors.append("synology.url is missing")
    if not data.get("immich", {}).get("url"):
        errors.append("immich.url is missing")

    users = data.get("users", [])
    if not users:
        errors.append("No user configured")

    for i, u in enumerate(users):
        prefix = f"users[{i}]"
        if not u.get("name"):
            errors.append(f"{prefix}.name is missing")
        if not u.get("syno_username"):
            errors.append(f"{prefix}.syno_username is missing")
        if not u.get("syno_password"):
            errors.append(f"{prefix}.syno_password is missing")
        if not u.get("immich_api_key"):
            errors.append(f"{prefix}.immich_api_key is missing")

    mig = data.get("migration", {})

    # Validate shared_albums_mode
    sam = mig.get("shared_albums_mode", "link")
    if sam not in ("link", "duplicate", "ignore"):
        errors.append(
            f"migration.shared_albums_mode='{sam}' "
            f"must be 'link', 'duplicate', or 'ignore'"
        )

    # Validate albums_mode (which albums to migrate)
    am = mig.get("albums_mode", "all")
    if am not in ("all", "select"):
        errors.append(
            f"migration.albums_mode='{am}' "
            f"must be 'all' or 'select'"
        )

    if mig.get("include_shared_space"):
        owner = mig.get("shared_space_owner")
        if owner and owner not in [u.get("name") for u in users]:
            errors.append(
                f"migration.shared_space_owner='{owner}' "
                f"not found in users"
            )

    return errors

