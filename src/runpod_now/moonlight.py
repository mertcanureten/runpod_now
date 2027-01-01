"""Cross-platform Moonlight Game Streaming client detection and launcher (macOS, Windows, Linux).

Prioritizes:
1. Explicitly configured executable path
2. Pre-bundled Moonlight inside the frozen runpod_now installer/app (`vendor/`)
3. App-managed auto-installed Moonlight runtime (`<user_data_dir>/vendor/`)
4. System-wide installation (`/Applications/Moonlight.app` or `Program Files`)
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from runpod_now.config import MoonlightConfig, app_vendor_dir, bundled_resource_dir


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def find_moonlight_executable(
    configured_path: str | None = None,
    *,
    system_name: str | None = None,
    vendor_dir: Path | None = None,
    bundle_dir: Path | None = None,
    path_exists: Callable[[Path], bool] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate Moonlight client executable (embedded bundle, app-internal vendor, or OS)."""
    exists = path_exists or _safe_exists
    if configured_path:
        p = Path(configured_path).expanduser()
        return p if exists(p) else None

    os_name = (system_name or platform.system()).lower()
    v_dir = vendor_dir or app_vendor_dir()
    b_dir = bundle_dir if bundle_dir is not None else bundled_resource_dir()
    candidates: list[Path] = []

    if os_name == "darwin":
        if b_dir is not None:
            candidates.append(b_dir / "vendor" / "Moonlight.app" / "Contents" / "MacOS" / "Moonlight")
        candidates.extend(
            [
                v_dir / "Moonlight.app" / "Contents" / "MacOS" / "Moonlight",
                Path("/Applications/Moonlight.app/Contents/MacOS/Moonlight"),
                Path.home() / "Applications" / "Moonlight.app" / "Contents" / "MacOS" / "Moonlight",
            ]
        )
        which_names = ("moonlight", "Moonlight")
    elif os_name == "windows":
        if b_dir is not None:
            candidates.append(b_dir / "vendor" / "Moonlight" / "Moonlight.exe")
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates.extend(
            [
                v_dir / "Moonlight" / "Moonlight.exe",
                Path(program_files) / "Moonlight Game Streaming" / "Moonlight.exe",
                Path(program_files_x86) / "Moonlight Game Streaming" / "Moonlight.exe",
            ]
        )
        if local_app_data:
            candidates.append(
                Path(local_app_data) / "Programs" / "Moonlight Game Streaming" / "Moonlight.exe"
            )
        which_names = ("Moonlight", "moonlight", "Moonlight.exe")
    else:
        if b_dir is not None:
            candidates.append(b_dir / "vendor" / "Moonlight.AppImage")
        candidates.append(v_dir / "Moonlight.AppImage")
        which_names = ("moonlight", "moonlight-qt")

    for candidate in candidates:
        if exists(candidate):
            return candidate

    for name in which_names:
        found = which_fn(name)
        if found:
            return Path(found)

    return None


def build_moonlight_command(
    executable: Path,
    host: str,
    cfg: MoonlightConfig,
    *,
    app_name: str | None = None,
    pair_only: bool = False,
    pin: str | None = None,
) -> list[str]:
    """Build Moonlight Qt CLI invocation arguments."""
    if pair_only:
        clean_pin = pin.strip() if pin else ""
        if clean_pin and clean_pin.isdigit() and len(clean_pin) == 4:
            return [str(executable), "pair", host, "--pin", clean_pin]
        return [str(executable), "pair", host]

    target_app = app_name or cfg.default_app
    return [
        str(executable),
        "stream",
        host,
        target_app,
        "--resolution",
        f"{cfg.width}x{cfg.height}",
        "--fps",
        str(cfg.fps),
        "--bitrate",
        str(cfg.bitrate_kbps),
    ]


def launch_moonlight(
    host: str,
    cfg: MoonlightConfig,
    *,
    app_name: str | None = None,
    pair_only: bool = False,
    pin: str | None = None,
) -> tuple[bool, str]:
    """Launch Moonlight client asynchronously. Auto-installs embedded Moonlight if absent."""
    exe = find_moonlight_executable(cfg.executable_path)
    if exe is None:
        try:
            from runpod_now.bootstrap import ensure_moonlight_installed

            exe = ensure_moonlight_installed()
        except Exception as exc:
            return (
                False,
                f"Moonlight otomatik kurulamadı ({exc}). Hedef adres: {host}",
            )
    cmd = build_moonlight_command(exe, host, cfg, app_name=app_name, pair_only=pair_only, pin=pin)
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, f"Moonlight başlatıldı ({host})"
