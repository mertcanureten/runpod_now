"""Tests for the parts that protect the player's money, saves and Steam login."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from runpod_now.agent import save_agent
from runpod_now.agent.save_agent import create_backup_snapshot, hydrate_from_snapshot
from runpod_now.agent.watchdog import (
    IdleWatchdog,
    WatchdogConfig,
    is_game_downloading,
    session_age_sec,
)
from runpod_now.config import AppConfig
from runpod_now.models import CloudType, GpuOffer, PodInfo, StorageMode
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.providers.runpod import RunPodProvider
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.transport import CommandResult
from runpod_now.sync.vault import SaveVault


def make_watchdog(**kwargs) -> IdleWatchdog:
    config = WatchdogConfig(idle_timeout_sec=900, max_session_sec=3600, runpod_api_key="k", runpod_pod_id="p")
    defaults = {"clock": lambda: 0.0, "is_stream_active": lambda: True, "on_backup": lambda _p: None}
    return IdleWatchdog(config, **{**defaults, **kwargs})


def test_watchdog_retries_until_runpod_confirms_termination() -> None:
    now, answers, slept = [0.0], [False, False, True], []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    watchdog = make_watchdog(clock=lambda: now[0], on_terminate=lambda _k, _p: answers.pop(0))
    assert "max_session_exceeded" in watchdog.run_forever(sleep_fn=sleep)
    assert answers == [] and watchdog.terminated


@pytest.mark.parametrize("failure", ["hang", "crash"])
def test_broken_backup_does_not_keep_the_pod_billed(failure: str) -> None:
    release = threading.Event()

    def backup(_path: Path) -> None:
        if failure == "crash":
            raise OSError("disk full")
        release.wait(10)

    terminated: list[str] = []
    watchdog = make_watchdog(
        on_backup=backup,
        on_terminate=lambda _k, pod: bool(terminated.append(pod)) or True,
        initial_age_sec=3600,
        backup_limit_sec=0.05,
    )
    assert watchdog.check_once() is not None
    release.set()
    assert terminated == ["p"]


def test_session_age_survives_a_watchdog_restart(tmp_path: Path) -> None:
    start_file = tmp_path / "start"
    assert session_age_sec(start_file, now=1000.0) == 0.0
    assert session_age_sec(start_file, now=4600.0) == 3600.0


def test_only_a_live_download_counts_as_activity(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    assert not is_game_downloading(status_file)

    def check(now: float = 1010.0, **status) -> bool:
        defaults = {"stage": "downloading", "speed_bps": 5e7, "updated_at": 1000.0}
        status_file.write_text(json.dumps({**defaults, **status}))
        return is_game_downloading(status_file, now=now)

    assert check()
    assert not check(now=1100.0)  # supervisor died
    assert not check(speed_bps=0.0)  # download is paused or stuck
    assert not check(stage="awaiting_login")


def test_steam_login_survives_a_pod_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(save_agent, "STEAM_STOP_FILE", tmp_path / "stop")

    def steam_home(name: str) -> Path:
        path = tmp_path / name / ".local/share/Steam"
        (path / "config").mkdir(parents=True)
        return path

    old, new = steam_home("old"), steam_home("new")
    (old / "config/loginusers.vdf").write_text("users")
    (old / "local.vdf").write_text("refresh-token")
    registry = tmp_path / "old/.steam/registry.vdf"
    registry.parent.mkdir()
    registry.write_text("AutoLoginUser")

    def idle(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    archive = tmp_path / "snapshot.tar.gz"
    result = create_backup_snapshot(archive, steam_home=old, run_cmd=idle, sleep_fn=lambda _s: None)
    restored = hydrate_from_snapshot(archive, result.sha256, steam_home=new, run_cmd=idle)
    assert restored.steam_config_restored
    assert (new / "local.vdf").read_text() == "refresh-token"
    assert (new / "config/loginusers.vdf").read_text() == "users"
    assert (tmp_path / "new/.steam/registry.vdf").read_text() == "AutoLoginUser"


def test_open_game_is_closed_politely_before_steam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(save_agent, "STEAM_STOP_FILE", tmp_path / "stop")
    calls: list[str] = []
    state = {"game": True, "steam": True}

    def run(cmd, **_kwargs):
        line = " ".join(cmd)
        calls.append(line)
        out, code = "", 0
        if "-lx" in line:
            out = "0x0400001  0 steam_app_413150.steam_app_413150  pod Stardew\n" if state["game"] else ""
        elif "-c 0x0400001" in line:
            state["game"] = False
        elif "-shutdown" in line:
            state["steam"] = False
        elif "pgrep" in line:
            out, code = ("1\n", 0) if state["steam"] else ("", 1)
        return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="")

    assert save_agent.graceful_shutdown_steam(run_cmd=run, sleep_fn=lambda _s: None, steam_user=None)
    close = next(i for i, c in enumerate(calls) if "-c 0x0400001" in c)
    shutdown = next(i for i, c in enumerate(calls) if "-shutdown" in c)
    assert close < shutdown
    assert (tmp_path / "stop").exists()


class RecordingProvider:
    """Offers one GPU and refuses pods whose container disk is larger than `max_container_gb`."""

    def __init__(self, max_container_gb: int = 10_000) -> None:
        self.max_container_gb = max_container_gb
        self.specs: list[PodLaunchSpec] = []

    def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
        return [GpuOffer(gpu_id="L4", display_name="L4", vram_gb=24, community_price_usd=0.3)]

    def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
        self.specs.append(spec)
        if spec.container_disk_gb > self.max_container_gb:
            raise RuntimeError("no instances with enough disk space")
        return self.get_pod("pod")

    def get_pod(self, pod_id: str) -> PodInfo:
        return PodInfo(pod_id=pod_id, name="n", status="RUNNING", public_ip="203.0.113.1", ssh_port=22)

    def list_pods(self) -> list[PodInfo]:
        return []

    def terminate_pod(self, pod_id: str) -> bool:
        return True


class RecordingTransport:
    def __init__(self, commands: list[str]) -> None:
        self.commands = commands

    def wait_ready(self, timeout_sec: int = 300) -> None:
        return None

    def run(self, command: str, timeout_sec: int = 180) -> CommandResult:
        self.commands.append(command)
        return CommandResult(0, "RUNPOD_SUNSHINE:200:200:1\n", "")

    def upload_file(self, local_path: Path, remote_path: str) -> None:
        self.commands.append(f"upload {remote_path}")

    def download_file(self, remote_path: str, local_path: Path) -> None:
        return None

    def close(self) -> None:
        return None


def make_manager(tmp_path: Path, provider: RecordingProvider, commands: list[str], cfg: AppConfig) -> SessionManager:
    cfg.provider.allowed_datacenters = []
    return SessionManager(
        cfg,
        provider=provider,
        state_store=StateStore(tmp_path / "state.json"),
        vault=SaveVault(tmp_path / "vault"),
        transport_factory=lambda _p, _c: RecordingTransport(commands),
        sleep_fn=lambda _s: None,
        skip_preflight=True,
    )


def test_games_go_to_the_fast_disk_and_runpod_enforces_the_time_limit(tmp_path: Path) -> None:
    provider, cfg = RecordingProvider(), AppConfig()
    make_manager(tmp_path, provider, [], cfg).up(auto_launch_moonlight=False)
    (spec,) = provider.specs
    assert (spec.container_disk_gb, spec.ephemeral_volume_gb) == (145, 0)
    assert spec.terminate_after_minutes == cfg.safety.max_session_minutes + 30


def test_separate_volume_is_the_fallback_when_no_machine_has_the_disk(tmp_path: Path) -> None:
    provider = RecordingProvider(max_container_gb=50)
    make_manager(tmp_path, provider, [], AppConfig()).up(auto_launch_moonlight=False)
    assert [(s.container_disk_gb, s.ephemeral_volume_gb) for s in provider.specs] == [(145, 0), (25, 120)]


def test_network_volume_keeps_prefixes_on_the_volume(tmp_path: Path) -> None:
    provider, cfg = RecordingProvider(), AppConfig()
    cfg.storage.mode = StorageMode.NETWORK_VOLUME
    cfg.storage.network_volume_id = "vol"
    make_manager(tmp_path, provider, [], cfg).up(auto_launch_moonlight=False)
    (spec,) = provider.specs
    assert spec.container_disk_gb == 25
    assert spec.env["PERSISTENT_WORKSPACE"] == "1"


def test_selected_game_is_requested_only_after_the_login_was_restored(tmp_path: Path) -> None:
    commands: list[str] = []
    manager = make_manager(tmp_path, RecordingProvider(), commands, AppConfig())
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(b"x")
    from runpod_now.sync.archive import sha256_file

    manager.vault.commit_snapshot(archive, expected_sha256=sha256_file(archive), file_count=1)
    manager.up(auto_launch_moonlight=False, target_steam_app_id=1091500, target_title="Baldur's Gate; 3")
    hydrate = next(i for i, c in enumerate(commands) if "save_agent hydrate" in c)
    request = next(i for i, c in enumerate(commands) if "game_agent request" in c)
    assert hydrate < request
    assert "--app-id 1091500 --title 'Baldur'\"'\"'s Gate; 3'" in commands[request]


def test_game_status_is_none_until_the_pod_reports(tmp_path: Path) -> None:
    class Transport(RecordingTransport):
        reply = ""

        def run(self, command: str, timeout_sec: int = 180) -> CommandResult:
            return CommandResult(0, self.reply, "")

    transport = Transport([])
    assert SessionManager.read_game_status(transport) is None
    transport.reply = json.dumps({"stage": "downloading", "updated_at": time.time()})
    assert SessionManager.read_game_status(transport)["stage"] == "downloading"


class RegionalRunPod(RunPodProvider):
    """A near, pricier secure GPU and a cheap community GPU whose location is unknown."""

    def __init__(self, near: bool) -> None:
        super().__init__("rpa_region_test")
        self.near, self.specs, self.terminated = near, [], []

    def list_regional_offers(self, countries: list[str]) -> list[tuple[GpuOffer, CloudType]]:
        ada = GpuOffer(gpu_id="ADA", display_name="ADA", vram_gb=20, secure_price_usd=0.5, country_codes=["RO", "SE"])
        return [(ada, CloudType.SECURE)] if self.near else []

    def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
        return [GpuOffer(gpu_id="FAR", display_name="FAR", vram_gb=24, community_price_usd=0.1)]

    def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
        self.specs.append(spec)
        if spec.country_code == "RO":
            raise RuntimeError("no instances available")
        return self.get_pod(f"pod-{spec.gpu_id}")

    def get_pod(self, pod_id: str) -> PodInfo:
        return PodInfo(pod_id=pod_id, name="n", status="RUNNING", public_ip="203.0.113.1", ssh_port=22)

    def terminate_pod(self, pod_id: str) -> bool:
        self.terminated.append(pod_id)
        return True


def test_a_near_gpu_wins_over_a_cheaper_one_far_away(tmp_path: Path) -> None:
    provider = RegionalRunPod(near=True)
    make_manager(tmp_path, provider, [], AppConfig()).up(auto_launch_moonlight=False)
    assert [(s.gpu_id, s.country_code) for s in provider.specs] == [("ADA", "RO"), ("ADA", "SE")]


def test_far_region_is_used_only_with_a_latency_warning(tmp_path: Path) -> None:
    provider, messages = RegionalRunPod(near=False), []
    manager = make_manager(tmp_path, provider, [], AppConfig())
    manager.log = messages.append
    manager.up(auto_launch_moonlight=False)
    assert provider.specs[0].gpu_id == "FAR"
    assert any("gecikme yüksek olabilir" in m for m in messages)


def test_machine_with_a_hanging_vulkan_driver_is_returned_and_replaced(tmp_path: Path) -> None:
    provider, deployed = RegionalRunPod(near=True), []

    class Transport(RecordingTransport):
        def run(self, command: str, timeout_sec: int = 180) -> CommandResult:
            if "vulkaninfo" in command:
                deployed.append(provider.specs[-1].gpu_id)
                return CommandResult(0, "VULKAN_BROKEN\n" if deployed == ["ADA"] else "VULKAN_OK\n", "")
            return super().run(command, timeout_sec)

    manager = make_manager(tmp_path, provider, [], AppConfig())
    manager.transport_factory = lambda _p, _c: Transport([])
    result = manager.up(auto_launch_moonlight=False)
    assert provider.terminated == ["pod-ADA"]
    assert deployed == ["ADA", "FAR"] and result.session.pod.pod_id == "pod-FAR"
