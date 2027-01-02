"""Synology device token management for 2FA.

A device token is issued by Synology on the first login with OTP.
It allows reconnecting later without prompting for the OTP again, as
long as Synology considers the device "trusted".

Storage:
    ~/.config/synmich/device_tokens.json
    Permissions 600 (owner read-only).

Format:
    {
      "username@base_url": "device_id_token",
      ...
    }
"""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import Optional

from synmich.config import get_config_dir

log = logging.getLogger("synmich")
_TOKENS_LOCK = threading.RLock()


def _tokens_path() -> Path:
    """Path of the device tokens storage file (respects XDG_CONFIG_HOME / APPDATA)."""
    return get_config_dir(create=False) / "device_tokens.json"


def _safe_load() -> dict:
    """Load the tokens file. Returns {} if missing or corrupted."""
    p = _tokens_path()
    if not p.exists():
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Could not read device_tokens.json: %s", e)
        return {}


def _safe_save(data: dict) -> None:
    """Save the tokens file atomically with 0600 permissions from creation."""
    p = _tokens_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(p.parent),
        prefix=".device_tokens-",
        suffix=".tmp",
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass  # Non-fatal on Windows
        os.replace(str(tmp), str(p))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _key(username: str, base_url: str) -> str:
    """Build the storage key."""
    return f"{username}@{base_url}"


def get_device_token(username: str, base_url: str) -> Optional[str]:
    """Retrieve the saved device token for this user.

    Returns None if no token is known (first connection).
    """
    with _TOKENS_LOCK:
        tokens = _safe_load()
    return tokens.get(_key(username, base_url))


def save_device_token(
    username: str, base_url: str, device_token: str
) -> None:
    """Save a new device token."""
    with _TOKENS_LOCK:
        tokens = _safe_load()
        tokens[_key(username, base_url)] = device_token
        _safe_save(tokens)
    log.info(
        "Device token saved for %s@%s (no OTP needed next time)",
        username, base_url,
    )


def clear_device_token(username: str, base_url: str) -> None:
    """Remove a device token (useful if invalidated on the Synology side)."""
    with _TOKENS_LOCK:
        tokens = _safe_load()
        tokens.pop(_key(username, base_url), None)
        _safe_save(tokens)


def list_devices() -> dict:
    """List all known device tokens (for the doctor/debug)."""
    with _TOKENS_LOCK:
        return _safe_load()
