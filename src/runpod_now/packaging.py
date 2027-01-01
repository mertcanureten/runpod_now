"""Standalone Native App & Installer Builder (macOS .app/.dmg & Windows .exe/Setup).

Produces a 100% self-contained desktop application that embeds:
- Python runtime + runpod_now orchestrator + native pywebview GUI
- Production UI static assets (`index.html`, `styles.css`, `app.js`)
- Official Moonlight streaming engine (`vendor/Moonlight.app` or `vendor/Moonlight/Moonlight.exe`)
- Automatic embedded SSH key generation on first launch

End-users install via the generated `.dmg` (macOS) or `Setup.exe` / installer bundle (Windows)
and require ZERO external dependencies (no Python, no Homebrew, no separate Moonlight install).
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from runpod_now import __version__
from runpod_now.bootstrap import ensure_moonlight_installed
from runpod_now.icons import write_icns, write_ico


def generate_inno_setup_script(
    dist_app_dir: Path,
    output_dir: Path,
    version: str = __version__,
    icon_path: Path | None = None,
) -> str:
    """Generate Inno Setup (.iss) script for building `runpod_now-Windows-Setup.exe`."""
    src_escaped = str(dist_app_dir.resolve())
    out_escaped = str(output_dir.resolve())
    icon_line = f'SetupIconFile={icon_path.resolve()}\n' if icon_path and icon_path.is_file() else ""
    return f"""[Setup]
