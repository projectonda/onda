"""From the computer to the phone: address, QR code, who may ask for it."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterator

import httpx
import pytest
import segno
from argon2 import PasswordHasher

from onda import phone
from onda.config import OndaSettings
from onda.web import WebUI

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
ADDRESS = "http://192.168.1.5:7466/"


@pytest.fixture(autouse=True)
def lan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phone, "lan_address", lambda: "192.168.1.5")


@pytest.fixture
def drawn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The text of every QR code drawn."""

    texts: list[str] = []
    real = segno.make_qr

    def make_qr(text: str) -> segno.QRCode:
        texts.append(text)
        return real(text)

    monkeypatch.setattr(segno, "make_qr", make_qr)
    return texts


@pytest.fixture
def web(settings_factory: Callable[..., OndaSettings]) -> Iterator[WebUI]:
    ui = WebUI(settings_factory(name="casa", web_enabled=True, web_host="0.0.0.0"), hasher=FAST)
    yield ui
    ui.close()


def client(web: WebUI, ip: str) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=web.app, client=(ip, 50000))
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7466")


@pytest.mark.parametrize(
    ("host", "url"),
    [
        ("0.0.0.0", ADDRESS),
        ("::", ADDRESS),
        ("192.168.7.7", "http://192.168.7.7:7466/"),
        ("fd00::1", "http://[fd00::1]:7466/"),
        ("127.0.0.1", None),
        ("::1", None),
        ("localhost", None),
    ],
)
def test_page_url(host: str, url: str | None) -> None:
    assert phone.page_url(host, 7466) == url


def test_page_url_without_a_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phone, "lan_address", lambda: None)
    assert phone.page_url("0.0.0.0", 7466) is None


def test_terminal_shows_the_same_modules() -> None:
    text = phone.with_setup_code(ADDRESS, "ABCD-EFGH")
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in phone.qr_lines(text)]
    dark = {" ": (0, 0), "\u2580": (1, 0), "\u2584": (0, 1), "\u2588": (1, 1)}
    shown = [[dark[c][half] for c in line] for line in lines for half in (0, 1)]
    real = [[int(bool(m)) for m in row] for row in segno.make_qr(text).matrix_iter(border=2)]
    assert shown[: len(real)] == real
    assert not any(any(row) for row in shown[len(real) :])


def test_no_qr_code_in_a_file_or_a_narrow_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert phone.terminal_qr(ADDRESS) is None
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setenv("COLUMNS", "80")
    assert phone.terminal_qr(ADDRESS) is not None
    monkeypatch.setenv("COLUMNS", "20")
    assert phone.terminal_qr(ADDRESS) is None


# ---- API --------------------------------------------------------------------------


async def test_setup_code_is_in_the_qr_code_only_until_the_setup(
    web: WebUI, drawn: list[str]
) -> None:
    code = web.setup_code()
    async with client(web, "127.0.0.1") as c:
        r = await c.post("/api/phone", json={"setup_code": code})
        assert r.status_code == 200
        assert r.json()["url"] == ADDRESS and r.json()["with_code"] is True
        assert r.json()["qr"].startswith("data:image/svg+xml")
        assert drawn == [f"{ADDRESS}#setup={code}"]

        ok = await c.post("/api/setup", json={"setup_code": code, "password": "correct horse"})
        assert ok.status_code == 201
        r = await c.post("/api/phone", json={"setup_code": code})
        assert r.json()["with_code"] is False
        assert drawn[1:] == [ADDRESS]


async def test_the_server_never_gives_the_code_out(web: WebUI, drawn: list[str]) -> None:
    code = web.setup_code()
    assert code is not None
    async with client(web, "127.0.0.1") as c:
        for body in ({}, {"setup_code": ""}, {"setup_code": "x" * 33}, {"setup_code": 'A"&<'}):
            r = await c.post("/api/phone", json=body)
            assert r.json()["with_code"] is False
        # A wrong code gets the same answer as the right one.
        r = await c.post("/api/phone", json={"setup_code": "WRONG"})
        assert r.json()["with_code"] is True and code not in r.text
    assert drawn == [ADDRESS] * 4 + [f"{ADDRESS}#setup=WRONG"]


async def test_who_may_ask(web: WebUI, drawn: list[str]) -> None:
    code = web.setup_code()
    async with client(web, "192.168.1.20") as c:
        r = await c.post("/api/phone", json={"setup_code": code})
        assert (r.status_code, r.json()["error"]) == (403, "this_computer_only")
    async with client(web, "::ffff:127.0.0.1") as c:
        assert (await c.post("/api/phone", json={})).status_code == 200
        await c.post("/api/setup", json={"setup_code": code, "password": "correct horse"})
    # After the setup, only who is logged in: also from another computer.
    async with client(web, "127.0.0.1") as c:
        assert (await c.post("/api/phone", json={})).status_code == 401
    async with client(web, "192.168.1.20") as c:
        await c.post("/api/login", json={"password": "correct horse"})
        assert (await c.post("/api/phone", json={})).json()["url"] == ADDRESS


async def test_only_this_computer(settings_factory: Callable[..., OndaSettings]) -> None:
    ui = WebUI(settings_factory(name="casa", web_enabled=True, web_host="127.0.0.1"), hasher=FAST)
    async with client(ui, "127.0.0.1") as c:
        assert (await c.post("/api/phone", json={})).json() == {"url": None}
    ui.close()
