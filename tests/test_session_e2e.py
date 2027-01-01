"""End-to-end session lifecycle test:
Pod 1 up -> play & save -> Pod 1 down (verified local backup + pod terminated) ->
Pod 2 up (brand new ephemeral pod) -> local save automatically hydrated & verified!
"""

from __future__ import annotations

import json
import shlex
import shutil
from pathlib import Path

import pytest

from runpod_now.agent.save_agent import create_backup_snapshot, hydrate_from_snapshot
from runpod_now.config import AppConfig
from runpod_now.models import CloudType, GpuOffer, PodInfo, PortMapping
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.transport import CommandResult
from runpod_now.sync.vault import SaveVault


class FakeProvider:
    def __init__(self) -> None:
        self.counter = 0
        self.pods: dict[str, PodInfo] = {}
        self.terminated: list[str] = []

    def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
        return [
            GpuOffer(
                gpu_id="RTX 4000 Ada",
                display_name="NVIDIA RTX 4000 Ada Generation",
                vram_gb=20,
                community_price_usd=0.35,
                available=True,
            )
        ]

    def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
        self.counter += 1
        pod_id = f"pod_ephemeral_{self.counter}"
        pod = PodInfo(
            pod_id=pod_id,
            name=spec.name,
            status="RUNNING",
            gpu_name="NVIDIA RTX 4000 Ada Generation",
            hourly_price_usd=0.35,
            datacenter_id=spec.datacenter_id,
            public_ip=f"203.0.113.{self.counter}",
            ssh_port=22000 + self.counter,
            ports=[
                PortMapping(private_port=22, public_port=22000 + self.counter, ip=f"203.0.113.{self.counter}"),
                PortMapping(private_port=47990, public_port=31990, ip=f"203.0.113.{self.counter}"),
            ],
        )
        self.pods[pod_id] = pod
        return pod

    def get_pod(self, pod_id: str) -> PodInfo | None:
        return self.pods.get(pod_id)

    def list_pods(self) -> list[PodInfo]:
        return list(self.pods.values())

    def terminate_pod(self, pod_id: str) -> bool:
        self.terminated.append(pod_id)
        if pod_id in self.pods:
            self.pods[pod_id].status = "EXITED"
        return True


class FakeRemotePodTransport:
    """Simulates a remote ephemeral Linux pod filesystem over SSH/SFTP."""

    def __init__(self, pod_root: Path, *, fail_backup: bool = False) -> None:
        self.pod_root = pod_root
        self.fail_backup = fail_backup
        self.staging = pod_root / "workspace" / "saves_staging"
        self.steam_home = pod_root / "home" / "gamer" / ".local" / "share" / "Steam"
        self.staging.mkdir(parents=True, exist_ok=True)
        (self.steam_home / "config").mkdir(parents=True, exist_ok=True)

    def _map_path(self, remote_path: str) -> Path:
        return self.pod_root / remote_path.lstrip("/")

    def wait_ready(self, timeout_sec: int = 300) -> None:
        return None

    def upload_file(self, local_path: Path, remote_path: str) -> None:
        dst = self._map_path(remote_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, dst)

    def download_file(self, remote_path: str, local_path: Path) -> None:
        src = self._map_path(remote_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, local_path)

    def run(self, command: str, timeout_sec: int = 180) -> CommandResult:
        if command.startswith("mkdir "):
            return CommandResult(0, "", "")

        tokens = shlex.split(command)
        if "backup" in tokens:
            if self.fail_backup:
                return CommandResult(1, "", "simulated disk error")
            out_idx = tokens.index("--output") + 1
            out_file = self._map_path(tokens[out_idx])
            extra_paths = [
                Path(tokens[i + 1]) for i, tok in enumerate(tokens) if tok == "--extra-path"
            ]
            res = create_backup_snapshot(
                out_file,
                graceful_shutdown=False,
                sync_steam_config="--sync-steam-config" in tokens,
                steam_home=self.steam_home,
                extra_paths=extra_paths,
            )
            return CommandResult(0, json.dumps(res.to_dict()), "")

        if "hydrate" in tokens:
            arc_idx = tokens.index("--archive") + 1
            sha_idx = tokens.index("--sha256") + 1
            res = hydrate_from_snapshot(
                self._map_path(tokens[arc_idx]),
                expected_sha256=tokens[sha_idx],
                sync_steam_config="--sync-steam-config" in tokens,
                steam_home=self.steam_home,
            )
            return CommandResult(0, json.dumps(res.to_dict()), "")

        return CommandResult(0, "", "")

    def close(self) -> None:
        return None


