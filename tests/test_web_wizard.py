"""v0.3 M2 web part 2: wizard settings (D5), wizard service, API and pages."""

from __future__ import annotations

import json
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher

from onda import wizard_config
from onda.config import OndaSettings
from onda.interview import QUESTIONS, Interview
from onda.llm import EchoBackend, LLMBackend
from onda.node import Node
from onda.profile import ProfileStore
from onda.web import WebUI
from onda.web.app import SECURITY_HEADERS, STATIC_FILES, load_static
from onda.web.wizard import (
    DETECT_TARGETS,
    FIXED_BY,
    WARNINGS,
    WizardError,
    WizardService,
    hardware,
    probe,
    warning_text,
)
from onda.wizard_config import WIZARD_KEYS, WizardConfig, WizardConfigError
from tests.test_packaging_deb import WIZARD_KEYS as DEB_WIZARD_KEYS

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery"
BASE = "http://onda.local:7466"

ANSWERS: dict[str, str | None] = {
    "name": "Anna",
    "address_as": "Anna",
    "language": "italiano",
    "occupation": "insegnante",
    "interests": "montagna, libri",
    "tone": "kind",
    "remember_or_avoid": "niente spoiler",
    "city": None,
}


# ---- Fakes -------------------------------------------------------------------------


def fake_resolve(table: dict[str, list[str]]) -> Callable[[str], list[str]]:
    def _resolve(host: str) -> list[str]:
        if host not in table:
            raise OSError("not found")
        return table[host]

    return _resolve


RESOLVE = fake_resolve({"gpu.lan": ["192.168.1.50"], "api.example.com": ["93.184.216.34"]})


