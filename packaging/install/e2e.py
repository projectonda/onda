"""The whole life of an installed Onda, on a real system: CI runners only.

    ONDA_E2E=1 python packaging/install/e2e.py RELEASE_DIR

Uses the real service manager (launchd or systemd) and the real home folder,
which it clears of Onda at the end: hence the ONDA_E2E switch. Ollama is a
fake server: this checks the installer, not a model. Standard library only.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
DATA = HOME / ".onda"
SHARE = HOME / ".local" / "share" / "onda"
COMMAND = HOME / ".local" / "bin" / "onda"
WEB = "http://127.0.0.1:7466"
PASSWORD = "a long test password"


class Ollama(BaseHTTPRequestHandler):
    models = ["small:1b", "nomic-embed-text:latest"]

    def log_message(self, *args: object) -> None:
        pass

    def _send(self, *lines: object) -> None:
        self.send_response(200)
        self.end_headers()
        for line in lines:
            self.wfile.write(json.dumps(line).encode() + b"\n")

    def do_GET(self) -> None:
        self._send({"models": [{"name": n} for n in self.models]})

    def do_POST(self) -> None:
        json.loads(self.rfile.read(int(self.headers["content-length"])))
        self._send({"message": {"content": "Hello from the model."}}, {"done": True})


class Files(SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass


def serve(port: int, handler: Callable[..., BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def step(text: str) -> None:
    print(f"\n=== {text}", flush=True)


def install(release: Path, *args: str, port: int = 8099) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "ONDA_RELEASE_URL": f"http://127.0.0.1:{port}"}
    r = subprocess.run(
        ["sh", str(release / "install.sh"), "--no-open", *args],
        env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    print(r.stdout, r.stderr, sep="", flush=True)
    return r


def onda(*args: str, answer: str = "") -> subprocess.CompletedProcess[str]:
    r = subprocess.run([str(COMMAND), *args], input=answer, capture_output=True, text=True, check=False)
    print(f"$ onda {' '.join(args)}\n{r.stdout}{r.stderr}", flush=True)
    return r


def did() -> str:
    return str(json.loads(onda("info").stdout)["did"])


def request(path: str, body: object = None, cookie: str = "") -> HTTPResponse:
    headers = {"content-type": "application/json", "cookie": cookie}
    data = None if body is None else json.dumps(body).encode()
    r: HTTPResponse = urllib.request.urlopen(
        urllib.request.Request(WEB + path, data=data, headers=headers), timeout=60
    )
    return r


def nothing_written() -> None:
    for path in (DATA, SHARE, COMMAND):
        assert not path.exists(), f"{path} was created"


def web_is_down() -> None:
    try:
        request("/api/status")
    except urllib.error.URLError:
        return
    raise AssertionError("Onda still answers")


def refused(r: subprocess.CompletedProcess[str], text: str) -> None:
    assert r.returncode != 0 and text in r.stderr, (r.returncode, text)


def main(release: Path) -> None:
    nothing_written()
    serve(8099, functools.partial(Files, directory=str(release)))

    step("no Ollama, no model, busy port: a clear message and nothing written")
    refused(install(release), "Ollama does not answer")
    serve(11434, Ollama)
    models, Ollama.models = Ollama.models, ["nomic-embed-text:latest"]
    refused(install(release), "no chat model")
    Ollama.models = models
    busy = serve(7466, Ollama)
    refused(install(release), "port 7466 is already in use")
    busy.shutdown()
    busy.server_close()
    nothing_written()

    step("an altered file stops the install")
    bad = release.parent / "altered"
    shutil.copytree(release, bad)
    wheel = next(bad.glob("onda-*.whl"))
    wheel.write_bytes(wheel.read_bytes() + b"x")
    serve(8098, functools.partial(Files, directory=str(bad)))
    refused(install(release, port=8098), "wrong hash")
    nothing_written()

    step("install, then the first answer in chat")
    r = install(release)
    assert r.returncode == 0
    code = re.search(r"Setup code: (\S+)", r.stdout)
    assert code is not None
    first = did()
    reply = request("/api/setup", {"setup_code": code[1], "password": PASSWORD})
    cookie = str(reply.headers["set-cookie"]).split(";")[0]
    with request("/api/chat", {"message": "Hello?", "lang": "en"}, cookie) as chat:
        answer = chat.read().decode()
    print(answer)
    assert "Hello from the model." in answer

    step("a second run updates: same identity, password and settings")
    with (DATA / "onda.env").open("a") as fh:
        fh.write("# my note\n")
    r = install(release)
    assert r.returncode == 0 and "Setup code" not in r.stdout
    assert did() == first
    assert "# my note" in (DATA / "onda.env").read_text()
    assert len(list((SHARE / "versions").iterdir())) == 1
    request("/api/login", {"password": PASSWORD}).read()

    step("without the link `current` a new run repairs the installation")
    (SHARE / "current").unlink()
    r = install(release)
    assert r.returncode == 0
    assert did() == first
    request("/api/login", {"password": PASSWORD}).read()

    step("uninstall leaves the data, and the service does not come back")
    names = ("onda.env", "default/identity.json", "default/wizard.json")
    before = {n: (DATA / n).read_bytes() for n in names}
    assert onda("uninstall").returncode == 0
    web_is_down()
    assert not SHARE.exists() and not COMMAND.exists()
    assert before == {n: (DATA / n).read_bytes() for n in names}
    assert (DATA / "default" / "memory.sqlite").exists()

    step("install again finds the same identity; then delete everything")
    assert install(release).returncode == 0
    assert did() == first
    assert onda("uninstall", "--delete-data", answer="wrong\n").returncode != 0
    assert did() == first
    assert onda("uninstall", "--delete-data", answer="default\n").returncode == 0
    web_is_down()
    nothing_written()
    print("\nall good")


if __name__ == "__main__":
    if os.environ.get("ONDA_E2E") != "1":
        raise SystemExit("this deletes ~/.onda: CI runners only (see the first lines)")
    main(Path(sys.argv[1]).resolve())
