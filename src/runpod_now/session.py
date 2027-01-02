"""End-to-end cloud gaming session orchestrator.

Coordinates:
- Pre-flight validation (SSH keys, Docker image, RunPod API key) BEFORE spending money
- Stale session reconciliation (if remote watchdog already terminated an idle pod)
- Multi-datacenter EU fallback & ephemeral pod provisioning (RunPod API)
- Automatic cleanup if provisioning fails mid-boot
- Save hydration from local vault -> remote pod on startup
- Live checkpoint sync & background auto-checkpoint timer
- Safe shutdown: graceful Steam exit (Steam Cloud sync) -> Ludusavi backup ->
  verified SFTP download -> local vault commit -> pod termination
- Orphan pod recovery
"""

from __future__ import annotations

import json
import secrets
import shlex
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from runpod_now.bootstrap import ensure_ssh_keypair
from runpod_now.config import AppConfig
from runpod_now.models import CloudType, GpuOffer, PodInfo, SessionRecord, StorageMode, SyncManifest
from runpod_now.moonlight import auto_pair_moonlight, launch_moonlight
from runpod_now.providers.base import CloudGpuProvider, PodLaunchSpec
from runpod_now.providers.runpod import (
    RunPodProvider,
    preference_rank,
    rank_eligible_gpus_from_offers,
    select_best_gpu_from_offers,
)
from runpod_now.state import StateStore
from runpod_now.sync.transport import ParamikoTransport, RemoteTransport
from runpod_now.sync.vault import SaveVault
from runpod_now.tunnel import busy_local_ports, ensure_tunnel_for_pod, stop_active_tunnel

REMOTE_HYDRATE_ARCHIVE = "/workspace/saves_staging/hydrate.tar.gz"
REMOTE_BACKUP_ARCHIVE = "/workspace/saves_staging/backup.tar.gz"
GAME_AGENT = "PYTHONPATH=/opt/runpod_now python3 -m runpod_now.agent.game_agent"
# The provider-side kill switch fires only after the in-pod watchdog had time to back up saves.
PROVIDER_TERMINATE_GRACE_MINUTES = 30
TERMINATED_STATUSES = {"EXITED", "TERMINATED", "DEAD", "STOPPED"}


@dataclass
class UpResult:
    session: SessionRecord
    hydrated_snapshot_id: str | None
    moonlight_host: str | None
    moonlight_web_ui: str | None
    moonlight_launched: bool
    moonlight_message: str


@dataclass
class DownResult:
    session: SessionRecord
    saved_manifest: SyncManifest | None
    pod_terminated: bool
    duration_minutes: float
    estimated_cost_usd: float


TransportFactory = Callable[[PodInfo, AppConfig], RemoteTransport]


def default_transport_factory(pod: PodInfo, cfg: AppConfig) -> RemoteTransport:
    if not pod.public_ip or not pod.ssh_port:
        raise RuntimeError(f"Pod {pod.pod_id} has no public SSH endpoint yet")
    return ParamikoTransport(
        host=pod.public_ip,
        port=pod.ssh_port,
        username=cfg.ssh.username,
        private_key_path=cfg.ssh.resolve_private_key(),
        connect_timeout_sec=cfg.ssh.connect_timeout_sec,
    )


