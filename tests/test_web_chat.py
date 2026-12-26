"""Minimal chat (v0.3, before the installer): streaming backends, the chat
service, the HTTP API and the page."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import trio
import trio.testing
from argon2 import PasswordHasher

from onda.config import OndaSettings
from onda.llm import (
    MAX_STREAM_LINE_BYTES,
    ChatMessage,
    EchoBackend,
    LLMBackend,
    LLMResponseError,
    OllamaBackend,
    OpenAICompatBackend,
    flatten_messages,
)
from onda.llm_guard import LLMEndpointBlocked
from onda.node import Node
from onda.web import WebUI
from onda.web.app import CHAT_MAX_BODY_BYTES, load_static
from onda.web.chat import (
    MAX_ANSWER_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_PROMPT_CHARS,
    MAX_PROMPT_MESSAGES,
    SYSTEM_PROMPTS,
    ChatError,
    ChatService,
)

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery"
BASE = "http://onda.local:7466"


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI exports ONDA_LLM_BACKEND=echo; these tests set the backend themselves.
    for key in (
        "llm_backend",
        "ollama_url",
        "ollama_model",
        "openai_compat_url",
        "openai_compat_model",
        "openai_compat_api_key",
        "allow_remote_llm",
        "enforce_local_llm",
    ):
        monkeypatch.delenv(f"ONDA_{key.upper()}", raising=False)


def settings(tmp_path: Path, **kw: Any) -> OndaSettings:
    return OndaSettings(home_dir=tmp_path / "home", name="n", **kw)


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup: {host}")


def public_dns(host: str) -> list[str]:
    return ["93.184.216.34"]


async def collect(gen: AsyncIterator[str]) -> list[str]:
    return [piece async for piece in gen]


USER: list[ChatMessage] = [{"role": "user", "content": "ciao"}]


# ---- Backends: streaming ------------------------------------------------------------


def test_flatten_messages() -> None:
    assert flatten_messages(USER) == "ciao"
    two: list[ChatMessage] = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
    ]
    assert flatten_messages(two) == "User: a\n\nAssistant: b\n\nUser: c\n\nAssistant:"


class CompleteOnly(LLMBackend):
    """A backend written for v0.2: only `complete`."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        self.seen.append(user)
        return "whole answer"


@pytest.mark.trio
async def test_default_stream_is_one_piece_from_complete() -> None:
    b = CompleteOnly()
    msgs: list[ChatMessage] = [*USER, {"role": "assistant", "content": "hi"}, *USER]
    assert await collect(b.stream_chat(system="s", messages=msgs, max_tokens=8)) == [
        "whole answer"
    ]
    assert b.seen == [flatten_messages(msgs)]


@pytest.mark.trio
async def test_echo_streams_the_complete_text_in_pieces() -> None:
    b = EchoBackend()
    msgs: list[ChatMessage] = [{"role": "user", "content": "uno due tre"}]
    pieces = await collect(b.stream_chat(system="sys", messages=msgs, max_tokens=8))
    assert len(pieces) > 1
    assert "".join(pieces) == await b.complete(system="sys", user="uno due tre", max_tokens=8)


def ndjson(*objs: Any) -> bytes:
    return b"".join(json.dumps(o).encode() + b"\n" for o in objs)


