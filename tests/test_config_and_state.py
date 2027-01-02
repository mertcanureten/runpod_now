"""Tests for cross-platform configuration loading and local session state persistence."""

from __future__ import annotations

from pathlib import Path

from runpod_now.config import AppConfig, load_config, save_config
from runpod_now.models import CloudType, PodInfo, SessionRecord, StorageMode
from runpod_now.state import StateStore


def test_config_roundtrip_and_ephemeral_defaults(tmp_path: Path, monkeypatch) -> None:
    cfg = AppConfig()
    assert cfg.storage.mode == StorageMode.EPHEMERAL
    assert cfg.storage.network_volume_id is None
    assert cfg.provider.cloud_type == CloudType.COMMUNITY

    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)

    assert loaded.storage.ephemeral_volume_gb == 120
    assert loaded.saves.max_snapshots == 10
    assert loaded.safety.idle_timeout_minutes == 15

    monkeypatch.setenv("RUNPOD_API_KEY", "rpa_test_key_123")
    assert loaded.provider.resolved_api_key() == "rpa_test_key_123"


def test_state_store_lifecycle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    assert store.get_active() is None

    pod = PodInfo(
        pod_id="pod_abc",
        name="runpod-now-123",
        gpu_name="NVIDIA RTX 4000 Ada Generation",
        hourly_price_usd=0.38,
        public_ip="1.2.3.4",
        ssh_port=22022,
    )
    session = SessionRecord(session_id="sess_1", pod=pod, active=True)
    store.set_active(session)

    loaded = store.get_active()
    assert loaded is not None
    assert loaded.pod.pod_id == "pod_abc"

    session.active = False
    store.archive_active(session)
    assert store.get_active() is None
    doc = store.load()
    assert len(doc.history) == 1
    assert doc.history[0].session_id == "sess_1"


def test_library_warns_about_games_whose_anticheat_rejects_linux(tmp_path: Path) -> None:
    from runpod_now.library import GameLibraryStore

    store = GameLibraryStore(tmp_path / "library.json")
    store.upsert_game(title="Apex Legends", steam_app_id=1172470)
    store.upsert_game(title="Stardew Valley", steam_app_id=413150)
    warnings = {g["title"]: g["compat_warning"] for g in store.list_enriched([], ephemeral_volume_gb=120)}
    assert warnings["Apex Legends"]
    assert warnings["Stardew Valley"] is None
