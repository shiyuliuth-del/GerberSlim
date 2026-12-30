# -*- mode: python ; coding: utf-8 -*-
import re
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

VERSION = Path("VERSION").read_text(encoding="ascii").strip()
if not re.fullmatch(r"V\d+", VERSION):
    raise SystemExit(f"VERSION must be in Vxx format (for example V18), got {VERSION!r}")

_IS_WIN = sys.platform == "win32"

hidden = []
for name in ("gerber_compressor", "gdstk"):
    hidden += collect_submodules(name)
hidden += [
    "shapely",
    "numpy",
    "multiprocessing",
    "multiprocessing.spawn",
    "multiprocessing.pool",
    "concurrent.futures",
    "concurrent.futures.process",
]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=collect_data_files("gerber_compressor"),
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=f"GerberSlim_{VERSION}",
    icon=str(Path("gerber_compressor/assets/app_icon.ico")) if _IS_WIN else None,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True if _IS_WIN else False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False if _IS_WIN else True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