def recording(
    body: bytes | Callable[[httpx.Request], httpx.Response], seen: list[httpx.Request]
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if callable(body):
            return body(request)
        return httpx.Response(200, content=body)

    return httpx.MockTransport(handler)


def ollama(tmp_path: Path, transport: httpx.MockTransport) -> OllamaBackend:
    s = settings(tmp_path, llm_backend="ollama", ollama_model="m")
    return OllamaBackend(s, transport=transport, resolve=no_dns)


@pytest.mark.trio
async def test_ollama_streams_pieces_and_stops_at_done(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    body = ndjson(
        {"message": {"role": "assistant", "content": "Ci"}, "done": False},
        {"message": {"role": "assistant", "content": ""}, "done": False},
        {"message": {"role": "assistant", "content": "ao!"}, "done": False},
        {"message": {"role": "assistant", "content": ""}, "done": True},
        {"message": {"role": "assistant", "content": "after done"}, "done": False},
    )
    b = ollama(tmp_path, recording(body, seen))
    history: list[ChatMessage] = [*USER, {"role": "assistant", "content": "hi"}, *USER]
    pieces = await collect(b.stream_chat(system="sys", messages=history, max_tokens=99))
    assert pieces == ["Ci", "ao!"]
    sent = json.loads(seen[0].content)
    assert str(seen[0].url) == "http://127.0.0.1:11434/api/chat"
    assert sent["stream"] is True and sent["model"] == "m"
    assert sent["options"] == {"num_predict": 99}
    assert sent["messages"] == [{"role": "system", "content": "sys"}, *history]


@pytest.mark.trio
async def test_ollama_stream_handles_split_lines_and_utf8(tmp_path: Path) -> None:
    raw = ndjson({"message": {"content": "perché "}}, {"message": {"content": "sì"}, "done": True})

    class Chunked(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for i in range(0, len(raw), 3):  # cuts lines and multi-byte characters
                yield raw[i : i + 3]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Chunked())

    b = ollama(tmp_path, httpx.MockTransport(handler))
    assert "".join(await collect(b.stream_chat(system="", messages=USER, max_tokens=8))) == (
        "perché sì"
    )


@pytest.mark.trio
@pytest.mark.parametrize(
    "body",
    [
        ndjson({"error": "model 'm' not found"}),
        b"not json\n",
        b"[1, 2]\n",
    ],
)
async def test_ollama_stream_bad_lines_raise(tmp_path: Path, body: bytes) -> None:
    b = ollama(tmp_path, recording(body, []))
    with pytest.raises(LLMResponseError):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))


@pytest.mark.trio
async def test_ollama_stream_http_error_and_redirect(tmp_path: Path) -> None:
    b = ollama(tmp_path, recording(lambda r: httpx.Response(500), []))
    with pytest.raises(httpx.HTTPStatusError):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))
    redirect = recording(
        lambda r: httpx.Response(307, headers={"location": "http://93.184.216.34/api/chat"}), []
    )
    b = ollama(tmp_path, redirect)
    with pytest.raises(LLMResponseError, match="redirect"):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))


@pytest.mark.trio
async def test_ollama_stream_line_and_total_limits(tmp_path: Path) -> None:
    long_line = b"x" * (MAX_STREAM_LINE_BYTES + 10)
    b = ollama(tmp_path, recording(long_line, []))
    with pytest.raises(LLMResponseError, match="line too long"):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            line = ndjson({"message": {"content": "y" * 1000}})
            while True:
                yield line

    b = ollama(tmp_path, httpx.MockTransport(lambda r: httpx.Response(200, stream=Endless())))
    with pytest.raises(LLMResponseError, match="too long"):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))


@pytest.mark.trio
async def test_ollama_stream_guard_when_enforced(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    s = settings(
        tmp_path,
        llm_backend="ollama",
        ollama_url="http://api.example.com:11434",
        enforce_local_llm=True,
    )
    b = OllamaBackend(s, transport=recording(ndjson({"done": True}), seen), resolve=public_dns)
    with pytest.raises(LLMEndpointBlocked):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))
    assert seen == []  # refused before any request: the prompt never left


def compat(tmp_path: Path, transport: httpx.MockTransport, **kw: Any) -> OpenAICompatBackend:
    resolve = kw.pop("resolve", no_dns)
    s = settings(tmp_path, llm_backend="openai_compat", **kw)
    return OpenAICompatBackend(s, transport=transport, resolve=resolve)


