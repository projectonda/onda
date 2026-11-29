"""Spike 06: option B end-to-end mini prototype, single process, loopback.

    phone (httpx)  --HTTP POST /n/<peer-id>-->  relay  --libp2p stream-->  home node
                                              (Starlette on        (dialed OUT to the
                                               hypercorn.trio +      relay; relay reuses
                                               libp2p host)          that same conn)

* The home node connects OUTBOUND to the relay (no listener reachable by the
  phone, no port forwarding). The relay opens a stream back over that same
  connection; libp2p connections are bidirectional, no Circuit Relay needed.
* Payload: phone->node NaCl box; node->phone NaCl box + Ed25519 signature by
  the node's identity key over (nonce||ciphertext||request-hash). The relay
  only ever handles bytes it cannot read or forge.
* Real Onda code: the node's keys come from onda.identity.Identity, and the
  libp2p host is keyed from the same seed (as in src/onda/transport.py), so
  the peer id in the URL is the node's did:key in libp2p form.

Measures: added latency of the relay hop (HTTP->stream->HTTP) vs calling the
node handler directly, and the tamper case (relay flips one byte).

Run: spikes/v0.3/.venv081/bin/python spikes/v0.3/06_option_b/proto.py
"""

from __future__ import annotations

import hashlib
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

import httpx
import multiaddr
import trio
from hypercorn.config import Config
from hypercorn.trio import serve
from libp2p import new_host
from libp2p.crypto.ed25519 import Ed25519PrivateKey
from libp2p.crypto.keys import KeyPair
from libp2p.custom_types import TProtocol
from libp2p.peer.id import ID
from libp2p.peer.peerinfo import info_from_p2p_addr
from nacl.public import Box, PrivateKey, PublicKey
from nacl.signing import VerifyKey
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from onda.identity import Identity, decode_did_key  # noqa: E402

FWD = TProtocol("/onda/relay-fwd/0.0.1-spike")
HTTP_PORT = 18090
MAX = 1 << 20


async def read_frame(stream) -> bytes:  # type: ignore[no-untyped-def]
    hdr = b""
    while len(hdr) < 4:
        hdr += await stream.read(4 - len(hdr))
    n = int.from_bytes(hdr, "big")
    if n > MAX:
        raise ValueError("frame too large")
    buf = b""
    while len(buf) < n:
        buf += await stream.read(n - len(buf))
    return buf


async def write_frame(stream, data: bytes) -> None:  # type: ignore[no-untyped-def]
    await stream.write(len(data).to_bytes(4, "big") + data)


