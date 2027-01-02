"""Tests for macOS & Windows Moonlight executable discovery and CLI argument building."""

from __future__ import annotations

from pathlib import Path

from runpod_now.config import MoonlightConfig
from runpod_now.moonlight import build_moonlight_command, find_moonlight_executable


def test_find_moonlight_macos() -> None:
    expected = Path("/Applications/Moonlight.app/Contents/MacOS/Moonlight")
    found = find_moonlight_executable(
        system_name="Darwin",
        path_exists=lambda p: p == expected,
        which_fn=lambda _: None,
    )
    assert found == expected


def test_find_moonlight_windows(monkeypatch) -> None:
    monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
    expected = Path(r"C:\Program Files") / "Moonlight Game Streaming" / "Moonlight.exe"
    found = find_moonlight_executable(
        system_name="Windows",
        path_exists=lambda p: p == expected,
        which_fn=lambda _: None,
    )
    assert found == expected


def test_build_moonlight_stream_and_pair_commands() -> None:
    exe = Path("/Applications/Moonlight.app/Contents/MacOS/Moonlight")
    cfg = MoonlightConfig(width=2560, height=1440, fps=120, bitrate_kbps=40000, default_app="Steam")

    stream_cmd = build_moonlight_command(exe, "203.0.113.10", cfg)
    assert stream_cmd == [
        str(exe),
        "stream",
        "203.0.113.10",
        "Steam",
        "--resolution",
        "2560x1440",
        "--fps",
        "120",
        "--bitrate",
        "40000",
        "--display-mode",
        "fullscreen",
        "--video-codec",
        "HEVC",
        "--video-decoder",
        "hardware",
        "--audio-config",
        "stereo",
        "--vsync",
        "--no-frame-pacing",
        "--keep-awake",
    ]

    cfg.frame_pacing = True
    assert "--frame-pacing" in build_moonlight_command(exe, "203.0.113.10", cfg)

    pair_cmd = build_moonlight_command(exe, "203.0.113.10", cfg, pair_only=True)
    assert pair_cmd == [str(exe), "pair", "203.0.113.10"]
