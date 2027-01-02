# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Synmich v3.0.0 standalone builds (macOS / Windows / Linux)."""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent
sys.path.insert(0, str(ROOT))
from synmich import __version__ as SYNMICH_VERSION

SIGN_IDENTITY = os.environ.get("APPLE_SIGN_IDENTITY") or None
ENTITLEMENTS = str(ROOT / "packaging" / "entitlements.plist")
ICON_MAC = str(ROOT / "packaging" / "synmich.icns")
ICON_WIN = str(ROOT / "packaging" / "synmich.ico")

hidden_imports = (
    collect_submodules("uvicorn")
    + collect_submodules("fastapi")
    + collect_submodules("starlette")
    + collect_submodules("pydantic")
    + collect_submodules("textual")
    + [
        "anyio._backends._asyncio",
        "synmich.web.server",
        "synmich.sources.takeout",
        "synmich.sources.folder",
        "synmich.core.audit",
        "synmich.core.throttle",
    ]
)

datas = [
    (str(ROOT / "synmich" / "web" / "static"), "synmich/web/static"),
    (str(ROOT / "synmich" / "gui" / "assets"), "synmich/gui/assets"),
]

a = Analysis(
    [str(ROOT / "synmich" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["customtkinter", "tkinter", "pytest", "ruff"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="synmich",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=(sys.platform != "darwin"),
    icon=(ICON_WIN if sys.platform == "win32" else (ICON_MAC if sys.platform == "darwin" else None)),
    codesign_identity=SIGN_IDENTITY,
    entitlements_file=ENTITLEMENTS if sys.platform == "darwin" else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="synmich",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="Synmich.app",
        icon=ICON_MAC,
        bundle_identifier="com.t3ksin.synmich",
        info_plist={
            "CFBundleShortVersionString": SYNMICH_VERSION,
            "CFBundleDisplayName": "Synmich",
            "NSHighResolutionCapable": True,
        },
    )
