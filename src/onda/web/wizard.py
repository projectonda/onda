"""First-boot wizard logic behind the web UI (v0.3, M2 web part 2).

Independent of Starlette so it can be tested directly. Steps (the UI walks
them in this order, after the setup code and the password):

  1. interview      the 8 questions of `interview.py`
  2. LLM engine     detect local servers, or type a URL; non-loopback
                    endpoints need the owner's explicit confirmation of a
                    warning, stored word for word (`confirm_remote_llm`)
  3. test           one short question to the chosen engine, timed
  4. summary        `complete()` marks the wizard done

Hardware: only RAM and CPU are shown (decision D3); no model is
recommended until the N150 benchmark exists.

Detection only probes the two loopback defaults (Ollama on 11434,
llama.cpp's server on 8080): the wizard never scans the network. Probes
send no prompt and follow no redirect.
"""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Literal

import anyio
import httpx

from .. import wizard_config
from ..config import OndaSettings
from ..interview import QUESTIONS, Interview, InterviewError
from ..llm import LLMBackend, make_backend
from ..llm_guard import (
    LLMEndpointBlocked,
    LLMHostMalformed,
    Resolver,
    check_llm_endpoint,
    classify_host,
    normalize_host,
    system_resolve,
)
from ..log import get_logger
from ..profile import ProfileStore
from ..wizard_config import WizardConfigError

log = get_logger(__name__)

Backend = Literal["ollama", "openai_compat"]
BACKENDS: tuple[str, ...] = ("ollama", "openai_compat")
LANGS: tuple[str, ...] = ("it", "en")

# The URL and model settings of each backend.
BACKEND_KEYS: dict[str, tuple[str, str]] = {
    "ollama": ("ollama_url", "ollama_model"),
    "openai_compat": ("openai_compat_url", "openai_compat_model"),
}
# How to name a fixed setting to the owner: the `onda start` flag, if there is
# one, and the variable. The node only knows that a value was set at startup,
# not by which of the two.
FIXED_BY: dict[str, str] = {
    "llm_backend": "--llm-backend / ONDA_LLM_BACKEND",
    "ollama_url": "ONDA_OLLAMA_URL",
    "ollama_model": "--ollama-model / ONDA_OLLAMA_MODEL",
    "openai_compat_url": "ONDA_OPENAI_COMPAT_URL",
    "openai_compat_model": "ONDA_OPENAI_COMPAT_MODEL",
}

# Loopback defaults probed by `detect()`.
DETECT_TARGETS: tuple[tuple[Backend, str], ...] = (
    ("ollama", "http://127.0.0.1:11434"),
    ("openai_compat", "http://127.0.0.1:8080/v1"),
)
PROBE_TIMEOUT_S = 2.0
MAX_PROBE_BYTES = 1024 * 1024  # a model list is a few KB; refuse a huge reply
MAX_URL_LEN = 500
MAX_MODEL_LEN = 200
MAX_MODELS = 50

TEST_SYSTEM = "You are a helpful assistant. Answer in one short sentence."
TEST_PROMPT = {
    "it": "Ciao! Rispondi con una frase breve: sei pronto?",
    "en": "Hello! Answer with one short sentence: are you ready?",
}
TEST_MAX_TOKENS = 64
TEST_ANSWER_MAX_CHARS = 500

# The exact text the owner confirms; stored verbatim with the confirmation.
# {host} is the normalized host name.
WARNINGS: dict[str, dict[str, str]] = {
    "lan": {
        "it": (
            "Onda invierà a {host}, un altro dispositivo della tua rete di casa, "
            "le domande che riceve e i frammenti della tua memoria che servono a "
            "rispondere. I dati restano in casa, ma chi controlla quel dispositivo "
            "può leggerli. Continua solo se il dispositivo è tuo o di qualcuno di "
            "cui ti fidi."
        ),
        "en": (
            "Onda will send to {host}, another device on your home network, the "
            "questions it receives and the parts of your memory needed to answer "
            "them. The data stays at home, but whoever controls that device can "
            "read it. Continue only if the device is yours or belongs to someone "
            "you trust."
        ),
    },
    "public": {
        "it": (
            "Onda invierà a {host}, un server su Internet fuori da casa tua, le "
            "domande che riceve e i frammenti della tua memoria che servono a "
            "rispondere. Chi gestisce quel server potrà leggerli e conservarli, e "
            "il percorso passa per reti che non controlli. Continua solo se sai chi "
            "gestisce il server e accetti che i tuoi dati escano di casa."
        ),
        "en": (
            "Onda will send to {host}, a server on the Internet outside your home, "
            "the questions it receives and the parts of your memory needed to "
            "answer them. Whoever runs that server can read and keep them, and the "
            "traffic crosses networks you do not control. Continue only if you "
            "know who runs the server and accept that your data leaves your home."
        ),
    },
}