def sse(*events: Any) -> bytes:
    out = b": keep-alive\n\n"
    for e in events:
        data = e if isinstance(e, str) else json.dumps(e)
        out += b"data: " + data.encode() + b"\n\n"
    return out


@pytest.mark.trio
async def test_openai_compat_streams_sse(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    body = sse(
        {"choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"content": "lo"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
        {"choices": [{"delta": {"content": "after done"}}]},
    )
    b = compat(
        tmp_path,
        recording(body, seen),
        openai_compat_model="qwen",
        openai_compat_api_key="sekret",
    )
    assert await collect(b.stream_chat(system="sys", messages=USER, max_tokens=7)) == [
        "Hel",
        "lo",
    ]
    sent = json.loads(seen[0].content)
    assert str(seen[0].url) == "http://127.0.0.1:8080/v1/chat/completions"
    assert sent["stream"] is True and sent["model"] == "qwen" and sent["max_tokens"] == 7
    assert sent["messages"][0] == {"role": "system", "content": "sys"}
    assert seen[0].headers["authorization"] == "Bearer sekret"


@pytest.mark.trio
@pytest.mark.parametrize("event", ["{oops", '{"choices": []}', '{"nope": 1}', "[1]"])
async def test_openai_compat_bad_event_raises(tmp_path: Path, event: str) -> None:
    b = compat(tmp_path, recording(sse(event), []))
    with pytest.raises(LLMResponseError):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))


@pytest.mark.trio
async def test_openai_compat_stream_guard_always_on(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    b = compat(
        tmp_path,
        recording(sse("[DONE]"), seen),
        openai_compat_url="http://api.example.com/v1",
        resolve=public_dns,
    )
    with pytest.raises(LLMEndpointBlocked):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))
    assert seen == []


@pytest.mark.trio
async def test_openai_compat_stream_refuses_redirect(tmp_path: Path) -> None:
    redirect = recording(
        lambda r: httpx.Response(302, headers={"location": "http://93.184.216.34/v1"}), []
    )
    b = compat(tmp_path, redirect)
    with pytest.raises(LLMResponseError, match="redirect"):
        await collect(b.stream_chat(system="", messages=USER, max_tokens=8))


# ---- ChatService --------------------------------------------------------------------


class Scripted(LLMBackend):
    """Streams the given pieces; records what it was asked."""

    def __init__(self, pieces: Sequence[str] = ("Ciao", " Anna")) -> None:
        self.pieces = list(pieces)
        self.calls: list[tuple[str, list[ChatMessage], int]] = []
        self.release: trio.Event | None = None
        self.closed = False

    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        raise AssertionError("the chat uses stream_chat")

    async def stream_chat(
        self, *, system: str, messages: Sequence[ChatMessage], max_tokens: int
    ) -> AsyncGenerator[str, None]:
        self.calls.append((system, list(messages), max_tokens))
        try:
            for piece in self.pieces:
                if self.release is not None:
                    await self.release.wait()
                yield piece
        finally:
            self.closed = True


class Raising(LLMBackend):
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        raise self.exc


class Ticker:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 0.5
        return self.t


def service(tmp_path: Path, backend: LLMBackend, **kw: Any) -> ChatService:
    s = settings(tmp_path, llm_backend="echo", **kw)
    return ChatService(backend=lambda: backend, settings=lambda: s, clock=Ticker())


async def run(svc: ChatService, message: Any, lang: Any = "it") -> list[dict[str, Any]]:
    return [ev async for ev in svc.begin(message, lang).run()]


