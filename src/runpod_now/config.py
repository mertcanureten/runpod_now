"""Cross-platform configuration management (macOS & Windows)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from platformdirs import user_config_dir, user_data_dir
from pydantic import BaseModel, Field

from runpod_now.models import CloudType, StorageMode

APP_NAME = "runpod_now"
DEFAULT_DOCKER_IMAGE = "ghcr.io/mertcanureten/runpod-now:latest"
PLACEHOLDER_IMAGE_MARKERS = ("your-username", "your_username", "<kullanici_adiniz>")


def default_config_dir() -> Path:
    """Return OS-appropriate config directory (macOS & Windows)."""
    return Path(user_config_dir(APP_NAME, appauthor=False))


def default_data_dir() -> Path:
    """Return OS-appropriate data directory (macOS & Windows)."""
    return Path(user_data_dir(APP_NAME, appauthor=False))


def app_keys_dir() -> Path:
    """Return app-internal SSH keys directory."""
    return default_data_dir() / "keys"


def app_vendor_dir() -> Path:
    """Return app-internal embedded vendor binaries directory (Moonlight runtime)."""
    return default_data_dir() / "vendor"


def bundled_resource_dir() -> Path | None:
    """Return frozen bundle resource root when packaged with PyInstaller (.app / .exe)."""
    import sys

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        # macOS .app bundle: Contents/MacOS/../Resources
        mac_res = exe_dir.parent / "Resources"
        if mac_res.exists():
            return mac_res
        return exe_dir
    return None


class ProviderConfig(BaseModel):
    name: str = "runpod"
    api_key: str = ""
    docker_image: str = DEFAULT_DOCKER_IMAGE
    allowed_datacenters: list[str] = Field(
        default_factory=lambda: ["EU-RO-1", "EU-CZ-1", "EU-SE-1", "EU-NL-1", "EU-FR-1", "EUR-IS-1"]
    )
    # Searched before any other region, closest to Türkiye first: distance is what decides the latency.
    preferred_countries: list[str] = Field(
        default_factory=lambda: (
            "RO BG GR HU SK CZ PL AT DE IT SI HR RS UA CH NL BE FR DK SE NO FI EE LV LT GB IE ES PT IS".split()
        )
    )
    gpu_preferences: list[str] = Field(
        default_factory=lambda: [
            "NVIDIA GeForce RTX 5080",
            "NVIDIA RTX 4000 Ada Generation",
            "NVIDIA GeForce RTX 3090",
            "NVIDIA GeForce RTX 4090",
            "NVIDIA L4",
            "NVIDIA RTX A5000",
            "NVIDIA RTX A4000",
            "NVIDIA RTX 2000 Ada Generation",
        ]
    )
    max_hourly_price_usd: float = 0.55
    min_vram_gb: int = 16
    cloud_type: CloudType = CloudType.COMMUNITY
    tailscale_auth_key: str = ""

    def resolved_api_key(self) -> str:
        return (self.api_key or os.environ.get("RUNPOD_API_KEY", "")).strip()

    def resolved_tailscale_key(self) -> str:
        return (self.tailscale_auth_key or os.environ.get("TAILSCALE_AUTHKEY", "")).strip()

    def is_placeholder_image(self) -> bool:
        img = self.docker_image.strip().lower()
        if not img:
            return True
        return any(marker in img for marker in PLACEHOLDER_IMAGE_MARKERS)


class StorageConfig(BaseModel):
    mode: StorageMode = StorageMode.EPHEMERAL
    container_disk_gb: int = 25
    ephemeral_volume_gb: int = 120
    network_volume_id: str | None = None


class SshConfig(BaseModel):
    private_key_path: str | None = None
    public_key_path: str | None = None
    username: str = "root"
    connect_timeout_sec: int = 15
    ready_timeout_sec: int = 420

    def resolve_private_key(self) -> Path | None:
        if self.private_key_path:
            p = Path(self.private_key_path).expanduser()
            try:
                return p if p.exists() else None
            except OSError:
                return None
        # Check app-managed internal SSH key first, then user ~/.ssh
        search_paths = [
            app_keys_dir() / "id_ed25519",
            Path.home() / ".ssh" / "id_ed25519",
            Path.home() / ".ssh" / "id_rsa",
            Path.home() / ".ssh" / "id_ecdsa",
        ]
        for p in search_paths:
            try:
                if p.exists():
                    return p
            except OSError:
                continue
        return None

    def resolve_public_key(self) -> str | None:
        if self.public_key_path:
            p = Path(self.public_key_path).expanduser()
            try:
                return p.read_text(encoding="utf-8").strip() if p.exists() else None
            except OSError:
                return None
        priv = self.resolve_private_key()
        if priv is not None:
            pub = priv.with_suffix(priv.suffix + ".pub")
            try:
                if pub.exists():
                    return pub.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        search_pubs = [
            app_keys_dir() / "id_ed25519.pub",
            Path.home() / ".ssh" / "id_ed25519.pub",
            Path.home() / ".ssh" / "id_rsa.pub",
            Path.home() / ".ssh" / "id_ecdsa.pub",
        ]
        for p in search_pubs:
            try:
                if p.exists():
                    return p.read_text(encoding="utf-8").strip()
            except OSError:
                continue
        return None


class SavesConfig(BaseModel):
    local_vault_dir: str | None = None
    max_snapshots: int = 10
    steam_cloud_wait_sec: int = 90
    sync_steam_config: bool = True
    extra_remote_paths: list[str] = Field(default_factory=list)

    def resolve_vault_dir(self) -> Path:
        if self.local_vault_dir:
            return Path(self.local_vault_dir).expanduser()
        return default_data_dir() / "saves"


class SafetyConfig(BaseModel):
    idle_timeout_minutes: int = 15
    max_session_minutes: int = 240
    checkpoint_interval_minutes: int = 10
    enable_remote_self_terminate: bool = True


class MoonlightConfig(BaseModel):
    auto_launch: bool = True
    executable_path: str | None = None
    default_app: str = "Steam"
    width: int = 1920
    height: int = 1080
    fps: int = 60
    bitrate_kbps: int = 40000
    display_mode: str = "fullscreen"
    video_codec: str = "HEVC"
    # Smooths uneven frame arrival by holding frames back, which adds up to one frame of latency.
    frame_pacing: bool = False


class SteamConfig(BaseModel):
    steam_id: str = ""
    persona_name: str = ""
    profile_url: str = ""
    api_key: str = ""
    last_synced_at: str | None = None

    def resolved_api_key(self) -> str:
        return (self.api_key or os.environ.get("STEAM_WEB_API_KEY", "")).strip()


class AppConfig(BaseModel):
    provider: ProviderConfig = Field(default_factory=ProviderConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    ssh: SshConfig = Field(default_factory=SshConfig)
    saves: SavesConfig = Field(default_factory=SavesConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    moonlight: MoonlightConfig = Field(default_factory=MoonlightConfig)
    steam: SteamConfig = Field(default_factory=SteamConfig)


def find_config_file(explicit_path: Path | None = None) -> Path | None:
    """Locate config.yaml from explicit path, CWD, or user config dir."""
    if explicit_path is not None:
        return explicit_path.expanduser()
    candidates = [
        Path.cwd() / "config.yaml",
        default_config_dir() / "config.yaml",
        Path.home() / ".runpod_now" / "config.yaml",
    ]
    for path in candidates:
        try:
            if path.exists():
                return path
        except OSError:
            continue
    return None


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load AppConfig from YAML if present, falling back to defaults."""
    located = find_config_file(config_path)
    if located is None or not located.exists():
        return AppConfig()
    raw: dict[str, Any] = yaml.safe_load(located.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(raw)


def save_config(config: AppConfig, target_path: Path | None = None) -> Path:
    """Write AppConfig to YAML."""
    path = target_path or find_config_file() or (default_config_dir() / "config.yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = config.model_dump(mode="json")
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path
