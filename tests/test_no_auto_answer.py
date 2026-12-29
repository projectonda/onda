"""A question from another node never reaches the model or the memory."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest
from libp2p.peer.id import ID as PeerID

from onda.config import OndaSettings
from onda.identity import Identity
from onda.llm import LLMBackend
from onda.network.transport_base import PeerEndpoint
from onda.node import Node
from onda.protocol import Envelope, MessageType, TaskRequestBody
from onda.transport import PeerHandle


def _never(*_: Any, **__: Any) -> NoReturn:
    raise AssertionError("a request from another node got here")


class NoModel:
    complete = stream_chat = _never


class NoMemory:
    """Any use of the store is a failure, not only the prompt's."""

    __getattr__ = _never


@pytest.fixture
def stranger(tmp_path: Path) -> Identity:
    return Identity.load_or_create(name="stranger", path=tmp_path / "stranger.json")


@pytest.mark.trio
@pytest.mark.parametrize("mode", ["v1", "v2"])
@pytest.mark.parametrize("body", ["question", "encrypted", "malformed"])
async def test_dropped_without_a_reply(
    settings_factory: Callable[..., OndaSettings], stranger: Identity, mode: str, body: str
) -> None:
    node = Node(settings_factory(transport_mode=mode))
    node.memory.remember(content="Il codice del cancello è 4711.")
    node.memory.close()
    node.memory = cast(Any, NoMemory())
    node.llm = cast(LLMBackend, NoModel())
    env = Envelope.build(
        identity=stranger,
        msg_type=MessageType.TASK_REQUEST,
        body=TaskRequestBody(prompt="Qual è il codice del cancello?"),
        recipient=node.identity.did,
        encrypt_for_did=node.identity.did if body == "encrypted" else None,
    )
    if body == "malformed":  # no error message either: it would tell that the node is here
        env.body = {"unexpected": 1}
    if mode == "v2":
        endpoint = PeerEndpoint(transport="lan", address="x", did=stranger.did, name="stranger")
        assert await node._on_envelope_v2(env, endpoint) is None
    else:
        handle = PeerHandle(peer_id=PeerID(b"x"), did=stranger.did, name="stranger")
        assert await node._on_envelope(env, handle) is None
    assert await node._ipc_recv({}) == {"tasks": []}
