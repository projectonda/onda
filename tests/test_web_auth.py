"""v0.3 web UI, part 1: access control (password, setup code, sessions,
throttling, security headers, Host/CSRF checks) and node/CLI wiring."""

from __future__ import annotations

import socket
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import trio
from argon2 import PasswordHasher
from typer.testing import CliRunner

from onda import cli
from onda.config import OndaSettings
from onda.ipc import IPCError
from onda.node import Node
from onda.web import WebUI
from onda.web.app import SECURITY_HEADERS, SESSION_COOKIE, host_allowed, same_origin
from onda.web.auth import (
    COMMON_PASSWORDS,
    MIN_PASSWORD_LEN,
    SETUP_CODE_ALPHABET,
    AuthStore,
    LoginThrottle,
    PasswordRejected,
    format_setup_code,
    new_setup_code,
    normalize_setup_code,
    validate_password,
)

# Minimal argon2id cost so the suite stays fast; production uses argon2-cffi's
# RFC 9106 low-memory defaults (64 MiB, t=3, p=4), checked separately.
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery"
BASE = "http://onda.local:7466"
JSON = {"content-type": "application/json"}


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def web_settings(settings_factory: Callable[..., OndaSettings]) -> OndaSettings:
    return settings_factory(name="casa", web_enabled=True)


@pytest.fixture
def web(web_settings: OndaSettings, clock: Clock) -> Iterator[WebUI]:
    ui = WebUI(web_settings, hasher=FAST, clock=clock)
    yield ui
    ui.close()


def _client(web: WebUI, ip: str = "192.168.1.20") -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=web.app, client=(ip, 50000))
    return httpx.AsyncClient(transport=transport, base_url=BASE)


def _code(web: WebUI) -> str:
    code = web.setup_code()
    assert code is not None
    return code


async def _set_up(c: httpx.AsyncClient, web: WebUI) -> httpx.Response:
    return await c.post("/api/setup", json={"setup_code": _code(web), "password": GOOD})


# ---- Password policy -------------------------------------------------------------


@pytest.mark.parametrize(
    ("password", "reason"),
    [
        ("short", "too_short"),
        ("123456789", "too_short"),  # 9 characters
        ("x" * 1025, "too_long"),
        ("password123", "common"),
        ("PassWord 123", "common"),  # case and spaces ignored
        ("QWERTYUIOP", "common"),
        ("casa", "too_short"),
        (None, "invalid"),
        (1234567890, "invalid"),
    ],
)
def test_password_rejected(password: Any, reason: str) -> None:
    with pytest.raises(PasswordRejected) as ei:
        validate_password(password, node_name="casa")
    assert ei.value.code == reason


def test_password_cannot_be_the_node_name() -> None:
    with pytest.raises(PasswordRejected) as ei:
        validate_password("Casa Rossi Torino", node_name="casarossitorino")
    assert ei.value.code == "node_name"


def test_password_rules_have_no_composition_requirement() -> None:
    # 10 characters, all lower-case letters, no digit or symbol: accepted.
    assert validate_password("tramontana", node_name="casa") == "tramontana"
    assert MIN_PASSWORD_LEN == 10


def test_password_is_nfc_normalized() -> None:
    decomposed = "perché no, davvero"
    assert validate_password(decomposed, node_name="casa") == "perché no, davvero"


def test_common_list_is_usable() -> None:
    for pw in COMMON_PASSWORDS:
        assert len(pw) >= MIN_PASSWORD_LEN and pw == "".join(pw.split()).casefold()


# ---- Setup code -----------------------------------------------------------------------


def test_setup_code_shape() -> None:
    for _ in range(200):
        code = new_setup_code()
        assert len(code) == 8 and set(code) <= set(SETUP_CODE_ALPHABET)
    assert not set("01OIL") & set(SETUP_CODE_ALPHABET)
    assert format_setup_code("ABCDEFGH") == "ABCD-EFGH"
    assert normalize_setup_code(" abcd-efgh ") == "ABCDEFGH"
    assert normalize_setup_code(None) == ""


