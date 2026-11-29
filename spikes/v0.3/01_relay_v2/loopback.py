"""Spike 01: Circuit Relay v2 (server + client roles) on loopback, py-libp2p only.

Three hosts in one trio process:
  R = relay      (HOP: accepts reservations, forwards circuits)
  B = "home node" (CLIENT+STOP: reserves a slot on R, accepts relayed streams)
  A = "dialer"   (CLIENT: dials /…/p2p/R/p2p-circuit/p2p/B)

A and B are never told each other's direct address, so if A can echo through
B the bytes went through the circuit. We also assert the connection A sees is
a /p2p-circuit one, and measure the echo RTT through the circuit vs direct.

This does NOT test NAT behaviour (that's spike 02, needs Linux netns).

Run: spikes/v0.3/.venv081/bin/python spikes/v0.3/01_relay_v2/loopback.py
"""

from __future__ import annotations

import json
import statistics
import sys
import time

import multiaddr
import trio
from libp2p import new_host
from libp2p.custom_types import TProtocol
from libp2p.peer.peerinfo import info_from_p2p_addr
from libp2p.relay.circuit_v2.config import RelayConfig, RelayRole
from libp2p.relay.circuit_v2.protocol import PROTOCOL_ID, STOP_PROTOCOL_ID, CircuitV2Protocol
from libp2p.relay.circuit_v2.resources import RelayLimits
from libp2p.relay.circuit_v2.transport import CircuitV2Transport
try:  # 0.8.x
    from libp2p.tools.anyio_service import background_trio_service
except ImportError:  # 0.6.x
    from libp2p.tools.async_service.trio_service import background_trio_service

ECHO = TProtocol("/onda-spike/echo/1.0.0")
LIMITS = RelayLimits(duration=3600, data=100 * 1024 * 1024, max_circuit_conns=10, max_reservations=5)


async def echo_handler(stream):  # type: ignore[no-untyped-def]
    while True:
        try:
            data = await stream.read(65536)
        except Exception:  # 0.6.x raises StreamEOF on close; 0.8.x returns b""
            break
        if not data:
            break
        await stream.write(data)


def wire(host, roles, allow_hop):  # type: ignore[no-untyped-def]
    proto = CircuitV2Protocol(host, limits=LIMITS, allow_hop=allow_hop)
    host.set_stream_handler(PROTOCOL_ID, proto._handle_hop_stream)  # private API: see doc
    host.set_stream_handler(STOP_PROTOCOL_ID, proto._handle_stop_stream)
    return proto, RelayConfig(roles=roles, limits=LIMITS)


async def rtt(stream, n: int = 30) -> list[float]:  # type: ignore[no-untyped-def]
    out = []
    payload = b"x" * 256
    for _ in range(n):
        t0 = time.perf_counter()
        await stream.write(payload)
        got = b""
        while len(got) < len(payload):
            got += await stream.read(65536)
        out.append((time.perf_counter() - t0) * 1000)
    return out


async def main() -> None:
    lo = lambda: multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")  # noqa: E731
    R, B, A = new_host(), new_host(), new_host()
    result: dict = {}
    async with R.run([lo()]), B.run([lo()]), A.run([lo()]), trio.open_nursery() as n:
        r_proto, r_cfg = wire(R, RelayRole.HOP | RelayRole.STOP | RelayRole.CLIENT, True)
        b_proto, b_cfg = wire(B, RelayRole.STOP | RelayRole.CLIENT, False)
        a_proto, a_cfg = wire(A, RelayRole.CLIENT, False)
        B.set_stream_handler(ECHO, echo_handler)

        async with background_trio_service(r_proto), background_trio_service(b_proto), \
                background_trio_service(a_proto):
            CircuitV2Transport(R, r_proto, r_cfg)
            b_tr = CircuitV2Transport(B, b_proto, b_cfg)
            a_tr = CircuitV2Transport(A, a_proto, a_cfg)

            r_addr = R.get_addrs()[0]
            r_info = info_from_p2p_addr(r_addr)
            # B (home node) connects OUTBOUND to the relay and reserves.
            await B.connect(r_info)
            s = await B.new_stream(R.get_id(), [PROTOCOL_ID])
            reserved = await b_tr.reserve(s, R.get_id(), n)
            result["reservation_ok"] = bool(reserved)

            # A only knows the relay + B's peer id.
            await A.connect(r_info)
            circuit = multiaddr.Multiaddr(f"{r_addr}/p2p-circuit/p2p/{B.get_id()}")
            t0 = time.perf_counter()
            conn = await a_tr.dial(circuit)
            result["circuit_dial_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            # Proof the A<->B bytes go via R: A's connections to B must all
            # terminate on R's TCP port (B's own listen port is never dialed).
            r_port = int(r_addr.value_for_protocol("tcp"))
            b_port = int(B.get_addrs()[0].value_for_protocol("tcp"))
            remote_ports = []
            for c in A.get_network().get_connections(B.get_id()):
                raw = getattr(getattr(c, "muxed_conn", None), "secured_conn", None)
                raw = getattr(raw, "conn", raw)
                ra = raw.get_remote_address() if raw is not None and hasattr(raw, "get_remote_address") else None
                ctype = raw.get_connection_type().name if hasattr(raw, "get_connection_type") else "?"
                remote_ports.append({"remote": ra, "type": ctype})
            result["relay_port"], result["b_listen_port"] = r_port, b_port
            result["A_to_B_conns"] = remote_ports
            result["all_via_relay"] = bool(remote_ports) and all(
                (x["remote"] and x["remote"][1] == r_port) or x["type"] == "RELAYED" for x in remote_ports
            )

            stream = await A.new_stream(B.get_id(), [ECHO])
            relayed = await rtt(stream)
            result["relayed_rtt_ms_median"] = round(statistics.median(relayed), 2)
            result["relayed_rtt_ms_p95"] = round(sorted(relayed)[int(len(relayed) * 0.95) - 1], 2)
            await stream.close()

            # Baseline: a fresh host C dials B directly on loopback (using A
            # would reuse its circuit conn to B and muddle the comparison).
            C = new_host()
            async with C.run([lo()]):
                await C.connect(info_from_p2p_addr(B.get_addrs()[0]))
                stream2 = await C.new_stream(B.get_id(), [ECHO])
                direct = await rtt(stream2)
                await stream2.close()
            result["direct_rtt_ms_median"] = round(statistics.median(direct), 2)
            n.cancel_scope.cancel()

    print(json.dumps(result, indent=2))
    ok = result.get("reservation_ok") and result.get("all_via_relay") and "relayed_rtt_ms_median" in result
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    trio.run(main)
