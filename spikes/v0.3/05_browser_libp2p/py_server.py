"""Spike 05 (Python side): a py-libp2p 0.8.1 node a real browser tries to reach.

Modes (one per process, so a crash in one transport doesn't mask the others):
  webrtc        listen /udp/0/webrtc-direct           (option A, WebRTC)
  webtransport  listen /udp/0/quic-v1/webtransport    (option A, WebTransport)
  wsrelay       relay R on /tcp/0/ws + home node B that reserves on R over TCP;
                browser dials /ws/p2p/R/p2p-circuit/p2p/B   (option A')

Every node serves /onda-spike/echo/1.0.0 and /ipfs/ping/1.0.0. On ready it
prints one line `READY <json>` with the multiaddr the browser must dial.

Run: ../.venv081/bin/python py_server.py <mode>
"""

from __future__ import annotations

import json
import sys

import multiaddr
import trio
from libp2p import new_host
from libp2p.custom_types import TProtocol
from libp2p.host.ping import ID as PING_ID
from libp2p.host.ping import handle_ping
from libp2p.peer.peerinfo import info_from_p2p_addr
from libp2p.relay.circuit_v2.config import RelayConfig, RelayRole
from libp2p.relay.circuit_v2.protocol import PROTOCOL_ID, STOP_PROTOCOL_ID, CircuitV2Protocol
from libp2p.relay.circuit_v2.resources import RelayLimits
from libp2p.relay.circuit_v2.transport import CircuitV2Transport
from libp2p.tools.anyio_service import background_trio_service

ECHO = TProtocol("/onda-spike/echo/1.0.0")
LIMITS = RelayLimits(duration=3600, data=100 * 1024 * 1024, max_circuit_conns=10, max_reservations=5)


async def echo_handler(stream):  # type: ignore[no-untyped-def]
    while True:
        try:
            data = await stream.read(65536)
        except Exception:
            break
        if not data:
            break
        await stream.write(data)


def serve_app(host):  # type: ignore[no-untyped-def]
    host.set_stream_handler(ECHO, echo_handler)
    host.set_stream_handler(PING_ID, handle_ping)


def ready(**kw):  # type: ignore[no-untyped-def]
    print("READY " + json.dumps(kw), flush=True)


async def single(mode: str) -> None:
    if mode == "webrtc":
        la = multiaddr.Multiaddr("/ip4/127.0.0.1/udp/0/webrtc-direct")
        host = new_host(listen_addrs=[la], enable_webrtc=True)
    else:
        la = multiaddr.Multiaddr("/ip4/127.0.0.1/udp/0/quic-v1/webtransport")
        host = new_host(listen_addrs=[la], enable_webtransport=True)
    async with host.run(listen_addrs=[la]):
        serve_app(host)
        await trio.sleep(0.5)
        addrs = [str(a) for a in host.get_addrs()]
        want = "webrtc-direct" if mode == "webrtc" else "webtransport"
        dial = next((a for a in addrs if want in a), None)
        ready(mode=mode, dial=dial, all_addrs=addrs)
        await trio.sleep_forever()


async def wsrelay() -> None:
    r_la = multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0/ws")
    b_la = multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")
    R = new_host(listen_addrs=[r_la, multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")], enable_websocket=True)
    B = new_host(listen_addrs=[b_la])
    async with R.run([r_la, multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")]), B.run([b_la]), trio.open_nursery() as n:
        r_proto = CircuitV2Protocol(R, limits=LIMITS, allow_hop=True)
        b_proto = CircuitV2Protocol(B, limits=LIMITS, allow_hop=False)
        for h, p in ((R, r_proto), (B, b_proto)):
            h.set_stream_handler(PROTOCOL_ID, p._handle_hop_stream)
            h.set_stream_handler(STOP_PROTOCOL_ID, p._handle_stop_stream)
        serve_app(B)
        async with background_trio_service(r_proto), background_trio_service(b_proto):
            CircuitV2Transport(R, r_proto, RelayConfig(roles=RelayRole.HOP | RelayRole.STOP, limits=LIMITS))
            b_tr = CircuitV2Transport(B, b_proto, RelayConfig(roles=RelayRole.STOP | RelayRole.CLIENT, limits=LIMITS))
            r_addrs = [str(a) for a in R.get_addrs()]
            r_tcp = next(a for a in r_addrs if "/ws" not in a)
            r_ws = next((a for a in r_addrs if "/ws" in a), None)
            await B.connect(info_from_p2p_addr(multiaddr.Multiaddr(r_tcp)))
            s = await B.new_stream(R.get_id(), [PROTOCOL_ID])
            ok = await b_tr.reserve(s, R.get_id(), n)
            dial = f"{r_ws}/p2p-circuit/p2p/{B.get_id()}" if r_ws else None
            ready(mode="wsrelay", reservation_ok=bool(ok), dial=dial, relay_addrs=r_addrs)
            await trio.sleep_forever()


if __name__ == "__main__":
    import logging
    import os

    if os.environ.get("PYLOG"):
        logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)
        for noisy in ("multiaddr", "aioice.turn"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
    m = sys.argv[1]
    trio.run(wsrelay if m == "wsrelay" else (lambda: single(m)))