def llm_servers(
    *, ollama: list[str] | None = None, llamacpp: list[str] | None = None
) -> httpx.MockTransport:
    """Loopback servers: None = not running."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://127.0.0.1:11434/api/tags" and ollama is not None:
            return httpx.Response(200, json={"models": [{"name": n} for n in ollama]})
        if url == "http://127.0.0.1:8080/v1/models" and llamacpp is not None:
            return httpx.Response(200, json={"data": [{"id": n} for n in llamacpp]})
        if url == "http://192.168.1.50:8080/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen-7b"}]})
        raise httpx.ConnectError("refused", request=request)

    return httpx.MockTransport(handler)


class FailingBackend(LLMBackend):
    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        raise httpx.ConnectError("refused")


class Ticker:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.25
        return self.t


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # `make test-no-llm` (CI) exports ONDA_LLM_BACKEND=echo, which, by design
    # (D5), would lock the wizard's choice. Start each test from a clean env.
    for key in (*WIZARD_KEYS, "openai_compat_api_key", "allow_remote_llm", "enforce_local_llm"):
        monkeypatch.delenv(f"ONDA_{key.upper()}", raising=False)


@pytest.fixture
def profile(tmp_path: Path) -> Iterator[ProfileStore]:
    store = ProfileStore(tmp_path / "home" / "n" / "profile.sqlite")
    yield store
    store.close()


def make_service(
    settings: OndaSettings,
    profile: ProfileStore,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    backend: LLMBackend | None = None,
    seen: list[OndaSettings] | None = None,
) -> WizardService:
    return WizardService(
        settings,
        profile=profile,
        interview=Interview(profile),
        on_settings=(seen.append if seen is not None else (lambda _s: None)),
        transport=transport or llm_servers(),
        resolve=RESOLVE,
        backend_factory=lambda _s, **_kw: backend or EchoBackend(),
        clock=Ticker(),
    )


def plain_settings(tmp_path: Path, **kw: Any) -> OndaSettings:
    """Settings where the LLM fields are NOT set explicitly (wizard may fill them)."""

    return OndaSettings(home_dir=tmp_path / "home", name="n", **kw)


def answer_all(svc: WizardService) -> None:
    for qid, value in ANSWERS.items():
        svc.answer(qid, value)


# ---- wizard_config: storage and precedence (D5) ------------------------------------


def test_wizard_keys_match_the_deb_check() -> None:
    assert {f"ONDA_{k.upper()}" for k in WIZARD_KEYS} <= DEB_WIZARD_KEYS


def test_no_file_means_same_settings(tmp_path: Path) -> None:
    s = plain_settings(tmp_path)
    cfg = wizard_config.load(wizard_config.config_path(s))
    assert cfg == WizardConfig()
    assert wizard_config.apply(s, cfg) is s
    assert not wizard_config.config_path(s).exists()


def test_save_load_roundtrip_mode_0600(tmp_path: Path) -> None:
    s = plain_settings(tmp_path)
    path = wizard_config.config_path(s)
    cfg = WizardConfig(llm={"llm_backend": "ollama", "ollama_model": "qwen2.5:3b"})
    wizard_config.save(path, cfg)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert wizard_config.load(path) == cfg
    assert not path.with_name(path.name + ".tmp").exists()


def test_wizard_fills_only_unset_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONDA_OLLAMA_MODEL", "from-env")
    s = plain_settings(tmp_path, ollama_url="http://127.0.0.1:9999")  # "CLI"
    cfg = WizardConfig(
        llm={
            "llm_backend": "ollama",
            "ollama_url": "http://127.0.0.1:11434",
            "ollama_model": "from-wizard",
        }
    )
    out = wizard_config.apply(s, cfg)
    assert out.ollama_model == "from-env"  # env beats wizard
    assert out.ollama_url == "http://127.0.0.1:9999"  # CLI beats wizard
    assert out.llm_backend == "ollama"  # nobody else set it: wizard applies
    assert wizard_config.locked_keys(s) == {"ollama_model", "ollama_url"}


def test_wizard_beats_defaults(tmp_path: Path) -> None:
    s = plain_settings(tmp_path)
    cfg = WizardConfig(
        llm={"llm_backend": "openai_compat", "openai_compat_url": "http://127.0.0.1:8081/v1"}
    )
    out = wizard_config.apply(s, cfg)
    assert (out.llm_backend, out.openai_compat_url) == ("openai_compat", "http://127.0.0.1:8081/v1")
    assert s.llm_backend == "ollama"  # the base object is untouched


@pytest.mark.parametrize("content", ["{not json", "[]", '{"llm": {"llm_backend": "gpt"}}'])
def test_damaged_file_is_ignored_not_deleted(tmp_path: Path, content: str) -> None:
    s = plain_settings(tmp_path)
    path = wizard_config.config_path(s)
    path.parent.mkdir(parents=True)
    path.write_text(content)
    assert wizard_config.load(path) == WizardConfig()
    assert path.read_text() == content


def test_validation_uses_the_settings_types() -> None:
    with pytest.raises(WizardConfigError):
        wizard_config.validate_llm_values({"llm_backend": "gpt"})
    with pytest.raises(WizardConfigError):
        wizard_config.validate_llm_values({"openai_compat_api_key": "secret"})


# ---- Hardware and probing ------------------------------------------------------------


def test_hardware_reports_ram_and_cpu_only() -> None:
    hw = hardware()
    assert set(hw) == {"ram_bytes", "cpu_model", "cpu_count"}
    assert hw["ram_bytes"] is None or hw["ram_bytes"] > 0


@pytest.mark.trio
async def test_probe_lists_models_and_handles_failures() -> None:
    t = llm_servers(ollama=["llama3.2:3b", "qwen2.5:7b"])
    ok = await probe("ollama", "http://127.0.0.1:11434", transport=t)
    assert ok == {
        "backend": "ollama",
        "url": "http://127.0.0.1:11434",
        "reachable": True,
        "models": ["llama3.2:3b", "qwen2.5:7b"],
    }
    down = await probe("openai_compat", "http://127.0.0.1:8080/v1", transport=t)
    assert down["reachable"] is False and down["models"] == []


@pytest.mark.trio
async def test_probe_does_not_follow_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1":
            return httpx.Response(302, headers={"location": "http://evil.example/api/tags"})
        raise AssertionError("redirect followed")

    r = await probe("ollama", "http://127.0.0.1:11434", transport=httpx.MockTransport(handler))
    assert r["reachable"] is False


@pytest.mark.trio
async def test_probe_refuses_a_huge_reply() -> None:
    from onda.web.wizard import MAX_PROBE_BYTES

    async def chunks() -> Any:
        filler = b" " * 65536
        yield b'{"models": ['
        for _ in range(MAX_PROBE_BYTES // len(filler) + 2):
            yield filler
        yield b"]}"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=chunks())  # chunked: no Content-Length

    r = await probe("ollama", "http://127.0.0.1:11434", transport=httpx.MockTransport(handler))
    assert r["reachable"] is False and r["models"] == []


@pytest.mark.trio
async def test_detect_probes_only_the_loopback_defaults(tmp_path: Path, profile: ProfileStore) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        raise httpx.ConnectError("refused", request=request)

    svc = make_service(plain_settings(tmp_path), profile, transport=httpx.MockTransport(handler))
    servers = await svc.detect()
    assert [s["reachable"] for s in servers] == [False, False]
    assert seen == ["http://127.0.0.1:11434/api/tags", "http://127.0.0.1:8080/v1/models"]
    assert all(url.startswith("http://127.0.0.1:") for _b, url in DETECT_TARGETS)


# ---- Endpoint check and confirmation ------------------------------------------------


@pytest.mark.trio
async def test_check_tiers(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    local = await svc.check("openai_compat", "http://127.0.0.1:8080/v1", "it")
    assert (local["tier"], local["status"]) == ("loopback", "ok")

    lan = await svc.check("openai_compat", "http://gpu.lan:8080/v1", "it")
    assert (lan["tier"], lan["status"]) == ("lan", "needs_confirmation")
    assert lan["warning"] == WARNINGS["lan"]["it"].format(host="gpu.lan")

    public = await svc.check("openai_compat", "https://api.example.com/v1", "en")
    assert (public["tier"], public["status"], public["reason"]) == (
        "public",
        "blocked",
        "remote_disabled",
    )
    assert "warning" not in public


@pytest.mark.trio
async def test_public_endpoint_with_flag_needs_confirmation(
    tmp_path: Path, profile: ProfileStore
) -> None:
    svc = make_service(plain_settings(tmp_path, allow_remote_llm=True), profile)
    public = await svc.check("openai_compat", "https://api.example.com/v1", "en")
    assert public["status"] == "needs_confirmation"
    assert public["warning"] == warning_text("public", "api.example.com", "en")
    await svc.confirm("openai_compat", "https://api.example.com/v1", "en", True)
    assert profile.confirmed_llm_hosts() == {"api.example.com": "public"}


@pytest.mark.trio
async def test_confirm_stores_the_exact_warning(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.confirm("openai_compat", "http://gpu.lan:8080/v1", "it", "yes")  # not True
    assert ei.value.code == "not_accepted"
    assert profile.confirmed_llm_hosts() == {}

    after = await svc.confirm("openai_compat", "http://gpu.lan:8080/v1", "it", True)
    assert after["status"] == "ok"
    with sqlite3.connect(profile.path) as db:
        row = db.execute(
            "SELECT host, tier, warning_text FROM remote_llm_confirmations"
        ).fetchone()
    assert row == ("gpu.lan", "lan", WARNINGS["lan"]["it"].format(host="gpu.lan"))


@pytest.mark.trio
async def test_confirm_refuses_blocked_public(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.confirm("openai_compat", "https://api.example.com/v1", "it", True)
    assert ei.value.code == "blocked"
    assert profile.confirmed_llm_hosts() == {}


@pytest.mark.trio
async def test_models_need_the_guard(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    lan_url = "http://192.168.1.50:8080/v1"
    with pytest.raises(WizardError) as ei:
        await svc.models("openai_compat", lan_url)  # probing is a request too
    assert ei.value.code == "needs_confirmation"
    # A confirmation is per host: gpu.lan does not cover its IP address.
    await svc.confirm("openai_compat", "http://gpu.lan:8080/v1", "en", True)
    with pytest.raises(WizardError):
        await svc.models("openai_compat", lan_url)
    await svc.confirm("openai_compat", lan_url, "en", True)
    r = await svc.models("openai_compat", "http://192.168.1.50:8080/v1")
    assert r["models"] == ["qwen-7b"]


@pytest.mark.parametrize(
    "url",
    [
        "ftp://127.0.0.1/v1",
        "127.0.0.1:8080",
        "",
        "http://user:pw@127.0.0.1:8080/v1",
        "http://a..b:8080/v1",  # empty label: the resolver would raise UnicodeError
        "http://" + "a" * 64 + ".com/v1",  # label over 63 characters
        "http://xn--zz.com/v1",  # invalid punycode (IDNAError)
        "http://" + "a" * 600,
        None,
    ],
)
@pytest.mark.trio
async def test_bad_urls(tmp_path: Path, profile: ProfileStore, url: Any) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.check("openai_compat", url, "it")
    assert ei.value.code == "bad_url"


@pytest.mark.trio
async def test_bad_backend(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.check("echo", "http://127.0.0.1:8080/v1", "it")
    assert ei.value.code == "bad_backend"


# ---- Select, test, complete --------------------------------------------------------


@pytest.mark.trio
async def test_select_saves_and_applies(tmp_path: Path, profile: ProfileStore) -> None:
    seen: list[OndaSettings] = []
    base = plain_settings(tmp_path)
    svc = make_service(base, profile, seen=seen)
    state = await svc.select("ollama", "http://127.0.0.1:11434", "qwen2.5:3b")
    assert state["effective"] == {
        "backend": "ollama",
        "url": "http://127.0.0.1:11434",
        "model": "qwen2.5:3b",
    }
    assert state["locked"] == []
    on_disk = json.loads(wizard_config.config_path(base).read_text())
    assert on_disk["llm"] == {
        "llm_backend": "ollama",
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "qwen2.5:3b",
    }
    assert [s.ollama_model for s in seen] == ["qwen2.5:3b"]
    # A new service (restart) reads the same choice back.
    again = make_service(base, profile)
    assert again.llm_state()["effective"]["model"] == "qwen2.5:3b"


@pytest.mark.trio
async def test_select_needs_an_allowed_endpoint(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.select("openai_compat", "http://gpu.lan:8080/v1", "")
    assert ei.value.code == "needs_confirmation"
    assert not svc.path.exists()


@pytest.mark.trio
async def test_select_ollama_needs_a_model(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.select("ollama", "http://127.0.0.1:11434", "  ")
    assert ei.value.code == "bad_model"
    # openai_compat: model optional (llama.cpp serves what it loaded).
    state = await svc.select("openai_compat", "http://127.0.0.1:8080/v1", "")
    assert state["effective"]["backend"] == "openai_compat"


@pytest.mark.trio
async def test_locked_settings_are_reported(
    tmp_path: Path, profile: ProfileStore, settings_factory: Callable[..., OndaSettings]
) -> None:
    base = settings_factory(home_dir=tmp_path / "home", name="n")  # llm_backend="echo" explicit
    svc = make_service(base, profile)
    state = await svc.select("ollama", "http://127.0.0.1:11434", "qwen2.5:3b")
    assert state["locked"] == ["llm_backend"]
    assert state["effective"]["backend"] == "echo"  # CLI/env wins
    assert state["saved"]["llm_backend"] == "ollama"  # but the choice is kept


def test_choices_when_nothing_is_fixed(tmp_path: Path, profile: ProfileStore) -> None:
    state = make_service(plain_settings(tmp_path), profile).llm_state()
    free = {"allowed": True, "url": None, "model": None}
    assert state["choices"] == {"ollama": free, "openai_compat": free}
    assert state["can_change"] is True
    assert state["locked_by"] == state["in_use_locked_by"] == []


def test_model_fixed_at_startup(tmp_path: Path, profile: ProfileStore) -> None:
    # onda start --ollama-model qwen2.5:3b
    state = make_service(plain_settings(tmp_path, ollama_model="qwen2.5:3b"), profile).llm_state()
    assert state["choices"]["ollama"] == {"allowed": True, "url": None, "model": "qwen2.5:3b"}
    assert state["choices"]["openai_compat"]["model"] is None  # another server has effect
    assert state["can_change"] is True
    assert state["in_use_locked_by"] == ["--ollama-model / ONDA_OLLAMA_MODEL"]


def test_engine_fixed_completely(tmp_path: Path, profile: ProfileStore) -> None:
    s = plain_settings(
        tmp_path, llm_backend="ollama", ollama_url="http://127.0.0.1:9999", ollama_model="m"
    )
    state = make_service(s, profile).llm_state()
    assert state["choices"]["openai_compat"]["allowed"] is False
    assert state["choices"]["ollama"] == {
        "allowed": True,
        "url": "http://127.0.0.1:9999",
        "model": "m",
    }
    assert state["can_change"] is False


@pytest.mark.trio
async def test_wizard_finishes_with_a_completely_fixed_lan_engine(
    tmp_path: Path, profile: ProfileStore
) -> None:
    # The step is not skipped: it is where the owner accepts the LAN address,
    # without which the endpoint guard refuses every request.
    url = "http://gpu.lan:8080/v1"
    s = plain_settings(
        tmp_path, llm_backend="openai_compat", openai_compat_url=url, openai_compat_model="m"
    )
    svc = make_service(s, profile)
    answer_all(svc)
    with pytest.raises(WizardError) as ei:
        await svc.complete()
    assert ei.value.code == "llm_not_selected"
    assert (await svc.check("openai_compat", url, "it"))["status"] == "needs_confirmation"
    await svc.confirm("openai_compat", url, "it", True)
    await svc.select("openai_compat", url, "m")
    assert (await svc.complete())["completed"] is True


def test_fixed_setting_of_another_engine_is_not_about_the_one_in_use(
    tmp_path: Path, profile: ProfileStore
) -> None:
    state = make_service(plain_settings(tmp_path, openai_compat_model="x"), profile).llm_state()
    assert state["effective"]["backend"] == "ollama"
    assert state["locked_by"] == ["ONDA_OPENAI_COMPAT_MODEL"]
    assert state["in_use_locked_by"] == []


@pytest.mark.trio
async def test_backend_the_wizard_does_not_offer_leaves_nothing_to_choose(
    tmp_path: Path, profile: ProfileStore
) -> None:
    svc = make_service(plain_settings(tmp_path, llm_backend="echo"), profile)
    state = svc.llm_state()
    assert state["can_change"] is False
    assert not any(c["allowed"] for c in state["choices"].values())
    answer_all(svc)
    assert svc.status()["llm_selected"] is True  # not stuck on an empty page
    assert (await svc.complete())["completed"] is True


def test_fixed_by_names_real_flags_and_variables() -> None:
    from typer.main import get_command

    from onda.cli import app

    assert set(FIXED_BY) == set(WIZARD_KEYS)
    # The options themselves, not the help text: on GitHub Actions it is coloured.
    start = get_command(app).commands["start"]
    options = {opt for param in start.params for opt in param.opts}
    for key, text in FIXED_BY.items():
        *flags, variable = text.split(" / ")
        assert variable == f"ONDA_{key.upper()}"
        assert flags == ([f"--{key.replace('_', '-')}"] if flags else [])
        assert set(flags) <= options


@pytest.mark.trio
async def test_llm_test_times_the_answer(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    await svc.select("ollama", "http://127.0.0.1:11434", "qwen2.5:3b")
    r = await svc.test("it")
    assert r["ok"] is True and r["seconds"] == 1.25
    assert "sei pronto" in r["answer"]  # echo backend returns the prompt
    assert svc.status()["llm_tested"] is True
    # A new choice resets the test.
    await svc.select("ollama", "http://127.0.0.1:11434", "llama3.2:3b")
    assert svc.status()["llm_tested"] is False


@pytest.mark.trio
async def test_llm_test_failure_is_a_result(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile, backend=FailingBackend())
    await svc.select("ollama", "http://127.0.0.1:11434", "qwen2.5:3b")
    r = await svc.test("en")
    assert r == {"ok": False, "error": "llm_error", "detail": "ConnectError"}
    assert svc.status()["llm_tested"] is False


@pytest.mark.trio
async def test_complete_needs_interview_and_engine(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    with pytest.raises(WizardError) as ei:
        await svc.complete()
    assert ei.value.code == "interview_incomplete"
    answer_all(svc)
    with pytest.raises(WizardError) as ei:
        await svc.complete()
    assert ei.value.code == "llm_not_selected"
    await svc.select("ollama", "http://127.0.0.1:11434", "qwen2.5:3b")
    status = await svc.complete()
    assert status["completed"] is True
    first = status["completed_at"]
    assert (await svc.complete())["completed_at"] == first  # idempotent


@pytest.mark.trio
async def test_interview_later(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    first = QUESTIONS[0].id
    svc.answer(first, ANSWERS[first])  # put off half way: the answer stays
    status = await svc.postpone_interview()
    assert (status["interview_later"], status["interview_complete"]) == (True, False)
    with pytest.raises(WizardError) as ei:  # only the interview is optional
        await svc.complete()
    assert ei.value.code == "llm_not_selected"
    await svc.select("ollama", "http://127.0.0.1:11434", "qwen2.5:3b")
    assert (await svc.complete())["completed"] is True

    # After a restart: still put off, and the questions go on where they stopped.
    again = make_service(plain_settings(tmp_path), profile)
    assert again.status()["interview_later"] is True
    state = again.interview_state()
    assert state["answers"][first]["value"] == ANSWERS[first]
    assert state["next"]["id"] == QUESTIONS[1].id
    answer_all(again)
    assert again.status()["interview_complete"] is True


def test_wizard_file_from_before_later(tmp_path: Path) -> None:
    path = tmp_path / "wizard.json"
    path.write_text('{"version": 1, "llm": {}, "completed_at": "2026-12-22T10:00:00Z"}')
    cfg = wizard_config.load(path)
    assert cfg.completed_at is not None and cfg.interview_later_at is None


def test_setup_code_in_the_address_is_removed_at_once() -> None:
    js = load_static()["app.js"].decode()
    body = js[js.index("function takeSetupCode()") :]
    assert "history.replaceState" in body[: body.index("\n  }\n")]
    start = js[js.index("async function start()") :]
    assert start.index("takeSetupCode()") < start.index("fetch(")


def test_interview_through_the_service(tmp_path: Path, profile: ProfileStore) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    state = svc.interview_state()
    assert state["total"] == len(QUESTIONS) == 8
    assert state["next"]["id"] == "name"
    with pytest.raises(WizardError) as ei:
        svc.answer("tone", "rude")
    assert ei.value.code == "invalid_answer"
    with pytest.raises(WizardError):
        svc.answer(7, "x")
    answer_all(svc)
    assert svc.interview_state()["complete"] is True


# ---- Node wiring -------------------------------------------------------------------------


def test_node_applies_wizard_json_at_start(tmp_path: Path) -> None:
    s = plain_settings(tmp_path, enable_mdns=False, port=19001)
    s.ensure_dirs()
    wizard_config.save(
        wizard_config.config_path(s),
        WizardConfig(llm={"llm_backend": "echo"}),
    )
    node = Node(s)
    try:
        assert node.base_settings is s
        assert node.settings.llm_backend == "echo"
        assert isinstance(node.llm, EchoBackend)
    finally:
        node.memory.close()


def test_node_without_wizard_json_is_unchanged(settings_factory: Callable[..., OndaSettings]) -> None:
    s = settings_factory()
    node = Node(s)
    try:
        assert node.settings is s
        assert not wizard_config.config_path(s).exists()
    finally:
        node.memory.close()


@pytest.mark.trio
async def test_node_swaps_backend_when_the_wizard_selects(tmp_path: Path) -> None:
    s = plain_settings(tmp_path, enable_mdns=False, port=19001, web_enabled=True)
    node = Node(s)
    try:
        assert node.web is not None and node.web.wizard is not None
        before = node.llm
        await node.web.wizard.select("openai_compat", "http://127.0.0.1:8080/v1", "")
        assert node.settings.llm_backend == "openai_compat"
        assert node.llm is not before and type(node.llm).__name__ == "OpenAICompatBackend"
    finally:
        node.web.close() if node.web else None
        node.memory.close()


# ---- HTTP API ----------------------------------------------------------------------------


@pytest.fixture
def ui(tmp_path: Path, profile: ProfileStore) -> Iterator[WebUI]:
    s = plain_settings(tmp_path, web_enabled=True)
    svc = make_service(s, profile, transport=llm_servers(ollama=["qwen2.5:3b"]))
    web = WebUI(s, hasher=FAST, wizard=svc)
    yield web
    web.close()


def _client(web: WebUI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=web.app, client=("192.168.1.20", 50000))
    return httpx.AsyncClient(transport=transport, base_url=BASE)


async def _login(c: httpx.AsyncClient, web: WebUI) -> None:
    code = web.setup_code()
    r = await c.post("/api/setup", json={"setup_code": code, "password": GOOD})
    assert r.status_code == 201


WIZARD_ROUTES = [
    ("GET", "/api/wizard"),
    ("POST", "/api/wizard/complete"),
    ("GET", "/api/hardware"),
    ("GET", "/api/interview"),
    ("POST", "/api/interview/answer"),
    ("POST", "/api/interview/later"),
    ("GET", "/api/llm"),
    ("GET", "/api/llm/detect"),
    ("POST", "/api/llm/check"),
    ("POST", "/api/llm/confirm"),
    ("POST", "/api/llm/models"),
    ("POST", "/api/llm/select"),
    ("POST", "/api/llm/test"),
]


@pytest.mark.trio
async def test_interview_later_over_http(ui: WebUI) -> None:
    async with _client(ui) as c:
        await _login(c, ui)
        assert (await c.get("/api/wizard")).json()["interview_later"] is False
        r = await c.post("/api/interview/later", json={})
        assert r.status_code == 200 and r.json()["interview_later"] is True
        status = (await c.get("/api/wizard")).json()
        assert (status["interview_later"], status["interview_complete"]) == (True, False)
        r = await c.post("/api/wizard/complete", json={})  # the engine is still needed
        assert r.json()["error"] == "llm_not_selected"


@pytest.mark.trio
@pytest.mark.parametrize(("method", "path"), WIZARD_ROUTES)
async def test_wizard_routes_need_login(ui: WebUI, method: str, path: str) -> None:
    async with _client(ui) as c:
        r = await c.request(method, path, json={} if method == "POST" else None)
    assert r.status_code == 401
    assert r.json() == {"error": "not_logged_in"}


@pytest.mark.trio
async def test_wizard_routes_without_service(settings_factory: Callable[..., OndaSettings]) -> None:
    web = WebUI(settings_factory(web_enabled=True), hasher=FAST)
    try:
        async with _client(web) as c:
            await _login(c, web)
            r = await c.get("/api/wizard")
        assert r.status_code == 503 and r.json()["error"] == "wizard_unavailable"
    finally:
        web.close()


@pytest.mark.trio
async def test_wizard_end_to_end_over_http(ui: WebUI, profile: ProfileStore) -> None:
    async with _client(ui) as c:
        await _login(c, ui)
        assert (await c.get("/api/wizard")).json()["interview_complete"] is False

        for qid, value in ANSWERS.items():
            r = await c.post("/api/interview/answer", json={"question_id": qid, "value": value})
            assert r.status_code == 200, r.text
        bad = await c.post("/api/interview/answer", json={"question_id": "tone", "value": "rude"})
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_answer"

        hw = (await c.get("/api/hardware")).json()
        assert set(hw) == {"ram_bytes", "cpu_model", "cpu_count"}

        servers = (await c.get("/api/llm/detect")).json()["servers"]
        assert servers[0] == {
            "backend": "ollama",
            "url": "http://127.0.0.1:11434",
            "reachable": True,
            "models": ["qwen2.5:3b"],
        }

        lan = (
            await c.post(
                "/api/llm/check",
                json={"backend": "openai_compat", "url": "http://gpu.lan:8080/v1", "lang": "it"},
            )
        ).json()
        assert lan["status"] == "needs_confirmation" and "gpu.lan" in lan["warning"]
        no = await c.post(
            "/api/llm/confirm",
            json={"backend": "openai_compat", "url": "http://gpu.lan:8080/v1", "lang": "it"},
        )
        assert no.status_code == 400 and no.json()["error"] == "not_accepted"

        sel = await c.post(
            "/api/llm/select",
            json={"backend": "ollama", "url": "http://127.0.0.1:11434", "model": "qwen2.5:3b"},
        )
        assert sel.status_code == 200 and sel.json()["effective"]["model"] == "qwen2.5:3b"

        test = (await c.post("/api/llm/test", json={"lang": "en"})).json()
        assert test["ok"] is True

        done = await c.post("/api/wizard/complete", json={})
        assert done.status_code == 200 and done.json()["completed"] is True
    assert profile.confirmed_llm_hosts() == {}  # nothing was confirmed


@pytest.mark.trio
async def test_wizard_posts_keep_the_csrf_checks(ui: WebUI) -> None:
    async with _client(ui) as c:
        await _login(c, ui)
        r = await c.post(
            "/api/llm/select",
            json={"backend": "ollama", "url": "http://127.0.0.1:11434", "model": "m"},
            headers={"origin": "http://evil.example"},
        )
        assert r.status_code == 403
        r = await c.post("/api/llm/test", content=b"lang=en", headers={"content-type": "text/plain"})
        assert r.status_code == 415


# ---- Pages ---------------------------------------------------------------------------------


@pytest.mark.trio
async def test_pages_are_served_with_security_headers(ui: WebUI) -> None:
    async with _client(ui) as c:
        index = await c.get("/")
        assert index.status_code == 200
        assert index.headers["content-type"].startswith("text/html")
        for name, ctype in STATIC_FILES.items():
            if name == "index.html":
                continue
            r = await c.get(f"/static/{name}")
            assert r.status_code == 200 and r.headers["content-type"] == ctype
            for k, v in SECURITY_HEADERS.items():
                assert r.headers[k] == v
        for bad in ("/static/index.html", "/static/nope.js", "/static/..%2Fapp.py", "/static/../app.py"):
            assert (await c.get(bad)).status_code == 404, bad


STATIC = load_static()


def test_pages_load_nothing_external() -> None:
    html = STATIC["index.html"].decode()
    css = STATIC["app.css"].decode()
    js = STATIC["app.js"].decode()
    # No resource from another origin.
    assert not re.search(r"""(src|href)\s*=\s*["']?(https?:)?//""", html, re.I)
    assert "url(" not in css and "@import" not in css
    assert not re.search(r"https?://", js)
    assert not re.search(r"https?://", css)
    # Nothing the CSP would block: no inline script, handler or style.
    assert re.findall(r"<script\b[^>]*>", html) == ['<script src="/static/app.js" defer>']
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    assert not re.search(r"\sstyle\s*=", html, re.I)
    assert "<style" not in html
    # Server and user text is inserted as text, never as HTML.
    assert "innerHTML" not in js and "outerHTML" not in js and "insertAdjacentHTML" not in js


