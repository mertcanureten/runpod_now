"""Abstract provider interface so RunPod (and future providers like Vast.ai / Windows VMs) share one contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from runpod_now.models import CloudType, GpuOffer, PodInfo


@dataclass
class PodLaunchSpec:
    name: str
    gpu_id: str
    docker_image: str
    cloud_type: CloudType = CloudType.COMMUNITY
    container_disk_gb: int = 25
    ephemeral_volume_gb: int = 120
    network_volume_id: str | None = None
    datacenter_id: str | None = None
    country_code: str | None = None
    ports: str = "22/tcp,47984/tcp,47989/tcp,47990/tcp,47995/tcp,48010/tcp"
    # Enforced by the provider itself, so a crashed container cannot keep billing forever.
    terminate_after_minutes: int | None = None
    env: dict[str, str] = field(default_factory=dict)


class CloudGpuProvider(Protocol):
    """Protocol implemented by every cloud GPU backend."""

    def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]: ...
    def create_pod(self, spec: PodLaunchSpec) -> PodInfo: ...
    def get_pod(self, pod_id: str) -> PodInfo | None: ...
    def list_pods(self) -> list[PodInfo]: ...
    def terminate_pod(self, pod_id: str) -> bool: ...