async def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    ident = Identity.load_or_create(name="home", path=tmp / "identity.json")
    node_x = PrivateKey.generate()  # X25519 published in the pairing QR (M3)
    node_sign = ident  # Ed25519 = did:key
    kp_priv = Ed25519PrivateKey.from_bytes(ident.seed)
    node_host = new_host(key_pair=KeyPair(kp_priv, kp_priv.get_public_key()))
    relay_host = new_host()
    tamper = {"on": False}

    # ---- home node: decrypt, "LLM", encrypt+sign --------------------------
    def node_logic(req_blob: bytes) -> bytes:
        msg = json.loads(req_blob)
        phone_pub = PublicKey(bytes.fromhex(msg["phone_pub"]))
        box = Box(node_x, phone_pub)
        prompt = box.decrypt(bytes.fromhex(msg["ct"])).decode()
        answer = f"risposta a: {prompt}"
        enc = box.encrypt(answer.encode())
        req_hash = hashlib.sha256(req_blob).digest()  # binds reply to request (anti-replay/swap)
        signed = bytes(enc) + req_hash
        sig = node_sign.signing_key.sign(signed).signature
        return json.dumps({"blob": bytes(enc).hex(), "sig": sig.hex()}).encode()

    async def fwd_handler(stream):  # type: ignore[no-untyped-def]
        req = await read_frame(stream)
        await write_frame(stream, node_logic(req))
        await stream.close()

    # ---- relay: HTTP <-> libp2p stream, sees only ciphertext ---------------
    async def relay_endpoint(request: Request) -> Response:
        peer = ID.from_base58(request.path_params["peer"])
        if not relay_host.get_network().get_connections(peer):
            return JSONResponse({"error": "node offline"}, status_code=502)
        body = await request.body()
        s = await relay_host.new_stream(peer, [FWD])
        await write_frame(s, body)
        resp = await read_frame(s)
        if tamper["on"]:
            j = json.loads(resp)
            b = bytearray(bytes.fromhex(j["blob"]))
            b[len(b) // 2] ^= 0x01
            j["blob"] = bytes(b).hex()
            resp = json.dumps(j).encode()
        return Response(resp, media_type="application/octet-stream")

    app = Starlette(routes=[Route("/n/{peer}", relay_endpoint, methods=["POST"])])
    cfg = Config()
    cfg.bind = [f"127.0.0.1:{HTTP_PORT}"]
    cfg.loglevel = "WARNING"

    lo = multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")
    out: dict = {}
    async with relay_host.run([lo]), node_host.run([multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")]), \
            trio.open_nursery() as n:
        node_host.set_stream_handler(FWD, fwd_handler)
        shutdown = trio.Event()
        n.start_soon(lambda: serve(app, cfg, shutdown_trigger=shutdown.wait))  # type: ignore[arg-type]
        # Outbound only: node dials the relay. Relay never learns a dialable node addr.
        await node_host.connect(info_from_p2p_addr(relay_host.get_addrs()[0]))
        await trio.sleep(0.5)
        out["node_peer_id"] = str(node_host.get_id())
        out["node_did"] = ident.did

        # ---- phone ----------------------------------------------------------
        phone = PrivateKey.generate()
        pbox = Box(phone, node_x.public_key)
        # The phone knows ONLY the DID string (from the pairing QR); it derives
        # the verify key from it, never trusting anything the relay says.
        node_vk = VerifyKey(decode_did_key(ident.did))

        def make_req(text: str) -> bytes:
            return json.dumps({"phone_pub": bytes(phone.public_key).hex(),
                               "ct": bytes(pbox.encrypt(text.encode())).hex()}).encode()

        def check(req: bytes, resp: bytes) -> str | None:
            j = json.loads(resp)
            blob = bytes.fromhex(j["blob"])
            try:
                node_vk.verify(blob + hashlib.sha256(req).digest(), bytes.fromhex(j["sig"]))
            except Exception:
                return None
            return pbox.decrypt(blob).decode()

        url = f"http://127.0.0.1:{HTTP_PORT}/n/{node_host.get_id()}"
        via_relay, direct = [], []
        async with httpx.AsyncClient() as c:
            for i in range(50):
                req = make_req(f"ciao {i}")
                t0 = time.perf_counter()
                r = await c.post(url, content=req)
                via_relay.append((time.perf_counter() - t0) * 1000)
                assert check(req, r.content) == f"risposta a: ciao {i}"
                t0 = time.perf_counter()
                node_logic(req)
                direct.append((time.perf_counter() - t0) * 1000)
            tamper["on"] = True
            req = make_req("manomesso?")
            r = await c.post(url, content=req)
            out["tampered_reply_accepted"] = check(req, r.content) is not None
            tamper["on"] = False
            # replay/swap: an old valid reply presented for a NEW request must fail
            old_req = make_req("vecchia")
            old_resp = (await c.post(url, content=old_req)).content
            out["swapped_reply_accepted"] = check(make_req("nuova"), old_resp) is not None

        out["e2e_ms_median_via_relay"] = round(statistics.median(via_relay), 2)
        out["e2e_ms_p95_via_relay"] = round(sorted(via_relay)[47], 2)
        out["node_logic_ms_median"] = round(statistics.median(direct), 3)
        out["relay_added_ms_median"] = round(statistics.median(via_relay) - statistics.median(direct), 2)
        shutdown.set()
        n.cancel_scope.cancel()

    print(json.dumps(out, indent=2))
    ok = not out["tampered_reply_accepted"] and not out["swapped_reply_accepted"]
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    trio.run(main)
