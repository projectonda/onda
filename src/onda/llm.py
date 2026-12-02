"""LLM client: Ollama for production, deterministic echo for tests.

v0.3 adds `openai_compat` (any OpenAI-compatible server) and the endpoint
guard from `llm_guard.py`: always on for `openai_compat`, on for Ollama
only when `enforce_local_llm` is set.

The `echo` backend is gated behind `OndaSettings.llm_backend = 'echo'` and
exists so CI and integration tests can run end-to-end without requiring a
real Ollama process. It is the canonical example of the ADD-ONLY discipline:
both backends ship, neither is ever ripped out, and consumers pick via flag.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Any

import anyio
import httpx

from .config import OndaSettings
from .llm_guard import (
    ConfirmationsProvider,
    EndpointDecision,
    Resolver,
    check_llm_endpoint,
    system_resolve,
)
from .log import get_logger
from .memory import MemoryStore

log = get_logger(__name__)


# ---- System prompt template ----------------------------------------------
#
# Kept here (not in a separate file) so the reference implementation reads
# top-to-bottom without jumping between assets. Adjust freely; the only
# invariant is that we tell the model it's a personal AI answering on behalf
# of someone, and that the memory fragments are private context.

_SYSTEM_PROMPT_TEMPLATE = """\
Sei un'AI personale che opera su un nodo della rete Onda. Stai rispondendo
per conto di {owner_name} a un'altra AI personale che ha posto una domanda.

Contesto privato del tuo nodo (non rivelarlo letteralmente; usalo come
conoscenza di fondo per costruire una risposta naturale):
{memory}

Rispondi in modo conciso, accurato e utile. Se la domanda esula dal tuo
contesto, dichiaralo apertamente invece di inventare.
"""


def build_prompt(
    *, owner_name: str, memory: MemoryStore, settings: OndaSettings
) -> str:
    mem_text = memory.context_for_prompt(settings.memory_max_chars).strip()
    if not mem_text:
        mem_text = "(nessun frammento di memoria)"
    return _SYSTEM_PROMPT_TEMPLATE.format(owner_name=owner_name, memory=mem_text)


# ---- Backend interface ----------------------------------------------------


class LLMBackend(ABC):
    @abstractmethod
    async def complete(self, *, system: str, user: str, max_tokens: int) -> str: ...


class EchoBackend(LLMBackend):
    """Deterministic stub. Returns a string that lets a test assert that the
    request, the system prompt, and the prompt all flowed through.
    """

    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        # Tag with a marker test code can match on without being noisy.
        return f"[echo from system_chars={len(system)}] {user}"


class LLMResponseError(Exception):
    """The LLM server answered, but not with something we can use."""


def _no_confirmations() -> dict[str, str]:
    return {}


async def _guard(
    url: str,
    settings: OndaSettings,
    confirmations: ConfirmationsProvider,
    resolve: Resolver,
) -> EndpointDecision:
    # DNS resolution blocks: run it in a worker thread (anyio works under
    # both trio, the daemon, and asyncio, `complete_sync`).
    def _check() -> EndpointDecision:
        return check_llm_endpoint(
            url,
            allow_remote=settings.allow_remote_llm,
            confirmations=confirmations(),
            resolve=resolve,
        )

    return await anyio.to_thread.run_sync(_check)


class OllamaBackend(LLMBackend):
    def __init__(
        self,
        settings: OndaSettings,
        *,
        confirmations: ConfirmationsProvider = _no_confirmations,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = system_resolve,
    ) -> None:
        self._settings = settings
        # v0.3 keyword-only extras; v0.2 callers pass only `settings`.
        self._confirmations = confirmations
        self._transport = transport
        self._resolve = resolve

    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        if self._settings.enforce_local_llm:
            await _guard(
                self._settings.ollama_url, self._settings, self._confirmations, self._resolve
            )
        # Ollama's /api/chat is the closest analog to OpenAI-style chat
        # completion. We keep it stateless: every request carries the full
        # system+user pair, so there's no server-side conversation state to
        # leak between peers.
        url = f"{self._settings.ollama_url.rstrip('/')}/api/chat"
        payload: dict[str, Any] = {
            "model": self._settings.ollama_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {"num_predict": max_tokens},
        }
        timeout = self._settings.llm_timeout_s
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            log.debug("ollama.request", model=self._settings.ollama_model)
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        # Ollama returns {"message": {"role": "assistant", "content": "..."}}
        msg = data.get("message") or {}
        return str(msg.get("content", "")).strip()


class OpenAICompatBackend(LLMBackend):
    """Any server exposing OpenAI's `POST /chat/completions` (v0.3).

    llama.cpp server, vLLM, LocalAI, LM Studio... The endpoint guard always
    applies: only loopback works without a confirmation.
    """

    def __init__(
        self,
        settings: OndaSettings,
        *,
        confirmations: ConfirmationsProvider = _no_confirmations,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = system_resolve,
    ) -> None:
        self._settings = settings
        self._confirmations = confirmations
        self._transport = transport
        self._resolve = resolve

    async def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        decision = await _guard(
            self._settings.openai_compat_url, self._settings, self._confirmations, self._resolve
        )
        url = f"{self._settings.openai_compat_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "stream": False,
        }
        if self._settings.openai_compat_model:
            payload["model"] = self._settings.openai_compat_model
        headers: dict[str, str] = {}
        if self._settings.openai_compat_api_key is not None:
            key = self._settings.openai_compat_api_key.get_secret_value()
            headers["Authorization"] = f"Bearer {key}"

        # follow_redirects=False: a local server must not be able to bounce
        # the request (and the prompt) to another host past the guard.
        async with httpx.AsyncClient(
            timeout=self._settings.llm_timeout_s,
            transport=self._transport,
            follow_redirects=False,
        ) as client:
            log.debug("openai_compat.request", host=decision.host, tier=decision.tier)
            resp = await client.post(url, json=payload, headers=headers)
        if resp.is_redirect:
            raise LLMResponseError(f"redirect refused (HTTP {resp.status_code})")
        resp.raise_for_status()
        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMResponseError(f"unexpected response shape: {exc!r}") from exc
        return str(content or "").strip()


def make_backend(
    settings: OndaSettings,
    *,
    confirmations: ConfirmationsProvider = _no_confirmations,
) -> LLMBackend:
    if settings.llm_backend == "echo":
        return EchoBackend()
    if settings.llm_backend == "openai_compat":
        return OpenAICompatBackend(settings, confirmations=confirmations)
    return OllamaBackend(settings, confirmations=confirmations)


def preflight_endpoint(
    settings: OndaSettings,
    *,
    confirmations: ConfirmationsProvider = _no_confirmations,
    resolve: Resolver = system_resolve,
) -> EndpointDecision | None:
    """Startup check of the configured endpoint (raises LLMEndpointBlocked).

    Returns None when no guard applies (echo backend, or Ollama without
    `enforce_local_llm`).
    """

    if settings.llm_backend == "openai_compat":
        url = settings.openai_compat_url
    elif settings.llm_backend == "ollama" and settings.enforce_local_llm:
        url = settings.ollama_url
    else:
        return None
    return check_llm_endpoint(
        url,
        allow_remote=settings.allow_remote_llm,
        confirmations=confirmations(),
        resolve=resolve,
    )


# Convenience for callers that don't want their own event loop machinery.
def complete_sync(backend: LLMBackend, *, system: str, user: str, max_tokens: int) -> str:
    return asyncio.run(backend.complete(system=system, user=user, max_tokens=max_tokens))
