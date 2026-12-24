"""Projects, entries, links and conversations of the owner (v0.3, M3).

Design record: docs/v0.3-m3.md, sections 3.1 and 3.5. Nothing here reaches the
prompt that answers other nodes: that one reads only `fragments` (memory.py).

Same file as memory.py (`memory.sqlite`), new tables only (`SCHEMA_VERSION`).
Alternative considered: a file of its own. Trade-off: a separate file could be
erased alone, but the owner sees notes and entries as one memory, and one file
is one thing to back up.

This class blocks on the disk: call it from a worker thread, never from the
trio event loop (#40).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .memory import SOURCE_SELF, Fragment, MemoryStore, validate_source

SCHEMA_VERSION = 4
MAX_CONTENT = 500  # one idea, not a document
MAX_DESCRIPTION = 500  # it goes into the prompt
MAX_MESSAGE = 64000  # as MAX_ANSWER_CHARS in web/chat.py, the longest text it lets through

STATUSES = ("active", "paused", "done")
CONVERSATION_STATES = ("open", "waiting", "done", "failed")

# One statement per item: `executescript` would commit half a migration.
#
# Order in time is told by message ids (AUTOINCREMENT: they only grow), never
# by the clock. A mini PC without a battery can start with a wrong date, and a
# deleted fact would then come back.
_MIGRATE_1_TO_2 = (
    """CREATE TABLE projects (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        name         TEXT NOT NULL,
        description  TEXT NOT NULL DEFAULT '',
        status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'done')),
        confirmed    INTEGER NOT NULL DEFAULT 1,  -- 0 = proposed by the extraction
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    )""",
    """CREATE TABLE conversations (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        title         TEXT NOT NULL,
        state         TEXT NOT NULL DEFAULT 'open'
                      CHECK (state IN ('open', 'waiting', 'done', 'failed')),
        project_id    INTEGER REFERENCES projects(id) ON DELETE SET NULL,
        prompt_after  INTEGER NOT NULL DEFAULT 0,  -- messages up to this id stay out of the prompt
        started_at    TEXT NOT NULL,
        last_at       TEXT NOT NULL
    )""",
    """CREATE TABLE messages (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id  INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        role             TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
        content          TEXT NOT NULL,
        extracted        INTEGER NOT NULL DEFAULT 0,  -- 1 = already read by the extraction
        created_at       TEXT NOT NULL
    )""",
    # No ON DELETE for project_id: a project deleted by mistake elsewhere must
    # fail, not turn its entries into facts about the owner (project NULL).
    # No CHECK on `visibility`: v0.4 will add values, and SQLite cannot change
    # a CHECK without copying the table. This class only writes 'private'.
    """CREATE TABLE entries (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id       INTEGER REFERENCES projects(id),
        kind             TEXT NOT NULL CHECK (kind IN ('web', 'tried', 'stated', 'decision')),
        content          TEXT NOT NULL,
        url              TEXT,
        outcome          TEXT CHECK (outcome IN ('works', 'fails', 'partial')),
        quote            TEXT,
        quote_hash       TEXT,
        quote_words      INTEGER,
        source           TEXT NOT NULL DEFAULT 'self',
        state            TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'corrected')),
        topic            TEXT,
        visibility       TEXT NOT NULL DEFAULT 'private',
        conversation_id  INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        CHECK (kind <> 'web' OR url IS NOT NULL),
        CHECK ((kind = 'tried') = (outcome IS NOT NULL)),
        CHECK (source NOT LIKE 'peer:%' OR kind = 'web')
    )""",
    """CREATE TABLE links (
        from_id     INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
        to_id       INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
        type        TEXT NOT NULL CHECK (type IN ('based_on', 'contradicts', 'leads_to')),
        created_at  TEXT NOT NULL,
        PRIMARY KEY (from_id, to_id, type),
        CHECK (from_id <> to_id)
    )""",
    # Deleted words, as a hash: no text. They count for the messages up to
    # `upto_message`; said again later, the same thing is new information.
    """CREATE TABLE tombstones (
        quote_hash    TEXT NOT NULL,
        quote_words   INTEGER NOT NULL,
        upto_message  INTEGER NOT NULL,
        created_at    TEXT NOT NULL,
        PRIMARY KEY (quote_hash, quote_words)
    )""",
    "CREATE INDEX idx_entries_project ON entries(project_id)",
    "CREATE INDEX idx_entries_conversation ON entries(conversation_id)",
    "CREATE INDEX idx_links_to ON links(to_id)",
    "CREATE INDEX idx_messages_conversation ON messages(conversation_id)",
)


# Which entries the assistant had in front of it in which conversation. It may
# have repeated them in its own words, which no tombstone can recognise: when
# one is deleted, those conversations start again without their past.
_MIGRATE_2_TO_3 = (
    """CREATE TABLE uses (
        entry_id         INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
        conversation_id  INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        PRIMARY KEY (entry_id, conversation_id)
    )""",
    "CREATE INDEX idx_uses_conversation ON uses(conversation_id)",
)


# Which parts of a message arrived with a paste: [[start, end], ...], written by
# the page. Somebody else's words never become a fact of the owner (3.7).
_MIGRATE_3_TO_4 = ("ALTER TABLE messages ADD COLUMN pasted TEXT",)


class ForgottenError(ValueError):
    """The owner deleted this: it must not be stored again."""


class NameTakenError(ValueError):
    """Two projects with the same name could not be told apart."""


@dataclass(frozen=True)
class Project:
    id: int
    name: str
    description: str
    status: str
    confirmed: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Entry:
    id: int
    project_id: int | None  # None: about the owner
    kind: str
    content: str
    url: str | None
    outcome: str | None
    quote: str | None
    source: str
    state: str
    conversation_id: int | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Link:
    """Read aloud: "from" is based on / contradicts / leads to "to"."""

    from_id: int
    to_id: int
    type: str


@dataclass(frozen=True)
class Conversation:
    id: int
    title: str
    state: str
    project_id: int | None
    started_at: str
    last_at: str
    prompt_after: int  # messages up to this one stay out of the prompt


@dataclass(frozen=True)
class Message:
    id: int
    conversation_id: int
    role: str
    content: str
    created_at: str


_PROJECT = "id, name, description, status, confirmed, created_at, updated_at"
_ENTRY = (
    "id, project_id, kind, content, url, outcome, quote, source, state, "
    "conversation_id, created_at, updated_at"
)
_CONVERSATION = "id, title, state, project_id, started_at, last_at, prompt_after"
_MESSAGE = "id, conversation_id, role, content, created_at"


def _project(row: sqlite3.Row) -> Project:
    return Project(**{**dict(row), "confirmed": bool(row["confirmed"])})


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def split_words(text: str) -> list[str]:
    """Words without case, accents and punctuation: what two texts are compared by."""

    plain = unicodedata.normalize("NFKD", text.casefold())
    return re.findall(r"\w+", "".join(c for c in plain if not unicodedata.combining(c)))


def _hash(words: list[str]) -> str:
    return hashlib.sha256(" ".join(words).encode()).hexdigest()


def _text(value: str, what: str, limit: int | None = None) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"empty {what}")
    if limit is not None and len(value) > limit:
        raise ValueError(f"{what} longer than {limit} characters")
    return value


def _description(value: str) -> str:
    """May be empty, unlike the other texts."""

    return _text(value, "description", MAX_DESCRIPTION) if value.strip() else ""


class ProjectStore:
    """Thread-safe wrapper over the M3 tables of `memory.sqlite`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        # Whole conversations from here on: only the owner's account reads them.
        path.chmod(0o600)
        MemoryStore(path).close()  # brings any older file to version 1
        self._lock = threading.RLock()
        self._depth = 0
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        # Both are per connection and off by default. secure_delete overwrites
        # deleted text with zeros in the file.
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA secure_delete = ON")
        with self.transaction():
            # Read inside the write lock: another process may be migrating too.
            for version, statements in ((2, _MIGRATE_1_TO_2), (3, _MIGRATE_2_TO_3), (4, _MIGRATE_3_TO_4)):
                if self.schema_version() < version:
                    for statement in statements:
                        self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA user_version = {version}")

    def schema_version(self) -> int:
        return int(self._one("PRAGMA user_version")[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- Plumbing ------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """All or nothing. Can be nested: the outermost one decides.

        The extraction writes entries and links and marks the messages as read
        in one of these, so a stop half way leaves nothing half done.
        """

        with self._lock:
            if self._depth == 0:
                self._conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._conn.execute("ROLLBACK")
                raise
            self._depth -= 1
            if self._depth == 0:
                try:
                    self._conn.execute("COMMIT")
                except BaseException:  # e.g. disk full
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise

    def _all(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _one(self, sql: str, *params: Any) -> sqlite3.Row:
        """One row, or KeyError: the caller named something that is not there."""

        rows = self._all(sql, *params)
        if not rows:
            raise KeyError(params[0] if params else sql)
        return rows[0]

    def _run(self, sql: str, *params: Any) -> int:
        """Execute a write; returns the new row's id. Only inside a transaction."""

        return self._conn.execute(sql, params).lastrowid or 0

    # ---- Projects ------------------------------------------------------------

    def projects(self) -> list[Project]:
        return [_project(r) for r in self._all(f"SELECT {_PROJECT} FROM projects ORDER BY id")]

    def project(self, project_id: int) -> Project:
        return _project(self._one(f"SELECT {_PROJECT} FROM projects WHERE id = ?", project_id))

    def _free_name(self, name: str, project_id: int | None = None) -> str:
        name = _text(name, "project name", 100)
        if any(split_words(p.name) == split_words(name) and p.id != project_id for p in self.projects()):
            raise NameTakenError("a project with this name exists already")
        return name

    def add_project(self, name: str, description: str = "", *, confirmed: bool = True) -> Project:
        with self.transaction():
            now = _now()
            new = self._run(
                "INSERT INTO projects(name, description, confirmed, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                self._free_name(name), _description(description), confirmed, now, now,
            )
            return self.project(new)

    def update_project(
        self,
        project_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
        status: str | None = None,
        confirmed: bool | None = None,
    ) -> Project:
        """Change only what is given."""

        if status is not None and status not in STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        with self.transaction():
            old = self.project(project_id)
            self._run(
                "UPDATE projects SET name = ?, description = ?, status = ?, confirmed = ?, "
                "updated_at = ? WHERE id = ?",
                old.name if name is None else self._free_name(name, project_id),
                old.description if description is None else _description(description),
                old.status if status is None else status,
                old.confirmed if confirmed is None else confirmed,
                _now(), project_id,
            )
            return self.project(project_id)

    def delete_project(self, project_id: int) -> None:
        """The project and all its entries, each with its tombstones."""

        with self.transaction():
            self.project(project_id)
            for row in self._all("SELECT id FROM entries WHERE project_id = ?", project_id):
                self.delete_entry(row["id"])
            self._run(
                "UPDATE conversations SET prompt_after = ? WHERE project_id = ?",
                self._last_message(), project_id,
            )
            self._run("DELETE FROM projects WHERE id = ?", project_id)

    # ---- Entries -------------------------------------------------------------

    def entries(self) -> list[Entry]:
        """Every entry, corrected ones too, oldest first."""

        return [Entry(**dict(r)) for r in self._all(f"SELECT {_ENTRY} FROM entries ORDER BY id")]

    def project_entries(self, project_id: int | None) -> list[Entry]:
        """The entries of one project; None: those about the owner."""

        # IS, not =: it also matches NULL.
        rows = self._all(f"SELECT {_ENTRY} FROM entries WHERE project_id IS ? ORDER BY id", project_id)
        return [Entry(**dict(r)) for r in rows]

    def entry(self, entry_id: int) -> Entry:
        return Entry(**dict(self._one(f"SELECT {_ENTRY} FROM entries WHERE id = ?", entry_id)))

    def add_entry(
        self,
        kind: str,
        content: str,
        *,
        project_id: int | None = None,
        url: str | None = None,
        outcome: str | None = None,
        source: str = SOURCE_SELF,
        quote: str | None = None,
        message_id: int | None = None,
    ) -> Entry:
        """Store one entry.

        With `quote` and `message_id` it comes from a conversation: the quote
        must be in that message, the message must be the owner's, and
        ForgottenError is raised if the owner has deleted those words since.
        Without them it was written by hand, and is always new information.
        """

        content = _text(content, "entry", MAX_CONTENT)
        validate_source(source)
        if url is not None and not re.match(r"https?://\S+$", url):
            raise ValueError("the address must start with http:// or https://")
        if (quote is None) != (message_id is None):
            raise ValueError("a quote needs its message, and the other way round")
        with self.transaction():
            conversation_id = None
            words: list[str] = []
            if quote is not None and message_id is not None:
                message = self._one(f"SELECT {_MESSAGE} FROM messages WHERE id = ?", message_id)
                words = split_words(quote)
                places = _places(split_words(message["content"]), words)
                if message["role"] != "user" or not places:
                    raise ValueError("the quote is not in that message of the owner")
                gone = self._forgotten_words(message["content"], message_id)
                if any(p in gone for p in places) or self._forgotten_words(content, message_id):
                    raise ForgottenError("deleted by the owner")
                conversation_id = message["conversation_id"]
            now = _now()
            try:
                new = self._run(
                    "INSERT INTO entries(project_id, kind, content, url, outcome, source, quote, "
                    "quote_hash, quote_words, conversation_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    project_id, kind, content, url, outcome, source, quote,
                    _hash(words) if words else None, len(words) or None, conversation_id, now, now,
                )
            except sqlite3.IntegrityError as exc:
                # The database has the rules on kind, address, outcome and project.
                raise ValueError(f"entry refused: {exc}") from exc
            return self.entry(new)

    def move_entry(self, entry_id: int, project_id: int | None) -> Entry:
        """To another project, or (None) among the facts about the owner."""

        with self.transaction():
            self.entry(entry_id)
            if project_id is not None:
                self.project(project_id)
            self._run(
                "UPDATE entries SET project_id = ?, updated_at = ? WHERE id = ?",
                project_id, _now(), entry_id,
            )
            return self.entry(entry_id)

    def correct_entry(self, entry_id: int, content: str) -> Entry:
        """An edit by the owner: a new `stated` entry that contradicts the old one."""

        with self.transaction():
            new = self.add_entry("stated", content, project_id=self.entry(entry_id).project_id)
            self.add_link(new.id, entry_id, "contradicts")
            return new

    def delete_entry(self, entry_id: int) -> None:
        """Delete text, quote and links, and leave a tombstone (no text).

        What the entry had corrected stays corrected: deleting the right value
        must not bring back the wrong one.
        """

        with self.transaction():
            row = self._one(
                "SELECT content, quote_hash, quote_words, conversation_id FROM entries WHERE id = ?",
                entry_id,
            )
            # The entry's own text too: it may be handwritten, or an idea in
            # other words than the quote, which the assistant then repeated.
            self._bury_text(row["content"])
            if row["quote_hash"] is not None:
                self._bury(row["quote_hash"], row["quote_words"])
            last = self._last_message()
            # Its conversation may tell the same fact in other words, and so may
            # those where the assistant was given it.
            self._run(
                "UPDATE conversations SET prompt_after = ? WHERE id = ? OR id IN "
                "(SELECT conversation_id FROM uses WHERE entry_id = ?)",
                last, row["conversation_id"], entry_id,
            )
            self._run("DELETE FROM entries WHERE id = ?", entry_id)

    # ---- Links ---------------------------------------------------------------

    def links(self) -> list[Link]:
        return [Link(**dict(r)) for r in self._all("SELECT from_id, to_id, type FROM links ORDER BY rowid")]

    def add_link(self, from_id: int, to_id: int, type_: str) -> None:
        """Twice the same link is one link. "contradicts" marks `to_id` as corrected."""

        with self.transaction():
            self.entry(from_id)
            self.entry(to_id)
            try:
                self._run(
                    "INSERT INTO links(from_id, to_id, type, created_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT DO NOTHING",
                    from_id, to_id, type_, _now(),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"link refused: {exc}") from exc
            if type_ == "contradicts":
                self._run(
                    "UPDATE entries SET state = 'corrected', updated_at = ? WHERE id = ?", _now(), to_id
                )

    # ---- Conversations -------------------------------------------------------

    def conversations(self) -> list[Conversation]:
        """Latest first."""

        # By the last message, not by the clock (see the schema).
        rows = self._all(
            f"SELECT {_CONVERSATION} FROM conversations c ORDER BY "
            "(SELECT MAX(m.id) FROM messages m WHERE m.conversation_id = c.id) DESC, id DESC"
        )
        return [Conversation(**dict(r)) for r in rows]

    def conversation(self, conversation_id: int) -> Conversation:
        row = self._one(f"SELECT {_CONVERSATION} FROM conversations WHERE id = ?", conversation_id)
        return Conversation(**dict(row))

    def start_conversation(self, title: str) -> Conversation:
        with self.transaction():
            now = _now()
            new = self._run(
                "INSERT INTO conversations(title, started_at, last_at) VALUES (?, ?, ?)",
                _text(title, "title", 200), now, now,
            )
            return self.conversation(new)

    def set_conversation_state(self, conversation_id: int, state: str) -> None:
        if state not in CONVERSATION_STATES:
            raise ValueError(f"invalid state: {state!r}")
        with self.transaction():
            self.conversation(conversation_id)
            self._run("UPDATE conversations SET state = ? WHERE id = ?", state, conversation_id)

    def set_conversation_project(self, conversation_id: int, project_id: int | None) -> None:
        with self.transaction():
            self.conversation(conversation_id)
            if project_id is not None:
                self.project(project_id)
            self._run(
                "UPDATE conversations SET project_id = ? WHERE id = ?", project_id, conversation_id
            )

    def add_message(self, conversation_id: int, role: str, content: str) -> Message:
        """A conversation taken up again is open again."""

        if role not in ("user", "assistant"):
            raise ValueError(f"invalid role: {role!r}")
        with self.transaction():
            self.conversation(conversation_id)
            now = _now()
            new = self._run(
                "INSERT INTO messages(conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                conversation_id, role, _text(content, "message", MAX_MESSAGE), now,
            )
            self._run(
                "UPDATE conversations SET last_at = ?, state = 'open' WHERE id = ?", now, conversation_id
            )
            return Message(**dict(self._one(f"SELECT {_MESSAGE} FROM messages WHERE id = ?", new)))

    def add_turn(
        self,
        conversation_id: int | None,
        question: str,
        answer: str,
        *,
        project_id: int | None = None,
        used: Collection[int] = (),
        pasted: Sequence[tuple[int, int]] = (),
    ) -> int:
        """A question with its answer; returns the conversation (new if None).

        `used`: the entries the assistant had in front of it. If one was
        deleted while it was answering, this answer is out of the next prompts.
        `pasted`: the parts of the question (start, end) that were not typed.
        """

        with self.transaction():
            if conversation_id is None:
                title = " ".join(question.split())
                title = title if len(title) <= 60 else title[:59] + "…"
                conversation_id = self.start_conversation(title).id
            asked = self.add_message(conversation_id, "user", question).id
            if pasted:
                self._run("UPDATE messages SET pasted = ? WHERE id = ?", json.dumps(pasted), asked)
            last = self.add_message(conversation_id, "assistant", answer).id
            here = {r["id"] for r in self._all("SELECT id FROM entries")}
            for entry_id in here.intersection(used):
                self._run(
                    "INSERT INTO uses(entry_id, conversation_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                    entry_id, conversation_id,
                )
            if not here.issuperset(used):
                self._run(
                    "UPDATE conversations SET prompt_after = ? WHERE id = ?", last, conversation_id
                )
            if any(p.id == project_id for p in self.projects()):
                self.set_conversation_project(conversation_id, project_id)
            return conversation_id

    def message(self, message_id: int) -> Message:
        return Message(**dict(self._one(f"SELECT {_MESSAGE} FROM messages WHERE id = ?", message_id)))

    def pasted(self, message_id: int) -> list[tuple[int, int]]:
        """The parts of a message that were not typed by the owner."""

        row = self._one("SELECT pasted FROM messages WHERE id = ?", message_id)
        return [(a, b) for a, b in json.loads(row["pasted"] or "[]")]

    def forget_context(self) -> None:
        """Every conversation goes on without its past: something that is in
        every prompt (an interview answer, an older note) was deleted."""

        with self.transaction():
            self._run("UPDATE conversations SET prompt_after = ?", self._last_message())

    def messages(self, conversation_id: int) -> list[Message]:
        """All of them, for the owner to read."""

        rows = self._all(
            f"SELECT {_MESSAGE} FROM messages WHERE conversation_id = ? ORDER BY id", conversation_id
        )
        return [Message(**dict(r)) for r in rows]

    def prompt_messages(self, conversation_id: int) -> list[Message]:
        """Those that may enter the prompt: nothing the owner has deleted."""

        with self._lock:
            after = self._one("SELECT prompt_after FROM conversations WHERE id = ?", conversation_id)[0]
            return [
                m
                for m in self.messages(conversation_id)
                if m.id > after and not self._forgotten_words(m.content, m.id)
            ]

    def unread_messages(self, conversation_id: int) -> list[Message]:
        """Those the extraction has not read yet."""

        rows = self._all(
            f"SELECT {_MESSAGE} FROM messages WHERE conversation_id = ? AND extracted = 0 ORDER BY id",
            conversation_id,
        )
        return [Message(**dict(r)) for r in rows]

    def mark_read(self, conversation_id: int, upto_message: int) -> None:
        """`upto_message`: what arrived while the extraction ran stays unread."""

        with self.transaction():
            self._run(
                "UPDATE messages SET extracted = 1 WHERE conversation_id = ? AND id <= ?",
                conversation_id, upto_message,
            )

    def delete_conversation(self, conversation_id: int, *, with_entries: bool = False) -> None:
        """Title, messages, and the quotes copied from them into the entries.

        The entries stay unless `with_entries`; the hash of each quote stays
        with them, so they can still leave a tombstone.
        """

        with self.transaction():
            self.conversation(conversation_id)
            if with_entries:
                for row in self._all("SELECT id FROM entries WHERE conversation_id = ?", conversation_id):
                    self.delete_entry(row["id"])
            self._run("UPDATE entries SET quote = NULL WHERE conversation_id = ?", conversation_id)
            self._run("DELETE FROM conversations WHERE id = ?", conversation_id)

    def delete_all_conversations(self, *, with_entries: bool = False) -> None:
        with self.transaction():
            for c in self.conversations():
                self.delete_conversation(c.id, with_entries=with_entries)

    # ---- Notes of v0.1/v0.2 (`onda remember`) ----------------------------------

    def notes(self) -> list[Fragment]:
        rows = self._all("SELECT id, content, tags, created_at, source FROM fragments ORDER BY id")
        return [Fragment(**dict(r)) for r in rows]

    def delete_note(self, note_id: int) -> None:
        """As an entry: overwritten in the file (MemoryStore.forget is not) and buried."""

        with self.transaction():
            row = self._one("SELECT content FROM fragments WHERE id = ?", note_id)
            self._bury_text(row["content"])
            self.forget_context()
            self._run("DELETE FROM fragments WHERE id = ?", note_id)

    # ---- Tombstones ----------------------------------------------------------

    def _bury_text(self, text: str) -> None:
        words = split_words(text)
        if words:
            self._bury(_hash(words), len(words))

    def _bury(self, quote_hash: str, count: int) -> None:
        self._run(
            "INSERT INTO tombstones(quote_hash, quote_words, upto_message, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(quote_hash, quote_words) "
            "DO UPDATE SET upto_message = excluded.upto_message",
            quote_hash, count, self._last_message(), _now(),
        )

    def _last_message(self) -> int:
        """The highest id ever given, also if that message is gone."""

        rows = self._all("SELECT seq FROM sqlite_sequence WHERE name = 'messages'")
        return int(rows[0]["seq"]) if rows else 0

    def _forgotten_words(self, text: str, message_id: int) -> set[int]:
        """Positions of the words of `text` that the owner deleted after that message."""

        graves: dict[int, set[str]] = {}
        for r in self._all(
            "SELECT quote_hash, quote_words FROM tombstones WHERE upto_message >= ?", message_id
        ):
            graves.setdefault(r["quote_words"], set()).add(r["quote_hash"])
        words = split_words(text)
        return {
            position
            for count, hashes in graves.items()
            for start in range(len(words) - count + 1)
            if _hash(words[start : start + count]) in hashes
            for position in range(start, start + count)
        }


def _places(words: list[str], part: list[str]) -> set[int]:
    """Positions in `words` covered by every occurrence of `part`."""

    size = len(part)
    if not size:
        return set()
    return {
        position
        for start in range(len(words) - size + 1)
        if words[start : start + size] == part
        for position in range(start, start + size)
    }
