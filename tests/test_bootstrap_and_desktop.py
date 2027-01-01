"""Tests for zero-touch auto-bootstrap (SSH keygen + Moonlight installer), desktop bundles & packaging."""

from __future__ import annotations

import plistlib
import zipfile
from pathlib import Path

import httpx

from runpod_now.bootstrap import (
    _install_windows_portable_zip,
    ensure_moonlight_installed,
    ensure_ssh_keypair,
    select_moonlight_release_asset,
)
from runpod_now.desktop import install_desktop_launcher
from runpod_now.moonlight import find_moonlight_executable
from runpod_now.packaging import generate_inno_setup_script, generate_windows_self_installer_cmd


def test_pure_python_ed25519_ssh_keypair_generation(tmp_path: Path) -> None:
    keys_dir = tmp_path / "keys"
    priv, pub, created = ensure_ssh_keypair(keys_dir=keys_dir)
    assert created is True
    assert priv.is_file()
    assert "BEGIN OPENSSH PRIVATE KEY" in priv.read_text(encoding="utf-8")
    assert pub.startswith("ssh-ed25519 ")

    # Second call reuses existing keypair without overwriting
    priv2, pub2, created2 = ensure_ssh_keypair(keys_dir=keys_dir)
    assert created2 is False
    assert priv2 == priv
    assert pub2 == pub


def test_select_moonlight_release_asset_for_all_platforms() -> None:
    release_payload = {
        "assets": [
            {
                "name": "Moonlight-6.1.0.dmg",
                "browser_download_url": "https://example.test/Moonlight-6.1.0.dmg",
            },
            {
                "name": "MoonlightPortable-x64-6.1.0.zip",
                "browser_download_url": "https://example.test/MoonlightPortable-x64-6.1.0.zip",
            },
            {
                "name": "Moonlight-6.1.0-x86_64.AppImage",
                "browser_download_url": "https://example.test/Moonlight-6.1.0-x86_64.AppImage",
            },
        ]
    }
    assert select_moonlight_release_asset(release_payload, "Darwin") == "https://example.test/Moonlight-6.1.0.dmg"
    assert (
        select_moonlight_release_asset(release_payload, "Windows")
        == "https://example.test/MoonlightPortable-x64-6.1.0.zip"
    )
    assert (
        select_moonlight_release_asset(release_payload, "Linux")
        == "https://example.test/Moonlight-6.1.0-x86_64.AppImage"
    )


def test_embedded_windows_portable_moonlight_auto_install_and_discovery(tmp_path: Path) -> None:
    # Build a fake MoonlightPortable-x64.zip in memory
    fake_zip = tmp_path / "portable.zip"
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.writestr("MoonlightPortable/Moonlight.exe", b"MZ_FAKE_MOONLIGHT_EXE")
        zf.writestr("MoonlightPortable/SDL2.dll", b"DLL_DATA")

    zip_bytes = fake_zip.read_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if "api.github.com" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "assets": [
                        {
                            "name": "MoonlightPortable-x64-6.1.0.zip",
                            "browser_download_url": "https://downloads.test/MoonlightPortable-x64-6.1.0.zip",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(zip_bytes))},
            content=zip_bytes,
        )

    vendor_dir = tmp_path / "app_vendor"
    progress_steps: list[int] = []
    client = httpx.Client(transport=httpx.MockTransport(handler))

    exe = ensure_moonlight_installed(
        target_vendor_dir=vendor_dir,
        system_name="Windows",
        http_client=client,
        progress_cb=lambda _msg, pct: progress_steps.append(pct),
        force_download_to_vendor=True,
    )
    assert exe == vendor_dir / "Moonlight" / "Moonlight.exe"
    assert exe.read_bytes() == b"MZ_FAKE_MOONLIGHT_EXE"
    assert 100 in progress_steps

    # Verify find_moonlight_executable prioritizes bundled & vendor directories
    bundle_dir = tmp_path / "frozen_bundle"
    bundled_exe = bundle_dir / "vendor" / "Moonlight" / "Moonlight.exe"
    bundled_exe.parent.mkdir(parents=True)
    bundled_exe.write_bytes(b"BUNDLED")

    resolved = find_moonlight_executable(
        system_name="Windows",
        vendor_dir=vendor_dir,
        bundle_dir=bundle_dir,
    )
    assert resolved == bundled_exe


def test_desktop_bundle_and_installer_scripts(tmp_path: Path) -> None:
    fake_py = tmp_path / "python3"
    fake_py.write_text("", encoding="utf-8")

    # macOS .app bundle
    mac_app = install_desktop_launcher(
        target_dir=tmp_path / "Apps",
        python_executable=fake_py,
        system_name="Darwin",
    )
    assert mac_app.name == "runpod_now.app"
    plist_data = plistlib.loads((mac_app / "Contents" / "Info.plist").read_bytes())
    assert plist_data["CFBundleIdentifier"] == "com.runpodnow.desktop"
    assert (mac_app / "Contents" / "MacOS" / "runpod_now_launcher").is_file()

    # Windows consoleless .vbs launcher
    win_vbs = install_desktop_launcher(
        target_dir=tmp_path / "WinDesktop",
        python_executable=fake_py,
        system_name="Windows",
    )
    assert win_vbs.name == "runpod_now.vbs"
    assert "runpod_now.desktop" in win_vbs.read_text(encoding="utf-8")

    # Windows Inno Setup & Self-Installer script generation
    iss = generate_inno_setup_script(tmp_path / "dist" / "runpod_now", tmp_path / "dist")
    assert "OutputBaseFilename=runpod_now-Windows-Setup" in iss
    cmd = generate_windows_self_installer_cmd()
    assert "runpod_now.exe" in cmd
