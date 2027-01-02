"""Standalone executable launcher for Synmich v3.0.0.

- Double-clicking the binary (no CLI arguments) picks an available local port
  (preferring 8765), starts the Synmich Web UI, and opens the default browser.
- Passing any CLI arguments (`--version`, `migrate`, `takeout`, `web`, ...)
  delegates straight to `synmich.cli.main`.
"""

from __future__ import annotations

import socket
import sys
from typing import List, Optional


def _pick_port(preferred: int = 8765) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return int(sock.getsockname()[1])
            except OSError:
                continue
    return preferred


def _configure_utf8_stdio() -> None:
    """Avoid cp1252 UnicodeEncodeError on Windows legacy consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _configure_utf8_stdio()
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        from synmich.web.server import run_web_server

        port = _pick_port(8765)
        return run_web_server(host="127.0.0.1", port=port, open_browser=True)

    from synmich.cli import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main())
