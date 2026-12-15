"""v0.3 first-boot interview and profile store."""

from __future__ import annotations

import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from onda import interview as iv
from onda.config import OndaSettings
from onda.interview import QUESTIONS, Interview, InterviewError, get_question, validate
from onda.ipc import IPCError
from onda.node import Node
from onda.profile import ProfileStore

FULL = {
    "name": "Giulia Rossi",
    "address_as": "Giulia",
    "language": "italiano",
    "occupation": "Insegno fisica al liceo",
    "interests": "montagna, astronomia",
    "tone": "direct",
    "remember_or_avoid": "Non propormi carne: sono vegetariana",
    "city": "Torino",
}


def _answer_all(interview: Interview, answers: dict[str, Any]) -> None:
    for q in QUESTIONS:
        interview.answer(q.id, answers.get(q.id))


def test_questionnaire_v1_is_the_decided_one() -> None:
    assert [q.id for q in QUESTIONS] == [
        "name",
        "address_as",
        "language",
        "occupation",
        "interests",
        "tone",
        "remember_or_avoid",
        "city",
    ]
    assert [q.id for q in QUESTIONS if not q.required] == ["city"]
    assert get_question("tone").options == ("direct", "kind", "formal", "playful")
    assert not any("shar" in q.id or "condivi" in q.prompt["it"] for q in QUESTIONS)
    for q in QUESTIONS:
        assert q.prompt["it"] and q.prompt["en"]


def test_full_interview(tmp_path: Path) -> None:
    store = ProfileStore(tmp_path / "profile.sqlite")
    interview = Interview(store)
    assert interview.next() is not None and interview.next().id == "name"
    _answer_all(interview, FULL)
    state = interview.state()
    assert state["complete"] is True
    assert state["next"] is None
    assert state["started_at"] and state["completed_at"]
    assert {k: v["value"] for k, v in state["answers"].items()} == FULL


def test_resume_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "profile.sqlite"
    first = Interview(ProfileStore(path))
    first.answer("name", "Giulia")
    first.answer("address_as", "Giulia")
    first.store.close()

    second = Interview(ProfileStore(path))
    nxt = second.next()
    assert nxt is not None and nxt.id == "language"
    assert second.state()["answers"]["name"]["value"] == "Giulia"


def test_optional_city_can_be_skipped(tmp_path: Path) -> None:
    interview = Interview(ProfileStore(tmp_path / "profile.sqlite"))
    _answer_all(interview, {**FULL, "city": None})
    state = interview.state()
    assert state["complete"] is True
    assert state["answers"]["city"]["value"] is None
    assert validate(get_question("city"), "   ") is None


@pytest.mark.parametrize(
    ("qid", "value", "msg"),
    [
        ("name", "", "required"),
        ("name", "   ", "required"),
        ("name", None, "required"),
        ("name", 42, "expected text"),
        ("name", "x" * 101, "at most 100"),
        ("tone", "sarcastic", "must be one of"),
        ("interests", "ok\x00bad", "control characters"),
    ],
)
def test_invalid_answers_rejected(tmp_path: Path, qid: str, value: Any, msg: str) -> None:
    interview = Interview(ProfileStore(tmp_path / "profile.sqlite"))
    with pytest.raises(InterviewError, match=msg):
        interview.answer(qid, value)
    assert interview.store.answers() == {}


def test_unknown_question(tmp_path: Path) -> None:
    with pytest.raises(InterviewError, match="unknown question"):
        Interview(ProfileStore(tmp_path / "p.sqlite")).answer("favourite_colour", "blue")


def test_answers_are_normalized(tmp_path: Path) -> None:
    interview = Interview(ProfileStore(tmp_path / "profile.sqlite"))
    interview.answer("name", "  Nicolò  \n")  # decomposed accent -> NFC
    assert interview.store.answers()["name"].value == "Nicolò"


def test_question_version_bump_asks_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    interview = Interview(ProfileStore(tmp_path / "profile.sqlite"))
    _answer_all(interview, FULL)
    assert interview.state()["complete"] is True

    bumped = tuple(
        iv.Question(**{**q.__dict__, "version": 2}) if q.id == "tone" else q for q in QUESTIONS
    )
    monkeypatch.setattr(iv, "QUESTIONS", bumped)
    monkeypatch.setattr(iv, "_BY_ID", {q.id: q for q in bumped})

    state = interview.state()
    assert state["complete"] is False
    assert state["next"]["id"] == "tone"
    assert state["answers"]["tone"]["current"] is False
    assert state["answers"]["name"]["current"] is True  # other answers kept
    assert interview.answer("tone", "kind") is None
    assert interview.state()["complete"] is True


