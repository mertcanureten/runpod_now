"""Steam supervisor and one-click game launcher — runs inside the container (stdlib-only).

Owns the whole path from "user pressed Play" to "game is on screen":

    starting_steam -> awaiting_login -> queued -> downloading -> launching -> running

and publishes it as JSON in `STATUS_FILE`, so the desktop app can show real progress instead of a
blank stream. The daemon keeps Steam alive, restarting it if it crashes or the user quits it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from runpod_now.agent import steam_env

USER = "gamer"
STATE_DIR = Path("/tmp/runpod_now")
STATUS_FILE = STATE_DIR / "game_status.json"
REQUEST_FILE = STATE_DIR / "game_request.json"
STOP_FILE = STATE_DIR / "steam_stop"
LOCK_FILE = STATE_DIR / "game_agent.lock"
AGENT_LOG = STATE_DIR / "game_agent.log"
STEAM_LOG = STATE_DIR / "steam.log"

INSTALL_PROMPT_DELAY_SEC = 30.0
LAUNCH_RETRY_SEC = 45.0
MAX_LAUNCH_ATTEMPTS = 3
CRASH_WINDOW_SEC = 120.0
MAX_CRASHES_IN_WINDOW = 5


@dataclass
class GameStatus:
    stage: str = "starting_steam"
    app_id: int | None = None
    title: str = ""
    percent: float | None = None
    bytes_done: int = 0
    bytes_total: int = 0
    speed_bps: float = 0.0
    eta_sec: int | None = None
    logged_in: bool = False
    message: str = ""
    request_id: str = ""
    updated_at: float = 0.0


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any], mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def parse_login_state(log_text: str) -> bool | None:
    """Read the last session state from Steam's connection_log.txt (None when not mentioned)."""
    state: bool | None = None
    for line in log_text.splitlines():
        match = re.search(r"\[(Logged On|Logged Off|Logging On|Logging Off|Offline)\b[^\]]*\].*?\[U:1:(\d+)\]", line)
        if match:
            state = match.group(1) == "Logged On" and match.group(2) != "0"
    return state


def received_bytes(path: Path = Path("/proc/net/dev")) -> int:
    total = 0
    try:
        for line in path.read_text().splitlines()[2:]:
            name, _, rest = line.partition(":")
            if name.strip() != "lo" and rest.split():
                total += int(rest.split()[0])
    except (OSError, ValueError):
        pass
    return total


def _tail(path: Path, limit: int = 65536) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - limit))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


