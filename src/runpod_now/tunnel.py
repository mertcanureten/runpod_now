"""Local 1:1 stream tunnel for RunPod's NAT and missing UDP support.

RunPod pods expose random external TCP ports (breaking Sunshine's advertised `<HttpsPort>47984`)
and forward no UDP at all (required by Moonlight video/audio/control on 47998-48002/48010).
`LocalStreamTunnel` binds Sunshine's exact default ports on `127.0.0.1` and carries:
- TCP `47984, 47989, 47990, 48010` via SSH `direct-tcpip` channels
- UDP `47998, 47999, 48000, 48002, 48010` via `runpod_now.agent.stream_relay`, over many parallel TCP
  connections to the pod's public relay port (or over SSH when that port is not reachable)

Lost connections are redialled in the background, so a short network outage does not end the game.
"""

from __future__ import annotations

import json
import queue
import secrets
import selectors
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

import paramiko

from runpod_now.agent.stream_relay import (
    RELAY_PORT,
    RELAY_UDP_PORTS,
    SESSION_ID_BYTES,
    Link,
    LinkPool,
    client_handshake,
    create_wakeup_pair,
    enlarge_udp_buffers,
    tune_tcp_socket,
)
from runpod_now.config import AppConfig
from runpod_now.models import PodInfo

SUNSHINE_TCP_PORTS: tuple[int, ...] = (47984, 47989, 47990, 48010)
SUNSHINE_UDP_PORTS: tuple[int, ...] = RELAY_UDP_PORTS
DIRECT_LINKS = 16
SSH_LINKS = 2
RELAY_ENSURE_COMMAND = "PYTHONPATH=/opt/runpod_now python3 -m runpod_now.agent.stream_relay ensure </dev/null"


