"""What two paired nodes say to each other: signed JSON, one message per line.

A format of its own, not a new type of the v0.1 `Envelope`: that one is pinned
by the golden tests, and nodes that only speak the Piccione never have to accept
the older messages. The signature is made by the same functions.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import unicodedata
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ..crypto import sign_payload, verify_payload
from ..identity import Identity, decode_did_key

# Signed with every message: a signature made here is valid nowhere else.
CONTEXT = "https://projectonda.com/ns/onda/pigeon/v1"
TRACE_CONTEXT = "https://projectonda.com/ns/onda/pigeon/v1/trace"
CODE_PREFIX = "onda1:"

MAX_NAME = 40
MAX_SUBJECT = 120
MAX_PROBLEM = 2000
MAX_ANSWER = 2000
MAX_ADDRS = 4


# ---- Text --------------------------------------------------------------------


def tidy(text: str) -> str:
    """Text as it is sent: no control characters, nor those that reverse the
    direction of writing, which can make a sentence look like another one."""

    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "".join(
        c
        for c in text
        if c == "\n"
        or not (
            unicodedata.category(c) in ("Cc", "Cs")
            or "\u202a" <= c <= "\u202e"
            or "\u2066" <= c <= "\u2069"
            or c in "\u200e\u200f"
        )
    )
    return unicodedata.normalize("NFC", text).strip()


def _is_tidy(text: str) -> str:
    # Refused, not cleaned: what is shown must be what was signed.
    if tidy(text) != text:
        raise ValueError("characters that are not allowed")
    return text


def _is_one_line(text: str) -> str:
    if "\n" in text:
        raise ValueError("more than one line")
    return _is_tidy(text)


# At the edges of a word only. "C++" and "C", "-5" and "5" stay different.
_PUNCTUATION = ".,;:!?…\"'“”‘’«»()"


def _normalised(text: str) -> str:
    words = unicodedata.normalize("NFKC", text).casefold().split()
    return " ".join(w for w in (word.strip(_PUNCTUATION) for word in words) if w)


def question_key(subject: str, problem: str) -> str:
    """The same for two questions that differ only in capitals, spaces and
    punctuation. A hash, so that a refused question can be recognised without
    keeping its text."""

    return hashlib.sha256(f"{_normalised(subject)}\0{_normalised(problem)}".encode()).hexdigest()


# ---- Addresses ---------------------------------------------------------------


def split_addr(addr: str) -> tuple[str, int]:
    """`192.168.1.7:7467`, only on the home network. ValueError otherwise.

    A peer tells us where to call it back: without this check it could make the
    node connect anywhere on the internet.
    """

    host, _, port = addr.partition(":")
    ip = ipaddress.IPv4Address(host)
    if not ip.is_private or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        raise ValueError("not an address of a home network")
    if not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
        raise ValueError("bad port")
    return str(ip), int(port)


def _is_addr(addr: str) -> str:
    split_addr(addr)
    return addr


Name = Annotated[str, Field(min_length=1, max_length=MAX_NAME), AfterValidator(_is_one_line)]
Subject = Annotated[str, Field(min_length=1, max_length=MAX_SUBJECT), AfterValidator(_is_one_line)]
Problem = Annotated[str, Field(min_length=1, max_length=MAX_PROBLEM), AfterValidator(_is_tidy)]
AnswerText = Annotated[str, Field(min_length=1, max_length=MAX_ANSWER), AfterValidator(_is_tidy)]
Addrs = Annotated[list[Annotated[str, AfterValidator(_is_addr)]], Field(max_length=MAX_ADDRS)]
Token = Annotated[str, Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]


def _verify(did: str, payload: dict[str, Any], signature: str) -> bool:
    try:
        raw = base64.b64decode(signature, validate=True)
    except (ValueError, binascii.Error):
        return False
    return verify_payload(signer_did=did, payload=payload, signature=raw)


# ---- Bodies --------------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Pair(_Body):
    """"I have your code": the only thing a node that is not paired can say."""

    secret: Token
    name: Name
    addrs: Addrs


class Paired(_Body):
    """The reply to `Pair`."""

    name: Name
    addrs: Addrs


class Hello(_Body):
    """"My address is this now": home routers change them."""

    addrs: Addrs


class Question(_Body):
    id: Token
    subject: Subject
    problem: Problem
    addrs: Addrs


class Trace(_Body):
    """How it ended, as its author wrote and signed it.

    With a signature of its own, besides the message's: it stays valid when the
    message is gone, and it is the same for everybody who receives it. It does
    not say who asked.
    """

    id: Token
    author: str
    subject: Subject
    problem: Problem
    outcome: Literal["solved", "workaround", "open"]
    text: AnswerText
    date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    signature: str = ""

    def _signable(self) -> dict[str, Any]:
        return {"@context": TRACE_CONTEXT, **self.model_dump(exclude={"signature"})}

    def signed(self, identity: Identity) -> Trace:
        signature = base64.b64encode(sign_payload(identity, self._signable())).decode("ascii")
        return self.model_copy(update={"signature": signature})

    def verify(self) -> bool:
        return _verify(self.author, self._signable(), self.signature)


class Answer(_Body):
    trace: Trace


class Withdraw(_Body):
    """"Do not count on that answer any more": from its author only."""

    id: Token


Body = Pair | Paired | Hello | Question | Answer | Withdraw
_KINDS: dict[
    str,
    type[Pair] | type[Paired] | type[Hello] | type[Question] | type[Answer] | type[Withdraw],
] = {
    "pair": Pair,
    "paired": Paired,
    "hello": Hello,
    "question": Question,
    "answer": Answer,
    "withdraw": Withdraw,
}


# ---- Message ---------------------------------------------------------------------


class Message(_Body):
    context: Literal["https://projectonda.com/ns/onda/pigeon/v1"] = Field(
        default="https://projectonda.com/ns/onda/pigeon/v1", alias="@context"
    )
    kind: str
    sender: str = Field(alias="from")
    recipient: str = Field(alias="to")
    body: dict[str, Any]
    signature: str = ""

    @classmethod
    def build(cls, identity: Identity, recipient: str, body: Body) -> Message:
        kind = next(k for k, model in _KINDS.items() if type(body) is model)
        fields: dict[str, Any] = {
            "kind": kind,
            "from": identity.did,
            "to": recipient,
            "body": body.model_dump(mode="json"),
        }
        message = cls(**fields)
        signature = sign_payload(identity, message._signable())
        message.signature = base64.b64encode(signature).decode("ascii")
        return message

    def _signable(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude={"signature"})

    def verify(self) -> bool:
        return _verify(self.sender, self._signable(), self.signature)

    def parsed(self) -> Body:
        """ValueError for a kind this version does not know, or a bad body."""

        model = _KINDS.get(self.kind)
        if model is None:
            raise ValueError(f"unknown kind {self.kind[:20]!r}")
        return model.model_validate(self.body)

    def to_line(self) -> bytes:
        return self.model_dump_json(by_alias=True).encode("utf-8") + b"\n"

    @classmethod
    def from_line(cls, line: bytes) -> Message:
        return cls.model_validate_json(line)


# ---- Pairing code ------------------------------------------------------------------


class Code(_Body):
    """What the owner copies from one node to the other. The DID in it is the
    public key: whoever answers at that address must prove to have that key."""

    did: str
    addrs: Addrs
    secret: Token

    def to_text(self) -> str:
        raw = json.dumps(self.model_dump(), separators=(",", ":")).encode()
        return CODE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def from_text(cls, text: str) -> Code:
        """ValueError if it is not a code. Spaces and line breaks are ignored:
        a message or an e-mail may have added them."""

        text = "".join(text.split())
        if not text.startswith(CODE_PREFIX) or len(text) > 2000:
            raise ValueError("not a pairing code")
        raw = text.removeprefix(CODE_PREFIX)
        code = cls.model_validate_json(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        decode_did_key(code.did)
        if not code.addrs:
            raise ValueError("no address")
        return code
