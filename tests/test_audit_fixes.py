"""Tests verifying all audited edge-case and bug fixes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from runpod_now.agent.watchdog import has_active_stream_connections
from runpod_now.config import AppConfig
from runpod_now.models import CloudType, GpuOffer, PodInfo, PortMapping
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.vault import SaveVault


def test_pod_moonlight_endpoint_handles_nat_port_and_tailscale() -> None:
    pod = PodInfo(
        pod_id="pod_1",
        name="runpod-now-1",
        public_ip="203.0.113.5",
        ports=[
            PortMapping(private_port=22, public_port=30022, ip="203.0.113.5", protocol="tcp"),
            PortMapping(private_port=47989, public_port=31989, ip="203.0.113.5", protocol="tcp"),
            PortMapping(private_port=47990, public_port=31990, ip="203.0.113.5", protocol="tcp"),
        ],
    )
    assert pod.moonlight_endpoint() == "203.0.113.5:31989"
    assert pod.sunshine_web_url() == "https://203.0.113.5:31990"

    # When Tailscale IP is detected, 1:1 native ports take precedence over NAT ports
    pod.tailscale_ip = "100.88.12.34"
    assert pod.moonlight_endpoint() == "100.88.12.34"
    assert pod.sunshine_web_url() == "https://100.88.12.34:47990"


def test_preflight_blocks_placeholder_docker_image_before_spending_money(tmp_path: Path) -> None:
    pub = tmp_path / "id_ed25519.pub"
    priv = tmp_path / "id_ed25519"
    pub.write_text("ssh-ed25519 AAAATest", encoding="utf-8")
    priv.write_text("PRIVATE", encoding="utf-8")

    cfg = AppConfig()
    cfg.provider.api_key = "rpa_real_looking_key"
    cfg.provider.docker_image = "ghcr.io/your-username/runpod-now:latest"
    cfg.ssh.public_key_path = str(pub)
    cfg.ssh.private_key_path = str(priv)

    manager = SessionManager(
        cfg,
        state_store=StateStore(tmp_path / "state.json"),
        vault=SaveVault(tmp_path / "vault"),
    )
    with pytest.raises(ValueError, match="Docker imajı henüz ayarlanmamış"):
        manager.validate_preflight()


def test_datacenter_fallback_and_stale_session_reconciliation(tmp_path: Path) -> None:
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAATest", encoding="utf-8")

    cfg = AppConfig()
    cfg.ssh.public_key_path = str(pub)
    cfg.provider.allowed_datacenters = ["EU-RO-1", "EU-CZ-1"]

    attempted_dcs: list[str | None] = []

    class FallbackProvider:
        def __init__(self) -> None:
            self.pods: dict[str, PodInfo] = {}

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
            return [
                GpuOffer(
                    gpu_id="L4",
                    display_name="NVIDIA L4",
                    vram_gb=24,
                    community_price_usd=0.39,
                    available=True,
                )
            ]

        def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
            attempted_dcs.append(spec.datacenter_id)
            if spec.datacenter_id == "EU-RO-1":
                raise RuntimeError("No instances available in EU-RO-1")
            pod = PodInfo(
                pod_id="pod_cz_1",
                name=spec.name,
                status="RUNNING",
                gpu_name="NVIDIA L4",
                hourly_price_usd=0.39,
                datacenter_id=spec.datacenter_id,
                public_ip="198.51.100.20",
                ssh_port=22100,
                ports=[PortMapping(private_port=22, public_port=22100, ip="198.51.100.20")],
            )
            self.pods[pod.pod_id] = pod
            return pod

        def get_pod(self, pod_id: str) -> PodInfo | None:
            return self.pods.get(pod_id)

        def list_pods(self) -> list[PodInfo]:
            return list(self.pods.values())

        def terminate_pod(self, pod_id: str) -> bool:
            self.pods.pop(pod_id, None)
            return True

    class NoopTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            return None

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult

            if "runpod_now_tailscale_ip" in command:
                return CommandResult(0, "100.77.0.9\n", "")
            return CommandResult(0, "", "")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    provider = FallbackProvider()
    state = StateStore(tmp_path / "state.json")
    manager = SessionManager(
        cfg,
        provider=provider,
        state_store=state,
        vault=SaveVault(tmp_path / "vault"),
        transport_factory=lambda _pod, _cfg: NoopTransport(),
        sleep_fn=lambda _: None,
        moonlight_launcher=lambda host, _ml: (True, f"Connected {host}"),
    )

    res = manager.up()
    assert attempted_dcs == ["EU-RO-1", "EU-CZ-1"]
    assert res.session.pod.datacenter_id == "EU-CZ-1"
    assert res.moonlight_host == "100.77.0.9"

    # Simulate remote idle watchdog deleting the pod on RunPod
    provider.pods.clear()

    # Reconcile should automatically archive stale session instead of locking out user
    assert manager.reconcile_active_session() is None
    assert state.get_active() is None
    assert state.load().history[0].metadata["end_reason"] == "terminated_remotely"


def test_boot_failure_auto_terminates_half_created_pod(tmp_path: Path) -> None:
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAATest", encoding="utf-8")

    cfg = AppConfig()
    cfg.ssh.public_key_path = str(pub)

    terminated_ids: list[str] = []

    class BrokenBootProvider:
        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
            return [GpuOffer(gpu_id="L4", display_name="NVIDIA L4", vram_gb=24, community_price_usd=0.39)]

        def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
            return PodInfo(
                pod_id="pod_half_baked",
                name=spec.name,
                status="RUNNING",
                public_ip="198.51.100.99",
                ssh_port=22099,
            )

        def get_pod(self, pod_id: str) -> PodInfo | None:
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-broken",
                status="RUNNING",
                public_ip="198.51.100.99",
                ssh_port=22099,
            )

        def list_pods(self) -> list[PodInfo]:
            return []

        def terminate_pod(self, pod_id: str) -> bool:
            terminated_ids.append(pod_id)
            return True

    class FailingSshTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            raise TimeoutError("SSH connection refused")

        def run(self, command: str, timeout_sec: int = 180): ...
        def upload_file(self, local_path: Path, remote_path: str) -> None: ...
        def download_file(self, remote_path: str, local_path: Path) -> None: ...
        def close(self) -> None:
            return None

    state = StateStore(tmp_path / "state.json")
    manager = SessionManager(
        cfg,
        provider=BrokenBootProvider(),
        state_store=state,
        vault=SaveVault(tmp_path / "vault"),
        transport_factory=lambda _p, _c: FailingSshTransport(),
        sleep_fn=lambda _: None,
    )

    with pytest.raises(TimeoutError, match="SSH connection refused"):
        manager.up(auto_launch_moonlight=False)

    # Half-booted pod must be terminated automatically so user isn't billed!
    assert terminated_ids == ["pod_half_baked"]
    assert state.get_active() is None


def test_watchdog_detects_active_udp_stream_peer() -> None:
    def fake_run(cmd, **_kwargs):
        if "-tnH" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "-unH" in cmd:
            # Connected UDP peer on Sunshine video port 47998
            line = "ESTAB 0 0 172.17.0.2:47998 85.100.20.30:54321\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=line, stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    assert has_active_stream_connections(run_cmd=fake_run) is True