class UdpRelayClient:
    """Desktop side of the relay: Moonlight's UDP sockets on loopback <-> links to the pod."""

    def __init__(
        self,
        dial: Callable[[], Any],
        *,
        link_count: int,
        bind_host: str = "127.0.0.1",
        ports: tuple[int, ...] = SUNSHINE_UDP_PORTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dial = dial
        self._link_count = link_count
        self._clock = clock
        self._pool = LinkPool()
        self._stop = threading.Event()
        self._ready: queue.Queue[Any] = queue.Queue()
        self._links_lock = threading.Lock()  # a link moving from `_ready` to the pool must be counted once
        self._wake_r, self._wake_w = create_wakeup_pair()
        self._sel = selectors.DefaultSelector()
        self._sel.register(self._wake_r, selectors.EVENT_READ, ("wake", None))
        self._udp: dict[int, socket.socket] = {}
        self._peer: dict[int, tuple[str, int]] = {}
        self._flow: dict[int, int] = {}
        self._threads: list[threading.Thread] = []
        try:
            for port in ports:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self._udp[port] = sock
                enlarge_udp_buffers(sock)
                sock.bind((bind_host, port))
                sock.setblocking(False)
                self._sel.register(sock, selectors.EVENT_READ, ("udp", port))
        except OSError:
            self._close_sockets()
            raise

    @property
    def rtt_ms(self) -> float | None:
        return self._pool.rtt_ms

    @property
    def active_links(self) -> int:
        return len(self._pool.links)

    def start(self) -> None:
        """Connect the first link (raising if the relay is unusable), then the rest in parallel."""
        self._ready.put(self._dial())
        for target, name in ((self._run, "rn-udp-relay"), (self._keep_links, "rn-udp-dialer")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        self._wake()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads.clear()
        self._close_sockets()

    def _wake(self) -> None:
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass

    def _close_sockets(self) -> None:
        for link in self._pool.links:
            link.close()
        for sock in (*self._udp.values(), self._wake_r, self._wake_w):
            sock.close()
        self._sel.close()

    def _keep_links(self) -> None:
        def dial_one() -> None:
            try:
                sock = self._dial()
            except Exception:
                return  # retried on the next pass
            if self._stop.is_set():
                sock.close()
            else:
                self._ready.put(sock)
                self._wake()

        while not self._stop.is_set():
            with self._links_lock:
                missing = self._link_count - len(self._pool.links) - self._ready.qsize()
            workers = [threading.Thread(target=dial_one, daemon=True) for _ in range(missing)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
            self._stop.wait(1.0)

    def _adopt_links(self, now: float) -> None:
        try:
            self._wake_r.recv(4096)
        except OSError:
            pass
        while True:
            with self._links_lock:
                try:
                    sock = self._ready.get_nowait()
                except queue.Empty:
                    return
                link = Link(sock, now)
                self._pool.links.append(link)
            self._sel.register(sock, selectors.EVENT_READ, ("link", link))

    def _from_moonlight(self, port: int, now: float) -> None:
        sock = self._udp[port]
        for _ in range(64):
            try:
                payload, peer = sock.recvfrom(65535)
            except OSError:
                return
            if self._peer.get(port) != peer:
                self._peer[port] = peer
                self._flow[port] = (self._flow.get(port, -1) + 1) % 256
            self._pool.dispatch(port, self._flow[port], payload, now)

    def _to_moonlight(self, port: int, flow: int, payload: bytes) -> None:
        peer = self._peer.get(port)
        if peer is not None and flow == self._flow[port]:
            try:
                self._udp[port].sendto(payload, peer)
            except OSError:
                pass

    def _run(self) -> None:
        self._adopt_links(self._clock())
        next_maintenance = 0.0
        while not self._stop.is_set():
            pending = self._pool.has_pending
            events = self._sel.select(timeout=0.002 if pending else 0.25)
            now = self._clock()
            for key, _mask in events:
                kind, item = key.data
                if kind == "udp":
                    self._from_moonlight(item, now)
                elif kind == "link":
                    for port, flow, payload in item.receive(now):
                        self._to_moonlight(port, flow, payload)
                else:
                    self._adopt_links(now)
            if pending or now >= next_maintenance or any(link.closed for link in self._pool.links):
                next_maintenance = now + 0.25
                for link in self._pool.maintain(now):
                    self._sel.unregister(link.sock)
                    link.close()


class LocalStreamTunnel:
    """Exposes Sunshine's TCP and UDP ports of one pod on `127.0.0.1`."""

    def __init__(
        self,
        *,
        ssh_host: str,
        ssh_port: int,
        ssh_user: str,
        ssh_private_key: Path | None = None,
        pod_id: str,
        relay_endpoint: tuple[str, int] | None = None,
        bind_host: str = "127.0.0.1",
        log_fn: Callable[[str], None] = lambda _msg: None,
    ) -> None:
        self.ssh_host = ssh_host
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_private_key = ssh_private_key
        self.pod_id = pod_id
        self.relay_endpoint = relay_endpoint
        self.bind_host = bind_host
        self.log = log_fn

        self._stop_event = threading.Event()
        self._client: paramiko.SSHClient | None = None
        self._ssh_lock = threading.Lock()
        self._relay: UdpRelayClient | None = None
        self._relay_token = b""
        self._session_id = secrets.token_bytes(SESSION_ID_BYTES)
        self._tcp_servers: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._started = False

    @property
    def moonlight_host(self) -> str:
        return self.bind_host

    @property
    def sunshine_web_url(self) -> str:
        return f"https://{self.bind_host}:47990"

    @property
    def rtt_ms(self) -> float | None:
        """Measured application-level round trip to the pod, in milliseconds."""
        return self._relay.rtt_ms if self._relay is not None else None

    @property
    def is_direct(self) -> bool:
        return self.relay_endpoint is not None

    def is_running(self) -> bool:
        return self._started and not self._stop_event.is_set()

    def _open_ssh(self) -> paramiko.SSHClient:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        connect_kwargs: dict[str, Any] = {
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
            try:
                client.connect(**connect_kwargs)
            except paramiko.PasswordRequiredException:
                if "key_filename" not in connect_kwargs:
                    raise
                # Encrypted private key on disk: retry via ssh-agent without direct key_filename
                connect_kwargs.pop("key_filename")
                client.connect(**connect_kwargs)
            transport = client.get_transport()
            if transport is None:
                raise RuntimeError("SSH transport could not be initialized for stream tunnel")
        except Exception:
            client.close()
            raise
        transport.set_keepalive(15)
        if isinstance(transport.sock, socket.socket):
            tune_tcp_socket(transport.sock)
        return client

    def _transport(self) -> paramiko.Transport:
        """Return the live SSH transport, reconnecting after a network change."""
        with self._ssh_lock:
            if self._stop_event.is_set():
                raise ConnectionError("tunnel is stopped")
            transport = self._client.get_transport() if self._client is not None else None
            if transport is None or not transport.is_active():
                if self._client is not None:
                    self._client.close()
                self._client = self._open_ssh()
                transport = self._client.get_transport()
                assert transport is not None
            return transport

    def start(self) -> None:
        if self._started:
            return
        try:
            self._transport()
            self._start_tcp_forwarders()
            self._start_udp_relay()
        except Exception:
            self.stop()
            raise
        self._started = True
        path = f"doğrudan, {DIRECT_LINKS} paralel bağlantı" if self.is_direct else "SSH üzerinden"
        self.log(f"Yerel 1:1 akış tüneli hazır ({self.bind_host}; UDP aktarımı: {path}).")

    def _start_tcp_forwarders(self) -> None:
        for port in SUNSHINE_TCP_PORTS:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._tcp_servers.append(srv)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.bind_host, port))
            srv.listen(32)
            srv.settimeout(1.0)
            t = threading.Thread(
                target=self._accept_tcp_loop, args=(srv, port), name=f"rn-tcp-fwd-{port}", daemon=True
            )
            t.start()
            self._threads.append(t)

    def _accept_tcp_loop(self, srv: socket.socket, target_port: int) -> None:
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
                args=(client_sock, peer_addr, target_port),
                name=f"rn-tcp-conn-{target_port}",
                daemon=True,
            )
            t.start()

    def _bridge_tcp_conn(
        self,
        client_sock: socket.socket,
        peer_addr: tuple[str, int],
        target_port: int,
    ) -> None:
        chan: paramiko.Channel | None = None
        sel = selectors.DefaultSelector()
        try:
            transport = self._transport()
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

    def _start_udp_relay(self) -> None:
        chan = self._transport().open_session(timeout=10)
        try:
            chan.settimeout(20.0)
            chan.exec_command(RELAY_ENSURE_COMMAND)
            reply = chan.makefile("r").read()
            error = chan.makefile_stderr("r").read()
        finally:
            chan.close()
        try:
            self._relay_token = bytes.fromhex(json.loads(reply)["token"])
        except (ValueError, KeyError, TypeError):
            detail = (error if isinstance(error, str) else error.decode("utf-8", "replace")).strip()
            raise RuntimeError(
                f"Pod imajındaki akış aktarıcısı başlatılamadı (imaj eski olabilir): {detail[-200:]}"
            ) from None

        if self.relay_endpoint is not None:
            try:
                self._relay = self._launch_relay(self._dial_direct, DIRECT_LINKS)
                return
            except OSError as exc:
                self.log(f"Doğrudan akış portuna ulaşılamadı ({exc}); SSH üzerinden aktarılıyor.")
                self.relay_endpoint = None
        self._relay = self._launch_relay(self._dial_over_ssh, SSH_LINKS)

    def _launch_relay(self, dial: Callable[[], Any], link_count: int) -> UdpRelayClient:
        relay = UdpRelayClient(dial, link_count=link_count, bind_host=self.bind_host)
        try:
            relay.start()
        except Exception:
            relay.stop()
            raise
        return relay

    def _dial_direct(self) -> socket.socket:
        assert self.relay_endpoint is not None
        sock = socket.create_connection(self.relay_endpoint, timeout=5.0)
        try:
            tune_tcp_socket(sock)
            client_handshake(sock, self._relay_token, self._session_id)
        except OSError:
            sock.close()
            raise
        return sock

    def _dial_over_ssh(self) -> paramiko.Channel:
        chan = self._transport().open_channel(
            "direct-tcpip", ("127.0.0.1", RELAY_PORT), ("127.0.0.1", 0), timeout=10
        )
        try:
            chan.settimeout(5.0)
            client_handshake(chan, self._relay_token, self._session_id)
        except Exception:
            chan.close()
            raise
        return chan

    def stop(self) -> None:
        self._stop_event.set()
        for srv in self._tcp_servers:
            try:
                srv.close()
            except OSError:
                pass
        self._tcp_servers.clear()
        if self._relay is not None:
            self._relay.stop()
            self._relay = None
        with self._ssh_lock:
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


def busy_local_ports(bind_host: str = "127.0.0.1") -> list[int]:
    """Return the stream ports another program holds (none while our own tunnel is running)."""
    if get_active_tunnel() is not None:
        return []
    busy: set[int] = set()
    for ports, kind in ((SUNSHINE_TCP_PORTS, socket.SOCK_STREAM), (SUNSHINE_UDP_PORTS, socket.SOCK_DGRAM)):
        for port in ports:
            with socket.socket(socket.AF_INET, kind) as probe:
                if kind == socket.SOCK_STREAM:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind((bind_host, port))
                except OSError:
                    busy.add(port)
    return sorted(busy)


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
    relay_port = next(
        (m for m in pod.ports if m.private_port == RELAY_PORT and m.protocol.lower() == "tcp"), None
    )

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
        relay_endpoint=(relay_port.ip, relay_port.public_port) if relay_port is not None else None,
        log_fn=log_fn,
    )
    tunnel.start()
    with _TUNNEL_LOCK:
        _ACTIVE_TUNNEL = tunnel
    # Small pause so listeners accept immediately after return
    time.sleep(0.05)
    return tunnel
