"""Tests for the in-pod Steam environment and the install/launch state machine."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from runpod_now.agent import steam_env
from runpod_now.agent.game_agent import (
    INSTALL_PROMPT_DELAY_SEC,
    LAUNCH_RETRY_SEC,
    MAX_CRASHES_IN_WINDOW,
    MAX_LAUNCH_ATTEMPTS,
    GameAgent,
    parse_login_state,
)

APP = 1091500
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs only inside the Linux pod")


class FakeSteam:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.steamapps = root / "steamapps"
        self.running = False
        self.ui = True
        self.login = False
        self.game = False
        self.starts = 0
        self.stops = 0
        self.sent: list[str] = []

    def is_running(self) -> bool:
        return self.running

    def is_ui_ready(self) -> bool:
        return self.ui

    def start(self) -> None:
        self.starts += 1
        self.running = True

    def stop(self) -> None:
        self.stops += 1
        self.running = False

    def send(self, *args: str) -> None:
        self.sent += args

    def logged_in(self) -> bool:
        return self.login

    def game_running(self, _app_id: int) -> bool:
        return self.game

    def maintain(self) -> list[str]:
        return []


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.now, self.rx = 0.0, 0
        self.steam = FakeSteam(tmp_path / "Steam")
        self.request_file = tmp_path / "request.json"
        self.status_file = tmp_path / "status.json"
        self.stop_file = tmp_path / "stop"
        self.agent = GameAgent(
            self.steam,
            clock=lambda: self.now,
            rx_bytes=lambda: self.rx,
            request_file=self.request_file,
            status_file=self.status_file,
            stop_file=self.stop_file,
        )

    def request(self, app_id: int, title: str = "Cyberpunk 2077", request_id: str = "r1") -> None:
        self.request_file.write_text(json.dumps({"request_id": request_id, "app_id": app_id, "title": title}))

    def tick(self, seconds: float = 1.0) -> dict:
        self.now += seconds
        self.agent.tick()
        return json.loads(self.status_file.read_text())

    def write_manifest(self, flags: int, **extra: int) -> None:
        state = {"appid": str(APP), "StateFlags": str(flags), **{k: str(v) for k, v in extra.items()}}
        path = steam_env.manifest_path(self.steam.steamapps, APP)
        path.write_text(steam_env.vdf_dumps({"AppState": state}))


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_one_click_flow_from_login_to_running_game(h: Harness) -> None:
    h.request(APP)
    assert h.tick()["stage"] == "starting_steam"
    assert h.steam.starts == 1

    # The game was queued and mapped to Proton before Steam read its configuration.
    state = steam_env.read_app_state(h.steam.steamapps, APP)
    assert state["stateflags"] == "1026"
    config = steam_env.read_vdf(h.steam.root / "config" / "config.vdf")
    mapping = config["InstallConfigStore"]["Software"]["Valve"]["Steam"]["CompatToolMapping"]
    assert mapping["0"]["name"] == mapping[str(APP)]["name"] == steam_env.COMPAT_TOOL_NAME

    status = h.tick()
    assert status["stage"] == "awaiting_login" and not status["logged_in"]

    h.steam.login = True
    assert h.tick()["stage"] == "queued"

    h.write_manifest(1026, BytesToDownload=1000_000_000, BytesDownloaded=0)
    h.tick()
    h.rx = 250_000_000
    status = h.tick(5.0)
    assert status["stage"] == "downloading"
    assert status["percent"] == 25.0
    assert status["speed_bps"] == pytest.approx(50_000_000)
    assert status["eta_sec"] == 15

    h.write_manifest(4)
    assert h.tick()["stage"] == "launching"
    assert h.steam.sent == [f"steam://rungameid/{APP}"]

    h.steam.game = True
    assert h.tick()["stage"] == "running"
    h.steam.game = False
    assert h.tick()["stage"] == "exited"
    assert h.steam.sent == [f"steam://rungameid/{APP}"]  # quitting the game must not relaunch it


def test_install_dialog_is_opened_when_steam_ignores_the_queue(h: Harness) -> None:
    h.steam.login = True
    h.request(APP)
    h.tick()
    h.tick()
    assert h.steam.sent == []
    status = h.tick(INSTALL_PROMPT_DELAY_SEC)
    assert h.steam.sent == [f"steam://install/{APP}"]
    assert "Yükle" in status["message"]
    h.tick(60)
    assert len(h.steam.sent) == 1


def test_launch_is_retried_then_reported(h: Harness) -> None:
    h.steam.login = h.steam.running = True
    h.steam.steamapps.mkdir(parents=True)
    h.write_manifest(4)
    h.request(APP)
    for _ in range(MAX_LAUNCH_ATTEMPTS):
        assert h.tick(LAUNCH_RETRY_SEC)["stage"] == "launching"
    assert h.tick(LAUNCH_RETRY_SEC)["stage"] == "error"
    assert len(h.steam.sent) == MAX_LAUNCH_ATTEMPTS
    assert h.steam.stops == 0  # an installed game starts without restarting Steam


def test_steam_is_restarted_after_a_crash_but_not_in_a_loop(h: Harness) -> None:
    for _ in range(MAX_CRASHES_IN_WINDOW):
        h.tick()
        h.steam.running = False
    status = h.tick()
    assert status["stage"] == "error"
    assert h.steam.starts == MAX_CRASHES_IN_WINDOW


def test_shutdown_request_keeps_steam_closed(h: Harness) -> None:
    h.stop_file.touch()
    assert h.tick()["stage"] == "stopped"
    assert h.steam.starts == 0


def test_login_state_follows_the_last_connection_log_entry() -> None:
    logged_on = "[2027-01-02 12:00:00] [Logged On, 4, 0] [U:1:12345] RecvMsgClientLogOnResponse()\n"
    logged_off = "[2027-01-02 12:01:00] [Logged Off, 0, 0] [U:1:0] Disconnected\n"
    assert parse_login_state("") is None
    assert parse_login_state(logged_on) is True
    assert parse_login_state(logged_on + logged_off) is False
    assert parse_login_state(logged_off + logged_on) is True


def test_vdf_round_trip_preserves_nesting_and_escapes() -> None:
    data = {"Root": {"path": 'C:\\Games\\"X"', "Child": {"k": "", "empty": {}}}}
    assert steam_env.vdf_loads(steam_env.vdf_dumps(data)) == data
    with pytest.raises(ValueError):
        steam_env.vdf_loads('"a" {')


def test_compat_mapping_keeps_user_settings_and_native_anticheat_games(tmp_path: Path) -> None:
    config = tmp_path / "config" / "config.vdf"
    config.parent.mkdir()
    config.write_text('"InstallConfigStore" { "Software" { "valve" { "Steam" { "Accounts" { "me" { "SteamID" "1" } } } } } }')
    steam_env.configure_compat_tools(tmp_path, 730)
    steam = steam_env.read_vdf(config)["InstallConfigStore"]["Software"]["valve"]["Steam"]
    assert steam["Accounts"]["me"]["SteamID"] == "1"
    assert "730" not in steam["CompatToolMapping"]
    assert steam["CompatToolMapping"]["0"]["name"] == steam_env.COMPAT_TOOL_NAME


@posix_only
def test_client_shim_and_runtime_depots_run_commands_without_a_container(tmp_path: Path) -> None:
    root, shim = tmp_path / "Steam", tmp_path / "shim"
    assert steam_env.ensure_client_runtime_shim(root, shim) is False  # client not downloaded yet

    runtime = root / "steamrt64/pv-runtime/steam-runtime-steamrt"
    tools = runtime / steam_env.TOOLS_SUBDIR
    for directory in (runtime / "bin", runtime / "pressure-vessel/bin", tools):
        directory.mkdir(parents=True)
    (runtime / "bin/steam-runtime-check-requirements").write_text("#!/bin/sh\nexit 71\n")
    (runtime / "bin/other-tool").write_text("")
    (tools / "srt-client-container").write_text('#!/bin/sh\necho "$@"\n')
    (tools / "srt-client-container").chmod(0o755)

    assert steam_env.ensure_client_runtime_shim(root, shim) is True
    assert steam_env.ensure_client_runtime_shim(root, shim) is True  # idempotent
    assert subprocess.run([shim / "bin/steam-runtime-check-requirements"]).returncode == 0
    assert os.readlink(shim / "bin/other-tool") == str(runtime / "bin/other-tool")
    out = subprocess.run(
        [shim / steam_env.TOOLS_SUBDIR / "srt-client-container", "steam"], capture_output=True, text=True
    )
    assert out.stdout.strip() == f"--pv-entry-point={shim}/run steam"
    out = subprocess.run([shim / "run", "--verb=run", "--", "echo", "--kept"], capture_output=True, text=True)
    assert out.stdout.strip() == "--kept"

    depot = tmp_path / "steamapps/common/SteamLinuxRuntime_sniper"
    libs = depot / "sniper_platform_3.0/files/lib/x86_64-linux-gnu"
    libs.mkdir(parents=True)
    (libs / "libonly_in_runtime.so.1").write_text("")
    (libs / "libc.so.6").write_text("")
    (depot / "_v2-entry-point").write_text("#!/bin/sh\nexec bwrap\n")
    assert steam_env.patch_runtime_depots(tmp_path / "steamapps", host_libs=set) == [depot.name]
    assert steam_env.patch_runtime_depots(tmp_path / "steamapps", host_libs=set) == []
    out = subprocess.run(
        [depot / "_v2-entry-point", "--verb=waitforexitandrun", "--", "sh", "-c", "echo $LD_LIBRARY_PATH; ls $LD_LIBRARY_PATH"],
        capture_output=True, text=True, env={"PATH": os.environ["PATH"]},
    )
    assert out.stdout.split() == [str(depot / ".runpod_now/x86_64"), "libonly_in_runtime.so.1"]


# Captured on a RunPod pod while Steam's login screen was on display.
HELPER_WINDOWS = """
     0x2a00003 "steamwebhelper": ("steamwebhelper" "Steamwebhelper")  200x200+0+0  +0+0
     0x2a00001 "steamwebhelper": ("steamwebhelper" "Steamwebhelper")  10x10+10+10  +10+10
