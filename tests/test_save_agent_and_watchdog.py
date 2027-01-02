"""Tests for remote save_agent (Steam Cloud shutdown + backup/hydrate) and IdleWatchdog."""

from __future__ import annotations

import subprocess
from pathlib import Path

from runpod_now.agent.save_agent import (
    create_backup_snapshot,
    graceful_shutdown_steam,
    hydrate_from_snapshot,
    run_ludusavi_backup,
    run_ludusavi_restore,
)
from runpod_now.agent.watchdog import IdleWatchdog, WatchdogConfig
from runpod_now.sync.transport import ParamikoTransport


def test_graceful_shutdown_waits_for_steam_exit() -> None:
    calls: list[list[str]] = []
    pgrep_checks = {"count": 0}

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[0] == "pgrep":
            pgrep_checks["count"] += 1
            # Running for first 2 checks, exited on 3rd
            if pgrep_checks["count"] < 3:
                return subprocess.CompletedProcess(cmd, 0, stdout="12345 steam\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    ok = graceful_shutdown_steam(wait_sec=10, run_cmd=fake_run, sleep_fn=lambda _: None)
    assert ok is True
    assert any("steam" in " ".join(c) and "-shutdown" in " ".join(c) for c in calls)


def test_save_agent_backup_and_hydrate_roundtrip(tmp_path: Path) -> None:
    steam_src = tmp_path / "steam_pod1"
    (steam_src / "config").mkdir(parents=True)
    (steam_src / "config" / "loginusers.vdf").write_text('"users" { "1" {} }', encoding="utf-8")

    extra_save_dir = tmp_path / "game_save_dir"
    extra_save_dir.mkdir()
    (extra_save_dir / "hero.sav").write_bytes(b"gold=9999")

    archive = tmp_path / "snapshot.tar.gz"
    backup = create_backup_snapshot(
        archive,
        graceful_shutdown=False,
        sync_steam_config=True,
        steam_home=steam_src,
        extra_paths=[extra_save_dir],
    )
    assert backup.size_bytes > 0
    assert backup.file_count >= 3

    # Wipe extra save dir to simulate brand-new ephemeral pod
    (extra_save_dir / "hero.sav").unlink()
    steam_dst = tmp_path / "steam_pod2"

    hydrated = hydrate_from_snapshot(
        archive,
        expected_sha256=backup.sha256,
        sync_steam_config=True,
        steam_home=steam_dst,
    )
    assert hydrated.sha256_verified is True
    assert hydrated.steam_config_restored is True
    assert hydrated.extra_paths_restored == 1
    assert (steam_dst / "config" / "loginusers.vdf").read_text(encoding="utf-8") == '"users" { "1" {} }'
    assert (extra_save_dir / "hero.sav").read_bytes() == b"gold=9999"


def test_watchdog_triggers_backup_and_self_terminate_on_idle(tmp_path: Path) -> None:
    now = {"t": 1000.0}
    stream_active = {"v": True}
    events: list[str] = []

    cfg = WatchdogConfig(
        idle_timeout_sec=900,
        max_session_sec=14400,
        enable_self_terminate=True,
        runpod_api_key="rpa_secret",
        runpod_pod_id="pod_999",
        emergency_backup_path=tmp_path / "emergency.tar.gz",
    )

    wd = IdleWatchdog(
        cfg,
        clock=lambda: now["t"],
        is_stream_active=lambda: stream_active["v"],
        on_backup=lambda p: events.append(f"backup:{p.name}"),
        on_terminate=lambda key, pid: events.append(f"terminate:{pid}") or True,
    )

    # Stream active for 20 minutes -> no shutdown
    now["t"] += 1200
    assert wd.check_once() is None
    assert events == []

    # Client disconnects; 10 minutes idle -> still under 15m threshold
    stream_active["v"] = False
    now["t"] += 600
    assert wd.check_once() is None

    # 6 more minutes idle (total 16m >= 15m) -> backup + self-terminate!
    now["t"] += 360
    reason = wd.check_once()
    assert reason is not None and "idle_timeout" in reason
    assert events == ["backup:emergency.tar.gz", "terminate:pod_999"]


def test_ludusavi_uses_devnull_stdin_and_handles_timeout(tmp_path: Path, monkeypatch) -> None:
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/ludusavi" if name == "ludusavi" else None)
    recorded: list[dict[str, object]] = []

    def fake_timeout_run(cmd, **kwargs):
        recorded.append({"cmd": cmd, "stdin": kwargs.get("stdin"), "timeout": kwargs.get("timeout")})
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    backup_dir = tmp_path / "ludusavi_backup"
    games, b_warnings = run_ludusavi_backup(
        backup_dir,
        run_cmd=fake_timeout_run,
        steam_user=None,
        timeout_sec=12,
    )
    assert games == []
    assert any("timed out after 12s" in w for w in b_warnings)

    ok, r_warnings = run_ludusavi_restore(
        backup_dir,
        run_cmd=fake_timeout_run,
        steam_user=None,
        timeout_sec=15,
    )
    assert ok is False
    assert any("timed out after 15s" in w for w in r_warnings)

    assert len(recorded) == 2
    assert recorded[0]["stdin"] is subprocess.DEVNULL
    assert recorded[0]["timeout"] == 12
    assert recorded[1]["stdin"] is subprocess.DEVNULL
    assert recorded[1]["timeout"] == 15


def test_paramiko_transport_closes_stdin_and_shuts_down_write() -> None:
    events: list[str] = []

    class FakeChannel:
        def shutdown_write(self) -> None:
            events.append("shutdown_write")

        def recv_exit_status(self) -> int:
            events.append("recv_exit_status")
            return 0

        def close(self) -> None:
            events.append("channel_close")

    class FakeStdin:
        def close(self) -> None:
            events.append("stdin_close")

    class FakeStream:
        def __init__(self, data: bytes, channel: FakeChannel | None = None) -> None:
            self._data = data
            self.channel = channel

        def read(self) -> bytes:
            events.append("read")
            return self._data

    class FakeClient:
        def exec_command(self, _command: str, timeout: int = 180):
            events.append(f"exec:{timeout}")
            ch = FakeChannel()
            return FakeStdin(), FakeStream(b"ok", ch), FakeStream(b"")

    transport = ParamikoTransport(host="127.0.0.1", port=22)
    transport._connect = lambda: FakeClient()  # type: ignore[method-assign]
    res = transport.run("echo ok", timeout_sec=42)

    assert res.exit_code == 0
    assert res.stdout == "ok"
    assert events.index("stdin_close") < events.index("read")
    assert events.index("shutdown_write") < events.index("read")
    assert "channel_close" in events


def test_dockerfile_prewarms_ludusavi_manifest() -> None:
    dockerfile = (Path(__file__).resolve().parents[1] / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "ludusavi manifest update" in dockerfile
