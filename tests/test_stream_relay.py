"""End-to-end tests of the parallel-TCP UDP relay over real loopback sockets."""

from __future__ import annotations

import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterator

import pytest

from runpod_now.agent import stream_relay
from runpod_now.agent.stream_relay import (
    BACKLOG_MAX_AGE_SEC,
    LinkPool,
    RelayServer,
    client_handshake,
    is_newer_flow,
    pack_frame,
    unpack_frames,
)
from runpod_now.tunnel import UdpRelayClient

TOKEN = b"t" * 32


def udp_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(3.0)
    return sock


def free_udp_ports(count: int) -> list[int]:
    socks = [udp_socket() for _ in range(count)]  # held together, so the ports are distinct
    ports = [sock.getsockname()[1] for sock in socks]
    for sock in socks:
        sock.close()
    return ports


def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        time.sleep(0.01)


class Rig:
    """Fake Sunshine <-> RelayServer <-> UdpRelayClient <-> fake Moonlight."""

    def __init__(self, links: int) -> None:
        self.sunshine_video, self.sunshine_control = udp_socket(), udp_socket()
        self.video_port, self.control_port = free_udp_ports(2)
        self.server = RelayServer(
            TOKEN,
            bind_host="127.0.0.1",
            port=0,
            udp_targets={
                self.video_port: self.sunshine_video.getsockname()[1],
                self.control_port: self.sunshine_control.getsockname()[1],
            },
        )
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.session_id = secrets.token_bytes(8)
        self.client = UdpRelayClient(
            self.dial, link_count=links, ports=(self.video_port, self.control_port)
        )
        self.client.start()
        wait_for(lambda: self.client.active_links == links)

    def dial(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.server.port), timeout=3.0)
        client_handshake(sock, TOKEN, self.session_id)
        return sock

    def close(self) -> None:
        self.client.stop()
        self.server.stop()
        self.server_thread.join(timeout=3.0)
        self.sunshine_video.close()
        self.sunshine_control.close()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    instance = Rig(links=6)
    monkeypatch.setattr(stream_relay, "VIDEO_PORT", instance.video_port)
    yield instance
    instance.close()


def test_frames_survive_arbitrary_segmentation() -> None:
    frames = [(47998, 1, b"video"), (48000, 255, b""), (47999, 7, b"x" * 65535)]
    stream = b"".join(pack_frame(*f) for f in frames)
    buffer, seen = bytearray(), []
    for start in range(0, len(stream), 1000):
        buffer += stream[start : start + 1000]
        seen += list(unpack_frames(buffer))
    assert seen == frames
    assert not buffer


def test_flow_numbers_wrap_around() -> None:
    assert is_newer_flow(1, 0) and is_newer_flow(0, 255)
    assert not is_newer_flow(5, 5) and not is_newer_flow(255, 0)


def test_video_is_striped_and_complete(rig: Rig) -> None:
    with udp_socket() as moonlight:
        moonlight.sendto(b"PING", ("127.0.0.1", rig.video_port))
        _, relay_addr = rig.sunshine_video.recvfrom(2048)
        frames = [[(f * 50 + i).to_bytes(4, "big") + b"v" * 1380 for i in range(50)] for f in range(60)]
        received = []
        for frame in frames:
            for packet in frame:
                rig.sunshine_video.sendto(packet, relay_addr)
            received += [moonlight.recv(2048) for _ in frame]
    sent = [packet for frame in frames for packet in frame]
    assert sorted(received) == sent  # each packet exactly once, in any order


def test_control_packets_travel_twice_in_both_directions(rig: Rig) -> None:
    with udp_socket() as moonlight:
        moonlight.sendto(b"key-down", ("127.0.0.1", rig.control_port))
        first, relay_addr = rig.sunshine_control.recvfrom(2048)
        second, _ = rig.sunshine_control.recvfrom(2048)
        assert first == second == b"key-down"
        rig.sunshine_control.sendto(b"rumble", relay_addr)
        assert [moonlight.recv(2048), moonlight.recv(2048)] == [b"rumble", b"rumble"]


def test_moonlight_reconnect_gets_a_fresh_source_port(rig: Rig) -> None:
    """Sunshine binds an ENet peer to its address, so reusing the old port made /resume time out."""
    addresses = []
    for payload in (b"first", b"second"):
        with udp_socket() as moonlight:
            moonlight.sendto(payload, ("127.0.0.1", rig.video_port))
            data, addr = rig.sunshine_video.recvfrom(2048)
            assert data == payload
            rig.sunshine_video.sendto(b"reply-" + payload, addr)
            assert moonlight.recv(2048) == b"reply-" + payload
            addresses.append(addr)
    assert addresses[0] != addresses[1]


def test_lost_links_are_redialled_and_traffic_continues(rig: Rig) -> None:
    session = next(iter(rig.server.sessions.values()))
    for link in session.pool.links[:5]:
        link.sock.shutdown(socket.SHUT_RDWR)
    wait_for(lambda: rig.client.active_links < 6)
    with udp_socket() as moonlight:
        moonlight.sendto(b"still-alive", ("127.0.0.1", rig.video_port))
        assert rig.sunshine_video.recv(2048) == b"still-alive"
    wait_for(lambda: rig.client.active_links == 6)


def test_round_trip_time_is_measured(rig: Rig) -> None:
    wait_for(lambda: rig.client.rtt_ms is not None)
    assert 0.0 <= rig.client.rtt_ms < 1000.0


def test_wrong_token_is_rejected(rig: Rig) -> None:
    with socket.create_connection(("127.0.0.1", rig.server.port), timeout=3.0) as sock:
        with pytest.raises(OSError):
            client_handshake(sock, b"wrong" * 8, rig.session_id)


def test_client_start_fails_when_the_relay_is_unreachable() -> None:
    def refuse() -> socket.socket:
        raise ConnectionRefusedError("no relay")

    client = UdpRelayClient(refuse, link_count=2, ports=tuple(free_udp_ports(1)))
    with pytest.raises(ConnectionRefusedError):
        client.start()
    client.stop()


def test_congestion_drops_stale_packets_instead_of_queueing_them() -> None:
    class CongestedLink:
        pending, closed, last_rx, rtt_ms = b"", False, 100.0, None
        open = False

        def __init__(self) -> None:
            self.sent: list[bytes] = []

        def is_recovering(self, _now: float) -> bool:
            return False

        def flush(self) -> bool:
            return True

        def send(self, frame: bytes) -> bool:
            if self.open:
                self.sent.append(frame)
            return self.open

    link, pool = CongestedLink(), LinkPool()
    pool.links = [link]  # type: ignore[list-item]
    pool.dispatch(stream_relay.VIDEO_PORT, 0, b"stale", 100.0)
    pool.dispatch(stream_relay.VIDEO_PORT, 0, b"fresh", 100.0 + BACKLOG_MAX_AGE_SEC)
    link.open = True
    pool.maintain(100.0 + BACKLOG_MAX_AGE_SEC * 1.5)
    assert pool.dropped == 1
    assert [f for f in link.sent if b"fresh" in f] and not [f for f in link.sent if b"stale" in f]
