# Onda v0.3 — M0 spike experiments

> **Not production code.** Everything in this directory is throwaway
> experiment code written to answer the questions in
> [`docs/v0.3-spike.md`](../../docs/v0.3-spike.md). It is not packaged, not
> imported by `src/` or `tests/`, not covered by `make test` / `make lint` /
> `make typecheck`, and it takes shortcuts on purpose (private py-libp2p APIs,
> no auth on the relay HTTP endpoints, a `?tamper=1` switch that corrupts
> replies, plain HTTP, hardcoded ports). Do not deploy it or copy it into
> `src/` as is; the production implementation lands in M1–M5 behind
> `OndaSettings` flags.

Each result in the spike doc names the command that reproduces it.

| Dir | Question | Run |
|---|---|---|
| `01_relay_v2/` | Circuit Relay v2 server + client in py-libp2p 0.6.0 / 0.8.1 | `make relay-loopback` |
| `02_nat/` | Real NAT: relay on a VPS, node behind home NAT, peer / phone on mobile | see `nat.py --help`, `vps_setup.sh`, doc §6 |
| `03_http_trio/` | libp2p + IPC + Starlette/Hypercorn in one trio nursery | `make event-loop` |
| `04_browser/` | PyNaCl ↔ tweetnacl interop | `make crypto-interop` |
| `05_browser_libp2p/` | js-libp2p in real browsers (WebRTC, WebTransport, WS + relay) | `make browser`, `make browser-all`, `make features` |
| `06_option_b/` | Option B prototype (single process) | `make option-b` |
| `07_bench/` | Ollama CPU benchmark for the N150 (deferred) | `bash 07_bench/bench_llm.sh` on the device |
| `08_wheels/` | Installer: fastecdsa 2.3.2 wheels with GMP inside (Linux x86_64/arm64, macOS Intel/ARM, py3.12/3.13), installed with no compiler | push to `spike/fastecdsa-wheels` (`.github/workflows/wheels-spike.yml`) |

Setup: `make setup` creates isolated venvs (`.venv060`, `.venv081`) and
installs JS deps; it never touches the repo's `.venv`.
