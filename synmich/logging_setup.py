"""Shared logging setup for CLI, Web UI, and GUI entry points."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import re
import stat

from synmich.config import get_log_file

_SECRET_PATTERNS = (
    (re.compile(r"([?&]_sid=)[^&\s'\"\)\]]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(\b_sid=)[^&\s'\"\)\]]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(\bpasswd=)[^&\s'\"\)\]]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(x-api-key['\":=\s]+)[^\s'\",}\]]+", re.IGNORECASE), r"\1***"),
)


def redact_secrets(text: str) -> str:
    """Scrub Synology session IDs, passwords, and API keys from log/error text."""
    out = str(text)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


class _SecretRedactingFilter(logging.Filter):
    """Ensure credentials and session IDs never land in migration.log."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        except Exception:  # noqa: BLE001
            pass
        return True


def setup_logging(verbose: bool = False) -> None:
    """Write synmich logs to ~/.config/synmich/migration.log (rotating, 0600)."""
    logger = logging.getLogger("synmich")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)

    for existing in list(logger.handlers):
        try:
            existing.close()
        except Exception:  # noqa: BLE001
            pass
    logger.handlers.clear()

    try:
        log_file = get_log_file()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            log_file,
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        try:
            os.chmod(log_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        fh.addFilter(_SecretRedactingFilter())
        logger.addHandler(fh)
    except OSError:
        # Read-only config directory should not crash CLI/Web UI startup.
        logger.addHandler(logging.NullHandler())
