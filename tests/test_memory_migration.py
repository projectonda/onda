"""v0.3 memory provenance: `source` column, migration from the v0.2 schema."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from onda.memory import SCHEMA_VERSION, MemoryStore, validate_source

# The schema exactly as v0.1/v0.2 created it (user_version 0).
V02_SCHEMA = """
CREATE TABLE IF NOT EXISTS fragments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    content      TEXT NOT NULL,
    tags         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fragments_created_at ON fragments(created_at);
"""
# The exact queries v0.2 runs (memory.py at 416aca1).
V02_INSERT = "INSERT INTO fragments(content, tags, created_at) VALUES (?, ?, ?)"
V02_SELECT = "SELECT id, content, tags, created_at FROM fragments ORDER BY id ASC"

PEER = "peer:did:key:z6MkuNzrJciCVKv6BAnhHZTLsbWVhd8feDmvstcf1TBjYTQx"


def _make_v02_db(path: Path, rows: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(V02_SCHEMA)
    conn.executemany(V02_INSERT, rows)
    conn.commit()
    conn.close()


def _user_version(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


V02_ROWS = [
    ("I like trains", "hobby", "2026-05-01T10:00:00+00:00"),
    ("Rome is home", "", "2026-05-02T10:00:00+00:00"),
]


def test_v02_database_is_migrated_with_backup(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite"
    _make_v02_db(db, V02_ROWS)

    store = MemoryStore(db)
    assert store.schema_version() == SCHEMA_VERSION == 1
    frags = store.all_fragments()
    assert [(f.content, f.tags, f.created_at, f.source) for f in frags] == [
        (*row, "self") for row in V02_ROWS
    ]
    store.close()

    backup = tmp_path / "memory.sqlite.bak-v0"
    assert backup.exists()
    assert _user_version(backup) == 0
    conn = sqlite3.connect(str(backup))
    assert conn.execute(V02_SELECT).fetchall() == [(i + 1, *r) for i, r in enumerate(V02_ROWS)]
    assert "source" not in {r[1] for r in conn.execute("PRAGMA table_info(fragments)")}
    conn.close()


def test_migration_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite"
    _make_v02_db(db, V02_ROWS)
    MemoryStore(db).close()
    backup = tmp_path / "memory.sqlite.bak-v0"
    mtime = backup.stat().st_mtime_ns

    store = MemoryStore(db)  # second open: nothing to do
    assert store.schema_version() == 1
    assert len(store.all_fragments()) == 2
    store.close()
    assert backup.stat().st_mtime_ns == mtime
    assert sorted(p.name for p in tmp_path.iterdir()) == ["memory.sqlite", "memory.sqlite.bak-v0"]


def test_new_database_has_no_backup(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.sqlite")
    assert store.schema_version() == 1
    store.close()
    assert not (tmp_path / "memory.sqlite.bak-v0").exists()


def test_v02_insert_on_migrated_db_gets_source_self(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite"
    _make_v02_db(db, V02_ROWS)
    MemoryStore(db).close()

    # A v0.2 node (or tool) writing with its own queries after the upgrade.
    conn = sqlite3.connect(str(db))
    conn.execute(V02_INSERT, ("written by v0.2", "", "2026-12-02T10:00:00+00:00"))
    conn.commit()
    assert conn.execute(V02_SELECT).fetchall()[-1][1] == "written by v0.2"
    conn.close()

    store = MemoryStore(db)
    last = store.all_fragments()[-1]
    store.close()
    assert (last.content, last.source) == ("written by v0.2", "self")


def test_remember_with_source_and_filter(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.sqlite")
    store.remember("mine")
    store.remember("from a peer", source=PEER)
    store.remember("from a remote model", source="remote_llm:api.example.com")
    assert [f.content for f in store.all_fragments(source="self")] == ["mine"]
    assert [f.content for f in store.all_fragments(source=PEER)] == ["from a peer"]
    assert [f.source for f in store.all_fragments()] == ["self", PEER, "remote_llm:api.example.com"]
    store.close()


@pytest.mark.parametrize(
    "bad",
    ["", "Self", "peer:", "peer:alice", "peer:did:web:example.com", "remote_llm:", "remote:x", "self "],
)
def test_invalid_sources_rejected(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        validate_source(bad)
    store = MemoryStore(tmp_path / "memory.sqlite")
    with pytest.raises(ValueError):
        store.remember("x", source=bad)
    store.close()


def test_sql_check_constraint_guards_raw_writes(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite"
    MemoryStore(db).close()
    conn = sqlite3.connect(str(db))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO fragments(content, tags, created_at, source) VALUES ('x', '', 't', 'bogus')"
        )
    conn.close()


def test_context_for_prompt_unchanged(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.sqlite")
    store.remember("alpha")
    store.remember("beta", source=PEER)
    assert store.context_for_prompt(1000) == "- alpha\n- beta\n"
    store.close()
