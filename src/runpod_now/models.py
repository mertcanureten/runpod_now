"""Core domain models for runpod_now."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class CloudType(str, Enum):
    COMMUNITY = "COMMUNITY"
    SECURE = "SECURE"


class StorageMode(str, Enum):
    EPHEMERAL = "ephemeral"
    NETWORK_VOLUME = "network_volume"


class GpuOffer(BaseModel):
    """Represents an available GPU type from a cloud provider."""

    gpu_id: str
    display_name: str
    vram_gb: int
    community_price_usd: float | None = None
    secure_price_usd: float | None = None
    available: bool = True
    stock_status: str | None = None
    datacenter_id: str | None = None
    # Countries close to the player that have this GPU in stock, closest first (empty: location unknown).
    country_codes: list[str] = Field(default_factory=list)

    def price_for(self, cloud_type: CloudType) -> float | None:
        if cloud_type == CloudType.COMMUNITY:
            return self.community_price_usd if self.community_price_usd is not None else self.secure_price_usd
        return self.secure_price_usd if self.secure_price_usd is not None else self.community_price_usd


class PortMapping(BaseModel):
    """Maps a container internal port to a public IP and port."""

    private_port: int
    public_port: int
    ip: str
    protocol: str = "tcp"


class PodInfo(BaseModel):
    """Represents a running or provisioning GPU pod."""

    pod_id: str
    name: str
    provider: str = "runpod"
    status: str = "CREATED"
    gpu_name: str = ""
    hourly_price_usd: float = 0.0
    datacenter_id: str | None = None
    public_ip: str | None = None
    ssh_port: int | None = None
    tailscale_ip: str | None = None
    last_status_change: str | None = None
    uptime_seconds: int | None = None
    supports_public_ip: bool | None = None
    ports: list[PortMapping] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def get_public_port(self, private_port: int, protocol: str = "tcp") -> PortMapping | None:
        proto = protocol.lower()
        for mapping in self.ports:
            if mapping.private_port == private_port and mapping.protocol.lower() == proto:
                return mapping
        for mapping in self.ports:
            if mapping.private_port == private_port:
                return mapping
        return None

    def moonlight_endpoint(self) -> str | None:
        """Return best Moonlight `host` or `host:port` target.

        Prefers Tailscale IP (1:1 ports, no NAT mismatch) if active; otherwise uses
        RunPod's mapped external port for Sunshine HTTP (47989/tcp).
        """
        if self.tailscale_ip:
            return self.tailscale_ip
        http_map = self.get_public_port(47989, "tcp")
        if http_map is not None:
            if http_map.public_port != 47989:
                return f"{http_map.ip}:{http_map.public_port}"
            return http_map.ip
        return self.public_ip

    def sunshine_web_url(self) -> str | None:
        """Return Sunshine HTTPS PIN pairing Web UI URL."""
        if self.tailscale_ip:
            return f"https://{self.tailscale_ip}:47990"
        web_map = self.get_public_port(47990, "tcp")
        if web_map is not None:
            return f"https://{web_map.ip}:{web_map.public_port}"
        return None


class SyncManifest(BaseModel):
    """Metadata describing a save archive snapshot."""

    snapshot_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sha256: str
    size_bytes: int
    file_count: int
    source_pod_id: str | None = None
    steam_cloud_synced: bool = False
    ludusavi_games: list[str] = Field(default_factory=list)
    note: str = ""


class SessionRecord(BaseModel):
    """Persisted local record of an active or historical gaming session."""

    session_id: str
    pod: PodInfo
    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    ended_at: datetime | None = None
    active: bool = True
    last_snapshot_id: str | None = None
    estimated_cost_usd: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)

    def current_duration_minutes(self, now: datetime | None = None) -> float:
        end = self.ended_at or now or datetime.now(timezone.utc)
        return max(0.0, (end - self.started_at).total_seconds() / 60.0)

    def current_estimated_cost(self, now: datetime | None = None) -> float:
        hours = self.current_duration_minutes(now) / 60.0
        return round(hours * self.pod.hourly_price_usd, 4)
