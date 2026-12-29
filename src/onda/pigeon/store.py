"""Paired nodes and questions, in `pigeon.sqlite`.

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

from .messages import question_key

SCHEMA_VERSION = 1

# Received: waiting -> yes | no | later (and later -> yes | no).
# Sent: unsent -> sent. A sent question never says more: a "no" is not told.
_SCHEMA = (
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
            if self._conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                for statement in _SCHEMA:
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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
        """With its questions, in both directions."""

        with self._transaction():
            return self._conn.execute("DELETE FROM peers WHERE did = ?", (did,)).rowcount > 0

    # ---- Questions -------------------------------------------------------------------

    def questions(self, direction: str) -> list[StoredQuestion]:
        rows = self._all(
            f"SELECT {_QUESTION} FROM questions WHERE direction = ? ORDER BY id", direction
        )
        return [StoredQuestion(**dict(r)) for r in rows]

    def receive(self, peer: str, qid: str, subject: str, problem: str, *, limit: int) -> str:
        """"new", or why it is dropped: "stranger", "known" (also if it was
        refused: asking again is not a way around a no), "full"."""

        with self._transaction():
            if not self._all("SELECT 1 FROM peers WHERE did = ?", peer):
                return "stranger"  # the pairing was removed a moment ago
            key = question_key(subject, problem)
            if self._all(
                "SELECT 1 FROM questions WHERE direction = 'in' AND peer = ? AND key = ?", peer, key
            ):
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
        does not come back.
        """

        if state not in ("yes", "no", "later"):
            raise ValueError(f"unknown choice {state!r}")
        erase = ", subject = '', problem = ''" if state == "no" else ""
        with self._transaction():
            done = self._conn.execute(
                f"UPDATE questions SET state = ?{erase} WHERE id = ? AND direction = 'in' "
                "AND state IN ('waiting', 'later')",
                (state, question_id),
            )
            return done.rowcount > 0

    def forget_sent(self, question_id: int) -> bool:
        with self._transaction():
            done = self._conn.execute(
                "DELETE FROM questions WHERE id = ? AND direction = 'out'", (question_id,)
            )
            return done.rowcount > 0
