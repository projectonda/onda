"""Owner profile store (v0.3): first-boot interview answers and the
per-host confirmations for non-loopback LLM endpoints.

One SQLite file per node, `<node_dir>/profile.sqlite`, separate from
`memory.sqlite`:

  * the profile describes the owner and is never part of the context used to
    answer other nodes (memory is, by v0.1 design), so it is kept apart;
  * it can be erased or backed up on its own;
  * memory migrations and profile migrations stay independent.

The file is created only when something is written (opening the store on a
v0.2 node that never ran the interview creates nothing), with mode 0600.
Schema version in `PRAGMA user_version`, same pattern as memory.py.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .llm_guard import normalize_host

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS answers (
    question_id       TEXT PRIMARY KEY,
    value_json        TEXT NOT NULL,
    question_version  INTEGER NOT NULL,
    answered_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS remote_llm_confirmations (
    host          TEXT PRIMARY KEY,
    tier          TEXT NOT NULL CHECK (tier IN ('lan', 'public')),
    warning_text  TEXT NOT NULL,
    confirmed_at  TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class StoredAnswer:
    question_id: str
    value: Any  # JSON value; None = optional question skipped
    question_version: int
    answered_at: str


class ProfileStore:
    """Thread-safe wrapper over `profile.sqlite` (lazy: no file until a write)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # ---- Connection --------------------------------------------------------

    def _open(self, *, create: bool) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        if not self.path.exists():
            if not create:
                return None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Create the file 0600 before SQLite opens it: personal data.
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
            os.close(fd)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn = conn
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        with self._lock:
            yield self._open(create=False)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._open(create=True)
            assert conn is not None  # create=True always returns a connection
            yield conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ---- Meta ----------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._read() as conn:
            if conn is None:
                return None
            row = conn.execute("SELECT value FROM profile_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO profile_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ---- Answers -------------------------------------------------------------

    def answers(self) -> dict[str, StoredAnswer]:
        with self._read() as conn:
            if conn is None:
                return {}
            rows = conn.execute(
                "SELECT question_id, value_json, question_version, answered_at FROM answers"
            ).fetchall()
        return {
            r["question_id"]: StoredAnswer(
                question_id=r["question_id"],
                value=json.loads(r["value_json"]),
                question_version=int(r["question_version"]),
                answered_at=r["answered_at"],
            )
            for r in rows
        }

    def set_answer(self, question_id: str, value: Any, question_version: int) -> StoredAnswer:
        answered_at = _now()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO answers(question_id, value_json, question_version, answered_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(question_id) DO UPDATE SET "
                "value_json = excluded.value_json, "
                "question_version = excluded.question_version, "
                "answered_at = excluded.answered_at",
                (question_id, json.dumps(value, ensure_ascii=False), question_version, answered_at),
            )
        return StoredAnswer(question_id, value, question_version, answered_at)

    def delete_answer(self, question_id: str) -> None:
        """v0.3 M3: from the page "Cosa so di te". The text is overwritten in the file."""

        with self._write() as conn:
            conn.execute("PRAGMA secure_delete = ON")  # off by default, per connection
            conn.execute("DELETE FROM answers WHERE question_id = ?", (question_id,))

    # ---- Remote LLM confirmations ------------------------------------------

    def confirm_remote_llm(self, host: str, tier: str, warning_text: str) -> None:
        """Record that the owner saw `warning_text` and accepted `host` for `tier`."""

        if tier not in ("lan", "public"):
            raise ValueError(f"tier must be 'lan' or 'public', got {tier!r}")
        if not warning_text.strip():
            raise ValueError("warning_text is required: it records what the owner accepted")
        with self._write() as conn:
            conn.execute(
                "INSERT INTO remote_llm_confirmations(host, tier, warning_text, confirmed_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(host) DO UPDATE SET tier = excluded.tier, "
                "warning_text = excluded.warning_text, confirmed_at = excluded.confirmed_at",
                (normalize_host(host), tier, warning_text, _now()),
            )

    def revoke_remote_llm(self, host: str) -> bool:
        with self._write() as conn:
            cur = conn.execute(
                "DELETE FROM remote_llm_confirmations WHERE host = ?", (normalize_host(host),)
            )
            return cur.rowcount > 0

    def confirmed_llm_hosts(self) -> dict[str, str]:
        """{host: tier} — the provider the LLM guard consults on every request."""

        with self._read() as conn:
            if conn is None:
                return {}
            rows = conn.execute("SELECT host, tier FROM remote_llm_confirmations").fetchall()
        return {str(r["host"]): str(r["tier"]) for r in rows}


__all__ = ["SCHEMA_VERSION", "ProfileStore", "StoredAnswer"]
