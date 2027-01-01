"""Remote Idle & Safety Watchdog — runs inside the RunPod container (stdlib-only).

Prevents runaway GPU bills if the client disconnects, sleeps, or forgets to run `runpod-now down`:
- Monitors active Moonlight / Sunshine TCP control & UDP streaming sockets.
- Triggers graceful Steam shutdown (so Steam Cloud syncs) + local recovery snapshot.
- Calls RunPod GraphQL `podTerminate` API if self-termination is enabled.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from runpod_now.agent.save_agent import create_backup_snapshot

TCP_STREAM_PORTS = {47984, 47989, 47990, 48010}
UDP_STREAM_PORTS = {47998, 47999, 48000, 48010}
RUNPOD_GRAPHQL_URL = "https://api.runpod.io/graphql"


@dataclass
class WatchdogConfig:
    idle_timeout_sec: int = 15 * 60
    max_session_sec: int = 240 * 60
    poll_interval_sec: int = 30
    enable_self_terminate: bool = True
    runpod_api_key: str = ""
    runpod_pod_id: str = ""
    emergency_backup_path: Path = Path("/workspace/saves_staging/emergency_snapshot.tar.gz")

    @classmethod
    def from_env(cls) -> WatchdogConfig:
        return cls(
            idle_timeout_sec=int(os.environ.get("IDLE_TIMEOUT_MINUTES", "15")) * 60,
            max_session_sec=int(os.environ.get("MAX_SESSION_MINUTES", "240")) * 60,
            poll_interval_sec=int(os.environ.get("WATCHDOG_POLL_SEC", "30")),
            enable_self_terminate=os.environ.get("ENABLE_SELF_TERMINATE", "1") == "1",
            runpod_api_key=os.environ.get("RUNPOD_API_KEY", "").strip(),
            runpod_pod_id=os.environ.get("RUNPOD_POD_ID", "").strip(),
        )


def _line_matches_ports(line: str, ports: set[int]) -> bool:
    for port in ports:
        if f":{port} " in line or line.rstrip().endswith(f":{port}"):
            return True
    return False


def has_active_stream_connections(
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Detect active Moonlight RTSP/HTTPS TCP sessions or active UDP stream peers."""
    try:
        # 1. Established TCP control/RTSP sockets (48010 RTSP stays established during active Moonlight stream)
        tcp_res = run_cmd(
            ["ss", "-tnH", "state", "established"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if tcp_res.returncode == 0:
            for line in tcp_res.stdout.splitlines():
                if _line_matches_ports(line, TCP_STREAM_PORTS):
                    return True

        # 2. Connected UDP sockets or non-zero send/recv queue on Sunshine UDP stream ports
        udp_res = run_cmd(
            ["ss", "-unH"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if udp_res.returncode == 0:
            for line in udp_res.stdout.splitlines():
                if not _line_matches_ports(line, UDP_STREAM_PORTS):
                    continue
                parts = line.split()
                # ss -unH columns: State Recv-Q Send-Q Local_Address:Port Peer_Address:Port
                if len(parts) >= 5:
                    peer = parts[4]
                    if not peer.startswith("0.0.0.0:") and not peer.startswith("[::]:") and not peer.endswith(":*"):
                        return True
                    if parts[1] != "0" or parts[2] != "0":
                        return True
        return False
    except Exception:
        return False


def self_terminate_runpod_pod(api_key: str, pod_id: str) -> bool:
    """Call RunPod GraphQL podTerminate mutation using Python stdlib urllib."""
    if not api_key or not pod_id:
        return False
    payload = json.dumps(
        {
            "query": "mutation($input: PodTerminateInput!) { podTerminate(input: $input) }",
            "variables": {"input": {"podId": pod_id}},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        RUNPOD_GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


class IdleWatchdog:
    """Stateful idle and max-duration safety monitor."""

    def __init__(
        self,
        config: WatchdogConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        is_stream_active: Callable[[], bool] = has_active_stream_connections,
        on_backup: Callable[[Path], None] | None = None,
        on_terminate: Callable[[str, str], bool] = self_terminate_runpod_pod,
    ) -> None:
        self.config = config
        self.clock = clock
        self.is_stream_active = is_stream_active
        self.on_backup = on_backup or self._default_backup
        self.on_terminate = on_terminate
        now = self.clock()
        self.started_at = now
        self.last_active_at = now
        self.triggered_reason: str | None = None

    @staticmethod
    def _default_backup(path: Path) -> None:
        create_backup_snapshot(path, graceful_shutdown=True)

    def check_once(self) -> str | None:
        """Evaluate watchdog rules once. Returns shutdown reason if triggered, else None."""
        now = self.clock()
        if self.is_stream_active():
            self.last_active_at = now

        elapsed = now - self.started_at
        idle_for = now - self.last_active_at

        reason: str | None = None
        if elapsed >= self.config.max_session_sec:
            reason = f"max_session_exceeded ({int(elapsed)}s >= {self.config.max_session_sec}s)"
        elif idle_for >= self.config.idle_timeout_sec:
            reason = f"idle_timeout ({int(idle_for)}s >= {self.config.idle_timeout_sec}s)"

        if reason is not None:
            self.triggered_reason = reason
            self.on_backup(self.config.emergency_backup_path)
            if self.config.enable_self_terminate:
                self.on_terminate(self.config.runpod_api_key, self.config.runpod_pod_id)
        return reason

    def run_forever(self, sleep_fn: Callable[[float], None] = time.sleep) -> str:
        """Loop until shutdown condition triggers."""
        while True:
            reason = self.check_once()
            if reason is not None:
                return reason
            sleep_fn(self.config.poll_interval_sec)


def main() -> None:
    cfg = WatchdogConfig.from_env()
    watchdog = IdleWatchdog(cfg)
    reason = watchdog.run_forever()
    print(f"[runpod_now.watchdog] Triggered shutdown: {reason}", flush=True)


if __name__ == "__main__":
    main()
