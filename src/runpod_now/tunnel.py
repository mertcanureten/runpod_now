"""Built-in 1:1 TCP + UDP-over-SSH local stream tunnel for RunPod NAT & UDP limitations.

RunPod pods expose random external TCP ports (breaking Sunshine's advertised `<HttpsPort>47984`)
and drop raw UDP traffic (required by Moonlight video/audio/control on 47998-48002/48010).
`LocalStreamTunnel` binds Sunshine's exact default ports on `127.0.0.1` and relays:
- TCP `47984, 47989, 47990, 48010` via SSH `direct-tcpip` channels
- UDP `47998, 47999, 48000, 48002, 48010` via a length-prefixed binary relay over SSH exec
"""

from __future__ import annotations

import selectors
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Callable

import paramiko

from runpod_now.config import AppConfig
from runpod_now.models import PodInfo

SUNSHINE_TCP_PORTS: tuple[int, ...] = (47984, 47989, 47990, 48010)
SUNSHINE_UDP_PORTS: tuple[int, ...] = (47998, 47999, 48000, 48002, 48010)
UDP_HEADER_STRUCT = struct.Struct("!HH")
UDP_SOCKET_BUF_BYTES = 2 * 1024 * 1024

_REMOTE_UDP_RELAY_SCRIPT = """
import selectors, socket, struct, sys

PORTS = (47998, 47999, 48000, 48002, 48010)
HDR = struct.Struct('!HH')
BUF = 2 * 1024 * 1024

sel = selectors.DefaultSelector()
socks = {}
port_by_fd = {}
for p in PORTS:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, BUF)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, BUF)
    except OSError:
        pass
    s.connect(('127.0.0.1', p))
    s.setblocking(False)
    socks[p] = s
    port_by_fd[s.fileno()] = p
    sel.register(s, selectors.EVENT_READ, data=('udp', p))

stdin_fd = sys.stdin.buffer.fileno()
stdout = sys.stdout.buffer
inbuf = bytearray()
import os
os.set_blocking(stdin_fd, False)
sel.register(stdin_fd, selectors.EVENT_READ, data=('stdin', 0))

def write_all(data):
    mv = memoryview(data)
    while mv:
        n = stdout.write(mv)
        if n is None:
            continue
        mv = mv[n:]
    stdout.flush()

try:
    while True:
        for key, _ in sel.select(timeout=1.0):
            kind, port = key.data
            if kind == 'udp':
                sock = key.fileobj
                while True:
                    try:
                        payload = sock.recv(65535)
                    except (BlockingIOError, ConnectionRefusedError, OSError):
                        break
                    if not payload:
                        break
                    write_all(HDR.pack(port, len(payload)) + payload)
            else:
                try:
                    chunk = os.read(stdin_fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise SystemExit(0)
                inbuf.extend(chunk)
                while len(inbuf) >= HDR.size:
                    p, ln = HDR.unpack_from(inbuf, 0)
                    if len(inbuf) < HDR.size + ln:
                        break
                    payload = bytes(inbuf[HDR.size:HDR.size + ln])
                    del inbuf[:HDR.size + ln]
                    dst = socks.get(p)
                    if dst is not None:
                        try:
                            dst.send(payload)
                        except OSError:
                            pass
finally:
    for s in socks.values():
        try:
            s.close()
        except OSError:
            pass
"""


def pack_udp_frame(port: int, payload: bytes) -> bytes:
    """Pack a single UDP datagram into a `!HH` (port, length) framed byte sequence."""
    if not (0 <= port <= 65535):
        raise ValueError(f"Invalid UDP port: {port}")
    if len(payload) > 65535:
        raise ValueError(f"UDP payload too large: {len(payload)}")
    return UDP_HEADER_STRUCT.pack(port, len(payload)) + payload


def read_udp_frame(read_exact_fn: Callable[[int], bytes | None]) -> tuple[int, bytes] | None:
    """Read a single `!HH` framed UDP datagram using `read_exact_fn`. Returns None on EOF."""
    header = read_exact_fn(UDP_HEADER_STRUCT.size)
    if header is None or len(header) < UDP_HEADER_STRUCT.size:
        return None
    port, length = UDP_HEADER_STRUCT.unpack(header)
    if length == 0:
        return port, b""
    payload = read_exact_fn(length)
    if payload is None or len(payload) < length:
        return None
    return port, payload