# ---- Store ------------------------------------------------------------------------------


def test_auth_store_file_is_private_and_holds_no_raw_token(tmp_path: Path) -> None:
    path = tmp_path / "node" / "auth.sqlite"
    store = AuthStore(path)
    assert not path.exists()  # nothing until first use
    code = store.ensure_setup_code()
    assert code is not None and store.ensure_setup_code() == code  # stable
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    token = store.create_session(now=10.0, ttl_s=100.0)
    store.close()

    raw = sqlite3.connect(str(path))
    stored = [r[0] for r in raw.execute("SELECT token_sha256 FROM sessions")]
    raw.close()
    assert len(stored) == 1 and stored[0] != token and len(stored[0]) == 64
    assert token.encode() not in path.read_bytes()

    reopened = AuthStore(path)
    assert reopened.ensure_setup_code() == code  # survives a restart
    reopened.close()


def test_sessions_expire_and_are_capped(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.sqlite")
    t = store.create_session(now=0.0, ttl_s=1000.0)
    assert store.check_session(t, now=50.0, idle_s=100.0)
    assert not store.check_session(t, now=200.0, idle_s=100.0)  # idle too long
    t2 = store.create_session(now=0.0, ttl_s=1000.0)
    for now in range(90, 1000, 90):
        assert store.check_session(t2, now=float(now), idle_s=100.0)
    assert not store.check_session(t2, now=1000.0, idle_s=100.0)  # absolute expiry
    assert not store.check_session("forged", now=0.0, idle_s=100.0)
    assert not store.check_session("é" * 10, now=0.0, idle_s=100.0)
    assert not store.check_session(None, now=0.0, idle_s=100.0)

    tokens = [store.create_session(now=float(i), ttl_s=10_000.0) for i in range(25)]
    assert store.session_count() == AuthStore.MAX_SESSIONS
    assert not store.check_session(tokens[0], now=30.0, idle_s=10_000.0)
    assert store.check_session(tokens[-1], now=30.0, idle_s=10_000.0)
    store.close()


# ---- Throttle -----------------------------------------------------------------------------


def test_throttle_backs_off_per_client_and_globally() -> None:
    th = LoginThrottle()
    for i in range(5):
        assert th.retry_after("a", 100.0 + i) == 0
        th.failure("a", 100.0 + i)
    assert th.retry_after("a", 104.0) == pytest.approx(1.0)  # 2**0 after the 5th
    th.failure("a", 106.0)
    assert th.retry_after("a", 106.0) == pytest.approx(2.0)
    assert th.retry_after("b", 106.0) == 0  # other clients unaffected
    th.success("a")
    assert th.retry_after("a", 106.0) == 0

    for _ in range(20):
        th.failure("c", 200.0)
    assert th.retry_after("c", 200.0) == pytest.approx(300.0)  # capped
    assert th.retry_after("c", 200.0 + 3601) == 0  # forgotten after an hour

    g = LoginThrottle(global_limit=10)
    for i in range(10):
        g.failure(f"10.0.0.{i}", 500.0)
    assert g.retry_after("10.9.9.9", 500.0) == pytest.approx(60.0)
    assert g.retry_after("10.9.9.9", 500.0 + 601) == 0


def test_production_hasher_uses_rfc9106_low_memory_profile(web_settings: OndaSettings) -> None:
    ui = WebUI(web_settings)
    try:
        h = ui.auth.hasher
        assert (h.time_cost, h.memory_cost, h.parallelism) == (3, 65536, 4)
        assert h.type.name == "ID"
    finally:
        ui.close()


# ---- HTTP API -------------------------------------------------------------------------------


@pytest.mark.trio
async def test_setup_flow(web: WebUI) -> None:
    async with _client(web) as c:
        r = await c.get("/api/status")
        body = r.json()
        assert set(body.pop("commands")) == {"onda", "env_file", "restart"}
        assert body == {"setup_required": True, "authenticated": False, "node": "casa"}
        assert (await c.post("/api/login", json={"password": GOOD})).status_code == 409

        r = await c.post("/api/setup", json={"setup_code": "ZZZZ-ZZZZ", "password": GOOD})
        assert (r.status_code, r.json()["error"]) == (403, "bad_setup_code")

        r = await c.post("/api/setup", json={"setup_code": _code(web), "password": "casa"})
        assert (r.status_code, r.json()) == (400, {"error": "password_rejected", "reason": "too_short"})

        code = _code(web).lower().replace("-", " ")  # as typed on a phone
        r = await c.post("/api/setup", json={"setup_code": code, "password": GOOD})
        assert r.status_code == 201
        cookie = r.headers["set-cookie"]
        assert f"{SESSION_COOKIE}=" in cookie
        low = cookie.lower()
        assert "httponly" in low and "samesite=strict" in low and "path=/" in low
        assert "secure" not in low  # plain HTTP on the LAN (decision D4)

        assert (await c.get("/api/status")).json()["authenticated"] is True
        assert (await c.get("/api/session")).status_code == 200
        assert web.setup_code() is None
        r = await c.post("/api/setup", json={"setup_code": "ABCD-EFGH", "password": GOOD})
        assert r.status_code == 409


@pytest.mark.trio
async def test_wrong_setup_codes_are_throttled(web: WebUI) -> None:
    async with _client(web) as c:
        for _ in range(5):
            r = await c.post("/api/setup", json={"setup_code": "WRONGCOD", "password": GOOD})
            assert r.status_code == 403
        r = await c.post("/api/setup", json={"setup_code": _code(web), "password": GOOD})
        assert r.status_code == 429  # even the right code must wait
        assert r.headers["retry-after"] == "1"
    async with _client(web, ip="192.168.1.21") as other:
        assert (await _set_up(other, web)).status_code == 201


@pytest.mark.trio
async def test_login_logout_and_throttle(web: WebUI, clock: Clock) -> None:
    async with _client(web) as c:
        await _set_up(c, web)
        await c.post("/api/logout", json={})
        assert (await c.get("/api/session")).status_code == 401

        for _ in range(5):
            assert (await c.post("/api/login", json={"password": "nope nope nope"})).status_code == 401
        assert (await c.post("/api/login", json={"password": GOOD})).status_code == 429
        clock.t += 2
        r = await c.post("/api/login", json={"password": GOOD})
        assert r.status_code == 200
        assert (await c.get("/api/session")).status_code == 200


@pytest.mark.trio
async def test_change_password_ends_other_sessions(web: WebUI) -> None:
    async with _client(web) as phone, _client(web, ip="192.168.1.30") as laptop:
        await _set_up(phone, web)
        assert (await laptop.post("/api/login", json={"password": GOOD})).status_code == 200

        r = await phone.post(
            "/api/password", json={"current_password": "wrong wrong wrong", "new_password": "x" * 12}
        )
        assert r.status_code == 401
        r = await phone.post("/api/password", json={"current_password": GOOD, "new_password": "casa"})
        assert r.json() == {"error": "password_rejected", "reason": "too_short"}

        r = await phone.post(
            "/api/password", json={"current_password": GOOD, "new_password": "libeccio di marzo"}
        )
        assert r.status_code == 200
        assert (await phone.get("/api/session")).status_code == 200  # new session
        assert (await laptop.get("/api/session")).status_code == 401  # ended
        assert (await laptop.post("/api/login", json={"password": GOOD})).status_code == 401
        r = await laptop.post("/api/login", json={"password": "libeccio di marzo"})
        assert r.status_code == 200


@pytest.mark.trio
async def test_session_expiry_over_http(web: WebUI, clock: Clock) -> None:
    async with _client(web) as c:
        await _set_up(c, web)
        clock.t += web.settings.web_session_idle_s + 1
        assert (await c.get("/api/session")).status_code == 401


@pytest.mark.trio
async def test_tampered_cookie_is_rejected(web: WebUI) -> None:
    async with _client(web) as c:
        await _set_up(c, web)
        c.cookies.set(SESSION_COOKIE, "A" * 43, domain="onda.local")
        assert (await c.get("/api/session")).status_code == 401


# ---- Security headers, Host and CSRF checks ------------------------------------------------


@pytest.mark.trio
async def test_security_headers_on_every_response(web: WebUI) -> None:
    async with _client(web) as c:
        for r in (
            await c.get("/api/status"),
            await c.get("/nope"),
            await c.post("/api/login", content="x", headers={"content-type": "text/plain"}),
            await c.get("/api/status", headers={"host": "evil.example"}),
        ):
            for k, v in SECURITY_HEADERS.items():
                assert r.headers.get(k) == v, (r.request.url, k)
            assert "server" not in r.headers
        assert (await c.get("/api/status")).headers["cache-control"] == "no-store"
    csp = SECURITY_HEADERS["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("192.168.1.5:7466", True),
        ("10.0.0.2", True),
        ("[::1]:7466", True),
        ("[fe80::1]", True),
        ("localhost:7466", True),
        ("app.localhost", True),
        ("onda.local:7466", True),
        ("Onda.Local.", True),
        ("evil.example", False),
        ("onda.local.evil.example", False),
        ("192.168.1.5.nip.io", False),
        ("", False),
        ("::1", False),
        ("[::1", False),
    ],
)
def test_host_check(host: str, ok: bool) -> None:
    assert host_allowed(host) is ok


