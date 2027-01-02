# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Synmich v3.0.0 standalone builds (macOS / Windows / Linux)."""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent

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
        bundle_identifier="com.t3ksin.synmich",
        info_plist={
            "CFBundleShortVersionString": "3.0.0",
            "NSHighResolutionCapable": True,
        },
    )
