"""First-boot interview (v0.3): questions, validation and progress.

Pure logic over a `ProfileStore`; the web wizard (M2 web part) and the IPC
methods `profile.get` / `profile.next` / `profile.answer` drive it.

Questionnaire v1 (decided 2026-12-02): name, how to be addressed, language,
occupation, interests, preferred tone, what to remember or avoid, city
(optional). There is deliberately no question about sharing with other
nodes: in v0.3 the default is "share nothing" and stays implicit.

Versioning: each question has its own `version`. Bumping it (wording or
options changed in a way that invalidates old answers) makes the stored
answer stale, so the question is asked again; other answers are kept.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal

from .profile import ProfileStore, StoredAnswer

QUESTIONNAIRE_VERSION = 1

Kind = Literal["text", "choice"]


class InterviewError(ValueError):
    """An answer that does not fit its question."""


@dataclass(frozen=True)
class Question:
    id: str
    kind: Kind
    prompt: dict[str, str]  # language code -> text; "it" and "en" always present
    required: bool = True
    options: tuple[str, ...] = ()
    max_len: int = 200
    version: int = 1
    option_labels: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "prompt": self.prompt,
            "required": self.required,
            "options": list(self.options),
            "option_labels": self.option_labels,
            "max_len": self.max_len,
            "version": self.version,
        }


QUESTIONS: tuple[Question, ...] = (
    Question(
        id="name",
        kind="text",
        prompt={"it": "Come ti chiami?", "en": "What is your name?"},
        max_len=100,
    ),
    Question(
        id="address_as",
        kind="text",
        prompt={"it": "Come vuoi essere chiamato?", "en": "What should I call you?"},
        max_len=100,
    ),
    Question(
        id="language",
        kind="text",
        prompt={
            "it": "In che lingua preferisci che ti risponda?",
            "en": "Which language should I answer in?",
        },
        max_len=50,
    ),
    Question(
        id="occupation",
        kind="text",
        prompt={"it": "Di cosa ti occupi?", "en": "What do you do?"},
        max_len=500,
    ),
    Question(
        id="interests",
        kind="text",
        prompt={"it": "Cosa ti interessa?", "en": "What are you interested in?"},
        max_len=1000,
    ),
    Question(
        id="tone",
        kind="choice",
        prompt={
            "it": "Che tono preferisci nelle risposte?",
            "en": "Which tone do you prefer?",
        },
        options=("direct", "kind", "formal", "playful"),
        option_labels={
            "direct": {"it": "diretto", "en": "direct"},
            "kind": {"it": "gentile", "en": "kind"},
            "formal": {"it": "formale", "en": "formal"},
            "playful": {"it": "scherzoso", "en": "playful"},
        },
    ),
    Question(
        id="remember_or_avoid",
        kind="text",
        prompt={
            "it": "C'è qualcosa che devo ricordare o evitare?",
            "en": "Is there anything I should remember or avoid?",
        },
        max_len=2000,
    ),
    Question(
        id="city",
        kind="text",
        prompt={"it": "In che città vivi? (facoltativa)", "en": "Which city do you live in? (optional)"},
        required=False,
        max_len=100,
    ),
)

_BY_ID = {q.id: q for q in QUESTIONS}


def get_question(question_id: str) -> Question:
    try:
        return _BY_ID[question_id]
    except KeyError:
        raise InterviewError(f"unknown question: {question_id!r}") from None


def validate(question: Question, value: Any) -> str | None:
    """Return the normalized answer, or raise InterviewError.

    None (or an empty string) is accepted only for optional questions and
    means "skipped".
    """

    if value is None or (isinstance(value, str) and not value.strip()):
        if question.required:
            raise InterviewError(f"{question.id}: an answer is required")
        return None
    if not isinstance(value, str):
        raise InterviewError(f"{question.id}: expected text, got {type(value).__name__}")
    text = unicodedata.normalize("NFC", value.strip())
    if any(unicodedata.category(c) == "Cc" and c not in "\n\t" for c in text):
        raise InterviewError(f"{question.id}: control characters are not allowed")
    if len(text) > question.max_len:
        raise InterviewError(f"{question.id}: at most {question.max_len} characters")
    if question.kind == "choice" and text not in question.options:
        raise InterviewError(f"{question.id}: must be one of {', '.join(question.options)}")
    return text


def _is_current(question: Question, stored: StoredAnswer | None) -> bool:
    return stored is not None and stored.question_version >= question.version


def next_question(answers: dict[str, StoredAnswer]) -> Question | None:
    """First question without a current answer, in questionnaire order."""

    for q in QUESTIONS:
        if not _is_current(q, answers.get(q.id)):
            return q
    return None


def is_complete(answers: dict[str, StoredAnswer]) -> bool:
    return next_question(answers) is None


class Interview:
    """Interview state machine persisted in a ProfileStore."""

    def __init__(self, store: ProfileStore) -> None:
        self.store = store

    def next(self) -> Question | None:
        return next_question(self.store.answers())

    def answer(self, question_id: str, value: Any) -> Question | None:
        """Validate + save one answer; return the next question (None = done)."""

        q = get_question(question_id)
        normalized = validate(q, value)
        stored = self.store.set_answer(q.id, normalized, q.version)
        if self.store.get_meta("started_at") is None:
            self.store.set_meta("started_at", stored.answered_at)
        self.store.set_meta("questionnaire_version", str(QUESTIONNAIRE_VERSION))
        nxt = next_question(self.store.answers())
        # completed_at = first completion; `state()["complete"]` is the live value
        # (a later question-version bump makes the interview incomplete again).
        if nxt is None and self.store.get_meta("completed_at") is None:
            self.store.set_meta("completed_at", stored.answered_at)
        return nxt

    def state(self) -> dict[str, Any]:
        """Snapshot for the wizard / IPC (stale answers are reported, not hidden)."""

        answers = self.store.answers()
        nxt = next_question(answers)
        return {
            "questionnaire_version": QUESTIONNAIRE_VERSION,
            "started_at": self.store.get_meta("started_at"),
            "completed_at": self.store.get_meta("completed_at"),
            "complete": nxt is None,
            "next": None if nxt is None else nxt.to_public(),
            "answers": {
                qid: {
                    "value": a.value,
                    "question_version": a.question_version,
                    "answered_at": a.answered_at,
                    "current": qid in _BY_ID and _is_current(_BY_ID[qid], a),
                }
                for qid, a in answers.items()
            },
        }


__all__ = [
    "QUESTIONNAIRE_VERSION",
    "QUESTIONS",
    "Interview",
    "InterviewError",
    "Question",
    "get_question",
    "is_complete",
    "next_question",
    "validate",
]