def test_profile_file_is_lazy_and_private(tmp_path: Path) -> None:
    path = tmp_path / "node" / "profile.sqlite"
    store = ProfileStore(path)
    assert store.answers() == {}
    assert store.confirmed_llm_hosts() == {}
    assert store.get_meta("started_at") is None
    assert not path.exists()  # reads never create the file

    store.set_answer("name", "Giulia", 1)
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_remote_llm_confirmations(tmp_path: Path) -> None:
    store = ProfileStore(tmp_path / "profile.sqlite")
    store.confirm_remote_llm("GPU-Box.LAN.", "lan", "Prompts will go to gpu-box.lan on your network.")
    store.confirm_remote_llm("api.example.com", "public", "Prompts and memory will leave your home.")
    assert store.confirmed_llm_hosts() == {"gpu-box.lan": "lan", "api.example.com": "public"}
    assert store.revoke_remote_llm("gpu-box.lan") is True
    assert store.revoke_remote_llm("gpu-box.lan") is False
    assert store.confirmed_llm_hosts() == {"api.example.com": "public"}
    with pytest.raises(ValueError):
        store.confirm_remote_llm("x", "loopback", "warning")
    with pytest.raises(ValueError):
        store.confirm_remote_llm("x", "lan", "  ")


# ---- Node wiring ------------------------------------------------------------
#
# port=19001 is explicit here because the shared `settings_factory` fixture
# used to default to port=0, which OndaSettings rejects (issue #15, now
# fixed in the fixture). Node() does not bind the port.


@pytest.mark.trio
async def test_node_ipc_profile_flow(settings_factory: Callable[..., OndaSettings]) -> None:
    node = Node(settings_factory(port=19001))
    assert not node.settings.profile_path.exists()  # v0.2-style node: no new file

    state = await node._ipc_profile_get({})
    assert state["complete"] is False and state["next"]["id"] == "name"
    assert (await node._ipc_profile_next({}))["next"]["id"] == "name"

    with pytest.raises(IPCError) as ei:
        await node._ipc_profile_answer({"question_id": "name", "value": ""})
    assert ei.value.code == "bad_answer"
    with pytest.raises(IPCError) as ei:
        await node._ipc_profile_answer({})
    assert ei.value.code == "bad_params"

    for q in QUESTIONS:
        reply = await node._ipc_profile_answer({"question_id": q.id, "value": FULL[q.id]})
    assert reply == {"next": None, "complete": True}
    assert (await node._ipc_profile_get({}))["complete"] is True


@pytest.mark.trio
async def test_node_remember_reports_source(settings_factory: Callable[..., OndaSettings]) -> None:
    node = Node(settings_factory(port=19001))
    reply = await node._ipc_remember({"content": "hello"})
    assert reply["source"] == "self"


def test_node_uses_profile_confirmations_for_llm(settings_factory: Callable[..., OndaSettings]) -> None:
    node = Node(
        settings_factory(
            port=19001,
            llm_backend="openai_compat",
            openai_compat_url="http://192.168.1.50:8080/v1",
        )
    )
    # The backend reads confirmations from the node's profile on every request.
    node.profile.confirm_remote_llm("192.168.1.50", "lan", "Prompts go to 192.168.1.50.")
    assert node.profile.confirmed_llm_hosts() == {"192.168.1.50": "lan"}
    assert node.llm._confirmations() == {"192.168.1.50": "lan"}  # private attr: wiring check


def test_profile_never_reaches_the_peer_answer_prompt(
    settings_factory: Callable[..., OndaSettings],
) -> None:
    # The system prompt built for answering OTHER nodes must not carry the
    # owner's profile: in v0.3 the default sharing is "nothing".
    from onda.llm import build_prompt

    node = Node(settings_factory(port=19001))
    _answer_all(node.interview, FULL)
    prompt = build_prompt(owner_name="me", memory=node.memory, settings=node.settings)
    for value in FULL.values():
        assert value not in prompt