class LocalStreamTunnel:
    """Manages a dedicated SSH tunnel exposing Sunshine TCP + UDP ports on `127.0.0.1`."""

    def __init__(
        self,
        *,
        ssh_host: str,
        ssh_port: int,
        ssh_user: str,
        ssh_private_key: Path | None = None,
        pod_id: str,
        bind_host: str = "127.0.0.1",
        log_fn: Callable[[str], None] = lambda _msg: None,
    ) -> None:
        self.ssh_host = ssh_host
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_private_key = ssh_private_key
        self.pod_id = pod_id
        self.bind_host = bind_host
        self.log = log_fn

        self._stop_event = threading.Event()
        self._client: paramiko.SSHClient | None = None
        self._udp_channel: paramiko.Channel | None = None
        self._udp_send_lock = threading.Lock()
        self._tcp_servers: list[socket.socket] = []
        self._udp_sockets: dict[int, socket.socket] = {}
        self._udp_last_peer: dict[int, tuple[str, int]] = {}
        self._threads: list[threading.Thread] = []
        self._started = False

    @property
    def moonlight_host(self) -> str:
        return self.bind_host

    @property
    def sunshine_web_url(self) -> str:
        return f"https://{self.bind_host}:47990"

    def is_running(self) -> bool:
        if not self._started or self._stop_event.is_set() or self._client is None:
            return False
        transport = self._client.get_transport()
        return transport is not None and transport.is_active()

    def start(self) -> None:
        if self._started:
            return
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        connect_kwargs: dict[str, object] = {
            "hostname": self.ssh_host,
            "port": self.ssh_port,
            "username": self.ssh_user,
            "timeout": 15,
            "banner_timeout": 15,
            "auth_timeout": 15,
            "allow_agent": True,
            "look_for_keys": True,
        }
        if self.ssh_private_key is not None:
            connect_kwargs["key_filename"] = str(self.ssh_private_key)
        try:
            client.connect(**connect_kwargs)
        except paramiko.PasswordRequiredException:
            if "key_filename" not in connect_kwargs:
                client.close()
                raise
            # Encrypted private key on disk: retry via ssh-agent without direct key_filename
            fallback_kwargs = dict(connect_kwargs)
            fallback_kwargs.pop("key_filename", None)
            client.connect(**fallback_kwargs)
        transport = client.get_transport()
        if transport is None:
            client.close()
            raise RuntimeError("SSH transport could not be initialized for stream tunnel")
        transport.set_keepalive(15)
        raw_sock = transport.sock
        if raw_sock is not None:
            try:
                raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        self._client = client

        try:
            self._start_tcp_forwarders(transport)
            self._start_udp_relay(transport)
        except Exception:
            self.stop()
            raise

        self._started = True
        self.log(
            f"Yerel 1:1 akış tüneli hazır ({self.bind_host}:47984/47989/47990/48010 + UDP-over-SSH)."
        )

    def _start_tcp_forwarders(self, transport: paramiko.Transport) -> None:
        for port in SUNSHINE_TCP_PORTS:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                srv.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            srv.bind((self.bind_host, port))
            srv.listen(32)
            srv.settimeout(1.0)
            self._tcp_servers.append(srv)
            t = threading.Thread(
                target=self._accept_tcp_loop,
                args=(srv, transport, port),
                name=f"rn-tcp-fwd-{port}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)

    def _accept_tcp_loop(
        self,
        srv: socket.socket,
        transport: paramiko.Transport,
        target_port: int,
    ) -> None:
        while not self._stop_event.is_set():
            try:
                client_sock, peer_addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            t = threading.Thread(
                target=self._bridge_tcp_conn,
                args=(client_sock, peer_addr, transport, target_port),
                name=f"rn-tcp-conn-{target_port}",
                daemon=True,
            )
            t.start()

    def _bridge_tcp_conn(
        self,
        client_sock: socket.socket,
        peer_addr: tuple[str, int],
        transport: paramiko.Transport,
        target_port: int,
    ) -> None:
        chan: paramiko.Channel | None = None
        sel = selectors.DefaultSelector()
        try:
            chan = transport.open_channel(
                "direct-tcpip",
                ("127.0.0.1", target_port),
                peer_addr,
                timeout=10,
            )
            if chan is None:
                return
            sel.register(client_sock, selectors.EVENT_READ, data="local")
            sel.register(chan, selectors.EVENT_READ, data="remote")
            while not self._stop_event.is_set():
                events = sel.select(timeout=1.0)
                if not events:
                    if not transport.is_active():
                        break
                    continue
                for key, _ in events:
                    if key.data == "local":
                        data = client_sock.recv(32768)
                        if not data:
                            return
                        chan.sendall(data)
                    else:
                        data = chan.recv(32768)
                        if not data:
                            return
                        client_sock.sendall(data)
        except Exception:
            pass
        finally:
            sel.close()
            if chan is not None:
                try:
                    chan.close()
                except Exception:
                    pass
            try:
                client_sock.close()
            except OSError:
                pass

    def _start_udp_relay(self, transport: paramiko.Transport) -> None:
        for port in SUNSHINE_UDP_PORTS:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, UDP_SOCKET_BUF_BYTES)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, UDP_SOCKET_BUF_BYTES)
            except OSError:
                pass
            sock.bind((self.bind_host, port))
            sock.settimeout(0.5)
            self._udp_sockets[port] = sock

        chan = transport.open_session()
        chan.exec_command(f"python3 -u -c {_shell_quote(_REMOTE_UDP_RELAY_SCRIPT)}")
        self._udp_channel = chan

        for port, sock in self._udp_sockets.items():
            t = threading.Thread(
                target=self._udp_local_to_ssh_loop,
                args=(port, sock, chan),
                name=f"rn-udp-up-{port}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)

        t_down = threading.Thread(
            target=self._udp_ssh_to_local_loop,
            args=(chan,),
            name="rn-udp-down",
            daemon=True,
        )
        t_down.start()
        self._threads.append(t_down)

    def _udp_local_to_ssh_loop(
        self,
        port: int,
        sock: socket.socket,
        chan: paramiko.Channel,
    ) -> None:
        while not self._stop_event.is_set() and not chan.closed:
            try:
                payload, peer = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            if not payload:
                continue
            self._udp_last_peer[port] = peer
            try:
                frame = pack_udp_frame(port, payload)
                with self._udp_send_lock:
                    chan.sendall(frame)
            except Exception:
                break

    def _udp_ssh_to_local_loop(self, chan: paramiko.Channel) -> None:
        inbuf = bytearray()

        def read_exact(n: int) -> bytes | None:
            while len(inbuf) < n and not self._stop_event.is_set():
                try:
                    chunk = chan.recv(65536)
                except socket.timeout:
                    continue
                except Exception:
                    return None
                if not chunk:
                    return None
                inbuf.extend(chunk)
            if len(inbuf) < n:
                return None
            out = bytes(inbuf[:n])
            del inbuf[:n]
            return out

        chan.settimeout(0.5)
        while not self._stop_event.is_set() and not chan.closed:
            frame = read_udp_frame(read_exact)
            if frame is None:
                break
            port, payload = frame
            sock = self._udp_sockets.get(port)
            peer = self._udp_last_peer.get(port)
            if sock is not None and peer is not None and payload:
                try:
                    sock.sendto(payload, peer)
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop_event.set()
        for srv in self._tcp_servers:
            try:
                srv.close()
            except OSError:
                pass
        self._tcp_servers.clear()
        for sock in self._udp_sockets.values():
            try:
                sock.close()
            except OSError:
                pass
        self._udp_sockets.clear()
        if self._udp_channel is not None:
            try:
                self._udp_channel.close()
            except Exception:
                pass
            self._udp_channel = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
        for t in self._threads:
            t.join(timeout=0.5)
        self._threads.clear()
        self._started = False


def _shell_quote(text: str) -> str:
    import shlex

    return shlex.quote(text)


_TUNNEL_LOCK = threading.RLock()
_ACTIVE_TUNNEL: LocalStreamTunnel | None = None


def get_active_tunnel(pod_id: str | None = None) -> LocalStreamTunnel | None:
    """Return the active running tunnel (optionally matching `pod_id`)."""
    with _TUNNEL_LOCK:
        if _ACTIVE_TUNNEL is None or not _ACTIVE_TUNNEL.is_running():
            return None
        if pod_id is not None and _ACTIVE_TUNNEL.pod_id != pod_id:
            return None
        return _ACTIVE_TUNNEL


def stop_active_tunnel() -> None:
    """Stop and clear the module-level active tunnel if running."""
    global _ACTIVE_TUNNEL
    with _TUNNEL_LOCK:
        tunnel = _ACTIVE_TUNNEL
        _ACTIVE_TUNNEL = None
    if tunnel is not None:
        tunnel.stop()


def ensure_tunnel_for_pod(
    pod: PodInfo,
    cfg: AppConfig,
    *,
    log_fn: Callable[[str], None] = lambda _msg: None,
) -> LocalStreamTunnel | None:
    """Ensure a 1:1 local SSH tunnel is running for `pod` (skipped when Tailscale is active)."""
    global _ACTIVE_TUNNEL
    if pod.tailscale_ip:
        return None
    if not pod.public_ip or not pod.ssh_port:
        return None
    priv_key = cfg.ssh.resolve_private_key()

    with _TUNNEL_LOCK:
        if _ACTIVE_TUNNEL is not None and _ACTIVE_TUNNEL.is_running() and _ACTIVE_TUNNEL.pod_id == pod.pod_id:
            return _ACTIVE_TUNNEL
        old = _ACTIVE_TUNNEL
        _ACTIVE_TUNNEL = None

    if old is not None:
        old.stop()

    tunnel = LocalStreamTunnel(
        ssh_host=pod.public_ip,
        ssh_port=pod.ssh_port,
        ssh_user=cfg.ssh.username,
        ssh_private_key=priv_key,
        pod_id=pod.pod_id,
        log_fn=log_fn,
    )
    tunnel.start()
    with _TUNNEL_LOCK:
        _ACTIVE_TUNNEL = tunnel
    # Small pause so listeners accept immediately after return
    time.sleep(0.05)
    return tunnel
