"""The chat with memory (v0.3, M3): conversations on disk, profile and entries
in the prompt. Design record: docs/v0.3-m3.md, sections 3.2 and 3.4.

What it adds to chat.py, which stays as it is when `ONDA_WEB_MEMORY_ENABLED`
is off:

- conversations are kept in `memory.sqlite`, with a history. One is current,
  the same on the phone and on the computer; after 15 minutes without
  messages the next message starts a new one (decision 4a);
- the system prompt ends with what the owner told about themselves;
- each question carries the entries of its project that the conversation has
  not had yet.

**Why the notes stay with their question.** An engine keeps what it has read
and reads again only from the first difference. Leonardo's Mac reads 7 tokens
a second: notes sent again with every question would cost a minute each time.
So a question keeps its notes in the next prompts too (in RAM, for the current
conversation), the next one brings only what is new, and old messages leave
the prompt many at a time instead of one by one.

The disk is always read and written in a worker thread (#40), one operation at
a time: the phone and the computer may ask at the same moment.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, TypeVar

import trio

from ..config import OndaSettings
from ..foreign import address, has_foreign_words, own_words
from ..interview import QUESTIONS, Interview
from ..llm import ChatMessage
from ..log import get_logger
from ..projects import Entry, ForgottenError, Message, ProjectStore
from ..recall import Choice, Notes, about_owner, choose_projects, with_notes, write_notes
from .chat import (
    MAX_KEPT_MESSAGES,
    MAX_PROMPT_CHARS,
    MAX_PROMPT_MESSAGES,
    SYSTEM_PROMPTS,
    ChatError,
    ChatService,
    Context,
)

log = get_logger(__name__)

T = TypeVar("T")

IDLE_S = 15 * 60
MAX_HISTORY = 500
AUTO = "auto"
# Italian needs about one token for 3 characters with these models.
CHARS_PER_TOKEN = 3


@dataclass
class _Details:
    conversation_id: int | None
    notes: Notes
    used: set[int]
    project_id: int | None


class MemoryChatService(ChatService):
    def __init__(self, *, store: ProjectStore, interview: Interview, **kw: Any) -> None:
        super().__init__(**kw)
        self.store = store
        self.interview = interview
        self._current: int | None = None
        self._touched = self.clock()
        self._restored = False
        self._pinned: int | str | None = AUTO  # a project, None = no project, or AUTO
        self._lock = trio.Lock()
        self._forget_ram()

    async def _work(self, fn: Callable[..., T], *args: Any, idle: bool = False) -> T:
        """`fn` in a worker thread, alone. `idle`: refused while an answer is being made.

        The check is inside the lock: an answer reserves the chat first and
        takes the lock after, so none can begin between the check and `fn`.
        """

        async with self._lock:
            if idle and self._busy:
                raise ChatError("chat_busy", 409)
            return await trio.to_thread.run_sync(partial(fn, *args))

    def _forget_ram(self) -> None:
        self._sent: dict[int, Notes] = {}  # by message id, current conversation only
        self._from = 0  # first message still in the prompt

    # ---- The current conversation ------------------------------------------------

    def _switch(self, conversation_id: int | None) -> None:
        """Blocking. The one left waits for the extraction, if it has something new."""

        if self._current is not None and self._current != conversation_id:
            try:
                if self.store.unread_messages(self._current):
                    self.store.set_conversation_state(self._current, "waiting")
            except KeyError:
                pass  # deleted
        if conversation_id != self._current:
            self._forget_ram()
            self._pinned = AUTO
        self._current = conversation_id
        self._touched = self.clock()

    def _refresh(self, *, answering: bool = False) -> None:
        """Blocking. After a restart go on, if it is recent; after a pause, start anew.

        `answering`: called for the answer that holds the reservation; anybody
        else must not change the conversation under it.
        """

        if not self._restored:
            self._restored = True
            for c in self.store.conversations()[:1]:
                age = (datetime.now(UTC) - datetime.fromisoformat(c.last_at)).total_seconds()
                if c.state == "open" and 0 <= age < IDLE_S:
                    self._current = c.id
        free = answering or not self._busy
        if self._current is not None and free and self.clock() - self._touched > IDLE_S:
            self._switch(None)

    # ---- For the page --------------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        self._refresh()
        messages: list[Message] = []
        after = 0
        if self._current is not None:
            try:
                after = self.store.conversation(self._current).prompt_after
                messages = self.store.messages(self._current)[-MAX_KEPT_MESSAGES:]
            except KeyError:
                self._switch(None)
        kept = {
            e.quote
            for e in (self.store.entries() if messages else [])
            if e.conversation_id == self._current and e.state == "active"
        }
        return {
            "messages": [
                {"id": m.id, "role": m.role, "content": m.content}
                | ({"remembered": True} if m.role == "user" and m.content in kept else {})
                for m in messages
            ],
            "busy": self._busy,
            "saved": True,
            "conversation_id": self._current,
            # How many of these Onda no longer takes into account (3.5).
            "forgotten": sum(m.id <= after for m in messages),
            "projects": [{"id": p.id, "name": p.name} for p in self.store.projects()],
            "project": self._pinned,
        }

    async def load(self) -> dict[str, Any]:
        return await self._work(self._load)

    def _new(self) -> dict[str, Any]:
        self._refresh()
        self._switch(None)
        return self._load()

    async def new(self) -> dict[str, Any]:
        return await self._work(self._new, idle=True)

    def _history(self) -> dict[str, Any]:
        names = {p.id: p.name for p in self.store.projects()}
        entries: dict[int | None, int] = {}
        for e in self.store.entries():
            entries[e.conversation_id] = entries.get(e.conversation_id, 0) + 1
        return {
            "conversations": [
                {
                    "id": c.id,
                    "title": c.title,
                    "last_at": c.last_at,
                    "project": names.get(c.project_id or 0),
                    "entries": entries.get(c.id, 0),
                }
                for c in self.store.conversations()[:MAX_HISTORY]
            ]
        }

    async def history(self) -> dict[str, Any]:
        return await self._work(self._history)

    def _open(self, conversation_id: int) -> dict[str, Any]:
        try:
            self.store.conversation(conversation_id)
        except (KeyError, OverflowError):
            raise ChatError("not_there", 404) from None
        self._restored = True
        self._switch(conversation_id)
        return self._load()

    async def open(self, conversation_id: Any) -> dict[str, Any]:
        """Take up again one of the history."""

        return await self._work(self._open, _id(conversation_id), idle=True)

    def _delete(self, conversation_id: int | None, with_entries: bool) -> dict[str, Any]:
        if conversation_id is None:
            self.store.delete_all_conversations(with_entries=with_entries)
        else:
            try:
                self.store.delete_conversation(conversation_id, with_entries=with_entries)
            except (KeyError, OverflowError):
                raise ChatError("not_there", 404) from None
        if conversation_id in (None, self._current):
            self._switch(None)
        return self._history()

    async def delete(self, conversation_id: Any, with_entries: Any = False) -> dict[str, Any]:
        return await self._work(self._delete, _id(conversation_id), with_entries is True, idle=True)

    async def delete_all(self, with_entries: Any = False) -> dict[str, Any]:
        return await self._work(self._delete, None, with_entries is True, idle=True)

    def _pin(self, project: Any) -> dict[str, Any]:
        if project != AUTO and project is not None:
            try:
                self.store.project(_id(project))
            except (KeyError, OverflowError):
                raise ChatError("not_there", 404) from None
        self._pinned = project
        return {"project": project}

    async def pin(self, project: Any) -> dict[str, Any]:
        """The owner says which project this conversation is about."""

        return await self._work(self._pin, project)

    # ---- "Remember" ------------------------------------------------------------------

    def _remember(self, message_id: int) -> dict[str, Any]:
        store = self.store
        with store.transaction():
            try:
                m = store.message(message_id)
                conversation = store.conversation(m.conversation_id)
            except (KeyError, OverflowError):
                raise ChatError("not_there", 404) from None
            if m.role != "user":  # the assistant's words are not a fact
                raise ChatError("not_there", 404)
            pasted = store.pasted(message_id)
            url = address(own_words(m.content, pasted))
            # Permanent criterion (3.7), also when the owner asks: what
            # somebody else wrote is at most a source with its address.
            if url is None and has_foreign_words(m.content, pasted):
                raise ChatError("words_of_others")
            # The project on the page if the owner chose one, else the one found.
            project: int | str | None = conversation.project_id
            if m.conversation_id == self._current and self._pinned != AUTO:
                project = self._pinned
            project_id = project if isinstance(project, int) else None
            names = {p.id: p.name for p in store.projects()}
            for e in store.entries():
                if (e.conversation_id, e.quote, e.state) == (m.conversation_id, m.content, "active"):
                    return {"id": e.id, "project": names.get(e.project_id or 0)}
            kind = "stated" if url is None else "web"
            try:
                try:
                    entry = store.add_entry(
                        kind, m.content, project_id=project_id, url=url, quote=m.content, message_id=m.id
                    )
                except ForgottenError:
                    # Deleted once, and now the owner asks for it again: new
                    # information, as if written by hand.
                    entry = store.add_entry(kind, m.content, project_id=project_id, url=url)
            except KeyError:
                raise ChatError("not_there", 404) from None
            except ValueError:
                raise ChatError("remember_too_long") from None
            return {"id": entry.id, "project": names.get(project_id or 0)}

    async def remember(self, message_id: Any) -> dict[str, Any]:
        """The owner's explicit way: this message is an entry. No model is asked."""

        return await self._work(self._remember, _id(message_id))

    # ---- One answer -------------------------------------------------------------------

    def _build(self, message: str, lang: str) -> Context:
        """Blocking: everything the engine will read."""

        self._refresh(answering=True)
        store = self.store
        answers = self._answers(lang)
        settings = self.settings()
        with store.transaction():  # one picture: nothing changes half way
            projects, entries, links = store.projects(), store.entries(), store.links()
            notes = [n.content for n in store.notes() if n.source == "self"]
            history: list[Message] = []
            conversation = None
            if self._current is not None:
                try:
                    conversation = store.conversation(self._current)
                    history = store.prompt_messages(self._current)
                except KeyError:
                    self._switch(None)
            last_used = next((c.project_id for c in store.conversations() if c.project_id), None)

        about, used = about_owner(
            answers, [e for e in entries if e.project_id is None], notes, projects, lang=lang
        )
        system = SYSTEM_PROMPTS[lang] + (f"\n\n{about}" if about else "")
        self._drop_stale_notes(entries)
        room = _room(settings) - len(system)
        # The question and its notes first; the rest is for the conversation.
        past = self._window(history, room - len(message) - 1200)

        known = [self._sent[m.id] for m in past if m.id in self._sent]
        if self._pinned == AUTO:
            choice = choose_projects(
                message,
                projects,
                entries,
                current=conversation.project_id if conversation else None,
                last_used=last_used,
            )
        else:
            choice = choose_projects(message, [p for p in projects if p.id == self._pinned], entries)
            choice = Choice((self._pinned,) if isinstance(self._pinned, int) else (), choice.words)
        fresh = write_notes(
            choice,
            projects,
            entries,
            links,
            lang=lang,
            known=Notes(
                entries={i: text for n in known for i, text in n.entries.items()},
                projects=frozenset(p for n in known for p in n.projects),
            ),
        )
        messages: list[ChatMessage] = [
            {"role": m.role, "content": with_notes(self._sent.get(m.id, Notes()), m.content, lang)}
            for m in past
        ]
        messages.append({"role": "user", "content": with_notes(fresh, message, lang)})
        names = {p.id: p.name for p in projects}
        return Context(
            system,
            messages,
            start={
                "conversation_id": self._current,
                "projects": [names[i] for i in choice.projects if i in names],
            },
            details=_Details(
                conversation_id=self._current,
                notes=fresh,
                used={*used, *fresh.entries, *(i for n in known for i in n.entries)},
                # Not clear which one: do not tie the conversation to a guess.
                project_id=choice.projects[0] if len(choice.projects) == 1 else None,
            ),
        )

    def _answers(self, lang: str) -> dict[str, str]:
        """Interview answers as text; a choice in the language of the prompt."""

        stored = self.interview.store.answers()
        out = {}
        for q in QUESTIONS:
            value = stored[q.id].value if q.id in stored else None
            if isinstance(value, str) and value:
                out[q.id] = q.option_labels.get(value, {}).get(lang, value)
        return out

    def _drop_stale_notes(self, entries: list[Entry]) -> None:
        """Notes with an entry since deleted or corrected are not sent again."""

        now = {e.id: e.content for e in entries if e.state == "active"}
        self._sent = {
            i: n for i, n in self._sent.items() if all(now.get(k) == text for k, text in n.entries.items())
        }

    def _window(self, history: list[Message], room: int) -> list[Message]:
        """The messages that fit. When they no longer do, half of the room is freed at once."""

        def size(messages: list[Message]) -> int:
            return sum(len(m.content) + len(self._sent.get(m.id, Notes()).text) for m in messages)

        past = [m for m in history if m.id >= self._from]
        if size(past) > room or len(past) >= MAX_PROMPT_MESSAGES:
            while past and (size(past) > room // 2 or len(past) > MAX_PROMPT_MESSAGES // 2):
                past.pop(0)
        while past and past[0].role != "user":  # an answer without its question confuses models
            past.pop(0)
        self._from = past[0].id if past else self._from
        return past

    async def _context(self, message: str, lang: str) -> Context:
        return await self._work(self._build, message, lang)

    def _save(self, message: str, answer: str, d: _Details, pasted: list[tuple[int, int]]) -> tuple[int, int]:
        """The conversation, and the message of the owner."""

        # An engine that answers nothing: keep the pair, the store wants a text.
        self._current = self.store.add_turn(
            d.conversation_id,
            message,
            answer.strip() or "…",
            project_id=d.project_id,
            used=d.used,
            pasted=pasted,
        )
        self._touched = self.clock()
        asked = self.store.messages(self._current)[-2].id
        if d.notes.text:
            self._sent[asked] = d.notes
        return self._current, asked

    async def _keep(self, message: str, answer: str, context: Context) -> None:
        try:
            saved, asked = await self._work(self._save, message, answer, context.details, context.pasted)
        except (KeyError, ValueError, sqlite3.Error) as exc:  # e.g. disk full
            log.warning("chat.not_saved", error=type(exc).__name__)
            raise ChatError("not_saved") from exc
        context.done.update(conversation_id=saved, message_id=asked)


def _room(settings: OndaSettings) -> int:
    """Characters for the whole prompt. Only Ollama lets us set its context."""

    if settings.llm_backend != "ollama":
        return MAX_PROMPT_CHARS
    tokens = settings.ollama_num_ctx - min(settings.web_chat_max_tokens, settings.ollama_num_ctx // 2)
    return min(MAX_PROMPT_CHARS, tokens * CHARS_PER_TOKEN)


def _id(value: Any) -> int:
    if type(value) is not int:  # True is an int for isinstance
        raise ChatError("not_there", 404)
    return value


__all__ = ["AUTO", "IDLE_S", "MemoryChatService"]
