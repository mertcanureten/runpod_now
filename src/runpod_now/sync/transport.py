"""Cross-platform SSH & SFTP transport using Paramiko (works on macOS & Windows)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import paramiko


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str


class RemoteTransport(Protocol):
    """Protocol for remote command execution and file transfer."""

    def wait_ready(self, timeout_sec: int = 300) -> None: ...
    def run(self, command: str, timeout_sec: int = 180) -> CommandResult: ...
    def upload_file(self, local_path: Path, remote_path: str) -> None: ...
    def download_file(self, remote_path: str, local_path: Path) -> None: ...
    def close(self) -> None: ...


class ParamikoTransport:
    """Thread-safe pure-Python SSH/SFTP transport requiring no external rsync/ssh binaries."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str = "root",
        private_key_path: Path | None = None,
        connect_timeout_sec: int = 15,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.private_key_path = private_key_path
        self.connect_timeout_sec = connect_timeout_sec
        self._client: paramiko.SSHClient | None = None
        self._lock = threading.RLock()

    def _connect(self) -> paramiko.SSHClient:
        if self._client is not None:
            transport = self._client.get_transport()
            if transport is not None and transport.is_active():
                return self._client
            self.close()

        client = paramiko.SSHClient()
        # Ephemeral pods rotate host keys on every launch; accept new ephemeral host key
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs: dict[str, object] = {
            "hostname": self.host,
            "port": self.port,
            "username": self.username,
            "timeout": self.connect_timeout_sec,
            "banner_timeout": self.connect_timeout_sec,
            "auth_timeout": self.connect_timeout_sec,
            "allow_agent": True,
            "look_for_keys": True,
        }
        if self.private_key_path is not None:
            kwargs["key_filename"] = str(self.private_key_path)
        try:
            client.connect(**kwargs)
        except paramiko.PasswordRequiredException:
            if "key_filename" not in kwargs:
                raise
            fallback_kwargs = {k: v for k, v in kwargs.items() if k != "key_filename"}
            client.connect(**fallback_kwargs)
        self._client = client
        return client

    def wait_ready(
        self,
        timeout_sec: int = 300,
        abort_check: Callable[[], str | None] | None = None,
    ) -> None:
        """Poll SSH until the container boots and accepts commands."""
        deadline = time.monotonic() + max(5, timeout_sec)
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                res = self.run("echo ready", timeout_sec=10)
                if res.exit_code == 0 and "ready" in res.stdout:
                    return
            except Exception as exc:
                last_err = exc
                self.close()
            if abort_check is not None:
                reason = abort_check()
                if reason:
                    self.close()
                    raise RuntimeError(reason)
            time.sleep(3.0)
        raise TimeoutError(
            f"SSH did not become ready on {self.host}:{self.port} within {timeout_sec}s: {last_err}"
        )

    def run(self, command: str, timeout_sec: int = 180) -> CommandResult:
        with self._lock:
            client = self._connect()
            stdin, stdout, stderr = client.exec_command(command, timeout=timeout_sec)
            try:
                stdin.close()
            except Exception:
                pass
            try:
                stdout.channel.shutdown_write()
            except Exception:
                pass
            try:
                out_text = stdout.read().decode("utf-8", errors="replace")
                err_text = stderr.read().decode("utf-8", errors="replace")
                exit_code = stdout.channel.recv_exit_status()
            finally:
                try:
                    stdout.channel.close()
                except Exception:
                    pass
            return CommandResult(exit_code=exit_code, stdout=out_text, stderr=err_text)

    def upload_file(self, local_path: Path, remote_path: str) -> None:
        with self._lock:
            client = self._connect()
            sftp = client.open_sftp()
            try:
                sftp.put(str(local_path), remote_path)
            finally:
                sftp.close()

    def download_file(self, remote_path: str, local_path: Path) -> None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            client = self._connect()
            sftp = client.open_sftp()
            try:
                sftp.get(remote_path, str(local_path))
            finally:
                sftp.close()

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                finally:
                    self._client = None