def test_i18n_is_complete() -> None:
    texts = json.loads(STATIC["i18n.json"])
    assert set(texts) == {"it", "en"}
    assert set(texts["it"]) == set(texts["en"])
    assert all(v.strip() for lang in texts.values() for v in lang.values())

    html = STATIC["index.html"].decode()
    js = STATIC["app.js"].decode()
    used = set(re.findall(r'data-i18n="([^"]+)"', html))
    literal = set(re.findall(r"""\bt\(\s*"([a-z0-9_.]+)\"""", js))
    used |= {k for k in literal if not k.endswith(("_", "."))}  # prefixes: "llm.tier_" + tier
    used |= {f"llm.server_{b}" for b in ("ollama", "openai_compat")}
    used |= {f"llm.tier_{t}" for t in ("loopback", "lan", "public")}
    missing = used - set(texts["en"])
    assert not missing, missing


def test_every_api_error_has_a_message() -> None:
    texts = json.loads(STATIC["i18n.json"])["it"]
    codes = {
        "bad_setup_code",
        "too_many_attempts",
        "bad_password",
        "invalid_answer",
        "bad_url",
        "bad_model",
        "needs_confirmation",
        "blocked",
        "interview_incomplete",
        "llm_not_selected",
        "not_logged_in",
    }
    codes |= {f"password_{r}" for r in ("too_short", "too_long", "common", "node_name", "invalid")}
    assert {f"err.{c}" for c in codes} <= set(texts)


