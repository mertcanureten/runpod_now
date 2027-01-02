"""Local Web Control Center HTTP server & background auto-checkpoint service.

Uses Python's built-in `ThreadingHTTPServer` so it runs identically on macOS and Windows
with zero extra binary/server dependencies, bound strictly to `127.0.0.1` by default.
"""

from __future__ import annotations

import json
import platform
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from runpod_now.bootstrap import (
    ensure_config_initialized,
    ensure_moonlight_installed,
    ensure_ssh_keypair,
)
from runpod_now.config import (
    AppConfig,
    bundled_resource_dir,
    default_config_dir,
    find_config_file,
    load_config,
    save_config,
)
from runpod_now.library import GameLibraryStore
from runpod_now.moonlight import auto_pair_moonlight, find_moonlight_executable, launch_moonlight
from runpod_now.providers.base import CloudGpuProvider
from runpod_now.providers.runpod import RunPodProvider
from runpod_now.session import SessionManager, default_transport_factory
from runpod_now.state import StateStore
from runpod_now.steam import (
    build_steam_openid_url,
    fetch_steam_owned_games,
    fetch_steam_storage_gb,
    verify_steam_openid_callback,
)
from runpod_now.sync.transport import RemoteTransport
from runpod_now.sync.vault import SaveVault
from runpod_now.tunnel import ensure_tunnel_for_pod, get_active_tunnel, stop_active_tunnel

def _resolve_static_dir() -> Path:
    b_dir = bundled_resource_dir()
    if b_dir is not None:
        for candidate in (
            b_dir / "runpod_now" / "ui" / "static",
            b_dir / "ui" / "static",
        ):
            if (candidate / "index.html").is_file():
                return candidate
    return Path(__file__).parent / "static"


STATIC_DIR = _resolve_static_dir()
STATIC_INDEX_HTML = STATIC_DIR / "index.html"

STATIC_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


def _mask_secret(value: str) -> str:
    val = value.strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "••••"
    return f"{val[:4]}••••{val[-4:]}"


def _infer_stage_from_log(message: str, current_stage: str) -> str:
    low = message.lower()
    if "deploying ephemeral pod" in low:
        return "pod_deploy"
    if "ağ ve ssh portlarının" in low or "waiting for pod" in low:
        return "network_wait"
    if "ssh bağlantısı kuruluyor" in low or "connecting via ssh" in low:
        return "ssh_connect"
    if "yerel save yükleniyor" in low or "temiz kayıt profiliyle" in low:
        return "save_hydrate"
    if "oturum hazır" in low:
        return "streaming"
    if "uzaktan save yedeği" in low or "save paketi yerel" in low:
        return "save_backup"
    if "sonlandırılıyor" in low:
        return "terminating"
    return current_stage


