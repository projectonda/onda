"""The Piccione: questions between paired nodes (docs/v0.3-pigeon.md).

Two real nodes in one process, each used through the routes of its page, with
the real libp2p between them.
"""

from __future__ import annotations

import ast
import base64
import errno
import json
import re
import shutil
import socket
import sqlite3
import stat
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import trio
from pydantic import ValidationError
from structlog.testing import capture_logs

import onda.pigeon
from onda.config import OndaSettings
from onda.crypto import sign_payload
from onda.identity import Identity
from onda.node import Node
from onda.pigeon import link as link_module
from onda.pigeon import service as service_module
from onda.pigeon.link import Link, Unreachable, why
from onda.pigeon.messages import (
    Answer,
    Code,
    Hello,
    Message,
    Pair,
    Paired,
    Question,
    Trace,
    Withdraw,
    question_key,
    split_addr,
    tidy,
)
from onda.pigeon.service import PigeonService
from onda.pigeon.store import PigeonStore
from onda.web.app import load_static

from .test_web_chat import GOOD, _client, _login

SUBJECT = "Ferrofluido"
PROBLEM = "La goccia si attacca al vetro.\nCome si evita?"
ANSWER = "Vetro lavato con acetone,\npoi sciacquato due volte."
ID = "abcdefghijklmnop"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def home() -> Iterator[Path]:
    # Short: the path of a Unix socket has a limit, and on macOS tmp_path is over it.
    path = Path(tempfile.mkdtemp(prefix="onda-"))
    yield path
    shutil.rmtree(path)


class Box:
    """A node and the browser of its owner."""

    def __init__(self, node: Node, http: httpx.AsyncClient) -> None:
        assert node.web is not None and node.web.pigeon is not None
        self.node = node
        self.http = http
        self.service: PigeonService = node.web.pigeon

    async def post(self, path: str, status: int = 200, **body: Any) -> Any:
        r = await self.http.post("/api/pigeon" + path, json=body)
        assert r.status_code == status, r.text
        return r.json()

    async def state(self) -> Any:
        r = await self.http.get("/api/pigeon")
        assert r.status_code == 200, r.text
        return r.json()

    async def answer(self, text: str = ANSWER, outcome: str = "solved") -> Any:
        """Yes to the first question waiting, the preview, the confirmation."""

        [q, *_] = (await self.state())["received"]
        await self.post(f"/questions/{q['id']}/decide", choice="yes")
        path = f"/questions/{q['id']}"
        seen = await self.post(path + "/preview", text=text, outcome=outcome)
        await self.post(path + "/answer", text=seen["text"], outcome=seen["outcome"],
                        date=seen["date"], to=seen["to"])
        return seen

    async def ask(self, to: Box, subject: str = SUBJECT, problem: str = PROBLEM) -> Any:
        did = to.node.identity.did
        return await self.post("/questions", did=did, subject=subject, problem=problem)


def _settings(home: Path, name: str, **kw: Any) -> OndaSettings:
    fields: dict[str, Any] = {
        "home_dir": home,
        "name": name,
        "host": "127.0.0.1",
        "port": _free_port(),
        "enable_mdns": False,
        "llm_backend": "echo",
        "web_enabled": True,
        "web_port": _free_port(),
        "pigeon_enabled": True,
        "pigeon_host": "127.0.0.1",
        "pigeon_port": _free_port(),
    }
    return OndaSettings(**{**fields, **kw})


@asynccontextmanager
async def _running(s: OndaSettings) -> AsyncIterator[Box]:
    node = Node(s)
    assert node.web is not None
    async with trio.open_nursery() as nursery, _client(node.web) as http:
        nursery.start_soon(node.run)
        box = Box(node, http)
        with trio.fail_after(20):
            while not box.service.link.running:
                await trio.sleep(0.02)
        if node.web.auth.setup_required:
            await _login(http, node.web)
        else:
            await http.post("/api/login", json={"password": GOOD})
        yield box
        nursery.cancel_scope.cancel()
    node.web.close()


@asynccontextmanager
async def _two(home: Path, **kw: Any) -> AsyncIterator[tuple[Box, Box]]:
    async with _running(_settings(home, "a", **kw)) as a, _running(_settings(home, "b", **kw)) as b:
        yield a, b


async def _pair(a: Box, b: Box) -> None:
    code = (await b.post("/code", name="Bea"))["code"]
    assert await a.post("/pair", name="Ada", code=code) == {"name": "Bea"}


def _names(state: Any) -> list[str]:
    return [p["name"] for p in state["peers"]]


# ---- Two nodes ------------------------------------------------------------------------