def test_extra_allowed_hosts() -> None:
    assert host_allowed("box.home.arpa:7466", frozenset({"box.home.arpa"}))
    assert not host_allowed("box.home.arpa:7466")


def test_same_origin() -> None:
    assert same_origin("http://onda.local:7466", "onda.local:7466")
    assert not same_origin("http://onda.local:7466", "onda.local:8080")
    assert not same_origin("https://evil.example", "onda.local:7466")
    assert not same_origin("null", "onda.local:7466")
    assert not same_origin("file://", "onda.local:7466")


@pytest.mark.trio
async def test_rebinding_and_csrf_are_refused(web: WebUI) -> None:
    async with _client(web) as c:
        r = await c.get("/api/status", headers={"host": "attacker.example"})
        assert (r.status_code, r.json()) == (400, {"error": "bad_host"})

        setup = {"setup_code": _code(web), "password": GOOD}
        for headers, status in [
            ({"content-type": "text/plain"}, 415),
            ({"content-type": "application/x-www-form-urlencoded"}, 415),
            ({**JSON, "origin": "http://attacker.example"}, 403),
            ({**JSON, "origin": "null"}, 403),
            ({**JSON, "sec-fetch-site": "cross-site"}, 403),
        ]:
            r = await c.post("/api/setup", json=setup, headers=headers)
            assert r.status_code == status, headers
        assert web.auth.setup_required  # nothing got through
        r = await c.post("/api/setup", json=setup, headers={"origin": BASE})
        assert r.status_code == 201


