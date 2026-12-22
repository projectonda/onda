"""v0.3 LLM endpoint guard: tiers, confirmations, and the two backends.

No network: hostnames go through a fake resolver and HTTP through
httpx.MockTransport.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from onda.config import OndaSettings
from onda.llm import (
    LLMResponseError,
    OllamaBackend,
    OpenAICompatBackend,
    make_backend,
    preflight_endpoint,
)
from onda.llm_guard import (
    LLMEndpointBlocked,
    LLMHostMalformed,
    check_llm_endpoint,
    classify_host,
)

FAKE_DNS = {
    "gpu-box.lan": ["192.168.1.50"],
    "gpu.local": ["10.0.0.7"],
    "evil.local": ["203.0.113.9"],
    "api.example.com": ["93.184.216.34"],
    "mixed.example": ["192.168.1.2", "8.8.8.8"],
    "v6only.example": ["fd12:3456::1"],
}


def fake_resolve(host: str) -> list[str]:
    if host not in FAKE_DNS:
        raise OSError("NXDOMAIN")
    return FAKE_DNS[host]


# ---- Classification ---------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "tier"),
    [
        ("127.0.0.1", "loopback"),
        ("127.8.9.10", "loopback"),
        ("::1", "loopback"),
        ("[::1]", "loopback"),
        ("localhost", "loopback"),
        ("LOCALHOST.", "loopback"),
        ("ollama.localhost", "loopback"),
        ("::ffff:127.0.0.1", "loopback"),
        ("10.1.2.3", "lan"),
        ("172.16.0.1", "lan"),
        ("172.31.255.255", "lan"),
        ("192.168.0.10", "lan"),
        ("169.254.1.1", "lan"),
        ("fd00::1", "lan"),
        ("fe80::1%eth0", "lan"),
        ("::ffff:192.168.1.1", "lan"),
        ("gpu-box.lan", "lan"),
        ("gpu.local", "lan"),
        ("unresolvable.local", "lan"),
        ("v6only.example", "lan"),
        ("172.32.0.1", "public"),
        ("8.8.8.8", "public"),
        ("100.64.0.1", "public"),  # CGNAT shared space is not the home LAN
        ("api.example.com", "public"),
        ("mixed.example", "public"),  # least local address wins
        ("evil.local", "public"),  # .local name resolving to a public IP
        ("nxdomain.example", "public"),
        ("", "public"),
    ],
)
def test_classify_host(host: str, tier: str) -> None:
    assert classify_host(host, resolve=fake_resolve) == tier


# ---- Malformed hosts --------------------------------------------------------

LABEL_64 = "a" * 64
NAME_OVER_253 = ("a" * 60 + ".") * 5 + "local"

MALFORMED_HOSTS = [
    "a..b",
    "a..local",
    ".a.local",
    "a..localhost",  # was loopback: the resolver never saw it
    ".localhost",
    "localhost..",
    "..",
    f"{LABEL_64}.local",
    f"{LABEL_64}.localhost",
    NAME_OVER_253,
    "xn--a.local",  # invalid punycode
    "box.xn--a.local",
    "xn--.localhost",
    "\u2603.localhost",  # a symbol, not allowed by IDNA 2008
    "\u00e9_x.local",
    "x y.local",
    "x!.local",
    "x\x00.localhost",
    "-a.local",
    "a-.local",
    "127.0.0.1%evil.example",  # IPv4 has no zone id: was loopback
    "192.168.1.1%eth0",
]


@pytest.mark.parametrize("host", MALFORMED_HOSTS)
def test_malformed_host_refused_before_resolving(host: str) -> None:
    def no_dns(name: str) -> list[str]:
        raise AssertionError("a malformed name must not reach the resolver")

    with pytest.raises(LLMHostMalformed):
        classify_host(host, resolve=no_dns)


@pytest.mark.parametrize("host", MALFORMED_HOSTS)
def test_malformed_host_refused_whatever_was_confirmed(host: str) -> None:
    with pytest.raises(LLMEndpointBlocked):
        _check(f"http://{host}:8080/v1", allow_remote=True, conf={host: "public"})


@pytest.mark.parametrize(
    "url",
    ["http://a:b:c/", "http://[::1/", "http://user:s3cret@xn--a/"],
)
def test_malformed_url_refused_without_echoing_it(url: str) -> None:
    with pytest.raises(LLMEndpointBlocked) as ei:
        _check(url, allow_remote=True)
    assert "s3cret" not in str(ei.value)


@pytest.mark.parametrize(
    ("host", "asked"),
    [
        ("my_ollama.local", "my_ollama.local"),  # Docker-style names stay valid
        ("a" * 63 + ".local", "a" * 63 + ".local"),
        ("m\u00fcnchen.local", "xn--mnchen-3ya.local"),
        ("xn--mnchen-3ya.local", "xn--mnchen-3ya.local"),
        ("stra\u00dfe.local", "xn--strae-oqa.local"),  # as httpx, not "strasse"
        ("box.local.", "box.local"),
    ],
)
def test_valid_names_are_resolved_as_httpx_connects(host: str, asked: str) -> None:
    seen: list[str] = []

    def spy(name: str) -> list[str]:
        seen.append(name)
        return ["192.168.1.9"]

    assert classify_host(host, resolve=spy) == "lan"
    assert seen == [asked]
    assert httpx.URL(f"http://{host}/").raw_host.decode().rstrip(".") == asked


@pytest.mark.parametrize(
    "error",
    [
        UnicodeError("label empty or too long"),
        ValueError("embedded null character"),
        socket.gaierror(socket.EAI_FAIL, "non-recoverable failure"),
    ],
)
def test_name_rejected_by_the_resolver_is_refused(error: Exception) -> None:
    def reject(name: str) -> list[str]:
        raise error

    with pytest.raises(LLMHostMalformed):
        classify_host("box.local", resolve=reject)


@pytest.mark.parametrize("code", [socket.EAI_NONAME, socket.EAI_AGAIN])
def test_name_not_found_keeps_its_tier(code: int) -> None:
    def not_found(name: str) -> list[str]:
        raise socket.gaierror(code, "not found")

    assert classify_host("box.local", resolve=not_found) == "lan"
    assert classify_host("box.example", resolve=not_found) == "public"


# ---- Decisions --------------------------------------------------------------


def _check(url: str, *, allow_remote: bool = False, conf: dict[str, str] | None = None) -> str:
    return check_llm_endpoint(
        url, allow_remote=allow_remote, confirmations=conf or {}, resolve=fake_resolve
    ).tier


def test_loopback_always_allowed() -> None:
    assert _check("http://127.0.0.1:8080/v1") == "loopback"
    assert _check("http://localhost:11434") == "loopback"
    assert _check("http://[::1]:8080/v1") == "loopback"


def test_lan_blocked_without_confirmation() -> None:
    with pytest.raises(LLMEndpointBlocked) as ei:
        _check("http://192.168.1.50:8080/v1")
    assert ei.value.tier == "lan"
    assert "confirmation" in ei.value.reason


def test_lan_allowed_with_confirmation_and_no_flag() -> None:
    assert _check("http://192.168.1.50:8080/v1", conf={"192.168.1.50": "lan"}) == "lan"
    assert _check("http://gpu-box.lan:8080/v1", conf={"gpu-box.lan": "lan"}) == "lan"
    assert _check("http://GPU.local:8080/v1", conf={"gpu.local": "lan"}) == "lan"


def test_lan_confirmation_is_per_host() -> None:
    with pytest.raises(LLMEndpointBlocked):
        _check("http://192.168.1.51:8080/v1", conf={"192.168.1.50": "lan"})


def test_public_blocked_without_flag_even_if_confirmed() -> None:
    with pytest.raises(LLMEndpointBlocked) as ei:
        _check("https://api.example.com/v1", conf={"api.example.com": "public"})
    assert ei.value.tier == "public"
    assert "ONDA_ALLOW_REMOTE_LLM" in ei.value.reason


def test_public_blocked_with_flag_but_no_confirmation() -> None:
    with pytest.raises(LLMEndpointBlocked) as ei:
        _check("https://api.example.com/v1", allow_remote=True)
    assert "confirmation" in ei.value.reason


def test_public_allowed_with_flag_and_confirmation() -> None:
    assert (
        _check("https://api.example.com/v1", allow_remote=True, conf={"api.example.com": "public"})
        == "public"
    )


def test_lan_confirmation_does_not_cover_public_tier() -> None:
    # The name was confirmed as LAN, then DNS started returning a public IP.
    with pytest.raises(LLMEndpointBlocked):
        _check("http://evil.local:8080/v1", allow_remote=True, conf={"evil.local": "lan"})


def test_public_confirmation_covers_lan_tier() -> None:
    assert _check("http://192.168.1.50:8080/v1", conf={"192.168.1.50": "public"}) == "lan"


@pytest.mark.parametrize("url", ["ftp://127.0.0.1/", "file:///etc/passwd", "127.0.0.1:8080"])
def test_non_http_urls_rejected(url: str) -> None:
    with pytest.raises(LLMEndpointBlocked):
        _check(url)


# ---- Backends ---------------------------------------------------------------


Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)


def _ok_openai(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "  ciao  "}}]})


def _settings(tmp_path: Any, **kw: Any) -> OndaSettings:
    # Explicit values everywhere: `make test-no-llm` sets ONDA_LLM_BACKEND=echo.
    base: dict[str, Any] = {"home_dir": tmp_path, "name": "t"}
    base.update(kw)
    return OndaSettings(**base)


async def _complete(backend: Any) -> str:
    result: str = await backend.complete(system="sys", user="hi", max_tokens=16)
    return result


@pytest.mark.trio
async def test_openai_compat_loopback_request_shape(tmp_path: Any) -> None:
    rec = Recorder(_ok_openai)
    s = _settings(
        tmp_path,
        llm_backend="openai_compat",
        openai_compat_url="http://127.0.0.1:8080/v1/",
        openai_compat_model="qwen2.5-3b",
        openai_compat_api_key="sk-test-SECRET",
    )
    backend = OpenAICompatBackend(s, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    assert await _complete(backend) == "ciao"
    (req,) = rec.requests
    assert str(req.url) == "http://127.0.0.1:8080/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-test-SECRET"
    body = json.loads(req.content)
    assert body == {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ],
        "max_tokens": 16,
        "stream": False,
        "model": "qwen2.5-3b",
    }


@pytest.mark.trio
async def test_openai_compat_omits_empty_model_and_auth(tmp_path: Any) -> None:
    rec = Recorder(_ok_openai)
    s = _settings(tmp_path, llm_backend="openai_compat")
    backend = OpenAICompatBackend(s, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    await _complete(backend)
    (req,) = rec.requests
    assert "model" not in json.loads(req.content)
    assert "authorization" not in req.headers


@pytest.mark.trio
async def test_openai_compat_public_blocked_before_any_http(tmp_path: Any) -> None:
    rec = Recorder(_ok_openai)
    s = _settings(tmp_path, llm_backend="openai_compat", openai_compat_url="https://api.example.com/v1")
    backend = OpenAICompatBackend(s, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    with pytest.raises(LLMEndpointBlocked):
        await _complete(backend)
    assert rec.requests == []


@pytest.mark.trio
async def test_openai_compat_lan_needs_then_uses_confirmation(tmp_path: Any) -> None:
    rec = Recorder(_ok_openai)
    confirmed: dict[str, str] = {}
    s = _settings(tmp_path, llm_backend="openai_compat", openai_compat_url="http://gpu-box.lan:8080/v1")
    backend = OpenAICompatBackend(
        s,
        confirmations=lambda: confirmed,
        transport=httpx.MockTransport(rec),
        resolve=fake_resolve,
    )
    with pytest.raises(LLMEndpointBlocked):
        await _complete(backend)
    assert rec.requests == []
    confirmed["gpu-box.lan"] = "lan"  # checked again on every request
    assert await _complete(backend) == "ciao"
    assert len(rec.requests) == 1


@pytest.mark.trio
async def test_openai_compat_public_with_flag_and_confirmation(tmp_path: Any) -> None:
    rec = Recorder(_ok_openai)
    s = _settings(
        tmp_path,
        llm_backend="openai_compat",
        openai_compat_url="https://api.example.com/v1",
        allow_remote_llm=True,
    )
    backend = OpenAICompatBackend(
        s,
        confirmations=lambda: {"api.example.com": "public"},
        transport=httpx.MockTransport(rec),
        resolve=fake_resolve,
    )
    assert await _complete(backend) == "ciao"


@pytest.mark.trio
async def test_openai_compat_refuses_redirects(tmp_path: Any) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"location": "https://api.example.com/v1/chat/completions"})

    rec = Recorder(redirect)
    s = _settings(tmp_path, llm_backend="openai_compat")
    backend = OpenAICompatBackend(s, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    with pytest.raises(LLMResponseError, match="redirect refused"):
        await _complete(backend)
    assert len(rec.requests) == 1  # not followed


@pytest.mark.trio
async def test_openai_compat_http_error_and_bad_shape(tmp_path: Any) -> None:
    s = _settings(tmp_path, llm_backend="openai_compat")
    err = OpenAICompatBackend(
        s, transport=httpx.MockTransport(lambda r: httpx.Response(500)), resolve=fake_resolve
    )
    with pytest.raises(httpx.HTTPStatusError):
        await _complete(err)
    bad = OpenAICompatBackend(
        s,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"oops": 1})),
        resolve=fake_resolve,
    )
    with pytest.raises(LLMResponseError):
        await _complete(bad)


def test_api_key_is_never_printed(tmp_path: Any) -> None:
    s = _settings(tmp_path, openai_compat_api_key="sk-test-SECRET")
    assert "sk-test-SECRET" not in repr(s)
    assert "sk-test-SECRET" not in str(s.model_dump())


def _ok_ollama(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}})


@pytest.mark.trio
async def test_ollama_unchanged_without_enforce_flag(tmp_path: Any) -> None:
    # v0.2 behavior: any ollama_url works, no guard, no DNS lookup.
    rec = Recorder(_ok_ollama)

    def no_dns(host: str) -> list[str]:
        raise AssertionError("guard must not run")

    s = _settings(tmp_path, ollama_url="https://api.example.com")
    backend = OllamaBackend(s, transport=httpx.MockTransport(rec), resolve=no_dns)
    assert await _complete(backend) == "ok"


@pytest.mark.trio
async def test_ollama_enforce_flag_blocks_public_allows_loopback(tmp_path: Any) -> None:
    rec = Recorder(_ok_ollama)
    public = _settings(tmp_path, ollama_url="https://api.example.com", enforce_local_llm=True)
    blocked = OllamaBackend(public, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    with pytest.raises(LLMEndpointBlocked):
        await _complete(blocked)
    assert rec.requests == []

    local = _settings(tmp_path, enforce_local_llm=True)  # default 127.0.0.1:11434
    allowed = OllamaBackend(local, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    assert await _complete(allowed) == "ok"


@pytest.mark.trio
async def test_ollama_enforce_flag_lan_with_confirmation(tmp_path: Any) -> None:
    rec = Recorder(_ok_ollama)
    s = _settings(tmp_path, ollama_url="http://192.168.1.50:11434", enforce_local_llm=True)
    backend = OllamaBackend(
        s,
        confirmations=lambda: {"192.168.1.50": "lan"},
        transport=httpx.MockTransport(rec),
        resolve=fake_resolve,
    )
    assert await _complete(backend) == "ok"


def test_make_backend_selects_openai_compat(tmp_path: Any) -> None:
    assert isinstance(make_backend(_settings(tmp_path, llm_backend="openai_compat")), OpenAICompatBackend)
    assert isinstance(make_backend(_settings(tmp_path, llm_backend="ollama")), OllamaBackend)


def test_preflight(tmp_path: Any) -> None:
    v02_default = _settings(tmp_path, llm_backend="ollama")
    assert preflight_endpoint(v02_default, resolve=fake_resolve) is None
    assert preflight_endpoint(_settings(tmp_path, llm_backend="echo")) is None
    d = preflight_endpoint(_settings(tmp_path, llm_backend="openai_compat"), resolve=fake_resolve)
    assert d is not None and d.tier == "loopback"
    with pytest.raises(LLMEndpointBlocked):
        preflight_endpoint(
            _settings(
                tmp_path,
                llm_backend="ollama",
                ollama_url="http://10.0.0.9:11434",
                enforce_local_llm=True,
            ),
            resolve=fake_resolve,
        )


@pytest.mark.parametrize("url", ["http://a..b:8080/v1", "http://xn--a/v1", "http://a:b:c/v1"])
def test_malformed_url_does_not_stop_the_node(tmp_path: Any, url: str) -> None:
    from onda.node import Node

    s = _settings(tmp_path, llm_backend="openai_compat", openai_compat_url=url)
    with pytest.raises(LLMEndpointBlocked):
        preflight_endpoint(s)  # the real resolver: nothing to look up
    node = Node(s)
    node._preflight_llm()  # logs llm.endpoint_blocked, does not raise


@pytest.mark.trio
async def test_malformed_host_blocked_before_any_http(tmp_path: Any) -> None:
    rec = Recorder(_ok_openai)
    s = _settings(tmp_path, llm_backend="openai_compat", openai_compat_url="http://a..localhost/v1")
    backend = OpenAICompatBackend(s, transport=httpx.MockTransport(rec), resolve=fake_resolve)
    with pytest.raises(LLMEndpointBlocked):
        await _complete(backend)
    assert rec.requests == []