@pytest.mark.trio
async def test_chat_answers_and_keeps_the_conversation(tmp_path: Path) -> None:
    b = Scripted()
    svc = service(tmp_path, b, web_chat_max_tokens=321)
    events = await run(svc, "  ciao  ")
    assert [e["type"] for e in events] == ["delta", "delta", "done"]
    assert "".join(e["text"] for e in events[:2]) == "Ciao Anna"
    done = events[-1]
    assert done["seconds"] > 0 and done["first_token_seconds"] is not None
    assert done["truncated"] is False
    system, msgs, max_tokens = b.calls[0]
    assert system == SYSTEM_PROMPTS["it"] and max_tokens == 321
    assert msgs == [{"role": "user", "content": "ciao"}]
    assert svc.state() == {
        "messages": [
            {"role": "user", "content": "ciao"},
            {"role": "assistant", "content": "Ciao Anna"},
        ],
        "busy": False,
    }
    await run(svc, "e poi?", "en")
    system, msgs, _ = b.calls[1]
    assert system == SYSTEM_PROMPTS["en"]
    assert [m["content"] for m in msgs] == ["ciao", "Ciao Anna", "e poi?"]


@pytest.mark.trio
async def test_chat_system_prompt_has_no_memory_or_profile(tmp_path: Path) -> None:
    # Memory and profile arrive with M3; the minimal chat sends only this.
    for text in SYSTEM_PROMPTS.values():
        assert "{" not in text
    assert set(SYSTEM_PROMPTS) == {"it", "en"}
    b = Scripted()
    await run(service(tmp_path, b), "ciao", "xx")  # unknown language: English
    assert b.calls[0][0] == SYSTEM_PROMPTS["en"]


@pytest.mark.parametrize(
    ("message", "code"),
    [
        (None, "empty_message"),
        (42, "empty_message"),
        ("   ", "empty_message"),
        ("x" * (MAX_MESSAGE_CHARS + 1), "message_too_long"),
    ],
)
def test_chat_refuses_bad_messages(tmp_path: Path, message: Any, code: str) -> None:
    svc = service(tmp_path, Scripted())
    with pytest.raises(ChatError) as ei:
        svc.begin(message)
    assert ei.value.code == code and ei.value.status == 400


def test_chat_accepts_the_longest_message(tmp_path: Path) -> None:
    service(tmp_path, Scripted()).begin("x" * MAX_MESSAGE_CHARS)


@pytest.mark.trio
async def test_chat_one_answer_at_a_time(tmp_path: Path) -> None:
    b = Scripted()
    b.release = trio.Event()
    svc = service(tmp_path, b)
    events: list[dict[str, Any]] = []

    async def first() -> None:
        async for ev in svc.begin("uno").run():
            events.append(ev)

    async with trio.open_nursery() as nursery:
        nursery.start_soon(first)
        await trio.testing.wait_all_tasks_blocked()
        assert svc.state()["busy"] is True
        with pytest.raises(ChatError) as ei:
            svc.begin("due")
        assert ei.value.code == "chat_busy" and ei.value.status == 409
        with pytest.raises(ChatError):
            svc.reset()
        b.release.set()
    assert events[-1]["type"] == "done"
    assert svc.state()["busy"] is False
    assert len(svc.messages) == 2


@pytest.mark.trio
async def test_chat_race_between_begin_and_run(tmp_path: Path) -> None:
    b = Scripted()
    b.release = trio.Event()
    svc = service(tmp_path, b)
    one, two = svc.begin("uno"), svc.begin("due")  # both checked while idle
    gen = one.run()
    async with trio.open_nursery() as nursery:

        async def drain() -> None:
            async for _ in gen:
                pass

        nursery.start_soon(drain)
        await trio.testing.wait_all_tasks_blocked()
        assert await run_turn(two) == [{"type": "error", "error": "chat_busy"}]
        b.release.set()
    assert [m["content"] for m in svc.messages] == ["uno", "Ciao Anna"]


async def run_turn(turn: Any) -> list[dict[str, Any]]:
    return [ev async for ev in turn.run()]


@pytest.mark.trio
async def test_a_turn_that_never_starts_does_not_block(tmp_path: Path) -> None:
    svc = service(tmp_path, Scripted())
    svc.begin("never streamed")  # e.g. the client went away before the body
    assert svc.state()["busy"] is False
    assert (await run(svc, "next"))[-1]["type"] == "done"


