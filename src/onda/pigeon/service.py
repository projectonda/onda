"""The rules of the Piccione: who may talk, what waits for the owner.

Everything a peer can cause is in `_receive`: a question put in a list, or an
address changed. Whatever leaves the node starts from a method called by the
owner's page, or is a `Hello` (the address, to paired nodes only).
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import trio
from pydantic import ValidationError

from ..config import OndaSettings
from ..identity import Identity
from ..log import get_logger
from ..phone import lan_address
from .link import Link, Unreachable
from .messages import (
    MAX_NAME,
    MAX_PROBLEM,
    MAX_SUBJECT,
    Body,
    Code,
    Hello,
    Message,
    Pair,
    Paired,
    Question,
    split_addr,
    tidy,
)
from .store import Peer, PigeonStore, StoredQuestion

log = get_logger(__name__)

T = TypeVar("T")

CODE_LIFE_S = 600.0
RETRY_S = 60.0
HELLO_EVERY = 15  # rounds of RETRY_S


class PigeonError(Exception):
    """A refusal that the page can explain (`err.<code>`)."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass
class _OpenCode:
    secret: str
    until: float
    used_by: str | None = None


def _text(value: Any, limit: int, code: str, *, one_line: bool = False) -> str:
    if not isinstance(value, str):
        raise PigeonError(400, code)
    text = tidy(" ".join(value.split()) if one_line else value)
    if not 0 < len(text) <= limit:
        raise PigeonError(400, code)
    return text


