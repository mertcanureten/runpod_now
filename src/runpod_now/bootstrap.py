r"""Zero-touch self-bootstrapping engine for runpod_now.

Eliminates ALL manual external setup for end-users on macOS and Windows:
1. Automatically initializes `config.yaml` on first run.
2. Automatically generates an app-internal Ed25519 SSH keypair using pure Python (`cryptography`),
   requiring no external `ssh-keygen` command or terminal knowledge.
3. Automatically downloads and embeds the official Moonlight client right inside the application's
   own vendor directory (or uses the pre-bundled vendor copy from the installer):
   - macOS  : Mounts official `Moonlight-*.dmg` silently via `hdiutil` and copies `Moonlight.app`
              into `<app_vendor_dir>/Moonlight.app` (no `sudo` or `/Applications` permission required).
   - Windows: Downloads official `MoonlightPortable-x64-*.zip` and extracts into
              `<app_vendor_dir>\Moonlight\` using Python `zipfile` (no UAC admin prompt required).
   - Linux  : Downloads official `Moonlight-*-x86_64.AppImage` into `<app_vendor_dir>/Moonlight.AppImage`.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from runpod_now.config import (
    DEFAULT_DOCKER_IMAGE,
    AppConfig,
    app_keys_dir,
    app_vendor_dir,
    default_config_dir,
    find_config_file,
    load_config,
    save_config,
)
from runpod_now.moonlight import find_moonlight_executable

MOONLIGHT_RELEASES_API = "https://api.github.com/repos/moonlight-stream/moonlight-qt/releases/latest"
FALLBACK_MOONLIGHT_VERSION = "6.1.0"

FALLBACK_ASSET_URLS = {
    "darwin": f"https://github.com/moonlight-stream/moonlight-qt/releases/download/v{FALLBACK_MOONLIGHT_VERSION}/Moonlight-{FALLBACK_MOONLIGHT_VERSION}.dmg",
    "windows": f"https://github.com/moonlight-stream/moonlight-qt/releases/download/v{FALLBACK_MOONLIGHT_VERSION}/MoonlightPortable-x64-{FALLBACK_MOONLIGHT_VERSION}.zip",
    "linux": f"https://github.com/moonlight-stream/moonlight-qt/releases/download/v{FALLBACK_MOONLIGHT_VERSION}/Moonlight-{FALLBACK_MOONLIGHT_VERSION}-x86_64.AppImage",
}

ProgressCallback = Callable[[str, int], None]


@dataclass
class BootstrapStatus:
    config_path: Path
    ssh_private_key: Path
    ssh_public_key: str
    moonlight_executable: Path | None
    moonlight_auto_installed: bool = False
    ssh_auto_generated: bool = False


def ensure_config_initialized(explicit_path: Path | None = None) -> tuple[Path, AppConfig]:
    """Ensure a valid `config.yaml` exists on disk."""
    existing = find_config_file(explicit_path)
    if existing is not None and existing.exists():
        cfg = load_config(existing)
        if cfg.provider.is_placeholder_image():
            cfg.provider.docker_image = DEFAULT_DOCKER_IMAGE
            save_config(cfg, existing)
        return existing, cfg
    target = explicit_path or (default_config_dir() / "config.yaml")
    cfg = AppConfig()
    save_config(cfg, target)
    return target, cfg


def ensure_ssh_keypair(
    cfg: AppConfig | None = None,
    *,
    keys_dir: Path | None = None,
) -> tuple[Path, str, bool]:
    """Ensure an Ed25519 SSH keypair exists, generating one in pure Python if absent.

    Returns (private_key_path, public_key_line, newly_generated).
    """
    if cfg is not None:
        priv = cfg.ssh.resolve_private_key()
        pub = cfg.ssh.resolve_public_key()
        if priv is not None and pub:
            return priv, pub, False

    target_dir = keys_dir or app_keys_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    priv_path = target_dir / "id_ed25519"
    pub_path = target_dir / "id_ed25519.pub"

    if priv_path.is_file() and pub_path.is_file():
        return priv_path, pub_path.read_text(encoding="utf-8").strip(), False

    key = ed25519.Ed25519PrivateKey.generate()
    priv_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_line = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode("ascii")
        + " runpod-now-embedded"
    )

    priv_path.write_bytes(priv_bytes)
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    pub_path.write_text(pub_line + "\n", encoding="utf-8")
    return priv_path, pub_line, True


def select_moonlight_release_asset(release_json: dict[str, Any], system_name: str) -> str | None:
    """Pick the appropriate portable/mountable asset URL from GitHub Releases payload."""
    os_name = system_name.lower()
    assets = release_json.get("assets") or []

    for asset in assets:
        name = str(asset.get("name") or "")
        low = name.lower()
        url = str(asset.get("browser_download_url") or "")
        if not url:
            continue
        if os_name == "darwin" and low.endswith(".dmg") and "moonlight" in low:
            return url
        if os_name == "windows" and "portable" in low and "x64" in low and low.endswith(".zip"):
            return url
        if os_name == "linux" and low.endswith(".appimage") and ("x86_64" in low or "amd64" in low):
            return url
    return None


def resolve_moonlight_download_url(
    system_name: str | None = None,
    *,
    http_client: httpx.Client | None = None,
) -> str:
    """Resolve latest official Moonlight download URL, falling back to pinned release URL."""
    os_name = (system_name or platform.system()).lower()
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0, follow_redirects=True)
    try:
        resp = client.get(MOONLIGHT_RELEASES_API, headers={"Accept": "application/vnd.github+json"})
        if resp.status_code == 200:
            picked = select_moonlight_release_asset(resp.json(), os_name)
            if picked:
                return picked
    except Exception:
        pass
    finally:
        if owns_client:
            client.close()

    if os_name in FALLBACK_ASSET_URLS:
        return FALLBACK_ASSET_URLS[os_name]
    raise RuntimeError(f"Unsupported OS for automatic Moonlight installation: {os_name}")


def _download_with_progress(
    url: str,
    dest_file: Path,
    *,
    http_client: httpx.Client | None = None,
    progress_cb: ProgressCallback | None = None,
) -> None:
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=120.0, follow_redirects=True)
    try:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with dest_file.open("wb") as fp:
                for chunk in resp.iter_bytes(chunk_size=256 * 1024):
                    fp.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        if total > 0:
                            pct = min(85, max(5, int((downloaded / total) * 80) + 5))
                            mb = downloaded / (1024 * 1024)
                            tot_mb = total / (1024 * 1024)
                            progress_cb(f"Moonlight indiriliyor ({mb:.1f} / {tot_mb:.1f} MB)...", pct)
                        else:
                            progress_cb("Moonlight indiriliyor...", 40)
    finally:
        if owns_client:
            client.close()


def _install_macos_dmg(dmg_path: Path, target_vendor_dir: Path) -> Path:
    """Mount DMG silently without sudo and embed Moonlight.app inside target_vendor_dir."""
    target_vendor_dir.mkdir(parents=True, exist_ok=True)
    dest_app = target_vendor_dir / "Moonlight.app"

    with tempfile.TemporaryDirectory(prefix="rn_mnt_") as mnt_str:
        mnt_dir = Path(mnt_str)
        subprocess.run(
            ["hdiutil", "attach", str(dmg_path), "-nobrowse", "-readonly", "-quiet", "-mountpoint", str(mnt_dir)],
            check=True,
            timeout=60,
        )
        try:
            src_app = mnt_dir / "Moonlight.app"
            if not src_app.exists():
                found = list(mnt_dir.glob("*.app"))
                if not found:
                    raise FileNotFoundError("Moonlight.app not found inside mounted DMG")
                src_app = found[0]

            if dest_app.exists():
                shutil.rmtree(dest_app)
            shutil.copytree(src_app, dest_app, symlinks=True)
        finally:
            subprocess.run(["hdiutil", "detach", str(mnt_dir), "-quiet"], check=False, timeout=30)

    # Clear Gatekeeper quarantine attribute so embedded Moonlight launches without prompts
    subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(dest_app)], check=False, timeout=15)
    exe = dest_app / "Contents" / "MacOS" / "Moonlight"
    if not exe.is_file():
        raise FileNotFoundError(f"Expected Moonlight binary missing at {exe}")
    os.chmod(exe, 0o755)
    return exe


def _install_windows_portable_zip(zip_path: Path, target_vendor_dir: Path) -> Path:
    """Extract portable Moonlight zip into `<target_vendor_dir>\\Moonlight` with zero UAC prompts."""
    dest_dir = target_vendor_dir / "Moonlight"
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(dest_dir)

    direct_exe = dest_dir / "Moonlight.exe"
    if direct_exe.is_file():
        return direct_exe

    # Handle archives wrapped in a single top-level directory
    matches = list(dest_dir.rglob("Moonlight.exe"))
    if not matches:
        raise FileNotFoundError("Moonlight.exe not found inside portable archive")
    nested_root = matches[0].parent
    if nested_root != dest_dir:
        for item in nested_root.iterdir():
            shutil.move(str(item), str(dest_dir / item.name))
    return dest_dir / "Moonlight.exe"


def ensure_moonlight_installed(
    *,
    configured_path: str | None = None,
    target_vendor_dir: Path | None = None,
    system_name: str | None = None,
    http_client: httpx.Client | None = None,
    progress_cb: ProgressCallback | None = None,
    force_download_to_vendor: bool = False,
) -> Path:
    """Guarantee Moonlight is available locally, downloading & embedding it automatically if needed."""
    os_name = (system_name or platform.system()).lower()
    v_dir = target_vendor_dir or app_vendor_dir()

    if not force_download_to_vendor:
        existing = find_moonlight_executable(
            configured_path,
            system_name=os_name,
            vendor_dir=v_dir,
        )
        if existing is not None:
            if progress_cb:
                progress_cb("Moonlight hazır.", 100)
            return existing

    if progress_cb:
        progress_cb("Resmi Moonlight sürümü sorgulanıyor...", 5)

    url = resolve_moonlight_download_url(os_name, http_client=http_client)

    with tempfile.TemporaryDirectory(prefix="rn_ml_dl_") as tmp_str:
        tmp_dir = Path(tmp_str)
        if os_name == "darwin":
            pkg = tmp_dir / "Moonlight.dmg"
            _download_with_progress(url, pkg, http_client=http_client, progress_cb=progress_cb)
            if progress_cb:
                progress_cb("Moonlight uygulama içine gömülüyor...", 90)
            exe = _install_macos_dmg(pkg, v_dir)
        elif os_name == "windows":
            pkg = tmp_dir / "MoonlightPortable.zip"
            _download_with_progress(url, pkg, http_client=http_client, progress_cb=progress_cb)
            if progress_cb:
                progress_cb("Moonlight uygulama içine çıkartılıyor...", 90)
            exe = _install_windows_portable_zip(pkg, v_dir)
        else:
            v_dir.mkdir(parents=True, exist_ok=True)
            exe = v_dir / "Moonlight.AppImage"
            _download_with_progress(url, exe, http_client=http_client, progress_cb=progress_cb)
            os.chmod(exe, 0o755)

    if progress_cb:
        progress_cb("Moonlight uygulama içine kuruldu ve hazır.", 100)
    return exe


def bootstrap_environment(
    *,
    config_path: Path | None = None,
    install_moonlight: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> BootstrapStatus:
    """Run complete zero-touch local environment setup (Config + SSH Key + Embedded Moonlight)."""
    cfg_file, cfg = ensure_config_initialized(config_path)
    priv_key, pub_key, ssh_created = ensure_ssh_keypair(cfg)

    ml_exe = find_moonlight_executable(cfg.moonlight.executable_path)
    ml_installed = False
    if ml_exe is None and install_moonlight:
        ml_exe = ensure_moonlight_installed(
            configured_path=cfg.moonlight.executable_path,
            progress_cb=progress_cb,
        )
        ml_installed = True

    return BootstrapStatus(
        config_path=cfg_file,
        ssh_private_key=priv_key,
        ssh_public_key=pub_key,
        moonlight_executable=ml_exe,
        moonlight_auto_installed=ml_installed,
        ssh_auto_generated=ssh_created,
    )