"""
LOGIN_WINDOW = """        0x3a00033 "Steam Big Picture Mode": ("steamwebhelper" "steam")  1920x1080+0+0  +0+0
"""


@pytest.mark.parametrize(
    ("tree", "map_state", "expected"),
    [
        (HELPER_WINDOWS + LOGIN_WINDOW, "IsViewable", True),
        (HELPER_WINDOWS + LOGIN_WINDOW, "IsUnMapped", False),
        (HELPER_WINDOWS, "IsViewable", False),
        ("", "", False),
    ],
)
def test_steam_ui_is_ready_only_when_its_window_is_on_screen(tree: str, map_state: str, expected: bool) -> None:
    def fake_xwininfo(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        out = tree if "-tree" in cmd else f"  Map State: {map_state}\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    assert steam_env.steam_window_visible({"DISPLAY": ":99"}, fake_xwininfo) is expected


def test_steam_ui_check_survives_a_dead_x_server() -> None:
    def hangs(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 5)

    assert steam_env.steam_window_visible({}, hangs) is False


@pytest.mark.parametrize(
    ("latest", "skipped"),
    [('"version" "100"', True), ('"version" "101"', False), ("<html>captive portal</html>", True), (None, True)],
)
def test_client_update_is_skipped_only_when_steam_is_current(tmp_path: Path, latest: str | None, skipped: bool) -> None:
    def fetch() -> str:
        if latest is None:
            raise OSError("offline")
        return latest

    (tmp_path / "package").mkdir()
    (tmp_path / "package/steam_client_steamrt64.manifest").write_text('"steamrt64"\n{\n\t"version"\t\t"100"\n}')
    (tmp_path / "steam.cfg").write_text("stale")
    assert steam_env.skip_needless_client_update(tmp_path, fetch) is skipped
    config = tmp_path / "steam.cfg"
    assert ("BootStrapperInhibitAll=enable" in config.read_text()) if skipped else not config.exists()


def test_client_update_runs_when_no_client_is_installed(tmp_path: Path) -> None:
    assert steam_env.skip_needless_client_update(tmp_path, lambda: '"version" "100"') is False
