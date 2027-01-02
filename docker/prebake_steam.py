"""Install the current 64-bit Steam client into the image (runs as `gamer` during docker build).

Pass 1 lets Valve's 32-bit bootstrapper install its package, which already contains the 64-bit client
and runtime. Pass 2 starts that client, which updates itself to its own package, restarts and verifies
its files. Whether Steam's UI works is tested by smoke-test.sh, in the environment pods really have.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import steam_env

HOME = Path.home()
ROOT = HOME / ".local/share/Steam"
SHIM = HOME / ".local/share/runpod_now/steamrt"
LOG = Path("/tmp/prebake-steam.log")
STARTED = time.monotonic()
CHECK = ROOT / "ubuntu12_32/steam-runtime/amd64/usr/bin/steam-runtime-check-requirements"


def report(message: str) -> None:
    print(f"[{time.monotonic() - STARTED:5.0f}s] {message}", flush=True)


def report_bootstrap_progress(seen: list[int]) -> None:
    """Echo the updater's own milestones, so that a stuck build shows where it is stuck."""
    try:
        lines = (ROOT / "logs/bootstrap_log.txt").read_text(errors="replace").splitlines()
    except OSError:
        return
    for line in lines[seen[0] :]:
        if any(word in line for word in ("Complete", "Extracting", "Installing", "launching", "rror")):
            report(line)
    seen[0] = len(lines)


def steam_env_vars() -> dict[str, str]:
    runtime = Path("/tmp/prebake-runtime")
    runtime.mkdir(mode=0o700, exist_ok=True)
    return steam_env.steam_client_env(SHIM, {**os.environ, "DISPLAY": ":98", "XDG_RUNTIME_DIR": str(runtime)})


def start(env: dict[str, str]) -> subprocess.Popen[bytes]:
    with LOG.open("ab") as log:
        return subprocess.Popen(
            ["/usr/bin/steam", "-no-cef-sandbox", "-bigpicture"],
            env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )


def kill_steam() -> None:
    subprocess.run(["pkill", "-9", "-f", "share/Steam/|/usr/bin/steam|zenity"], check=False)
    time.sleep(1)


def bootstrap_installed() -> bool:
    return (
        (ROOT / "package/steam_client_ubuntu12.installed").is_file()
        and os.access(ROOT / "steamrt64/steam", os.X_OK)
        and steam_env.ensure_client_runtime_shim(ROOT, SHIM)
    )


def download_client() -> None:
    env = steam_env_vars()
    env.pop("STEAM_RUNTIME_STEAMRT")
    deadline = time.monotonic() + 240
    proc, seen = start(env), [0]
    while time.monotonic() < deadline:
        # The legacy bootstrapper refuses to run without user namespaces; this is its only check.
        if CHECK.exists() and steam_env.SHIM_MARKER not in CHECK.read_text(errors="replace")[:200]:
            CHECK.unlink()
            CHECK.write_text(f"#!/bin/sh\n# {steam_env.SHIM_MARKER}\nexit 0\n")
            CHECK.chmod(0o755)
        report_bootstrap_progress(seen)
        if bootstrap_installed():
            time.sleep(3)
            kill_steam()
            return
        if proc.poll() is not None:
            time.sleep(1)
            proc = start(env)
        time.sleep(0.5)
    raise SystemExit("Steam client download did not finish")


def update_client() -> None:
    steam_env.ensure_client_runtime_shim(ROOT, SHIM)
    bootstrap_log = ROOT / "logs/bootstrap_log.txt"
    first_pass = len(bootstrap_log.read_bytes())
    start(steam_env_vars())
    deadline, seen = time.monotonic() + 180, [0]
    while time.monotonic() < deadline:
        report_bootstrap_progress(seen)
        _, updated, restarted = bootstrap_log.read_bytes()[first_pass:].rpartition(b"Update complete")
        # The updated client restarts itself and then checks its own files.
        if updated and b"Verification complete" in restarted:
            if not (ROOT / "package/steam_client_steamrt64.installed").is_file():
                raise SystemExit("Steam updated itself to something other than the 64-bit client")
            kill_steam()
            return
        time.sleep(0.5)
    raise SystemExit("64-bit Steam client did not finish its update")


def clean() -> None:
    for pattern in ("package/*.zip*", "logs/*", "config/*", "appcache/httpcache", "ubuntu12_32/*.old", "dumps"):
        for path in ROOT.glob(pattern):
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    (HOME / ".steam/registry.vdf").unlink(missing_ok=True)


def main() -> None:
    xvfb = subprocess.Popen(["Xvfb", ":98", "-screen", "0", "1280x720x24"], stderr=subprocess.DEVNULL)
    time.sleep(2)
    try:
        download_client()
        report("bootstrap package installed")
        update_client()
        report("64-bit client updated and verified")
    except BaseException:
        for log in (LOG, ROOT / "logs/bootstrap_log.txt", ROOT / "logs/console-linux.txt"):
            if log.exists():
                print(f"--- {log}\n{log.read_text(errors='replace')[-4000:]}", file=sys.stderr)
        raise
    finally:
        kill_steam()
        xvfb.terminate()
    clean()


if __name__ == "__main__":
    main()
