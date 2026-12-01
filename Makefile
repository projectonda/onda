.PHONY: install demo test test-no-llm lint typecheck clean help deb verify-deb

PYTHON ?= python3
VENV   ?= .venv
PIP    := $(VENV)/bin/pip
PY     := $(VENV)/bin/python
PYTEST := $(VENV)/bin/pytest

help:
	@echo "Onda v0.1 — Makefile targets"
	@echo "  make install      create venv and install package + dev deps"
	@echo "  make demo         run the two-node demo from examples/"
	@echo "  make test         run the full pytest suite"
	@echo "  make test-no-llm  run unit tests only (skip Ollama-dependent ones)"
	@echo "  make lint         ruff lint"
	@echo "  make typecheck    mypy on src/"
	@echo "  make clean        remove venv and caches"
	@echo "  make deb          build dist/onda_*.deb (on Debian 13 amd64 only)"
	@echo "  make verify-deb   verify the .deb on a target: SSH=user@host [PORT=22] [DEB=dist/onda_*.deb]"

$(VENV)/bin/python:
	$(PYTHON) -m venv $(VENV)
	$(PIP) install --upgrade pip wheel

install: $(VENV)/bin/python
	$(PIP) install -e ".[dev]"
	@echo ""
	@echo "Installed. Activate with: source $(VENV)/bin/activate"
	@echo "Then run: onda --help"

demo:
	@bash examples/demo_two_nodes.sh

test:
	$(PYTEST) -v

test-no-llm:
	ONDA_LLM_BACKEND=echo $(PYTEST) -v -m "not requires_ollama"

lint:
	$(VENV)/bin/ruff check src tests

typecheck:
	$(VENV)/bin/mypy src

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache .mypy_cache
	find . -type d -name __pycache__ -exec rm -rf {} +

# ---- Debian package (M1) ---------------------------------------------------
# Build on Debian 13 amd64; verify against a clean Debian 13 machine over SSH.
# See docs/packaging.md.

deb:
	packaging/deb/build.sh

PORT ?= 22
DEB  ?= $(firstword $(wildcard dist/onda_*_amd64.deb))

verify-deb:
	@test -n "$(SSH)" || { echo "usage: make verify-deb SSH=user@host [PORT=22] [DEB=dist/onda_..._amd64.deb]"; exit 2; }
	@test -n "$(DEB)" || { echo "no .deb found in dist/ (run make deb on Debian 13, or pass DEB=...)"; exit 2; }
	scripts/verify_deb.sh --ssh $(SSH) --port $(PORT) $(DEB)
