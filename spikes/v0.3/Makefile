# v0.3 spike experiments. Throwaway code: not packaged, not imported by tests.
# Every "works" claim in docs/v0.3-spike.md maps to one target here.
#
#   make -C spikes/v0.3 setup        # isolated venvs (libp2p 0.6.0 and 0.8.1) + JS deps
#   make -C spikes/v0.3 all          # run every loopback experiment
#
# Requires: python3.12 (or 3.13), node >= 20, npm. Never touches the repo's .venv.

PY312 ?= python3.12
V060  := .venv060/bin/python
V081  := .venv081/bin/python
COMMON := "hypercorn[trio]" starlette httpx pynacl structlog pydantic-settings typer

.PHONY: setup all event-loop relay-loopback crypto-interop browser browser-all features option-b

setup:
	$(PY312) -m venv .venv060 && .venv060/bin/pip -q install "libp2p==0.6.0" $(COMMON)
	$(PY312) -m venv .venv081 && .venv081/bin/pip -q install "libp2p[webrtc]==0.8.1" $(COMMON)
	cd 04_browser && npm i --silent
	cd 05_browser_libp2p && npm i --silent && npx playwright install chromium webkit firefox && npm run -s build

all: event-loop relay-loopback crypto-interop browser-all features option-b

event-loop:            ## 03: libp2p + IPCServer + Starlette/Hypercorn(trio) in one nursery
	cd ../.. && spikes/v0.3/$(V060) spikes/v0.3/03_http_trio/same_nursery.py
	cd ../.. && spikes/v0.3/$(V081) spikes/v0.3/03_http_trio/same_nursery.py

relay-loopback:        ## 01: Circuit Relay v2 server+client, loopback
	$(V060) 01_relay_v2/loopback.py
	$(V081) 01_relay_v2/loopback.py

crypto-interop:        ## 04: PyNaCl <-> tweetnacl-js box + Ed25519 + tamper
	cd 04_browser && ../$(V081) crypto_interop.py

browser:               ## 05: js-libp2p in headless Chromium -> py-libp2p 0.8.1
	cd 05_browser_libp2p && node run_browser.mjs

browser-all: browser
	cd 05_browser_libp2p && BROWSER=webkit node run_browser.mjs webtransport wsrelay
	cd 05_browser_libp2p && BROWSER=firefox node run_browser.mjs webtransport wsrelay

features:              ## 05b: secure vs insecure context capabilities (3 engines)
	cd 05_browser_libp2p && node probe_features.mjs

option-b:              ## 06: option B prototype (HTTP relay -> libp2p stream -> node)
	cd ../.. && spikes/v0.3/$(V081) spikes/v0.3/06_option_b/proto.py