@pytest.mark.trio
async def test_cancelled_answer_frees_the_chat_and_is_not_kept(tmp_path: Path) -> None:
    b = Scripted(["a", "b", "c"])
    svc = service(tmp_path, b)
    gen = svc.begin("ciao").run()
    first = await gen.__anext__()
    assert first == {"type": "delta", "text": "a"}
    await gen.aclose()  # what Starlette does when the client disconnects
    assert b.closed is True
    assert svc.state() == {"messages": [], "busy": False}


@pytest.mark.trio
async def test_chat_engine_errors_are_events(tmp_path: Path) -> None:
    svc = service(tmp_path, Raising(httpx.ConnectError("refused")))
    assert await run(svc, "ciao") == [
        {"type": "error", "error": "llm_error", "detail": "ConnectError"}
    ]
    assert svc.state() == {"messages": [], "busy": False}

    svc = service(tmp_path, Raising(LLMEndpointBlocked(host="x", tier="public", reason="blocked")))
    assert await run(svc, "ciao") == [{"type": "error", "error": "blocked"}]
    assert svc.state()["busy"] is False


@pytest.mark.trio
async def test_chat_cuts_an_answer_that_is_too_long(tmp_path: Path) -> None:
    b = Scripted(["x" * (MAX_ANSWER_CHARS - 5), "y" * 10, "never"])
    svc = service(tmp_path, b)
    events = await run(svc, "ciao")
    assert events[-1]["type"] == "done" and events[-1]["truncated"] is True
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert len(text) == MAX_ANSWER_CHARS and "never" not in text
    assert b.closed is True


@pytest.mark.trio
async def test_chat_prompt_keeps_the_newest_messages(tmp_path: Path) -> None:
    b = Scripted()
    svc = service(tmp_path, b)
    for i in range(30):
        svc.messages.append({"role": "user", "content": f"q{i}"})
        svc.messages.append({"role": "assistant", "content": f"a{i}"})
    await run(svc, "last")
    msgs = b.calls[0][1]
    assert len(msgs) <= MAX_PROMPT_MESSAGES
    assert msgs[-1] == {"role": "user", "content": "last"}
    assert msgs[0]["role"] == "user"  # never starts with an answer
    assert msgs[-2] == {"role": "assistant", "content": "a29"}

    b = Scripted()
    svc = service(tmp_path, b)
    svc.messages = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "z" * (MAX_PROMPT_CHARS - 10)},
    ]
    await run(svc, "new question")
    assert b.calls[0][1] == [{"role": "user", "content": "new question"}]


@pytest.mark.trio
async def test_chat_follows_a_new_engine(tmp_path: Path) -> None:
    first, second = Scripted(["1"]), Scripted(["2"])
    current: list[LLMBackend] = [first]
    s = settings(tmp_path, llm_backend="echo")
    svc = ChatService(backend=lambda: current[0], settings=lambda: s)
    await run(svc, "a")
    current[0] = second  # what the wizard does through the node
    await run(svc, "b")
    assert len(first.calls) == 1 and len(second.calls) == 1


def test_chat_reset(tmp_path: Path) -> None:
    svc = service(tmp_path, Scripted())
    svc.messages = [{"role": "user", "content": "x"}]
    assert svc.reset() == {"messages": [], "busy": False}


@pytest.mark.trio
async def test_new_conversation_empties_what_the_model_receives(tmp_path: Path) -> None:
    # On the request that reaches Ollama, not on our own list of messages.
    seen: list[httpx.Request] = []
    body = ndjson({"message": {"content": "la risposta segreta"}, "done": True})
    svc = service(tmp_path, ollama(tmp_path, recording(body, seen)))
    await run(svc, "il mio gatto si chiama Fuffi")
    await run(svc, "e il cane Rex")
    assert "Fuffi" in seen[1].content.decode()  # the context is there before
    svc.reset()
    await run(svc, "come si chiama il gatto?")
    assert json.loads(seen[2].content)["messages"] == [
        {"role": "system", "content": SYSTEM_PROMPTS["it"]},
        {"role": "user", "content": "come si chiama il gatto?"},
    ]
    for old in ("Fuffi", "Rex", "segreta"):
        assert old not in seen[2].content.decode()