@pytest.mark.trio
async def test_body_limits(web: WebUI) -> None:
    async with _client(web) as c:
        r = await c.post("/api/login", content=b"{" + b" " * 20_000 + b"}", headers=JSON)
        assert r.status_code in (409, 413)  # setup first: 409 before the body is read
        await _set_up(c, web)
        r = await c.post("/api/login", content=b'{"password": "' + b"a" * 20_000 + b'"}', headers=JSON)
        assert (r.status_code, r.json()["error"]) == (413, "body_too_large")
        r = await c.post("/api/login", content=b"not json", headers=JSON)
        assert (r.status_code, r.json()["error"]) == (400, "bad_json")
        r = await c.post("/api/login", content=b"[1, 2]", headers=JSON)
        assert (r.status_code, r.json()["error"]) == (400, "bad_json")


# ---- Node and CLI wiring ----------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.trio
async def test_web_off_by_default_changes_nothing(settings_factory: Callable[..., OndaSettings]) -> None:
    settings = settings_factory()
    assert settings.web_enabled is False and settings.web_host == "127.0.0.1"
    assert settings.web_port == 7466
    node = Node(settings)
    assert node.web is None
    assert not settings.auth_path.exists()
    with pytest.raises(IPCError) as ei:
        await node._ipc_web_setup_code({})
    assert ei.value.code == "web_disabled"


