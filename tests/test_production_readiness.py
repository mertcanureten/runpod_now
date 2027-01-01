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
from runpod_now.models import CloudType, GpuOffer, PodInfo, SessionRecord
from runpod_now.moonlight import build_moonlight_command, find_moonlight_executable
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.providers.runpod import RunPodApiError, RunPodProvider, select_best_gpu_from_offers
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.vault import SaveVault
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
    assert (sun_dst / "sunshine_state.json").read_text(encoding="utf-8") == '{"root":{"uniqueid":"abc"}}'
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
