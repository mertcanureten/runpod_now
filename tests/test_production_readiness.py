"""Production-readiness regression and security tests for runpod_now."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from runpod_now import __version__
from runpod_now.agent.save_agent import create_backup_snapshot, hydrate_from_snapshot
from runpod_now.cli import app as cli_app
from runpod_now.config import AppConfig, MoonlightConfig, save_config
from runpod_now.desktop import find_chromeless_browser
from runpod_now.icons import write_icns, write_ico
from runpod_now.library import GameLibraryStore
from runpod_now.models import CloudType, GpuOffer, PodInfo, PortMapping, SessionRecord
from runpod_now.moonlight import auto_pair_moonlight, build_moonlight_command, find_moonlight_executable
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.providers.runpod import (
    RunPodApiError,
    RunPodProvider,
    rank_eligible_gpus_from_offers,
    select_best_gpu_from_offers,
)
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.vault import SaveVault
from runpod_now.tunnel import LocalStreamTunnel, pack_udp_frame, read_udp_frame
from runpod_now.ui.server import DashboardController, create_http_server, dispatch_http_request


def test_find_executables_handle_permission_error(monkeypatch) -> None:
    def raise_perm(_self: Path) -> bool:
        raise PermissionError("sandbox denied")

    monkeypatch.setattr(Path, "exists", raise_perm)
    assert find_moonlight_executable(system_name="Darwin", which_fn=lambda _: None) is None
    assert find_chromeless_browser(system_name="Darwin", which_fn=lambda _: None) is None


def test_moonlight_command_supports_optional_4_digit_pin() -> None:
    exe = Path("/Applications/Moonlight.app/Contents/MacOS/Moonlight")
    cfg = MoonlightConfig()
    assert build_moonlight_command(exe, "203.0.113.5", cfg, pair_only=True) == [
        str(exe),
        "pair",
        "203.0.113.5",
    ]
    assert build_moonlight_command(exe, "203.0.113.5", cfg, pair_only=True, pin="4829") == [
        str(exe),
        "pair",
        "203.0.113.5",
        "--pin",
        "4829",
    ]
    # Invalid PIN is ignored rather than emitting malformed CLI flags
    assert build_moonlight_command(exe, "203.0.113.5", cfg, pair_only=True, pin="abc") == [
        str(exe),
        "pair",
        "203.0.113.5",
    ]


def test_runpod_provider_uses_bearer_header_scrubs_errors_and_verifies() -> None:
    secret = "rpa_top_secret_token_12345"
    seen_requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        payload = json.loads(req.content.decode("utf-8"))
        q = payload["query"]
        if "VerifyAccount" in q:
            return httpx.Response(200, json={"data": {"myself": {"id": "usr_1", "clientBalance": 42.5}}})
        return httpx.Response(
            200,
            json={
                "data": {
                    "gpuTypes": [
                        {
                            "id": "L4",
                            "displayName": "NVIDIA L4",
                            "memoryInGb": 24,
                            "communityPrice": 0.39,
                            "securePrice": 0.49,
                            "communityCloud": True,
                            "secureCloud": True,
                        }
                    ]
                }
            },
        )

    provider = RunPodProvider(secret, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    info = provider.verify_credentials()
    assert info == {
        "account_id": "usr_1",
        "balance_usd": 42.5,
        "available_gpus": 1,
        "total_gpus": 1,
    }
    assert seen_requests
    for r in seen_requests:
        assert "api_key=" not in str(r.url)
        assert r.headers.get("Authorization") == f"Bearer {secret}"

    # Verify HTTP error scrubs secret
    def failing_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {secret}")

    bad_provider = RunPodProvider(secret, http_client=httpx.Client(transport=httpx.MockTransport(failing_handler)))
    with pytest.raises(RunPodApiError) as exc_info:
        bad_provider.list_pods()
    assert secret not in str(exc_info.value)
    assert "***" in str(exc_info.value)


def test_select_best_gpu_prefers_exact_match_before_substring() -> None:
    offers = [
        GpuOffer(gpu_id="RTX 4090 D", display_name="NVIDIA GeForce RTX 4090 D", vram_gb=24, community_price_usd=0.60),
        GpuOffer(gpu_id="RTX 4090", display_name="NVIDIA GeForce RTX 4090", vram_gb=24, community_price_usd=0.69),
    ]
    picked = select_best_gpu_from_offers(
        offers,
        preferences=[],
        max_hourly_price_usd=1.0,
        min_vram_gb=16,
        cloud_type=CloudType.COMMUNITY,
        gpu_override="RTX 4090",
    )
    assert picked.gpu_id == "RTX 4090"


def test_find_orphan_pods_protects_active_session(tmp_path: Path) -> None:
    active_pod = PodInfo(pod_id="pod_active", name="runpod-now-aaa", status="RUNNING")
    orphan_pod = PodInfo(pod_id="pod_orphan", name="runpod-now-bbb", status="RUNNING")
    other_pod = PodInfo(pod_id="pod_other", name="my-training-pod", status="RUNNING")

    class MultiPodProvider:
        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return []

        def create_pod(self, spec: PodLaunchSpec):
            raise NotImplementedError

        def get_pod(self, pod_id: str):
            return None

        def list_pods(self):
            return [active_pod, orphan_pod, other_pod]

        def terminate_pod(self, pod_id: str):
            return True

    state = StateStore(tmp_path / "state.json")
    state.set_active(SessionRecord(session_id="sess_a", pod=active_pod, active=True))

    mgr = SessionManager(AppConfig(), provider=MultiPodProvider(), state_store=state, vault=SaveVault(tmp_path / "v"))
    orphans = mgr.find_orphan_pods()
    assert [p.pod_id for p in orphans] == ["pod_orphan"]

    all_rn = mgr.find_orphan_pods(include_active=True)
    assert [p.pod_id for p in all_rn] == ["pod_active", "pod_orphan"]


def test_session_generates_sunshine_creds_and_save_agent_persists_pairing_state(tmp_path: Path) -> None:
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAATest", encoding="utf-8")
    cfg = AppConfig()
    cfg.ssh.public_key_path = str(pub)

    captured_env: dict[str, str] = {}

    class CredProvider:
        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return [GpuOffer(gpu_id="L4", display_name="NVIDIA L4", vram_gb=24, community_price_usd=0.39)]

        def create_pod(self, spec: PodLaunchSpec):
            captured_env.update(spec.env)
            return PodInfo(
                pod_id="pod_cred_1",
                name=spec.name,
                status="RUNNING",
                public_ip="198.51.100.5",
                ssh_port=22005,
            )

        def get_pod(self, pod_id: str):
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-c",
                status="RUNNING",
                public_ip="198.51.100.5",
                ssh_port=22005,
            )

        def list_pods(self):
            return []

        def terminate_pod(self, pod_id: str):
            return True

    class NoopTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            return None

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult

            return CommandResult(0, "", "")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    mgr = SessionManager(
        cfg,
        provider=CredProvider(),
        state_store=StateStore(tmp_path / "state.json"),
        vault=SaveVault(tmp_path / "vault"),
        transport_factory=lambda _p, _c: NoopTransport(),
        sleep_fn=lambda _: None,
        moonlight_launcher=lambda host, _ml: (True, host),
    )
    up = mgr.up(auto_launch_moonlight=False)
    assert captured_env["SUNSHINE_USER"] == "gamer"
    assert len(captured_env["SUNSHINE_PASS"]) >= 10
    assert up.session.metadata["sunshine_password"] == captured_env["SUNSHINE_PASS"]

    # Round-trip Sunshine pairing state (sunshine_state.json + credentials/)
    steam_src = tmp_path / "pod1_home" / ".local" / "share" / "Steam"
    sun_src = tmp_path / "pod1_home" / ".config" / "sunshine"
    (steam_src / "config").mkdir(parents=True)
    (sun_src / "credentials").mkdir(parents=True)
    (sun_src / "sunshine_state.json").write_text('{"root":{"uniqueid":"abc"}}', encoding="utf-8")
    (sun_src / "credentials" / "cacert.pem").write_text("CERT_PEM", encoding="utf-8")

    arc = tmp_path / "pair.tar.gz"
    res = create_backup_snapshot(
        arc,
        graceful_shutdown=False,
        sync_steam_config=True,
        steam_home=steam_src,
        sunshine_dir=sun_src,
    )

    steam_dst = tmp_path / "pod2_home" / ".local" / "share" / "Steam"
    sun_dst = tmp_path / "pod2_home" / ".config" / "sunshine"
    hyd = hydrate_from_snapshot(
        arc,
        expected_sha256=res.sha256,
        sync_steam_config=True,
        steam_home=steam_dst,
        sunshine_dir=sun_dst,
    )
    assert hyd.sha256_verified is True
    assert json.loads((sun_dst / "sunshine_state.json").read_text(encoding="utf-8")) == {"root": {"uniqueid": "abc"}}
    assert (sun_dst / "credentials" / "cacert.pem").read_text(encoding="utf-8") == "CERT_PEM"


def test_http_server_security_favicon_and_verify_endpoint(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.provider.api_key = "rpa_verify_123"
    cfg.saves.local_vault_dir = str(tmp_path / "vault")
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    class FakeVerifyProvider:
        def verify_credentials(self, _cloud_type):
            return {"account_id": "acc_1", "balance_usd": 12.5, "available_gpus": 3, "total_gpus": 5}

        def list_gpu_offers(self, _cloud_type):
            return []

    controller = DashboardController(
        config_path=cfg_path,
        state_store=StateStore(tmp_path / "state.json"),
        library_store=GameLibraryStore(tmp_path / "library.json"),
        provider_factory=lambda _c: FakeVerifyProvider(),
        enable_auto_checkpoint_loop=False,
        enable_auto_bootstrap=False,
    )

    # Favicon & verify via dispatch
    status, ctype, body = dispatch_http_request(controller, "GET", "/favicon.ico")
    assert status == 200
    assert "svg" in ctype
    assert b"<svg" in body

    v_status, _v_ctype, v_body = dispatch_http_request(controller, "POST", "/api/system/verify", b"{}")
    assert v_status == 200
    v_json = json.loads(v_body.decode("utf-8"))
    assert v_json["ok"] is True
    assert v_json["balance_usd"] == 12.5

    # Real HTTP server rejects spoofed Host and cross-origin POST
    server = create_http_server(controller, host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with httpx.Client(timeout=5.0) as client:
            ok_resp = client.get(f"http://127.0.0.1:{port}/api/overview")
            assert ok_resp.status_code == 200

            bad_host = client.get(f"http://127.0.0.1:{port}/api/overview", headers={"Host": "evil.com"})
            assert bad_host.status_code == 403

            bad_origin = client.post(
                f"http://127.0.0.1:{port}/api/system/verify",
                headers={"Origin": "https://evil.com", "Content-Type": "application/json"},
                content=b"{}",
            )
            assert bad_origin.status_code == 403

            bad_ctype = client.post(
                f"http://127.0.0.1:{port}/api/system/verify",
                headers={"Content-Type": "text/plain"},
                content=b"hello",
            )
            assert bad_ctype.status_code == 415
    finally:
        controller.stop()
        server.shutdown()
        server.server_close()


def test_brand_icon_generators_emit_valid_headers(tmp_path: Path) -> None:
    icns_path = write_icns(tmp_path / "runpod_now.icns")
    ico_path = write_ico(tmp_path / "runpod_now.ico")

    icns_bytes = icns_path.read_bytes()
    ico_bytes = ico_path.read_bytes()
    assert icns_bytes[:4] == b"icns"
    assert len(icns_bytes) > 1000
    assert ico_bytes[:4] == b"\x00\x00\x01\x00"
    assert len(ico_bytes) > 500


def test_cli_version_and_doctor(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.saves.local_vault_dir = str(tmp_path / "vault")
    cfg.provider.docker_image = "ghcr.io/real/runpod-now:latest"
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    runner = CliRunner()
    v_res = runner.invoke(cli_app, ["--version"])
    assert v_res.exit_code == 0
    assert __version__ in v_res.output

    d_res = runner.invoke(cli_app, ["doctor", "--config", str(cfg_path), "--no-online"])
    assert d_res.exit_code == 0
    assert "runpod_now Sistem Denetimi" in d_res.output


def test_runpod_live_stock_parsing_and_support_public_ip() -> None:
    captured_deploy: dict[str, object] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body["query"]
        if "DeployPod" in q:
            captured_deploy.update(body["variables"]["input"])
            return httpx.Response(
                200,
                json={
                    "data": {
                        "podFindAndDeployOnDemand": {
                            "id": "pod_pub_1",
                            "name": "runpod-now-pub",
                            "desiredStatus": "RUNNING",
                            "costPerHr": 0.39,
                            "machine": {"gpuDisplayName": "NVIDIA GeForce RTX 5080", "dataCenterId": "EU-RO-1"},
                            "runtime": {"ports": []},
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "gpuTypes": [
                        {
                            "id": "NVIDIA RTX 4000 Ada Generation",
                            "displayName": "RTX 4000 Ada",
                            "memoryInGb": 20,
                            "communityPrice": 0.20,
                            "securePrice": 0.28,
                            "communityCloud": True,
                            "secureCloud": True,
                            "commLowest": {"uninterruptablePrice": None, "stockStatus": None},
                            "secLowest": {"uninterruptablePrice": None, "stockStatus": None},
                        },
                        {
                            "id": "NVIDIA GeForce RTX 5080",
                            "displayName": "RTX 5080",
                            "memoryInGb": 16,
                            "communityPrice": 0.39,
                            "securePrice": 0.59,
                            "communityCloud": True,
                            "secureCloud": True,
                            "commLowest": {"uninterruptablePrice": 0.37, "stockStatus": "Low"},
                            "secLowest": {"uninterruptablePrice": None, "stockStatus": None},
                        },
                    ]
                }
            },
        )

    provider = RunPodProvider("rpa_live_test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    offers = provider.list_gpu_offers(CloudType.COMMUNITY)
    by_id = {o.gpu_id: o for o in offers}
    # Static flag is True, but live lowestPrice.stockStatus is None -> out of stock
    assert by_id["NVIDIA RTX 4000 Ada Generation"].available is False
    assert by_id["NVIDIA RTX 4000 Ada Generation"].stock_status is None
    # Live stock present -> available with live uninterruptablePrice
    assert by_id["NVIDIA GeForce RTX 5080"].available is True
    assert by_id["NVIDIA GeForce RTX 5080"].stock_status == "Low"
    assert by_id["NVIDIA GeForce RTX 5080"].community_price_usd == 0.37

    provider.create_pod(
        PodLaunchSpec(
            name="runpod-now-pub",
            gpu_id="NVIDIA GeForce RTX 5080",
            docker_image="ghcr.io/mertcanureten/runpod-now:latest",
        )
    )
    assert captured_deploy["supportPublicIp"] is True


def test_session_multi_gpu_and_cross_cloud_fallback_and_helpful_error(tmp_path: Path) -> None:
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAATest", encoding="utf-8")

    cfg = AppConfig()
    cfg.provider.api_key = "rpa_fb_test"
    cfg.provider.docker_image = "ghcr.io/mertcanureten/runpod-now:latest"
    cfg.provider.cloud_type = CloudType.COMMUNITY
    cfg.provider.max_hourly_price_usd = 0.55
    cfg.provider.min_vram_gb = 16
    cfg.provider.allowed_datacenters = ["EU-RO-1"]
    cfg.provider.gpu_preferences = ["GPU One", "GPU Two"]
    cfg.ssh.public_key_path = str(pub)

    tried: list[tuple[str, str]] = []

    class FallbackRunPod(RunPodProvider):
        def __init__(self) -> None:
            super().__init__("rpa_fb_test")
            self.fail_first = True

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
            if cloud_type == CloudType.COMMUNITY:
                return [
                    GpuOffer(
                        gpu_id="gpu-1",
                        display_name="GPU One",
                        vram_gb=24,
                        community_price_usd=0.35,
                        available=True,
                        stock_status="High",
                    ),
                ]
            return [
                GpuOffer(
                    gpu_id="gpu-2",
                    display_name="GPU Two",
                    vram_gb=24,
                    secure_price_usd=0.49,
                    available=True,
                    stock_status="Low",
                ),
            ]

        def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
            tried.append((spec.gpu_id, spec.cloud_type.value))
            if spec.gpu_id == "gpu-1" and self.fail_first:
                raise RunPodApiError("There are no longer any instances available")
            return PodInfo(
                pod_id="pod_sec_2",
                name=spec.name,
                status="RUNNING",
                gpu_name="GPU Two",
                hourly_price_usd=0.49,
                datacenter_id=spec.datacenter_id or "EU-RO-1",
                public_ip="203.0.113.55",
                ssh_port=22055,
            )

        def get_pod(self, pod_id: str) -> PodInfo | None:
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-fb",
                status="RUNNING",
                gpu_name="GPU Two",
                hourly_price_usd=0.49,
                public_ip="203.0.113.55",
                ssh_port=22055,
            )

    class NoopTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            return None

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult

            return CommandResult(0, "", "")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    mgr = SessionManager(
        cfg,
        provider=FallbackRunPod(),
        state_store=StateStore(tmp_path / "state.json"),
        vault=SaveVault(tmp_path / "vault"),
        transport_factory=lambda _p, _c: NoopTransport(),
        sleep_fn=lambda _: None,
        moonlight_launcher=lambda host, _ml: (True, host),
    )
    res = mgr.up(auto_launch_moonlight=False)
    assert res.session.pod.pod_id == "pod_sec_2"
    assert ("gpu-1", "COMMUNITY") in tried
    assert ("gpu-2", "SECURE") in tried

    # When budget is below every in-stock GPU, error lists cheapest live alternatives in Turkish
    class ExpensiveOnlyRunPod(RunPodProvider):
        def __init__(self) -> None:
            super().__init__("rpa_exp_test")

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
            if cloud_type == CloudType.SECURE:
                return [
                    GpuOffer(
                        gpu_id="a40",
                        display_name="NVIDIA A40",
                        vram_gb=48,
                        secure_price_usd=0.59,
                        available=True,
                        stock_status="Low",
                    )
                ]
            return []

    cfg_low = AppConfig()
    cfg_low.provider.api_key = "rpa_exp_test"
    cfg_low.provider.docker_image = "ghcr.io/mertcanureten/runpod-now:latest"
    cfg_low.provider.max_hourly_price_usd = 0.40
    cfg_low.ssh.public_key_path = str(pub)
    mgr_exp = SessionManager(
        cfg_low,
        provider=ExpensiveOnlyRunPod(),
        state_store=StateStore(tmp_path / "state2.json"),
        vault=SaveVault(tmp_path / "vault2"),
    )
    with pytest.raises(RuntimeError, match=r"NVIDIA A40.*\$0\.59/saat · SECURE"):
        mgr_exp.up(auto_launch_moonlight=False)


def test_clear_error_endpoint(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    save_config(AppConfig(), cfg_path)
    controller = DashboardController(
        config_path=cfg_path,
        state_store=StateStore(tmp_path / "state.json"),
        library_store=GameLibraryStore(tmp_path / "library.json"),
        enable_auto_checkpoint_loop=False,
        enable_auto_bootstrap=False,
    )
    try:
        controller._last_error = "Temporary failure"
        controller._pipeline_stage = "error"
        status, _ct, body = dispatch_http_request(controller, "POST", "/api/system/clear-error", b"{}")
        assert status == 200
        assert json.loads(body.decode("utf-8"))["ok"] is True
        ov = controller.get_overview(reconcile_remote=False)
        assert ov["job"]["last_error"] is None
        assert ov["job"]["stage"] == "idle"
    finally:
        controller.stop()


def test_pod_launch_spec_uses_tcp_only_and_parses_account_balance() -> None:
    spec = PodLaunchSpec(name="test", gpu_id="L4", docker_image="ghcr.io/mertcanureten/runpod-now:latest")
    assert "/udp" not in spec.ports
    assert "22/tcp" in spec.ports

    def handler(req: httpx.Request) -> httpx.Response:
        q = json.loads(req.content.decode("utf-8"))["query"]
        if "AccountBalance" in q:
            return httpx.Response(
                200,
                json={"data": {"myself": {"id": "u_1", "clientBalance": 9.98, "currentSpendPerHr": 0.17}}},
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "pod": {
                        "id": "pod_x",
                        "name": "runpod-now-x",
                        "desiredStatus": "RUNNING",
                        "lastStatusChange": "Rented by User: Fri Jan 01",
                        "costPerHr": 0.17,
                        "machine": {"gpuDisplayName": "RTX A4000", "dataCenterId": "EU-RO-1", "supportPublicIp": False},
                        "runtime": {"uptimeInSeconds": 45, "ports": []},
                    }
                }
            },
        )

    provider = RunPodProvider("rpa_bal", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    bal = provider.get_account_balance()
    assert bal == {"account_id": "u_1", "balance_usd": 9.98, "current_spend_per_hr": 0.17}

    pod = provider.get_pod("pod_x")
    assert pod is not None
    assert pod.last_status_change == "Rented by User: Fri Jan 01"
    assert pod.uptime_seconds == 45
    assert pod.supports_public_ip is False


def test_wait_for_pod_network_fast_fails_without_public_ip(tmp_path: Path) -> None:
    logs: list[str] = []

    class NoPubIpProvider:
        def __init__(self, supports: bool | None, uptime: int | None) -> None:
            self.supports = supports
            self.uptime = uptime

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return []

        def create_pod(self, spec: PodLaunchSpec):
            raise NotImplementedError

        def get_pod(self, pod_id: str) -> PodInfo | None:
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-np",
                status="RUNNING",
                last_status_change="Container running",
                uptime_seconds=self.uptime,
                supports_public_ip=self.supports,
                ports=[],
            )

        def list_pods(self):
            return []

        def terminate_pod(self, pod_id: str) -> bool:
            return True

    # Case 1: supports_public_ip is False
    mgr1 = SessionManager(
        AppConfig(),
        provider=NoPubIpProvider(supports=False, uptime=5),
        state_store=StateStore(tmp_path / "s1.json"),
        vault=SaveVault(tmp_path / "v1"),
        sleep_fn=lambda _: None,
        log_fn=logs.append,
    )
    with pytest.raises(RuntimeError, match="public IP desteklemiyor"):
        mgr1._wait_for_pod_network("pod_1", timeout_sec=60)
    assert any("Container running" in line for line in logs)

    # Case 2: RUNNING for >= 30s with no public IP/SSH port assigned
    mgr2 = SessionManager(
        AppConfig(),
        provider=NoPubIpProvider(supports=True, uptime=35),
        state_store=StateStore(tmp_path / "s2.json"),
        vault=SaveVault(tmp_path / "v2"),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(RuntimeError, match="public IP/SSH portu atanmadı"):
        mgr2._wait_for_pod_network("pod_2", timeout_sec=60)


def test_account_refresh_endpoint_and_overview_balance(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.provider.api_key = "rpa_acc_test"
    cfg.saves.local_vault_dir = str(tmp_path / "vault")
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    class BalanceProvider:
        def get_account_balance(self):
            return {"account_id": "u_acc", "balance_usd": 9.98, "current_spend_per_hr": 0.17}

        def list_gpu_offers(self, _cloud_type):
            return []

    controller = DashboardController(
        config_path=cfg_path,
        state_store=StateStore(tmp_path / "state.json"),
        library_store=GameLibraryStore(tmp_path / "library.json"),
        provider_factory=lambda _c: BalanceProvider(),
        enable_auto_checkpoint_loop=False,
        enable_auto_bootstrap=False,
    )
    try:
        status, _ct, body = dispatch_http_request(controller, "POST", "/api/account/refresh", b"{}")
        assert status == 200
        assert json.loads(body.decode("utf-8"))["balance_usd"] == 9.98

        ov = controller.get_overview(reconcile_remote=False)
        assert ov["account"]["balance_usd"] == 9.98
        assert ov["account"]["current_spend_per_hr"] == 0.17
    finally:
        controller.stop()


class _FakePopenProc:
    def __init__(self, poll_sequence: list[int | None], stdout: str = "", stderr: str = "") -> None:
        self._seq = list(poll_sequence)
        self._stdout = stdout
        self._stderr = stderr
        self.terminated = False
        self.killed = False
        self._idx = 0

    def poll(self) -> int | None:
        if self.terminated or self.killed:
            return -15
        if self._idx < len(self._seq):
            val = self._seq[self._idx]
            self._idx += 1
            return val
        return self._seq[-1] if self._seq else None

    def communicate(self, timeout: float | None = None):
        return self._stdout, self._stderr

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        return -15


def test_auto_pair_moonlight_retries_pin_and_verifies_auth_and_payload(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    pin_attempts: list[dict] = []
    get_pin_calls = 0
    auth_headers: list[str] = []
    captured_cmd: list[str] = []
    proc = _FakePopenProc([None, None, None, None, 0])
    fake_pairing_id = "0123456789abcdef0123456789abcdef"

    def fake_popen(cmd, **_kwargs):
        captured_cmd.extend(cmd)
        return proc

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal get_pin_calls
        if req.url.path == "/api/clients/list":
            if len(pin_attempts) >= 2:
                return httpx.Response(200, json={"named_certs": [{"name": "mac-test-client"}]})
            return httpx.Response(200, json={"named_certs": []})
        if req.url.path == "/serverinfo":
            return httpx.Response(200, text="<root/>")
        if req.url.path == "/api/pin" and req.method == "GET":
            get_pin_calls += 1
            auth_headers.append(req.headers.get("Authorization", ""))
            # First GET has no pending pairing yet; second GET returns Sunshine v2026 pairing_id
            if get_pin_calls == 1:
                return httpx.Response(200, json={"pairings": []})
            return httpx.Response(200, json={"pairings": [{"id": fake_pairing_id, "name": "roth"}]})
        if req.url.path == "/api/pin" and req.method == "POST":
            auth_headers.append(req.headers.get("Authorization", ""))
            body = json.loads(req.content.decode("utf-8"))
            pin_attempts.append(body)
            # First POST returns status=false; second POST succeeds
            if len(pin_attempts) == 1:
                return httpx.Response(200, json={"status": False, "error": "retry"})
            return httpx.Response(200, json={"status": True})
        return httpx.Response(404)

    logs: list[str] = []
    ok, msg = auto_pair_moonlight(
        "203.0.113.9:51897",
        cfg,
        sunshine_web_url="https://203.0.113.9:51898",
        sunshine_user="gamer",
        sunshine_password="pw_secret_123",
        client_name="mac-test-client",
        popen_fn=fake_popen,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
        log_fn=logs.append,
    )
    assert ok is True
    assert "otomatik eşleştirildi" in msg
    assert captured_cmd[:3] == [str(fake_exe), "pair", "203.0.113.9:51897"]
    assert captured_cmd[3] == "--pin"
    cli_pin = captured_cmd[4]
    assert len(cli_pin) == 4 and cli_pin.isdigit()
    assert get_pin_calls >= 3
    assert len(pin_attempts) == 2
    assert pin_attempts[1] == {
        "pairing_id": fake_pairing_id,
        "pin": cli_pin,
        "name": "mac-test-client",
    }
    assert all(h.startswith("Basic ") for h in auth_headers)
    assert any("PIN otomatik onaylandı" in line for line in logs)


def test_auto_pair_moonlight_already_paired_succeeds_immediately(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    pin_called = False

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal pin_called
        if req.url.path == "/api/pin":
            pin_called = True
        return httpx.Response(200, json={"named_certs": []})

    proc = _FakePopenProc([0], stdout="Host is already paired")
    ok, msg = auto_pair_moonlight(
        "203.0.113.9",
        cfg,
        sunshine_web_url="https://203.0.113.9:47990",
        sunshine_user="gamer",
        sunshine_password="pw",
        popen_fn=lambda *_a, **_kw: proc,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    assert ok is True
    assert "otomatik eşleştirildi" in msg
    assert pin_called is False


def test_auto_pair_moonlight_timeout_terminates_process(tmp_path: Path, monkeypatch) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 1.0
        return clock["t"]

    monkeypatch.setattr("runpod_now.moonlight.time.monotonic", fake_monotonic)

    proc = _FakePopenProc([None])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/clients/list":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"status": False})

    ok, msg = auto_pair_moonlight(
        "203.0.113.9",
        cfg,
        sunshine_web_url="https://203.0.113.9:47990",
        sunshine_user="gamer",
        sunshine_password="pw",
        readiness_timeout_sec=2.0,
        pair_timeout_sec=3.0,
        popen_fn=lambda *_a, **_kw: proc,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    assert ok is False
    assert "zaman aşımı" in msg
    assert proc.terminated is True


def test_auto_pair_moonlight_falls_back_to_ssh_submitter(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    ssh_calls: list[tuple[str, str]] = []
    proc = _FakePopenProc([None, None, 0])

    def handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    def fake_ssh_submit(pin: str, name: str) -> tuple[bool, str]:
        ssh_calls.append((pin, name))
        return True, "ok"

    ok, _msg = auto_pair_moonlight(
        "203.0.113.9:51897",
        cfg,
        sunshine_web_url="https://203.0.113.9:51898",
        sunshine_user="gamer",
        sunshine_password="pw",
        pin="4321",
        client_name="ssh-fallback-client",
        readiness_timeout_sec=0.0,
        popen_fn=lambda *_a, **_kw: proc,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        ssh_pin_submitter=fake_ssh_submit,
        sleep_fn=lambda _: None,
    )
    assert ok is True
    assert ssh_calls == [("4321", "ssh-fallback-client")]


def test_session_manager_auto_pairs_before_stream_and_keeps_pod_on_pair_failure(tmp_path: Path) -> None:
    class _SinglePodProvider:
        def __init__(self) -> None:
            self.terminated: list[str] = []
            self.pod = PodInfo(
                pod_id="pod_pair_1",
                name="runpod-now-pair",
                status="RUNNING",
                gpu_name="RTX 4090",
                hourly_price_usd=0.34,
                public_ip="203.0.113.50",
                ssh_port=30022,
                ports=[
                    PortMapping(private_port=22, public_port=30022, ip="203.0.113.50"),
                    PortMapping(private_port=47989, public_port=31989, ip="203.0.113.50"),
                    PortMapping(private_port=47990, public_port=31990, ip="203.0.113.50"),
                ],
            )

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return [
                GpuOffer(
                    gpu_id="RTX 4090",
                    display_name="RTX 4090",
                    vram_gb=24,
                    community_price_usd=0.34,
                    available=True,
                )
            ]

        def create_pod(self, spec: PodLaunchSpec):
            return self.pod

        def get_pod(self, pod_id: str):
            return self.pod if pod_id not in self.terminated else None

        def list_pods(self):
            return [] if self.pod.pod_id in self.terminated else [self.pod]

        def terminate_pod(self, pod_id: str):
            self.terminated.append(pod_id)
            return True

    class _NoopTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            return None

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult

            return CommandResult(0, "", "")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    # Case A: pairing succeeds -> launcher runs and metadata.moonlight_paired is True
    order: list[str] = []
    prov_ok = _SinglePodProvider()
    state_ok = StateStore(tmp_path / "state_ok.json")
    mgr_ok = SessionManager(
        AppConfig(),
        provider=prov_ok,
        state_store=state_ok,
        vault=SaveVault(tmp_path / "v_ok"),
        transport_factory=lambda _p, _c: _NoopTransport(),
        sleep_fn=lambda _: None,
        moonlight_pairer=lambda host, _cfg, **_kw: (order.append("pair"), (True, f"paired {host}"))[1],
        moonlight_launcher=lambda host, _cfg, **_kw: (order.append("launch"), (True, f"launched {host}"))[1],
        skip_preflight=True,
    )
    res_ok = mgr_ok.up(auto_launch_moonlight=True)
    assert order == ["pair", "launch"]
    assert res_ok.moonlight_launched is True
    assert state_ok.get_active() is not None
    assert state_ok.get_active().metadata["moonlight_paired"] is True
    assert prov_ok.terminated == []

    # Case B: pairing fails -> launcher is skipped, pod stays alive (NOT terminated)
    launched_fail: list[str] = []
    prov_fail = _SinglePodProvider()
    state_fail = StateStore(tmp_path / "state_fail.json")
    mgr_fail = SessionManager(
        AppConfig(),
        provider=prov_fail,
        state_store=state_fail,
        vault=SaveVault(tmp_path / "v_fail"),
        transport_factory=lambda _p, _c: _NoopTransport(),
        sleep_fn=lambda _: None,
        moonlight_pairer=lambda *_a, **_kw: (False, "pair timed out"),
        moonlight_launcher=lambda host, _cfg, **_kw: (launched_fail.append(host), (True, "ok"))[1],
        skip_preflight=True,
    )
    res_fail = mgr_fail.up(auto_launch_moonlight=True)
    assert res_fail.moonlight_launched is False
    assert "pair timed out" in res_fail.moonlight_message
    assert launched_fail == []
    assert prov_fail.terminated == []
    assert state_fail.get_active() is not None
    assert state_fail.get_active().metadata["moonlight_paired"] is False


def test_dashboard_trigger_moonlight_auto_pairs_once_and_caches(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.saves.local_vault_dir = str(tmp_path / "vault")
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    state = StateStore(tmp_path / "state.json")
    pod = PodInfo(
        pod_id="pod_ui_pair",
        name="runpod-now-ui-pair",
        status="RUNNING",
        gpu_name="RTX 4090",
        hourly_price_usd=0.34,
        public_ip="203.0.113.88",
        ssh_port=30022,
        ports=[
            PortMapping(private_port=22, public_port=30022, ip="203.0.113.88"),
            PortMapping(private_port=47989, public_port=31989, ip="203.0.113.88"),
            PortMapping(private_port=47990, public_port=31990, ip="203.0.113.88"),
        ],
    )
    state.set_active(
        SessionRecord(
            session_id="sess_ui_pair",
            pod=pod,
            active=True,
            metadata={"sunshine_user": "gamer", "sunshine_password": "pw_ui_pair"},
        )
    )

    events: list[str] = []

    controller = DashboardController(
        config_path=cfg_path,
        state_store=state,
        library_store=GameLibraryStore(tmp_path / "library.json"),
        moonlight_pairer=lambda host, _cfg, **_kw: (events.append(f"pair:{host}"), (True, "paired"))[1],
        moonlight_launcher=lambda host, _cfg, **_kw: (events.append(f"launch:{host}"), (True, "launched"))[1],
        enable_auto_checkpoint_loop=False,
        enable_auto_bootstrap=False,
    )
    try:
        # First connect auto-pairs then streams
        ok1, _ = controller.trigger_moonlight(pair_only=False)
        assert ok1 is True
        assert events == ["pair:203.0.113.88:31989", "launch:203.0.113.88:31989"]
        assert state.get_active().metadata["moonlight_paired"] is True

        # Second connect skips re-pairing because state cached moonlight_paired=True
        ok2, _ = controller.trigger_moonlight(pair_only=False)
        assert ok2 is True
        assert events == [
            "pair:203.0.113.88:31989",
            "launch:203.0.113.88:31989",
            "launch:203.0.113.88:31989",
        ]
    finally:
        controller.stop()


def test_rank_eligible_gpus_filters_mig_and_compute_only_and_matches_short_names() -> None:
    offers = [
        GpuOffer(
            gpu_id="NVIDIA RTX PRO 6000 MIG 24GB",
            display_name="PRO 6000 MIG 24GB",
            vram_gb=24,
            secure_price_usd=0.69,
            available=True,
            stock_status="High",
        ),
        GpuOffer(
            gpu_id="NVIDIA A100-SXM4-80GB",
            display_name="A100 SXM",
            vram_gb=80,
            secure_price_usd=0.89,
            available=True,
            stock_status="High",
        ),
        GpuOffer(
            gpu_id="NVIDIA H100 80GB HBM3",
            display_name="H100 SXM",
            vram_gb=80,
            secure_price_usd=1.99,
            available=True,
            stock_status="High",
        ),
        GpuOffer(
            gpu_id="NVIDIA L40S",
            display_name="L40S",
            vram_gb=48,
            secure_price_usd=0.79,
            available=True,
            stock_status="High",
        ),
        GpuOffer(
            gpu_id="NVIDIA GeForce RTX 4090",
            display_name="RTX 4090",
            vram_gb=24,
            secure_price_usd=0.69,
            available=True,
            stock_status="Medium",
        ),
        GpuOffer(
            gpu_id="NVIDIA RTX 4000 Ada Generation",
            display_name="RTX 4000 Ada",
            vram_gb=20,
            secure_price_usd=0.26,
            available=True,
            stock_status="Low",
        ),
    ]
    prefs = [
        "NVIDIA GeForce RTX 5080",
        "NVIDIA RTX 4000 Ada Generation",
        "NVIDIA GeForce RTX 3090",
        "NVIDIA GeForce RTX 4090",
    ]
    ranked = rank_eligible_gpus_from_offers(
        offers,
        preferences=prefs,
        max_hourly_price_usd=1.00,
        min_vram_gb=16,
        cloud_type=CloudType.SECURE,
    )
    assert [g.display_name for g in ranked] == ["RTX 4000 Ada", "RTX 4090", "L40S"]


def test_auto_pair_moonlight_rejects_zero_exit_without_pin_acceptance_or_sunshine(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    # Case 1: Sunshine unreachable and no SSH submitter -> fails immediately without spawning Moonlight
    spawned = False

    def should_not_spawn(*_a, **_kw):
        nonlocal spawned
        spawned = True
        return _FakePopenProc([0])

    def refused_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    ok1, msg1 = auto_pair_moonlight(
        "69.8.146.173:11886",
        cfg,
        sunshine_web_url="https://69.8.146.173:11887",
        sunshine_user="gamer",
        sunshine_password="pw",
        readiness_timeout_sec=0.5,
        popen_fn=should_not_spawn,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(refused_handler)),
        sleep_fn=lambda _: None,
    )
    assert ok1 is False
    assert spawned is False
    assert "erişilemiyor" in msg1

    # Case 2: Moonlight exits rc=0 BEFORE PIN accepted and client not in Sunshine list -> False!
    def open_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/clients/list":
            return httpx.Response(200, json={"named_certs": []})
        if req.url.path == "/serverinfo":
            return httpx.Response(200, text="<root/>")
        return httpx.Response(200, json={"status": False})

    ok2, msg2 = auto_pair_moonlight(
        "69.8.146.173:11886",
        cfg,
        sunshine_web_url="https://69.8.146.173:11887",
        sunshine_user="gamer",
        sunshine_password="pw",
        client_name="mac-client",
        popen_fn=lambda *_a, **_kw: _FakePopenProc([0]),
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(open_handler)),
        sleep_fn=lambda _: None,
    )
    assert ok2 is False
    assert "başarısız" in msg2


def test_hydrate_preserves_new_pod_sunshine_password_while_merging_pairing(tmp_path: Path) -> None:
    # 1. Create snapshot containing old pod credentials AND pairing data
    old_steam = tmp_path / "old_home" / ".local" / "share" / "Steam"
    old_sun = tmp_path / "old_home" / ".config" / "sunshine"
    old_steam.mkdir(parents=True)
    old_sun.mkdir(parents=True)
    (old_sun / "sunshine_state.json").write_text(
        json.dumps(
            {
                "username": "gamer",
                "salt": "OLD_SALT",
                "password": "OLD_PASSWORD_HASH",
                "uniqueid": "HOST-UUID-123",
                "named_devices": [{"name": "macbook", "cert": "CERT_PEM"}],
            }
        ),
        encoding="utf-8",
    )
    arc_paired = tmp_path / "paired.tar.gz"
    res_paired = create_backup_snapshot(
        arc_paired,
        graceful_shutdown=False,
        sync_steam_config=True,
        steam_home=old_steam,
        sunshine_dir=old_sun,
    )

    new_steam = tmp_path / "new_home" / ".local" / "share" / "Steam"
    new_sun = tmp_path / "new_home" / ".config" / "sunshine"
    new_steam.mkdir(parents=True)
    new_sun.mkdir(parents=True)
    (new_sun / "sunshine_state.json").write_text(
        json.dumps({"username": "gamer", "salt": "NEW_SALT", "password": "NEW_PASSWORD_HASH"}),
        encoding="utf-8",
    )
    hydrate_from_snapshot(
        arc_paired,
        expected_sha256=res_paired.sha256,
        sync_steam_config=True,
        steam_home=new_steam,
        sunshine_dir=new_sun,
    )
    merged = json.loads((new_sun / "sunshine_state.json").read_text(encoding="utf-8"))
    assert merged["salt"] == "NEW_SALT"
    assert merged["password"] == "NEW_PASSWORD_HASH"
    assert merged["uniqueid"] == "HOST-UUID-123"
    assert merged["named_devices"] == [{"name": "macbook", "cert": "CERT_PEM"}]

    # 2. Snapshot with NO pairing keys must NOT overwrite new pod's sunshine_state.json
    unpaired_steam = tmp_path / "u_home" / ".local" / "share" / "Steam"
    unpaired_sun = tmp_path / "u_home" / ".config" / "sunshine"
    unpaired_steam.mkdir(parents=True)
    unpaired_sun.mkdir(parents=True)
    (unpaired_sun / "sunshine_state.json").write_text(
        json.dumps({"username": "gamer", "salt": "STALE_SALT", "password": "STALE_HASH"}),
        encoding="utf-8",
    )
    arc_unpaired = tmp_path / "unpaired.tar.gz"
    res_unpaired = create_backup_snapshot(
        arc_unpaired,
        graceful_shutdown=False,
        sync_steam_config=True,
        steam_home=unpaired_steam,
        sunshine_dir=unpaired_sun,
    )

    fresh_steam = tmp_path / "fresh_home" / ".local" / "share" / "Steam"
    fresh_sun = tmp_path / "fresh_home" / ".config" / "sunshine"
    fresh_steam.mkdir(parents=True)
    fresh_sun.mkdir(parents=True)
    (fresh_sun / "sunshine_state.json").write_text(
        json.dumps({"username": "gamer", "salt": "FRESH_SALT", "password": "FRESH_HASH"}),
        encoding="utf-8",
    )
    hydrate_from_snapshot(
        arc_unpaired,
        expected_sha256=res_unpaired.sha256,
        sync_steam_config=True,
        steam_home=fresh_steam,
        sunshine_dir=fresh_sun,
    )
    kept = json.loads((fresh_sun / "sunshine_state.json").read_text(encoding="utf-8"))
    assert kept == {"username": "gamer", "salt": "FRESH_SALT", "password": "FRESH_HASH"}


def test_wait_for_pod_network_fast_fails_when_runtime_stays_null(tmp_path: Path, monkeypatch) -> None:
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 25.0
        return clock["t"]

    monkeypatch.setattr("runpod_now.session.time.monotonic", fake_monotonic)

    class NullRuntimeProvider:
        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return []

        def create_pod(self, spec: PodLaunchSpec):
            raise NotImplementedError

        def get_pod(self, pod_id: str) -> PodInfo | None:
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-null-rt",
                status="RUNNING",
                uptime_seconds=None,
                supports_public_ip=True,
                ports=[],
            )

        def list_pods(self):
            return []

        def terminate_pod(self, pod_id: str) -> bool:
            return True

    mgr = SessionManager(
        AppConfig(),
        provider=NullRuntimeProvider(),
        state_store=StateStore(tmp_path / "s.json"),
        vault=SaveVault(tmp_path / "v"),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(RuntimeError, match="konteyner başlatamadı"):
        mgr._wait_for_pod_network("pod_stuck", timeout_sec=300, no_runtime_timeout_sec=120)

    class ZeroUptimeProvider(NullRuntimeProvider):
        def get_pod(self, pod_id: str) -> PodInfo | None:
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-zero-rt",
                status="RUNNING",
                uptime_seconds=0,
                supports_public_ip=True,
                ports=[],
            )

    clock["t"] = 0.0
    mgr_zero = SessionManager(
        AppConfig(),
        provider=ZeroUptimeProvider(),
        state_store=StateStore(tmp_path / "s_zero.json"),
        vault=SaveVault(tmp_path / "v_zero"),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(RuntimeError, match="konteyner başlatamadı"):
        mgr_zero._wait_for_pod_network("pod_zero", timeout_sec=300, no_runtime_timeout_sec=120)


def test_session_up_retries_next_gpu_when_sunshine_fails_to_start(tmp_path: Path) -> None:
    class _TwoGpuProvider:
        def __init__(self) -> None:
            self.created: list[str] = []
            self.terminated: list[str] = []
            self.pods: dict[str, PodInfo] = {}

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return [
                GpuOffer(
                    gpu_id="RTX 4000 Ada",
                    display_name="RTX 4000 Ada",
                    vram_gb=20,
                    community_price_usd=0.20,
                    available=True,
                ),
                GpuOffer(
                    gpu_id="RTX 4090",
                    display_name="RTX 4090",
                    vram_gb=24,
                    community_price_usd=0.34,
                    available=True,
                ),
            ]

        def create_pod(self, spec: PodLaunchSpec):
            pid = f"pod_{len(self.created) + 1}"
            self.created.append(pid)
            pod = PodInfo(
                pod_id=pid,
                name=spec.name,
                status="RUNNING",
                gpu_name=spec.gpu_id,
                hourly_price_usd=0.20 if pid == "pod_1" else 0.34,
                public_ip="203.0.113.10",
                ssh_port=30022,
                ports=[
                    PortMapping(private_port=22, public_port=30022, ip="203.0.113.10"),
                    PortMapping(private_port=47989, public_port=31989, ip="203.0.113.10"),
                    PortMapping(private_port=47990, public_port=31990, ip="203.0.113.10"),
                ],
            )
            self.pods[pid] = pod
            return pod

        def get_pod(self, pod_id: str):
            return None if pod_id in self.terminated else self.pods.get(pod_id)

        def list_pods(self):
            return [p for pid, p in self.pods.items() if pid not in self.terminated]

        def terminate_pod(self, pod_id: str):
            self.terminated.append(pod_id)
            return True

    class _SunshineProbeTransport:
        def __init__(self, pod_id: str) -> None:
            self.pod_id = pod_id

        def wait_ready(self, timeout_sec: int = 300) -> None:
            return None

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult

            if "RUNPOD_SUNSHINE:" in command:
                if self.pod_id == "pod_1":
                    return CommandResult(0, "RUNPOD_SUNSHINE:000:000:0\n", "")
                return CommandResult(0, "RUNPOD_SUNSHINE:200:200:1\n", "")
            return CommandResult(0, "", "")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    prov = _TwoGpuProvider()
    cfg = AppConfig()
    cfg.provider.allowed_datacenters = []
    state = StateStore(tmp_path / "state.json")
    mgr = SessionManager(
        cfg,
        provider=prov,
        state_store=state,
        vault=SaveVault(tmp_path / "v"),
        transport_factory=lambda p, _c: _SunshineProbeTransport(p.pod_id),
        sleep_fn=lambda _: None,
        moonlight_pairer=lambda host, _cfg, **_kw: (True, f"paired {host}"),
        moonlight_launcher=lambda host, _cfg, **_kw: (True, f"launched {host}"),
        skip_preflight=True,
    )
    res = mgr.up(auto_launch_moonlight=True)
    assert prov.created == ["pod_1", "pod_2"]
    assert prov.terminated == ["pod_1"]
    assert res.session.pod.pod_id == "pod_2"
    assert res.moonlight_launched is True


def test_auto_pair_moonlight_legacy_fallback_without_get_pin(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    sent_payloads: list[dict] = []
    proc = _FakePopenProc([None, None, 0])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/clients/list":
            if sent_payloads:
                return httpx.Response(200, json={"named_certs": [{"name": "legacy-client"}]})
            return httpx.Response(200, json={"named_certs": []})
        if req.url.path == "/serverinfo":
            return httpx.Response(200, text="<root/>")
        if req.url.path == "/api/pin" and req.method == "GET":
            return httpx.Response(404)
        if req.url.path == "/api/pin" and req.method == "POST":
            sent_payloads.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"status": True})
        return httpx.Response(404)

    ok, _msg = auto_pair_moonlight(
        "127.0.0.1",
        cfg,
        sunshine_web_url="https://127.0.0.1:47990",
        sunshine_user="gamer",
        sunshine_password="pw",
        pin="7890",
        client_name="legacy-client",
        popen_fn=lambda *_a, **_kw: proc,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    assert ok is True
    assert sent_payloads == [{"pin": "7890", "name": "legacy-client"}]


def test_udp_frame_pack_and_read_roundtrip() -> None:
    stream = bytearray()
    stream.extend(pack_udp_frame(47998, b"video-packet-1"))
    stream.extend(pack_udp_frame(48000, b"audio"))
    stream.extend(pack_udp_frame(47999, b""))

    def read_exact(n: int) -> bytes | None:
        if len(stream) < n:
            return None
        out = bytes(stream[:n])
        del stream[:n]
        return out

    assert read_udp_frame(read_exact) == (47998, b"video-packet-1")
    assert read_udp_frame(read_exact) == (48000, b"audio")
    assert read_udp_frame(read_exact) == (47999, b"")
    assert read_udp_frame(read_exact) is None


def test_local_stream_tunnel_relays_tcp_and_udp_bidirectionally(tmp_path: Path) -> None:
    import queue
    import socket

    # 1. TCP bridge loopback test (socketpair acts as fake Paramiko direct-tcpip channel)
    tunnel = LocalStreamTunnel(
        ssh_host="127.0.0.1",
        ssh_port=22,
        ssh_user="root",
        ssh_private_key=tmp_path / "unused_key",
        pod_id="pod_loopback",
    )

    remote_a, remote_b = socket.socketpair()
    local_a, local_b = socket.socketpair()

    class _FakeTransport:
        def is_active(self) -> bool:
            return True

        def open_channel(self, _kind: str, _dest, _src, timeout: float = 10):
            return remote_a

    def _tcp_echo_server() -> None:
        try:
            data = remote_b.recv(4096)
            if data:
                remote_b.sendall(b"ECHO:" + data)
        finally:
            remote_b.close()

    t_echo = threading.Thread(target=_tcp_echo_server, daemon=True)
    t_echo.start()
    t_bridge = threading.Thread(
        target=tunnel._bridge_tcp_conn,
        args=(local_b, ("127.0.0.1", 0), _FakeTransport(), 47989),
        daemon=True,
    )
    t_bridge.start()

    try:
        local_a.settimeout(3.0)
        local_a.sendall(b"serverinfo")
        assert local_a.recv(4096) == b"ECHO:serverinfo"
    finally:
        local_a.close()
        t_bridge.join(timeout=2.0)
        t_echo.join(timeout=2.0)

    # 2. UDP framed relay loopback test (in-memory fake Paramiko exec channel)
    class _FakeUdpChannel:
        def __init__(self) -> None:
            self.closed = False
            self._q: queue.Queue[bytes | None] = queue.Queue()
            self._timeout = 0.5

        def settimeout(self, t: float) -> None:
            self._timeout = t

        def sendall(self, data: bytes) -> None:
            if not self.closed:
                self._q.put(bytes(data))

        def recv(self, _n: int) -> bytes:
            try:
                item = self._q.get(timeout=self._timeout)
            except queue.Empty:
                raise socket.timeout()
            if item is None:
                return b""
            return item

        def close(self) -> None:
            self.closed = True
            self._q.put(None)

    fake_chan = _FakeUdpChannel()
    udp_srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_srv.bind(("127.0.0.1", 0))
    udp_srv.settimeout(0.2)
    relay_port = udp_srv.getsockname()[1]
    tunnel._udp_sockets[relay_port] = udp_srv

    t_up = threading.Thread(
        target=tunnel._udp_local_to_ssh_loop,
        args=(relay_port, udp_srv, fake_chan),
        daemon=True,
    )
    t_down = threading.Thread(
        target=tunnel._udp_ssh_to_local_loop,
        args=(fake_chan,),
        daemon=True,
    )
    t_up.start()
    t_down.start()

    udp_cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_cli.settimeout(3.0)
    try:
        udp_cli.sendto(b"MOONLIGHT_UDP_PING", ("127.0.0.1", relay_port))
        reply, _addr = udp_cli.recvfrom(4096)
        assert reply == b"MOONLIGHT_UDP_PING"
    finally:
        tunnel.stop()
        udp_cli.close()
        t_up.join(timeout=2.0)
        t_down.join(timeout=2.0)


def test_local_stream_tunnel_retries_with_ssh_agent_when_key_encrypted(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import paramiko

    calls: list[dict] = []

    class _FakeTransport:
        sock = None

        def set_keepalive(self, _n: int) -> None:
            return None

        def is_active(self) -> bool:
            return True

    class _FakeSSHClient:
        def set_missing_host_key_policy(self, _policy) -> None:
            return None

        def connect(self, **kwargs) -> None:
            calls.append(dict(kwargs))
            if "key_filename" in kwargs:
                raise paramiko.PasswordRequiredException("Private key file is encrypted")

        def get_transport(self):
            return _FakeTransport()

        def close(self) -> None:
            return None

    monkeypatch.setattr(paramiko, "SSHClient", _FakeSSHClient)

    tunnel = LocalStreamTunnel(
        ssh_host="205.196.17.108",
        ssh_port=12983,
        ssh_user="root",
        ssh_private_key=tmp_path / "id_ed25519",
        pod_id="pod_enc",
    )
    monkeypatch.setattr(tunnel, "_start_tcp_forwarders", lambda _t: None)
    monkeypatch.setattr(tunnel, "_start_udp_relay", lambda _t: None)

    tunnel.start()
    try:
        assert tunnel.is_running() is True
        assert len(calls) == 2
        assert calls[0]["key_filename"] == str(tmp_path / "id_ed25519")
        assert calls[0]["allow_agent"] is True
        assert "key_filename" not in calls[1]
        assert calls[1]["allow_agent"] is True
    finally:
        tunnel.stop()


def test_auto_pair_moonlight_rejects_step5_failure_when_client_not_persisted(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    proc = _FakePopenProc([None, None, 0])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/clients/list":
            return httpx.Response(200, json={"named_certs": []})
        if req.url.path == "/serverinfo":
            return httpx.Response(200, text="<root/>")
        if req.url.path == "/api/pin" and req.method == "GET":
            return httpx.Response(200, json={"pairings": [{"id": "abcdef0123456789abcdef0123456789"}]})
        if req.url.path == "/api/pin" and req.method == "POST":
            return httpx.Response(200, json={"status": True})
        return httpx.Response(404)

    ok, msg = auto_pair_moonlight(
        "205.196.17.108:12985",
        cfg,
        sunshine_web_url="https://205.196.17.108:12986",
        sunshine_user="gamer",
        sunshine_password="pw",
        pin="5555",
        client_name="mac-client",
        popen_fn=lambda *_a, **_kw: proc,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    assert ok is False
    assert "NAT" in msg or "kaydedilmedi" in msg


def test_create_pod_sends_start_ssh_and_support_public_ip() -> None:
    captured_inputs: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_inputs.append(body["variables"]["input"])
        return httpx.Response(
            200,
            json={
                "data": {
                    "podFindAndDeployOnDemand": {
                        "id": "pod_ssh_1",
                        "name": "runpod-now-ssh",
                        "desiredStatus": "CREATED",
                        "costPerHr": 0.25,
                        "machine": {"gpuDisplayName": "RTX A4000", "dataCenterId": "EU-RO-1"},
                        "runtime": {"ports": []},
                    }
                }
            },
        )

    provider = RunPodProvider("rpa_test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    spec = PodLaunchSpec(
        name="runpod-now-ssh",
        gpu_id="NVIDIA RTX A4000",
        docker_image="ghcr.io/mertcanureten/runpod-now:latest",
        cloud_type=CloudType.SECURE,
        container_disk_gb=25,
        ephemeral_volume_gb=120,
    )
    provider.create_pod(spec)
    assert len(captured_inputs) == 1
    assert captured_inputs[0]["startSsh"] is True
    assert captured_inputs[0]["supportPublicIp"] is True


def test_session_up_archives_stale_session_when_retry_exhausts_candidates(tmp_path: Path) -> None:
    class _FailBootThenNoStockProvider:
        def __init__(self) -> None:
            self.calls = 0
            self.terminated: list[str] = []

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            return [
                GpuOffer(
                    gpu_id="RTX A4000",
                    display_name="RTX A4000",
                    vram_gb=16,
                    community_price_usd=0.17,
                    available=True,
                ),
                GpuOffer(
                    gpu_id="RTX 4090",
                    display_name="RTX 4090",
                    vram_gb=24,
                    community_price_usd=0.34,
                    available=True,
                ),
            ]

        def create_pod(self, spec: PodLaunchSpec):
            self.calls += 1
            if self.calls == 1:
                return PodInfo(
                    pod_id="pod_fail_1",
                    name=spec.name,
                    status="RUNNING",
                    gpu_name="RTX A4000",
                    hourly_price_usd=0.17,
                    public_ip="203.0.113.2",
                    ssh_port=22022,
                    ports=[PortMapping(private_port=22, public_port=22022, ip="203.0.113.2")],
                )
            raise RuntimeError("no stock left")

        def get_pod(self, pod_id: str):
            return PodInfo(
                pod_id=pod_id,
                name="runpod-now-fail",
                status="RUNNING",
                public_ip="203.0.113.2",
                ssh_port=22022,
                ports=[PortMapping(private_port=22, public_port=22022, ip="203.0.113.2")],
            )

        def list_pods(self):
            return []

        def terminate_pod(self, pod_id: str):
            self.terminated.append(pod_id)
            return True

    class _FailSshTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            raise TimeoutError("SSH refused")

        def run(self, command: str, timeout_sec: int = 180):
            raise NotImplementedError

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            raise NotImplementedError

        def download_file(self, remote_path: str, local_path: Path) -> None:
            raise NotImplementedError

        def close(self) -> None:
            return None

    prov = _FailBootThenNoStockProvider()
    cfg = AppConfig()
    cfg.provider.allowed_datacenters = []
    state = StateStore(tmp_path / "state.json")
    mgr = SessionManager(
        cfg,
        provider=prov,
        state_store=state,
        vault=SaveVault(tmp_path / "v"),
        transport_factory=lambda _p, _c: _FailSshTransport(),
        sleep_fn=lambda _: None,
        skip_preflight=True,
    )
    with pytest.raises(RuntimeError, match="Hiçbir GPU/bölgede pod başlatılamadı"):
        mgr.up(auto_launch_moonlight=False)
    assert prov.terminated == ["pod_fail_1"]
    assert state.get_active() is None
    doc = state.load()
    assert len(doc.history) == 1
    assert doc.history[0].pod.pod_id == "pod_fail_1"


def test_hydrate_deduplicates_sunshine_named_devices_by_cert(tmp_path: Path) -> None:
    old_steam = tmp_path / "old" / ".local" / "share" / "Steam"
    old_sun = tmp_path / "old" / ".config" / "sunshine"
    old_steam.mkdir(parents=True)
    old_sun.mkdir(parents=True)
    dup_cert = "-----BEGIN CERTIFICATE-----\nFAKECERT\n-----END CERTIFICATE-----\n"
    (old_sun / "sunshine_state.json").write_text(
        json.dumps(
            {
                "username": "gamer",
                "salt": "OLD_SALT",
                "password": "OLD_PASSWORD",
                "root": {
                    "uniqueid": "HOST-UUID-DUP",
                    "named_devices": [
                        {"name": "mac", "cert": dup_cert, "uuid": "UUID-1", "enabled": "true"},
                        {"name": "mac", "cert": dup_cert, "uuid": "UUID-2", "enabled": "true"},
                        {"name": "mac", "cert": dup_cert, "uuid": "UUID-3", "enabled": "true"},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    arc = tmp_path / "dup.tar.gz"
    res = create_backup_snapshot(
        arc,
        graceful_shutdown=False,
        sync_steam_config=True,
        steam_home=old_steam,
        sunshine_dir=old_sun,
    )

    new_steam = tmp_path / "new" / ".local" / "share" / "Steam"
    new_sun = tmp_path / "new" / ".config" / "sunshine"
    new_steam.mkdir(parents=True)
    new_sun.mkdir(parents=True)
    (new_sun / "sunshine_state.json").write_text(
        json.dumps({"username": "gamer", "salt": "NEW_SALT", "password": "NEW_PASSWORD"}),
        encoding="utf-8",
    )
    hydrate_from_snapshot(
        arc,
        expected_sha256=res.sha256,
        sync_steam_config=True,
        steam_home=new_steam,
        sunshine_dir=new_sun,
    )
    merged = json.loads((new_sun / "sunshine_state.json").read_text(encoding="utf-8"))
    assert merged["salt"] == "NEW_SALT"
    assert merged["password"] == "NEW_PASSWORD"
    devices = merged["root"]["named_devices"]
    assert len(devices) == 1
    assert devices[0]["uuid"] == "UUID-3"
    assert devices[0]["enabled"] == "true"


def test_auto_pair_moonlight_unpairs_stale_clients_before_pairing(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Moonlight"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = MoonlightConfig(executable_path=str(fake_exe))

    events: list[str] = []
    clients_state: list[dict[str, str]] = [{"name": "mac-test-client"}]
    proc = _FakePopenProc([None, None, 0])

    def fake_popen(cmd, **_kwargs):
        events.append("popen_pair")
        return proc

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/clients/list":
            return httpx.Response(200, json={"named_certs": list(clients_state)})
        if req.url.path == "/serverinfo":
            return httpx.Response(200, text="<root/>")
        if req.url.path == "/api/clients/unpair-all" and req.method == "POST":
            events.append("unpair_all")
            clients_state.clear()
            return httpx.Response(200, json={"status": True})
        if req.url.path == "/api/pin" and req.method == "GET":
            return httpx.Response(200, json={"pairings": [{"id": "11112222333344445555666677778888"}]})
        if req.url.path == "/api/pin" and req.method == "POST":
            events.append("post_pin")
            clients_state.append({"name": "mac-test-client"})
            return httpx.Response(200, json={"status": True})
        return httpx.Response(404)

    ok, msg = auto_pair_moonlight(
        "127.0.0.1",
        cfg,
        sunshine_web_url="https://127.0.0.1:47990",
        sunshine_user="gamer",
        sunshine_password="pw",
        pin="2468",
        client_name="mac-test-client",
        popen_fn=fake_popen,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    assert ok is True
    assert "otomatik eşleştirildi" in msg
    assert events == ["unpair_all", "popen_pair", "post_pin"]
    assert len(clients_state) == 1


def test_dockerfile_and_entrypoint_crash_loop_hardening() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dockerfile = (repo_root / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics" in dockerfile
    assert "NVIDIA_DRIVER_CAPABILITIES=all" not in dockerfile

    entrypoint = (repo_root / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "set -euo pipefail" not in entrypoint
    assert "set -e\n" not in entrypoint
    assert "runpod_now_boot.log" in entrypoint
    assert "pgrep -x sshd" in entrypoint
    assert "steam-libs-amd64" in dockerfile
    assert "steam-libs-i386" in dockerfile
    assert "xdg-desktop-portal" in dockerfile
    assert "/usr/bin/steamdeps" in dockerfile
    assert "chown -R gamer:gamer /home/gamer/.local" in entrypoint
    assert "chown -R gamer:gamer /workspace/steam /workspace/saves_staging" in entrypoint
    assert "chmod -R a+rwX /workspace/steam /workspace/saves_staging" in entrypoint
    assert "chmod 1777 /tmp/.X11-unix" in entrypoint
    assert 'su - gamer -c "Xvfb' in entrypoint
    assert "pulseaudio -n" in entrypoint
    assert "auth-anonymous=1" in entrypoint

    launch_steam = (repo_root / "docker" / "launch-steam.sh").read_text(encoding="utf-8")
    assert "steam-runtime-check-requirements" in launch_steam
    assert "-no-cef-sandbox" in launch_steam

    apps_json = json.loads((repo_root / "docker" / "sunshine" / "apps.json").read_text(encoding="utf-8"))
    steam_app = next(a for a in apps_json["apps"] if a["name"] == "Steam")
    assert steam_app["detached"] == ["/usr/local/bin/launch-steam.sh"]
    assert "COPY docker/launch-steam.sh /usr/local/bin/launch-steam.sh" in dockerfile


def test_ssh_abort_check_detects_crash_loops_and_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpod_now.session as session_mod

    fake_now = [0.0]
    monkeypatch.setattr(session_mod.time, "monotonic", lambda: fake_now[0])

    current_pod: list[PodInfo | None] = []

    class _StubProvider:
        def get_pod(self, pod_id: str) -> PodInfo | None:
            return current_pod[0]

    mgr = SessionManager(
        AppConfig(),
        provider=_StubProvider(),  # type: ignore[arg-type]
        state_store=StateStore(tmp_path / "state.json"),
        vault=SaveVault(tmp_path / "v"),
        skip_preflight=True,
    )

    # 1. Healthy rising uptime -> always None
    check = mgr._make_ssh_abort_check("p1")
    for t, up in ((0.0, 1), (10.0, 12), (20.0, 25), (35.0, 40)):
        fake_now[0] = t
        current_pod[:] = [PodInfo(pod_id="p1", name="n", status="RUNNING", uptime_seconds=up)]
        assert check() is None

    # 2. Uptime reset (5 -> 1) -> crash loop detected
    fake_now[0] = 0.0
    check = mgr._make_ssh_abort_check("p2")
    current_pod[:] = [PodInfo(pod_id="p2", name="n", status="RUNNING", uptime_seconds=5)]
    assert check() is None
    fake_now[0] = 10.0
    current_pod[:] = [PodInfo(pod_id="p2", name="n", status="RUNNING", uptime_seconds=1)]
    msg = check()
    assert msg is not None and "crash loop" in msg

    # 3. Stuck at uptime <= 5 after >= 30s -> crash loop detected
    fake_now[0] = 0.0
    check = mgr._make_ssh_abort_check("p3")
    current_pod[:] = [PodInfo(pod_id="p3", name="n", status="RUNNING", uptime_seconds=2)]
    assert check() is None
    fake_now[0] = 31.0
    current_pod[:] = [PodInfo(pod_id="p3", name="n", status="RUNNING", uptime_seconds=2)]
    msg = check()
    assert msg is not None and "kararlı başlayamadı" in msg

    # 4. Remote pod terminated (EXITED or None) -> detected
    fake_now[0] = 0.0
    check = mgr._make_ssh_abort_check("p4")
    current_pod[:] = [PodInfo(pod_id="p4", name="n", status="EXITED", uptime_seconds=0)]
    msg = check()
    assert msg is not None and "EXITED" in msg

    fake_now[0] = 0.0
    check = mgr._make_ssh_abort_check("p5")
    current_pod[:] = [None]
    msg = check()
    assert msg is not None and "silinmiş" in msg


def test_paramiko_transport_wait_ready_aborts_immediately() -> None:
    from runpod_now.sync.transport import ParamikoTransport

    t = ParamikoTransport(host="127.0.0.1", port=1, connect_timeout_sec=1)
    with pytest.raises(RuntimeError, match="crash loop detected"):
        t.wait_ready(timeout_sec=30, abort_check=lambda: "crash loop detected")


def test_wait_for_pod_network_default_no_runtime_timeout_is_150s() -> None:
    import inspect

    sig = inspect.signature(SessionManager._wait_for_pod_network)
    assert sig.parameters["no_runtime_timeout_sec"].default == 150


def test_session_up_deprioritizes_recently_failed_gpu_on_retry(tmp_path: Path) -> None:
    deployed: list[str] = []
    terminated: list[str] = []
    attempt = [0]

    class _CooldownProvider(RunPodProvider):
        def __init__(self) -> None:
            self.api_key = "test-key"

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            if cloud_type != CloudType.COMMUNITY:
                return []
            return [
                GpuOffer(
                    gpu_id="GPU-A",
                    display_name="GPU A",
                    vram_gb=24,
                    community_price_usd=0.30,
                    available=True,
                    stock_status="Low",
                ),
                GpuOffer(
                    gpu_id="GPU-B",
                    display_name="GPU B",
                    vram_gb=24,
                    community_price_usd=0.35,
                    available=True,
                    stock_status="Low",
                ),
            ]

        def create_pod(self, spec: PodLaunchSpec):
            deployed.append(spec.gpu_id)
            attempt[0] += 1
            return PodInfo(
                pod_id=f"pod_{attempt[0]}",
                name=spec.name,
                status="RUNNING",
                gpu_name=spec.gpu_id,
                hourly_price_usd=0.30,
                public_ip="203.0.113.10",
                ssh_port=22022,
                ports=[PortMapping(private_port=22, public_port=22022, ip="203.0.113.10")],
            )

        def get_pod(self, pod_id: str):
            return PodInfo(
                pod_id=pod_id,
                name="n",
                status="RUNNING",
                public_ip="203.0.113.10",
                ssh_port=22022,
                ports=[PortMapping(private_port=22, public_port=22022, ip="203.0.113.10")],
            )

        def list_pods(self):
            return []

        def terminate_pod(self, pod_id: str):
            terminated.append(pod_id)
            return True

    class _FakeTransport:
        def __init__(self, should_fail: bool) -> None:
            self.should_fail = should_fail

        def wait_ready(self, timeout_sec: int = 300) -> None:
            if self.should_fail:
                raise RuntimeError("SSH crash loop")

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult
            return CommandResult(exit_code=0, stdout="RUNPOD_SUNSHINE:200:200:1\n", stderr="")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    cfg = AppConfig()
    cfg.provider.allowed_datacenters = []
    cfg.provider.gpu_preferences = ["GPU-A", "GPU-B"]
    cfg.provider.max_hourly_price_usd = 0.55
    cfg.provider.min_vram_gb = 16
    state = StateStore(tmp_path / "state.json")
    mgr = SessionManager(
        cfg,
        provider=_CooldownProvider(),
        state_store=state,
        vault=SaveVault(tmp_path / "v"),
        transport_factory=lambda p, _c: _FakeTransport(should_fail=(p.gpu_name in ("GPU-A", "GPU A"))),
        sleep_fn=lambda _: None,
        skip_preflight=True,
    )
    # First up(): tries GPU-A (fails), immediately falls over to GPU-B (succeeds)
    res1 = mgr.up(auto_launch_moonlight=False)
    assert deployed == ["GPU-A", "GPU-B"]
    assert terminated == ["pod_1"]
    assert res1.session.pod.gpu_name == "GPU B"

    # End session, then verify second up() tries GPU-B FIRST because GPU-A is on cooldown
    state.archive_active(res1.session)
    deployed.clear()
    res2 = mgr.up(auto_launch_moonlight=False)
    assert deployed == ["GPU-B"]
    assert res2.session.pod.gpu_name == "GPU B"


def test_session_up_refreshes_live_stock_after_initial_candidates_exhaust(tmp_path: Path) -> None:
    offer_calls = [0]
    deployed: list[str] = []

    class _RefreshProvider(RunPodProvider):
        def __init__(self) -> None:
            self.api_key = "test-key"

        def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY):
            if cloud_type == CloudType.COMMUNITY:
                offer_calls[0] += 1
                if offer_calls[0] == 1:
                    return [
                        GpuOffer(
                            gpu_id="GPU-STALE",
                            display_name="GPU Stale",
                            vram_gb=24,
                            community_price_usd=0.30,
                            available=True,
                            stock_status="Low",
                        )
                    ]
                return [
                    GpuOffer(
                        gpu_id="GPU-STALE",
                        display_name="GPU Stale",
                        vram_gb=24,
                        community_price_usd=0.30,
                        available=True,
                        stock_status="Low",
                    ),
                    GpuOffer(
                        gpu_id="GPU-FRESH",
                        display_name="GPU Fresh",
                        vram_gb=24,
                        community_price_usd=0.32,
                        available=True,
                        stock_status="Medium",
                    ),
                ]
            return []

        def create_pod(self, spec: PodLaunchSpec):
            deployed.append(spec.gpu_id)
            if spec.gpu_id == "GPU-STALE":
                raise RuntimeError("no stock")
            return PodInfo(
                pod_id="pod_fresh",
                name=spec.name,
                status="RUNNING",
                gpu_name="GPU Fresh",
                hourly_price_usd=0.32,
                public_ip="203.0.113.20",
                ssh_port=22022,
                ports=[PortMapping(private_port=22, public_port=22022, ip="203.0.113.20")],
            )

        def get_pod(self, pod_id: str):
            return PodInfo(
                pod_id=pod_id,
                name="n",
                status="RUNNING",
                public_ip="203.0.113.20",
                ssh_port=22022,
                ports=[PortMapping(private_port=22, public_port=22022, ip="203.0.113.20")],
            )

        def list_pods(self):
            return []

        def terminate_pod(self, pod_id: str):
            return True

    class _OkTransport:
        def wait_ready(self, timeout_sec: int = 300) -> None:
            return None

        def run(self, command: str, timeout_sec: int = 180):
            from runpod_now.sync.transport import CommandResult
            return CommandResult(exit_code=0, stdout="RUNPOD_SUNSHINE:200:200:1\n", stderr="")

        def upload_file(self, local_path: Path, remote_path: str) -> None:
            return None

        def download_file(self, remote_path: str, local_path: Path) -> None:
            return None

        def close(self) -> None:
            return None

    cfg = AppConfig()
    cfg.provider.allowed_datacenters = []
    cfg.provider.max_hourly_price_usd = 0.55
    cfg.provider.min_vram_gb = 16
    mgr = SessionManager(
        cfg,
        provider=_RefreshProvider(),
        state_store=StateStore(tmp_path / "state.json"),
        vault=SaveVault(tmp_path / "v"),
        transport_factory=lambda _p, _c: _OkTransport(),
        sleep_fn=lambda _: None,
        skip_preflight=True,
    )
    res = mgr.up(auto_launch_moonlight=False)
    assert offer_calls[0] == 2
    assert deployed == ["GPU-STALE", "GPU-FRESH"]
    assert res.session.pod.pod_id == "pod_fresh"


def test_steamrt3_optout_target_appid_and_nvenc_quality_configs() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    launch_steam = (repo_root / "docker" / "launch-steam.sh").read_text(encoding="utf-8")
    assert "STEAM_FORCE_CLIENT=scout" in launch_steam
    assert ".steam-disable-steamrt64-client" in launch_steam
    assert "TARGET_STEAM_APP_ID" in launch_steam
    assert "steam://rungameid/" in launch_steam
    assert 'rm -f "${target}"' in launch_steam

    dockerfile = (repo_root / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "/usr/bin/steam.real" in dockerfile
    assert "STEAM_FORCE_CLIENT=scout" in dockerfile

    sunshine_conf = (repo_root / "docker" / "sunshine" / "sunshine.conf").read_text(encoding="utf-8")
    assert "nvenc_preset = 5" in sunshine_conf
    assert "nvenc_twopass = full_res" in sunshine_conf
    assert "nvenc_spatial_aq = enabled" in sunshine_conf
    assert "qp = 20" in sunshine_conf


def test_steam_identifier_openid_xml_and_web_api_sync() -> None:
    from runpod_now.steam import (
        build_steam_openid_url,
        fetch_steam_owned_games,
        parse_steam_identifier,
        verify_steam_openid_callback,
    )

    assert parse_steam_identifier("76561198000000001") == ("steamid", "76561198000000001")
    assert parse_steam_identifier("https://steamcommunity.com/profiles/76561198000000001/") == (
        "steamid",
        "76561198000000001",
    )
    assert parse_steam_identifier("https://steamcommunity.com/id/myvanity/games") == (
        "vanity",
        "myvanity",
    )
    assert parse_steam_identifier("myvanity") == ("vanity", "myvanity")

    url = build_steam_openid_url("http://127.0.0.1:8765/api/steam/openid-callback", "http://127.0.0.1:8765")
    assert "https://steamcommunity.com/openid/login?" in url
    assert "openid.mode=checkid_setup" in url

    openid_client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ns:http://specs.openid.net/auth/2.0\nis_valid:true\n"))
    )
    sid = verify_steam_openid_callback(
        {"openid.claimed_id": "https://steamcommunity.com/openid/id/76561198000000001"},
        http_client=openid_client,
    )
    assert sid == "76561198000000001"

    xml_payload = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        "<gamesList><steamID64>76561198000000001</steamID64><steamID><![CDATA[Mertcan]]></steamID>"
        "<games>"
        "<game><appID>1145350</appID><name><![CDATA[Hades II]]></name><hoursOnRecord>12.5</hoursOnRecord></game>"
        "<game><appID>413150</appID><name><![CDATA[Stardew Valley]]></name><hoursOnRecord>88.0</hoursOnRecord></game>"
        "</games></gamesList>"
    )
    xml_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=xml_payload)))
    res_xml = fetch_steam_owned_games("76561198000000001", http_client=xml_client)
    assert res_xml.persona_name == "Mertcan"
    assert [g.app_id for g in res_xml.games] == [413150, 1145350]
    assert res_xml.source == "xml"

    def api_handler(req: httpx.Request) -> httpx.Response:
        if "GetOwnedGames" in str(req.url):
            return httpx.Response(
                200,
                json={"response": {"games": [{"appid": 620, "name": "Portal 2", "playtime_forever": 300}]}},
            )
        if "GetPlayerSummaries" in str(req.url):
            return httpx.Response(
                200,
                json={"response": {"players": [{"personaname": "MertcanAPI", "profileurl": "https://steamcommunity.com/id/m/"}]}},
            )
        return httpx.Response(404)

    api_client = httpx.Client(transport=httpx.MockTransport(api_handler))
    res_api = fetch_steam_owned_games("76561198000000001", api_key="KEY123", http_client=api_client)
    assert res_api.persona_name == "MertcanAPI"
    assert res_api.games[0].title == "Portal 2"
    assert res_api.games[0].playtime_hours == 5.0
    assert res_api.source == "web_api"

    priv_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="<gamesList><error>This profile is private.</error></gamesList>")
        )
    )
    with pytest.raises(ValueError, match="Oyun Detayları"):
        fetch_steam_owned_games("76561198000000001", http_client=priv_client, local_steam_dirs=[])


def test_steam_sync_falls_back_to_local_steam_vdf_and_store_browse(tmp_path: Path) -> None:
    from runpod_now.steam import fetch_steam_owned_games

    cfg_dir = tmp_path / "userdata" / "430346688" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "localconfig.vdf").write_text(
        '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { "apps" {\n'
        '  "730" { "Playtime" "1200" "LastPlayed" "1700000000" }\n'
        '  "227300" { "Playtime" "3000" "LastPlayed" "1700000000" }\n'
        '} } } } }\n',
        encoding="utf-8",
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/profiles/76561198390612416/?xml=1" in url:
            return httpx.Response(
                200,
                text=(
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    "<profile><steamID64>76561198390612416</steamID64>"
                    "<steamID><![CDATA[mertcanureten]]></steamID>"
                    "<customURL><![CDATA[mertcanureten]]></customURL>"
                    "<privacyState>public</privacyState></profile>"
                ),
            )
        if "/games?tab=all&xml=1" in url:
            return httpx.Response(
                200,
                text="<html><title>Steam Community :: Sign In</title></html>",
            )
        if "IStoreBrowseService/GetItems/v1/" in url:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "store_items": [
                            {"appid": 730, "type": 0, "success": 1, "name": "Counter-Strike 2"},
                            {"appid": 227300, "type": 0, "success": 1, "name": "Euro Truck Simulator 2"},
                        ]
                    }
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    res = fetch_steam_owned_games(
        "76561198390612416",
        http_client=client,
        local_steam_dirs=[tmp_path],
    )
    assert res.source == "local_steam"
    assert res.persona_name == "mertcanureten"
    assert [g.title for g in res.games] == ["Euro Truck Simulator 2", "Counter-Strike 2"]
    assert res.games[0].playtime_hours == 50.0
    assert res.games[1].playtime_hours == 20.0

    # Without local Steam, Valve login gate raises a helpful Web API key message
    with pytest.raises(ValueError, match="steamcommunity.com/dev/apikey"):
        fetch_steam_owned_games(
            "76561198390612416",
            http_client=client,
            local_steam_dirs=[],
        )


def test_library_sync_steam_games_replaces_demo_and_preserves_system(tmp_path: Path) -> None:
    from runpod_now.library import GameLibraryStore

    store = GameLibraryStore(tmp_path / "library.json")
    store.upsert_game(title="Custom Manual Game", steam_app_id=999, genre="Indie")
    count = store.sync_steam_games(
        [
            {"app_id": 1145350, "title": "Hades II", "playtime_hours": 15.0},
            {"app_id": 413150, "title": "Stardew Valley", "playtime_hours": 90.0},
        ]
    )
    assert count == 2
    ids = {g.game_id for g in store.load().games}
    assert "steam-big-picture" in ids
    assert "remote-desktop" in ids
    assert "custom-manual-game" in ids
    assert "steam-1145350" in ids
    assert "steam-413150" in ids
    assert "cyberpunk-2077" not in ids
    assert "elden-ring" not in ids

    enriched = store.list_enriched([], ephemeral_volume_gb=120)
    assert enriched[0]["game_id"] == "steam-big-picture"
    assert enriched[1]["game_id"] == "steam-413150"


def test_steam_sync_disconnect_and_play_target_appid_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from runpod_now.library import GameLibraryStore
    from runpod_now.steam import OwnedSteamGame, SteamSyncResult
    from runpod_now.ui import server as ui_server

    cfg_path = tmp_path / "config.yaml"
    lib_store = GameLibraryStore(tmp_path / "library.json")
    state_store = StateStore(tmp_path / "state.json")

    def fake_fetch(identifier: str, *, api_key: str = ""):
        return SteamSyncResult(
            steam_id="76561198000000001",
            persona_name="Mertcan",
            profile_url="https://steamcommunity.com/profiles/76561198000000001",
            games=[OwnedSteamGame(app_id=413150, title="Stardew Valley", playtime_hours=50.0)],
            source="xml",
        )

    monkeypatch.setattr(ui_server, "fetch_steam_owned_games", fake_fetch)

    captured: dict[str, object] = {}

    class _CapManager:
        def __init__(self) -> None:
            pass

        def up(self, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop-here")

    ctrl = ui_server.DashboardController(
        config_path=cfg_path,
        state_store=state_store,
        library_store=lib_store,
        session_manager_factory=lambda _c, _l: _CapManager(),  # type: ignore[return-value]
        enable_auto_checkpoint_loop=False,
        enable_auto_bootstrap=False,
    )

    st, _, body = ui_server.dispatch_http_request(
        ctrl, "POST", "/api/steam/sync", json.dumps({"identifier": "76561198000000001"}).encode("utf-8")
    )
    assert st == 200
    data = json.loads(body.decode("utf-8"))
    assert data["imported_count"] == 1
    assert data["persona_name"] == "Mertcan"

    st_play, _, _ = ui_server.dispatch_http_request(
        ctrl, "POST", "/api/library/play", json.dumps({"game_id": "steam-413150"}).encode("utf-8")
    )
    assert st_play == 202
    import time as _t
    for _ in range(20):
        if "target_steam_app_id" in captured:
            break
        _t.sleep(0.05)
    assert captured.get("target_steam_app_id") == 413150

    st_disc, _, _ = ui_server.dispatch_http_request(ctrl, "POST", "/api/steam/disconnect", b"{}")
    assert st_disc == 200
    assert ctrl.get_overview()["steam"]["connected"] is False


def test_steam_storage_size_parsing_and_library_size_enrichment(tmp_path: Path) -> None:
    from runpod_now.library import GameLibraryStore, LibraryDocument, LibraryGame
    from runpod_now.steam import parse_storage_gb_from_requirements

    assert parse_storage_gb_from_requirements({"minimum": "<li><strong>Storage:</strong> 85 GB available space</li>"}) == 85
    assert parse_storage_gb_from_requirements({"minimum": "Hard Drive: 500 MB free space"}) == 1
    assert parse_storage_gb_from_requirements({"minimum": "Disk Space: 1.2 TB available"}) == 1229
    assert parse_storage_gb_from_requirements([]) is None
    assert parse_storage_gb_from_requirements({"minimum": "No storage listed"}) is None

    store = GameLibraryStore(tmp_path / "library.json")
    # Simulate legacy Steam game imported with hardcoded 40 GB placeholder
    store.save(
        LibraryDocument(
            games=[
                LibraryGame(
                    game_id="steam-730",
                    title="Counter-Strike 2",
                    steam_app_id=730,
                    source="steam",
                    estimated_install_gb=40,
                    size_checked=False,
                    playtime_hours=100.0,
                )
            ]
        )
    )
    assert store.pending_steam_size_app_ids() == [730]

    # Newly synced games default to None (not fake 40 GB)
    store.sync_steam_games(
        [
            {"app_id": 730, "title": "Counter-Strike 2", "playtime_hours": 100.0},
            {"app_id": 648800, "title": "Raft", "playtime_hours": 40.0},
        ],
        replace_demo_games=False,
    )
    by_id = {g.steam_app_id: g for g in store.load().games}
    assert by_id[730].estimated_install_gb is None
    assert by_id[648800].estimated_install_gb is None
    assert set(store.pending_steam_size_app_ids()) == {730, 648800}

    # Updating real sizes persists them and clears pending queue
    updated = store.update_steam_sizes({730: 85, 648800: 10})
    assert updated == 2
    by_id = {g.steam_app_id: g for g in store.load().games}
    assert by_id[730].estimated_install_gb == 85
    assert by_id[730].size_checked is True
    assert by_id[648800].estimated_install_gb == 10
    assert by_id[648800].size_checked is True
    assert store.pending_steam_size_app_ids() == []
