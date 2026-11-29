"""Spike 03: libp2p host + Onda IPCServer + Starlette/Hypercorn in ONE trio nursery.

Question answered: can the v0.3 web UI share the daemon's trio event loop
without a trio<->asyncio bridge?

What it does (single process, single trio loop):
  * host A and host B (py-libp2p) listen on loopback; B pings A every 50 ms
    over a custom stream protocol and records round-trip latency;
  * Onda's real IPCServer (src/onda/ipc.py) serves a unix socket;
  * Starlette app on hypercorn.trio.serve exposes an SSE endpoint that
    streams 40 fake "tokens" with 25 ms spacing;
  * an httpx client (anyio -> trio) consumes the SSE stream while the
    libp2p ping loop and an IPC call run concurrently.

PASS if: SSE yields all tokens, IPC answers, libp2p pings keep flowing during
the stream, and the max ping RTT stays well under 100 ms (no starvation).

Run: python spikes/v0.3/03_http_trio/same_nursery.py   (from repo root)
"""

from __future__ import annotations

import json
import socket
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
from libp2p.custom_types import TProtocol
from libp2p.peer.peerinfo import info_from_p2p_addr
from starlette.applications import Starlette
from starlette.responses import StreamingResponse
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from onda.ipc import IPCServer  # noqa: E402  (real Onda code, unmodified)

PING = TProtocol("/onda-spike/ping/1.0.0")
HTTP_PORT = 18080


async def sse(request):  # type: ignore[no-untyped-def]
    async def gen():  # type: ignore[no-untyped-def]
        for i in range(40):
            await trio.sleep(0.025)  # emulate token cadence of a local LLM
            yield f"data: tok{i}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


app = Starlette(routes=[Route("/sse", sse)])


async def main() -> None:
    rtts: list[float] = []
    ping_during_stream = 0
    streaming = False

    async def echo_handler(stream):  # type: ignore[no-untyped-def]
        while True:
            data = await stream.read(64)
            if not data:
                break
            await stream.write(data)

    host_a = new_host()
    host_b = new_host()
    la = multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")
    lb = multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")

    tmp = Path(tempfile.mkdtemp())
    ipc = IPCServer(tmp / "ipc.sock")

    async def info(_params):  # type: ignore[no-untyped-def]
        return {"ok": True, "t": time.time()}

    ipc.register("info", info)

    cfg = Config()
    cfg.bind = [f"127.0.0.1:{HTTP_PORT}"]
    cfg.loglevel = "WARNING"

    async with host_a.run(listen_addrs=[la]), host_b.run(listen_addrs=[lb]), trio.open_nursery() as n:
        host_a.set_stream_handler(PING, echo_handler)
        addr_a = f"{host_a.get_addrs()[0]}"
        await host_b.connect(info_from_p2p_addr(multiaddr.Multiaddr(addr_a)))
        n.start_soon(ipc.serve)
        shutdown = trio.Event()
        n.start_soon(lambda: serve(app, cfg, shutdown_trigger=shutdown.wait))  # type: ignore[arg-type]

        async def pinger() -> None:
            nonlocal ping_during_stream
            s = await host_b.new_stream(host_a.get_id(), [PING])
            while True:
                t0 = time.perf_counter()
                await s.write(b"ping")
                await s.read(64)
                rtts.append((time.perf_counter() - t0) * 1000)
                if streaming:
                    ping_during_stream += 1
                await trio.sleep(0.05)

        n.start_soon(pinger)
        await trio.sleep(0.5)  # let hypercorn bind

        # IPC call through the real unix socket (blocking socket in a thread
        # to mimic the CLI process).
        def ipc_call() -> dict:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(tmp / "ipc.sock"))
            s.sendall(json.dumps({"method": "info", "params": {}}).encode() + b"\n")
            buf = s.makefile().readline()
            s.close()
            return json.loads(buf)

        ipc_resp = await trio.to_thread.run_sync(ipc_call)

        tokens = 0
        t0 = time.perf_counter()
        streaming = True
        async with httpx.AsyncClient() as client, client.stream(
            "GET", f"http://127.0.0.1:{HTTP_PORT}/sse"
        ) as r:
            async for line in r.aiter_lines():
                if line.startswith("data: tok"):
                    tokens += 1
        streaming = False
        sse_ms = (time.perf_counter() - t0) * 1000

        shutdown.set()
        n.cancel_scope.cancel()

    print(json.dumps({
        "sse_tokens": tokens,
        "sse_total_ms": round(sse_ms, 1),
        "ipc_response_ok": bool(ipc_resp.get("result", {}).get("ok")),
        "libp2p_pings_total": len(rtts),
        "libp2p_pings_during_sse": ping_during_stream,
        "ping_rtt_ms_median": round(statistics.median(rtts), 2),
        "ping_rtt_ms_max": round(max(rtts), 2),
    }, indent=2))
    ok = tokens == 40 and ipc_resp.get("result", {}).get("ok") and ping_during_stream >= 10 and max(rtts) < 100
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    trio.run(main)