class PigeonService:
    def __init__(
        self,
        settings: OndaSettings,
        identity: Identity,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.identity = identity
        self.store = PigeonStore(settings.pigeon_path)
        self.link = Link(
            identity,
            host=settings.pigeon_host,
            port=settings.pigeon_port,
            admits=self._admits,
            on_message=self._receive,
        )
        self._clock = clock
        # In RAM only: a restart cancels a code nobody has used.
        self._code: _OpenCode | None = None
        self._sending = trio.Lock()

    def close(self) -> None:
        self.store.close()

    async def serve(self) -> None:
        """Until cancelled. If it stops (a port in use) the node goes on, and it
        is started again after a while."""

        while True:
            try:
                async with trio.open_nursery() as nursery:

                    def started(nursery: trio.Nursery = nursery) -> None:
                        log.info("pigeon.listening", host=self.link.host, port=self.link.port)
                        nursery.start_soon(self._rounds)

                    nursery.start_soon(self.link.serve, started)
            except Exception as exc:
                log.error("pigeon.stopped", err=repr(exc))
            await trio.sleep(RETRY_S)

    async def _work(self, fn: Callable[..., T], *args: Any) -> T:
        return await trio.to_thread.run_sync(fn, *args)

    # ---- Where this node is ------------------------------------------------------------

    def _addrs(self) -> list[str]:
        """Empty without a network, or with an address that is not a home one."""

        host = self.settings.pigeon_host
        if ipaddress.IPv4Address(host).is_unspecified:
            found = lan_address()
            if found is None:
                return []
            host = found
        addr = f"{host}:{self.settings.pigeon_port}"
        try:
            split_addr(addr)  # the rule the other node will apply
        except ValueError:
            return []
        return [addr]

    # ---- From other nodes --------------------------------------------------------------

    def _open_code(self) -> _OpenCode | None:
        if self._code is not None and self._clock() >= self._code.until:
            self._code = None
        return self._code

    async def _admits(self, did: str) -> bool:
        # While a code is open anybody may knock, but only with it (`_receive`).
        return self._open_code() is not None or await self._work(self.store.peer, did) is not None

    async def _receive(self, message: Message) -> Message | None:
        did = message.sender
        try:
            body = message.parsed()
        except ValueError:
            log.info("pigeon.bad_body", from_did=did, kind=message.kind[:20])
            return None
        if isinstance(body, Pair):
            return await self._pair_with(did, body)
        if await self._work(self.store.peer, did) is None:
            return None
        if isinstance(body, Hello | Question):
            await self._moved(did, body.addrs)
        if isinstance(body, Question):
            result = await self._work(self._store_question, did, body)
            log.info("pigeon.question", from_did=did, result=result)
        # The same silence whatever happened to it.
        return None

    def _store_question(self, did: str, q: Question) -> str:
        limit = self.settings.pigeon_max_waiting
        return self.store.receive(did, q.id, q.subject, q.problem, limit=limit)

    async def _moved(self, did: str, addrs: list[str]) -> None:
        """A new address; loopback would be ours, not theirs."""

        here = ipaddress.IPv4Address(self.settings.pigeon_host).is_loopback
        usable = [
            a for a in addrs if here or not ipaddress.IPv4Address(a.partition(":")[0]).is_loopback
        ]
        if usable:
            await self._work(self.store.set_addrs, did, usable)

    async def _pair_with(self, did: str, body: Pair) -> Message | None:
        code = self._open_code()
        if code is None or not hmac.compare_digest(code.secret, body.secret):
            return None
        # One use. The same node may repeat it: the reply can get lost.
        if code.used_by not in (None, did):
            return None
        code.used_by = did
        await self._work(self.store.add_peer, did, body.name, body.addrs)
        log.info("pigeon.paired", with_did=did)
        name = await self._work(self.store.my_name)
        return self._message(did, Paired(name=name, addrs=self._addrs()))

    # ---- To other nodes ------------------------------------------------------------------

    def _message(self, did: str, body: Body) -> Message:
        return Message.build(self.identity, did, body)

    async def _send(self, peer: Peer, q: StoredQuestion) -> bool:
        body = Question(id=q.qid, subject=q.subject, problem=q.problem, addrs=self._addrs())
        try:
            await self.link.exchange(peer.did, peer.addrs, self._message(peer.did, body))
        except Unreachable as exc:
            log.info("pigeon.unreachable", to_did=peer.did, err=str(exc))
            return False
        await self._work(self.store.mark_sent, q.id)
        return True

    async def _rounds(self) -> None:
        """Questions that did not get there, and our address from time to time.

        The address: a router gives a new one now and then. Whoever has moved
        tells the others. If both moved at the same time they must pair again.
        """

        n = 0
        while True:
            try:
                await self.send_waiting(hello=n % HELLO_EVERY == 0)
            except (sqlite3.Error, OSError) as exc:
                log.warning("pigeon.round_failed", err=repr(exc))
            n += 1
            await trio.sleep(RETRY_S)

    async def send_waiting(self, *, hello: bool = False) -> None:
        async with self._sending:
            peers = {p.did: p for p in await self._work(self.store.peers)}
            unsent = [q for q in await self._work(self.store.questions, "out") if q.state == "unsent"]
            for did, peer in peers.items():
                mine = [q for q in unsent if q.peer == did]
                for q in mine:
                    if not await self._send(peer, q):
                        break  # it is off: not one timeout for each question
                if hello and not mine and (addrs := self._addrs()):
                    try:
                        await self.link.exchange(did, peer.addrs, self._message(did, Hello(addrs=addrs)))
                    except Unreachable:
                        log.debug("pigeon.unreachable", to_did=did)

    # ---- The owner's page ----------------------------------------------------------------

    def _need_link(self) -> list[str]:
        if not self.link.running:
            raise PigeonError(503, "pigeon_not_running")
        addrs = self._addrs()
        if not addrs:
            raise PigeonError(409, "pigeon_no_network")
        return addrs

    async def state(self) -> dict[str, Any]:
        peers = await self._work(self.store.peers)
        # Two nodes with the same name must not pass one for the other.
        same = Counter(p.name.casefold() for p in peers)
        names = {
            p.did: p.name if same[p.name.casefold()] == 1 else f"{p.name} (…{p.did[-6:]})"
            for p in peers
        }

        def view(q: StoredQuestion) -> dict[str, Any]:
            return {
                "id": q.id,
                "peer": names.get(q.peer, ""),
                "subject": q.subject,
                "problem": q.problem,
                "state": q.state,
                "created_at": q.created_at,
            }

        received = await self._work(self.store.questions, "in")
        sent = await self._work(self.store.questions, "out")
        return {
            "running": self.link.running,
            "name": await self._work(self.store.my_name),
            "peers": [{"did": p.did, "name": names[p.did], "paired_at": p.paired_at} for p in peers],
            "received": [view(q) for q in received if q.state != "no"],
            "sent": [view(q) for q in reversed(sent)],
        }

    async def new_code(self, data: dict[str, Any]) -> dict[str, Any]:
        """A new one cancels the one before."""

        name = _text(data.get("name"), MAX_NAME, "pigeon_name", one_line=True)
        addrs = self._need_link()
        await self._work(self.store.set_my_name, name)
        self._code = _OpenCode(secrets.token_urlsafe(16), self._clock() + CODE_LIFE_S)
        code = Code(did=self.identity.did, addrs=addrs, secret=self._code.secret)
        return {"code": code.to_text(), "minutes": int(CODE_LIFE_S // 60)}

    async def pair(self, data: dict[str, Any]) -> dict[str, Any]:
        name = _text(data.get("name"), MAX_NAME, "pigeon_name", one_line=True)
        try:
            code = Code.from_text(str(data.get("code")))
        except (ValueError, ValidationError):
            raise PigeonError(400, "pigeon_bad_code") from None
        if code.did == self.identity.did:
            raise PigeonError(400, "pigeon_own_code")
        addrs = self._need_link()
        await self._work(self.store.set_my_name, name)
        message = self._message(code.did, Pair(secret=code.secret, name=name, addrs=addrs))
        try:
            reply = await self.link.exchange(code.did, code.addrs, message)
        except Unreachable:
            raise PigeonError(502, "pigeon_unreachable") from None
        try:
            body = None if reply is None else reply.parsed()
        except ValueError:
            body = None
        if not isinstance(body, Paired):
            raise PigeonError(409, "pigeon_code_refused")
        # The address that has just worked, not the one it declares.
        await self._work(self.store.add_peer, code.did, body.name, code.addrs)
        return {"name": body.name}

    async def remove_peer(self, data: dict[str, Any]) -> dict[str, Any]:
        """Not told to the other node: from now on it is a stranger."""

        if not await self._work(self.store.remove_peer, str(data.get("did"))):
            raise PigeonError(404, "not_there")
        return {"ok": True}

    async def ask(self, data: dict[str, Any]) -> dict[str, Any]:
        subject = _text(data.get("subject"), MAX_SUBJECT, "pigeon_subject", one_line=True)
        problem = _text(data.get("problem"), MAX_PROBLEM, "pigeon_problem")
        did = str(data.get("did"))
        try:
            question = await self._work(
                self.store.ask, did, secrets.token_urlsafe(16), subject, problem
            )
        except KeyError:
            raise PigeonError(404, "pigeon_no_peer") from None
        # Saved first: if the other node is off, `_rounds` tries again.
        async with self._sending:
            peer = await self._work(self.store.peer, did)
            sent = peer is not None and await self._send(peer, question)
        return {"id": question.id, "sent": sent}

    async def decide(self, question_id: int, data: dict[str, Any]) -> dict[str, Any]:
        """Yes, no, not now. It stays here: nothing is sent, whatever the choice."""

        choice = data.get("choice")
        if choice not in ("yes", "no", "later"):
            raise PigeonError(400, "pigeon_choice")
        if not await self._work(self.store.decide, question_id, choice):
            raise PigeonError(404, "not_there")
        return {"ok": True}

    async def forget_sent(self, question_id: int) -> dict[str, Any]:
        if not await self._work(self.store.forget_sent, question_id):
            raise PigeonError(404, "not_there")
        return {"ok": True}
