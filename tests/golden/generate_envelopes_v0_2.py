"""Generate the golden v0.2 envelope vectors in `envelopes_v0_2.json`.

Run ONLY on a deliberate protocol change (and say so in the PR): the whole
point of the vectors is that they never change by accident. They were first
generated from main at dfecc78 (v0.2 wire format, before the v0.3 work).

    python tests/golden/generate_envelopes_v0_2.py

Determinism: Ed25519 signatures are deterministic; `id` and `issued_at` are
fixed by patching the default factories' sources (`uuid.uuid4`,
`datetime.now`) and the NaCl box nonce is fixed by patching PyNaCl's nonce
source. All of this is generator-only; the test uses public APIs.
"""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import nacl.public

from onda import protocol
from onda.crypto import canonical_json
from onda.identity import Identity
from onda.protocol import Envelope, MessageType, TaskRequestBody, TaskResponseBody

OUT = Path(__file__).with_name("envelopes_v0_2.json")
# TEST_ONLY_SEED: public label from which the test keys are derived.
# These keys are published in the repo; never use them for anything real.
TEST_ONLY_SEED = "onda-golden-v0.2"
ISSUED_AT = datetime(2026, 5, 9, 12, 0, 0, tzinfo=UTC)


def test_identity(name: str) -> Identity:
    seed = hashlib.sha256(f"{TEST_ONLY_SEED}/{name}".encode()).digest()
    return Identity._from_seed(name=name, seed=seed)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return ISSUED_AT


def build(
    *,
    case: str,
    msg_id: str,
    signer: Identity,
    msg_type: MessageType,
    body: TaskRequestBody | TaskResponseBody,
    recipient: Identity | None,
    encrypt_for: Identity | None = None,
    nonce: bytes | None = None,
) -> dict[str, Any]:
    orig_uuid4, orig_dt, orig_random = uuid.uuid4, protocol.datetime, nacl.public.random
    uuid.uuid4 = lambda: uuid.UUID(msg_id)
    protocol.datetime = _FrozenDatetime
    if nonce is not None:
        nacl.public.random = lambda size=32: nonce
    try:
        env = Envelope.build(
            identity=signer,
            msg_type=msg_type,
            body=body,
            recipient=recipient.did if recipient else None,
            encrypt_for_did=encrypt_for.did if encrypt_for else None,
        )
    finally:
        uuid.uuid4, protocol.datetime, nacl.public.random = orig_uuid4, orig_dt, orig_random
    assert env.id == msg_id and env.verify()
    return {
        "name": case,
        "signer": signer.name,
        "encrypt_for": encrypt_for.name if encrypt_for else None,
        "nonce_hex": nonce.hex() if nonce else None,
        "plaintext_body": body.model_dump(mode="json"),
        "signable_canonical": canonical_json(env._signable()).decode("utf-8"),
        "signature": env.signature,
        "wire": env.to_json(),
    }


def main() -> None:
    alice, bob = test_identity("alice"), test_identity("bob")
    req_id = "00000000-0000-4000-8000-000000000001"
    cases = [
        build(
            case="task_request",
            msg_id=req_id,
            signer=alice,
            msg_type=MessageType.TASK_REQUEST,
            body=TaskRequestBody(
                prompt="Qual è la capitale d'Italia? 🇮🇹",
                max_tokens=256,
                hints={"lang": "it", "b": [1, 2], "a": {"z": True, "y": None}},
            ),
            recipient=bob,
        ),
        build(
            case="task_response",
            msg_id="00000000-0000-4000-8000-000000000002",
            signer=bob,
            msg_type=MessageType.TASK_RESPONSE,
            body=TaskResponseBody(in_reply_to=req_id, answer="Roma.", responder_name="bob"),
            recipient=alice,
        ),
        build(
            case="task_request_encrypted",
            msg_id="00000000-0000-4000-8000-000000000003",
            signer=alice,
            msg_type=MessageType.TASK_REQUEST,
            body=TaskRequestBody(prompt="Messaggio cifrato per bob — àèìòù"),
            recipient=bob,
            encrypt_for=bob,
            nonce=bytes(range(24)),
        ),
    ]
    doc = {
        "_comment": "Golden v0.2 wire vectors. Do not edit by hand; see generate_envelopes_v0_2.py.",
        "generated_from": sys.argv[1] if len(sys.argv) > 1 else "unknown",
        "TEST_ONLY_SEED": TEST_ONLY_SEED,
        "identities": {
            i.name: {"test_only_seed_hex": i.seed.hex(), "did": i.did} for i in (alice, bob)
        },
        "cases": cases,
    }
    OUT.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