@pytest.mark.trio
async def test_reset_between_begin_and_run_drops_the_old_context(tmp_path: Path) -> None:
    b = Scripted()
    svc = service(tmp_path, b)
    await run(svc, "vecchia")
    turn = svc.begin("nuova", "it")
    svc.reset()  # e.g. from the phone, before the answer starts
    await run_turn(turn)
    assert b.calls[1][1] == [{"role": "user", "content": "nuova"}]


def test_system_prompt_is_against_needless_refusals_in_both_languages() -> None:
    assert "adulta" in SYSTEM_PROMPTS["it"] and "legittima" in SYSTEM_PROMPTS["it"]
    assert "adult" in SYSTEM_PROMPTS["en"] and "legitimate" in SYSTEM_PROMPTS["en"]


# ---- HTTP API -----------------------------------------------------------------------


@pytest.fixture
def ui(tmp_path: Path) -> Iterator[WebUI]:
    s = settings(tmp_path, web_enabled=True, llm_backend="echo")
    chat = ChatService(backend=EchoBackend, settings=lambda: s)
    web = WebUI(s, hasher=FAST, chat=chat)
    yield web
    web.close()


def _client(web: WebUI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=web.app, client=("192.168.1.20", 50000))
    return httpx.AsyncClient(transport=transport, base_url=BASE)


async def _login(c: httpx.AsyncClient, web: WebUI) -> None:
    r = await c.post("/api/setup", json={"setup_code": web.setup_code(), "password": GOOD})
    assert r.status_code == 201


CHAT_ROUTES = [("GET", "/api/chat"), ("POST", "/api/chat"), ("POST", "/api/chat/reset")]


@pytest.mark.trio
@pytest.mark.parametrize(("method", "path"), CHAT_ROUTES)
async def test_chat_routes_need_login(ui: WebUI, method: str, path: str) -> None:
    async with _client(ui) as c:
        r = await c.request(method, path, json={"message": "x"} if method == "POST" else None)
    assert r.status_code == 401 and r.json() == {"error": "not_logged_in"}


@pytest.mark.trio
@pytest.mark.parametrize(("method", "path"), CHAT_ROUTES)
async def test_chat_routes_without_service(tmp_path: Path, method: str, path: str) -> None:
    web = WebUI(settings(tmp_path, web_enabled=True), hasher=FAST)
    try:
        async with _client(web) as c:
            await _login(c, web)
            r = await c.request(method, path, json={"message": "x"} if method == "POST" else None)
        assert r.status_code == 503 and r.json() == {"error": "chat_unavailable"}
    finally:
        web.close()


@pytest.mark.trio
async def test_chat_http_streams_ndjson(ui: WebUI) -> None:
    async with _client(ui) as c:
        await _login(c, ui)
        r = await c.post("/api/chat", json={"message": "ciao Onda", "lang": "it"})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/x-ndjson")
        assert r.headers["cache-control"] == "no-store"
        assert "content-security-policy" in r.headers
        events = [json.loads(line) for line in r.text.splitlines()]
        assert events[-1]["type"] == "done"
        text = "".join(e["text"] for e in events if e["type"] == "delta")
        assert text.endswith("ciao Onda")
        state = (await c.get("/api/chat")).json()
        assert [m["role"] for m in state["messages"]] == ["user", "assistant"]
        assert state["messages"][1]["content"] == text
        r = await c.post("/api/chat/reset", json={})
        assert r.json() == {"messages": [], "busy": False}


