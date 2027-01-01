"""Integration tests for the local Web Control Center HTTP server, Game Library & REST API."""

from __future__ import annotations

import time
from pathlib import Path

import httpx

from runpod_now.config import AppConfig, save_config
from runpod_now.library import GameLibraryStore
from runpod_now.models import CloudType, GpuOffer, PodInfo, PortMapping
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.archive import create_tar_gz
from runpod_now.sync.vault import SaveVault
from runpod_now.ui.server import DashboardController, dispatch_http_request


class UiFakeProvider:
    def __init__(self) -> None:
        self.pods: dict[str, PodInfo] = {}

    def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
        return [
            GpuOffer(
                gpu_id="RTX 4000 Ada",
                display_name="NVIDIA RTX 4000 Ada Generation",
                vram_gb=20,
                community_price_usd=0.34,
                secure_price_usd=0.44,
                available=True,
            )
        ]

    def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
        pod = PodInfo(
            pod_id="pod_ui_1",
            name=spec.name,
            status="RUNNING",
            gpu_name="NVIDIA RTX 4000 Ada Generation",
            hourly_price_usd=0.34,
            datacenter_id=spec.datacenter_id or "EU-RO-1",
            public_ip="203.0.113.77",
            ssh_port=30022,
            ports=[
                PortMapping(private_port=22, public_port=30022, ip="203.0.113.77"),
                PortMapping(private_port=47989, public_port=31989, ip="203.0.113.77"),
                PortMapping(private_port=47990, public_port=31990, ip="203.0.113.77"),
            ],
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


class UiNoopTransport:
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


def test_web_ui_endpoints_library_and_secret_masking(tmp_path: Path) -> None:
    pub = tmp_path / "id_ed25519.pub"
    priv = tmp_path / "id_ed25519"
    pub.write_text("ssh-ed25519 AAAATest", encoding="utf-8")
    priv.write_text("PRIVATE", encoding="utf-8")

    vault_dir = tmp_path / "vault"
    vault = SaveVault(vault_dir)
    for idx in (1, 2):
        sdir = tmp_path / f"s_{idx}"
        sdir.mkdir()
        (sdir / "data.sav").write_text(f"v{idx}", encoding="utf-8")
        arc = tmp_path / f"s_{idx}.tar.gz"
        sha, _, cnt = create_tar_gz(sdir, arc)
        vault.commit_snapshot(
            arc,
            expected_sha256=sha,
            file_count=cnt,
            ludusavi_games=["Elden Ring", "Disco Elysium"],
            snapshot_id=f"snap_{idx}",
        )

    cfg = AppConfig()
    cfg.provider.api_key = "rpa_super_secret_9999"
    cfg.provider.docker_image = "ghcr.io/realuser/runpod-now:latest"
    cfg.ssh.public_key_path = str(pub)
    cfg.ssh.private_key_path = str(priv)
    cfg.saves.local_vault_dir = str(vault_dir)

    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    provider = UiFakeProvider()
    state = StateStore(tmp_path / "state.json")
    lib_store = GameLibraryStore(tmp_path / "library.json")

    def make_manager(c: AppConfig, log_fn) -> SessionManager:
        return SessionManager(
            c,
            provider=provider,
            state_store=state,
            vault=SaveVault(c.saves.resolve_vault_dir()),
            transport_factory=lambda _p, _c: UiNoopTransport(),
            sleep_fn=lambda _: None,
            moonlight_launcher=lambda host, _ml: (True, f"Moonlight -> {host}"),
            log_fn=log_fn,
        )

    controller = DashboardController(
        config_path=cfg_path,
        state_store=state,
        library_store=lib_store,
        provider_factory=lambda _c: provider,
        session_manager_factory=make_manager,
        enable_auto_checkpoint_loop=False,
        enable_auto_bootstrap=False,
    )

    def mock_handler(req: httpx.Request) -> httpx.Response:
        raw_path = req.url.raw_path.decode("ascii")
        status, ctype, body = dispatch_http_request(controller, req.method, raw_path, req.content)
        return httpx.Response(status, headers={"Content-Type": ctype}, content=body)

    try:
        with httpx.Client(transport=httpx.MockTransport(mock_handler), base_url="http://127.0.0.1:8765") as client:
            # 1. Serve HTML dashboard + static CSS & JS assets
            html_resp = client.get("/")
            assert html_resp.status_code == 200
            assert "Oyun Kütüphanesi" in html_resp.text

            css_resp = client.get("/static/styles.css")
            assert css_resp.status_code == 200
            assert "--ground: #000000" in css_resp.text

            js_resp = client.get("/static/app.js")
            assert js_resp.status_code == 200
            assert "PIPELINE_STEPS" in js_resp.text

            # 2. Game Library auto-discovers Ludusavi backed-up games & supports CRUD
            lib_resp = client.get("/api/library")
            assert lib_resp.status_code == 200
            titles = {g["title"] for g in lib_resp.json()["items"]}
            assert "Disco Elysium" in titles
            elden = next(g for g in lib_resp.json()["items"] if g["title"] == "Elden Ring")
            assert elden["has_verified_save"] is True

            add_resp = client.post(
                "/api/library",
                json={
                    "title": "Hades II",
                    "steam_app_id": 1145350,
                    "genre": "Roguelike",
                    "estimated_install_gb": 12,
                    "pinned": True,
                },
            )
            assert add_resp.status_code == 200
            assert add_resp.json()["game"]["game_id"] == "hades-ii"

            del_resp = client.post("/api/library/delete", json={"game_id": "hades-ii"})
            assert del_resp.status_code == 200
            assert del_resp.json()["deleted"] is True

            # 3. Config endpoint masks API secret!
            cfg_resp = client.get("/api/config")
            assert cfg_resp.status_code == 200
            cfg_json = cfg_resp.json()
            assert cfg_json["provider"]["api_key"] == ""
            assert cfg_json["_meta"]["has_api_key"] is True
            assert "9999" in cfg_json["_meta"]["api_key_preview"]
            assert "rpa_super_secret_9999" not in cfg_resp.text

            # 4. Updating non-secret config preserves existing API key when left blank
            upd_resp = client.post("/api/config", json={"provider": {"api_key": "", "max_hourly_price_usd": 0.65}})
            assert upd_resp.status_code == 200
            assert controller.load_cfg().provider.api_key == "rpa_super_secret_9999"
            assert controller.load_cfg().provider.max_hourly_price_usd == 0.65

            # 5. GPU list endpoint
            gpu_resp = client.get("/api/gpus")
            assert gpu_resp.status_code == 200
            assert gpu_resp.json()["items"][0]["display_name"] == "NVIDIA RTX 4000 Ada Generation"

            # 6. Rollback save via UI API
            rb_resp = client.post("/api/saves/rollback", json={"snapshot_id": "snap_1"})
            assert rb_resp.status_code == 200
            overview = client.get("/api/overview").json()
            assert overview["saves"]["latest_snapshot_id"] == "snap_1"

            # 7. One-click Play from Game Library provisions rig & streams
            play_resp = client.post(
                "/api/library/play",
                json={"game_id": "elden-ring", "width": 1920, "height": 1080, "fps": 60},
            )
            assert play_resp.status_code == 202
            assert play_resp.json()["mode"] == "provision_and_stream"

            for _ in range(30):
                ov = client.get("/api/overview").json()
                if not ov["job"]["running"]:
                    break
                time.sleep(0.05)

            ov = client.get("/api/overview").json()
            assert ov["job"]["last_error"] is None
            assert ov["job"]["stage"] == "streaming"
            assert ov["active_session"] is not None
            assert ov["active_session"]["active_game_title"] == "Elden Ring"
            assert ov["active_session"]["moonlight_endpoint"] == "203.0.113.77:31989"

            # 8. Stop session via UI API (skip_backup=True for fast mock shutdown)
            down_resp = client.post("/api/session/down", json={"skip_backup": True})
            assert down_resp.status_code == 202
            for _ in range(30):
                ov = client.get("/api/overview").json()
                if not ov["job"]["running"]:
                    break
                time.sleep(0.05)

            ov = client.get("/api/overview").json()
            assert ov["active_session"] is None
            assert ov["job"]["stage"] == "idle"
            assert len(ov["history"]["items"]) == 1
    finally:
        controller.stop()