def test_warnings_exist_in_both_languages() -> None:
    for tier in ("lan", "public"):
        assert set(WARNINGS[tier]) == {"it", "en"}
        for text in WARNINGS[tier].values():
            assert "{host}" in text
    assert warning_text("lan", "h", "de") == WARNINGS["lan"]["en"].format(host="h")


@pytest.mark.trio
async def test_unresolvable_name_is_public_not_an_error(
    tmp_path: Path, profile: ProfileStore
) -> None:
    # classify_host treats a resolver failure (OSError) as "public"; malformed
    # names (IDNA, empty labels) are refused earlier as bad_url.
    svc = make_service(plain_settings(tmp_path), profile)
    r = await svc.check("openai_compat", "http://typo-host.example:8080/v1", "it")
    assert (r["tier"], r["status"], r["reason"]) == ("public", "blocked", "remote_disabled")
    mdns = await svc.check("openai_compat", "http://box.local:8080/v1", "it")
    assert (mdns["tier"], mdns["status"]) == ("lan", "needs_confirmation")


@pytest.mark.trio
async def test_concurrent_selects_leave_a_consistent_file(
    tmp_path: Path, profile: ProfileStore
) -> None:
    import trio

    seen: list[OndaSettings] = []
    svc = make_service(plain_settings(tmp_path), profile, seen=seen)
    models = [f"m{i}" for i in range(8)]
    async with trio.open_nursery() as nursery:
        for m in models:
            nursery.start_soon(svc.select, "ollama", "http://127.0.0.1:11434", m)
    on_disk = wizard_config.load(svc.path)
    assert on_disk == svc.config  # the file matches the last change in memory
    assert on_disk.llm["ollama_model"] in models
    assert seen[-1].ollama_model == on_disk.llm["ollama_model"]  # node got the final one
    assert not svc.path.with_name(svc.path.name + ".tmp").exists()