AppId={{{{8A9D24D1-7C31-4E53-9A91-6E8B3219F001}}
AppName=runpod_now
AppVersion={version}
AppPublisher=runpod_now
DefaultDirName={{autopf}}\\runpod_now
DefaultGroupName=runpod_now
PrivilegesRequired=lowest
OutputDir={out_escaped}
OutputBaseFilename=runpod_now-Windows-Setup
{icon_line}Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Masaüstü kısayolu oluştur"; GroupDescription: "Ek kısayollar:"

[Files]
Source: "{src_escaped}\\*"; DestDir: "{{app}}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{{group}}\\runpod_now"; Filename: "{{app}}\\runpod_now.exe"
Name: "{{autodesktop}}\\runpod_now"; Filename: "{{app}}\\runpod_now.exe"; Tasks: desktopicon

[Run]
Filename: "{{app}}\\runpod_now.exe"; Description: "runpod_now uygulamasını başlat"; Flags: nowait postinstall skipifsilent
"""


def generate_windows_self_installer_cmd() -> str:
    """Generate a zero-dependency Windows installer script (`Install-runpod_now.cmd`)."""
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "TARGET=%LOCALAPPDATA%\\Programs\\runpod_now"\r\n'
        'echo Installing runpod_now (with embedded Moonlight) to "%TARGET%"...\r\n'
        'if not exist "%TARGET%" mkdir "%TARGET%"\r\n'
        'xcopy /E /I /Y "%~dp0runpod_now\\*" "%TARGET%\\" >nul\r\n'
        "powershell -NoProfile -Command \"$targetExe = Join-Path $env:LOCALAPPDATA 'Programs\\runpod_now\\runpod_now.exe'; "
        "$ws = New-Object -ComObject WScript.Shell; "
        "$s = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'runpod_now.lnk')); "
        "$s.TargetPath = $targetExe; $s.Save(); "
        "$sm = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'runpod_now.lnk')); "
        "$sm.TargetPath = $targetExe; $sm.Save()\"\r\n"
        "echo Installation complete! Launching runpod_now...\r\n"
        'start "" "%TARGET%\\runpod_now.exe"\r\n'
    )


def build_standalone_installer(
    *,
    project_root: Path | None = None,
    embed_moonlight: bool = True,
    log_fn: Callable[[str], None] = print,
) -> Path:
    """Build standalone native `.app` + `.dmg` (macOS) or `.exe` + Setup installer (Windows)."""
    root = (project_root or Path.cwd()).resolve()
    build_dir = root / "build"
    dist_dir = root / "dist"
    vendor_stage = build_dir / "vendor"
    static_src = root / "src" / "runpod_now" / "ui" / "static"
    entry_script = root / "src" / "runpod_now" / "desktop.py"

    if not entry_script.is_file():
        raise FileNotFoundError(f"Desktop entry script not found: {entry_script}")

    os_name = platform.system().lower()
    sep = ";" if os_name == "windows" else ":"

    # 1. Pre-download & stage official Moonlight right inside `build/vendor`
    vendor_stage.mkdir(parents=True, exist_ok=True)
    if embed_moonlight:
        log_fn("[1/3] Resmi Moonlight istemcisi uygulama paketinin içine gömülüyor...")
        ml_exe = ensure_moonlight_installed(
            target_vendor_dir=vendor_stage,
            system_name=os_name,
            progress_cb=lambda msg, pct: log_fn(f"      ({pct}%) {msg}"),
            force_download_to_vendor=not any(vendor_stage.iterdir()),
        )
        log_fn(f"      Gömülü Moonlight hazır: {ml_exe}")
    else:
        log_fn("[1/3] Gömülü Moonlight adımı atlandı (ilk açılışta otomatik indirilecek).")

    # 2. Generate native app icons (.icns / .ico) & run PyInstaller
    icons_dir = build_dir / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    icon_path: Path | None = None
    if os_name == "darwin":
        icon_path = write_icns(icons_dir / "runpod_now.icns")
    elif os_name == "windows":
        icon_path = write_ico(icons_dir / "runpod_now.ico")

    log_fn("[2/3] Bağımsız masaüstü uygulaması derleniyor (PyInstaller)...")
    pyinstaller_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        "runpod_now",
        "--specpath",
        str(build_dir),
        "--paths",
        str(root / "src"),
        "--add-data",
        f"{static_src}{sep}runpod_now/ui/static",
        "--hidden-import",
        "webview",
        "--hidden-import",
        "paramiko",
        "--hidden-import",
        "httpx",
        "--hidden-import",
        "cryptography",
        "--hidden-import",
        "yaml",
        "--hidden-import",
        "pydantic",
        "--hidden-import",
        "platformdirs",
        "--hidden-import",
        "certifi",
        "--osx-bundle-identifier",
        "com.runpodnow.desktop",
    ]
    if icon_path is not None and icon_path.is_file():
        pyinstaller_cmd.extend(["--icon", str(icon_path)])
    if os_name != "darwin" and any(vendor_stage.iterdir()):
        # On Windows/Linux, let PyInstaller bundle vendor directly.
        # On macOS, nested `.app` bundles (`Moonlight.app`) carry complex Mach-O/framework symlinks
        # that PyInstaller's codesign/symlink rewriting breaks — so we copy `Moonlight.app` cleanly
        # into `runpod_now.app/Contents/Resources/vendor/` right after PyInstaller finishes!
        pyinstaller_cmd.extend(["--add-data", f"{vendor_stage}{sep}vendor"])
    pyinstaller_cmd.append(str(entry_script))

    subprocess.run(pyinstaller_cmd, cwd=str(root), check=True)

    # 3. Package into native OS installer (.dmg on macOS, Setup.exe / installer zip on Windows)
    if os_name == "darwin":
        app_bundle = dist_dir / "runpod_now.app"
        if not app_bundle.exists():
            raise FileNotFoundError(f"Expected macOS app bundle not found at {app_bundle}")

        if any(vendor_stage.iterdir()):
            target_res_vendor = app_bundle / "Contents" / "Resources" / "vendor"
            if target_res_vendor.exists():
                shutil.rmtree(target_res_vendor)
            target_res_vendor.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(vendor_stage, target_res_vendor, symlinks=True)
            log_fn(f"      Moonlight.app uygulama paketine gömüldü: {target_res_vendor}")

        # Re-sign outer .app bundle so nested Moonlight.app passes `codesign --verify --deep --strict`
        if shutil.which("codesign"):
            subprocess.run(["codesign", "--force", "--sign", "-", str(app_bundle)], check=True)
            verify = subprocess.run(
                ["codesign", "--verify", "--deep", "--strict", str(app_bundle)],
                capture_output=True,
                text=True,
                check=False,
            )
            if verify.returncode != 0:
                log_fn("      Yeniden derin ad-hoc imzalama uygulanıyor...")
                subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_bundle)], check=True)
                subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app_bundle)], check=True)
            log_fn("      macOS uygulama paketi imzası doğrulandı.")

        dmg_path = dist_dir / "runpod_now-macOS-Installer.dmg"
        log_fn(f"[3/3] macOS kurulum imajı (.dmg) oluşturuluyor: {dmg_path}")
        with tempfile.TemporaryDirectory(prefix="rn_dmg_") as stage_str:
            stage = Path(stage_str)
            shutil.copytree(app_bundle, stage / "runpod_now.app", symlinks=True)
            os.symlink("/Applications", stage / "Applications")
            if dmg_path.exists():
                dmg_path.unlink()
            subprocess.run(
                [
                    "hdiutil",
                    "create",
                    "-volname",
                    "runpod_now",
                    "-srcfolder",
                    str(stage),
                    "-ov",
                    "-format",
                    "UDZO",
                    str(dmg_path),
                ],
                check=True,
            )
        log_fn(f"Kurulum paketi hazır: {dmg_path}")
        return dmg_path

    if os_name == "windows":
        app_folder = dist_dir / "runpod_now"
        iss_path = build_dir / "windows_installer.iss"
        iss_path.write_text(
            generate_inno_setup_script(app_folder, dist_dir, icon_path=icon_path),
            encoding="utf-8",
        )

        iscc = shutil.which("ISCC") or shutil.which("ISCC.exe")
        if iscc is None:
            for candidate in (
                Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
                Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
            ):
                if candidate.exists():
                    iscc = str(candidate)
                    break

        if iscc:
            log_fn("[3/3] Windows kurulum sihirbazı (Setup.exe) derleniyor...")
            subprocess.run([iscc, str(iss_path)], check=True)
            setup_exe = dist_dir / "runpod_now-Windows-Setup.exe"
            log_fn(f"Kurulum paketi hazır: {setup_exe}")
            return setup_exe

        log_fn("[3/3] Tek tıkla kurulan bağımsız Windows kurulum paketi hazırlanıyor...")
        stage_win = build_dir / "win_installer_stage"
        if stage_win.exists():
            shutil.rmtree(stage_win)
        stage_win.mkdir(parents=True)
        shutil.copytree(app_folder, stage_win / "runpod_now")
        (stage_win / "Install-runpod_now.cmd").write_text(
            generate_windows_self_installer_cmd(),
            encoding="utf-8",
        )
        zip_base = dist_dir / "runpod_now-Windows-Installer"
        archive_file = Path(shutil.make_archive(str(zip_base), "zip", root_dir=stage_win))
        log_fn(f"Kurulum paketi hazır: {archive_file}")
        return archive_file

    return dist_dir / "runpod_now"
