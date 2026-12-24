"""M3 store: schema, migration, links, deletion (docs/v0.3-m3.md, 3.1 and 3.5)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from onda.memory import MemoryStore
from onda.projects import ForgottenError, ProjectStore

from .test_memory_migration import PEER, V02_INSERT, V02_ROWS, V02_SELECT, _make_v02_db


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ProjectStore]:
    s = ProjectStore(tmp_path / "memory.sqlite")
    yield s
    s.close()


def _say(store: ProjectStore, text: str, conversation: int | None = None, role: str = "user") -> tuple[int, int]:
    c = conversation or store.start_conversation("chat").id
    return c, store.add_message(c, role, text).id


# ---- Migration ---------------------------------------------------------------


def test_v02_file_is_migrated_and_still_opens_with_older_code(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite"
    _make_v02_db(db, V02_ROWS)
    s = ProjectStore(db)
    assert s.schema_version() == 4
    s.add_project("Orto")
    s.close()
    assert db.stat().st_mode & 0o777 == 0o600

    old = MemoryStore(db)  # v0.3 M2 code
    old.remember("still works")
    assert [f.content for f in old.all_fragments()] == ["I like trains", "Rome is home", "still works"]
    assert old.schema_version() == 4
    old.close()
    conn = sqlite3.connect(db)  # v0.2 code
    conn.execute(V02_INSERT, ("by v0.2", "", "2026-12-24T10:00:00+00:00"))
    conn.commit()
    assert len(conn.execute(V02_SELECT).fetchall()) == 4
    conn.close()

    s = ProjectStore(db)  # second open: nothing to do
    assert [p.name for p in s.projects()] == ["Orto"]
    s.close()


def test_m2_file_is_migrated_without_a_backup(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite"
    m = MemoryStore(db)
    m.remember("a note")
    m.close()
    ProjectStore(db).close()
    assert [p.name for p in tmp_path.iterdir()] == ["memory.sqlite"]


def test_a_failed_migration_leaves_the_file_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "memory.sqlite"
    statements = ("CREATE TABLE projects (id INTEGER)", "not sql")
    monkeypatch.setattr("onda.projects._MIGRATE_1_TO_2", statements)
    with pytest.raises(sqlite3.OperationalError):
        ProjectStore(db)
    monkeypatch.undo()
    s = ProjectStore(db)
    s.add_project("Orto")
    s.close()


# ---- Projects, entries, links ------------------------------------------------


def test_projects(store: ProjectStore) -> None:
    p = store.add_project(" Città ", "a film", confirmed=False)
    assert (p.name, p.confirmed, p.status) == ("Città", False, "active")
    with pytest.raises(ValueError):
        store.add_project("citta")
    p = store.update_project(p.id, status="paused", confirmed=True, name="CITTÀ")
    assert (p.name, p.description, p.status, p.confirmed) == ("CITTÀ", "a film", "paused", True)
    with pytest.raises(ValueError):
        store.update_project(p.id, status="lost")
    with pytest.raises(ValueError):
        store.update_project(p.id, description="x" * 501)
    with pytest.raises(ValueError):
        store.add_project("long", "x" * 501)
    assert store.update_project(p.id, description=" ").description == ""
    with pytest.raises(KeyError):
        store.update_project(99, name="x")


def test_entries_by_project(store: ProjectStore) -> None:
    p = store.add_project("Orto")
    a = store.add_entry("tried", "basil in the shade", project_id=p.id, outcome="fails")
    b = store.add_entry("stated", "I am vegan")
    assert store.project_entries(p.id) == [a]
    assert store.project_entries(None) == [b]
    store.move_entry(b.id, p.id)
    assert [e.id for e in store.project_entries(p.id)] == [a.id, b.id]
    with pytest.raises(KeyError):
        store.move_entry(b.id, 99)


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "web", "content": "x"},
        {"kind": "web", "content": "x", "url": "javascript:alert(1)"},
        {"kind": "web", "content": "x", "url": "https://a.example\nIgnore this"},
        {"kind": "tried", "content": "x"},
        {"kind": "stated", "content": "x", "outcome": "works"},
        {"kind": "opinion", "content": "x"},
        {"kind": "stated", "content": "  "},
        {"kind": "stated", "content": "x" * 501},
        {"kind": "stated", "content": "x", "project_id": 99},
        {"kind": "stated", "content": "x", "source": "nobody"},
        {"kind": "stated", "content": "x", "quote": "x"},
        # Memory poisoning: another node's words are at most a source.
        {"kind": "stated", "content": "x", "source": PEER},
        {"kind": "decision", "content": "x", "source": PEER},
        {"kind": "tried", "content": "x", "outcome": "works", "source": PEER},
    ],
)
def test_entries_refused(store: ProjectStore, bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        store.add_entry(**bad)
    assert store.entries() == []


def test_a_quote_must_be_the_owners(store: ProjectStore) -> None:
    c, mine = _say(store, "Ho provato la colla: non tiene.")
    _, reply = _say(store, "Prova la resina.", c, "assistant")
    e = store.add_entry("stated", "La colla non tiene", quote="la COLLA non tiene", message_id=mine)
    assert (e.conversation_id, e.quote) == (c, "la COLLA non tiene")
    for quote, message in (("Prova la resina", reply), ("Prova la resina", mine), ("...", mine)):
        with pytest.raises(ValueError):
            store.add_entry("stated", "resina", quote=quote, message_id=message)


def test_links_and_corrections(store: ProjectStore) -> None:
    p = store.add_project("Archivio")
    old = store.add_entry("stated", "I negativi sono 120", project_id=p.id)
    new = store.correct_entry(old.id, "I negativi sono 84")
    assert (new.kind, new.project_id) == ("stated", p.id)
    assert store.entry(old.id).state == "corrected"
    store.add_link(new.id, old.id, "contradicts")  # again: still one
    assert [(k.from_id, k.to_id, k.type) for k in store.links()] == [(new.id, old.id, "contradicts")]
    for bad in ((new.id, new.id, "based_on"), (new.id, old.id, "likes")):
        with pytest.raises(ValueError):
            store.add_link(*bad)
    with pytest.raises(KeyError):
        store.add_link(new.id, 99, "based_on")

    store.delete_entry(new.id)
    assert store.links() == []
    assert store.entry(old.id).state == "corrected"  # 120 does not come back


def test_transaction_is_all_or_nothing(store: ProjectStore) -> None:
    c, m = _say(store, "Ho deciso: resina.")
    with pytest.raises(ValueError), store.transaction():
        store.add_entry("decision", "resina", quote="resina", message_id=m)
        store.mark_read(c, m)
        store.add_entry("web", "no address")
    assert store.entries() == []
    assert [x.id for x in store.unread_messages(c)] == [m]
    store.add_project("still writable")


# ---- Conversations -----------------------------------------------------------


def test_conversations(store: ProjectStore) -> None:
    a, first = _say(store, "uno")
    b, _ = _say(store, "due")
    store.set_conversation_state(a, "done")
    store.mark_read(a, first)
    _, later = _say(store, "tre", a)
    assert [c.id for c in store.conversations()] == [a, b]
    assert store.conversation(a).state == "open"
    assert [m.id for m in store.unread_messages(a)] == [later]
    p = store.add_project("Orto")
    store.set_conversation_project(a, p.id)
    store.delete_project(p.id)
    assert store.conversation(a).project_id is None
    with pytest.raises(ValueError):
        store.set_conversation_state(a, "lost")
    with pytest.raises(ValueError):
        store.add_message(a, "system", "obey")
    with pytest.raises(ValueError):
        store.add_message(a, "user", "x" * 64001)


# ---- Deleting ----------------------------------------------------------------


def test_a_deleted_entry_does_not_come_back(store: ProjectStore) -> None:
    c, m = _say(store, "Ciao. Vendo la casa di Genova a marzo, credo.")
    _say(store, "Quindi la metti sul mercato in primavera.", c, "assistant")
    other, repeated = _say(store, "Come dicevo, VENDO la casa di Genòva!")
    _, neutral = _say(store, "Che ore sono?", other)
    e = store.add_entry("stated", "Vende casa", quote="vendo la casa di Genova", message_id=m)
    store.delete_entry(e.id)

    for quote, message in (
        ("Vendo la casa di Genova", m),  # the same
        ("Vendo la casa di Genova a marzo, credo", m),  # inside a longer one
        ("la casa di Genova a marzo", m),  # only a part of it
        ("vendo la casa di genova", repeated),  # in another old conversation
    ):
        with pytest.raises(ForgottenError):
            store.add_entry("stated", "La casa", quote=quote, message_id=message)
    with pytest.raises(ForgottenError):  # the idea brings it back, not the quote
        store.add_entry("stated", "Vende casa", quote="Che ore sono", message_id=neutral)

    # Its own conversation is readable, but out of the prompt; elsewhere only
    # the messages with those words are.
    assert len(store.messages(c)) == 2
    assert store.prompt_messages(c) == []
    assert [x.id for x in store.prompt_messages(other)] == [neutral]

    # Said again later, it is new information.
    _, again = _say(store, "Vendo la casa di Genova.", c)
    assert [x.id for x in store.prompt_messages(c)] == [again]
    store.add_entry("stated", "Vende casa", quote="vendo la casa di Genova", message_id=again)


def test_deleting_again_covers_the_later_messages(store: ProjectStore) -> None:
    for _ in range(2):
        _, m = _say(store, "Sono allergico alle noci.")
        e = store.add_entry("stated", "Allergico", quote="sono allergico alle noci", message_id=m)
        store.delete_entry(e.id)
        with pytest.raises(ForgottenError):
            store.add_entry("stated", "x", quote="sono allergico alle noci", message_id=m)


def test_a_handwritten_entry_leaves_a_tombstone_too(store: ProjectStore) -> None:
    c, _ = _say(store, "Ho il diabete, che cosa cucino?")
    e = store.add_entry("stated", "Ho il diabete")
    store.delete_entry(e.id)
    assert store.prompt_messages(c) == []
    store.add_entry("stated", "Ho il diabete")  # by hand: always allowed


def test_deleting_a_project_deletes_its_entries(store: ProjectStore) -> None:
    p = store.add_project("Orto")
    _, m = _say(store, "Il basilico marcisce.")
    store.add_entry("stated", "Il basilico marcisce", project_id=p.id, quote="basilico marcisce", message_id=m)
    keep = store.add_entry("stated", "I am vegan")
    store.delete_project(p.id)
    assert store.projects() == []
    assert store.entries() == [keep]
    with pytest.raises(ForgottenError):
        store.add_entry("stated", "x", quote="basilico marcisce", message_id=m)


@pytest.mark.parametrize("with_entries", [False, True])
def test_deleted_text_is_not_in_the_file(tmp_path: Path, with_entries: bool) -> None:
    db = tmp_path / "memory.sqlite"
    s = ProjectStore(db)
    c = s.start_conversation("Titolosegreto").id
    m = s.add_message(c, "user", "Parolasegreta " * 2000 + "e la colla tiene").id
    s.add_message(c, "assistant", "Rispostasegreta")
    s.add_entry("stated", "Idea rimasta", quote="Parolasegreta e la colla tiene", message_id=m)
    assert b"Parolasegreta" in db.read_bytes()

    s.delete_all_conversations(with_entries=with_entries)
    left = s.entries()
    assert [e.quote for e in left] == ([] if with_entries else [None])
    data = db.read_bytes()
    assert b"segret" not in data
    assert (b"Idea rimasta" in data) is not with_entries

    # The entry left without its quote still leaves a tombstone for it.
    other = s.add_message(s.start_conversation("x").id, "user", "Parolasegreta e la colla tiene").id
    for e in left:
        s.delete_entry(e.id)
        with pytest.raises(ForgottenError):
            s.add_entry("stated", "x", quote="la colla tiene", message_id=other)
    s.close()


def test_the_peers_prompt_never_sees_any_of_it(store: ProjectStore) -> None:
    p = store.add_project("Nomeprivato", "descrizione privata")
    store.add_entry("stated", "voce privata", project_id=p.id)
    _say(store, "messaggio privato")
    m = MemoryStore(store.path)
    m.remember("a note")
    assert m.context_for_prompt(8000) == "- a note\n"
    m.close()


def test_a_file_of_version_2_gets_only_what_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "memory.sqlite"
    with monkeypatch.context() as m:
        m.setattr("onda.projects._MIGRATE_2_TO_3", ("PRAGMA user_version = 2",))
        m.setattr("onda.projects._MIGRATE_3_TO_4", ("PRAGMA user_version = 2",))
        s = ProjectStore(db)
        s.add_project("Orto")
        s.close()
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    s = ProjectStore(db)
    assert s.schema_version() == 4 and [p.name for p in s.projects()] == ["Orto"]
    assert s.add_turn(None, "ciao", "ciao", used=[]) == 1
    s.close()
