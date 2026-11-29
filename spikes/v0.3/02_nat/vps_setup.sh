#!/usr/bin/env bash
# Spike 02: bootstrap the relay on a fresh Debian 13 VPS (run as root or with sudo).
# Copies nothing itself: rsync the repo first, e.g.
#   rsync -a --exclude .venv --exclude 'spikes/v0.3/.venv*' --exclude node_modules ./ root@<VPS>:/opt/onda-spike/
# then: bash /opt/onda-spike/spikes/v0.3/02_nat/vps_setup.sh
set -euo pipefail
ROOT=/opt/onda-spike
apt-get update -qq
# build deps: py-libp2p 0.6.0 pulls fastecdsa (needs gmp) and coincurve
apt-get install -y -qq python3 python3-venv python3-dev build-essential libgmp-dev pkg-config >/dev/null
python3 --version
python3 -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" -q install --upgrade pip
"$ROOT/.venv/bin/pip" -q install "libp2p==0.6.0" "hypercorn[trio]" starlette httpx pynacl structlog pydantic-settings typer
"$ROOT/.venv/bin/python" -c "import libp2p, sys; print('libp2p', __import__('importlib.metadata').metadata.version('libp2p'), 'on', sys.version.split()[0])"
echo "start the relay with:"
echo "  cd $ROOT/spikes/v0.3 && $ROOT/.venv/bin/python 02_nat/nat.py relay --key /root/relay.key"