@pytest.mark.trio
async def test_chat_http_refusals(ui: WebUI) -> None:
    async with _client(ui) as c:
        await _login(c, ui)
        r = await c.post("/api/chat", json={"message": "  "})
        assert r.status_code == 400 and r.json() == {"error": "empty_message"}
        r = await c.post("/api/chat", json={"message": "x" * (MAX_MESSAGE_CHARS + 1)})
        assert r.status_code == 400 and r.json() == {"error": "message_too_long"}
        big = json.dumps({"message": "x" * CHAT_MAX_BODY_BYTES})
        r = await c.post("/api/chat", content=big, headers={"content-type": "application/json"})
        assert r.status_code == 413
        r = await c.post("/api/chat", content="message=x", headers={"content-type": "text/plain"})
        assert r.status_code == 415
        r = await c.post(
            "/api/chat",
            json={"message": "x"},
            headers={"origin": "http://evil.example"},
        )
        assert r.status_code == 403
        for lang in ([], {}, 3, None):  # not a language: English, never a 500
            r = await c.post("/api/chat", json={"message": "ciao", "lang": lang})
            assert r.status_code == 200 and '"done"' in r.text
        # A long message in non-Latin script fits: \\uXXXX escapes are allowed for.
        r = await c.post("/api/chat", json={"message": "語" * MAX_MESSAGE_CHARS})
        assert r.status_code == 200


# ---- Node wiring and page -----------------------------------------------------------


def test_node_builds_the_chat(tmp_path: Path) -> None:
    s = settings(tmp_path, enable_mdns=False, port=19001, web_enabled=True, llm_backend="echo")
    node = Node(s)
    try:
        assert node.web is not None and node.web.chat is not None
        chat = node.web.chat
        assert chat.backend() is node.llm and chat.settings() is node.settings
        node.llm = EchoBackend()
        assert chat.backend() is node.llm  # follows the wizard's swap
    finally:
        node.web.close() if node.web else None
        node.memory.close()


def test_node_chat_can_be_turned_off(tmp_path: Path) -> None:
    s = settings(
        tmp_path,
        enable_mdns=False,
        port=19001,
        web_enabled=True,
        web_chat_enabled=False,
        llm_backend="echo",
    )
    node = Node(s)
    try:
        assert node.web is not None and node.web.chat is None
    finally:
        node.web.close() if node.web else None
        node.memory.close()


def test_chat_defaults() -> None:
    fields = OndaSettings.model_fields
    assert fields["web_chat_enabled"].default is True
    assert fields["web_chat_max_tokens"].default == 1024
    assert fields["web_enabled"].default is False  # the library opens no port by default


def test_page_has_the_chat_and_its_texts() -> None:
    static = load_static()
    html = static["index.html"].decode()
    js = static["app.js"].decode()
    for el_id in ("chat-log", "chat-form", "chat-input", "chat-send", "chat-stop", "chat-new"):
        assert f'id="{el_id}"' in html
    # The conversation is outside the menu; engine and "new" are inside it.
    menu = html[html.index('id="home-menu"') : html.index("</details>", html.index('id="home-menu"'))]
    for el_id in ("chat-new", "change-engine", "home-engine", "home-fixed"):
        assert f'id="{el_id}"' in menu
    assert 'id="chat-log"' not in menu
    assert "innerHTML" not in js
    texts = json.loads(static["i18n.json"])
    for code in (
        "chat_busy",
        "empty_message",
        "message_too_long",
        "chat_unavailable",
        "llm_error",
        "blocked",
        "body_too_large",
    ):
        assert f"err.{code}" in texts["it"] and f"err.{code}" in texts["en"]
    assert not re.search(r"prossimo aggiornamento|coming update", json.dumps(texts))


def test_the_status_line_is_where_the_form_cannot_cover_it() -> None:
    html = load_static()["index.html"].decode()
    form = html[html.index('id="chat-form"') :]
    assert 'id="chat-status"' in form[: form.index("</form>")]
