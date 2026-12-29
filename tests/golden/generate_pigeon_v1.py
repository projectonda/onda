"""Writes pigeon_v1.json: the messages of the Piccione as version 1 sends them.

Run when protocol `/onda/pigeon/1` was defined, and again to add the last two
kinds, before any release. If the test fails, the
format has changed: that needs a new protocol name, not a new run of this.
"""

from __future__ import annotations

import json
from pathlib import Path

from onda.identity import Identity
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
)

ID = "abcdefghijklmnop"
PROBLEM = "La goccia si attacca al vetro.\nCome si evita?"

if __name__ == "__main__":
    a = Identity._from_seed(name="a", seed=bytes(range(32)))
    b = Identity._from_seed(name="b", seed=bytes(range(32, 64)))
    trace = Trace(
        id=ID, author=a.did, subject="Ferrofluido", problem=PROBLEM,
        outcome="solved", text="Vetro lavato con acetone.", date="2026-12-29",
    ).signed(a)
    bodies = [
        Pair(secret=ID, name="Ada", addrs=["192.168.1.7:7467"]),
        Paired(name="Béa", addrs=[]),
        Hello(addrs=["10.0.0.2:7467"]),
        Question(id=ID, subject="Ferrofluido", problem=PROBLEM, addrs=["192.168.1.7:7467"]),
        Answer(trace=trace),
        Withdraw(id=ID),
    ]
    golden = {
        "lines": [Message.build(a, b.did, body).to_line().decode() for body in bodies],
        "code": Code(did=a.did, addrs=["192.168.1.7:7467"], secret=ID).to_text(),
    }
    out = Path(__file__).with_name("pigeon_v1.json")
    out.write_text(json.dumps(golden, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
