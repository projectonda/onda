"""Spike 02: real-NAT test on py-libp2p 0.6.0. One script, three roles.

    relay  (public VPS)          libp2p :4001 (Circuit Relay v2 HOP, echo, AutoNAT)
                                 HTTP   :8080 (option B forwarder + phone page + reachability probe)
    home   (Mac behind home NAT) dials the relay OUTBOUND, reserves a circuit slot,
                                 serves echo + option-B handler, reconnects with backoff
    peer   (laptop on 4G)        dials home through the circuit, measures latency,
                                 runs the option-B HTTP path incl. the tamper check

Optional, behind --dcutr on both home and peer: DCUtR hole punching.

What each role prints is JSON lines; the spike doc quotes them verbatim.

Usage (from spikes/v0.3, venv with libp2p==0.6.0):
  relay:  python 02_nat/nat.py relay --key relay.key
  home:   python 02_nat/nat.py home  --relay /ip4/<VPS>/tcp/4001/p2p/<RELAY_ID> [--dcutr]
  peer:   python 02_nat/nat.py peer  --relay /ip4/<VPS>/tcp/4001/p2p/<RELAY_ID> \
              --home <HOME_PEER_ID> --http http://<VPS>:8080 --did <DID> [--dcutr]
  phone:  open the URL printed by `home` (pairing data is in the #fragment, which
          browsers never send to the server, so the relay does not see it)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx
import multiaddr
import trio
from libp2p import new_host
from libp2p.crypto.ed25519 import Ed25519PrivateKey
from libp2p.crypto.keys import KeyPair
from libp2p.custom_types import TProtocol
from libp2p.host.autonat.autonat import AUTONAT_PROTOCOL_ID, AutoNATService
from libp2p.peer.id import ID
from libp2p.peer.peerinfo import PeerInfo, info_from_p2p_addr
from libp2p.relay.circuit_v2.config import RelayConfig, RelayRole
from libp2p.relay.circuit_v2.dcutr import DCUtRProtocol
from libp2p.relay.circuit_v2.protocol import PROTOCOL_ID, STOP_PROTOCOL_ID, CircuitV2Protocol
from libp2p.relay.circuit_v2.resources import RelayLimits
from libp2p.relay.circuit_v2.transport import CircuitV2Transport
from libp2p.tools.async_service.trio_service import background_trio_service
from nacl.public import Box, PrivateKey, PublicKey
from nacl.signing import VerifyKey

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "src"))
from onda.crypto import x25519_keypair_from_identity  # noqa: E402
from onda.identity import Identity, decode_did_key  # noqa: E402

ECHO = TProtocol("/onda-spike/echo/1.0.0")
FWD = TProtocol("/onda/relay-fwd/0.0.1-spike")
LIMITS = RelayLimits(duration=24 * 3600, data=1 << 30, max_circuit_conns=16, max_reservations=8)
MAX_FRAME = 1 << 20


def emit(**kw: object) -> None:
    print(json.dumps({"t": round(time.time(), 3), **kw}), flush=True)


def keypair_from_seed(seed: bytes) -> KeyPair:
    priv = Ed25519PrivateKey.from_bytes(seed)
    return KeyPair(priv, priv.get_public_key())


def persistent_seed(path: Path) -> bytes:
    if not path.exists():
        path.write_bytes(os.urandom(32))
        path.chmod(0o600)
    return path.read_bytes()


async def read_exact(stream, n: int) -> bytes:  # type: ignore[no-untyped-def]
    buf = b""
    while len(buf) < n:
        chunk = await stream.read(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


async def read_frame(stream) -> bytes:  # type: ignore[no-untyped-def]
    n = int.from_bytes(await read_exact(stream, 4), "big")
    if n > MAX_FRAME:
        raise ValueError("frame too large")
    return await read_exact(stream, n)


async def write_frame(stream, data: bytes) -> None:  # type: ignore[no-untyped-def]
    await stream.write(len(data).to_bytes(4, "big") + data)


async def echo_handler(stream) -> None:  # type: ignore[no-untyped-def]
    while True:
        try:
            data = await stream.read(65536)
        except Exception:  # 0.6.0 raises StreamEOF on close
            break
        if not data:
            break
        await stream.write(data)


def wire_circuit(host, *, hop: bool):  # type: ignore[no-untyped-def]
    proto = CircuitV2Protocol(host, limits=LIMITS, allow_hop=hop)
    host.set_stream_handler(PROTOCOL_ID, proto._handle_hop_stream)  # private API (see spike doc §2.1)
    host.set_stream_handler(STOP_PROTOCOL_ID, proto._handle_stop_stream)
    roles = RelayRole.HOP | RelayRole.STOP if hop else RelayRole.STOP | RelayRole.CLIENT
    return proto, RelayConfig(roles=roles, limits=LIMITS)


def remote_of(host, peer: ID) -> list[tuple[str, int] | None]:  # type: ignore[no-untyped-def]
    out = []
    for c in host.get_network().get_connections(peer):
        raw = getattr(getattr(c, "muxed_conn", None), "secured_conn", None)
        raw = getattr(raw, "conn", raw)
        out.append(raw.get_remote_address() if raw is not None and hasattr(raw, "get_remote_address") else None)
    return out


async def echo_rtts(host, peer: ID, n: int = 30) -> list[float]:  # type: ignore[no-untyped-def]
    s = await host.new_stream(peer, [ECHO])
    payload, rtts = b"x" * 256, []
    for _ in range(n):
        t0 = time.perf_counter()
        await s.write(payload)
        await read_exact(s, len(payload))
        rtts.append((time.perf_counter() - t0) * 1000)
    await s.close()
    return rtts


def stats(xs: list[float]) -> dict[str, float]:
    s = sorted(xs)
    return {"median_ms": round(statistics.median(s), 1), "p95_ms": round(s[max(0, int(len(s) * 0.95) - 1)], 1),
            "min_ms": round(s[0], 1), "n": len(s)}


# ============================================================================ relay
async def run_relay(a: argparse.Namespace) -> None:
    from hypercorn.config import Config
    from hypercorn.trio import serve
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response
    from starlette.routing import Route

    host = new_host(key_pair=keypair_from_seed(persistent_seed(Path(a.key))))
    la = multiaddr.Multiaddr(f"/ip4/0.0.0.0/tcp/{a.port}")
    autonat = AutoNATService(host)  # type: ignore[arg-type]
    nacl_js = (HERE / "vendor" / "nacl-fast.min.js").read_text()

    async def fwd(request: Request) -> Response:
        # Option B: HTTP body -> libp2p stream over the node's own outbound conn.
        peer = ID.from_base58(request.path_params["peer"])
        if not host.get_network().get_connections(peer):
            return JSONResponse({"error": "node offline"}, status_code=502)
        body = await request.body()
        try:
            with trio.fail_after(15):
                s = await host.new_stream(peer, [FWD])
                await write_frame(s, body)
                resp = await read_frame(s)
                await s.close()
        except Exception as e:  # noqa: BLE001  (dead NAT mapping shows up here, see §6.2)
            emit(role="relay", ev="fwd_failed", peer=str(peer), err=type(e).__name__)
            return JSONResponse({"error": f"node unreachable ({type(e).__name__})"}, status_code=504,
                                headers={"access-control-allow-origin": "*"})
        if request.query_params.get("tamper") == "1":  # SPIKE ONLY: simulate a malicious relay
            j = json.loads(resp)
            b = bytearray(bytes.fromhex(j["blob"]))
            b[len(b) // 2] ^= 0x01
            j["blob"] = bytes(b).hex()
            resp = json.dumps(j).encode()
        emit(role="relay", ev="fwd", peer=str(peer), bytes_in=len(body), bytes_out=len(resp))  # metadata only
        return Response(resp, media_type="application/json", headers={"access-control-allow-origin": "*"})

    async def reach(request: Request) -> Response:
        # Honest reachability probe: a FRESH host (no existing conn) dials the
        # node's observed public address. Compare with py-libp2p's AutoNAT,
        # whose _try_dial reuses the existing connection.
        peer = ID.from_base58(request.path_params["peer"])
        observed = [r for r in remote_of(host, peer) if r]
        autonat_says = await autonat._try_dial(peer)
        results = []
        for ip, port in observed:
            for p in sorted({port, int(request.query_params.get("listen_port", port))}):
                probe = new_host()
                ok = False
                async with probe.run([multiaddr.Multiaddr("/ip4/0.0.0.0/tcp/0")]):
                    with trio.move_on_after(5):
                        try:
                            await probe.connect(PeerInfo(peer, [multiaddr.Multiaddr(f"/ip4/{ip}/tcp/{p}")]))
                            ok = True
                        except Exception:
                            ok = False
                results.append({"dial": f"{ip}:{p}", "ok": ok})
        return JSONResponse({"observed": observed, "autonat_try_dial_says_reachable": autonat_says,
                             "fresh_dialback": results})

    async def phone(request: Request) -> Response:
        page = (HERE / "phone.html").read_text().replace("/*NACL*/", nacl_js)
        return HTMLResponse(page)

    app = Starlette(routes=[Route("/n/{peer}", fwd, methods=["POST"]),
                            Route("/reach/{peer}", reach), Route("/p/{peer}", phone)])
    cfg = Config()
    cfg.bind = [f"0.0.0.0:{a.http_port}"]
    cfg.loglevel = "WARNING"

    async with host.run([la]), trio.open_nursery() as n:
        proto, rcfg = wire_circuit(host, hop=True)
        host.set_stream_handler(ECHO, echo_handler)
        host.set_stream_handler(AUTONAT_PROTOCOL_ID, autonat.handle_stream)  # type: ignore[arg-type]
        async with background_trio_service(proto):
            CircuitV2Transport(host, proto, rcfg)
            emit(role="relay", ev="ready", peer_id=str(host.get_id()),
                 libp2p=f"/ip4/<PUBLIC_IP>/tcp/{a.port}/p2p/{host.get_id()}", http_port=a.http_port)
            n.start_soon(lambda: serve(app, cfg))  # type: ignore[arg-type]
            while True:  # connection log: who is connected (metadata the relay inevitably sees)
                await trio.sleep(30)
                emit(role="relay", ev="peers", n=len(host.get_network().connections))


# ============================================================================= home
async def run_home(a: argparse.Namespace) -> None:
    ident = Identity.load_or_create(name="spike-home", path=Path(a.identity))
    host = new_host(key_pair=keypair_from_seed(ident.seed))
    node_x_sk, node_x_pk = x25519_keypair_from_identity(ident)  # existing Onda helper
    relay_info = info_from_p2p_addr(multiaddr.Multiaddr(a.relay))
    la = multiaddr.Multiaddr(f"/ip4/0.0.0.0/tcp/{a.port}")

    async def fwd_handler(stream) -> None:  # type: ignore[no-untyped-def]
        req = await read_frame(stream)
        msg = json.loads(req)
        box = Box(node_x_sk, PublicKey(bytes.fromhex(msg["phone_pub"])))
        prompt = box.decrypt(bytes.fromhex(msg["ct"])).decode()
        enc = bytes(box.encrypt(f"[{ident.name}] ho ricevuto: {prompt}".encode()))
        sig = ident.signing_key.sign(enc + hashlib.sha512(req).digest()).signature  # sha512: tweetnacl has it
        await write_frame(stream, json.dumps({"blob": enc.hex(), "sig": sig.hex()}).encode())
        await stream.close()

    async with host.run([la]), trio.open_nursery() as n:
        host.set_stream_handler(ECHO, echo_handler)
        host.set_stream_handler(FWD, fwd_handler)
        home_autonat = AutoNATService(host)  # type: ignore[arg-type]
        host.set_stream_handler(AUTONAT_PROTOCOL_ID, home_autonat.handle_stream)  # type: ignore[arg-type]
        proto, ccfg = wire_circuit(host, hop=False)
        dcutr = DCUtRProtocol(host) if a.dcutr else None
        async with background_trio_service(proto):
            if dcutr:
                n.start_soon(lambda: _run_service(dcutr))
            tr = CircuitV2Transport(host, proto, ccfg)
            pairing = {"did": ident.did, "x25519": bytes(node_x_pk).hex(), "peer_id": str(host.get_id()),
                       "listen_port": int(host.get_addrs()[0].value_for_protocol("tcp"))}
            emit(role="home", ev="identity", **pairing)
            http_base = a.relay.split("/")[2]
            emit(role="home", ev="phone_url",
                 url=f"http://{http_base}:{a.http_port}/p/{host.get_id()}#did={ident.did}&x={pairing['x25519']}")

            backoff, down_since = 1.0, None
            while True:  # keepalive + reconnect with exponential backoff
                if not host.get_network().get_connections(relay_info.peer_id):
                    if down_since is None:
                        down_since = time.time()
                        emit(role="home", ev="relay_down")
                    try:
                        with trio.fail_after(10):
                            await host.connect(relay_info)
                            s = await host.new_stream(relay_info.peer_id, [PROTOCOL_ID])
                            ok = await tr.reserve(s, relay_info.peer_id, n)
                        rtt = stats(await echo_rtts(host, relay_info.peer_id, 10))
                        emit(role="home", ev="relay_up", reservation_ok=bool(ok),
                             downtime_s=round(time.time() - down_since, 1), home_to_relay_rtt=rtt)
                        down_since, backoff = None, 1.0
                    except Exception as e:  # noqa: BLE001
                        emit(role="home", ev="reconnect_failed", err=type(e).__name__, retry_in_s=backoff)
                        await trio.sleep(backoff)
                        backoff = min(backoff * 2, 30.0)
                        continue
                # Real keepalive (found in §6.2): checking the connection list is not
                # enough, a home NAT drops idle mappings and both ends keep a dead
                # ESTABLISHED socket. Send traffic every KEEPALIVE_S; on failure,
                # drop the conn so the branch above reconnects + re-reserves.
                await trio.sleep(a.keepalive)
                if a.keepalive_off:
                    continue
                try:
                    with trio.fail_after(10):
                        await echo_rtts(host, relay_info.peer_id, 1)
                except Exception as e:  # noqa: BLE001
                    emit(role="home", ev="keepalive_failed", err=type(e).__name__)
                    with trio.move_on_after(5):
                        await host.disconnect(relay_info.peer_id)


async def _run_service(svc) -> None:  # type: ignore[no-untyped-def]
    async with background_trio_service(svc):
        await trio.sleep_forever()


# ============================================================================= peer
async def run_peer(a: argparse.Namespace) -> None:
    host = new_host()
    relay_info = info_from_p2p_addr(multiaddr.Multiaddr(a.relay))
    home = ID.from_base58(a.home)
    out: dict[str, object] = {}
    async with host.run([multiaddr.Multiaddr("/ip4/0.0.0.0/tcp/0")]), trio.open_nursery() as n:
        host.set_stream_handler(ECHO, echo_handler)
        proto, ccfg = wire_circuit(host, hop=False)
        dcutr = DCUtRProtocol(host) if a.dcutr else None
        async with background_trio_service(proto):
            if dcutr:
                n.start_soon(lambda: _run_service(dcutr))
            tr = CircuitV2Transport(host, proto, ccfg)
            await host.connect(relay_info)
            out["peer_to_relay_rtt"] = stats(await echo_rtts(host, relay_info.peer_id))

            # libp2p path: peer -> relay -> home (circuit), node never accepted an inbound TCP conn
            t0 = time.perf_counter()
            await tr.dial(multiaddr.Multiaddr(f"{a.relay}/p2p-circuit/p2p/{home}"))
            out["circuit_dial_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            out["circuit_rtt"] = stats(await echo_rtts(host, home))
            out["conns_to_home_remote"] = remote_of(host, home)

            if dcutr:
                await dcutr.event_started.wait()
                t0 = time.perf_counter()
                ok = await dcutr.initiate_hole_punch(home)
                out["dcutr"] = {"ok": ok, "ms": round((time.perf_counter() - t0) * 1000, 1),
                                "conns_after": remote_of(host, home)}

            # option B path: phone-like HTTP client -> relay -> libp2p stream -> home
            out["option_b"] = await option_b_client(a.http, str(home), a.did, a.x25519)
            n.cancel_scope.cancel()
    emit(role="peer", ev="result", **out)


async def option_b_client(base: str, peer: str, did: str, x_hex: str) -> dict[str, object]:
    phone = PrivateKey.generate()
    box = Box(phone, PublicKey(bytes.fromhex(x_hex)))
    vk = VerifyKey(decode_did_key(did))  # trust only the DID from pairing

    def req(text: str) -> bytes:
        return json.dumps({"phone_pub": bytes(phone.public_key).hex(),
                           "ct": bytes(box.encrypt(text.encode())).hex()}).encode()

    def check(rq: bytes, rs: bytes) -> str | None:
        j = json.loads(rs)
        blob = bytes.fromhex(j["blob"])
        try:
            vk.verify(blob + hashlib.sha512(rq).digest(), bytes.fromhex(j["sig"]))
        except Exception:  # noqa: BLE001
            return None
        return box.decrypt(blob).decode()

    lat, url = [], f"{base}/n/{peer}"
    async with httpx.AsyncClient(timeout=30) as c:
        for i in range(30):
            rq = req(f"ping {i}")
            t0 = time.perf_counter()
            rs = (await c.post(url, content=rq)).content
            lat.append((time.perf_counter() - t0) * 1000)
            assert check(rq, rs) is not None, "valid reply rejected"
        rq = req("tamper")
        tampered_ok = check(rq, (await c.post(url + "?tamper=1", content=rq)).content) is not None
    return {"http_e2e": stats(lat), "tampered_reply_accepted": tampered_ok}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("role", choices=["relay", "home", "peer"])
    p.add_argument("--key", default="relay.key")
    p.add_argument("--identity", default="home-identity.json")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--http-port", type=int, default=8080)
    p.add_argument("--relay")
    p.add_argument("--home")
    p.add_argument("--http")
    p.add_argument("--did")
    p.add_argument("--x25519")
    p.add_argument("--dcutr", action="store_true")
    p.add_argument("--keepalive", type=float, default=15.0, help="home: seconds between keepalive echoes")
    p.add_argument("--keepalive-off", action="store_true", help="home: reproduce the §6.2 dead-mapping bug")
    a = p.parse_args()
    if a.port is None:
        a.port = 4001 if a.role == "relay" else 0
    trio.run({"relay": run_relay, "home": run_home, "peer": run_peer}[a.role], a)


if __name__ == "__main__":
    main()