class WizardError(Exception):
    """A request the wizard refuses; `code` is stable, for the UI."""

    def __init__(self, code: str, message: str = "", **extra: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.extra = extra


def warning_text(tier: str, host: str, lang: str) -> str:
    return WARNINGS[tier][lang if lang in LANGS else "en"].format(host=host)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---- Hardware (D3: RAM and CPU only) -----------------------------------------------


def _ram_bytes() -> int | None:
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None
    return pages * page_size if pages > 0 and page_size > 0 else None


def _cpu_model() -> str | None:
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip() or None
    except OSError:
        pass
    return platform.processor() or None


def hardware() -> dict[str, Any]:
    return {"ram_bytes": _ram_bytes(), "cpu_model": _cpu_model(), "cpu_count": os.cpu_count()}


# ---- Probing local servers ----------------------------------------------------------


def _models_from(backend: str, data: Any) -> list[str]:
    if not isinstance(data, dict):
        return []
    items = data.get("models") if backend == "ollama" else data.get("data")
    if not isinstance(items, list):
        return []
    key = "name" if backend == "ollama" else "id"
    names = [str(m[key]) for m in items if isinstance(m, dict) and isinstance(m.get(key), str)]
    return [n[:MAX_MODEL_LEN] for n in names[:MAX_MODELS]]


async def probe(
    backend: str, url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """List the models a server offers. Sends no prompt, follows no redirect.

    The reply is read in chunks and abandoned past MAX_PROBE_BYTES, whatever
    its Content-Length says (a chunked reply has none).
    """

    path = "/api/tags" if backend == "ollama" else "/models"
    result: dict[str, Any] = {"backend": backend, "url": url, "reachable": False, "models": []}
    try:
        async with (
            httpx.AsyncClient(
                timeout=PROBE_TIMEOUT_S, transport=transport, follow_redirects=False
            ) as client,
            client.stream("GET", url.rstrip("/") + path) as resp,
        ):
            if resp.status_code != 200:
                return result
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_PROBE_BYTES:
                    log.info("wizard.probe_reply_too_large", backend=backend)
                    return result
        result["reachable"] = True
        result["models"] = _models_from(backend, json.loads(bytes(body)))
    except (httpx.HTTPError, ValueError):
        pass
    return result


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


# ---- The service --------------------------------------------------------------------


class WizardService:
    """State and actions of the first-boot wizard.

    `base_settings` is the object built from CLI + environment: its
    `model_fields_set` decides which wizard choices apply (D5). Every
    change of the LLM choice is reported through `on_settings`, so the node
    swaps its LLM backend without a restart.
    """

    def __init__(
        self,
        base_settings: OndaSettings,
        *,
        profile: ProfileStore,
        interview: Interview,
        on_settings: Callable[[OndaSettings], None] = lambda _s: None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = system_resolve,
        backend_factory: Callable[..., LLMBackend] = make_backend,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_settings = base_settings
        self.profile = profile
        self.interview = interview
        self.path = wizard_config.config_path(base_settings)
        self.config = wizard_config.load(self.path)
        self._on_settings = on_settings
        self._transport = transport
        self._resolve = resolve
        self._backend_factory = backend_factory
        self._clock = clock
        # Serializes every change + save of wizard.json (two tabs, a double
        # click): saves run in worker threads and share the same temp file.
        self._config_lock = anyio.Lock()

    @property
    def settings(self) -> OndaSettings:
        return wizard_config.apply(self.base_settings, self.config)

    # ---- Status ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        return {
            "interview_complete": self.interview.next() is None,
            "interview_later": self.config.interview_later_at is not None,
            "llm_selected": self._llm_selected(),
            "llm_tested": self.config.llm_tested_at is not None,
            "completed": self.config.completed_at is not None,
            "completed_at": self.config.completed_at,
        }

    def _llm_selected(self) -> bool:
        # A backend fixed at startup that the wizard does not offer (echo)
        # leaves nothing to choose: do not keep the owner on that step.
        fixed_other = (
            "llm_backend" in wizard_config.locked_keys(self.base_settings)
            and self.base_settings.llm_backend not in BACKENDS
        )
        return bool(self.config.llm) or fixed_other

    def hardware(self) -> dict[str, Any]:
        return hardware()

    # ---- Interview ---------------------------------------------------------

    def interview_state(self) -> dict[str, Any]:
        return {**self.interview.state(), "total": len(QUESTIONS)}

    def answer(self, question_id: Any, value: Any) -> dict[str, Any]:
        if not isinstance(question_id, str):
            raise WizardError("bad_question")
        try:
            self.interview.answer(question_id, value)
        except InterviewError as exc:
            raise WizardError("invalid_answer", str(exc)) from None
        return self.interview_state()

    # ---- LLM -----------------------------------------------------------------

    def llm_choices(self) -> dict[str, dict[str, Any]]:
        """What the owner can still choose, per backend.

        `allowed`: choosing this backend would take effect. `url` / `model`:
        the value fixed at startup, or None when it is free. The page offers
        only what has an effect.
        """

        base = self.base_settings
        locked = wizard_config.locked_keys(base)
        return {
            backend: {
                "allowed": "llm_backend" not in locked or base.llm_backend == backend,
                "url": getattr(base, url_key) if url_key in locked else None,
                "model": getattr(base, model_key) if model_key in locked else None,
            }
            for backend, (url_key, model_key) in BACKEND_KEYS.items()
        }

    def llm_state(self) -> dict[str, Any]:
        s = self.settings
        url = s.openai_compat_url if s.llm_backend == "openai_compat" else s.ollama_url
        model = s.openai_compat_model if s.llm_backend == "openai_compat" else s.ollama_model
        locked = sorted(wizard_config.locked_keys(self.base_settings))
        choices = self.llm_choices()
        allowed = [c for c in choices.values() if c["allowed"]]
        in_use = {"llm_backend", *BACKEND_KEYS.get(s.llm_backend, ())}
        return {
            "effective": {"backend": s.llm_backend, "url": url, "model": model},
            "saved": dict(self.config.llm),
            "locked": locked,
            "locked_by": [FIXED_BY[k] for k in locked],
            # Only what fixes the engine in use, for the menu of the chat.
            "in_use_locked_by": [FIXED_BY[k] for k in locked if k in in_use],
            "choices": choices,
            "can_change": len(allowed) > 1
            or any(c["url"] is None or c["model"] is None for c in allowed),
            "allow_remote": s.allow_remote_llm,
            "tested_at": self.config.llm_tested_at,
        }

    async def detect(self) -> list[dict[str, Any]]:
        results = []
        for backend, url in DETECT_TARGETS:
            results.append(await probe(backend, url, transport=self._transport))
        return results

    @staticmethod
    def _parse(backend: Any, url: Any) -> tuple[str, str]:
        if backend not in BACKENDS:
            raise WizardError("bad_backend")
        if not isinstance(url, str) or not url.strip() or len(url) > MAX_URL_LEN:
            raise WizardError("bad_url")
        url = url.strip()
        try:
            parsed = httpx.URL(url)
            host = normalize_host(parsed.host)
            if host and not _is_ip(host):
                host.encode("idna")  # empty or over-long labels ("a..b") fail here
        except (httpx.InvalidURL, ValueError):  # IDNAError / UnicodeError are ValueErrors
            raise WizardError("bad_url") from None
        if parsed.scheme not in ("http", "https") or not host:
            raise WizardError("bad_url")
        if parsed.userinfo:  # credentials in the URL would end up in wizard.json
            raise WizardError("bad_url")
        return str(backend), url

    async def check(self, backend: Any, url: Any, lang: Any = "en") -> dict[str, Any]:
        """Classify an endpoint: ok, needs_confirmation (with the warning), blocked."""

        backend, url = self._parse(backend, url)
        host = normalize_host(httpx.URL(url).host)
        try:
            tier = await anyio.to_thread.run_sync(
                lambda: classify_host(host, resolve=self._resolve)
            )
        except LLMHostMalformed:  # what _parse lets through, e.g. rejected by the resolver
            raise WizardError("bad_url") from None
        out: dict[str, Any] = {"backend": backend, "url": url, "host": host, "tier": tier}
        try:
            await self._guard(url)
        except LLMEndpointBlocked:
            if tier == "public" and not self.settings.allow_remote_llm:
                out.update(status="blocked", reason="remote_disabled")
            else:
                out.update(
                    status="needs_confirmation",
                    warning=warning_text(tier, host, lang if isinstance(lang, str) else "en"),
                )
            return out
        out["status"] = "ok"
        return out

    async def confirm(self, backend: Any, url: Any, lang: Any, accept: Any) -> dict[str, Any]:
        """Store the owner's confirmation with the exact warning they were shown.

        The text is rebuilt here from (tier, host, lang), never taken from the
        request, so what is stored is what the server showed.
        """

        if accept is not True:
            raise WizardError("not_accepted")
        result = await self.check(backend, url, lang)
        if result["status"] == "blocked":
            raise WizardError("blocked", reason=result["reason"])
        if result["status"] == "needs_confirmation":
            self.profile.confirm_remote_llm(result["host"], result["tier"], result["warning"])
            log.info("wizard.llm_confirmed", host=result["host"], tier=result["tier"])
        return await self.check(backend, url, lang)

    async def _guard(self, url: str) -> None:
        s = self.settings
        confirmations = self.profile.confirmed_llm_hosts()
        try:
            await anyio.to_thread.run_sync(
                lambda: check_llm_endpoint(
                    url,
                    allow_remote=s.allow_remote_llm,
                    confirmations=confirmations,
                    resolve=self._resolve,
                )
            )
        except LLMHostMalformed:  # not "needs_confirmation": nothing to confirm
            raise WizardError("bad_url") from None

    async def models(self, backend: Any, url: Any) -> dict[str, Any]:
        """Models offered by an endpoint the guard allows (probing is a request too)."""

        backend, url = self._parse(backend, url)
        try:
            await self._guard(url)
        except LLMEndpointBlocked:
            raise WizardError("needs_confirmation") from None
        return await probe(backend, url, transport=self._transport)

    async def select(self, backend: Any, url: Any, model: Any) -> dict[str, Any]:
        backend, url = self._parse(backend, url)
        if not isinstance(model, str) or len(model) > MAX_MODEL_LEN:
            raise WizardError("bad_model")
        model = model.strip()
        if backend == "ollama" and not model:
            raise WizardError("bad_model")  # Ollama needs a model name
        try:
            await self._guard(url)
        except LLMEndpointBlocked:
            raise WizardError("needs_confirmation") from None
        url_key, model_key = (
            ("ollama_url", "ollama_model") if backend == "ollama"
            else ("openai_compat_url", "openai_compat_model")
        )
        try:
            values = wizard_config.validate_llm_values(
                {"llm_backend": backend, url_key: url, model_key: model}
            )
        except WizardConfigError as exc:
            raise WizardError("bad_value", str(exc)) from None
        async with self._config_lock:
            # A new engine only resets its test; the rest of the file stays.
            self.config = replace(self.config, llm=values, llm_tested_at=None)
            await self._save()
            self._on_settings(self.settings)
        log.info("wizard.llm_selected", backend=backend, model=model)
        return self.llm_state()

    async def test(self, lang: Any = "en") -> dict[str, Any]:
        """Ask the effective engine one short question; time it."""

        prompt = TEST_PROMPT.get(lang if isinstance(lang, str) else "", TEST_PROMPT["en"])
        tested_llm = dict(self.config.llm)
        backend = self._backend_factory(
            self.settings, confirmations=self.profile.confirmed_llm_hosts
        )
        started = self._clock()
        try:
            answer = await backend.complete(
                system=TEST_SYSTEM, user=prompt, max_tokens=TEST_MAX_TOKENS
            )
        except LLMEndpointBlocked:
            return {"ok": False, "error": "blocked"}
        except Exception as exc:  # the engine's failure is the test's result
            log.info("wizard.llm_test_failed", error=type(exc).__name__)
            return {"ok": False, "error": "llm_error", "detail": type(exc).__name__}
        seconds = round(self._clock() - started, 2)
        async with self._config_lock:
            # Mark the choice as tested only if it did not change meanwhile.
            if self.config.llm and self.config.llm == tested_llm:
                self.config.llm_tested_at = _now()
                await self._save()
        return {"ok": True, "seconds": seconds, "answer": answer[:TEST_ANSWER_MAX_CHARS]}

    async def _save(self) -> None:
        # fsync + rename: off the event loop, like the guard's DNS lookups.
        # Callers hold _config_lock.
        config = self.config
        await anyio.to_thread.run_sync(lambda: wizard_config.save(self.path, config))

    async def postpone_interview(self) -> dict[str, Any]:
        """The owner chose "later": go on without the (rest of the) interview.

        Answers already given stay; the page offers the questions again from
        the chat (decision 4b of docs/v0.3-installer.md).
        """

        async with self._config_lock:
            if self.config.interview_later_at is None:
                self.config.interview_later_at = _now()
                await self._save()
        return self.status()

    async def complete(self) -> dict[str, Any]:
        if self.interview.next() is not None and self.config.interview_later_at is None:
            raise WizardError("interview_incomplete")
        if not self._llm_selected():
            raise WizardError("llm_not_selected")
        async with self._config_lock:
            if self.config.completed_at is None:
                self.config.completed_at = _now()
                await self._save()
                log.info("wizard.completed")
        return self.status()


__all__ = [
    "BACKENDS",
    "DETECT_TARGETS",
    "WARNINGS",
    "WizardError",
    "WizardService",
    "hardware",
    "probe",
    "warning_text",
]