class DashboardController:
    """Thread-safe state, library, telemetry & background job coordinator for the Web UI."""

    def __init__(
        self,
        config_path: Path | None = None,
        *,
        state_store: StateStore | None = None,
        library_store: GameLibraryStore | None = None,
        provider_factory: Callable[[AppConfig], CloudGpuProvider] | None = None,
        session_manager_factory: Callable[[AppConfig, Callable[[str], None]], SessionManager] | None = None,
        moonlight_launcher: Callable[..., tuple[bool, str]] = launch_moonlight,
        moonlight_pairer: Callable[..., tuple[bool, str]] = auto_pair_moonlight,
        enable_auto_checkpoint_loop: bool = True,
        enable_auto_bootstrap: bool = True,
    ) -> None:
        self.config_path = config_path
        self.state_store = state_store or StateStore()
        self.library_store = library_store or GameLibraryStore()
        self.provider_factory = provider_factory
        self.session_manager_factory = session_manager_factory
        self.moonlight_launcher = moonlight_launcher
        self.moonlight_pairer = moonlight_pairer

        self._lock = threading.RLock()
        self._logs: deque[str] = deque(maxlen=200)
        self._job_running: bool = False
        self._job_name: str | None = None
        self._pipeline_stage: str = "idle"
        self._active_game_id: str | None = None
        self._active_game_title: str | None = None
        self._active_moonlight_app: str | None = None
        self._active_stream_overrides: dict[str, int] = {}
        self._last_error: str | None = None
        self._last_completed_at: str | None = None
        self._last_auto_checkpoint_at: str | None = None
        self._balance_usd: float | None = None
        self._current_spend_per_hr: float | None = None
        self._balance_updated_at: str | None = None
        self._balance_fetched_monotonic: float = 0.0
        self._balance_fetching: bool = False
        self._bootstrap_running: bool = False
        self._bootstrap_percent: int = 100
        self._bootstrap_message: str = "Hazır"
        self._bootstrap_error: str | None = None
        self._size_enrich_running: bool = False
        self._stop_event = threading.Event()
        self._checkpoint_thread: threading.Thread | None = None
        self._game_status: dict[str, Any] | None = None
        self._game_status_thread: threading.Thread | None = None

        if enable_auto_bootstrap:
            self._run_instant_local_bootstrap()
            self.start_moonlight_bootstrap_if_needed()
            self.refresh_account_balance(force=True)
            self.start_steam_size_enrichment()

        if enable_auto_checkpoint_loop:
            self._checkpoint_thread = threading.Thread(
                target=self._auto_checkpoint_worker,
                name="runpod-now-auto-checkpoint",
                daemon=True,
            )
            self._checkpoint_thread.start()
            self._game_status_thread = threading.Thread(
                target=self._game_status_worker,
                name="runpod-now-game-status",
                daemon=True,
            )
            self._game_status_thread.start()

    def _run_instant_local_bootstrap(self) -> None:
        """Ensure config.yaml and embedded SSH keys exist immediately (<5ms, offline)."""
        try:
            cfg_file, cfg = ensure_config_initialized(self.config_path)
            if self.config_path is None:
                self.config_path = cfg_file
            _, _, created = ensure_ssh_keypair(cfg)
            if created:
                self.append_log("Gömülü SSH anahtarı otomatik oluşturuldu.")
        except Exception as exc:
            self.append_log(f"Yerel ön hazırlık uyarısı: {exc}")

    def start_moonlight_bootstrap_if_needed(self, *, force: bool = False) -> bool:
        """Auto-download & embed Moonlight inside app vendor dir if not already present."""
        cfg = self.load_cfg()
        if not force and find_moonlight_executable(cfg.moonlight.executable_path) is not None:
            with self._lock:
                self._bootstrap_running = False
                self._bootstrap_percent = 100
                self._bootstrap_message = "Tüm yerleşik bileşenler hazır"
                self._bootstrap_error = None
            return False

        with self._lock:
            if self._bootstrap_running:
                return False
            self._bootstrap_running = True
            self._bootstrap_percent = 5
            self._bootstrap_message = "Moonlight yayın motoru uygulama içine kuruluyor..."
            self._bootstrap_error = None

        def worker() -> None:
            def on_prog(msg: str, pct: int) -> None:
                with self._lock:
                    self._bootstrap_message = msg
                    self._bootstrap_percent = pct

            try:
                self._run_instant_local_bootstrap()
                exe = ensure_moonlight_installed(
                    configured_path=cfg.moonlight.executable_path,
                    progress_cb=on_prog,
                    force_download_to_vendor=force,
                )
                self.append_log(f"Moonlight uygulama içine kuruldu: {exe}")
                with self._lock:
                    self._bootstrap_percent = 100
                    self._bootstrap_message = "Moonlight uygulama içine kuruldu ve hazır"
            except Exception as exc:
                self.append_log(f"Moonlight otomatik kurulum hatası: {exc}")
                with self._lock:
                    self._bootstrap_error = str(exc)
                    self._bootstrap_message = f"Kurulum hatası: {exc}"
            finally:
                with self._lock:
                    self._bootstrap_running = False

        threading.Thread(target=worker, name="runpod-now-moonlight-bootstrap", daemon=True).start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self.moonlight_launcher is launch_moonlight:
            stop_active_tunnel()

    def load_cfg(self) -> AppConfig:
        return load_config(self.config_path)

    def resolved_config_target(self) -> Path:
        return self.config_path or find_config_file() or (default_config_dir() / "config.yaml")

    def append_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(f"[{stamp}] {message}")
            self._pipeline_stage = _infer_stage_from_log(message, self._pipeline_stage)

    def _make_provider(self, cfg: AppConfig) -> CloudGpuProvider:
        if self.provider_factory is not None:
            return self.provider_factory(cfg)
        return RunPodProvider(cfg.provider.resolved_api_key())

    def _make_manager(self, cfg: AppConfig) -> SessionManager:
        if self.session_manager_factory is not None:
            return self.session_manager_factory(cfg, self.append_log)
        provider = self.provider_factory(cfg) if self.provider_factory else None
        vault = SaveVault(cfg.saves.resolve_vault_dir(), max_snapshots=cfg.saves.max_snapshots)
        return SessionManager(
            cfg,
            provider=provider,
            state_store=self.state_store,
            vault=vault,
            log_fn=self.append_log,
        )

    def _game_status_worker(self) -> None:
        """Mirror the pod's Steam/game state (login, download progress, launch) into the UI."""
        transport: RemoteTransport | None = None
        pod_id: str | None = None
        last_stage = ""
        while not self._stop_event.wait(2.5):
            active = self.state_store.get_active()
            ready = active is not None and active.active and active.pod.public_ip and active.pod.ssh_port
            if transport is not None and (not ready or active is None or active.pod.pod_id != pod_id):
                transport.close()
                transport = None
            if not ready or active is None:
                pod_id, last_stage = None, ""
                with self._lock:
                    self._game_status = None
                continue
            try:
                if transport is None:
                    transport = default_transport_factory(active.pod, self.load_cfg())
                    pod_id = active.pod.pod_id
                status = SessionManager.read_game_status(transport)
            except Exception:  # pod is booting, or the network is briefly down
                status = None
                if transport is not None:
                    transport.close()
                    transport = None
            with self._lock:
                self._game_status = status
            stage = str((status or {}).get("stage") or "")
            if stage and stage != last_stage:
                last_stage = stage
                message = str((status or {}).get("message") or stage)
                title = str((status or {}).get("title") or "")
                self.append_log(f"Steam: {message}" + (f" — {title}" if title else ""))
        if transport is not None:
            transport.close()

    def _auto_checkpoint_worker(self) -> None:
        """Periodically backs up live game saves during active sessions."""
        last_tick = time.monotonic()
        while not self._stop_event.wait(15.0):
            try:
                cfg = self.load_cfg()
                interval_min = cfg.safety.checkpoint_interval_minutes
                if interval_min <= 0:
                    continue
                if (time.monotonic() - last_tick) < interval_min * 60:
                    continue
                with self._lock:
                    if self._job_running:
                        continue
                active = self.state_store.get_active()
                if active is None or not active.active:
                    last_tick = time.monotonic()
                    continue

                last_tick = time.monotonic()
                self.start_sync_job(note="auto-checkpoint")
            except Exception:
                continue

    def _run_background_job(self, name: str, initial_stage: str, fn: Callable[[], None]) -> bool:
        with self._lock:
            if self._job_running:
                return False
            self._job_running = True
            self._job_name = name
            self._pipeline_stage = initial_stage
            self._last_error = None

        def runner() -> None:
            self.append_log(f"İşlem başlatıldı: {name}")
            try:
                fn()
                with self._lock:
                    self._last_completed_at = datetime.now(timezone.utc).isoformat()
                    if name == "auto-checkpoint":
                        self._last_auto_checkpoint_at = self._last_completed_at
                self.append_log(f"İşlem tamamlandı: {name}")
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                    self._pipeline_stage = "error"
                self.append_log(f"HATA ({name}): {exc}")
            finally:
                active_now = self.state_store.get_active()
                with self._lock:
                    self._job_running = False
                    self._job_name = None
                    if self._last_error is None:
                        self._pipeline_stage = "streaming" if (active_now and active_now.active) else "idle"

        threading.Thread(target=runner, name=f"job-{name}", daemon=True).start()
        return True

    def get_library(self) -> list[dict[str, Any]]:
        cfg = self.load_cfg()
        vault = SaveVault(cfg.saves.resolve_vault_dir(), max_snapshots=cfg.saves.max_snapshots)
        snapshots = vault.list_snapshots()
        return self.library_store.list_enriched(snapshots, cfg.storage.ephemeral_volume_gb)

    def upsert_library_game(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_appid = payload.get("steam_app_id")
        steam_app_id = int(raw_appid) if str(raw_appid or "").strip().isdigit() else None
        raw_gb = payload.get("estimated_install_gb")
        est_gb = int(raw_gb) if raw_gb not in (None, "", 0) else None
        game = self.library_store.upsert_game(
            game_id=payload.get("game_id"),
            title=str(payload.get("title") or ""),
            steam_app_id=steam_app_id,
            moonlight_app=str(payload.get("moonlight_app") or "Steam"),
            genre=str(payload.get("genre") or "Steam Proton"),
            estimated_install_gb=est_gb,
            pinned=bool(payload.get("pinned", False)),
            notes=str(payload.get("notes") or ""),
        )
        self.append_log(f"Kütüphane güncellendi: {game.title}")
        return game.model_dump(mode="json")

    def delete_library_game(self, game_id: str) -> bool:
        removed = self.library_store.delete_game(game_id)
        if removed:
            self.append_log(f"Kütüphaneden kaldırıldı: {game_id}")
        return removed

    def play_library_game(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One-click GeForce NOW launch: either stream immediately on active rig or spin up a new rig."""
        game_id = str(payload.get("game_id") or "").strip()
        played = self.library_store.mark_played(game_id) if game_id else None
        app_target = (played.moonlight_app if played else None) or str(payload.get("moonlight_app") or "Steam")
        game_title = (played.title if played else None) or str(payload.get("title") or app_target)
        raw_appid = played.steam_app_id if played else payload.get("steam_app_id")
        target_steam_app_id = int(raw_appid) if raw_appid not in (None, "", 0) else None

        with self._lock:
            self._active_game_id = game_id or None
            self._active_game_title = game_title
            self._active_moonlight_app = app_target
            overrides: dict[str, int] = {}
            for key in ("width", "height", "fps"):
                val = payload.get(key)
                if val is not None and str(val).strip() != "":
                    overrides[key] = int(val)
            self._active_stream_overrides = overrides

        active = self.state_store.get_active()
        if active is not None and active.active and active.pod.moonlight_endpoint():
            if target_steam_app_id:
                try:
                    cfg = self.load_cfg()
                    self._make_manager(cfg).launch_remote_steam_game(target_steam_app_id, game_title)
                except Exception as exc:
                    self.append_log(f"Steam oyunu otomatik tetiklenemedi: {exc}")
            ok, msg = self.trigger_moonlight(
                pair_only=False,
                app_name=app_target,
                width=overrides.get("width"),
                height=overrides.get("height"),
                fps=overrides.get("fps"),
            )
            return {"mode": "direct_stream", "launched": ok, "message": msg, "game_title": game_title}

        started = self.start_up_job(
            gpu=payload.get("gpu"),
            datacenter=payload.get("datacenter"),
            width=payload.get("width"),
            height=payload.get("height"),
            fps=payload.get("fps"),
            auto_launch_moonlight=payload.get("auto_launch_moonlight", True),
            default_app=app_target,
            game_title=game_title,
            target_steam_app_id=target_steam_app_id,
            target_title=game_title,
        )
        if not started:
            raise RuntimeError("Başka bir oturum işlemi devam ediyor.")
        return {"mode": "provision_and_stream", "started": True, "game_title": game_title}

    def sync_steam_library(
        self,
        *,
        identifier: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.load_cfg()
        target_id = (identifier or "").strip() or cfg.steam.steam_id or cfg.steam.profile_url
        if not target_id:
            raise ValueError("Steam profil adresi, kullanıcı adı veya SteamID64 girin.")
        effective_key = (api_key or "").strip() or cfg.steam.resolved_api_key()
        result = fetch_steam_owned_games(target_id, api_key=effective_key)
        imported = self.library_store.sync_steam_games(
            [g.model_dump(mode="json") for g in result.games],
            replace_demo_games=True,
        )
        cfg.steam.steam_id = result.steam_id
        cfg.steam.persona_name = result.persona_name
        cfg.steam.profile_url = result.profile_url
        if (api_key or "").strip():
            cfg.steam.api_key = api_key.strip()  # type: ignore[union-attr]
        cfg.steam.last_synced_at = datetime.now(timezone.utc).isoformat()
        target = save_config(cfg, self.resolved_config_target())
        self.config_path = target
        self.append_log(
            f"Steam kütüphanesi senkronize edildi: {result.persona_name} ({imported} oyun)"
        )
        self.start_steam_size_enrichment()
        total_items = len(self.library_store.load().games)
        return {
            "ok": True,
            "steam_id": result.steam_id,
            "persona_name": result.persona_name,
            "profile_url": result.profile_url,
            "imported_count": imported,
            "total_library": total_items,
            "source": result.source,
        }

    def start_steam_size_enrichment(self) -> bool:
        """Fetch real Steam Store storage sizes in the background and cache them in library.json."""
        pending = self.library_store.pending_steam_size_app_ids()
        if not pending:
            return False
        with self._lock:
            if self._size_enrich_running:
                return False
            self._size_enrich_running = True

        def worker() -> None:
            import httpx

            client = httpx.Client(
                timeout=12.0,
                headers={"User-Agent": "runpod-now/1.0 (+https://github.com/mertcanureten/runpod_now)"},
            )
            batch: dict[int, int | None] = {}
            try:
                for app_id in pending:
                    if self._stop_event.is_set():
                        break
                    gb = fetch_steam_storage_gb(app_id, http_client=client)
                    batch[app_id] = gb
                    if len(batch) >= 5:
                        self.library_store.update_steam_sizes(batch)
                        batch.clear()
                    time.sleep(0.25)
                if batch:
                    self.library_store.update_steam_sizes(batch)
            finally:
                client.close()
                with self._lock:
                    self._size_enrich_running = False

        threading.Thread(target=worker, name="runpod-now-steam-sizes", daemon=True).start()
        return True

    def disconnect_steam(self) -> dict[str, Any]:
        cfg = self.load_cfg()
        cfg.steam.steam_id = ""
        cfg.steam.persona_name = ""
        cfg.steam.profile_url = ""
        cfg.steam.api_key = ""
        cfg.steam.last_synced_at = None
        target = save_config(cfg, self.resolved_config_target())
        self.config_path = target
        self.append_log("Steam hesabı bağlantısı kesildi.")
        return {"ok": True}

    def complete_steam_openid(self, params: dict[str, str]) -> tuple[bool, str]:
        steam_id = verify_steam_openid_callback(params)
        cfg = self.load_cfg()
        cfg.steam.steam_id = steam_id
        cfg.steam.profile_url = f"https://steamcommunity.com/profiles/{steam_id}"
        target = save_config(cfg, self.resolved_config_target())
        self.config_path = target
        try:
            res = self.sync_steam_library(identifier=steam_id)
            return True, (
                f"Steam hesabınız bağlandı ({res['persona_name']}) ve "
                f"{res['imported_count']} oyun kütüphanenize eklendi."
            )
        except Exception as exc:
            self.append_log(f"Steam OpenID bağlandı ({steam_id}), oyun listesi alınamadı: {exc}")
            return False, (
                f"Steam hesabınız doğrulandı (ID: {steam_id}), ancak oyun listeniz alınamadı: {exc}"
            )

    def refresh_account_balance(self, *, force: bool = False, sync: bool = False) -> dict[str, Any]:
        """Fetch live RunPod account balance & spend rate (cached for 30s unless forced)."""
        cfg = self.load_cfg()
        if not cfg.provider.resolved_api_key():
            with self._lock:
                self._balance_usd = None
                self._current_spend_per_hr = None
                self._balance_updated_at = None
                return {
                    "balance_usd": None,
                    "current_spend_per_hr": None,
                    "updated_at": None,
                }

        now_mono = time.monotonic()
        with self._lock:
            if not force and self._balance_fetched_monotonic > 0 and (now_mono - self._balance_fetched_monotonic) < 30.0:
                return {
                    "balance_usd": self._balance_usd,
                    "current_spend_per_hr": self._current_spend_per_hr,
                    "updated_at": self._balance_updated_at,
                }
            if self._balance_fetching and not sync:
                return {
                    "balance_usd": self._balance_usd,
                    "current_spend_per_hr": self._current_spend_per_hr,
                    "updated_at": self._balance_updated_at,
                }
            self._balance_fetching = True

        def fetch() -> dict[str, Any]:
            provider = None
            try:
                provider = self._make_provider(cfg)
                bal_fn = getattr(provider, "get_account_balance", None)
                if callable(bal_fn):
                    info = bal_fn()
                else:
                    ver_fn = getattr(provider, "verify_credentials", None)
                    info = ver_fn(cfg.provider.cloud_type) if callable(ver_fn) else {}
                raw_bal = info.get("balance_usd")
                raw_spend = info.get("current_spend_per_hr")
                updated_at = datetime.now(timezone.utc).isoformat()
                with self._lock:
                    self._balance_usd = float(raw_bal) if raw_bal is not None else None
                    self._current_spend_per_hr = float(raw_spend) if raw_spend is not None else 0.0
                    self._balance_updated_at = updated_at
                    self._balance_fetched_monotonic = time.monotonic()
            except Exception:
                pass
            finally:
                if provider is not None:
                    close_fn = getattr(provider, "close", None)
                    if callable(close_fn):
                        close_fn()
                with self._lock:
                    self._balance_fetching = False
            with self._lock:
                return {
                    "balance_usd": self._balance_usd,
                    "current_spend_per_hr": self._current_spend_per_hr,
                    "updated_at": self._balance_updated_at,
                }

        if sync:
            return fetch()
        threading.Thread(target=fetch, name="runpod-now-balance-fetch", daemon=True).start()
        with self._lock:
            return {
                "balance_usd": self._balance_usd,
                "current_spend_per_hr": self._current_spend_per_hr,
                "updated_at": self._balance_updated_at,
            }

    def get_overview(self, *, reconcile_remote: bool = False) -> dict[str, Any]:
        cfg = self.load_cfg()
        vault = SaveVault(cfg.saves.resolve_vault_dir(), max_snapshots=cfg.saves.max_snapshots)

        if reconcile_remote and not self._job_running:
            try:
                self._make_manager(cfg).reconcile_active_session()
            except Exception:
                pass
            self.refresh_account_balance(force=True)
        elif cfg.provider.resolved_api_key():
            self.refresh_account_balance(force=False)

        doc = self.state_store.load()
        active = doc.active_session
        now = datetime.now(timezone.utc)

        active_payload: dict[str, Any] | None = None
        if active is not None and active.active:
            active_tunnel = get_active_tunnel(active.pod.pod_id)
            active_payload = {
                "session_id": active.session_id,
                "pod_id": active.pod.pod_id,
                "pod_name": active.pod.name,
                "status": active.pod.status,
                "gpu_name": active.pod.gpu_name,
                "hourly_price_usd": active.pod.hourly_price_usd,
                "datacenter_id": active.pod.datacenter_id or "auto",
                "public_ip": active.pod.public_ip,
                "ssh_port": active.pod.ssh_port,
                "tailscale_ip": active.pod.tailscale_ip,
                "moonlight_endpoint": (
                    active_tunnel.moonlight_host
                    if active_tunnel is not None
                    else active.pod.moonlight_endpoint()
                ),
                "sunshine_web_url": (
                    active_tunnel.sunshine_web_url
                    if active_tunnel is not None
                    else active.pod.sunshine_web_url()
                ),
                "tunnel_active": active_tunnel is not None,
                "latency_ms": (
                    round(active_tunnel.rtt_ms, 1)
                    if active_tunnel is not None and active_tunnel.rtt_ms is not None
                    else None
                ),
                "relay_direct": active_tunnel.is_direct if active_tunnel is not None else None,
                "game": self._game_status,
                "sunshine_user": str(active.metadata.get("sunshine_user") or "gamer"),
                "sunshine_password": str(active.metadata.get("sunshine_password") or ""),
                "moonlight_paired": bool(active.metadata.get("moonlight_paired", False)),
                "started_at": active.started_at.isoformat(),
                "duration_minutes": round(active.current_duration_minutes(now), 2),
                "estimated_cost_usd": active.current_estimated_cost(now),
                "last_snapshot_id": active.last_snapshot_id,
                "active_game_id": self._active_game_id,
                "active_game_title": self._active_game_title or cfg.moonlight.default_app,
            }

        snapshots = vault.list_snapshots()
        latest = vault.get_latest()
        latest_id = latest[0].snapshot_id if latest else None

        api_key = cfg.provider.resolved_api_key()
        ssh_priv = cfg.ssh.resolve_private_key()
        ssh_pub = cfg.ssh.resolve_public_key()
        ml_exe = find_moonlight_executable(cfg.moonlight.executable_path)
        image_ready = not cfg.provider.is_placeholder_image()

        total_spend = sum(s.estimated_cost_usd for s in doc.history)
        total_minutes = sum(s.current_duration_minutes() for s in doc.history)

        with self._lock:
            account_info = {
                "balance_usd": self._balance_usd,
                "current_spend_per_hr": self._current_spend_per_hr,
                "updated_at": self._balance_updated_at,
            }
            stage = self._pipeline_stage
            if not self._job_running and self._last_error is None:
                stage = "streaming" if active_payload else "idle"
            job_info = {
                "running": self._job_running,
                "name": self._job_name,
                "stage": stage,
                "active_game_title": self._active_game_title,
                "last_error": self._last_error,
                "last_completed_at": self._last_completed_at,
                "logs": list(self._logs),
            }
            last_auto = self._last_auto_checkpoint_at

        library_items = self.library_store.list_enriched(snapshots, cfg.storage.ephemeral_volume_gb)

        return {
            "environment": {
                "os": platform.system(),
                "config_path": str(self.resolved_config_target()),
                "vault_dir": str(vault.root_dir),
                "has_api_key": bool(api_key),
                "api_key_preview": _mask_secret(api_key),
                "has_tailscale_key": bool(cfg.provider.resolved_tailscale_key()),
                "has_ssh_key": bool(ssh_priv and ssh_pub),
                "ssh_key_path": str(ssh_priv) if ssh_priv else None,
                "has_moonlight": ml_exe is not None,
                "moonlight_path": str(ml_exe) if ml_exe else None,
                "docker_image": cfg.provider.docker_image,
                "docker_image_ready": image_ready,
            },
            "preferences": {
                "gpu_preferences": cfg.provider.gpu_preferences,
                "allowed_datacenters": cfg.provider.allowed_datacenters,
                "max_hourly_price_usd": cfg.provider.max_hourly_price_usd,
                "min_vram_gb": cfg.provider.min_vram_gb,
                "cloud_type": cfg.provider.cloud_type.value,
                "width": cfg.moonlight.width,
                "height": cfg.moonlight.height,
                "fps": cfg.moonlight.fps,
                "bitrate_kbps": cfg.moonlight.bitrate_kbps,
                "display_mode": cfg.moonlight.display_mode,
                "video_codec": cfg.moonlight.video_codec,
                "ephemeral_volume_gb": cfg.storage.ephemeral_volume_gb,
                "idle_timeout_minutes": cfg.safety.idle_timeout_minutes,
                "max_session_minutes": cfg.safety.max_session_minutes,
                "checkpoint_interval_minutes": cfg.safety.checkpoint_interval_minutes,
            },
            "steam": {
                "connected": bool(cfg.steam.steam_id),
                "steam_id": cfg.steam.steam_id,
                "persona_name": cfg.steam.persona_name,
                "profile_url": cfg.steam.profile_url,
                "has_api_key": bool(cfg.steam.resolved_api_key()),
                "last_synced_at": cfg.steam.last_synced_at,
                "game_count": sum(1 for item in library_items if item.get("source") == "steam"),
            },
            "active_session": active_payload,
            "library": {
                "items": library_items,
            },
            "saves": {
                "latest_snapshot_id": latest_id,
                "items": [s.model_dump(mode="json") for s in snapshots],
            },
            "history": {
                "total_estimated_spend_usd": round(total_spend, 4),
                "total_playtime_minutes": round(total_minutes, 1),
                "session_count": len(doc.history),
                "items": [
                    {
                        "session_id": h.session_id,
                        "pod_id": h.pod.pod_id,
                        "gpu_name": h.pod.gpu_name,
                        "datacenter_id": h.pod.datacenter_id,
                        "started_at": h.started_at.isoformat(),
                        "ended_at": h.ended_at.isoformat() if h.ended_at else None,
                        "duration_minutes": round(h.current_duration_minutes(), 1),
                        "estimated_cost_usd": h.estimated_cost_usd,
                        "end_reason": h.metadata.get("end_reason", ""),
                    }
                    for h in doc.history[:20]
                ],
            },
            "auto_checkpoint": {
                "interval_minutes": cfg.safety.checkpoint_interval_minutes,
                "last_run_at": last_auto,
            },
            "account": account_info,
            "bootstrap": {
                "running": self._bootstrap_running,
                "percent": self._bootstrap_percent,
                "message": self._bootstrap_message,
                "error": self._bootstrap_error,
            },
            "job": job_info,
        }

    def list_gpus(self) -> list[dict[str, Any]]:
        cfg = self.load_cfg()
        provider = self._make_provider(cfg)
        try:
            offers = provider.list_gpu_offers(cfg.provider.cloud_type)
        finally:
            close_fn = getattr(provider, "close", None)
            if callable(close_fn):
                close_fn()

        pref_set = {p.lower() for p in cfg.provider.gpu_preferences}
        items: list[dict[str, Any]] = []
        for o in sorted(offers, key=lambda x: x.price_for(cfg.provider.cloud_type) or 999.0):
            price = o.price_for(cfg.provider.cloud_type)
            within_budget = (
                o.available
                and price is not None
                and 0 < price <= cfg.provider.max_hourly_price_usd
                and o.vram_gb >= cfg.provider.min_vram_gb
            )
            items.append(
                {
                    "gpu_id": o.gpu_id,
                    "display_name": o.display_name,
                    "vram_gb": o.vram_gb,
                    "price_usd": price,
                    "community_price_usd": o.community_price_usd,
                    "secure_price_usd": o.secure_price_usd,
                    "available": o.available,
                    "stock_status": o.stock_status,
                    "within_budget": within_budget,
                    "preferred": o.display_name.lower() in pref_set or o.gpu_id.lower() in pref_set,
                }
            )
        return items

    def get_sanitized_config(self) -> dict[str, Any]:
        cfg = self.load_cfg()
        raw = cfg.model_dump(mode="json")
        has_api = bool(cfg.provider.resolved_api_key())
        has_ts = bool(cfg.provider.resolved_tailscale_key())
        has_steam_key = bool(cfg.steam.resolved_api_key())
        raw["provider"]["api_key"] = ""
        raw["provider"]["tailscale_auth_key"] = ""
        raw["steam"]["api_key"] = ""
        raw["_meta"] = {
            "has_api_key": has_api,
            "api_key_preview": _mask_secret(cfg.provider.resolved_api_key()),
            "has_tailscale_key": has_ts,
            "has_steam_api_key": has_steam_key,
            "config_path": str(self.resolved_config_target()),
        }
        return raw

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.load_cfg()
        merged = current.model_dump(mode="json")

        for section in ("provider", "storage", "ssh", "saves", "safety", "moonlight", "steam"):
            if isinstance(payload.get(section), dict):
                for k, v in payload[section].items():
                    if section == "provider" and k in ("api_key", "tailscale_auth_key") and v == "":
                        continue
                    if section == "steam" and k == "api_key" and v == "":
                        continue
                    merged[section][k] = v

        validated = AppConfig.model_validate(merged)
        target = save_config(validated, self.resolved_config_target())
        self.config_path = target
        with self._lock:
            self._last_error = None
            if not self._job_running and self._pipeline_stage == "error":
                self._pipeline_stage = "idle"
        self.refresh_account_balance(force=True)
        self.append_log(f"Ayarlar kaydedildi: {target}")
        return self.get_sanitized_config()

    def start_up_job(
        self,
        *,
        gpu: str | None = None,
        datacenter: str | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: int | None = None,
        auto_launch_moonlight: bool | None = None,
        default_app: str | None = None,
        game_title: str | None = None,
        target_steam_app_id: int | None = None,
        target_title: str = "",
    ) -> bool:
        if game_title:
            with self._lock:
                self._active_game_title = game_title
        with self._lock:
            if default_app:
                self._active_moonlight_app = default_app
            overrides: dict[str, int] = {}
            if width:
                overrides["width"] = int(width)
            if height:
                overrides["height"] = int(height)
            if fps:
                overrides["fps"] = int(fps)
            if overrides:
                self._active_stream_overrides = overrides

        def task() -> None:
            cfg = self.load_cfg()
            if width:
                cfg.moonlight.width = int(width)
            if height:
                cfg.moonlight.height = int(height)
            if fps:
                cfg.moonlight.fps = int(fps)
            if default_app:
                cfg.moonlight.default_app = default_app
            manager = self._make_manager(cfg)
            res = manager.up(
                gpu_override=gpu or None,
                datacenter=datacenter or None,
                auto_launch_moonlight=auto_launch_moonlight,
                target_steam_app_id=target_steam_app_id,
                target_title=target_title,
            )
            self.append_log(
                f"Oturum hazır! Pod={res.session.pod.pod_id}, Host={res.moonlight_host}, "
                f"Save={res.hydrated_snapshot_id or 'yeni'}"
            )
            self.refresh_account_balance(force=True)

        return self._run_background_job("session-up", "gpu_select", task)

    def start_sync_job(self, note: str = "ui-checkpoint") -> bool:
        job_label = "auto-checkpoint" if note == "auto-checkpoint" else "session-sync"

        def task() -> None:
            cfg = self.load_cfg()
            manager = self._make_manager(cfg)
            manifest = manager.sync_checkpoint(note=note)
            self.append_log(
                f"Checkpoint alındı: {manifest.snapshot_id} ({manifest.file_count} dosya, SHA-256 OK)"
            )

        return self._run_background_job(job_label, "save_backup", task)

    def start_down_job(self, *, skip_backup: bool = False, force_terminate: bool = False) -> bool:
        def task() -> None:
            cfg = self.load_cfg()
            manager = self._make_manager(cfg)
            res = manager.down(skip_backup=skip_backup, force_terminate=force_terminate)
            with self._lock:
                self._active_game_id = None
                self._active_game_title = None
                self._active_moonlight_app = None
                self._active_stream_overrides = {}
            self.append_log(
                f"Oturum kapatıldı (Süre={res.duration_minutes:.1f} dk, Maliyet=${res.estimated_cost_usd:.4f})"
            )
            self.refresh_account_balance(force=True)

        return self._run_background_job("session-down", "save_backup", task)

    def trigger_moonlight(
        self,
        *,
        pair_only: bool = False,
        app_name: str | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: int | None = None,
        pin: str | None = None,
    ) -> tuple[bool, str]:
        cfg = self.load_cfg()
        active = self.state_store.get_active()
        if active is None or not active.active:
            return False, "Aktif oturum bulunamadı."
        endpoint = active.pod.moonlight_endpoint()
        sun_web = active.pod.sunshine_web_url()
        if (
            not active.pod.tailscale_ip
            and self.moonlight_launcher is launch_moonlight
            and active.pod.public_ip
            and active.pod.ssh_port
        ):
            try:
                tunnel = ensure_tunnel_for_pod(active.pod, cfg, log_fn=self.append_log)
                if tunnel is not None:
                    endpoint = tunnel.moonlight_host
                    sun_web = tunnel.sunshine_web_url
            except Exception as tun_exc:
                # RunPod forwards no UDP: launching Moonlight without the tunnel can only time out.
                msg = f"Akış tüneli kurulamadı: {tun_exc}"
                self.append_log(msg)
                return False, msg
        if not endpoint:
            return False, "Pod henüz bağlantı adresine sahip değil."
        with self._lock:
            saved_app = self._active_moonlight_app
            saved_overrides = dict(self._active_stream_overrides)
        ml_cfg = cfg.moonlight.model_copy(
            update={
                "width": int(width or saved_overrides.get("width") or cfg.moonlight.width),
                "height": int(height or saved_overrides.get("height") or cfg.moonlight.height),
                "fps": int(fps or saved_overrides.get("fps") or cfg.moonlight.fps),
            }
        )
        sun_user = str(active.metadata.get("sunshine_user") or "gamer")
        sun_pass = str(active.metadata.get("sunshine_password") or "")
        already_paired = bool(active.metadata.get("moonlight_paired", False))

        if pair_only:
            if sun_pass and sun_web and not pin:
                self.append_log("Moonlight <-> Sunshine otomatik PIN eşleştirmesi başlatılıyor...")
                ok, msg = self.moonlight_pairer(
                    endpoint,
                    ml_cfg,
                    sunshine_web_url=sun_web,
                    sunshine_user=sun_user,
                    sunshine_password=sun_pass,
                    log_fn=self.append_log,
                )
                active.metadata["moonlight_paired"] = bool(ok)
                self.state_store.set_active(active)
                self.append_log(msg)
                return ok, msg
            ok, msg = self.moonlight_launcher(
                endpoint,
                ml_cfg,
                app_name=app_name or saved_app,
                pair_only=True,
                pin=pin,
            )
            self.append_log(msg)
            return ok, msg

        if not already_paired and sun_pass and sun_web:
            self.append_log("Moonlight <-> Sunshine otomatik PIN eşleştirmesi yapılıyor...")
            pair_ok, pair_msg = self.moonlight_pairer(
                endpoint,
                ml_cfg,
                sunshine_web_url=sun_web,
                sunshine_user=sun_user,
                sunshine_password=sun_pass,
                log_fn=self.append_log,
            )
            active.metadata["moonlight_paired"] = bool(pair_ok)
            self.state_store.set_active(active)
            self.append_log(pair_msg)
            if not pair_ok:
                return False, pair_msg

        ok, msg = self.moonlight_launcher(
            endpoint,
            ml_cfg,
            app_name=app_name or saved_app,
            pair_only=False,
            pin=pin,
        )
        self.append_log(msg)
        return ok, msg

    def verify_provider(self, api_key_override: str | None = None) -> dict[str, Any]:
        cfg = self.load_cfg()
        key = (api_key_override or "").strip() or cfg.provider.resolved_api_key()
        if not key:
            raise ValueError("RunPod API anahtarı tanımlanmadı.")
        if self.provider_factory is not None and not api_key_override:
            provider = self.provider_factory(cfg)
        else:
            provider = RunPodProvider(key)
        try:
            verify_fn = getattr(provider, "verify_credentials", None)
            if callable(verify_fn):
                result = verify_fn(cfg.provider.cloud_type)
            else:
                offers = provider.list_gpu_offers(cfg.provider.cloud_type)
                result = {
                    "account_id": "",
                    "balance_usd": None,
                    "available_gpus": sum(1 for o in offers if o.available),
                    "total_gpus": len(offers),
                }
        finally:
            close_fn = getattr(provider, "close", None)
            if callable(close_fn):
                close_fn()
        if result.get("balance_usd") is not None:
            with self._lock:
                self._balance_usd = float(result["balance_usd"])
                self._balance_updated_at = datetime.now(timezone.utc).isoformat()
                self._balance_fetched_monotonic = time.monotonic()
        self.append_log(
            f"RunPod API doğrulandı ({result.get('available_gpus', 0)}/{result.get('total_gpus', 0)} GPU müsait)."
        )
        return {"ok": True, **result}

    def clear_error(self) -> None:
        with self._lock:
            self._last_error = None
            if not self._job_running and self._pipeline_stage == "error":
                self._pipeline_stage = "idle"

    def rollback_save(self, snapshot_id: str) -> dict[str, Any]:
        cfg = self.load_cfg()
        vault = SaveVault(cfg.saves.resolve_vault_dir(), max_snapshots=cfg.saves.max_snapshots)
        manifest = vault.rollback_to(snapshot_id)
        self.append_log(f"Aktif save geri alındı: {manifest.snapshot_id}")
        return manifest.model_dump(mode="json")

    def list_orphans(self) -> list[dict[str, Any]]:
        cfg = self.load_cfg()
        manager = self._make_manager(cfg)
        pods = manager.find_orphan_pods()
        return [p.model_dump(mode="json") for p in pods]

    def terminate_orphans(self, pod_ids: list[str] | None = None) -> list[str]:
        cfg = self.load_cfg()
        manager = self._make_manager(cfg)
        orphans = manager.find_orphan_pods()
        targets = [p.pod_id for p in orphans if (pod_ids is None or p.pod_id in pod_ids)]
        terminated: list[str] = []
        for pid in targets:
            manager.provider.terminate_pod(pid)
            terminated.append(pid)
            self.append_log(f"Yetim pod sonlandırıldı: {pid}")
        manager.reconcile_active_session()
        return terminated


def _serve_static_asset(rel_name: str) -> tuple[int, str, bytes] | None:
    safe_root = STATIC_DIR.resolve()
    candidate = (STATIC_DIR / rel_name).resolve()
    if not candidate.is_relative_to(safe_root) or not candidate.is_file():
        return None
    mime = STATIC_MIME_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
    return int(HTTPStatus.OK), mime, candidate.read_bytes()


def dispatch_http_request(
    controller: DashboardController,
    method: str,
    raw_path: str,
    raw_body: bytes = b"",
) -> tuple[int, str, bytes]:
    """Route an HTTP request and return (status_code, content_type, body_bytes)."""
    parsed = urlparse(raw_path)
    path = parsed.path
    qs = parse_qs(parsed.query)

    def json_resp(status: int, data: Any) -> tuple[int, str, bytes]:
        return (
            int(status),
            "application/json; charset=utf-8",
            json.dumps(data, ensure_ascii=False).encode("utf-8"),
        )

    try:
        if method.upper() == "GET":
            if path in ("/", "/index.html"):
                html_bytes = STATIC_INDEX_HTML.read_text(encoding="utf-8").encode("utf-8")
                return int(HTTPStatus.OK), "text/html; charset=utf-8", html_bytes
            if path in ("/favicon.ico", "/favicon.svg"):
                asset = _serve_static_asset("favicon.svg")
                if asset is not None:
                    return asset
                return int(HTTPStatus.NO_CONTENT), "image/svg+xml", b""
            if path.startswith("/static/"):
                asset = _serve_static_asset(path.removeprefix("/static/"))
                if asset is not None:
                    return asset
                return json_resp(HTTPStatus.NOT_FOUND, {"error": f"Static file not found: {path}"})
            if path == "/api/overview":
                refresh = qs.get("refresh", ["0"])[0] == "1"
                return json_resp(HTTPStatus.OK, controller.get_overview(reconcile_remote=refresh))
            if path == "/api/library":
                return json_resp(HTTPStatus.OK, {"items": controller.get_library()})
            if path == "/api/gpus":
                return json_resp(HTTPStatus.OK, {"items": controller.list_gpus()})
            if path == "/api/config":
                return json_resp(HTTPStatus.OK, controller.get_sanitized_config())
            if path == "/api/orphans":
                return json_resp(HTTPStatus.OK, {"items": controller.list_orphans()})
            if path == "/api/steam/openid-callback":
                flat_params = {k: v[0] for k, v in qs.items() if v}
                try:
                    ok, msg = controller.complete_steam_openid(flat_params)
                except Exception as exc:
                    ok, msg = False, str(exc)
                accent = "#c6f24e" if ok else "#f59e0b"
                heading = "Steam Bağlantısı Tamamlandı" if ok else "Steam Doğrulama Uyarısı"
                safe_msg = msg.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                html_doc = (
                    "<!doctype html><html lang='tr'><head><meta charset='utf-8'/>"
                    "<title>runpod_now · Steam</title>"
                    "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
                    "background:#000;color:#fff;font-family:Inter,system-ui,sans-serif;}"
                    ".card{max-width:440px;padding:28px;background:#111;border:1px solid #222;border-radius:12px;}"
                    f"h1{{margin:0 0 10px;font-size:18px;color:{accent};}}"
                    "p{margin:0 0 16px;font-size:14px;line-height:1.5;color:#bbb;}"
                    "small{color:#666;}</style></head><body><div class='card'>"
                    f"<h1>{heading}</h1><p>{safe_msg}</p>"
                    "<small>Bu sekmeyi kapatıp runpod_now uygulamasına dönebilirsiniz.</small>"
                    "</div><script>setTimeout(function(){try{window.close();}catch(e){}},2600);</script></body></html>"
                )
                return int(HTTPStatus.OK), "text/html; charset=utf-8", html_doc.encode("utf-8")
            return json_resp(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

        if method.upper() == "POST":
            text = raw_body.decode("utf-8") if raw_body else ""
            payload: dict[str, Any] = json.loads(text) if text.strip() else {}
            if path == "/api/config":
                return json_resp(HTTPStatus.OK, controller.update_config(payload))
            if path == "/api/library":
                return json_resp(HTTPStatus.OK, {"game": controller.upsert_library_game(payload)})
            if path == "/api/library/delete":
                gid = str(payload.get("game_id") or "").strip()
                return json_resp(HTTPStatus.OK, {"deleted": controller.delete_library_game(gid)})
            if path == "/api/library/play":
                res = controller.play_library_game(payload)
                code = HTTPStatus.ACCEPTED if res.get("mode") == "provision_and_stream" else HTTPStatus.OK
                return json_resp(code, res)
            if path == "/api/steam/sync":
                res = controller.sync_steam_library(
                    identifier=payload.get("identifier"),
                    api_key=payload.get("api_key"),
                )
                return json_resp(HTTPStatus.OK, res)
            if path == "/api/steam/disconnect":
                return json_resp(HTTPStatus.OK, controller.disconnect_steam())
            if path == "/api/session/up":
                started = controller.start_up_job(
                    gpu=payload.get("gpu"),
                    datacenter=payload.get("datacenter"),
                    width=payload.get("width"),
                    height=payload.get("height"),
                    fps=payload.get("fps"),
                    auto_launch_moonlight=payload.get("auto_launch_moonlight"),
                    default_app=payload.get("default_app"),
                    game_title=payload.get("game_title"),
                )
                if not started:
                    return json_resp(HTTPStatus.CONFLICT, {"error": "Başka bir işlem devam ediyor."})
                return json_resp(HTTPStatus.ACCEPTED, {"started": True})
            if path == "/api/session/sync":
                started = controller.start_sync_job(note=str(payload.get("note") or "ui-checkpoint"))
                if not started:
                    return json_resp(HTTPStatus.CONFLICT, {"error": "Başka bir işlem devam ediyor."})
                return json_resp(HTTPStatus.ACCEPTED, {"started": True})
            if path == "/api/session/down":
                started = controller.start_down_job(
                    skip_backup=bool(payload.get("skip_backup", False)),
                    force_terminate=bool(payload.get("force_terminate", False)),
                )
                if not started:
                    return json_resp(HTTPStatus.CONFLICT, {"error": "Başka bir işlem devam ediyor."})
                return json_resp(HTTPStatus.ACCEPTED, {"started": True})
            if path == "/api/session/moonlight":
                ok, msg = controller.trigger_moonlight(
                    pair_only=bool(payload.get("pair_only", False)),
                    app_name=payload.get("app_name"),
                    width=payload.get("width"),
                    height=payload.get("height"),
                    fps=payload.get("fps"),
                    pin=payload.get("pin"),
                )
                return json_resp(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg})
            if path == "/api/saves/rollback":
                snap_id = str(payload.get("snapshot_id") or "").strip()
                if not snap_id:
                    return json_resp(HTTPStatus.BAD_REQUEST, {"error": "snapshot_id gerekli"})
                manifest = controller.rollback_save(snap_id)
                return json_resp(HTTPStatus.OK, {"manifest": manifest})
            if path == "/api/orphans/terminate":
                pod_ids = payload.get("pod_ids")
                terminated = controller.terminate_orphans(pod_ids if isinstance(pod_ids, list) else None)
                return json_resp(HTTPStatus.OK, {"terminated": terminated})
            if path == "/api/system/open-url":
                target_url = str(payload.get("url") or "").strip()
                if not target_url.startswith(("https://", "http://")):
                    return json_resp(HTTPStatus.BAD_REQUEST, {"error": "Geçersiz URL şeması"})
                webbrowser.open(target_url)
                return json_resp(HTTPStatus.OK, {"opened": True})
            if path == "/api/system/bootstrap":
                started = controller.start_moonlight_bootstrap_if_needed(
                    force=bool(payload.get("force", False))
                )
                return json_resp(HTTPStatus.ACCEPTED if started else HTTPStatus.OK, {"started": started})
            if path == "/api/system/verify":
                res = controller.verify_provider(api_key_override=payload.get("api_key"))
                return json_resp(HTTPStatus.OK, res)
            if path == "/api/system/clear-error":
                controller.clear_error()
                return json_resp(HTTPStatus.OK, {"ok": True})
            if path == "/api/account/refresh":
                return json_resp(HTTPStatus.OK, controller.refresh_account_balance(force=True, sync=True))
            return json_resp(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

        return json_resp(HTTPStatus.METHOD_NOT_ALLOWED, {"error": f"Unsupported method: {method}"})
    except Exception as exc:
        return json_resp(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _extract_host_without_port(raw_host: str) -> str:
    val = (raw_host or "").strip().lower()
    if not val:
        return ""
    if val.startswith("["):
        end = val.find("]")
        return val[: end + 1] if end != -1 else val
    return val.split(":", 1)[0]


def create_http_server(
    controller: DashboardController,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the given DashboardController."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _respond(self, status: int, content_type: str, body: bytes) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _reject(self, status: int, message: str) -> None:
            payload = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
            self._respond(status, "application/json; charset=utf-8", payload)

        def _check_host(self) -> bool:
            host_header = self.headers.get("Host")
            if not host_header:
                return True
            hostname = _extract_host_without_port(host_header)
            if hostname not in ALLOWED_LOCAL_HOSTS:
                self._reject(int(HTTPStatus.FORBIDDEN), "Forbidden Host header")
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api/steam/openid-start":
                port_num = self.server.server_address[1]
                realm = f"http://127.0.0.1:{port_num}"
                return_to = f"{realm}/api/steam/openid-callback"
                redirect_url = build_steam_openid_url(return_to=return_to, realm=realm)
                self.send_response(int(HTTPStatus.FOUND))
                self.send_header("Location", redirect_url)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            status, ctype, body = dispatch_http_request(controller, "GET", self.path)
            self._respond(status, ctype, body)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host():
                return
            origin = self.headers.get("Origin")
            if origin and origin.strip().lower() != "null":
                origin_host = (urlparse(origin).hostname or "").lower()
                if origin_host not in {"127.0.0.1", "localhost", "::1"}:
                    self._reject(int(HTTPStatus.FORBIDDEN), "Forbidden cross-origin request")
                    return
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                ctype_hdr = (self.headers.get("Content-Type") or "").lower()
                if not ctype_hdr.startswith("application/json"):
                    self._reject(int(HTTPStatus.UNSUPPORTED_MEDIA_TYPE), "Content-Type must be application/json")
                    return
            raw = self.rfile.read(length) if length > 0 else b""
            status, ctype, body = dispatch_http_request(controller, "POST", self.path, raw)
            self._respond(status, ctype, body)

    return ThreadingHTTPServer((host, port), Handler)


def start_ui_server(
    *,
    config_path: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    """Run the local web dashboard until interrupted."""
    controller = DashboardController(config_path=config_path)
    server = create_http_server(controller, host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    controller.append_log(f"runpod_now Web Arayüzü hazır: {url}")

    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        controller.stop()
        server.server_close()