@pytest.mark.trio
async def test_a_test_result_does_not_mark_a_newer_choice(
    tmp_path: Path, profile: ProfileStore
) -> None:
    svc = make_service(plain_settings(tmp_path), profile)
    await svc.select("ollama", "http://127.0.0.1:11434", "a")

    class SlowSwitch(LLMBackend):
        async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
            await svc.select("ollama", "http://127.0.0.1:11434", "b")  # changed mid-test
            return "ok"

    svc._backend_factory = lambda _s, **_kw: SlowSwitch()
    r = await svc.test("en")
    assert r["ok"] is True
    assert svc.status()["llm_tested"] is False  # "b" was never tested


@pytest.mark.trio
async def test_name_rejected_by_the_resolver_is_a_bad_url(
    tmp_path: Path, profile: ProfileStore
) -> None:
    # Malformed names _parse does not catch: an error for the form, never a
    # crash, and never "needs_confirmation" (there is nothing to confirm).
    svc = make_service(plain_settings(tmp_path), profile)
    url = "http://x!.local:8080/v1"
    for call in (
        svc.check("openai_compat", url, "it"),
        svc.confirm("openai_compat", url, "it", True),
        svc.models("openai_compat", url),
        svc.select("openai_compat", url, "m"),
    ):
        with pytest.raises(WizardError) as ei:
            await call
        assert ei.value.code == "bad_url"
    assert profile.confirmed_llm_hosts() == {}