@pytest.mark.trio
async def test_node_ipc_setup_code_and_passwd(settings_factory: Callable[..., OndaSettings]) -> None:
    node = Node(settings_factory(name="casa", web_enabled=True))
    assert node.web is not None
    node.web.auth.hasher = FAST
    code = (await node._ipc_web_setup_code({}))["setup_code"]
    assert len(code) == 9 and code[4] == "-"
    assert (await node._ipc_web_setup_code({}))["setup_code"] == code  # stable

    with pytest.raises(IPCError) as ei:
        await node._ipc_web_set_password({"password": "casa"})
    assert ei.value.code == "password_too_short"
    with pytest.raises(IPCError) as ei:
        await node._ipc_web_set_password({"password": "Password 123"})
    assert ei.value.code == "password_common"

    assert (await node._ipc_web_set_password({"password": GOOD}))["ok"] is True
    assert (await node._ipc_web_setup_code({}))["setup_code"] is None
    assert await node.web.auth.verify_password(GOOD)


def test_missing_web_extra_gives_a_clear_error(
    settings_factory: Callable[..., OndaSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "onda.web", None)  # import fails like a missing extra
    with pytest.raises(RuntimeError, match=r"onda\[web\]"):
        Node(settings_factory(web_enabled=True))


@pytest.mark.trio
async def test_served_by_hypercorn_on_loopback(web_settings: OndaSettings) -> None:
    settings = web_settings.model_copy(update={"web_port": _free_port()})
    ui = WebUI(settings, hasher=FAST)
    try:
        async with trio.open_nursery() as nursery:
            bound = await nursery.start(ui.serve)
            assert bound == [f"http://127.0.0.1:{settings.web_port}"]
            async with httpx.AsyncClient() as c:
                r = await c.get(f"http://127.0.0.1:{settings.web_port}/api/status")
            assert r.status_code == 200 and r.json()["setup_required"] is True
            assert "server" not in r.headers
            assert r.headers["x-frame-options"] == "DENY"
            nursery.cancel_scope.cancel()
    finally:
        ui.close()


@pytest.fixture
def fake_ipc(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any] | None]]:
    calls: list[tuple[str, dict[str, Any] | None]] = []
    replies: dict[str, dict[str, Any]] = {
        "web.setup_code": {"setup_code": "ABCD-EFGH"},
        "web.set_password": {"ok": True},
    }

    class FakeClient:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def call(self, method: str, params: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
            calls.append((method, params))
            return replies[method]

    monkeypatch.setattr(cli, "IPCClient", FakeClient)
    return calls


def test_cli_setup_code(fake_ipc: list[tuple[str, dict[str, Any] | None]]) -> None:
    r = CliRunner().invoke(cli.app, ["setup-code", "--name", "casa"])
    assert r.exit_code == 0 and r.output.strip() == "ABCD-EFGH"
    assert fake_ipc == [("web.setup_code", None)]


def test_cli_passwd_prompts_twice_without_echo(
    fake_ipc: list[tuple[str, dict[str, Any] | None]],
) -> None:
    r = CliRunner().invoke(cli.app, ["passwd"], input=f"{GOOD}\n{GOOD}\n")
    assert r.exit_code == 0, r.output
    assert GOOD not in r.output  # hidden input
    assert fake_ipc == [("web.set_password", {"password": GOOD})]

    fake_ipc.clear()
    r = CliRunner().invoke(cli.app, ["passwd"], input=f"{GOOD}\nsomething else\n{GOOD}\n{GOOD}\n")
    assert r.exit_code == 0
    assert fake_ipc == [("web.set_password", {"password": GOOD})]  # mismatch re-asked