class SteamControl:
    """Everything that touches the real Steam process; replaced by a fake in tests."""

    def __init__(self, home: Path) -> None:
        self.root = home / ".local" / "share" / "Steam"
        self.steamapps = self.root / "steamapps"
        self.shim_dir = home / ".local" / "share" / "runpod_now" / "steamrt"
        self.proc: subprocess.Popen[bytes] | None = None

    def _pid(self) -> int | None:
        for pid, cmd in steam_env.iter_process_cmdlines():
            if re.match(r"\S*/steamrt64/steam( |$)", cmd) and "-child-update-ui" not in cmd:
                return pid
        return None

    def is_running(self) -> bool:
        return (self.proc is not None and self.proc.poll() is None) or self._pid() is not None

    def is_ui_ready(self) -> bool:
        return steam_env.steam_window_visible(steam_env.steam_client_env(self.shim_dir))

    def start(self) -> None:
        steam_env.ensure_client_runtime_shim(self.root, self.shim_dir)
        steam_env.skip_needless_client_update(self.root)
        # steam.sh opens this log itself once running; a fresh session must not read stale state.
        (self.root / "logs" / "connection_log.txt").unlink(missing_ok=True)
        log = STEAM_LOG.open("ab")
        self.proc = subprocess.Popen(
            ["/usr/bin/steam", "-bigpicture", "-no-cef-sandbox"],
            env=steam_env.steam_client_env(self.shim_dir),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        log.close()

    def send(self, *args: str) -> None:
        subprocess.run(
            ["/usr/bin/steam", *args],
            env=steam_env.steam_client_env(self.shim_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=20,
        )

    def stop(self, timeout_sec: float = 25.0) -> None:
        if not self.is_running():
            return
        try:
            self.send("-shutdown")
        except subprocess.SubprocessError:
            pass
        deadline = time.monotonic() + timeout_sec
        while self.is_running() and time.monotonic() < deadline:
            time.sleep(0.25)
        pid = self._pid()
        if pid is not None:
            os.kill(pid, signal.SIGKILL)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def logged_in(self) -> bool:
        return bool(parse_login_state(_tail(self.root / "logs" / "connection_log.txt")))

    def game_running(self, app_id: int) -> bool:
        needle = re.compile(rf"SteamLaunch AppId={app_id}( |$)")
        return any(needle.search(cmd) for _, cmd in steam_env.iter_process_cmdlines())

    def maintain(self) -> list[str]:
        return steam_env.patch_runtime_depots(self.steamapps)


class GameAgent:
    """State machine advanced once per second by `tick()`."""

    def __init__(
        self,
        steam: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
        rx_bytes: Callable[[], int] = received_bytes,
        log: Callable[[str], None] = lambda _m: None,
        request_file: Path = REQUEST_FILE,
        status_file: Path = STATUS_FILE,
        stop_file: Path = STOP_FILE,
    ) -> None:
        self.steam = steam
        self.clock = clock
        self.rx_bytes = rx_bytes
        self.log = log
        self.request_file = request_file
        self.status_file = status_file
        self.stop_file = stop_file
        self.status = GameStatus()
        self._starts: list[float] = []
        self._reset_game(None)

    def _reset_game(self, app_id: int | None) -> None:
        self._waiting_since: float | None = None
        self._prompted = False
        self._launches = 0
        self._last_launch = 0.0
        self._was_running = False
        self._rx_start: int | None = None
        self._samples: list[tuple[float, int]] = []
        self.status.app_id = app_id
        self.status.percent = None
        self.status.bytes_done = self.status.bytes_total = 0
        self.status.speed_bps, self.status.eta_sec = 0.0, None

    def _set(self, stage: str, message: str = "") -> None:
        if stage != self.status.stage:
            self.log(f"{self.status.stage} -> {stage} {message}".strip())
        self.status.stage, self.status.message = stage, message

    def _publish(self) -> None:
        self.status.updated_at = time.time()
        _write_json(self.status_file, asdict(self.status))

    def _accept_request(self) -> None:
        req = _read_json(self.request_file)
        rid = str(req.get("request_id") or "")
        if not rid or rid == self.status.request_id:
            return
        app_id = int(req.get("app_id") or 0) or None
        title = str(req.get("title") or "")
        self._reset_game(app_id)
        self.status.request_id, self.status.title = rid, title
        self.log(f"request {rid}: app={app_id} title={title!r}")
        if app_id is None:
            return
        state = steam_env.read_app_state(self.steam.steamapps, app_id)
        if self.steam.is_running() and steam_env.is_fully_installed(state):
            return
        # Steam reads manifests and tool mappings only at startup, and overwrites them on exit.
        self._set("starting_steam", "Steam hazırlanıyor")
        self._publish()
        self.steam.stop()
        steam_env.configure_compat_tools(self.steam.root, app_id)
        steam_env.queue_install(self.steam.steamapps, app_id, title)
        self._starts.clear()

    def _ensure_steam(self) -> bool:
        if self.steam.is_running():
            return True
        now = self.clock()
        self._starts = [t for t in self._starts if now - t < CRASH_WINDOW_SEC]
        if len(self._starts) >= MAX_CRASHES_IN_WINDOW:
            self._set("error", "Steam art arda kapandı; 'Steam'i yeniden başlat' ile tekrar deneyin.")
            return False
        self._starts.append(now)
        if not self.status.app_id:
            steam_env.configure_compat_tools(self.steam.root)
        self._set("starting_steam", "Steam açılıyor")
        self.steam.start()
        return False

    def _track_download(self, state: dict[str, str]) -> None:
        total = int(state.get("bytestodownload") or 0)
        written = int(state.get("bytesdownloaded") or 0)
        now, rx = self.clock(), self.rx_bytes()
        if self._rx_start is None:
            self._rx_start = rx
        # Steam flushes BytesDownloaded rarely; traffic since the start fills the gaps.
        done = max(written, min(rx - self._rx_start, int(total * 0.99)) if total else 0)
        self._samples = [(t, b) for t, b in self._samples if now - t <= 8.0] + [(now, rx)]
        (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
        speed = (b1 - b0) / (t1 - t0) if t1 > t0 else 0.0
        st = self.status
        st.bytes_done, st.bytes_total, st.speed_bps = done, total, speed
        st.percent = round(100.0 * done / total, 1) if total else None
        st.eta_sec = int((total - done) / speed) if total and speed > 1024 else None

    def _advance_game(self, app_id: int) -> None:
        if self.steam.game_running(app_id):
            self._was_running = True
            self._set("running", "Oyun çalışıyor")
            return
        if self._was_running:
            self._set("exited", "Oyun kapandı; Steam ekranından yeniden başlatabilirsiniz.")
            return

        now = self.clock()
        state = steam_env.read_app_state(self.steam.steamapps, app_id)
        if steam_env.is_fully_installed(state):
            self.status.percent = 100.0
            self.status.speed_bps, self.status.eta_sec = 0.0, None
            if self._launches == 0 or now - self._last_launch >= LAUNCH_RETRY_SEC:
                if self._launches >= MAX_LAUNCH_ATTEMPTS:
                    self._set("error", "Oyun başlatılamadı. Steam ekranındaki iletiyi kontrol edin.")
                    return
                self._launches += 1
                self._last_launch = now
                self.steam.send(f"steam://rungameid/{app_id}")
            self._set("launching", "Oyun başlatılıyor")
            return

        if int(state.get("bytestodownload") or 0) > 0:
            self._track_download(state)
            self._set("downloading", "Oyun indiriliyor")
            return

        if self._waiting_since is None:
            self._waiting_since = now
        if not self._prompted and now - self._waiting_since >= INSTALL_PROMPT_DELAY_SEC:
            # Steam ignored the queued manifest (e.g. licence not owned): show its own dialog.
            self._prompted = True
            self.steam.send(f"steam://install/{app_id}")
        if self._prompted:
            self._set("queued", "Steam kurulum onayı bekliyor; ekrandaki Yükle düğmesine basın.")
        else:
            self._set("queued", "İndirme sıraya alındı")

    def tick(self) -> None:
        if self.stop_file.exists():
            self._set("stopped", "Steam kapatıldı")
            self._publish()
            return
        self._accept_request()
        self.status.logged_in = False
        if self._ensure_steam():
            for depot in self.steam.maintain():
                self.log(f"container-free entry point installed for {depot}")
            self.status.logged_in = self.steam.logged_in()
            if not self.status.logged_in:
                if self.steam.is_ui_ready():
                    self._set("awaiting_login", "Steam mobil uygulamasıyla QR kodu okutun")
                else:
                    self._set("starting_steam", "Steam açılıyor")
            elif self.status.app_id:
                self._advance_game(self.status.app_id)
            else:
                self._set("ready", "Steam hazır")
        self._publish()


def run_daemon() -> int:
    import fcntl  # POSIX-only modules; the desktop test suite also imports this file on Windows
    import resource

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = LOCK_FILE.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # another daemon already supervises Steam

    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))

    def log(message: str) -> None:
        with AGENT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} {message}\n")

    agent = GameAgent(SteamControl(Path.home()), log=log)
    log("daemon started")
    while True:
        try:
            agent.tick()
        except Exception as exc:  # the supervisor must outlive any single failure
            log(f"tick failed: {type(exc).__name__}: {exc}")
        time.sleep(1.0)


