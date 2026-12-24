"""Minimal chat in the web UI (v0.3, before the installer; decision 1a).

One conversation with the owner's engine, answered in streaming, so the
owner gets something useful from the first day and the installer's PASS
("first answer in chat") can be measured. Deliberately small:

- **One conversation**, kept in the node's RAM. Nothing is written to disk;
  a restart or "new conversation" clears it. Phone and computer see the
  same conversation.
- **No memory and no profile** in the prompt: those arrive with M3 (memory
  by project), together with the rule that the profile enters only the
  owner's chat prompt.
- **One answer at a time**: a second request while the engine is busy gets
  `chat_busy`. A small machine cannot run two generations usefully.
- The endpoint guard runs inside the backend before every request, as for
  the wizard's test question.

Independent of Starlette, so it can be tested directly. Alternatives
considered (see docs/v0.3-chat.md): keeping the conversation in the browser
(each device would have its own, and every request would carry the whole
history), and storing it in SQLite (that is M3's memory work, with deletion
rules this PR does not have yet).
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from ..config import OndaSettings
from ..foreign import spans
from ..llm import ChatMessage, LLMBackend
from ..llm_guard import LLMEndpointBlocked
from ..log import get_logger

log = get_logger(__name__)

MAX_MESSAGE_CHARS = 8000
# What is sent to the engine: the newest messages that fit both limits.
MAX_PROMPT_MESSAGES = 20
MAX_PROMPT_CHARS = 16000
# What the node keeps in RAM for the page.
MAX_KEPT_MESSAGES = 200
# An answer longer than this is cut (and marked as cut).
MAX_ANSWER_CHARS = 64000

# The owner's chat only; the prompt used to answer other nodes is in llm.py.
# The part against needless refusals is there because small models refuse or
# lecture on harmless questions. It says "legitimate": it is not a jailbreak.
SYSTEM_PROMPTS: dict[str, str] = {
    "it": (
        "Sei Onda, l'assistente personale di chi possiede questo computer. "
        "Giri sul suo computer e la conversazione resta qui. Rispondi in "
        "italiano, in modo chiaro e conciso. Se non sai qualcosa, dillo invece "
        "di inventare. Parli con una persona adulta che usa un suo strumento "
        "privato: aiuta con ogni richiesta legittima, anche su temi delicati o "
        "controversi, senza rifiuti inutili, prediche o avvertenze di rito. Se "
        "c'è un rischio concreto, dillo in una frase e poi rispondi."
    ),
    "en": (
        "You are Onda, the personal assistant of the owner of this computer. "
        "You run on their computer and the conversation stays here. Answer in "
        "English, clearly and concisely. If you do not know something, say so "
        "instead of making it up. You are talking to an adult using their own "
        "private tool: help with every legitimate request, including sensitive "
        "or controversial topics, without needless refusals, lecturing or "
        "routine disclaimers. If there is a concrete risk, say so in one "
        "sentence, then answer."
    ),
}


class ChatError(Exception):
    """A chat request refused before the engine is asked (HTTP 4xx)."""

    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass
class Context:
    """What one answer is made with (v0.3, M3)."""

    system: str
    messages: list[ChatMessage]
    # Sent to the page before the answer; None = nothing to say.
    start: dict[str, Any] | None = None
    done: dict[str, Any] = field(default_factory=dict)  # added to the last event
    # Parts of the question that arrived with a paste: somebody else's words.
    pasted: list[tuple[int, int]] = field(default_factory=list)
    # What `ChatService._keep` needs to know, for the chat with memory.
    details: Any = None


@dataclass
class Turn:
    """A reserved answer: `ChatService.begin` checked it, `run` streams it."""

    service: ChatService
    message: str
    lang: str
    pasted: list[tuple[int, int]] = field(default_factory=list)

    async def run(self) -> AsyncIterator[dict[str, Any]]:
        """Events: {"type": "delta", "text"}, then "done" or "error".

        Errors after the start are events, not exceptions: the HTTP status
        has already been sent. The question and the answer enter the
        conversation only when the answer is complete.
        """

        svc = self.service
        # The engine is reserved here, when the response starts streaming,
        # not in `begin`: a response that never starts (client gone) must not
        # leave the chat busy forever. `begin` already refused the common case
        # with 409; this catches two requests racing between the two calls.
        if svc._busy:
            yield {"type": "error", "error": "chat_busy"}
            return
        svc._busy = True
        started = svc.clock()
        first: float | None = None
        parts: list[str] = []
        size = 0
        truncated = False
        try:
            # Built here, not in `begin`: a "new conversation" arriving between
            # the two must not be answered with the old one as context.
            context = await svc._context(self.message, self.lang)
            context.pasted = self.pasted
            if context.start is not None:
                yield {"type": "start", **context.start}
            settings = svc.settings()
            stream = svc.backend().stream_chat(
                system=context.system,
                messages=context.messages,
                max_tokens=settings.web_chat_max_tokens,
            )
            async with aclosing(stream):
                async for piece in stream:
                    if first is None:
                        first = svc.clock() - started
                    if size + len(piece) > MAX_ANSWER_CHARS:
                        piece = piece[: MAX_ANSWER_CHARS - size]
                        truncated = True
                    parts.append(piece)
                    size += len(piece)
                    if piece:
                        yield {"type": "delta", "text": piece}
                    if truncated:
                        break
            # Still reserved: the next question must find this answer.
            await svc._keep(self.message, "".join(parts), context)
        except ChatError as exc:  # answered, but not kept
            yield {"type": "error", "error": exc.code}
            return
        except LLMEndpointBlocked:
            yield {"type": "error", "error": "blocked"}
            return
        except Exception as exc:  # the engine's failure is shown in the page
            log.info("chat.llm_failed", error=type(exc).__name__)
            yield {"type": "error", "error": "llm_error", "detail": type(exc).__name__}
            return
        finally:
            svc._busy = False
        yield {
            "type": "done",
            "seconds": round(svc.clock() - started, 2),
            "first_token_seconds": None if first is None else round(first, 2),
            "truncated": truncated,
            **context.done,
        }


class ChatService:
    """The node's single conversation.

    `backend` and `settings` are callables so a change of engine in the
    wizard applies to the next message without rebuilding the service.
    """

    def __init__(
        self,
        *,
        backend: Callable[[], LLMBackend],
        settings: Callable[[], OndaSettings],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.backend = backend
        self.settings = settings
        self.clock = clock
        self.messages: list[ChatMessage] = []
        self._busy = False

    def state(self) -> dict[str, Any]:
        return {"messages": list(self.messages), "busy": self._busy}

    def reset(self) -> dict[str, Any]:
        if self._busy:
            raise ChatError("chat_busy", 409)
        self.messages = []
        return self.state()

    def begin(self, message: Any, lang: Any = "en", pasted: Any = None) -> Turn:
        """Check a message (ChatError if refused); `Turn.run` answers it."""

        if not isinstance(message, str) or not message.strip():
            raise ChatError("empty_message")
        if len(message) > MAX_MESSAGE_CHARS:
            raise ChatError("message_too_long")
        if self._busy:
            raise ChatError("chat_busy", 409)
        # isinstance first: an unhashable value (a list) would raise in `in`.
        lang = lang if isinstance(lang, str) and lang in SYSTEM_PROMPTS else "en"
        # Checked on the text as the page sent it, then moved with the trimming.
        cut, length = len(message) - len(message.lstrip()), len(message.strip())
        parts = [
            (max(a - cut, 0), min(b - cut, length))
            for a, b in spans(pasted, len(message))
            if b > cut and a - cut < length
        ]
        return Turn(self, message.strip(), lang, parts)

    def _prompt(self, last: ChatMessage) -> list[ChatMessage]:
        """The newest messages within the limits, oldest first, ending with `last`."""

        picked = [last]
        size = len(last["content"])
        for msg in reversed(self.messages):
            if len(picked) >= MAX_PROMPT_MESSAGES or size + len(msg["content"]) > MAX_PROMPT_CHARS:
                break
            picked.append(msg)
            size += len(msg["content"])
        picked.reverse()
        # Start with a question: an answer without its question confuses models.
        while len(picked) > 1 and picked[0]["role"] != "user":
            picked.pop(0)
        return picked

    # ---- What the chat with memory does in another way (chat_memory.py) ---------

    async def load(self) -> dict[str, Any]:
        """The state for the page; may read the disk."""

        return self.state()

    async def new(self) -> dict[str, Any]:
        return self.reset()

    async def _context(self, message: str, lang: str) -> Context:
        return Context(SYSTEM_PROMPTS[lang], self._prompt({"role": "user", "content": message}))

    async def _keep(self, message: str, answer: str, context: Context) -> None:
        self._append({"role": "user", "content": message})
        self._append({"role": "assistant", "content": answer})

    def _append(self, message: ChatMessage) -> None:
        self.messages.append(message)
        if len(self.messages) > MAX_KEPT_MESSAGES:
            del self.messages[: len(self.messages) - MAX_KEPT_MESSAGES]


__all__ = [
    "MAX_ANSWER_CHARS",
    "MAX_MESSAGE_CHARS",
    "MAX_PROMPT_CHARS",
    "MAX_PROMPT_MESSAGES",
    "SYSTEM_PROMPTS",
    "ChatError",
    "ChatService",
    "Context",
    "Turn",
]
