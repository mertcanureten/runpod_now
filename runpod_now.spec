# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys

spec_dir = Path(SPECPATH).resolve()
ROOT = spec_dir.parent if spec_dir.name == "build" else spec_dir

entry_script = ROOT / "src" / "runpod_now" / "desktop.py"
static_dir = ROOT / "src" / "runpod_now" / "ui" / "static"
src_dir = ROOT / "src"

icon_dir = ROOT / "build" / "icons"
if sys.platform == "darwin":
    _candidate_icon = icon_dir / "runpod_now.icns"
elif sys.platform == "win32":
    _candidate_icon = icon_dir / "runpod_now.ico"
else:
    _candidate_icon = icon_dir / "runpod_now.png"
icon_file = str(_candidate_icon) if _candidate_icon.is_file() else None

a = Analysis(
    [str(entry_script)],
    pathex=[str(src_dir)],
    binaries=[],
    datas=[(str(static_dir), "runpod_now/ui/static")],
    hiddenimports=[
        "webview",
        "paramiko",
        "httpx",
        "cryptography",
        "yaml",
        "pydantic",
        "platformdirs",
        "certifi",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="runpod_now",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_file,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="runpod_now",
)
if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="runpod_now.app",
        icon=icon_file,
        bundle_identifier="com.runpodnow.desktop",
    )
