#!/usr/bin/env bash
# Development environment without Ollama: a cloud session (claude.ai/code)
# or any fresh clone. Same venv layout as `make install` and as the CI
# "deb-pinned" job, so `make test-no-llm`, `make lint` and `make typecheck`
# work as-is. Tests use the echo backend (the fake model), as in CI.
#
#   scripts/cloud-setup.sh            set up .venv (idempotent)
#   scripts/cloud-setup.sh --check    set up, then run tests, lint, typecheck
#   scripts/cloud-setup.sh --if-remote
#                                     do nothing unless CLAUDE_CODE_REMOTE=true
#                                     (used by the SessionStart hook in
#                                     .claude/settings.json)
#
# Environment: PYTHON=python3.13 to choose the interpreter (default: the
# first of python3.13, python3.12, python3 that is >= 3.12).
#
# Dependencies are pinned with packaging/deb/constraints.txt (the versions
# the .deb ships) so every session gets the same, CI-tested set. Alternative
# considered: newest versions (CI "latest" job); rejected here because a
# session should not start by debugging an upstream release.
set -euo pipefail

mode="setup"
case "${1:-}" in
  --check) mode="check" ;;
  --if-remote)
    if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
      exit 0
    fi
    ;;
  "") ;;
  *) echo "usage: $0 [--check | --if-remote]" >&2; exit 2 ;;
esac

cd "$(dirname "$0")/.."

log() { echo "[cloud-setup] $*" >&2; }

pick_python() {
  if [ -n "${PYTHON:-}" ]; then
    echo "$PYTHON"
    return
  fi
  for candidate in python3.13 python3.12 python3; do
    if command -v "$candidate" >/dev/null 2>&1 &&
      "$candidate" -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' 2>/dev/null; then
      echo "$candidate"
      return
    fi
  done
  log "Python >= 3.12 not found (set PYTHON=...)"
  exit 1
}

# fastecdsa (a py-libp2p dependency) builds against GMP when no wheel
# matches the platform; same requirement as CI and packaging/deb/build.sh.
ensure_gmp() {
  [ "$(uname -s)" = "Linux" ] || return 0
  if [ -e /usr/include/gmp.h ] || [ -e /usr/include/x86_64-linux-gnu/gmp.h ] ||
    [ -e /usr/include/aarch64-linux-gnu/gmp.h ]; then
    return 0
  fi
  command -v apt-get >/dev/null 2>&1 || { log "no gmp.h and no apt-get: install GMP headers by hand"; return 0; }
  local sudo=""
  if [ "$(id -u)" -ne 0 ]; then
    command -v sudo >/dev/null 2>&1 || { log "no gmp.h and no sudo: skipping libgmp-dev"; return 0; }
    sudo="sudo"
  fi
  log "installing libgmp-dev"
  $sudo apt-get update -qq || log "apt-get update failed (continuing)"
  $sudo apt-get install -y -qq --no-install-recommends libgmp-dev || log "libgmp-dev not installed (continuing)"
}

py="$(pick_python)"
log "python: $("$py" --version 2>&1)"
ensure_gmp

if [ ! -x .venv/bin/python ]; then
  "$py" -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip wheel
.venv/bin/pip install -q -e ".[dev]" -c packaging/deb/constraints.txt
.venv/bin/python -c 'import onda, onda.web; print("[cloud-setup] onda", onda.__version__, "installed")' >&2

if [ "$mode" = "check" ]; then
  make test-no-llm
  make lint
  make typecheck
fi
