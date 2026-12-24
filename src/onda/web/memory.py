"""What the pages "I tuoi progetti" and "Cosa so di te" read and change (v0.3, M3).

Everything here blocks on SQLite: app.py calls it from a worker thread. The
store has the rules on entries (projects.py); this module checks what arrives
from the browser and turns refusals into codes that the page can translate.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any

from ..interview import QUESTIONS, Interview
from ..projects import Entry, NameTakenError, ProjectStore


class MemoryPageError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@contextmanager
def _refused_as(code: str) -> Iterator[None]:
    """Whatever the store refuses in this block becomes `code`."""

    try:
        yield
    except NameTakenError:
        raise MemoryPageError(400, "project_exists") from None
    except (KeyError, OverflowError):  # overflow: an id larger than SQLite's integers
        raise MemoryPageError(404, "not_there") from None
    except ValueError:
        raise MemoryPageError(400, code) from None


def _text(data: dict[str, Any], key: str, code: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise MemoryPageError(400, code)
    value = unicodedata.normalize("NFC", value.strip())
    # As in the interview: these texts go into a prompt, and Cs (half of a
    # pair of surrogates) cannot even be stored.
    if any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t" for c in value):
        raise MemoryPageError(400, code)
    return value


def _project_id(data: dict[str, Any]) -> int | None:
    value = data.get("project_id")
    if value is not None and type(value) is not int:  # True is an int for isinstance
        raise MemoryPageError(400, "entry_refused")
    return value


class MemoryService:
    def __init__(self, store: ProjectStore, interview: Interview) -> None:
        self.store = store
        self.interview = interview

    def close(self) -> None:
        self.store.close()

    # ---- Reading ---------------------------------------------------------------

    def projects(self) -> dict[str, Any]:
        """The last used first; those done at the end."""

        with self.store.transaction():
            projects = self.store.projects()
            entries = self.store.entries()
        out = []
        for p in projects:
            mine = [e for e in entries if e.project_id == p.id]
            last = max([p.updated_at, *(e.updated_at for e in mine)])
            out.append({**asdict(p), "entries": len(mine), "last_at": last})
        out.sort(key=lambda p: str(p["last_at"]), reverse=True)
        out.sort(key=lambda p: p["status"] == "done")
        return {"projects": out}

    def project(self, project_id: int) -> dict[str, Any]:
        with _refused_as("not_there"), self.store.transaction():
            return {
                "project": asdict(self.store.project(project_id)),
                "entries": self._entries(project_id),
                "projects": self._names(),
            }

    def about(self) -> dict[str, Any]:
        """Interview answers, entries without a project, notes of v0.1/v0.2."""

        answers = self.interview.store.answers()
        with self.store.transaction():
            return {
                "answers": [
                    {
                        **q.to_public(),
                        "value": answers[q.id].value if q.id in answers else None,
                    }
                    for q in QUESTIONS
                ],
                "entries": self._entries(None),
                "projects": self._names(),
                "notes": [
                    {"id": n.id, "content": n.content, "created_at": n.created_at, "source": n.source}
                    for n in self.store.notes()
                ],
            }

    def _names(self) -> list[dict[str, Any]]:
        return [{"id": p.id, "name": p.name} for p in self.store.projects()]

    def _entries(self, project_id: int | None) -> list[dict[str, Any]]:
        """Newest first, each with its links as seen from it."""

        text = {e.id: e.content for e in self.store.entries()}
        links = self.store.links()

        def view(e: Entry) -> dict[str, Any]:
            return {
                "id": e.id,
                "kind": e.kind,
                "content": e.content,
                "url": e.url,
                "outcome": e.outcome,
                "state": e.state,
                "source": e.source,
                "created_at": e.created_at,
                "links": [
                    # "of": this entry is the one the link starts from.
                    {"type": k.type, "of": k.from_id == e.id, "content": text[other]}
                    for k in links
                    if e.id in (k.from_id, k.to_id)
                    for other in [k.to_id if k.from_id == e.id else k.from_id]
                ],
            }

        return [view(e) for e in reversed(self.store.project_entries(project_id))]

    # ---- Changing --------------------------------------------------------------

    def add_project(self, data: dict[str, Any]) -> dict[str, Any]:
        name = _text(data, "name", "project_refused")
        description = _text(data, "description", "project_refused")
        with _refused_as("project_refused"):
            return {"id": self.store.add_project(name, description).id}

    def update_project(self, project_id: int, data: dict[str, Any]) -> dict[str, Any]:
        name = _text(data, "name", "project_refused")
        description = _text(data, "description", "project_refused")
        status = _text(data, "status", "project_refused")
        with _refused_as("project_refused"):
            self.store.update_project(project_id, name=name, description=description, status=status)
        return {"ok": True}

    def delete_project(self, project_id: int) -> dict[str, Any]:
        with _refused_as("not_there"):
            self.store.delete_project(project_id)
        return {"ok": True}

    def add_entry(self, data: dict[str, Any]) -> dict[str, Any]:
        kind = _text(data, "kind", "entry_refused")
        content = _text(data, "content", "entry_text")
        project_id = _project_id(data)
        url = _text(data, "url", "bad_url") if kind == "web" else None
        outcome = _text(data, "outcome", "entry_refused") if kind == "tried" else None
        with _refused_as("not_there"):
            if project_id is not None:
                self.store.project(project_id)
        with _refused_as("bad_url" if kind == "web" and not _is_address(url) else "entry_text"):
            return {
                "id": self.store.add_entry(
                    kind, content, project_id=project_id, url=url, outcome=outcome
                ).id
            }

    def correct_entry(self, entry_id: int, data: dict[str, Any]) -> dict[str, Any]:
        content = _text(data, "content", "entry_text")
        with _refused_as("entry_text"):
            return {"id": self.store.correct_entry(entry_id, content).id}

    def move_entry(self, entry_id: int, data: dict[str, Any]) -> dict[str, Any]:
        project_id = _project_id(data)
        with _refused_as("not_there"):
            self.store.move_entry(entry_id, project_id)
        return {"ok": True}

    def delete_entry(self, entry_id: int) -> dict[str, Any]:
        with _refused_as("not_there"):
            self.store.delete_entry(entry_id)
        return {"ok": True}

    def delete_note(self, note_id: int) -> dict[str, Any]:
        with _refused_as("not_there"):
            self.store.delete_note(note_id)
        return {"ok": True}

    def delete_answer(self, question_id: str) -> dict[str, Any]:
        if question_id not in {q.id for q in QUESTIONS}:
            raise MemoryPageError(404, "not_there")
        self.interview.store.delete_answer(question_id)
        self.store.forget_context()  # it was in the prompt of every conversation
        return {"ok": True}


def _is_address(url: str | None) -> bool:
    return url is not None and url.startswith(("http://", "https://")) and len(url.split()) == 1


__all__ = ["MemoryPageError", "MemoryService"]
