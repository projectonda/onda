"""Paired nodes, questions and traces, in `pigeon.sqlite`.

A file of its own, not tables in `memory.sqlite`: what comes from other people
must never be read by what builds a prompt, and the easiest proof is that it is
not there.

This class blocks on the disk: call it from a worker thread (#40).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .messages import Trace, question_key

SCHEMA_VERSION = 2

# Received: waiting -> yes | no | later (and later -> yes | no).
# Sent: unsent -> sent. A sent question never says more: a "no" is not told.
_MIGRATE_0_TO_1 = (
    """CREATE TABLE peers (
        did        TEXT PRIMARY KEY,
        name       TEXT NOT NULL,
        addrs      TEXT NOT NULL,  -- JSON list of "ip:port"
        paired_at  TEXT NOT NULL
    )""",
    """CREATE TABLE questions (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        direction   TEXT NOT NULL CHECK (direction IN ('in', 'out')),
        peer        TEXT NOT NULL REFERENCES peers(did) ON DELETE CASCADE,
        qid         TEXT NOT NULL,  -- chosen by who asks
        key         TEXT NOT NULL,  -- question_key(): the same question, asked again
        subject     TEXT NOT NULL,  -- empty after a "no"
        problem     TEXT NOT NULL,
        state       TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        CHECK ((direction = 'in' AND state IN ('waiting', 'later', 'yes', 'no'))
            OR (direction = 'out' AND state IN ('unsent', 'sent'))),
        UNIQUE (direction, peer, key)
    )""",
    "CREATE TABLE me (name TEXT NOT NULL)",  # the name shown to paired nodes; at most one row
)

# Traces are kept as their signed JSON: what is given is what was signed.
# A received question with a trace is answered; a sent one, if it is in `received`.
_MIGRATE_1_TO_2 = (
    """CREATE TABLE traces (  -- written here
        tid   TEXT PRIMARY KEY,
        key   TEXT NOT NULL UNIQUE,
        json  TEXT NOT NULL
    )""",
    """CREATE TABLE given (  -- who has a trace of ours, or is about to
        tid    TEXT NOT NULL,  -- outlives the trace: a withdrawal has to be told
        peer   TEXT NOT NULL REFERENCES peers(did) ON DELETE CASCADE,
        state  TEXT NOT NULL CHECK (state IN ('unsent', 'sent', 'withdraw')),
        PRIMARY KEY (tid, peer)
    )""",
    """CREATE TABLE received (  -- written by others
        question   INTEGER PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
        tid        TEXT NOT NULL,
        json       TEXT NOT NULL,
        withdrawn  INTEGER NOT NULL DEFAULT 0
    )""",
)


@dataclass(frozen=True)
class Peer:
    did: str
    name: str
    addrs: tuple[str, ...]
    paired_at: str


@dataclass(frozen=True)
class StoredQuestion:
    id: int
    direction: str
    peer: str
    qid: str
    subject: str
    problem: str
    state: str
    created_at: str


@dataclass(frozen=True)
class Given:
    trace_id: str
    peer: str
    state: str


@dataclass(frozen=True)
class Received:
    trace: Trace
    withdrawn: bool


_QUESTION = "id, direction, peer, qid, subject, problem, state, created_at"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class PigeonStore:
    def __init__(self, path: Path) -> None:
        # Created here with its mode, not by SQLite with the umask's.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA secure_delete = ON")  # deleted text is overwritten
        with self._transaction():
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for target, statements in ((1, _MIGRATE_0_TO_1), (SCHEMA_VERSION, _MIGRATE_1_TO_2)):
                if version < target:
                    for statement in statements:
                        self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA user_version = {target}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _all(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ---- Peers ---------------------------------------------------------------------

    def my_name(self) -> str:
        rows = self._all("SELECT name FROM me")
        return str(rows[0]["name"]) if rows else ""

    def set_my_name(self, name: str) -> None:
        with self._transaction():
            self._conn.execute("DELETE FROM me")
            self._conn.execute("INSERT INTO me(name) VALUES (?)", (name,))

    def peers(self) -> list[Peer]:
        return [
            Peer(r["did"], r["name"], tuple(json.loads(r["addrs"])), r["paired_at"])
            for r in self._all("SELECT * FROM peers ORDER BY paired_at, did")
        ]

    def peer(self, did: str) -> Peer | None:
        return next((p for p in self.peers() if p.did == did), None)

    def add_peer(self, did: str, name: str, addrs: Sequence[str]) -> None:
        """Paired again: the new name and address, the same questions."""

        with self._transaction():
            self._conn.execute(
                "INSERT INTO peers(did, name, addrs, paired_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(did) DO UPDATE SET name = excluded.name, addrs = excluded.addrs",
                (did, name, json.dumps(list(addrs)), _now()),
            )

    def set_addrs(self, did: str, addrs: Sequence[str]) -> None:
        with self._transaction():
            self._conn.execute(
                "UPDATE peers SET addrs = ? WHERE did = ?", (json.dumps(list(addrs)), did)
            )

    def remove_peer(self, did: str) -> bool:
        """With its questions, in both directions, and the answers it gave."""

        with self._transaction():
            return self._conn.execute("DELETE FROM peers WHERE did = ?", (did,)).rowcount > 0

    # ---- Questions -------------------------------------------------------------------

    def questions(self, direction: str) -> list[StoredQuestion]:
        rows = self._all(
            f"SELECT {_QUESTION} FROM questions WHERE direction = ? ORDER BY id", direction
        )
        return [StoredQuestion(**dict(r)) for r in rows]

    def receive(self, peer: str, qid: str, subject: str, problem: str, *, limit: int) -> str | Trace:
        """The trace, if its author has answered this already. Otherwise "new", or
        why it is dropped: "stranger", "known" (also if it was refused: asking
        again is not a way around a no), "full"."""

        with self._transaction():
            if not self._all("SELECT 1 FROM peers WHERE did = ?", peer):
                return "stranger"  # the pairing was removed a moment ago
            key = question_key(subject, problem)
            before = self._all(
                "SELECT state FROM questions WHERE direction = 'in' AND peer = ? AND key = ?", peer, key
            )
            # A "no" said to this peer wins over the trace.
            if before and before[0]["state"] == "no":
                return "known"
            for row in self._all("SELECT tid, json FROM traces WHERE key = ?", key):
                self._conn.execute(
                    "INSERT OR REPLACE INTO given(tid, peer, state) VALUES (?, ?, 'sent')",
                    (row["tid"], peer),
                )
                return Trace.model_validate_json(row["json"])
            if before:
                return "known"
            waiting = self._all(
                "SELECT COUNT(*) AS n FROM questions WHERE direction = 'in' AND peer = ? "
                "AND state IN ('waiting', 'later')",
                peer,
            )[0]["n"]
            if waiting >= limit:
                return "full"
            self._insert("in", peer, qid, key, subject, problem, "waiting")
            return "new"

    def ask(self, peer: str, qid: str, subject: str, problem: str) -> StoredQuestion:
        """A question to send. The same one again is sent again, not doubled.
        KeyError if the node is not paired."""

        with self._transaction():
            if not self._all("SELECT 1 FROM peers WHERE did = ?", peer):
                raise KeyError(peer)
            key = question_key(subject, problem)
            self._conn.execute(
                "UPDATE questions SET state = 'unsent' WHERE direction = 'out' AND peer = ? AND key = ?",
                (peer, key),
            )
            if not self._conn.execute("SELECT changes()").fetchone()[0]:
                self._insert("out", peer, qid, key, subject, problem, "unsent")
            row = self._all(
                f"SELECT {_QUESTION} FROM questions WHERE direction = 'out' AND peer = ? AND key = ?",
                peer, key,
            )[0]
            return StoredQuestion(**dict(row))

    def _insert(self, *values: str) -> None:
        self._conn.execute(
            "INSERT INTO questions(direction, peer, qid, key, subject, problem, state, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, _now()),
        )

    def mark_sent(self, question_id: int) -> None:
        with self._transaction():
            self._conn.execute(
                "UPDATE questions SET state = 'sent' WHERE id = ? AND direction = 'out'", (question_id,)
            )

    def decide(self, question_id: int, state: str) -> bool:
        """The owner's choice. False if there is no such question to decide.

        After a "no" the text is erased; the key stays, so that the same question
        does not come back. A "yes" can be taken back until the answer is written.
        """

        if state not in ("yes", "no", "later"):
            raise ValueError(f"unknown choice {state!r}")
        erase = ", subject = '', problem = ''" if state == "no" else ""
        with self._transaction():
            done = self._conn.execute(
                f"UPDATE questions SET state = ?{erase} WHERE id = ? AND direction = 'in' "
                "AND (state IN ('waiting', 'later') OR (state = 'yes' AND ? = 'no' "
                "AND key NOT IN (SELECT key FROM traces)))",
                (state, question_id, state),
            )
            return done.rowcount > 0

    def forget_sent(self, question_id: int) -> bool:
        with self._transaction():
            done = self._conn.execute(
                "DELETE FROM questions WHERE id = ? AND direction = 'out'", (question_id,)
            )
            return done.rowcount > 0

    # ---- Traces written here ------------------------------------------------------------

    def to_answer(self, question_id: int) -> tuple[StoredQuestion, list[str]]:
        """A question with a "yes" and no answer, and the peers who get the answer:
        whoever has asked the same, except after a "no". KeyError if there is none."""

        with self._transaction():
            return self._to_answer(question_id)

    def _to_answer(self, question_id: int) -> tuple[StoredQuestion, list[str]]:
        rows = self._all(
            f"SELECT {_QUESTION}, key FROM questions WHERE id = ? AND direction = 'in' "
            "AND state = 'yes' AND key NOT IN (SELECT key FROM traces)",
            question_id,
        )
        if not rows:
            raise KeyError(question_id)
        fields = dict(rows[0])
        same = self._all(
            "SELECT peer FROM questions WHERE direction = 'in' AND key = ? AND state <> 'no' ORDER BY id",
            fields.pop("key"),
        )
        return StoredQuestion(**fields), [str(r["peer"]) for r in same]

    def publish(self, question_id: int, trace: Trace) -> list[str]:
        """Keep the answer, to be sent to the peers returned."""

        with self._transaction():
            _, peers = self._to_answer(question_id)
            key = question_key(trace.subject, trace.problem)
            self._conn.execute(
                "INSERT INTO traces(tid, key, json) VALUES (?, ?, ?)",
                (trace.id, key, trace.model_dump_json()),
            )
            self._conn.execute(
                "UPDATE questions SET state = 'yes' WHERE direction = 'in' AND key = ? AND state <> 'no'",
                (key,),
            )
            self._conn.executemany(
                "INSERT INTO given(tid, peer, state) VALUES (?, ?, 'unsent')",
                [(trace.id, peer) for peer in peers],
            )
            return peers

    def traces(self) -> list[Trace]:
        return [
            Trace.model_validate_json(r["json"])
            for r in self._all("SELECT json FROM traces ORDER BY rowid DESC")
        ]

    def given(self) -> list[Given]:
        return [
            Given(r["tid"], r["peer"], r["state"])
            for r in self._all("SELECT * FROM given ORDER BY rowid")
        ]

    def mark_given(self, trace_id: str, peer: str) -> None:
        with self._transaction():
            self._conn.execute(
                "UPDATE given SET state = 'sent' WHERE tid = ? AND peer = ? AND state = 'unsent'",
                (trace_id, peer),
            )

    def withdraw(self, trace_id: str) -> list[str]:
        """Erase the trace. Returns the peers to tell. KeyError if it is not there.

        Its questions go too: asked again, they are new ones for the owner, who
        may want to write a better answer.
        """

        with self._transaction():
            rows = self._all("SELECT key FROM traces WHERE tid = ?", trace_id)
            if not rows:
                raise KeyError(trace_id)
            self._conn.execute("DELETE FROM traces WHERE tid = ?", (trace_id,))
            self._conn.execute(
                "DELETE FROM questions WHERE direction = 'in' AND key = ? AND state = 'yes'",
                (rows[0]["key"],),
            )
            # Also where it seems not to have arrived: the confirmation can get lost.
            self._conn.execute("UPDATE given SET state = 'withdraw' WHERE tid = ?", (trace_id,))
            return [r["peer"] for r in self._all("SELECT peer FROM given WHERE tid = ?", trace_id)]

    def told_withdrawn(self, trace_id: str, peer: str) -> None:
        with self._transaction():
            self._conn.execute(
                "DELETE FROM given WHERE tid = ? AND peer = ? AND state = 'withdraw'", (trace_id, peer)
            )

    # ---- Traces written by others ---------------------------------------------------------

    def keep_answer(self, peer: str, trace: Trace) -> bool:
        """Only if we have asked that peer that question. A new answer takes the
        place of the one before: its author has withdrawn that, even if the news
        has not arrived."""

        with self._transaction():
            rows = self._all(
                "SELECT id FROM questions WHERE direction = 'out' AND peer = ? AND key = ?",
                peer, question_key(trace.subject, trace.problem),
            )
            if not rows:
                return False
            question = rows[0]["id"]
            if self._all("SELECT 1 FROM received WHERE question = ? AND tid = ?", question, trace.id):
                return True  # it may be marked as withdrawn: that stays
            self._conn.execute(
                "INSERT OR REPLACE INTO received(question, tid, json) VALUES (?, ?, ?)",
                (question, trace.id, trace.model_dump_json()),
            )
            self._conn.execute("UPDATE questions SET state = 'sent' WHERE id = ?", (question,))
            return True

    def mark_withdrawn(self, peer: str, trace_id: str) -> bool:
        with self._transaction():
            done = self._conn.execute(
                "UPDATE received SET withdrawn = 1 WHERE tid = ? "
                "AND question IN (SELECT id FROM questions WHERE direction = 'out' AND peer = ?)",
                (trace_id, peer),
            )
            return done.rowcount > 0

    def answers(self) -> dict[int, Received]:
        """By question."""

        return {
            r["question"]: Received(Trace.model_validate_json(r["json"]), bool(r["withdrawn"]))
            for r in self._all("SELECT * FROM received")
        }