class SessionManager:
    """Orchestrates the full GeForce Now-like session lifecycle."""

    def __init__(
        self,
        config: AppConfig,
        *,
        provider: CloudGpuProvider | None = None,
        state_store: StateStore | None = None,
        vault: SaveVault | None = None,
        transport_factory: TransportFactory = default_transport_factory,
        sleep_fn: Callable[[float], None] = time.sleep,
        moonlight_launcher: Callable[..., tuple[bool, str]] = launch_moonlight,
        moonlight_pairer: Callable[..., tuple[bool, str]] | None = None,
        log_fn: Callable[[str], None] = lambda _msg: None,
        skip_preflight: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._provider = provider
        self.state = state_store or StateStore()
        self.vault = vault or SaveVault(
            config.saves.resolve_vault_dir(),
            max_snapshots=config.saves.max_snapshots,
        )
        self.transport_factory = transport_factory
        self.sleep_fn = sleep_fn
        self.moonlight_launcher = moonlight_launcher
        if moonlight_pairer is not None:
            self.moonlight_pairer = moonlight_pairer
        elif moonlight_launcher is launch_moonlight:
            self.moonlight_pairer = auto_pair_moonlight
        else:
            self.moonlight_pairer = None
        self.log = log_fn
        self.skip_preflight = skip_preflight
        self.clock = clock
        self._op_lock = threading.RLock()
        self._recent_boot_failures: dict[tuple[str, str], float] = {}

    @property
    def provider(self) -> CloudGpuProvider:
        if self._provider is None:
            self._provider = RunPodProvider(self.config.provider.resolved_api_key())
        return self._provider

    def validate_preflight(self) -> None:
        """Verify local prerequisites BEFORE creating a billed RunPod GPU pod."""
        if self.skip_preflight:
            return
        if self._provider is None and not self.config.provider.resolved_api_key():
            raise ValueError(
                "RunPod API anahtarı eksik! `RUNPOD_API_KEY` ortam değişkenini ayarlayın veya Ayarlar'dan girin."
            )
        if self._provider is None and self.config.provider.is_placeholder_image():
            raise ValueError(
                f"Docker imajı henüz ayarlanmamış ({self.config.provider.docker_image}). "
                "Lütfen kendi GHCR/Docker Hub imaj adresinizi config.yaml veya Ayarlar ekranından girin."
            )
        pub_key = self.config.ssh.resolve_public_key()
        priv_key = self.config.ssh.resolve_private_key()
        if not pub_key or (self.transport_factory is default_transport_factory and not priv_key):
            # Auto-generate embedded app-internal Ed25519 SSH keypair (zero manual setup)
            priv_gen, pub_gen, created = ensure_ssh_keypair(self.config)
            if created:
                self.log(f"Uygulama içi SSH anahtar çifti otomatik oluşturuldu ({priv_gen.name}).")
            if not pub_gen:
                raise ValueError("SSH anahtar çifti otomatik oluşturulamadı.")
        if self.transport_factory is default_transport_factory and not self.config.provider.resolved_tailscale_key():
            busy = busy_local_ports()
            if busy:
                raise ValueError(
                    f"Yayın için gereken yerel portlar başka bir uygulama tarafından kullanılıyor: "
                    f"{', '.join(map(str, busy))}. Bu bilgisayarda açık olan Sunshine veya ikinci bir "
                    "runpod_now penceresini kapatıp tekrar deneyin."
                )

    def reconcile_active_session(self) -> SessionRecord | None:
        """Sync local active session state against actual RunPod pod status.

        If the remote watchdog (or user in RunPod console) already terminated the pod,
        cleanly archives the stale local session so `up` and `status` stay accurate.
        """
        with self._op_lock:
            active = self.state.get_active()
            if active is None:
                return None

            try:
                remote_pod = self.provider.get_pod(active.pod.pod_id)
            except Exception:
                # Network/API hiccup or missing API key — return cached local state
                return active

            if remote_pod is None or remote_pod.status.upper() in TERMINATED_STATUSES:
                self.log(
                    f"Pod {active.pod.pod_id} uzaktan kapanmış ({remote_pod.status if remote_pod else 'silinmiş'}); "
                    "yerel oturum kaydı arşivleniyor."
                )
                now = datetime.now(timezone.utc)
                active.ended_at = now
                active.active = False
                active.estimated_cost_usd = active.current_estimated_cost(now)
                active.metadata["end_reason"] = "terminated_remotely"
                self.state.archive_active(active)
                if self.transport_factory is default_transport_factory:
                    stop_active_tunnel()
                return None

            # Keep cached tailscale_ip & price if API omits costPerHr momentarily
            if active.pod.tailscale_ip and not remote_pod.tailscale_ip:
                remote_pod.tailscale_ip = active.pod.tailscale_ip
            if not remote_pod.hourly_price_usd and active.pod.hourly_price_usd:
                remote_pod.hourly_price_usd = active.pod.hourly_price_usd
            if not remote_pod.gpu_name and active.pod.gpu_name:
                remote_pod.gpu_name = active.pod.gpu_name

            active.pod = remote_pod
            self.state.set_active(active)
            return active

    def _uses_network_volume(self) -> bool:
        storage = self.config.storage
        return storage.mode == StorageMode.NETWORK_VOLUME and bool(storage.network_volume_id)

    def _disk_layouts(self, net_vol_id: str | None) -> list[tuple[int, int]]:
        """Return `(container_gb, volume_gb)` layouts, best first.

        RunPod may back a pod volume with network storage that is ~5x slower for large files and ~60x
        slower for small ones than the container disk. Ephemeral sessions therefore put the games on
        the container disk, and use a separate volume only if no machine offers such a large one.
        """
        container, volume = self.config.storage.container_disk_gb, self.config.storage.ephemeral_volume_gb
        if net_vol_id:
            return [(container, volume)]
        return [(container + volume, 0), (container, volume)]

    def _build_env(
        self,
        *,
        sunshine_user: str | None = None,
        sunshine_pass: str | None = None,
    ) -> dict[str, str]:
        env: dict[str, str] = {
            "STREAM_RESOLUTION": f"{self.config.moonlight.width}x{self.config.moonlight.height}",
            "IDLE_TIMEOUT_MINUTES": str(self.config.safety.idle_timeout_minutes),
            "MAX_SESSION_MINUTES": str(self.config.safety.max_session_minutes),
            "ENABLE_SELF_TERMINATE": "1" if self.config.safety.enable_remote_self_terminate else "0",
        }
        if self._uses_network_volume():
            env["PERSISTENT_WORKSPACE"] = "1"
        if sunshine_user:
            env["SUNSHINE_USER"] = sunshine_user
        if sunshine_pass:
            env["SUNSHINE_PASS"] = sunshine_pass
        pub_key = self.config.ssh.resolve_public_key()
        if pub_key:
            env["PUBLIC_KEY"] = pub_key
        ts_key = self.config.provider.resolved_tailscale_key()
        if ts_key:
            env["TAILSCALE_AUTHKEY"] = ts_key
        if self.config.safety.enable_remote_self_terminate:
            api_key = self.config.provider.resolved_api_key()
            if api_key:
                env["RUNPOD_API_KEY"] = api_key
        return env

    def _deploy_with_datacenter_fallback(
        self,
        *,
        pod_name: str,
        offer: GpuOffer,
        explicit_datacenter: str | None,
        net_vol_id: str | None,
        cloud_type: CloudType | None = None,
        sunshine_user: str | None = None,
        sunshine_pass: str | None = None,
    ) -> PodInfo:
        """Try explicit datacenter or iterate through allowed EU datacenters if one has no stock."""
        countries: list[str] = []
        if explicit_datacenter:
            candidates: list[str | None] = [explicit_datacenter]
        elif offer.country_codes:
            countries, candidates = offer.country_codes, [None]
        elif self._searches_by_country():
            self.log("UYARI: Yakın ülkelerde uygun GPU yok; uzak bir bölge deneniyor, gecikme yüksek olabilir.")
            candidates = [None]
        elif self.config.provider.allowed_datacenters:
            candidates = [*self.config.provider.allowed_datacenters, None]
        else:
            candidates = [None]

        target_cloud = cloud_type or self.config.provider.cloud_type
        env = self._build_env(
            sunshine_user=sunshine_user,
            sunshine_pass=sunshine_pass,
        )
        layouts = self._disk_layouts(net_vol_id)
        places: list[tuple[str | None, str | None]] = (
            [(None, country) for country in countries] if countries else [(dc, None) for dc in candidates]
        )
        attempts = [(*place, *layouts[0]) for place in places] + [(*places[-1], *alt) for alt in layouts[1:]]
        last_exc: Exception | None = None
        for dc, country, container_gb, volume_gb in attempts:
            label = dc or country or "auto"
            self.log(f"Deploying ephemeral pod {pod_name} on {offer.display_name} ({target_cloud.value} / {label})...")
            spec = PodLaunchSpec(
                name=pod_name,
                gpu_id=offer.gpu_id,
                docker_image=self.config.provider.docker_image,
                cloud_type=target_cloud,
                container_disk_gb=container_gb,
                ephemeral_volume_gb=volume_gb,
                network_volume_id=net_vol_id,
                datacenter_id=dc,
                country_code=country,
                env=env,
                terminate_after_minutes=(
                    self.config.safety.max_session_minutes + PROVIDER_TERMINATE_GRACE_MINUTES
                    if self.config.safety.enable_remote_self_terminate
                    else None
                ),
            )
            try:
                return self.provider.create_pod(spec)
            except Exception as exc:
                last_exc = exc
                self.log(f"Datacenter {label} kullanılamadı ({exc}); sıradaki bölge deneniyor...")
                continue

        raise RuntimeError(f"Hiçbir bölgede pod başlatılamadı: {last_exc}") from last_exc

    def _wait_for_pod_network(
        self,
        pod_id: str,
        timeout_sec: int = 420,
        # A machine that never saw the image downloads 2+ GB first (measured: 145 s).
        no_runtime_timeout_sec: int = 300,
    ) -> PodInfo:
        started_wait = time.monotonic()
        deadline = started_wait + max(5, timeout_sec)
        no_rt_limit = min(max(5, no_runtime_timeout_sec), max(5, timeout_sec))
        last_pod: PodInfo | None = None
        last_logged_status: str | None = None
        told_about_download = False
        while time.monotonic() < deadline:
            pod = self.provider.get_pod(pod_id)
            if pod is not None:
                last_pod = pod
                if pod.last_status_change and pod.last_status_change != last_logged_status:
                    last_logged_status = pod.last_status_change
                    self.log(f"Pod {pod_id} durumu: {pod.last_status_change}")
                    low_status = pod.last_status_change.lower()
                    if any(tok in low_status for tok in ("exited", "oomkilled", "crashloop")):
                        raise RuntimeError(f"Pod {pod_id} başlatılamadı: {pod.last_status_change}")
                if pod.status.upper() in TERMINATED_STATUSES:
                    raise RuntimeError(f"Pod {pod_id} beklenmedik şekilde kapandı (status={pod.status})")
                if pod.supports_public_ip is False:
                    raise RuntimeError(f"Pod {pod_id} makinesi public IP desteklemiyor.")
                if pod.status.upper() == "RUNNING" and pod.public_ip and pod.ssh_port:
                    return pod
                if not told_about_download and time.monotonic() - started_wait > 20:
                    told_about_download = True
                    self.log("Sunucu oyun imajını indiriyor (2 GB); ilk açılış 1-3 dakika sürebilir.")
                if (
                    pod.status.upper() == "RUNNING"
                    and pod.uptime_seconds is not None
                    and pod.uptime_seconds >= 30
                    and (not pod.public_ip or not pod.ssh_port)
                ):
                    raise RuntimeError(
                        f"Pod {pod_id} çalışıyor ({pod.uptime_seconds}s) ancak public IP/SSH portu atanmadı."
                    )
                if (
                    pod.status.upper() == "RUNNING"
                    and (pod.uptime_seconds is None or pod.uptime_seconds == 0)
                    and not pod.public_ip
                    and (time.monotonic() - started_wait) >= no_rt_limit
                ):
                    raise RuntimeError(
                        f"Pod {pod_id} {no_rt_limit}s içinde konteyner başlatamadı (ports=[]); sıradaki GPU deneniyor."
                    )
            self.sleep_fn(4.0)
        raise TimeoutError(
            f"Pod {pod_id} did not expose public IP/SSH port within {timeout_sec}s (last={last_pod})"
        )

    def _make_ssh_abort_check(self, pod_id: str) -> Callable[[], str | None]:
        """Return a throttled check that detects container crash loops during SSH wait."""
        started_at = time.monotonic()
        last_poll: float = -1e9
        max_uptime_seen: int = -1

        def check() -> str | None:
            nonlocal last_poll, max_uptime_seen
            now = time.monotonic()
            if (now - last_poll) < 9.0:
                return None
            last_poll = now
            try:
                remote = self.provider.get_pod(pod_id)
            except Exception:
                return None
            if remote is None or remote.status.upper() in TERMINATED_STATUSES:
                status_label = remote.status if remote is not None else "silinmiş"
                return f"Pod {pod_id} SSH beklenirken kapandı ({status_label})."
            if remote.uptime_seconds is not None:
                if max_uptime_seen >= 3 and remote.uptime_seconds < max_uptime_seen:
                    return (
                        f"Pod {pod_id} konteyneri yeniden başladı "
                        f"(crash loop: uptime {max_uptime_seen}s -> {remote.uptime_seconds}s)."
                    )
                if remote.uptime_seconds > max_uptime_seen:
                    max_uptime_seen = remote.uptime_seconds
                if remote.uptime_seconds <= 5 and (now - started_at) >= 30.0:
                    return (
                        f"Pod {pod_id} konteyneri {int(now - started_at)}s boyunca kararlı başlayamadı "
                        f"(uptime={remote.uptime_seconds}s)."
                    )
            return None

        return check

    def _detect_tailscale_ip(self, transport: RemoteTransport) -> str | None:
        res = transport.run("cat /tmp/runpod_now_tailscale_ip 2>/dev/null || true", timeout_sec=10)
        for line in res.stdout.splitlines():
            candidate = line.strip()
            if candidate.startswith("100."):
                return candidate
        if not self.config.provider.resolved_tailscale_key():
            return None
        for _ in range(7):
            self.sleep_fn(2.0)
            res = transport.run(
                "cat /tmp/runpod_now_tailscale_ip 2>/dev/null; "
                "[ -f /tmp/runpod_now_tailscale_done ] && echo DONE || true",
                timeout_sec=10,
            )
            done = False
            for line in res.stdout.splitlines():
                candidate = line.strip()
                if candidate.startswith("100."):
                    return candidate
                if candidate == "DONE":
                    done = True
            if done:
                break
        return None

    def _hydrate_remote(self, transport: RemoteTransport) -> str | None:
        latest = self.vault.get_latest()
        if latest is None:
            self.log("Yerel kasada önceki save bulunamadı; temiz kayıt profiliyle başlanıyor.")
            return None

        manifest, archive_path = latest
        self.log(f"Yerel save yükleniyor: {manifest.snapshot_id} ({manifest.size_bytes} bayt)...")
        transport.run("mkdir -p /workspace/saves_staging")
        transport.upload_file(archive_path, REMOTE_HYDRATE_ARCHIVE)

        cmd_parts = [
            "python3",
            "-m",
            "runpod_now.agent.save_agent",
            "hydrate",
            "--archive",
            REMOTE_HYDRATE_ARCHIVE,
            "--sha256",
            manifest.sha256,
        ]
        if self.config.saves.sync_steam_config:
            cmd_parts.append("--sync-steam-config")

        quoted_cmd = "PYTHONPATH=/opt/runpod_now " + " ".join(shlex.quote(p) for p in cmd_parts) + " </dev/null"
        res = transport.run(quoted_cmd, timeout_sec=180)
        if res.exit_code != 0:
            raise RuntimeError(f"Remote save hydration failed (exit={res.exit_code}): {res.stderr or res.stdout}")
        return manifest.snapshot_id

    def _start_remote_steam(self, transport: RemoteTransport, app_id: int | None, title: str = "") -> None:
        """Start Steam under its supervisor; with an AppID also install and launch that game.

        Must run after hydration: Steam reads its login files only once, at startup.
        """
        if app_id:
            cmd = f"{GAME_AGENT} request --app-id {int(app_id)} --title {shlex.quote(title)}"
        else:
            cmd = f"{GAME_AGENT} ensure"
        res = transport.run(f"{cmd} </dev/null", timeout_sec=30)
        if res.exit_code != 0:
            raise RuntimeError(f"Steam başlatılamadı: {(res.stderr or res.stdout).strip()[-300:]}")

    @staticmethod
    def read_game_status(transport: RemoteTransport) -> dict[str, object] | None:
        """Return the pod's live Steam/game status, or None when it is not available yet."""
        res = transport.run("cat /tmp/runpod_now/game_status.json 2>/dev/null", timeout_sec=10)
        try:
            data = json.loads(res.stdout or "")
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _make_ssh_pin_submitter(
        self,
        transport: RemoteTransport,
        sunshine_user: str,
        sunshine_pass: str,
    ) -> Callable[[str, str], tuple[bool, str]]:
        def submit(pin: str, client_name: str) -> tuple[bool, str]:
            creds = f"{sunshine_user}:{sunshine_pass}"
            q_creds = shlex.quote(creds)
            get_res = transport.run(
                f"curl -sk -m 5 -u {q_creds} https://127.0.0.1:47990/api/pin",
                timeout_sec=10,
            )
            payload_dict: dict[str, str] = {"pin": pin, "name": client_name}
            if get_res.exit_code == 0 and (get_res.stdout or "").strip():
                try:
                    get_data = json.loads(get_res.stdout.strip())
                except Exception:
                    get_data = None
                if isinstance(get_data, dict) and isinstance(get_data.get("pairings"), list):
                    pairings = get_data["pairings"]
                    if not pairings:
                        return False, "no pending pairing yet"
                    latest = pairings[-1]
                    if isinstance(latest, dict) and latest.get("id"):
                        payload_dict["pairing_id"] = str(latest["id"])
                    else:
                        return False, "pending pairing missing id"

            body = json.dumps(payload_dict)
            cmd = (
                "curl -sk -m 5 -u "
                f"{q_creds} "
                "-X POST https://127.0.0.1:47990/api/pin "
                "-H 'Content-Type: application/json' "
                f"-d {shlex.quote(body)}"
            )
            res = transport.run(cmd, timeout_sec=10)
            if res.exit_code != 0:
                return False, (res.stderr or res.stdout or f"exit={res.exit_code}").strip()
            raw = (res.stdout or "").strip()
            try:
                data = json.loads(raw)
            except Exception:
                return False, raw or "non-json response"
            if isinstance(data, dict) and data.get("status") is True:
                return True, "ok"
            return False, str(data.get("error") if isinstance(data, dict) else raw)

        return submit

    def _ensure_sunshine_ready(
        self,
        transport: RemoteTransport,
        sunshine_user: str,
        sunshine_pass: str,
        *,
        hydrated: bool,
        timeout_sec: float = 24.0,
    ) -> None:
        creds_arg = shlex.quote(f"{sunshine_user}:{sunshine_pass}")
        probe_cmd = (
            "HTTP_CODE=$(curl -s -o /dev/null -w '%{http_code}' -m 3 http://127.0.0.1:47989/serverinfo || echo 000); "
            f"HTTPS_CODE=$(curl -sk -o /dev/null -w '%{{http_code}}' -m 3 -u {creds_arg} https://127.0.0.1:47990/api/clients/list || echo 000); "
            "PGREP_CNT=$(pgrep -cx sunshine 2>/dev/null || echo 0); "
            "echo \"RUNPOD_SUNSHINE:${HTTP_CODE}:${HTTPS_CODE}:${PGREP_CNT}\""
        )

        def parse_probe(stdout: str) -> tuple[str, str, str] | None:
            for line in stdout.splitlines():
                if line.startswith("RUNPOD_SUNSHINE:"):
                    parts = line.split(":")
                    if len(parts) >= 4:
                        return parts[1].strip(), parts[2].strip(), parts[3].strip()
            return None

        res = transport.run(probe_cmd, timeout_sec=15)
        parsed = parse_probe(res.stdout or "")
        if parsed is None:
            return

        dedup_py = (
            "import json,os,pwd\n"
            "p='/home/gamer/.config/sunshine/sunshine_state.json'\n"
            "if not os.path.isfile(p): raise SystemExit(0)\n"
            "d=json.load(open(p))\n"
            "nd=(d.get('root') or {}).get('named_devices')\n"
            "if not isinstance(nd,list): raise SystemExit(0)\n"
            "seen=set(); out=[]\n"
            "for it in reversed(nd):\n"
            "    if not isinstance(it,dict): continue\n"
            "    c=str(it.get('cert','')).strip()\n"
            "    if c and c in seen: continue\n"
            "    if c: seen.add(c)\n"
            "    it.setdefault('enabled','true')\n"
            "    out.append(it)\n"
            "out.reverse()\n"
            "if len(out)!=len(nd):\n"
            "    d['root']['named_devices']=out\n"
            "    open(p,'w').write(json.dumps(d,indent=4))\n"
            "    pw=pwd.getpwnam('gamer')\n"
            "    os.chown(p,pw.pw_uid,pw.pw_gid); os.chmod(p,0o600)\n"
            "    print('DEDUP_CHANGED')\n"
        )
        dedup_res = transport.run(f"python3 -c {shlex.quote(dedup_py)}", timeout_sec=10)
        dedup_changed = "DEDUP_CHANGED" in (dedup_res.stdout or "")

        http_code, https_code, _pgrep_cnt = parsed
        if http_code != "000" and https_code == "200" and not hydrated and not dedup_changed:
            return

        if hydrated or dedup_changed or https_code == "401":
            creds_inner = (
                f"sunshine --creds {shlex.quote(sunshine_user)} {shlex.quote(sunshine_pass)} "
                "/home/gamer/.config/sunshine/sunshine.conf"
            )
            reload_cmd = (
                f"su - gamer -c {shlex.quote(creds_inner)} >/dev/null 2>&1 || true; "
                "pkill -TERM -x sunshine 2>/dev/null || true"
            )
            transport.run(reload_cmd, timeout_sec=15)

        deadline = self.clock() + max(2.0, timeout_sec)
        last_http, last_https = http_code, https_code
        while self.clock() < deadline:
            self.sleep_fn(2.0)
            res = transport.run(probe_cmd, timeout_sec=15)
            parsed = parse_probe(res.stdout or "")
            if parsed is None:
                return
            last_http, last_https, _ = parsed
            if last_http != "000" and last_https == "200":
                return

        diag_res = transport.run(
            "nvidia-smi -L 2>&1 | head -n 2; pgrep -a sunshine 2>&1 | head -n 2",
            timeout_sec=10,
        )
        diag = (diag_res.stdout or diag_res.stderr or "").strip().replace("\n", " | ")
        raise RuntimeError(
            f"Pod üzerinde Sunshine yayın servisi başlamadı (47989={last_http}, 47990={last_https}). {diag}".strip()
        )

    def _backup_from_remote(
        self,
        transport: RemoteTransport,
        pod_id: str,
        *,
        graceful_shutdown: bool,
        note: str,
    ) -> SyncManifest:
        cmd_parts = [
            "python3",
            "-m",
            "runpod_now.agent.save_agent",
            "backup",
            "--output",
            REMOTE_BACKUP_ARCHIVE,
            "--steam-wait-sec",
            str(self.config.saves.steam_cloud_wait_sec),
        ]
        if graceful_shutdown:
            cmd_parts.append("--graceful-shutdown")
        if self.config.saves.sync_steam_config:
            cmd_parts.append("--sync-steam-config")
        for extra in self.config.saves.extra_remote_paths:
            cmd_parts.extend(["--extra-path", extra])

        self.log("Uzaktan save yedeği alınıyor (Ludusavi + Steam Cloud kontrolü)...")
        # A checkpoint runs while the game is on screen, so it must not take CPU time away from it.
        nice = "" if graceful_shutdown else "nice -n 19 "
        quoted_cmd = (
            f"PYTHONPATH=/opt/runpod_now {nice}" + " ".join(shlex.quote(p) for p in cmd_parts) + " </dev/null"
        )
        res = transport.run(quoted_cmd, timeout_sec=300)
        if res.exit_code != 0:
            raise RuntimeError(f"Remote save backup failed (exit={res.exit_code}): {res.stderr or res.stdout}")

        payload = json.loads(res.stdout.strip().splitlines()[-1])
        for warning in payload.get("warnings") or []:
            if str(warning).strip():
                self.log(f"Save uyarısı: {warning}")
        remote_sha = str(payload["sha256"])
        file_count = int(payload.get("file_count", 0))
        steam_synced = bool(payload.get("steam_cloud_synced", False))
        games = list(payload.get("ludusavi_games") or [])

        with tempfile.TemporaryDirectory(prefix="runpod_now_dl_") as tmp:
            local_tmp = Path(tmp) / "snapshot.tar.gz"
            self.log("Save paketi yerel bilgisayara indiriliyor ve SHA-256 doğrulanıyor...")
            transport.download_file(REMOTE_BACKUP_ARCHIVE, local_tmp)
            manifest, _ = self.vault.commit_snapshot(
                local_tmp,
                expected_sha256=remote_sha,
                file_count=file_count,
                source_pod_id=pod_id,
                steam_cloud_synced=steam_synced,
                ludusavi_games=games,
                note=note,
            )
        return manifest

    def _deprioritize_recent_failures(
        self,
        candidates: list[tuple[GpuOffer, CloudType]],
        *,
        ttl_sec: float = 600.0,
    ) -> list[tuple[GpuOffer, CloudType]]:
        now = time.monotonic()
        expired = [k for k, ts in self._recent_boot_failures.items() if (now - ts) >= ttl_sec]
        for k in expired:
            self._recent_boot_failures.pop(k, None)
        if not self._recent_boot_failures:
            return candidates
        return sorted(
            candidates,
            key=lambda item: 1 if (item[0].gpu_id, item[1].value) in self._recent_boot_failures else 0,
        )

    def _searches_by_country(self) -> bool:
        return (
            isinstance(self.provider, RunPodProvider)
            and bool(self.config.provider.preferred_countries)
            and not self._uses_network_volume()
        )

    def _nearby_candidates(self) -> list[tuple[GpuOffer, CloudType]]:
        """Affordable GPUs close to the player from both clouds, by preference and then price."""
        if not self._searches_by_country():
            return []
        cfg = self.config.provider
        nearby: list[tuple[GpuOffer, CloudType]] = []
        offers = self.provider.list_regional_offers(cfg.preferred_countries)
        for cloud in CloudType:
            ranked = rank_eligible_gpus_from_offers(
                [offer for offer, offer_cloud in offers if offer_cloud == cloud],
                preferences=cfg.gpu_preferences,
                max_hourly_price_usd=cfg.max_hourly_price_usd,
                min_vram_gb=cfg.min_vram_gb,
                cloud_type=cloud,
            )
            nearby.extend((offer, cloud) for offer in ranked)
        nearby.sort(key=lambda c: (preference_rank(c[0], cfg.gpu_preferences), c[0].price_for(c[1]) or 999.0))
        return nearby

    def _verify_gpu(self, transport: RemoteTransport) -> None:
        """Reject a machine whose Vulkan driver hangs or is missing: no Proton game could start on it."""
        res = transport.run(
            "command -v vulkaninfo >/dev/null || exit 0; "
            "if su - gamer -c 'env -u DISPLAY timeout -k 1 15 vulkaninfo --summary' 2>/dev/null </dev/null "
            "| grep -q PHYSICAL_DEVICE_TYPE_DISCRETE_GPU; then echo VULKAN_OK; else echo VULKAN_BROKEN; fi",
            timeout_sec=30,
        )
        if "VULKAN_BROKEN" in (res.stdout or ""):
            raise RuntimeError("bu sunucunun ekran kartı sürücüsü oyun çalıştıramıyor (Vulkan yanıt vermiyor)")

    def _collect_gpu_candidates(
        self,
        provider: CloudGpuProvider,
        primary_cloud: CloudType,
        alt_cloud: CloudType,
    ) -> tuple[list[tuple[GpuOffer, CloudType]], list[GpuOffer], list[GpuOffer]]:
        candidates = self._nearby_candidates()
        primary_offers = provider.list_gpu_offers(primary_cloud)
        if not primary_offers and not isinstance(provider, RunPodProvider):
            raise RuntimeError("No GPU offers available from provider")
        primary_ranked = rank_eligible_gpus_from_offers(
            primary_offers,
            preferences=self.config.provider.gpu_preferences,
            max_hourly_price_usd=self.config.provider.max_hourly_price_usd,
            min_vram_gb=self.config.provider.min_vram_gb,
            cloud_type=primary_cloud,
        )
        candidates.extend((o, primary_cloud) for o in primary_ranked)

        alt_offers: list[GpuOffer] = []
        if isinstance(provider, RunPodProvider):
            try:
                alt_offers = provider.list_gpu_offers(alt_cloud)
            except Exception:
                alt_offers = []
            if not primary_offers and not alt_offers:
                raise RuntimeError("No GPU offers available from provider")
            alt_ranked = rank_eligible_gpus_from_offers(
                alt_offers,
                preferences=self.config.provider.gpu_preferences,
                max_hourly_price_usd=self.config.provider.max_hourly_price_usd,
                min_vram_gb=self.config.provider.min_vram_gb,
                cloud_type=alt_cloud,
            )
            candidates.extend((o, alt_cloud) for o in alt_ranked)
        return candidates, primary_offers, alt_offers

    def up(
        self,
        *,
        gpu_override: str | None = None,
        datacenter: str | None = None,
        auto_launch_moonlight: bool | None = None,
        target_steam_app_id: int | None = None,
        target_title: str = "",
    ) -> UpResult:
        """Provision ephemeral GPU pod, hydrate saves, and optionally launch Moonlight."""
        with self._op_lock:
            existing = self.reconcile_active_session()
            if existing is not None and existing.active:
                raise RuntimeError(
                    f"Aktif oturum zaten mevcut (pod={existing.pod.pod_id}). Önce oturumu kapatın."
                )

            self.validate_preflight()

            provider = self.provider
            primary_cloud = self.config.provider.cloud_type
            alt_cloud = CloudType.SECURE if primary_cloud == CloudType.COMMUNITY else CloudType.COMMUNITY
            gpu_candidates: list[tuple[GpuOffer, CloudType]] = []

            if gpu_override:
                offers = provider.list_gpu_offers(primary_cloud)
                if not offers:
                    raise RuntimeError("No GPU offers available from provider")
                chosen = select_best_gpu_from_offers(
                    offers,
                    preferences=self.config.provider.gpu_preferences,
                    max_hourly_price_usd=self.config.provider.max_hourly_price_usd,
                    min_vram_gb=self.config.provider.min_vram_gb,
                    cloud_type=primary_cloud,
                    gpu_override=gpu_override,
                )
                gpu_candidates += [c for c in self._nearby_candidates() if c[0].gpu_id == chosen.gpu_id]
                gpu_candidates.append((chosen, primary_cloud))
            else:
                gpu_candidates, primary_offers, alt_offers = self._collect_gpu_candidates(
                    provider, primary_cloud, alt_cloud
                )
                if isinstance(provider, RunPodProvider):
                    if not gpu_candidates:
                        in_stock_alternatives: list[tuple[float, GpuOffer, CloudType]] = []
                        for c_type, c_offers in ((primary_cloud, primary_offers), (alt_cloud, alt_offers)):
                            for o in c_offers:
                                p = o.price_for(c_type)
                                if o.available and p is not None and p > 0 and o.vram_gb >= self.config.provider.min_vram_gb:
                                    in_stock_alternatives.append((p, o, c_type))
                        in_stock_alternatives.sort(key=lambda item: item[0])
                        top_alts = in_stock_alternatives[:3]
                        if top_alts:
                            alt_summary = ", ".join(
                                f"{o.display_name} ({o.vram_gb} GB, ${p:.2f}/saat · {ct.value})"
                                for p, o, ct in top_alts
                            )
                            raise RuntimeError(
                                f"Şu an ${self.config.provider.max_hourly_price_usd:.2f}/saat tavanında "
                                f"(min {self.config.provider.min_vram_gb} GB VRAM) stokta GPU bulunamadı. "
                                f"Anlık stoktaki en uygun seçenekler: {alt_summary}. "
                                "Ayarlar'dan tavan ücreti artırabilir veya GPU Marketi'nden anlık stokları görebilirsiniz."
                            )
                        raise RuntimeError(
                            f"Şu an ${self.config.provider.max_hourly_price_usd:.2f}/saat tavanında "
                            f"(min {self.config.provider.min_vram_gb} GB VRAM) stokta GPU bulunamadı. "
                            "Lütfen birkaç dakika sonra tekrar deneyin veya GPU Marketi'ni kontrol edin."
                        )
                elif not gpu_candidates:
                    # Non-RunPod provider test fakes with a single offer lacking price/vram filters
                    gpu_candidates.append((primary_offers[0], primary_cloud))

            gpu_candidates = self._deprioritize_recent_failures(gpu_candidates)[:12]

            session_id = uuid.uuid4().hex[:10]
            pod_name = f"runpod-now-{session_id}"
            sunshine_user = "gamer"
            sunshine_pass = secrets.token_urlsafe(9)
            net_vol_id = (
                self.config.storage.network_volume_id
                if self.config.storage.mode == StorageMode.NETWORK_VOLUME
                else None
            )

            pod: PodInfo | None = None
            offer: GpuOffer | None = None
            chosen_cloud: CloudType = primary_cloud
            session: SessionRecord | None = None
            hydrated_id: str | None = None
            should_launch = (
                self.config.moonlight.auto_launch if auto_launch_moonlight is None else auto_launch_moonlight
            )
            pair_attempted = False
            pair_ok = True
            pair_msg = ""
            active_tunnel = None
            tunnel_error = ""
            tried_labels: list[str] = []
            last_err: Exception | None = None
            boot_attempts = 0
            max_boot_attempts = 4 if (not gpu_override and len(gpu_candidates) > 1) else 1
            attempted_keys: set[tuple[str, str]] = set()
            stock_refreshed = False
            idx = 0

            while idx < len(gpu_candidates) and boot_attempts < max_boot_attempts:
                cand_offer, cand_cloud = gpu_candidates[idx]
                idx += 1
                cand_key = (cand_offer.gpu_id, cand_cloud.value)
                attempted_keys.add(cand_key)
                tried_labels.append(f"{cand_offer.display_name} ({cand_cloud.value})")
                try:
                    pod = self._deploy_with_datacenter_fallback(
                        pod_name=pod_name,
                        offer=cand_offer,
                        explicit_datacenter=datacenter,
                        net_vol_id=net_vol_id,
                        cloud_type=cand_cloud,
                        sunshine_user=sunshine_user,
                        sunshine_pass=sunshine_pass,
                    )
                except Exception as exc:
                    last_err = exc
                    self.log(
                        f"GPU {cand_offer.display_name} ({cand_cloud.value}) başlatılamadı; "
                        "sıradaki stoktaki GPU deneniyor..."
                    )
                    if (
                        idx >= len(gpu_candidates)
                        and not stock_refreshed
                        and isinstance(provider, RunPodProvider)
                        and not gpu_override
                        and boot_attempts < max_boot_attempts
                    ):
                        stock_refreshed = True
                        self.log("Anlık GPU stokları yenileniyor; yeni uygun GPU deneniyor...")
                        try:
                            refreshed, _, _ = self._collect_gpu_candidates(provider, primary_cloud, alt_cloud)
                            refreshed = [
                                item for item in self._deprioritize_recent_failures(refreshed)
                                if (item[0].gpu_id, item[1].value) not in attempted_keys
                            ][:6]
                            if refreshed:
                                gpu_candidates.extend(refreshed)
                                max_boot_attempts = max(max_boot_attempts, 4)
                        except Exception:
                            pass
                    continue

                boot_attempts += 1
                offer = cand_offer
                chosen_cloud = cand_cloud
                if not pod.hourly_price_usd:
                    pod.hourly_price_usd = offer.price_for(chosen_cloud) or 0.0
                if not pod.gpu_name:
                    pod.gpu_name = offer.display_name

                session = SessionRecord(
                    session_id=session_id,
                    pod=pod,
                    active=True,
                    metadata={
                        "sunshine_user": sunshine_user,
                        "sunshine_password": sunshine_pass,
                    },
                )
                self.state.set_active(session)

                try:
                    self.log(f"Pod {pod.pod_id} ağ ve SSH portlarının açılması bekleniyor...")
                    pod = self._wait_for_pod_network(pod.pod_id, timeout_sec=self.config.ssh.ready_timeout_sec)
                    if not pod.hourly_price_usd:
                        pod.hourly_price_usd = offer.price_for(chosen_cloud) or 0.0
                    if not pod.gpu_name:
                        pod.gpu_name = offer.display_name
                    session.pod = pod
                    self.state.set_active(session)
                except Exception as exc:
                    last_err = exc
                    self._recent_boot_failures[cand_key] = time.monotonic()
                    self.log(f"Pod {pod.pod_id} ağ hatası ({exc}); fatura yazmaması için siliniyor...")
                    try:
                        provider.terminate_pod(pod.pod_id)
                    except Exception:
                        pass
                    if boot_attempts < max_boot_attempts:
                        self.log("Sıradaki uygun GPU deneniyor...")
                        pod = None
                        if (
                            idx >= len(gpu_candidates)
                            and not stock_refreshed
                            and isinstance(provider, RunPodProvider)
                            and not gpu_override
                        ):
                            stock_refreshed = True
                            self.log("Anlık GPU stokları yenileniyor; yeni uygun GPU deneniyor...")
                            try:
                                refreshed, _, _ = self._collect_gpu_candidates(provider, primary_cloud, alt_cloud)
                                refreshed = [
                                    item for item in self._deprioritize_recent_failures(refreshed)
                                    if (item[0].gpu_id, item[1].value) not in attempted_keys
                                ][:6]
                                if refreshed:
                                    gpu_candidates.extend(refreshed)
                            except Exception:
                                pass
                        continue
                    session.active = False
                    session.ended_at = datetime.now(timezone.utc)
                    session.metadata["end_reason"] = f"boot_failed: {exc}"
                    self.state.archive_active(session)
                    raise

                try:
                    transport = self.transport_factory(pod, self.config)
                    try:
                        dc_suffix = f" · {pod.datacenter_id}" if pod.datacenter_id else ""
                        self.log(f"SSH bağlantısı kuruluyor ({pod.public_ip}:{pod.ssh_port}{dc_suffix})...")
                        ssh_timeout = min(self.config.ssh.ready_timeout_sec, 90)
                        if isinstance(transport, ParamikoTransport):
                            transport.wait_ready(
                                timeout_sec=ssh_timeout,
                                abort_check=self._make_ssh_abort_check(pod.pod_id),
                            )
                        else:
                            transport.wait_ready(timeout_sec=ssh_timeout)
                        self._verify_gpu(transport)
                        ts_ip = self._detect_tailscale_ip(transport)
                        if ts_ip:
                            pod.tailscale_ip = ts_ip
                            self.log(f"Tailscale doğrudan IP algılandı: {ts_ip}")
                        hydrated_id = self._hydrate_remote(transport)
                        session.pod = pod
                        session.last_snapshot_id = hydrated_id
                        self.state.set_active(session)

                        # Steam boots while Sunshine and Moonlight are being set up.
                        try:
                            self._start_remote_steam(transport, target_steam_app_id, target_title)
                        except RuntimeError as steam_exc:
                            # Sunshine starts Steam again on connect, so the pod is still usable.
                            self.log(f"UYARI: {steam_exc}")
                        self._ensure_sunshine_ready(
                            transport,
                            sunshine_user,
                            sunshine_pass,
                            hydrated=(hydrated_id is not None),
                        )

                        if (
                            not pod.tailscale_ip
                            and self.transport_factory is default_transport_factory
                            and pod.public_ip
                            and pod.ssh_port
                        ):
                            try:
                                active_tunnel = ensure_tunnel_for_pod(
                                    pod,
                                    self.config,
                                    log_fn=self.log,
                                )
                            except Exception as tun_exc:
                                # Without the tunnel there is no UDP path, so Moonlight could only time out.
                                active_tunnel = None
                                tunnel_error = (
                                    f"Akış tüneli kurulamadı ({tun_exc}). Sunucu açık; 'Oyna' ile tekrar deneyin."
                                )
                                self.log(tunnel_error)

                        endpoint = (
                            active_tunnel.moonlight_host
                            if active_tunnel is not None
                            else pod.moonlight_endpoint()
                        )
                        web_url_target = (
                            active_tunnel.sunshine_web_url
                            if active_tunnel is not None
                            else pod.sunshine_web_url()
                        )
                        if (
                            should_launch
                            and not tunnel_error
                            and endpoint
                            and self.moonlight_pairer is not None
                            and sunshine_pass
                        ):
                            pair_attempted = True
                            try:
                                self.log("Moonlight <-> Sunshine otomatik PIN eşleştirmesi yapılıyor...")
                                pair_ok, pair_msg = self.moonlight_pairer(
                                    endpoint,
                                    self.config.moonlight,
                                    sunshine_web_url=web_url_target,
                                    sunshine_user=sunshine_user,
                                    sunshine_password=sunshine_pass,
                                    ssh_pin_submitter=self._make_ssh_pin_submitter(
                                        transport, sunshine_user, sunshine_pass
                                    ),
                                    log_fn=self.log,
                                )
                            except Exception as pair_exc:
                                pair_ok = False
                                pair_msg = f"Otomatik PIN eşleştirme hatası: {pair_exc}"
                            session.metadata["moonlight_paired"] = bool(pair_ok)
                            self.state.set_active(session)
                            self.log(pair_msg)
                    finally:
                        transport.close()
                except Exception as exc:
                    last_err = exc
                    self._recent_boot_failures[cand_key] = time.monotonic()
                    self.log(f"Kurulum hatası ({exc}); yarım kalan pod {pod.pod_id} fatura yazmaması için siliniyor...")
                    try:
                        provider.terminate_pod(pod.pod_id)
                    except Exception:
                        pass
                    if boot_attempts < max_boot_attempts:
                        self.log("Sıradaki uygun GPU deneniyor...")
                        pod = None
                        if (
                            idx >= len(gpu_candidates)
                            and not stock_refreshed
                            and isinstance(provider, RunPodProvider)
                            and not gpu_override
                        ):
                            stock_refreshed = True
                            self.log("Anlık GPU stokları yenileniyor; yeni uygun GPU deneniyor...")
                            try:
                                refreshed, _, _ = self._collect_gpu_candidates(provider, primary_cloud, alt_cloud)
                                refreshed = [
                                    item for item in self._deprioritize_recent_failures(refreshed)
                                    if (item[0].gpu_id, item[1].value) not in attempted_keys
                                ][:6]
                                if refreshed:
                                    gpu_candidates.extend(refreshed)
                            except Exception:
                                pass
                        continue
                    session.active = False
                    session.ended_at = datetime.now(timezone.utc)
                    session.metadata["end_reason"] = f"boot_failed: {exc}"
                    self.state.archive_active(session)
                    raise
                break

            if pod is None or offer is None or session is None:
                if session is not None:
                    session.active = False
                    session.ended_at = datetime.now(timezone.utc)
                    session.metadata["end_reason"] = f"boot_failed: {last_err}"
                    self.state.archive_active(session)
                raise RuntimeError(
                    f"Hiçbir GPU/bölgede pod başlatılamadı (denenen: {', '.join(tried_labels)}): {last_err}"
                ) from last_err

            session.pod = pod
            session.last_snapshot_id = hydrated_id
            self.state.set_active(session)

            moonlight_host = (
                active_tunnel.moonlight_host
                if active_tunnel is not None
                else pod.moonlight_endpoint()
            )
            moonlight_web_ui = (
                active_tunnel.sunshine_web_url
                if active_tunnel is not None
                else pod.sunshine_web_url()
            )

            launched = False
            msg = "Otomatik başlatma kapalı."
            if should_launch and moonlight_host:
                if tunnel_error:
                    msg = tunnel_error
                elif pair_attempted and not pair_ok:
                    launched = False
                    msg = pair_msg
                else:
                    launched, msg = self.moonlight_launcher(moonlight_host, self.config.moonlight)

            return UpResult(
                session=session,
                hydrated_snapshot_id=hydrated_id,
                moonlight_host=moonlight_host,
                moonlight_web_ui=moonlight_web_ui,
                moonlight_launched=launched,
                moonlight_message=msg,
            )

    def launch_remote_steam_game(self, steam_app_id: int, title: str = "") -> tuple[bool, str]:
        """Install (if needed) and launch a Steam AppID on the active cloud pod via SSH."""
        app_id = int(steam_app_id)
        if app_id <= 0:
            return False, "Geçersiz Steam AppID."
        session = self.reconcile_active_session()
        if session is None or not session.active:
            return False, "Aktif oyun oturumu bulunamadı."
        label = title or f"AppID {app_id}"
        transport = self.transport_factory(session.pod, self.config)
        try:
            self._start_remote_steam(transport, app_id, title)
        except Exception as exc:
            return False, f"Steam oyunu tetiklenemedi: {exc}"
        finally:
            transport.close()
        self.log(f"Sunucuda Steam oyunu başlatılıyor ({label})...")
        return True, f"Steam oyunu başlatılıyor ({label})"

    def sync_checkpoint(self, note: str = "manual-checkpoint") -> SyncManifest:
        """Pull an incremental save snapshot from the currently running pod without closing the game."""
        with self._op_lock:
            session = self.reconcile_active_session()
            if session is None:
                raise RuntimeError("Aktif oyun oturumu bulunamadı.")
            transport = self.transport_factory(session.pod, self.config)
            try:
                manifest = self._backup_from_remote(
                    transport,
                    session.pod.pod_id,
                    graceful_shutdown=False,
                    note=note,
                )
            finally:
                transport.close()

            session.last_snapshot_id = manifest.snapshot_id
            self.state.set_active(session)
            return manifest

    def down(
        self,
        *,
        skip_backup: bool = False,
        force_terminate: bool = False,
    ) -> DownResult:
        """Gracefully close Steam, verify & save game data locally, then terminate the ephemeral pod."""
        with self._op_lock:
            raw_active = self.state.get_active()
            if raw_active is None:
                raise RuntimeError("Aktif oyun oturumu bulunamadı.")

            session = self.reconcile_active_session()
            if session is None:
                # Pod was already terminated remotely (e.g. by idle watchdog)
                now = datetime.now(timezone.utc)
                return DownResult(
                    session=raw_active,
                    saved_manifest=None,
                    pod_terminated=True,
                    duration_minutes=round(raw_active.current_duration_minutes(now), 2),
                    estimated_cost_usd=raw_active.current_estimated_cost(now),
                )

            saved_manifest: SyncManifest | None = None
            if not skip_backup:
                transport = self.transport_factory(session.pod, self.config)
                try:
                    saved_manifest = self._backup_from_remote(
                        transport,
                        session.pod.pod_id,
                        graceful_shutdown=True,
                        note="session-shutdown",
                    )
                except Exception as exc:
                    if not force_terminate:
                        raise RuntimeError(
                            f"Backup failed; pod {session.pod.pod_id} was NOT terminated to protect saves. "
                            f"Retry or pass --force-terminate. Cause: {exc}"
                        ) from exc
                    self.log(f"UYARI: Yedekleme başarısız ({exc}); --force-terminate ile devam ediliyor.")
                finally:
                    transport.close()

            self.log(f"Ephemeral pod {session.pod.pod_id} sonlandırılıyor...")
            if self.transport_factory is default_transport_factory:
                stop_active_tunnel()
            terminated = self.provider.terminate_pod(session.pod.pod_id)

            now = datetime.now(timezone.utc)
            session.ended_at = now
            session.active = False
            if saved_manifest:
                session.last_snapshot_id = saved_manifest.snapshot_id
            duration = session.current_duration_minutes(now)
            cost = session.current_estimated_cost(now)
            session.estimated_cost_usd = cost
            session.metadata["end_reason"] = "user_shutdown"
            self.state.archive_active(session)

            return DownResult(
                session=session,
                saved_manifest=saved_manifest,
                pod_terminated=terminated,
                duration_minutes=round(duration, 2),
                estimated_cost_usd=cost,
            )

    def find_orphan_pods(self, *, include_active: bool = False) -> list[PodInfo]:
        """Find any running `runpod-now-*` pods on RunPod so none are left burning money."""
        active = self.state.get_active()
        active_pod_id = (
            active.pod.pod_id if (not include_active and active is not None and active.active) else None
        )
        pods = self.provider.list_pods()
        return [
            p
            for p in pods
            if p.name.startswith("runpod-now-")
            and p.status.upper() not in TERMINATED_STATUSES
            and p.pod_id != active_pod_id
        ]
