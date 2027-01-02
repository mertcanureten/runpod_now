"""Remote Save Agent — runs inside the RunPod container (stdlib-only).

Handles:
1. Graceful Steam shutdown & waiting for Steam Cloud sync to finish.
2. Ludusavi save backup / restore across Linux & Proton prefixes (running as gamer user).
3. Optional Steam login config persistence for ephemeral pods (fixing file ownership).
4. Extra custom path backup / restore.
5. Deterministic tar.gz packaging + SHA-256 verification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
try:
    import pwd
except ImportError:  # Windows host running unit tests
    pwd = None  # type: ignore[assignment]
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

STEAM_CONFIG_FILES = (
    "loginusers.vdf",
    "config.vdf",
    "DialogConfig.vdf",
)
# Steam keeps the refresh token of a remembered login outside `config/`: (archive name, path in $HOME).
STEAM_LOGIN_FILES = (
    ("local.vdf", ".local/share/Steam/local.vdf"),
    ("registry.vdf", ".steam/registry.vdf"),
)
MACHINE_ID_FILE = Path("/etc/machine-id")
STEAM_STOP_FILE = Path("/tmp/runpod_now/steam_stop")
GAME_CLOSE_WAIT_SEC = 12.0


@dataclass
class BackupResult:
    archive_path: str
    sha256: str
    size_bytes: int
    file_count: int
    steam_cloud_synced: bool
    ludusavi_games: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "archive_path": self.archive_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "file_count": self.file_count,
            "steam_cloud_synced": self.steam_cloud_synced,
            "ludusavi_games": self.ludusavi_games,
            "warnings": self.warnings,
        }


@dataclass
class HydrateResult:
    status: str
    sha256_verified: bool
    ludusavi_restored: bool
    steam_config_restored: bool
    extra_paths_restored: int
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "sha256_verified": self.sha256_verified,
            "ludusavi_restored": self.ludusavi_restored,
            "steam_config_restored": self.steam_config_restored,
            "extra_paths_restored": self.extra_paths_restored,
            "warnings": self.warnings,
        }


def _deduplicate_sunshine_state(data: dict[str, object]) -> dict[str, object]:
    """Deduplicate `root.named_devices` by certificate PEM (keeping newest, enabled='true').

    Sunshine's `is_client_enabled()` rejects certificates with Error 401 whenever more than
    one `named_devices` entry shares the same PEM certificate.
    """
    root = data.get("root")
    if not isinstance(root, dict):
        return data
    nd = root.get("named_devices")
    if not isinstance(nd, list):
        return data

    seen: set[str] = set()
    dedup_rev: list[object] = []
    for item in reversed(nd):
        if not isinstance(item, dict):
            continue
        cert = str(item.get("cert", "")).strip()
        if cert and cert in seen:
            continue
        if cert:
            seen.add(cert)
        cleaned = dict(item)
        if not cleaned.get("enabled"):
            cleaned["enabled"] = "true"
        dedup_rev.append(cleaned)
    dedup_rev.reverse()
    new_root = dict(root)
    new_root["named_devices"] = dedup_rev
    updated = dict(data)
    updated["root"] = new_root
    return updated


def _chown_recursive(path: Path, username: str) -> None:
    """Ensure restored files belong to `gamer` when save_agent runs via root SSH."""
    if pwd is None or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    try:
        pw = pwd.getpwnam(username)
    except KeyError:
        return
    uid, gid = pw.pw_uid, pw.pw_gid

    def fix(target: str | Path) -> None:
        # Even a no-op chown copies the file out of the image layer on overlayfs, so skip matches.
        try:
            st = os.lstat(target)
            if (st.st_uid, st.st_gid) != (uid, gid):
                os.chown(target, uid, gid, follow_symlinks=False)
        except OSError:
            pass

    fix(path)
    if path.is_dir():
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                fix(os.path.join(root, name))


def _user_exists(username: str) -> bool:
    if pwd is None:
        return False
    try:
        pwd.getpwnam(username)
        return True
    except KeyError:
        return False


def _wrap_as_user(cmd: list[str], username: str | None) -> list[str]:
    if username and hasattr(os, "geteuid") and os.geteuid() == 0 and _user_exists(username):
        quoted = " ".join(shlex.quote(part) for part in cmd)
        env_prefix = (
            "DISPLAY=${DISPLAY:-:99} "
            "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/tmp/runtime-gamer} "
            "PULSE_SERVER=${PULSE_SERVER:-unix:/tmp/runtime-gamer/pulse/native} "
        )
        return ["su", "-", username, "-c", env_prefix + quoted]
    return cmd


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract tar.gz blocking path traversal (zip-slip)."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            member_path = (dest_dir / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and member_path != dest_resolved:
                raise ValueError(f"Unsafe path in archive: {member.name}")
            if member.issym() or member.islnk():
                raise ValueError(f"Symlinks/hardlinks not permitted in save archive: {member.name}")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest_dir, filter="data")
        else:
            tf.extractall(dest_dir)


def pack_directory(source_dir: Path, archive_path: Path) -> tuple[str, int, int]:
    """Pack source_dir into archive_path and return (sha256, size_bytes, file_count)."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    file_count = 0
    files = sorted(p for p in source_dir.rglob("*") if p.is_file())
    with tarfile.open(archive_path, "w:gz") as tf:
        for file_path in files:
            rel = file_path.relative_to(source_dir).as_posix()
            tf.add(file_path, arcname=rel, recursive=False)
            file_count += 1
    digest = compute_sha256(archive_path)
    size_bytes = archive_path.stat().st_size
    return digest, size_bytes, file_count


