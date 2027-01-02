"""Low-latency UDP relay over parallel TCP connections (stdlib-only, shared by pod and desktop).

RunPod forwards TCP only, while Moonlight needs UDP for video, audio and input. Carrying all of it in
one TCP stream makes every lost packet freeze everything until it is retransmitted. This relay spreads
datagrams over many independent connections ("links") instead:

- Video packets go round-robin over the links. A lost segment delays only 1/N of a frame's packets,
  which Sunshine's forward error correction (20 %) rebuilds without waiting.
- Input, control and audio packets are tiny and are sent twice on different links; whichever copy
  arrives first wins. ENet and RTP already discard duplicates.
- Links that are recovering from loss are avoided, and stale packets are dropped rather than queued.

Every link authenticates with an HMAC over a server nonce; the token travels only over SSH. Payload is
not encrypted here: Sunshine encrypts control, and is configured to require encrypted video and audio.

Frame layout: `!HBH` = UDP port, flow number, payload length. The flow number changes when the local
Moonlight socket changes, so a reconnect gets a fresh source port on the pod side.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import json
import os
import queue
import secrets
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

RELAY_PORT = 47995
RELAY_UDP_PORTS: tuple[int, ...] = (47998, 47999, 48000, 48002, 48010)
VIDEO_PORT = 47998
HEARTBEAT_PORT = 0

FRAME_HEADER = struct.Struct("!HBH")
HEARTBEAT = struct.Struct("!cd")
NONCE_BYTES = 16
SESSION_ID_BYTES = 8
ACCEPTED = b"\x01"

UDP_BUFFER_BYTES = 4 * 1024 * 1024
MAX_UDP_PER_WAKEUP = 128
BACKLOG_MAX_AGE_SEC = 0.04
HEARTBEAT_INTERVAL_SEC = 1.0
LINK_TIMEOUT_SEC = 6.0
UDP_IDLE_SEC = 20.0
STATE_FILE = Path("/run/runpod_now_relay.json")


def pack_frame(port: int, flow: int, payload: bytes) -> bytes:
    if not 0 <= port <= 65535:
        raise ValueError(f"Invalid UDP port: {port}")
    if len(payload) > 65535:
        raise ValueError(f"UDP payload too large: {len(payload)}")
    return FRAME_HEADER.pack(port, flow & 0xFF, len(payload)) + payload


def unpack_frames(buffer: bytearray) -> Iterator[tuple[int, int, bytes]]:
    """Yield and remove every complete frame at the start of `buffer`."""
    offset, size = 0, len(buffer)
    try:
        while size - offset >= FRAME_HEADER.size:
            port, flow, length = FRAME_HEADER.unpack_from(buffer, offset)
            end = offset + FRAME_HEADER.size + length
            if end > size:
                break
            payload = bytes(buffer[offset + FRAME_HEADER.size : end])
            offset = end
            yield port, flow, payload
    finally:
        del buffer[:offset]


def is_newer_flow(candidate: int, current: int) -> bool:
    return 0 < (candidate - current) % 256 < 128


def tune_tcp_socket(sock: socket.socket) -> None:
    """Prefer latency over throughput; every option is best-effort across operating systems."""
    notsent_lowat = getattr(socket, "TCP_NOTSENT_LOWAT", 0x201 if sys.platform == "darwin" else None)
    options: list[tuple[int, int | None, int | bytes]] = [
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
        (socket.IPPROTO_TCP, notsent_lowat, 16384),
        (socket.IPPROTO_TCP, getattr(socket, "TCP_CONGESTION", None), b"bbr"),
        (socket.IPPROTO_TCP, getattr(socket, "TCP_USER_TIMEOUT", None), 8000),
    ]
    for level, option, value in options:
        if option is not None:
            try:
                sock.setsockopt(level, option, value)
            except OSError:
                pass


def _recv_exact(sock: Any, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("relay closed the connection during the handshake")
        data += chunk
    return data


def _proof(token: bytes, nonce: bytes, session_id: bytes) -> bytes:
    return hmac.new(token, nonce + session_id, hashlib.sha256).digest()


def client_handshake(sock: Any, token: bytes, session_id: bytes) -> None:
    nonce = _recv_exact(sock, NONCE_BYTES)
    sock.sendall(session_id + _proof(token, nonce, session_id))
    if _recv_exact(sock, 1) != ACCEPTED:
        raise ConnectionError("relay rejected the session token")


def server_handshake(sock: socket.socket, token: bytes) -> bytes:
    nonce = secrets.token_bytes(NONCE_BYTES)
    sock.sendall(nonce)
    reply = _recv_exact(sock, SESSION_ID_BYTES + hashlib.sha256().digest_size)
    session_id, proof = reply[:SESSION_ID_BYTES], reply[SESSION_ID_BYTES:]
    if not hmac.compare_digest(proof, _proof(token, nonce, session_id)):
        raise ConnectionError("invalid relay token")
    sock.sendall(ACCEPTED)
    return session_id


class Link:
    """One authenticated connection: a TCP socket, or an SSH channel with the same interface."""

    def __init__(self, sock: Any, now: float) -> None:
        self.sock = sock
        self.pending = b""
        self.inbuf = bytearray()
        self.last_rx = now
        self.rtt_ms: float | None = None
        self.closed = False
        self._is_tcp = isinstance(sock, socket.socket)
        self._recovering = False
        self._health_checked = 0.0
        sock.setblocking(False)

    def _write(self, data: bytes) -> int:
        try:
            return self.sock.send(data)
        except (BlockingIOError, InterruptedError, TimeoutError):
            return 0
        except Exception:  # paramiko raises its own types for a dead channel
            self.closed = True
            return 0

    def flush(self) -> bool:
        if self.pending:
            self.pending = self.pending[self._write(self.pending) :]
        return not self.pending

    def send(self, frame: bytes) -> bool:
        """Queue a whole frame. False means that the link is congested or gone."""
        if self.closed or not self.flush():
            return False
        written = self._write(frame)
        if written == 0:
            return False
        self.pending = frame[written:]
        return True

    def is_recovering(self, now: float) -> bool:
        """True while the kernel repairs a loss on this link (Linux only)."""
        if not self._is_tcp or not sys.platform.startswith("linux"):
            return False
        if now - self._health_checked >= 0.008:
            self._health_checked = now
            try:
                # struct tcp_info: byte 1 is tcpi_ca_state, 0 = Open, 2 = CWR.
                state = self.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 2)[1]
                self._recovering = state not in (0, 2)
            except OSError:
                self._recovering = False
        return self._recovering

    def receive(self, now: float) -> Iterator[tuple[int, int, bytes]]:
        try:
            data = self.sock.recv(262144)
        except (BlockingIOError, InterruptedError, TimeoutError):
            return
        except Exception:
            self.closed = True
            return
        if not data:
            self.closed = True
            return
        self.last_rx = now
        self.inbuf += data
        for port, flow, payload in unpack_frames(self.inbuf):
            if port != HEARTBEAT_PORT:
                yield port, flow, payload
            elif len(payload) == HEARTBEAT.size:
                kind, stamp = HEARTBEAT.unpack(payload)
                if kind == b"P":
                    self.send(pack_frame(HEARTBEAT_PORT, 0, HEARTBEAT.pack(b"R", stamp)))
                elif kind == b"R":
                    sample = max(0.0, (now - stamp) * 1000.0)
                    self.rtt_ms = sample if self.rtt_ms is None else 0.8 * self.rtt_ms + 0.2 * sample

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except Exception:
            pass


class LinkPool:
    """Spreads frames over the links of one streaming session."""

    def __init__(self) -> None:
        self.links: list[Link] = []
        self.dropped = 0
        self._cursor = 0
        self._backlog: collections.deque[tuple[float, bytes, int]] = collections.deque()
        self._last_heartbeat = 0.0

    @property
    def has_pending(self) -> bool:
        return bool(self._backlog) or any(link.pending for link in self.links)

    @property
    def rtt_ms(self) -> float | None:
        samples = sorted(link.rtt_ms for link in self.links if link.rtt_ms is not None)
        return samples[len(samples) // 2] if samples else None

    def _try_send(self, frame: bytes, copies: int, now: float) -> int:
        total, sent = len(self.links), 0
        avoided: list[Link] = []
        for _ in range(total):
            link = self.links[self._cursor % total]
            self._cursor = (self._cursor + 1) % total
            if link.is_recovering(now):
                avoided.append(link)
            elif link.send(frame):
                sent += 1
                if sent == copies:
                    return sent
        for link in avoided:
            if sent == copies:
                break
            sent += link.send(frame)
        return sent

    def dispatch(self, port: int, flow: int, payload: bytes, now: float) -> None:
        frame = pack_frame(port, flow, payload)
        copies = 1 if port == VIDEO_PORT else 2
        if self._backlog or not self._try_send(frame, copies, now):
            self._backlog.append((now, frame, copies))

    def maintain(self, now: float) -> list[Link]:
        """Flush, expire and heartbeat. Returns links that were removed."""
        for link in self.links:
            link.flush()
        while self._backlog:
            queued_at, frame, copies = self._backlog[0]
            if now - queued_at > BACKLOG_MAX_AGE_SEC:
                self.dropped += 1
            elif not self._try_send(frame, copies, now):
                break
            self._backlog.popleft()
        if now - self._last_heartbeat >= HEARTBEAT_INTERVAL_SEC:
            self._last_heartbeat = now
            beat = pack_frame(HEARTBEAT_PORT, 0, HEARTBEAT.pack(b"P", now))
            for link in self.links:
                link.send(beat)
        dead = [link for link in self.links if link.closed or now - link.last_rx > LINK_TIMEOUT_SEC]
        if dead:
            self.links = [link for link in self.links if link not in dead]
        return dead


def create_wakeup_pair() -> tuple[socket.socket, socket.socket]:
    reader, writer = socket.socketpair()
    reader.setblocking(False)
    writer.setblocking(False)
    return reader, writer


def enlarge_udp_buffers(sock: socket.socket) -> None:
    for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        for size in (UDP_BUFFER_BYTES, UDP_BUFFER_BYTES // 4):
            try:
                sock.setsockopt(socket.SOL_SOCKET, option, size)
                break
            except OSError:
                continue


class _PodUdpSocket:
    def __init__(self, address: tuple[str, int], port: int, flow: int, now: float) -> None:
        self.port, self.flow, self.last_upstream = port, flow, now
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enlarge_udp_buffers(self.sock)
        self.sock.connect(address)
        self.sock.setblocking(False)


class _Session:
    def __init__(self) -> None:
        self.pool = LinkPool()
        self.udp: dict[int, _PodUdpSocket] = {}


class RelayServer:
    """Pod side: authenticated links on one TCP port <-> Sunshine's UDP ports on loopback."""

    MAX_HANDSHAKES = 32
    MAX_LINKS_PER_SESSION = 64

    def __init__(
        self,
        token: bytes,
        *,
        bind_host: str = "0.0.0.0",
        port: int = RELAY_PORT,
        target_host: str = "127.0.0.1",
        udp_targets: dict[int, int] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.token = token
        self.target_host = target_host
        self.udp_targets = udp_targets or {p: p for p in RELAY_UDP_PORTS}
        self.clock = clock
        self.sessions: dict[bytes, _Session] = {}
        self._stop = threading.Event()
        self._new_links: queue.Queue[tuple[bytes, socket.socket]] = queue.Queue()
        self._handshakes = threading.BoundedSemaphore(self.MAX_HANDSHAKES)
        self._wake_r, self._wake_w = create_wakeup_pair()
        self._sel = selectors.DefaultSelector()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((bind_host, port))
        self._listener.listen(64)
        self._listener.setblocking(False)
        self.port: int = self._listener.getsockname()[1]
        self._sel.register(self._listener, selectors.EVENT_READ, ("accept", None, None))
        self._sel.register(self._wake_r, selectors.EVENT_READ, ("wake", None, None))

    def stop(self) -> None:
        self._stop.set()
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass

    def _accept(self) -> None:
        try:
            sock, _addr = self._listener.accept()
        except OSError:
            return
        if not self._handshakes.acquire(blocking=False):
            sock.close()
            return
        threading.Thread(target=self._authenticate, args=(sock,), daemon=True).start()

    def _authenticate(self, sock: socket.socket) -> None:
        try:
            sock.settimeout(5.0)
            tune_tcp_socket(sock)
            session_id = server_handshake(sock, self.token)
            self._new_links.put((session_id, sock))
            self._wake_w.send(b"x")
        except OSError:
            sock.close()
        finally:
            self._handshakes.release()

    def _adopt_links(self, now: float) -> None:
        try:
            self._wake_r.recv(4096)
        except OSError:
            pass
        while True:
            try:
                session_id, sock = self._new_links.get_nowait()
            except queue.Empty:
                return
            session = self.sessions.setdefault(session_id, _Session())
            if len(session.pool.links) >= self.MAX_LINKS_PER_SESSION:
                sock.close()
                continue
            link = Link(sock, now)
            session.pool.links.append(link)
            self._sel.register(sock, selectors.EVENT_READ, ("link", session, link))

    def _close_udp(self, session: _Session, port: int) -> None:
        udp = session.udp.pop(port, None)
        if udp is not None:
            self._sel.unregister(udp.sock)
            udp.sock.close()

    def _to_sunshine(self, session: _Session, port: int, flow: int, payload: bytes, now: float) -> None:
        if port not in self.udp_targets:
            return
        udp = session.udp.get(port)
        if udp is not None and udp.flow != flow:
            if not is_newer_flow(flow, udp.flow):
                return  # late packet of a connection that Moonlight already replaced
            self._close_udp(session, port)
            udp = None
        if udp is None:
            udp = _PodUdpSocket((self.target_host, self.udp_targets[port]), port, flow, now)
            session.udp[port] = udp
            self._sel.register(udp.sock, selectors.EVENT_READ, ("udp", session, udp))
        udp.last_upstream = now
        try:
            udp.sock.send(payload)
        except OSError:
            pass

    def _from_sunshine(self, session: _Session, udp: _PodUdpSocket, now: float) -> None:
        for _ in range(MAX_UDP_PER_WAKEUP):
            try:
                payload = udp.sock.recv(65535)
            except OSError:
                return
            session.pool.dispatch(udp.port, udp.flow, payload, now)

    def _maintain(self, now: float) -> None:
        for session_id, session in list(self.sessions.items()):
            for link in session.pool.maintain(now):
                self._sel.unregister(link.sock)
                link.close()
            # Closing idle sockets also tells the idle watchdog that nobody is streaming any more.
            for port, udp in list(session.udp.items()):
                if now - udp.last_upstream > UDP_IDLE_SEC:
                    self._close_udp(session, port)
            if not session.pool.links and not session.udp:
                del self.sessions[session_id]

    def serve_forever(self) -> None:
        next_maintenance = 0.0
        while not self._stop.is_set():
            pending = any(s.pool.has_pending for s in self.sessions.values())
            events = self._sel.select(timeout=0.002 if pending else 0.25)
            now = self.clock()
            for key, _mask in events:
                kind, session, item = key.data
                if kind == "udp":
                    if session.udp.get(item.port) is item:
                        self._from_sunshine(session, item, now)
                elif kind == "link":
                    for port, flow, payload in item.receive(now):
                        self._to_sunshine(session, port, flow, payload, now)
                elif kind == "accept":
                    self._accept()
                else:
                    self._adopt_links(now)
            if pending or now >= next_maintenance or any(
                link.closed for s in self.sessions.values() for link in s.pool.links
            ):
                next_maintenance = now + 0.25
                self._maintain(now)
        self._shutdown()

    def _shutdown(self) -> None:
        for session in self.sessions.values():
            for link in session.pool.links:
                link.close()
            for udp in session.udp.values():
                udp.sock.close()
        self.sessions.clear()
        self._listener.close()
        self._sel.close()
        self._wake_r.close()
        self._wake_w.close()


# --------------------------------------------------------------------------------------
# Pod CLI: `ensure` prints the connection details as JSON, starting the daemon when needed
# --------------------------------------------------------------------------------------


def _running_daemon(state_file: Path) -> dict[str, Any] | None:
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        cmdline = Path(f"/proc/{int(state['pid'])}/cmdline").read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return state if b"stream_relay" in cmdline else None


def ensure_daemon(state_file: Path = STATE_FILE) -> dict[str, Any]:
    state = _running_daemon(state_file)
    if state is None:
        token = secrets.token_hex(32)
        cmd = [sys.executable, "-m", "runpod_now.agent.stream_relay", "serve"]
        if os.geteuid() == 0:  # an internet-facing process needs no privileges at all
            cmd = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", *cmd]
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": os.environ.get("PYTHONPATH", "/opt/runpod_now")}
        with open("/tmp/runpod_now_relay.log", "ab") as log:
            proc = subprocess.Popen(
                cmd, env=env, cwd="/", stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True
            )
        assert proc.stdin is not None
        proc.stdin.write(token.encode() + b"\n")
        proc.stdin.close()
        deadline = time.monotonic() + 5.0
        while True:
            try:
                socket.create_connection(("127.0.0.1", RELAY_PORT), timeout=1.0).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise SystemExit("stream relay did not start; see /tmp/runpod_now_relay.log") from None
                time.sleep(0.05)
        state = {"pid": proc.pid, "port": RELAY_PORT, "token": token}
        fd = os.open(state_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh)
    return {"port": state["port"], "token": state["token"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="runpod_now stream relay")
    parser.add_argument("command", choices=("ensure", "serve"))
    args = parser.parse_args(argv)
    if args.command == "ensure":
        print(json.dumps(ensure_daemon()))
        return 0
    server = RelayServer(bytes.fromhex(sys.stdin.readline().strip()))
    signal.signal(signal.SIGTERM, lambda *_: server.stop())
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
