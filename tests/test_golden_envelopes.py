"""Golden wire vectors: v0.2 network compatibility guard.

`tests/golden/envelopes_v0_2.json` holds envelopes signed with fixed TEST keys
(generated from main at dfecc78, the v0.2 wire format). Every PR must keep:

  * the serialized bytes identical (parse -> re-serialize round trip, and a
    fresh `Envelope.build` with the same inputs);
  * the signatures identical (Ed25519 is deterministic) and valid;
  * the encrypted vector decryptable to the same plaintext, with the same
    ciphertext for the same nonce.

If one of these fails, the change breaks interop with deployed v0.2 nodes.
That needs an explicit protocol decision, not a fixture update.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from nacl.public import Box

from onda import protocol
from onda.crypto import (
    canonical_json,
    sign_payload,
    x25519_keypair_from_identity,
    x25519_public_from_did,
)
from onda.identity import Identity
from onda.protocol import Envelope, MessageType, TaskRequestBody, TaskResponseBody

GOLDEN = json.loads(
    (Path(__file__).parent / "golden" / "envelopes_v0_2.json").read_text(encoding="utf-8")
)
CASES = {c["name"]: c for c in GOLDEN["cases"]}
PLAIN = ["task_request", "task_response"]


@pytest.fixture
def identities(tmp_path: Path) -> dict[str, Identity]:
    # Load through the public on-disk format rather than private constructors.
    out: dict[str, Identity] = {}
    for name, data in GOLDEN["identities"].items():
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({"name": name, "seed_hex": data["test_only_seed_hex"]}))
        ident = Identity.load(path)
        assert ident.did == data["did"]
        out[name] = ident
    return out


def _wire_without_signature(wire: str) -> dict[str, Any]:
    obj: dict[str, Any] = json.loads(wire)
    del obj["signature"]
    return obj


def test_message_type_values_are_pinned() -> None:
    assert {m.value for m in MessageType} == {
        "TaskRequest",
        "TaskResponse",
        "Discovery",
        "ProximityCarrier",
    }


@pytest.mark.parametrize("name", list(CASES))
def test_roundtrip_is_byte_identical(name: str) -> None:
    wire = CASES[name]["wire"]
    env = Envelope.from_json(wire)
    assert env.to_json() == wire
    assert Envelope.from_json(wire.encode("utf-8")).to_json().encode("utf-8") == wire.encode("utf-8")


@pytest.mark.parametrize("name", list(CASES))
def test_signature_is_identical_and_valid(name: str, identities: dict[str, Identity]) -> None:
    case = CASES[name]
    env = Envelope.from_json(case["wire"])
    assert env.verify()
    # Protocol definition: sign canonical(envelope minus "signature").
    signable = _wire_without_signature(case["wire"])
    assert canonical_json(signable).decode("utf-8") == case["signable_canonical"]
    resigned = sign_payload(identities[case["signer"]], signable)
    assert base64.b64encode(resigned).decode("ascii") == case["signature"]


@pytest.mark.parametrize("name", list(CASES))
def test_tampered_vector_is_rejected(name: str) -> None:
    obj = json.loads(CASES[name]["wire"])
    obj["issued_at"] = "2026-05-09T12:00:01+00:00"
    assert not Envelope.from_json(json.dumps(obj)).verify()


@pytest.mark.parametrize("name", PLAIN)
def test_fresh_build_is_byte_identical(
    name: str, identities: dict[str, Identity], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = CASES[name]
    expected = json.loads(case["wire"])

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.fromisoformat(expected["issued_at"]).astimezone(UTC)

    # `id` and `issued_at` come from default factories; freeze their sources.
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(expected["id"]))
    monkeypatch.setattr(protocol, "datetime", _FrozenDatetime)

    msg_type = MessageType(expected["@type"])
    body_model = {
        MessageType.TASK_REQUEST: TaskRequestBody,
        MessageType.TASK_RESPONSE: TaskResponseBody,
    }[msg_type]
    env = Envelope.build(
        identity=identities[case["signer"]],
        msg_type=msg_type,
        body=body_model.model_validate(case["plaintext_body"]),
        recipient=expected["to"],
    )
    assert env.to_json() == case["wire"]


def test_encrypted_vector(identities: dict[str, Identity]) -> None:
    case = CASES["task_request_encrypted"]
    alice, bob = identities[case["signer"]], identities[case["encrypt_for"]]
    env = Envelope.from_json(case["wire"])
    assert env.encrypted and env.verify()

    # Same plaintext + same nonce -> same ciphertext (NaCl box layout: nonce||ct).
    sk, _ = x25519_keypair_from_identity(alice)
    box = Box(sk, x25519_public_from_did(bob.did))
    nonce = bytes.fromhex(case["nonce_hex"])
    ciphertext = box.encrypt(canonical_json(case["plaintext_body"]), nonce)
    assert base64.b64encode(bytes(ciphertext)).decode("ascii") == env.body["ciphertext"]

    assert env.decrypted_body(bob) == case["plaintext_body"]
    parsed = env.parsed_body(bob)
    assert isinstance(parsed, TaskRequestBody)
    assert parsed.model_dump(mode="json") == case["plaintext_body"]