def is_steam_running(run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> bool:
    """Check whether Steam main binary or steamwebhelper process is active."""
    try:
        res = run_cmd(
            ["pgrep", "-x", "steam"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        if res.returncode == 0 and bool(res.stdout.strip()):
            return True
        res2 = run_cmd(
            ["pgrep", "-f", "steamwebhelper"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        return res2.returncode == 0 and bool(res2.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def close_running_games(
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
    steam_user: str | None = "gamer",
    wait_sec: float = GAME_CLOSE_WAIT_SEC,
) -> None:
    """Ask open games to close like a click on the window's X, so they can write their saves."""

    def game_windows() -> list[str]:
        try:
            res = run_cmd(
                _wrap_as_user(["wmctrl", "-lx"], steam_user),
                capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        return [ln.split()[0] for ln in (res.stdout or "").splitlines() if "steam_app_" in ln]

    windows = game_windows()
    for window in windows:
        try:
            run_cmd(
                _wrap_as_user(["wmctrl", "-i", "-c", window], steam_user),
                capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    deadline = time.monotonic() + wait_sec
    while windows and time.monotonic() < deadline:
        sleep_fn(1.0)
        windows = game_windows()


def graceful_shutdown_steam(
    wait_sec: int = 90,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
    steam_user: str | None = "gamer",
) -> bool:
    """Gracefully shut down Steam so Steam Cloud uploads complete before pod termination.

    Returns True if Steam was not running or exited cleanly within wait_sec.
    """
    try:  # tells the Steam supervisor not to start the client again
        STEAM_STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STEAM_STOP_FILE.touch()
    except OSError:
        pass
    if not is_steam_running(run_cmd=run_cmd):
        return True

    close_running_games(run_cmd=run_cmd, sleep_fn=sleep_fn, steam_user=steam_user)
    shim_dir = f"/home/{steam_user}/.local/share/runpod_now/steamrt"
    cmd = _wrap_as_user(
        ["env", f"STEAM_RUNTIME_STEAMRT={shim_dir}", "STEAM_FORCE_CLIENT=steamrt64", "steam", "-shutdown"],
        steam_user,
    )
    try:
        run_cmd(cmd, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=15)
    except Exception:
        pass

    deadline = time.monotonic() + max(1, wait_sec)
    while time.monotonic() < deadline:
        if not is_steam_running(run_cmd=run_cmd):
            return True
        sleep_fn(2.0)

    return not is_steam_running(run_cmd=run_cmd)


def run_ludusavi_backup(
    target_dir: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    steam_user: str | None = "gamer",
    timeout_sec: int = 60,
) -> tuple[list[str], list[str]]:
    """Run Ludusavi backup into target_dir as gamer user. Returns (games_backed_up, warnings)."""
    warnings: list[str] = []
    games: list[str] = []
    target_dir.mkdir(parents=True, exist_ok=True)
    if steam_user:
        _chown_recursive(target_dir, steam_user)
    if shutil.which("ludusavi") is None:
        warnings.append("ludusavi binary not found; skipping Ludusavi scan")
        return games, warnings

    cmd = _wrap_as_user(["ludusavi", "backup", "--force", "--api", "--path", str(target_dir)], steam_user)
    try:
        res = run_cmd(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        warnings.append(f"ludusavi backup timed out after {timeout_sec}s; skipping Ludusavi")
        return games, warnings
    if res.returncode != 0:
        warnings.append(f"ludusavi backup exited with {res.returncode}: {res.stderr.strip()}")
    if res.stdout.strip():
        try:
            payload = json.loads(res.stdout)
            games_dict = payload.get("games", {})
            if isinstance(games_dict, dict):
                games = sorted(games_dict.keys())
        except json.JSONDecodeError:
            warnings.append("Could not parse Ludusavi JSON output")
    return games, warnings


def run_ludusavi_restore(
    source_dir: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    steam_user: str | None = "gamer",
    timeout_sec: int = 60,
) -> tuple[bool, list[str]]:
    """Restore saves from Ludusavi backup directory as gamer user."""
    warnings: list[str] = []
    if not source_dir.exists():
        return False, warnings
    if shutil.which("ludusavi") is None:
        warnings.append("ludusavi binary not found; skipping Ludusavi restore")
        return False, warnings

    if steam_user:
        _chown_recursive(source_dir, steam_user)
    cmd = _wrap_as_user(["ludusavi", "restore", "--force", "--api", "--path", str(source_dir)], steam_user)
    try:
        res = run_cmd(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        warnings.append(f"ludusavi restore timed out after {timeout_sec}s; skipping Ludusavi restore")
        return False, warnings
    if res.returncode != 0:
        warnings.append(f"ludusavi restore exited with {res.returncode}: {res.stderr.strip()}")
        return False, warnings
    return True, warnings


def _steam_login_path(steam_dir: Path, rel_path: str) -> Path:
    """Resolve a `$HOME`-relative login file from `$HOME/.local/share/Steam` (or a test directory)."""
    if steam_dir.parts[-3:] == (".local", "share", "Steam"):
        return steam_dir.parents[2] / rel_path
    return steam_dir / Path(rel_path).name


def create_backup_snapshot(
    output_archive: Path,
    *,
    graceful_shutdown: bool = True,
    steam_wait_sec: int = 90,
    sync_steam_config: bool = True,
    steam_home: Path | None = None,
    sunshine_dir: Path | None = None,
    steam_user: str = "gamer",
    extra_paths: list[Path] | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BackupResult:
    """Create a complete save snapshot archive on the remote pod."""
    warnings: list[str] = []
    steam_dir = steam_home or Path(f"/home/{steam_user}/.local/share/Steam")
    sunshine_cfg_dir = sunshine_dir or (
        Path(f"/home/{steam_user}/.config/sunshine")
        if steam_home is None
        else steam_home.parent / ".config" / "sunshine"
    )

    steam_synced = True
    if graceful_shutdown:
        steam_synced = graceful_shutdown_steam(
            wait_sec=steam_wait_sec,
            run_cmd=run_cmd,
            sleep_fn=sleep_fn,
            steam_user=steam_user,
        )
        if not steam_synced:
            warnings.append("Steam did not exit within timeout; Steam Cloud sync may be incomplete")

    with tempfile.TemporaryDirectory(prefix="runpod_now_backup_") as tmp:
        staging = Path(tmp)
        os.chmod(staging, 0o755)

        # 1. Ludusavi backup
        ludusavi_dir = staging / "ludusavi"
        games, l_warnings = run_ludusavi_backup(ludusavi_dir, run_cmd=run_cmd, steam_user=steam_user)
        warnings.extend(l_warnings)

        # 2. Optional Steam config/auth files & Sunshine pairing state for seamless ephemeral pod re-login
        if sync_steam_config:
            cfg_src = steam_dir / "config"
            cfg_dst = staging / "steam_config"
            if cfg_src.exists():
                cfg_dst.mkdir(parents=True, exist_ok=True)
                for fname in STEAM_CONFIG_FILES:
                    src_file = cfg_src / fname
                    if src_file.is_file():
                        shutil.copy2(src_file, cfg_dst / fname)
                for fname, rel_path in STEAM_LOGIN_FILES:
                    src_file = _steam_login_path(steam_dir, rel_path)
                    if src_file.is_file():
                        shutil.copy2(src_file, cfg_dst / fname)
                # The stored login token is bound to the machine it was created on.
                if steam_home is None and MACHINE_ID_FILE.is_file():
                    shutil.copy2(MACHINE_ID_FILE, cfg_dst / "machine-id")

            if sunshine_cfg_dir.exists():
                sun_dst = staging / "sunshine_state"
                state_file = sunshine_cfg_dir / "sunshine_state.json"
                if state_file.is_file():
                    sun_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(state_file, sun_dst / "sunshine_state.json")
                creds_src = sunshine_cfg_dir / "credentials"
                if creds_src.is_dir():
                    sun_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(creds_src, sun_dst / "credentials", dirs_exist_ok=True)

        # 3. Extra user-specified paths
        extra_index: list[dict[str, str]] = []
        extra_root = staging / "extra_paths"
        for idx, raw_path in enumerate(extra_paths or []):
            src = Path(raw_path).expanduser()
            if not src.exists():
                warnings.append(f"Extra path not found: {src}")
                continue
            slot = f"item_{idx}"
            dst = extra_root / slot
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=False)
                kind = "dir"
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                kind = "file"
            extra_index.append({"slot": slot, "target": str(src), "kind": kind})

        if extra_index:
            extra_root.mkdir(parents=True, exist_ok=True)
            (extra_root / "index.json").write_text(json.dumps(extra_index, indent=2), encoding="utf-8")

        # 4. Write metadata marker so even an empty initial backup is a valid archive
        meta = {
            "steam_cloud_synced": steam_synced,
            "ludusavi_games": games,
            "warnings": warnings,
        }
        (staging / "agent_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

        digest, size_bytes, file_count = pack_directory(staging, output_archive)

    return BackupResult(
        archive_path=str(output_archive),
        sha256=digest,
        size_bytes=size_bytes,
        file_count=file_count,
        steam_cloud_synced=steam_synced,
        ludusavi_games=games,
        warnings=warnings,
    )


def hydrate_from_snapshot(
    archive_path: Path,
    expected_sha256: str | None = None,
    *,
    sync_steam_config: bool = True,
    steam_home: Path | None = None,
    sunshine_dir: Path | None = None,
    steam_user: str = "gamer",
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> HydrateResult:
    """Verify and restore saves from an uploaded snapshot archive."""
    warnings: list[str] = []
    steam_dir = steam_home or Path(f"/home/{steam_user}/.local/share/Steam")
    sunshine_cfg_dir = sunshine_dir or (
        Path(f"/home/{steam_user}/.config/sunshine")
        if steam_home is None
        else steam_home.parent / ".config" / "sunshine"
    )

    actual_sha = compute_sha256(archive_path)
    sha_ok = expected_sha256 is None or actual_sha.lower() == expected_sha256.lower()
    if not sha_ok:
        raise ValueError(f"SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}")

    ludusavi_restored = False
    steam_cfg_restored = False
    sunshine_restored = False
    extra_restored = 0

    with tempfile.TemporaryDirectory(prefix="runpod_now_hydrate_") as tmp:
        staging = Path(tmp)
        os.chmod(staging, 0o755)
        safe_extract_tar(archive_path, staging)

        # 1. Restore Ludusavi saves
        ludusavi_dir = staging / "ludusavi"
        if ludusavi_dir.exists() and any(ludusavi_dir.iterdir()):
            ludusavi_restored, l_warnings = run_ludusavi_restore(
                ludusavi_dir,
                run_cmd=run_cmd,
                steam_user=steam_user,
            )
            warnings.extend(l_warnings)

        # 2. Restore Steam config & Sunshine pairing state & ensure gamer user ownership
        cfg_src = staging / "steam_config"
        if sync_steam_config and cfg_src.exists():
            cfg_dst = steam_dir / "config"
            cfg_dst.mkdir(parents=True, exist_ok=True)
            for fname in STEAM_CONFIG_FILES:
                src_file = cfg_src / fname
                if src_file.is_file():
                    dst_file = cfg_dst / fname
                    shutil.copy2(src_file, dst_file)
                    os.chmod(dst_file, 0o600)
                    steam_cfg_restored = True
            for fname, rel_path in STEAM_LOGIN_FILES:
                src_file = cfg_src / fname
                if src_file.is_file():
                    dst_file = _steam_login_path(steam_dir, rel_path)
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dst_file)
                    os.chmod(dst_file, 0o600)
                    _chown_recursive(dst_file, steam_user)
                    steam_cfg_restored = True
            machine_id = cfg_src / "machine-id"
            if steam_home is None and machine_id.is_file():
                try:
                    MACHINE_ID_FILE.write_bytes(machine_id.read_bytes())
                except OSError as exc:
                    warnings.append(f"machine-id could not be restored: {exc}")
            _chown_recursive(cfg_dst, steam_user)

        sun_src = staging / "sunshine_state"
        if sync_steam_config and sun_src.exists():
            sunshine_cfg_dir.mkdir(parents=True, exist_ok=True)
            state_src = sun_src / "sunshine_state.json"
            if state_src.is_file():
                state_dst = sunshine_cfg_dir / "sunshine_state.json"
                pairing_keys = ("uniqueid", "named_devices", "named_certs", "root")
                cred_keys = ("username", "password", "salt")
                src_data: dict[str, object] | None = None
                dst_data: dict[str, object] | None = None
                try:
                    loaded_src = json.loads(state_src.read_text(encoding="utf-8"))
                    if isinstance(loaded_src, dict):
                        src_data = loaded_src
                except Exception:
                    src_data = None
                if state_dst.is_file():
                    try:
                        loaded_dst = json.loads(state_dst.read_text(encoding="utf-8"))
                        if isinstance(loaded_dst, dict):
                            dst_data = loaded_dst
                    except Exception:
                        dst_data = None

                has_pairing_data = bool(
                    src_data is not None and any(k in src_data for k in pairing_keys)
                )
                if src_data is not None and dst_data is not None:
                    if has_pairing_data:
                        merged = dict(src_data)
                        for ck in cred_keys:
                            if ck in dst_data:
                                merged[ck] = dst_data[ck]
                        merged = _deduplicate_sunshine_state(merged)
                        state_dst.write_text(json.dumps(merged, indent=4), encoding="utf-8")
                        try:
                            os.chmod(state_dst, 0o600)
                        except OSError:
                            pass
                        sunshine_restored = True
                    # If snapshot has no pairing keys, leave new pod's sunshine_state.json untouched
                elif not state_dst.is_file() and has_pairing_data:
                    if src_data is not None:
                        cleaned_src = _deduplicate_sunshine_state(src_data)
                        state_dst.write_text(json.dumps(cleaned_src, indent=4), encoding="utf-8")
                    else:
                        shutil.copy2(state_src, state_dst)
                    try:
                        os.chmod(state_dst, 0o600)
                    except OSError:
                        pass
                    sunshine_restored = True
                elif not state_dst.is_file() and src_data is None:
                    shutil.copy2(state_src, state_dst)
                    try:
                        os.chmod(state_dst, 0o600)
                    except OSError:
                        pass
                    sunshine_restored = True
            creds_src = sun_src / "credentials"
            if creds_src.is_dir():
                creds_dst = sunshine_cfg_dir / "credentials"
                creds_dst.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(creds_dst, 0o700)
                except OSError:
                    pass
                shutil.copytree(creds_src, creds_dst, dirs_exist_ok=True)
                for root_dir, _dirs, files in os.walk(creds_dst):
                    for fname in files:
                        try:
                            os.chmod(os.path.join(root_dir, fname), 0o600)
                        except OSError:
                            pass
                sunshine_restored = True
            _chown_recursive(sunshine_cfg_dir, steam_user)
            if (
                sunshine_restored
                and steam_home is None
                and hasattr(os, "geteuid")
                and os.geteuid() == 0
            ):
                try:
                    run_cmd(
                        ["pkill", "-TERM", "-x", "sunshine"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                except Exception:
                    pass

        # 3. Restore extra paths & ensure gamer user ownership
        index_file = staging / "extra_paths" / "index.json"
        if index_file.is_file():
            entries = json.loads(index_file.read_text(encoding="utf-8"))
            for entry in entries:
                slot_path = staging / "extra_paths" / entry["slot"]
                target = Path(entry["target"])
                if not slot_path.exists():
                    continue
                if entry.get("kind") == "dir":
                    target.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(slot_path, target, dirs_exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(slot_path, target)
                _chown_recursive(target, steam_user)
                extra_restored += 1

    return HydrateResult(
        status="ok",
        sha256_verified=sha_ok,
        ludusavi_restored=ludusavi_restored,
        steam_config_restored=steam_cfg_restored,
        extra_paths_restored=extra_restored,
        warnings=warnings,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="runpod_now remote save agent")
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="Create a verified save snapshot archive")
    p_backup.add_argument("--output", required=True, help="Output .tar.gz path")
    p_backup.add_argument("--graceful-shutdown", action="store_true")
    p_backup.add_argument("--steam-wait-sec", type=int, default=90)
    p_backup.add_argument("--sync-steam-config", action="store_true")
    p_backup.add_argument("--steam-home", default=None)
    p_backup.add_argument("--extra-path", action="append", default=[])

    p_hydrate = sub.add_parser("hydrate", help="Restore saves from snapshot archive")
    p_hydrate.add_argument("--archive", required=True, help="Input .tar.gz path")
    p_hydrate.add_argument("--sha256", default=None)
    p_hydrate.add_argument("--sync-steam-config", action="store_true")
    p_hydrate.add_argument("--steam-home", default=None)

    args = parser.parse_args(argv)

    if args.command == "backup":
        res = create_backup_snapshot(
            Path(args.output),
            graceful_shutdown=args.graceful_shutdown,
            steam_wait_sec=args.steam_wait_sec,
            sync_steam_config=args.sync_steam_config,
            steam_home=Path(args.steam_home) if args.steam_home else None,
            extra_paths=[Path(p) for p in args.extra_path],
        )
        print(json.dumps(res.to_dict()))
        return 0

    if args.command == "hydrate":
        res = hydrate_from_snapshot(
            Path(args.archive),
            expected_sha256=args.sha256,
            sync_steam_config=args.sync_steam_config,
            steam_home=Path(args.steam_home) if args.steam_home else None,
        )
        print(json.dumps(res.to_dict()))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
