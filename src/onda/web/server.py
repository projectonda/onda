"""`WebUI`: the web UI served inside the node's trio nursery (v0.3).

Hypercorn's trio worker runs the Starlette app in the same event loop as
libp2p and the IPC server (decision and evidence: docs/v0.3-spike.md, §3),
so a handler can call node code directly with no thread or loop bridge.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, cast

import trio
from argon2 import PasswordHasher
from hypercorn.config import Config
from hypercorn.trio import serve
from hypercorn.typing import ASGIFramework

from ..config import OndaSettings
from ..log import get_logger
from ..pigeon import PigeonService
from .app import WebContext, build_app
from .auth import Authenticator, AuthStore, LoginThrottle, format_setup_code
from .chat import ChatService
from .memory import MemoryService
from .wizard import WizardService

log = get_logger(__name__)


def bind_address(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class WebUI:
    def __init__(
        self,
        settings: OndaSettings,
        *,
        hasher: PasswordHasher | None = None,
        clock: Callable[[], float] = time.time,
        wizard: WizardService | None = None,
        chat: ChatService | None = None,
        memory: MemoryService | None = None,
        pigeon: PigeonService | None = None,
    ) -> None:
        self.settings = settings
        self.wizard = wizard
        self.chat = chat
        self.memory = memory
        self.pigeon = pigeon
        self.store = AuthStore(settings.auth_path)
        self.auth = Authenticator(self.store, node_name=settings.name, hasher=hasher, clock=clock)
        self.throttle = LoginThrottle()
        self.app = build_app(
            WebContext(
                auth=self.auth,
                throttle=self.throttle,
                node_name=settings.name,
                session_ttl_s=settings.web_session_ttl_s,
                session_idle_s=settings.web_session_idle_s,
                clock=clock,
                wizard=wizard,
                chat=chat,
                memory=memory,
                pigeon=pigeon,
                web_host=settings.web_host,
                web_port=settings.web_port,
            ),
            allowed_hosts=frozenset(h.strip().rstrip(".").lower() for h in settings.web_allowed_hosts),
        )

    def setup_code(self) -> str | None:
        """The pending setup code, formatted (`ABCD-EFGH`); None once set up."""

        code = self.store.ensure_setup_code()
        return None if code is None else format_setup_code(code)

    # task_status is typed Any: the trio-typing stubs pulled in by py-libp2p
    # shadow trio's own annotations and lack `trio.TaskStatus`.
    async def serve(self, *, task_status: Any = trio.TASK_STATUS_IGNORED) -> None:
        pending = self.store.ensure_setup_code() is not None
        config = Config()
        config.bind = [bind_address(self.settings.web_host, self.settings.web_port)]
        config.include_server_header = False
        config.accesslog = None
        log.info(
            "web.listening",
            bind=config.bind[0],
            setup_pending=pending,
            # The code itself is never logged (journald is readable by the
            # adm group); this says where to get it.
            hint="run `onda setup-code` to get the setup code" if pending else None,
        )
        # Starlette and hypercorn describe the same ASGI callable with
        # different (structurally incompatible) type aliases.
        await serve(cast(ASGIFramework, self.app), config, task_status=task_status)

    def close(self) -> None:
        self.store.close()
        if self.memory is not None:
            self.memory.close()
        if self.pigeon is not None:
            self.pigeon.close()


__all__ = ["WebUI", "bind_address"]
