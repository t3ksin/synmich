"""Helpers for the Migrator v1.1.0:
- Clean display (hide the "already done" spam)
- Config/checkpoint mismatch detection
- Pre-counting before migration
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from synmich.ui.cli_helpers import (
    console, info, success, warn, error, muted, panel_summary,
    COLOR_PRIMARY, COLOR_OK, COLOR_WARN, COLOR_ERROR,
)

log = logging.getLogger("synmich")


def check_and_warn_config_mismatch(config: Dict[str, Any]) -> bool:
    """Check for a config/checkpoint mismatch and warn if found.

    Returns True if we should continue, False if we should abort.
    """
    from synmich.core.checkpoint import detect_config_mismatch

    mismatch = detect_config_mismatch(config)
    if mismatch is None:
        return True

    console.print()
    warn("⚠ Config / checkpoint mismatch detected")
    console.print()
    muted(f"  Config users:     {', '.join(mismatch['config_users'])}")
    muted(f"  Checkpoint users: {', '.join(mismatch['checkpoint_users'])}")
    muted(f"  Extra in checkpoint: {', '.join(mismatch.get('extra_in_checkpoint', []))}")
    console.print()
    muted("  This usually happens when:")
    muted("    - You changed the user list in config")
    muted("    - You restored an old checkpoint")
    muted("    - You're using the wrong config file")
    console.print()
    muted("  Continuing may create duplicate albums.")
    muted("  Options:")
    muted("    1. Type 'continue' to proceed anyway")
    muted("    2. Type 'fresh' to start with an empty checkpoint")
    muted("    3. Type 'abort' to cancel and check your config")
    console.print()

    answer = input("  Choice [continue/fresh/abort]: ").strip().lower()
    if answer == "continue":
        return True
    elif answer == "fresh":
        from synmich.core.checkpoint import get_checkpoint_path_for_config
        path = get_checkpoint_path_for_config(config)
        removed = False
        for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            if candidate.exists():
                candidate.unlink(missing_ok=True)
                removed = True
        if removed:
            info("Checkpoint cleared, starting fresh")
        return True
    else:
        info("Aborted")
        return False