def _spawn_daemon() -> None:
    cmd = [sys.executable, "-m", "runpod_now.agent.game_agent", "daemon"]
    env = dict(os.environ, PYTHONPATH="/opt/runpod_now")
    if os.geteuid() == 0:  # called over SSH by the orchestrator
        import pwd

        pw = pwd.getpwnam(USER)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        os.chown(STATE_DIR, pw.pw_uid, pw.pw_gid)
        cmd = ["setpriv", f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--init-groups", *cmd]
        # Never hand root's environment (RunPod API key, tunnel secrets) to Steam or a game.
        env = {
            "HOME": pw.pw_dir,
            "USER": USER,
            "LOGNAME": USER,
            "SHELL": "/bin/bash",
            "LANG": "en_US.UTF-8",
            "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/games",
            "PYTHONPATH": "/opt/runpod_now",
            "DISPLAY": os.environ.get("DISPLAY", ":99"),
            "XDG_RUNTIME_DIR": "/tmp/runtime-gamer",
        }
    log = (STATE_DIR / "daemon.out").open("ab") if STATE_DIR.exists() else subprocess.DEVNULL
    subprocess.Popen(
        cmd, env=env, cwd="/", stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="runpod_now Steam supervisor")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("daemon")
    sub.add_parser("ensure", help="start the supervisor if it is not running")
    sub.add_parser("status")
    p_req = sub.add_parser("request", help="install (if needed) and launch a Steam game")
    p_req.add_argument("--app-id", type=int, default=0)
    p_req.add_argument("--title", default="")
    args = parser.parse_args(argv)

    if args.command == "daemon":
        return run_daemon()
    if args.command == "status":
        print(json.dumps(_read_json(STATUS_FILE)))
        return 0
    if args.command == "request":
        _write_json(
            REQUEST_FILE,
            {
                "request_id": f"{time.time_ns():x}",
                "app_id": args.app_id,
                "title": args.title,
            },
        )
    STOP_FILE.unlink(missing_ok=True)
    _spawn_daemon()
    print(json.dumps({"ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
