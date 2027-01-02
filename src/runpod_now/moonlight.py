"""Cross-platform Moonlight Game Streaming client detection and launcher (macOS, Windows, Linux).

Prioritizes:
1. Explicitly configured executable path
2. Pre-bundled Moonlight inside the frozen runpod_now installer/app (`vendor/`)
3. App-managed auto-installed Moonlight runtime (`<user_data_dir>/vendor/`)
4. System-wide installation (`/Applications/Moonlight.app` or `Program Files`)
"""

from __future__ import annotations

import os
import platform
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from runpod_now.config import MoonlightConfig, app_vendor_dir, bundled_resource_dir


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def find_moonlight_executable(
    configured_path: str | None = None,
    *,
    system_name: str | None = None,
    vendor_dir: Path | None = None,
    bundle_dir: Path | None = None,
    path_exists: Callable[[Path], bool] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate Moonlight client executable (embedded bundle, app-internal vendor, or OS)."""
    exists = path_exists or _safe_exists
    if configured_path:
        p = Path(configured_path).expanduser()
        return p if exists(p) else None

    os_name = (system_name or platform.system()).lower()
    v_dir = vendor_dir or app_vendor_dir()
    b_dir = bundle_dir if bundle_dir is not None else bundled_resource_dir()
    candidates: list[Path] = []

    if os_name == "darwin":
        if b_dir is not None:
            candidates.append(b_dir / "vendor" / "Moonlight.app" / "Contents" / "MacOS" / "Moonlight")
        candidates.extend(
            [
                v_dir / "Moonlight.app" / "Contents" / "MacOS" / "Moonlight",
                Path("/Applications/Moonlight.app/Contents/MacOS/Moonlight"),
                Path.home() / "Applications" / "Moonlight.app" / "Contents" / "MacOS" / "Moonlight",
            ]
        )
        which_names = ("moonlight", "Moonlight")
    elif os_name == "windows":
        if b_dir is not None:
            candidates.append(b_dir / "vendor" / "Moonlight" / "Moonlight.exe")
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates.extend(
            [
                v_dir / "Moonlight" / "Moonlight.exe",
                Path(program_files) / "Moonlight Game Streaming" / "Moonlight.exe",
                Path(program_files_x86) / "Moonlight Game Streaming" / "Moonlight.exe",
            ]
        )
        if local_app_data:
            candidates.append(
                Path(local_app_data) / "Programs" / "Moonlight Game Streaming" / "Moonlight.exe"
            )
        which_names = ("Moonlight", "moonlight", "Moonlight.exe")
    else:
        if b_dir is not None:
            candidates.append(b_dir / "vendor" / "Moonlight.AppImage")
        candidates.append(v_dir / "Moonlight.AppImage")
        which_names = ("moonlight", "moonlight-qt")

    for candidate in candidates:
        if exists(candidate):
            return candidate

    for name in which_names:
        found = which_fn(name)
        if found:
            return Path(found)

    return None


def build_moonlight_command(
    executable: Path,
    host: str,
    cfg: MoonlightConfig,
    *,
    app_name: str | None = None,
    pair_only: bool = False,
    pin: str | None = None,
) -> list[str]:
    """Build Moonlight Qt CLI invocation arguments."""
    if pair_only:
        clean_pin = pin.strip() if pin else ""
        if clean_pin and clean_pin.isdigit() and len(clean_pin) == 4:
            return [str(executable), "pair", host, "--pin", clean_pin]
        return [str(executable), "pair", host]

    target_app = app_name or cfg.default_app
    display_mode = (cfg.display_mode or "fullscreen").strip() or "fullscreen"
    video_codec = (cfg.video_codec or "HEVC").strip() or "HEVC"
    return [
        str(executable),
        "stream",
        host,
        target_app,
        "--resolution",
        f"{cfg.width}x{cfg.height}",
        "--fps",
        str(cfg.fps),
        "--bitrate",
        str(cfg.bitrate_kbps),
        "--display-mode",
        display_mode,
        "--video-codec",
        video_codec,
        "--video-decoder",
        "hardware",
        "--audio-config",
        "stereo",
        "--vsync",
        "--frame-pacing" if cfg.frame_pacing else "--no-frame-pacing",
        "--keep-awake",
    ]


def _resolve_moonlight_exe(cfg: MoonlightConfig) -> tuple[Path | None, str | None]:
    exe = find_moonlight_executable(cfg.executable_path)
    if exe is None:
        try:
            from runpod_now.bootstrap import ensure_moonlight_installed

            exe = ensure_moonlight_installed()
        except Exception as exc:
            return None, str(exc)
    return exe, None


def _list_sunshine_clients(
    client: httpx.Client,
    sunshine_web_url: str,
    user: str,
    password: str,
) -> tuple[bool, set[str]]:
    """Query Sunshine's `/api/clients/list` returning `(reachable, paired_client_names)`."""
    url = f"{sunshine_web_url.rstrip('/')}/api/clients/list"
    try:
        resp = client.get(url, auth=(user, password))
    except httpx.HTTPError:
        return False, set()

    names: set[str] = set()
    if resp.status_code == 200:
        try:
            data = resp.json()
        except Exception:
            data = None
        if isinstance(data, dict):
            for key in ("named_certs", "named_devices"):
                items = data.get(key)
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and item.get("name"):
                            names.add(str(item["name"]))
    return True, names


def _extract_recent_moonlight_log_error(since_epoch: float) -> str | None:
    """Best-effort scan of recent `/tmp/Moonlight-*.log` files for connection failure details."""
    log_dir = Path("/tmp")
    try:
        candidates = sorted(
            log_dir.glob("Moonlight-*.log"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None

    for log_path in candidates[:4]:
        try:
            if log_path.stat().st_mtime < (since_epoch - 1.0):
                continue
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "ConnectionRefusedError" in text:
            return "bağlantı reddedildi (ConnectionRefusedError — Sunshine portu kapalı olabilir)"
        for line in reversed(text.splitlines()):
            if "Qt Critical:" in line:
                return line.split("Qt Critical:", 1)[1].strip()
    return None


def _fetch_pending_pairing_id(
    client: httpx.Client,
    sunshine_web_url: str,
    user: str,
    password: str,
) -> tuple[str, str | None]:
    """Fetch latest pending `pairing_id` from Sunshine v2026 `GET /api/pin`.

    Returns `(status, pairing_id)` where `status` is one of:
    `"ok"`, `"waiting"`, `"legacy"`, `"auth_error"`, `"network_error"`.
    """
    url = f"{sunshine_web_url.rstrip('/')}/api/pin"
    try:
        resp = client.get(url, auth=(user, password))
    except httpx.HTTPError:
        return "network_error", None

    if resp.status_code in (401, 403):
        return "auth_error", None
    if resp.status_code in (404, 405):
        return "legacy", None
    if resp.status_code != 200:
        return "waiting", None

    try:
        data = resp.json()
    except Exception:
        return "legacy", None

    if isinstance(data, dict) and isinstance(data.get("pairings"), list):
        pairings = data["pairings"]
        if not pairings:
            return "waiting", None
        latest = pairings[-1]
        if isinstance(latest, dict) and latest.get("id"):
            return "ok", str(latest["id"])
        return "waiting", None

    return "legacy", None


def _submit_sunshine_pin_https(
    client: httpx.Client,
    sunshine_web_url: str,
    user: str,
    password: str,
    pin: str,
    client_name: str,
) -> tuple[str, str]:
    """Submit a 4-digit pairing PIN to Sunshine's Web API (`POST /api/pin`).

    Supports Sunshine v2026 (`GET /api/pin` -> `pairing_id`) and legacy hosts.
    Returns `(status, detail)` where `status` is one of:
    `"ok"`, `"auth_error"`, `"retry"`, `"network_error"`.
    """
    pid_status, pairing_id = _fetch_pending_pairing_id(client, sunshine_web_url, user, password)
    if pid_status == "waiting":
        return "retry", "no pending pairing yet"
    if pid_status == "auth_error":
        return "auth_error", "HTTP 401/403 on GET /api/pin"
    if pid_status == "network_error":
        return "network_error", "network error on GET /api/pin"

    payload: dict[str, str] = {"pin": pin, "name": client_name}
    if pid_status == "ok" and pairing_id:
        payload["pairing_id"] = pairing_id

    url = f"{sunshine_web_url.rstrip('/')}/api/pin"
    try:
        resp = client.post(
            url,
            auth=(user, password),
            json=payload,
        )
    except httpx.HTTPError as exc:
        return "network_error", str(exc)

    if resp.status_code in (401, 403):
        return "auth_error", f"HTTP {resp.status_code}"

    if resp.status_code == 200:
        try:
            data = resp.json()
        except Exception:
            return "retry", "non-json response"
        if isinstance(data, dict) and data.get("status") is True:
            return "ok", "PIN accepted"
        err = data.get("error") if isinstance(data, dict) else None
        return "retry", str(err or "waiting for pairing request")

    detail = (resp.text or "").strip()[:160]
    return "retry", f"HTTP {resp.status_code}: {detail}" if detail else f"HTTP {resp.status_code}"


def _terminate_proc(proc: Any) -> None:
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    except Exception:
        pass


def auto_pair_moonlight(
    host: str,
    cfg: MoonlightConfig,
    *,
    sunshine_web_url: str | None,
    sunshine_user: str = "gamer",
    sunshine_password: str = "",
    pin: str | None = None,
    client_name: str | None = None,
    readiness_timeout_sec: float = 15.0,
    pair_timeout_sec: float = 25.0,
    ssh_pin_submitter: Callable[[str, str], tuple[bool, str]] | None = None,
    log_fn: Callable[[str], None] = lambda _msg: None,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    http_client_factory: Callable[[], httpx.Client] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Automatically pair Moonlight Qt with Sunshine using a 4-digit PIN via Web API/SSH."""
    exe, resolve_err = _resolve_moonlight_exe(cfg)
    if exe is None:
        return (
            False,
            f"Moonlight otomatik kurulamadı ({resolve_err}). Hedef adres: {host}",
        )

    if not sunshine_password or (not sunshine_web_url and ssh_pin_submitter is None):
        return (
            False,
            "Sunshine Web API bilgileri eksik; otomatik eşleştirme yapılamadı.",
        )

    clean_pin = (pin or "").strip()
    chosen_pin = (
        clean_pin
        if (len(clean_pin) == 4 and clean_pin.isdigit())
        else f"{secrets.randbelow(10000):04d}"
    )
    target_client_name = (client_name or f"runpod-now-{platform.node() or 'client'}")[:48]

    client = (
        http_client_factory()
        if http_client_factory is not None
        else httpx.Client(verify=False, timeout=5.0)
    )
    proc: Any = None
    try:
        # 1. Wait briefly for Sunshine HTTPS Web API to come online and snapshot paired clients
        sunshine_ready = False
        initial_clients: set[str] = set()
        if sunshine_web_url:
            ready_deadline = time.monotonic() + max(0.0, readiness_timeout_sec)
            while time.monotonic() < ready_deadline:
                reachable, names = _list_sunshine_clients(
                    client,
                    sunshine_web_url,
                    sunshine_user,
                    sunshine_password,
                )
                if reachable:
                    sunshine_ready = True
                    initial_clients = names
                    break
                sleep_fn(0.6)

            if not sunshine_ready and ssh_pin_submitter is None:
                return (
                    False,
                    f"Sunshine Web API erişilemiyor ({sunshine_web_url}); port 47989/47990 kapalı olabilir.",
                )

            if sunshine_ready:
                probe_url = (
                    f"http://{host}/serverinfo"
                    if ":" in host
                    else f"http://{host}:47989/serverinfo"
                )
                try:
                    client.get(probe_url)
                except httpx.ConnectError:
                    return (
                        False,
                        f"Sunshine yayın portuna erişilemedi ({host}); bağlantı reddedildi.",
                    )
                except httpx.HTTPError:
                    # Non-connect errors (e.g. read timeout/protocol quirk) still allow Moonlight CLI attempt
                    pass

        # 2. Fast-path: if host is already paired and authorized on HTTPS 47984, skip re-pairing
        if popen_fn is subprocess.Popen:
            try:
                list_check = subprocess.run(
                    [str(exe), "list", host],
                    capture_output=True,
                    text=True,
                    timeout=6,
                )
                list_out = (list_check.stdout or "").strip()
                if list_check.returncode == 0 and list_out:
                    low_out = list_out.lower()
                    if "steam" in low_out or "desktop" in low_out or len(list_out.splitlines()) >= 1:
                        return True, f"Moonlight zaten eşleştirilmiş ({host})"
            except Exception:
                pass

        # 2.5 Clean stale server-side pairings when re-pairing is needed (prevents duplicate cert Error 401 in Sunshine v2026)
        if sunshine_web_url and sunshine_ready and initial_clients:
            try:
                client.post(
                    f"{sunshine_web_url.rstrip('/')}/api/clients/unpair-all",
                    auth=(sunshine_user, sunshine_password),
                )
                initial_clients = set()
                log_fn("Eski Sunshine eşleştirme kayıtları temizlendi; temiz eşleştirme başlatılıyor...")
            except httpx.HTTPError:
                pass

        # 3. Launch Moonlight CLI pairing with our chosen 4-digit PIN
        launch_wall = time.time()
        cmd = build_moonlight_command(exe, host, cfg, pair_only=True, pin=chosen_pin)
        proc = popen_fn(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # 3. Poll until Moonlight finishes and submit the PIN to Sunshine once handshake starts
        pair_deadline = time.monotonic() + max(1.0, pair_timeout_sec)
        pin_accepted = False
        http_auth_failed = False
        first_submit = True
        exit_detail = ""
        last_pin_detail = ""

        while time.monotonic() < pair_deadline:
            rc = proc.poll()
            if rc is not None:
                try:
                    out, err = proc.communicate(timeout=2)
                except Exception:
                    out, err = "", ""
                combined = f"{out or ''}\n{err or ''}".strip()
                low = combined.lower()
                already_paired = "already paired" in low or "zaten eşleştirildi" in low
                if already_paired:
                    return True, f"Moonlight otomatik eşleştirildi ({host})"
                if pin_accepted and rc == 0:
                    if not sunshine_web_url or not sunshine_ready:
                        return True, f"Moonlight otomatik eşleştirildi ({host})"
                    confirmed = False
                    for attempt in range(2):
                        ok_list, after_clients = _list_sunshine_clients(
                            client,
                            sunshine_web_url,
                            sunshine_user,
                            sunshine_password,
                        )
                        if not ok_list:
                            confirmed = True
                            break
                        if (
                            target_client_name in after_clients
                            or len(after_clients) > len(initial_clients)
                        ):
                            confirmed = True
                            break
                        if attempt == 0:
                            sleep_fn(0.4)
                    if confirmed:
                        if popen_fn is subprocess.Popen:
                            try:
                                verify_res = subprocess.run(
                                    [str(exe), "list", host],
                                    capture_output=True,
                                    text=True,
                                    timeout=6,
                                )
                                verify_out = (verify_res.stdout or "").strip()
                                if verify_res.returncode == 0 and verify_out:
                                    return True, f"Moonlight otomatik eşleştirildi ({host})"
                                verify_err = (verify_res.stderr or verify_res.stdout or "").strip()
                                exit_detail = (
                                    verify_err
                                    or f"Eşleştirme sonrası HTTPS doğrulaması başarısız (exit={verify_res.returncode})"
                                )
                                break
                            except Exception as verify_exc:
                                exit_detail = f"Eşleştirme sonrası doğrulama hatası: {verify_exc}"
                                break
                        return True, f"Moonlight otomatik eşleştirildi ({host})"
                elif rc == 0 and sunshine_web_url:
                    ok_list, after_clients = _list_sunshine_clients(
                        client,
                        sunshine_web_url,
                        sunshine_user,
                        sunshine_password,
                    )
                    if ok_list and (
                        target_client_name in after_clients
                        or len(after_clients) > len(initial_clients)
                    ):
                        return True, f"Moonlight otomatik eşleştirildi ({host})"

                log_err = (
                    _extract_recent_moonlight_log_error(launch_wall)
                    if popen_fn is subprocess.Popen
                    else None
                )
                exit_detail = (
                    log_err
                    or combined
                    or (
                        "Moonlight eşleştirme adımı tamamlanamadı (istemci Sunshine listesine kaydedilmedi)"
                        if (rc == 0 and pin_accepted)
                        else (
                            "Moonlight eşleştirmeyi tamamlamadı (PIN onaylanmadı)"
                            if rc == 0
                            else f"exit={rc}"
                        )
                    )
                )
                break

            if not pin_accepted:
                if first_submit:
                    first_submit = False
                    sleep_fn(0.6)
                    if proc.poll() is not None:
                        continue

                tried_https = False
                https_net_err = False
                if sunshine_web_url and not http_auth_failed:
                    tried_https = True
                    status, detail = _submit_sunshine_pin_https(
                        client,
                        sunshine_web_url,
                        sunshine_user,
                        sunshine_password,
                        chosen_pin,
                        target_client_name,
                    )
                    if status == "ok":
                        pin_accepted = True
                        log_fn("Sunshine PIN otomatik onaylandı; Moonlight eşleştirme tamamlanıyor...")
                    elif status == "auth_error":
                        http_auth_failed = True
                        last_pin_detail = detail
                        log_fn(f"Sunshine Web API kimlik doğrulama uyarısı ({detail}).")
                    elif status == "network_error":
                        https_net_err = True
                        last_pin_detail = detail
                    else:
                        last_pin_detail = detail

                if not pin_accepted and ssh_pin_submitter is not None and (not tried_https or https_net_err or http_auth_failed):
                    try:
                        ssh_ok, ssh_msg = ssh_pin_submitter(chosen_pin, target_client_name)
                    except Exception as ssh_exc:
                        ssh_ok, ssh_msg = False, str(ssh_exc)
                    if ssh_ok:
                        pin_accepted = True
                        log_fn("Sunshine PIN SSH üzerinden onaylandı; Moonlight eşleştirme tamamlanıyor...")
                    elif ssh_msg:
                        last_pin_detail = ssh_msg

            sleep_fn(0.5)

        if proc.poll() is None:
            _terminate_proc(proc)

        if pin_accepted and ":" in host:
            return (
                False,
                "Sunshine PIN onaylandı ancak RunPod NAT port yönlendirmesi nedeniyle Moonlight HTTPS "
                "el sıkışmasını tamamlayamadı. Ayarlar'dan ücretsiz bir Tailscale Auth Key girerek "
                "1:1 doğrudan port eşleştirme kullanabilirsiniz.",
            )
        if pin_accepted:
            return False, f"Sunshine PIN onaylandı ancak Moonlight eşleştirmeyi tamamlayamadı ({host})."
        if exit_detail:
            return False, f"Otomatik PIN eşleştirme başarısız ({host}): {exit_detail}"
        if last_pin_detail:
            return False, f"Otomatik PIN eşleştirme zaman aşımına uğradı ({host}): {last_pin_detail}"
        return False, f"Otomatik PIN eşleştirme zaman aşımına uğradı ({host})."
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_proc(proc)
        try:
            client.close()
        except Exception:
            pass


def launch_moonlight(
    host: str,
    cfg: MoonlightConfig,
    *,
    app_name: str | None = None,
    pair_only: bool = False,
    pin: str | None = None,
) -> tuple[bool, str]:
    """Launch Moonlight client asynchronously. Auto-installs embedded Moonlight if absent."""
    exe, resolve_err = _resolve_moonlight_exe(cfg)
    if exe is None:
        return (
            False,
            f"Moonlight otomatik kurulamadı ({resolve_err}). Hedef adres: {host}",
        )
    cmd = build_moonlight_command(exe, host, cfg, app_name=app_name, pair_only=pair_only, pin=pin)
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, f"Moonlight başlatıldı ({host})"