@pytest.mark.trio
async def test_a_question_reaches_the_person_and_waits(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        assert _names(await a.state()) == ["Bea"] and _names(await b.state()) == ["Ada"]

        assert (await a.ask(b))["sent"] is True
        [q] = (await b.state())["received"]
        assert (q["peer"], q["subject"], q["problem"], q["state"]) == ("Ada", SUBJECT, PROBLEM, "waiting")
        [mine] = (await a.state())["sent"]
        assert mine["state"] == "sent"

        # The other direction, on the connection that is already there.
        assert (await b.ask(a, "Altro", "Domanda"))["sent"] is True
        assert [q["subject"] for q in (await a.state())["received"]] == ["Altro"]


@pytest.mark.trio
async def test_nothing_leaves_whatever_the_owner_chooses(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        for i in range(4):
            await a.ask(b, problem=f"Domanda {i}")
        before = await a.state()

        async def left(*_: Any) -> None:
            raise AssertionError("something left the node")

        monkeypatch.setattr(b.service.link, "exchange", left)
        yes, no, later, _ = (await b.state())["received"]
        for q, choice in ((yes, "yes"), (no, "no"), (later, "later")):
            await b.post(f"/questions/{q['id']}/decide", choice=choice)
        state = (await b.state())["received"]
        assert [q["state"] for q in state] == ["yes", "later", "waiting"]
        assert await a.state() == before  # who asked cannot tell one choice from another

        await b.post(f"/questions/{later['id']}/decide", choice="no")
        await b.post(f"/questions/{no['id']}/decide", 404, choice="yes")
        await b.post(f"/questions/{later['id']}/decide", 400, choice="perhaps")


@pytest.mark.trio
async def test_after_a_no_the_text_is_erased_and_the_question_does_not_come_back(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        [q] = (await b.state())["received"]
        await b.post(f"/questions/{q['id']}/decide", choice="no")
        assert PROBLEM.splitlines()[0].encode() not in b.node.settings.pigeon_path.read_bytes()

        # In other capitals and spaces too; for who asks it is one question, sent.
        await a.ask(b, "  ferrofluido! ", PROBLEM.upper().replace("\n", "  "))
        assert (await b.state())["received"] == []
        assert [s["state"] for s in (await a.state())["sent"]] == ["sent"]

        # Deleted on this side and asked again: the same.
        [s] = (await a.state())["sent"]
        await a.post(f"/questions/{s['id']}/forget")
        assert (await a.state())["sent"] == []
        await a.ask(b)
        assert (await b.state())["received"] == []


@pytest.mark.trio
async def test_a_peer_cannot_fill_the_list(home: Path) -> None:
    async with _two(home, pigeon_max_waiting=2) as (a, b):
        await _pair(a, b)
        for i in range(4):
            assert (await a.ask(b, problem=f"Domanda {i}"))["sent"] is True  # silence, not a refusal
        received = (await b.state())["received"]
        assert [q["problem"] for q in received] == ["Domanda 0", "Domanda 1"]
        # "Not now" still waits; a decision makes room.
        await b.post(f"/questions/{received[0]['id']}/decide", choice="later")
        await a.ask(b, problem="Domanda 2")
        assert len((await b.state())["received"]) == 2
        await b.post(f"/questions/{received[0]['id']}/decide", choice="no")
        await a.ask(b, problem="Domanda 2")
        assert [q["problem"] for q in (await b.state())["received"]] == ["Domanda 1", "Domanda 2"]


@pytest.mark.trio
async def test_a_node_that_is_not_paired_gets_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _two(home) as (a, b):
        where = b.service._addrs()
        did = b.node.identity.did
        question = Question(id=ID, subject=SUBJECT, problem=PROBLEM, addrs=[])

        async def say(*bodies: Any) -> list[Message | None]:
            return [
                await a.service.link.exchange(did, where, Message.build(a.node.identity, did, body))
                for body in bodies
            ]

        read: list[Message] = []
        received = b.service.link._on_message

        async def spy(message: Message) -> Message | None:
            read.append(message)
            return await received(message)

        monkeypatch.setattr(b.service.link, "_on_message", spy)
        wrong = Pair(secret="x" * 22, name="Eva", addrs=[])
        assert await say(question, Hello(addrs=[]), wrong) == [None] * 3
        assert read == []  # closed before reading: not even the size of what it sent matters

        # While a code is open it may knock, and still gets nothing without the code.
        await b.post("/code", name="Bea")
        assert await say(question, Hello(addrs=[]), wrong) == [None] * 3
        assert len(read) == 3
        state = await b.state()
        assert state["peers"] == [] and state["received"] == []

        await a.post("/questions", 404, did=did, subject="x", problem="y")


@pytest.mark.trio
async def test_a_removed_node_is_a_stranger_again(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        await b.post("/peers/remove", did=a.node.identity.did)
        await b.post("/peers/remove", 404, did=a.node.identity.did)
        assert (await b.state())["received"] == []
        assert (await a.ask(b, problem="Un'altra"))["sent"] is True  # it learns nothing
        state = await b.state()
        assert state["received"] == [] and state["peers"] == []


@pytest.mark.trio
async def test_a_code_is_for_one_node_and_for_a_short_time(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _two(home) as (a, b), _running(_settings(home, "c")) as c:
        code = (await b.post("/code", name="Bea"))["code"]
        await b.post("/pair", 400, name="Bea", code=code)  # its own
        await a.post("/pair", 400, name="Ada", code=code[:-9])
        await a.post("/pair", 400, name=" ", code=code)
        # Broken over two lines by an e-mail; and the reply may get lost: again.
        await a.post("/pair", name="Ada", code=code[:40] + "\n  " + code[40:])
        await a.post("/pair", name="Ada", code=code)
        await c.post("/pair", 409, name="Carlo", code=code)
        assert _names(await b.state()) == ["Ada"]

        old = (await b.post("/code", name="Bea"))["code"]
        new = (await b.post("/code", name="Bea"))["code"]
        await c.post("/pair", 409, name="Carlo", code=old)
        now = b.service._clock()
        monkeypatch.setattr(b.service, "_clock", lambda: now + service_module.CODE_LIFE_S + 1)
        await c.post("/pair", 409, name="Carlo", code=new)
        assert _names(await b.state()) == ["Ada"]

        # Two nodes with the same name can be told apart.
        last = (await b.post("/code", name="Bea"))["code"]
        await c.post("/pair", name="ada", code=last)
        names = _names(await b.state())
        assert len(set(names)) == 2 and all(c.isascii() or "…" in n for n in names for c in n)


@pytest.mark.trio
async def test_a_question_waits_for_a_node_that_is_off(home: Path) -> None:
    async with _running(_settings(home, "a")) as a:
        here = _settings(home, "b")
        async with _running(here) as b:
            await _pair(a, b)
            did = b.node.identity.did
        r = await a.post("/questions", did=did, subject=SUBJECT, problem=PROBLEM)
        assert r["sent"] is False
        assert [q["state"] for q in (await a.state())["sent"]] == ["unsent"]

        # It is on again, at another address: it says so, and then the question arrives.
        async with _running(here.model_copy(update={"pigeon_port": _free_port()})) as b:
            with trio.fail_after(20):
                while (await a.service._work(a.service.store.peers))[0].addrs != tuple(b.service._addrs()):
                    await trio.sleep(0.05)
            await a.service.send_waiting()
            assert [q["subject"] for q in (await b.state())["received"]] == [SUBJECT]
            assert [q["state"] for q in (await a.state())["sent"]] == ["sent"]


@pytest.mark.trio
async def test_no_model_and_no_memory(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)

        def used(*_: Any, **__: Any) -> None:
            raise AssertionError("the Piccione must not do this")

        for box in (a, b):
            monkeypatch.setattr(type(box.node.llm), "complete", used)
            monkeypatch.setattr(type(box.node.llm), "stream_chat", used)

        def memory(box: Box) -> list[str]:
            box.node.memory._conn.commit()
            with sqlite3.connect(box.node.settings.memory_path) as conn:
                return list(conn.iterdump())

        before = [memory(a), memory(b)]
        await a.ask(b)
        await b.answer()
        await a.ask(b)
        await b.post("/answers/withdraw", id=(await b.state())["answers"][0]["id"])
        assert [memory(a), memory(b)] == before


# ---- PASS of the milestone (CLAUDE.md, section (f)) ----------------------------------------


@pytest.mark.trio
async def test_pass_1_a_asks_b_says_yes_a_receives_the_signed_answer(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        seen = await b.answer()
        assert seen["to"] == ["Ada"]

        [q] = (await a.state())["sent"]
        # What arrived is what the preview showed, to the letter.
        shown = {k: v for k, v in seen.items() if k not in ("id", "to")}
        assert {k: q["answer"][k] for k in shown} == shown
        assert (shown["subject"], shown["problem"], shown["text"]) == (SUBJECT, PROBLEM, ANSWER)
        assert q["answer"]["withdrawn"] is False

        # Both keep it, signed by the author.
        [kept] = a.service.store.answers().values()
        [mine] = b.service.store.traces()
        assert kept.trace == mine and mine.author == b.node.identity.did and mine.verify()
        state = await b.state()
        assert state["received"] == []
        assert state["answers"][0]["given"] == [{"peer": "Ada", "state": "sent"}]


@pytest.mark.trio
@pytest.mark.parametrize("choice", ["no", "later", None, "yes"])
async def test_pass_2_without_the_confirmation_no_answer_leaves(home: Path, choice: str | None) -> None:
    """Also after a yes, a draft and its preview: only the confirmation sends."""

    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        [q] = (await b.state())["received"]
        path = f"/questions/{q['id']}"
        if choice is not None:
            await b.post(path + "/decide", choice=choice)
        status = 200 if choice == "yes" else 404
        await b.post(path + "/preview", status, text=ANSWER, outcome="solved")
        if choice != "yes":
            await b.post(path + "/answer", 404, text=ANSWER, outcome="solved", to=["Ada"])
        await b.service.send_waiting(hello=True)
        await a.ask(b)  # asking again does not help
        assert [q["answer"] for q in (await a.state())["sent"]] == [None]
        assert b.service.store.traces() == [] and b.service.store.given() == []


@pytest.mark.trio
async def test_pass_3_the_same_question_again_gets_the_trace_by_itself(home: Path) -> None:
    async with _two(home) as (a, b), _running(_settings(home, "c")) as c:
        await _pair(a, b)
        await a.ask(b)
        await b.answer()
        [first] = (await a.state())["sent"]
        await a.post(f"/questions/{first['id']}/forget")
        assert (await a.state())["sent"] == []

        await a.ask(b, SUBJECT.upper(), "  " + PROBLEM)
        [again] = (await a.state())["sent"]
        assert again["answer"]["text"] == ANSWER
        assert (await b.state())["received"] == []

        # Another paired node too, also one paired later.
        code = (await b.post("/code", name="Bea"))["code"]
        await c.post("/pair", name="Carlo", code=code)
        await c.ask(b)
        assert (await c.state())["sent"][0]["answer"]["text"] == ANSWER
        state = await b.state()
        assert state["received"] == []
        assert [g["peer"] for g in state["answers"][0]["given"]] == ["Ada", "Carlo"]


@pytest.mark.trio
async def test_pass_4_after_the_withdrawal_the_trace_is_no_longer_given(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        await b.answer()
        [mine] = (await b.state())["answers"]
        assert await b.post("/answers/withdraw", id=mine["id"]) == {"told": ["Ada"], "waiting": []}
        await b.post("/answers/withdraw", 404, id=mine["id"])
        assert ANSWER.splitlines()[0].encode() not in b.node.settings.pigeon_path.read_bytes()

        # The copy stays, and says so.
        [q] = (await a.state())["sent"]
        assert q["answer"]["withdrawn"] is True and q["answer"]["text"] == ANSWER

        await a.post(f"/questions/{q['id']}/forget")
        await a.ask(b)
        assert (await a.state())["sent"][0]["answer"] is None
        # For the author it is a new question: they may write a better answer.
        await b.answer("Meglio con l'alcol.", "workaround")
        assert (await a.state())["sent"][0]["answer"]["text"] == "Meglio con l'alcol."


@pytest.mark.trio
async def test_pass_5_a_node_that_is_not_paired_gets_nothing(home: Path) -> None:
    async with _two(home) as (a, b), _running(_settings(home, "c")) as c:
        await _pair(a, b)
        await a.ask(b)
        await b.answer()
        # C asks the question that has a trace, also while a code is open.
        did = b.node.identity.did
        message = Message.build(
            c.node.identity, did, Question(id=ID, subject=SUBJECT, problem=PROBLEM, addrs=[])
        )
        for _ in range(2):
            assert await c.service.link.exchange(did, b.service._addrs(), message) is None
            await b.post("/code", name="Bea")
        assert [g.peer for g in b.service.store.given()] == [a.node.identity.did]
        assert (await b.state())["received"] == []


# ---- Answers and traces ----------------------------------------------------------------------


@pytest.mark.trio
async def test_only_what_was_in_the_preview_leaves(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        [q] = (await b.state())["received"]
        path = f"/questions/{q['id']}"
        await b.post(path + "/decide", choice="yes")
        seen = await b.post(path + "/preview", text=" x\u202e \r\ny ", outcome="open")
        assert seen["text"] == "x \ny"
        for bad in ({"text": " x "}, {"to": []}, {"to": ["Ada", "Carlo"]}, {"to": None}, {"date": "2020-01-01"}):
            body = {"text": "x", "outcome": "open", "date": seen["date"], "to": ["Ada"], **bad}
            assert await b.post(path + "/answer", 409, **body) == {"error": "pigeon_preview"}
        for bad in ({"text": ""}, {"text": "x" * 2001}, {"outcome": "maybe"}):
            await b.post(path + "/preview", 400, **{"text": "x", "outcome": "open", **bad})
        assert (await a.state())["sent"][0]["answer"] is None
        # The owner can still change their mind.
        await b.post(path + "/decide", choice="no")
        await b.post(path + "/preview", 404, text="x", outcome="open")


@pytest.mark.trio
async def test_an_answer_goes_to_who_asked_the_same_except_after_a_no(home: Path) -> None:
    async with (
        _two(home) as (a, b),
        _running(_settings(home, "c")) as c,
        _running(_settings(home, "d")) as d,
    ):
        for box, name in ((a, "Ada"), (c, "Carlo"), (d, "Dora")):
            code = (await b.post("/code", name="Bea"))["code"]
            await box.post("/pair", name=name, code=code)
            await box.ask(b)
        of = {q["peer"]: q["id"] for q in (await b.state())["received"]}
        await b.post(f"/questions/{of['Dora']}/decide", choice="no")
        assert (await b.answer())["to"] == ["Ada", "Carlo"]
        assert (await b.state())["received"] == []
        for box in (a, c):
            assert (await box.state())["sent"][0]["answer"]["text"] == ANSWER
        await d.ask(b)
        assert (await d.state())["sent"][0]["answer"] is None


@pytest.mark.trio
async def test_answer_and_withdrawal_wait_for_a_node_that_is_off(home: Path) -> None:
    there = _settings(home, "a")
    async with _running(_settings(home, "b")) as b:
        async with _running(there) as a:
            await _pair(a, b)
            await a.ask(b)
        await b.answer()
        assert (await b.state())["answers"][0]["given"] == [{"peer": "Ada", "state": "unsent"}]

        async with _running(there) as a:
            await b.service.send_waiting()
            assert (await a.state())["sent"][0]["answer"]["text"] == ANSWER

        [mine] = (await b.state())["answers"]
        assert await b.post("/answers/withdraw", id=mine["id"]) == {"told": [], "waiting": ["Ada"]}
        async with _running(there) as a:
            await b.service.send_waiting()
            assert (await a.state())["sent"][0]["answer"]["withdrawn"] is True
            assert b.service.store.given() == []


@pytest.mark.trio
async def test_a_failure_with_one_node_does_not_stop_the_others(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _two(home) as (a, b), _running(_settings(home, "c")) as c:
        await _pair(a, b)
        code = (await c.post("/code", name="Carlo"))["code"]
        await a.post("/pair", name="Ada", code=code)
        real = a.service._send_all

        async def send_all(peer: Any) -> int:
            if peer.did == b.node.identity.did:
                raise RuntimeError("unexpected")
            await trio.sleep(0.1)
            return await real(peer)

        a.service.store.ask(c.node.identity.did, ID, SUBJECT, PROBLEM)
        monkeypatch.setattr(a.service, "_send_all", send_all)
        await a.service.send_waiting()
        assert len((await c.state())["received"]) == 1


@pytest.mark.trio
async def test_an_answer_nobody_asked_for_or_of_somebody_else_is_dropped(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        await a.ask(b)
        eva = Identity.generate("eva")

        def trace(author: Identity, signer: Identity, subject: str = SUBJECT) -> Trace:
            return Trace(
                id=ID, author=author.did, subject=subject, problem=PROBLEM,
                outcome="solved", text="x", date="2026-12-29",
            ).signed(signer)

        me, did = b.node.identity, a.node.identity.did
        good = trace(me, me)
        bad = (trace(eva, eva), trace(me, eva), trace(me, me, "Altro"), good.model_copy(update={"text": "y"}))
        for t in bad:
            await b.service.link.exchange(did, a.service._addrs(), Message.build(me, did, Answer(trace=t)))
        assert a.service.store.answers() == {}
        await b.service.link.exchange(did, a.service._addrs(), Message.build(me, did, Answer(trace=good)))
        assert len(a.service.store.answers()) == 1
        # Only its author can withdraw it.
        assert a.service.store.mark_withdrawn(eva.did, ID) is False
        assert a.service.store.mark_withdrawn(me.did, ID) is True


def test_a_file_of_the_first_version_is_updated(tmp_path: Path) -> None:
    from onda.pigeon import store as store_module

    path = tmp_path / "pigeon.sqlite"
    with sqlite3.connect(path) as conn:
        for statement in store_module._MIGRATE_0_TO_1:
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO peers VALUES ('did:key:x', 'Ada', '[]', '2026-12-29')")
    store = PigeonStore(path)
    assert [p.name for p in store.peers()] == ["Ada"] and store.traces() == []
    store.close()
    PigeonStore(path).close()


# ---- The link -------------------------------------------------------------------------


@pytest.mark.trio
async def test_a_message_of_another_node_is_not_accepted_from_this_one(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        eva = Identity.generate("eva")
        did, where = b.node.identity.did, b.service._addrs()
        body = Question(id=ID, subject=SUBJECT, problem=PROBLEM, addrs=[])
        forged = Message.build(eva, did, body)
        for_other = Message.build(a.node.identity, eva.did, body)
        changed = Message.build(a.node.identity, did, body)
        changed.body["subject"] = "Altro"
        for message in (forged, for_other, changed):
            assert await a.service.link.exchange(did, where, message) is None
        assert (await b.state())["received"] == []


@pytest.mark.trio
async def test_a_bad_body_from_a_paired_node_is_dropped_in_silence(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        did = b.node.identity.did
        good = {"id": ID, "subject": SUBJECT, "problem": PROBLEM, "addrs": []}
        for kind, body in (
            ("question", {**good, "subject": "x" * 121}),
            ("question", {"id": ID}),
            ("task", good),
        ):
            message = Message.build(a.node.identity, did, Question.model_validate(good))
            message.kind, message.body = kind, body
            signature = sign_payload(a.node.identity, message._signable())
            message.signature = base64.b64encode(signature).decode()
            # None: closed like any other. A failure would be `Unreachable`.
            assert await a.service.link.exchange(did, b.service._addrs(), message) is None
        assert (await b.state())["received"] == []


@pytest.mark.trio
async def test_a_message_too_long_is_not_kept(home: Path) -> None:
    async with _two(home) as (a, b):
        await _pair(a, b)
        did = b.node.identity.did
        body = Question(id=ID, subject=SUBJECT, problem=PROBLEM, addrs=[])
        message = Message.build(a.node.identity, did, body)
        message.body["problem"] = "x" * 200_000
        with pytest.raises(Unreachable):
            await a.service.link.exchange(did, b.service._addrs(), message)
        assert (await b.state())["received"] == []


@pytest.mark.trio
async def test_whoever_answers_must_have_the_key_in_the_code(home: Path) -> None:
    async with _two(home) as (a, b):
        await b.post("/code", name="Bea")
        assert b.service._code is not None
        other = Identity.generate("other").did
        code = Code(did=other, addrs=b.service._addrs(), secret=b.service._code.secret)
        await a.post("/pair", 502, name="Ada", code=code.to_text())
        assert (await a.state())["peers"] == [] and (await b.state())["peers"] == []


async def _failed_pairing(a: Box, b: Box, status: int = 502, **change: Any) -> Any:
    """What the log of `a` says after a pairing that does not succeed."""

    await b.post("/code", name="Bea")
    assert b.service._code is not None
    secret = b.service._code.secret
    fields = {"did": b.node.identity.did, "addrs": b.service._addrs(), "secret": secret, **change}
    with capture_logs() as logs:
        await a.post("/pair", status, name="Ada", code=Code(**fields).to_text())
    assert secret not in repr(logs)
    [line] = [x for x in logs if x["event"].startswith("pigeon.pair_")]
    assert line["addrs"] == fields["addrs"] and line["with_did"] == fields["did"]
    return line


def _first(line: Any) -> str:
    # Then there is a second try: libp2p 0.6 (the installer) dials again, newer
    # ones refuse for a while a node that has just failed. So, also, two new nodes
    # for each kind of failure.
    return str(line["err"]).partition("; again: ")[0]


# Two real computers, 2026-12-29: the page said "does not answer" and the log said
# nothing. Every kind of failure must be told from the others.


@pytest.mark.trio
async def test_the_log_says_that_the_port_is_closed(home: Path) -> None:
    async with _two(home) as (a, b):
        line = await _failed_pairing(a, b, addrs=[f"127.0.0.1:{_free_port()}"])
        assert _first(line) == "connect: ConnectionRefusedError ECONNREFUSED"


async def denied(*_a: Any, **_kw: Any) -> None:  # wrapped as trio does
    no = OSError(errno.EHOSTUNREACH, "No route to host")
    raise OSError("all attempts failed") from ExceptionGroup("all attempts failed", [no])


@pytest.mark.trio
async def test_the_log_says_that_the_system_found_no_way(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _two(home) as (a, b):
        monkeypatch.setattr(trio, "open_tcp_stream", denied)
        assert _first(await _failed_pairing(a, b)) == "connect: OSError EHOSTUNREACH"


@pytest.mark.trio
@pytest.mark.parametrize("mac", [True, False])
async def test_on_a_mac_the_page_names_the_permission(
    home: Path, monkeypatch: pytest.MonkeyPatch, mac: bool
) -> None:
    monkeypatch.setattr(service_module, "ON_MAC", mac)
    async with _two(home) as (a, b):
        code = (await b.post("/code", name="Bea"))["code"]
        with monkeypatch.context() as m:
            m.setattr(trio, "open_tcp_stream", denied)
            r = await a.post("/pair", 502, name="Ada", code=code)
            assert r["error"] == ("pigeon_no_way_mac" if mac else "pigeon_unreachable")
            # Paired from the other side, as on the real Mac; then a restart of b.
            a.service.store.add_peer(b.node.identity.did, "Bea", b.service._addrs())
            b.service.store.add_peer(a.node.identity.did, "Ada", a.service._addrs())
            assert (await a.state())["no_way_mac"] is False
            await a.service.send_waiting(hello=True)
            assert (await a.state())["no_way_mac"] is mac


@pytest.mark.trio
async def test_the_page_stops_saying_it_when_the_permission_is_given(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "ON_MAC", True)
    async with _running(_settings(home, "a")) as a:
        peer = Identity.generate("b").did
        a.service.store.add_peer(peer, "Bea", ["127.0.0.1:1"])
        replies: list[Any] = [Unreachable("connect: OSError EHOSTUNREACH"), None]

        async def exchange(*_a: Any) -> None:
            reply = replies.pop(0)
            if reply is not None:
                raise reply

        monkeypatch.setattr(a.service.link, "exchange", exchange)
        await a.service.send_waiting(hello=True)
        assert (await a.state())["no_way_mac"] is True
        await a.service.send_waiting()  # no hello due, nothing waiting: it tries all the same
        assert (await a.state())["no_way_mac"] is False and replies == []


@pytest.mark.trio
async def test_the_log_says_that_nobody_replied(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(link_module, "DIAL_S", 1.5)
    async with _two(home) as (a, b):
        [mute] = await trio.open_tcp_listeners(0, host="127.0.0.1")  # accepts, never speaks
        port = mute.socket.getsockname()[1]
        line = await _failed_pairing(a, b, addrs=[f"127.0.0.1:{port}"])
        assert _first(line) == "connect: TooSlowError"
        await mute.aclose()


@pytest.mark.trio
async def test_the_log_says_that_it_is_another_node_or_an_old_code(home: Path) -> None:
    async with _two(home) as (a, b):
        line = await _failed_pairing(a, b, did=Identity.generate("other").did)
        assert _first(line).startswith("connect: ")
        assert "ECONNREFUSED" not in line["err"] and "TooSlowError" not in line["err"]
        line = await _failed_pairing(a, b, 409, secret="x" * 22)
        assert line["event"] == "pigeon.pair_refused"


@pytest.mark.trio
async def test_the_log_says_why_a_question_did_not_get_there(home: Path) -> None:
    async with _running(_settings(home, "a")) as a:
        async with _running(_settings(home, "b")) as b:
            await _pair(a, b)
            addrs = b.service._addrs()
        with capture_logs() as logs:
            await a.ask(b)
        [line] = [x for x in logs if x["event"] == "pigeon.unreachable"]
        assert list(line["addrs"]) == addrs and "ECONNREFUSED" in line["err"]
        assert SUBJECT not in repr(logs) and "goccia" not in repr(logs)


@pytest.mark.trio
async def test_no_text_of_an_error_goes_in_the_log(home: Path) -> None:
    async with _two(home) as (a, b):
        message = Message.build(a.node.identity, b.node.identity.did, Hello(addrs=[]))
        with pytest.raises(Unreachable) as caught:
            await a.service.link.exchange(b.node.identity.did, ["8.8.8.8:1"], message)
        assert str(caught.value) == "prepare: ValueError"


def test_why_of_a_reply_that_is_not_a_message() -> None:
    """`errors` is a method in pydantic, a list in the group of libp2p."""

    with pytest.raises(ValidationError) as caught:
        Hello(addrs="x")  # type: ignore[arg-type]  # wrong on purpose
    assert why(caught.value) == "ValidationError"


def test_why_does_not_repeat_texts_and_ends_with_a_loop() -> None:
    a, b = ValueError("a secret"), OSError(errno.ENETUNREACH, "a secret")
    a.__cause__, b.__cause__ = b, a
    assert why(a) == ""  # no first cause: nothing to say, but it ends
    assert why(ExceptionGroup("x", [ValueError("a secret"), ValueError("b")])) == "ValueError"


@pytest.mark.trio
async def test_a_port_in_use_stops_the_piccione_and_not_the_node(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "RETRY_S", 0.2)
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    settings = _settings(home, "a", pigeon_port=taken.getsockname()[1])
    service = PigeonService(settings, Identity.load_or_create(name="a", path=settings.identity_path))
    async with trio.open_nursery() as nursery:
        nursery.start_soon(service.serve)
        await trio.sleep(0.5)
        assert (await service.state())["running"] is False
        with pytest.raises(service_module.PigeonError, match="pigeon_not_running"):
            await service.new_code({"name": "Ada"})
        taken.close()
        with trio.fail_after(20):
            while not service.link.running:
                await trio.sleep(0.05)
        nursery.cancel_scope.cancel()
    service.close()


# ---- Messages and texts ------------------------------------------------------------------


def test_the_format_is_pinned() -> None:
    """Two versions of Onda must understand each other: a change here needs a
    new protocol name, not a new expected value."""

    a = Identity._from_seed(name="a", seed=bytes(range(32)))
    b = Identity._from_seed(name="b", seed=bytes(range(32, 64)))
    golden = json.loads((Path(__file__).parent / "golden" / "pigeon_v1.json").read_text("utf-8"))
    bodies: list[Any] = [
        Pair(secret=ID, name="Ada", addrs=["192.168.1.7:7467"]),
        Paired(name="Béa", addrs=[]),
        Hello(addrs=["10.0.0.2:7467"]),
        Question(id=ID, subject=SUBJECT, problem=PROBLEM, addrs=["192.168.1.7:7467"]),
    ]
    trace = Trace(
        id=ID, author=a.did, subject=SUBJECT, problem=PROBLEM,
        outcome="solved", text="Vetro lavato con acetone.", date="2026-12-29",
    ).signed(a)
    assert trace.verify() and not trace.model_copy(update={"outcome": "open"}).verify()
    bodies += [Answer(trace=trace), Withdraw(id=ID)]
    lines = [Message.build(a, b.did, body).to_line().decode() for body in bodies]
    assert lines == golden["lines"]
    for line, body in zip(golden["lines"], bodies, strict=True):
        message = Message.from_line(line.encode())
        assert message.verify() and message.parsed() == body
    code = Code(did=a.did, addrs=["192.168.1.7:7467"], secret=ID)
    assert code.to_text() == golden["code"] and Code.from_text(golden["code"]) == code


@pytest.mark.parametrize(
    "body",
    [
        {"subject": "a\u202eb"},  # writes backwards
        {"subject": "a\nb"},
        {"subject": ""},
        {"subject": "x" * 121},
        {"problem": "a\x1b[2J"},
        {"problem": "x" * 2001},
        {"id": "../../x"},
        {"addrs": ["8.8.8.8:7467"]},
        {"addrs": ["192.168.1.7:7467"] * 5},
        {"extra": 1},
    ],
)
def test_a_bad_question_is_refused(body: dict[str, Any]) -> None:
    good = {"id": ID, "subject": "s", "problem": "p", "addrs": []}
    Question.model_validate(good)
    with pytest.raises(ValidationError):
        Question.model_validate({**good, **body})


def test_addresses_are_only_of_a_home_network() -> None:
    assert split_addr("192.168.1.7:7467") == ("192.168.1.7", 7467)
    for bad in ("8.8.8.8:1", "0.0.0.0:1", "224.0.0.1:1", "host:1", "192.168.1.7", "10.0.0.1:0",
                "10.0.0.1:65536", "10.0.0.1:²", "[::1]:1", "10.0.0.1:1/x"):
        with pytest.raises(ValueError):
            split_addr(bad)


def test_what_makes_two_questions_the_same() -> None:
    assert question_key("Ferro fluido", "Come?") == question_key(" ferro  FLUIDO.", "«come»")
    for one, other in (("C", "C++"), ("5", "-5"), ("a b", "ab"), ("v1.2", "v12"), ("perche", "perché")):
        assert question_key(one, "x") != question_key(other, "x")
    assert question_key("a b", "c") != question_key("a", "b c")


def test_tidy_text_is_accepted_as_it_is() -> None:
    for text in ("  a\r\nb\tc \x00", "\u202ea\u2066 ", "e\u0301", "\u200f x"):
        assert tidy(tidy(text)) == tidy(text)
    assert tidy(" a\r\nb\u202e ") == "a\nb"


@pytest.mark.parametrize("text", ["", "ciao", "onda1:", "onda1:%%%", "onda1:" + "A" * 3000])
def test_what_is_not_a_code(text: str) -> None:
    with pytest.raises(ValueError):
        Code.from_text(text)
    raw = base64.urlsafe_b64encode(json.dumps({"did": "did:web:x", "addrs": [], "secret": ID}).encode())
    with pytest.raises(ValueError):
        Code.from_text("onda1:" + raw.decode())


# ---- Store, settings, page ------------------------------------------------------------------


def test_the_file_is_private_and_opens_again(tmp_path: Path) -> None:
    path = tmp_path / "pigeon.sqlite"
    store = PigeonStore(path)
    store.add_peer("did:key:x", "Ada", ["10.0.0.1:1"])
    assert store.receive("did:key:x", ID, "s", "p", limit=1) == "new"
    assert store.receive("did:key:y", ID, "s", "p", limit=1) == "stranger"
    store.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    store = PigeonStore(path)
    assert [q.subject for q in store.questions("in")] == ["s"]
    store.close()


@pytest.mark.trio
async def test_an_address_that_is_not_a_home_one_is_explained(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = Identity.load_or_create(name="a", path=home / "a" / "identity.json")
    monkeypatch.setattr(Link, "running", property(lambda _: True))
    for host, found in (("8.8.8.8", None), ("0.0.0.0", "8.8.8.8"), ("0.0.0.0", None)):
        monkeypatch.setattr(service_module, "lan_address", lambda found=found: found)
        service = PigeonService(_settings(home, "a", pigeon_host=host), ident)
        service.store.add_peer("did:key:x", "Ada", ["10.0.0.1:1"])
        await service.send_waiting(hello=True)  # nothing to say, and no error
        with pytest.raises(service_module.PigeonError, match="pigeon_no_network"):
            await service.new_code({"name": "Ada"})
        service.close()


def test_off_unless_asked_for(home: Path) -> None:
    fields = OndaSettings.model_fields
    assert fields["pigeon_enabled"].default is False
    node = Node(_settings(home, "off", pigeon_enabled=False))
    assert node.web is not None and node.web.pigeon is None
    assert "Piccione" not in node._network() and not node.settings.pigeon_path.exists()
    node.web.close()
    on = Node(_settings(home, "on"))
    assert "Piccione on" in on._network()
    assert on.web is not None
    on.web.close()
    with pytest.raises(RuntimeError, match="ONDA_WEB_ENABLED"):
        Node(_settings(home, "noweb", web_enabled=False))
    with pytest.raises(ValidationError):
        _settings(home, "bad", pigeon_host="localhost")


@pytest.mark.trio
async def test_the_routes_need_the_login_and_the_piccione(home: Path) -> None:
    routes = ["", "/code", "/pair", "/peers/remove", "/questions", "/questions/1/decide", "/questions/1/forget",
              "/questions/1/preview", "/questions/1/answer", "/answers/withdraw"]
    for on, status in ((True, 401), (False, 503)):
        node = Node(_settings(home, f"n{on}", pigeon_enabled=on))
        assert node.web is not None
        async with _client(node.web) as c:
            if not on:
                await _login(c, node.web)
            for path in routes:
                r = await (c.post("/api/pigeon" + path, json={}) if path else c.get("/api/pigeon"))
                assert r.status_code == status, path
        node.web.close()


def test_nothing_else_reads_what_other_people_wrote() -> None:
    package = Path(onda.pigeon.__file__).parent
    imported = {
        alias.name if isinstance(n, ast.Import) else f"{n.module}.{alias.name}"
        for f in package.glob("*.py")
        for n in ast.walk(ast.parse(f.read_text("utf-8")))
        if isinstance(n, ast.Import | ast.ImportFrom)
        for alias in n.names
    }
    for module in ("llm", "memory", "projects", "recall", "extract", "chat", "profile", "interview"):
        assert not [i for i in imported if module in i.split(".")], module
    users = {
        str(f.relative_to(package.parent))
        for f in package.parent.rglob("*.py")
        if package not in f.parents and re.search(r"import Pigeon|from .*\bpigeon\b|\bpigeon_path\b|pigeon\.sqlite", f.read_text("utf-8"))
    }
    assert users == {"config.py", "node.py", "web/app.py", "web/server.py"}


def test_the_page_has_its_texts() -> None:
    static = load_static()
    js = static["app.js"].decode()
    texts = json.loads(static["i18n.json"])["it"]
    used = set(re.findall(r'"(pigeon\.[a-z_]+[a-z])"', js))
    used |= {"pigeon.outcome_" + v for v in ("solved", "workaround", "open")}
    assert used and used <= set(texts), used - set(texts)
    source = (Path(service_module.__file__)).read_text("utf-8") + '"pigeon_unavailable"'
    codes = set(re.findall(r'"(pigeon_[a-z_]+)"', source))
    assert {f"err.{c}" for c in codes} <= set(texts), codes


def test_link_has_no_other_protocol() -> None:
    # What the older transports answer to anybody (their name) is not served here.
    source = Path(Link.serve.__code__.co_filename).read_text("utf-8")
    assert source.count("set_stream_handler") == 1