def test_full_ephemeral_pod_resume_lifecycle(tmp_path: Path) -> None:
    # Simulated game save path on remote pod
    game_save_file = tmp_path / "simulated_game_saves" / "witcher3.sav"
    game_save_file.parent.mkdir(parents=True)

    fake_pub = tmp_path / "id_ed25519.pub"
    fake_pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey test@local", encoding="utf-8")

    cfg = AppConfig()
    cfg.ssh.public_key_path = str(fake_pub)
    cfg.saves.local_vault_dir = str(tmp_path / "local_vault")
    cfg.saves.extra_remote_paths = [str(game_save_file.parent)]
    cfg.moonlight.auto_launch = True

    provider = FakeProvider()
    state = StateStore(tmp_path / "state.json")
    vault = SaveVault(tmp_path / "local_vault")
    pod_transports: dict[str, FakeRemotePodTransport] = {}

    def transport_factory(pod: PodInfo, _cfg: AppConfig) -> FakeRemotePodTransport:
        if pod.pod_id not in pod_transports:
            pod_transports[pod.pod_id] = FakeRemotePodTransport(tmp_path / f"fs_{pod.pod_id}")
        return pod_transports[pod.pod_id]

    manager = SessionManager(
        cfg,
        provider=provider,
        state_store=state,
        vault=vault,
        transport_factory=transport_factory,
        sleep_fn=lambda _: None,
        moonlight_launcher=lambda host, _ml: (True, f"Moonlight -> {host}"),
    )

    # --- SESSION 1: Brand new ephemeral pod ---
    up1 = manager.up()
    assert up1.hydrated_snapshot_id is None
    assert up1.moonlight_launched is True
    pod1_id = up1.session.pod.pod_id

    # Player logs into Steam & plays game, creating save data on Pod 1
    pod1_transport = pod_transports[pod1_id]
    (pod1_transport.steam_home / "config" / "loginusers.vdf").write_text("steam_user_token", encoding="utf-8")
    game_save_file.write_bytes(b"quest=BloodyBaron;level=12")

    # End Session 1 -> backup to local Mac/Windows vault + terminate ephemeral Pod 1
    down1 = manager.down()
    assert down1.pod_terminated is True
    assert down1.saved_manifest is not None
    assert pod1_id in provider.terminated

    # Simulate ephemeral Pod 1 being completely destroyed (save file gone!)
    game_save_file.unlink()
    assert not game_save_file.exists()

    # --- SESSION 2: Brand new ephemeral Pod 2 ---
    up2 = manager.up()
    pod2_id = up2.session.pod.pod_id
    assert pod2_id != pod1_id
    assert up2.hydrated_snapshot_id == down1.saved_manifest.snapshot_id

    # Verify BOTH Steam login config AND game save resumed right where Session 1 left off!
    pod2_transport = pod_transports[pod2_id]
    assert (pod2_transport.steam_home / "config" / "loginusers.vdf").read_text(encoding="utf-8") == "steam_user_token"
    assert game_save_file.read_bytes() == b"quest=BloodyBaron;level=12"


def test_down_refuses_to_terminate_pod_when_backup_fails(tmp_path: Path) -> None:
    fake_pub = tmp_path / "id_ed25519.pub"
    fake_pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey test@local", encoding="utf-8")

    cfg = AppConfig()
    cfg.ssh.public_key_path = str(fake_pub)
    provider = FakeProvider()
    state = StateStore(tmp_path / "state.json")
    vault = SaveVault(tmp_path / "local_vault")

    failing_transport = FakeRemotePodTransport(tmp_path / "fs_fail", fail_backup=True)

    manager = SessionManager(
        cfg,
        provider=provider,
        state_store=state,
        vault=vault,
        transport_factory=lambda _pod, _cfg: failing_transport,
        sleep_fn=lambda _: None,
        moonlight_launcher=lambda host, _ml: (False, "disabled"),
    )

    up_res = manager.up(auto_launch_moonlight=False)
    pod_id = up_res.session.pod.pod_id

    with pytest.raises(RuntimeError, match="NOT terminated to protect saves"):
        manager.down()

    # Pod MUST remain alive so user doesn't lose saves!
    assert pod_id not in provider.terminated
    assert state.get_active() is not None
