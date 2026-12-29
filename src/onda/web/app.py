"""Starlette application for the web UI (v0.3, M2 web part 1: access).

JSON API only in this step; the wizard pages arrive with the next PR.

  GET  /api/status    setup_required / authenticated / node name (no login)
  POST /api/setup     {setup_code, password}: first access, then logged in
  POST /api/login     {password}
  POST /api/logout
  GET  /api/session   200 if logged in, 401 otherwise
  POST /api/password  {current_password, new_password} (logged in)
  POST /api/phone     {setup_code?}: address and QR code to go on from a phone

Wizard (part 2; logged in, only when the node passes a WizardService):

  GET  /api/wizard              step status
  POST /api/wizard/complete
  GET  /api/hardware            RAM and CPU
  GET  /api/interview           interview state (next question)
  POST /api/interview/answer    {question_id, value}
  POST /api/interview/later     go on without it; offered again from the chat
  GET  /api/llm                 effective / saved / locked LLM settings
  GET  /api/llm/detect          local servers on the loopback defaults
  POST /api/llm/check           {backend, url, lang}
  POST /api/llm/confirm         {backend, url, lang, accept: true}
  POST /api/llm/models          {backend, url}
  POST /api/llm/select          {backend, url, model}
  POST /api/llm/test            {lang}

Minimal chat (v0.3, before the installer; logged in, only when the node
passes a ChatService):

  GET  /api/chat                the conversation
  POST /api/chat                {message, lang}: the answer as NDJSON lines,
                                {"type": "delta"|"done"|"error", ...}
  POST /api/chat/reset          start a new conversation

Chat with memory (v0.3, M3; 503 when ONDA_WEB_MEMORY_ENABLED is off):

  GET  /api/chat/history        the conversations kept, latest first
  POST /api/chat/open           {id}: take one up again
  POST /api/chat/delete         {id, with_entries}
  POST /api/chat/delete-all     {with_entries}
  POST /api/chat/remember       {id}: this message of the owner is an entry
  POST /api/chat/project        {project}: an id, null (none) or "auto"

Projects and memory (v0.3, M3; logged in, only when the node passes a
MemoryService). Changes are POST with a JSON body:

  GET  /api/memory/projects                 the list
  POST /api/memory/projects                 {name, description}
  GET  /api/memory/projects/ID              one, with its entries
  POST /api/memory/projects/ID              {name, description, status}
  POST /api/memory/projects/ID/delete       with its entries
  GET  /api/memory/about                    answers, entries, older notes
  POST /api/memory/entries                  {project_id, kind, content, url, outcome}
  POST /api/memory/entries/ID/correct       {content}
  POST /api/memory/entries/ID/move          {project_id}
  POST /api/memory/entries/ID/delete
  POST /api/memory/notes/ID/delete
  POST /api/memory/answers/QUESTION/delete

The Piccione (v0.3; logged in, 503 when ONDA_PIGEON_ENABLED is off):

  GET  /api/pigeon                        paired nodes, questions received and sent
  POST /api/pigeon/code                   {name}: a code to pair another node
  POST /api/pigeon/pair                   {name, code}: use the code of another node
  POST /api/pigeon/peers/remove           {did}: with its questions
  POST /api/pigeon/questions              {did, subject, problem}: send a question
  POST /api/pigeon/questions/ID/decide    {choice: yes|no|later}: sends nothing
  POST /api/pigeon/questions/ID/forget    delete one that was sent, here only
  POST /api/pigeon/questions/ID/preview   {text, outcome}: what would leave, to whom
  POST /api/pigeon/questions/ID/answer    {text, outcome, date, to}: as in the preview; sends
  POST /api/pigeon/answers/withdraw       {id}: no longer given; who has it is told

Pages: GET / (the single page) and GET /static/<file> for a fixed list of
files shipped in the package (no directory serving, no external resource).

Every response carries strict security headers. Requests are refused when
the Host header is not an IP literal, localhost or *.local (or a name in
`web_allowed_hosts`): this blocks DNS rebinding, where a web page on
another site resolves its own name to the box and reads the UI. Requests
that change state must be JSON and, if they carry an Origin, same-origin:
with SameSite=Strict cookies this closes cross-site request forgery.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import trio
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..local_install import Paths, owner_commands
from ..phone import page_url, qr_svg, with_setup_code
from ..pigeon import PigeonError, PigeonService
from .auth import (
    Authenticator,
    LoginThrottle,
    PasswordRejected,
    SetupError,
)
from .chat import ChatError, ChatService
from .chat_memory import MemoryChatService
from .memory import MemoryPageError, MemoryService
from .wizard import WizardError, WizardService

SESSION_COOKIE = "onda_session"
MAX_BODY_BYTES = 16 * 1024
# A chat message may be up to 8000 characters; JSON escaping can grow that
# several times (\uXXXX), so its body limit is larger.
CHAT_MAX_BODY_BYTES = 64 * 1024

SECURITY_HEADERS: dict[str, str] = {
    "content-security-policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}

_SAFE_METHODS = frozenset({"GET", "HEAD"})


# ---- Host / origin checks --------------------------------------------------------


def _split_host(host_header: str) -> str:
    """Host header without port, lower-case, no trailing dot ("" if malformed)."""

    h = host_header.strip()
    if h.startswith("["):  # [v6]:port
        end = h.find("]")
        return h[1:end].lower() if end > 0 else ""
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    elif h.count(":") > 1:  # bare IPv6 without brackets: not valid in Host
        return ""
    return h.rstrip(".").lower()


def host_allowed(host_header: str, extra: frozenset[str] = frozenset()) -> bool:
    name = _split_host(host_header)
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if name == "localhost" or name.endswith(".localhost") or name.endswith(".local"):
        return True
    return name in extra


def same_origin(origin: str, host_header: str) -> bool:
    if origin == "null":
        return False
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    return parts.netloc.lower() == host_header.strip().lower()


class SecurityMiddleware:
    """Host check, CSRF checks and security headers (pure ASGI)."""

    def __init__(self, app: ASGIApp, *, allowed_hosts: frozenset[str]) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host = headers.get("host", "")
        path: str = scope.get("path", "")
        refusal: tuple[int, str] | None = None
        if not host_allowed(host, self.allowed_hosts):
            refusal = (400, "bad_host")
        elif scope["method"] not in _SAFE_METHODS:
            ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            origin = headers.get("origin")
            if ctype != "application/json":
                refusal = (415, "json_required")
            elif origin is not None and not same_origin(origin, host) or headers.get("sec-fetch-site") == "cross-site":
                refusal = (403, "cross_origin")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                for k, v in SECURITY_HEADERS.items():
                    if k not in h:
                        h[k] = v
                if path.startswith("/api/"):
                    h["cache-control"] = "no-store"
            await send(message)

        if refusal is not None:
            status, code = refusal
            response = JSONResponse({"error": code}, status_code=status)
            await response(scope, receive, send_with_headers)
            return
        await self.app(scope, receive, send_with_headers)


# ---- Helpers -----------------------------------------------------------------------


class _BadRequest(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code


async def _read_json(request: Request, limit: int = MAX_BODY_BYTES) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > limit):
        raise _BadRequest(413, "body_too_large")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _BadRequest(413, "body_too_large")
    try:
        data = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise _BadRequest(400, "bad_json") from None
    if not isinstance(data, dict):
        raise _BadRequest(400, "bad_json")
    return data


def _error(status: int, code: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, **extra}, status_code=status)


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# As in takeSetupCode (app.js): what fits after "#setup=".
_SETUP_CODE = re.compile(r"[A-Za-z0-9-]{1,32}")


def _is_loopback(client: str) -> bool:
    try:
        ip = ipaddress.ip_address(client)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # a dual-stack socket shows 127.0.0.1 this way
    return ip.is_loopback


@dataclass
class WebContext:
    auth: Authenticator
    throttle: LoginThrottle
    node_name: str
    session_ttl_s: float
    session_idle_s: float
    clock: Callable[[], float] = time.time
    wizard: WizardService | None = None  # v0.3 part 2: None = wizard routes answer 503
    chat: ChatService | None = None  # v0.3 minimal chat: None = chat routes answer 503
    memory: MemoryService | None = None  # v0.3 M3: None = memory routes answer 503
    pigeon: PigeonService | None = None  # v0.3 Piccione: None = its routes answer 503
    web_host: str = "127.0.0.1"
    web_port: int = 7466


# Static files: a fixed list, read from the package at startup.
STATIC_FILES: dict[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "i18n.json": "application/json",
}


def load_static() -> dict[str, bytes]:
    root = resources.files("onda.web") / "static"
    return {name: (root / name).read_bytes() for name in STATIC_FILES}


Handler = Callable[[Request], Awaitable[Response]]


def build_app(ctx: WebContext, *, allowed_hosts: frozenset[str] = frozenset()) -> ASGIApp:
    store = ctx.auth.store
    commands = owner_commands(Paths(Path.home()))

    def logged_in(request: Request) -> bool:
        return store.check_session(
            request.cookies.get(SESSION_COOKIE), now=ctx.clock(), idle_s=ctx.session_idle_s
        )

    def with_session(response: Response, request: Request) -> Response:
        token = store.create_session(now=ctx.clock(), ttl_s=ctx.session_ttl_s)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=int(ctx.session_ttl_s),
            path="/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    def throttled(request: Request) -> JSONResponse | None:
        wait = ctx.throttle.retry_after(_client(request), ctx.clock())
        if wait > 0:
            seconds = math.ceil(wait)
            r = _error(429, "too_many_attempts", retry_after=seconds)
            r.headers["retry-after"] = str(seconds)
            return r
        return None

    def json_endpoint(fn: Handler) -> Handler:
        async def wrapped(request: Request) -> Response:
            try:
                return await fn(request)
            except _BadRequest as exc:
                return _error(exc.status, exc.code)

        return wrapped

    async def status(request: Request) -> Response:
        return JSONResponse(
            {
                "setup_required": ctx.auth.setup_required,
                "authenticated": logged_in(request),
                "node": ctx.node_name,
                "commands": commands,
            }
        )

    async def setup(request: Request) -> Response:
        if not ctx.auth.setup_required:
            return _error(409, "already_set_up")
        if (r := throttled(request)) is not None:
            return r
        data = await _read_json(request)
        try:
            await ctx.auth.complete_setup(data.get("setup_code"), data.get("password"))
        except SetupError as exc:
            if exc.code == "bad_setup_code":
                ctx.throttle.failure(_client(request), ctx.clock())
                return _error(403, exc.code)
            return _error(409, exc.code)
        except PasswordRejected as exc:
            return _error(400, "password_rejected", reason=exc.code)
        ctx.throttle.success(_client(request))
        return with_session(JSONResponse({"ok": True}, status_code=201), request)

    async def login(request: Request) -> Response:
        if ctx.auth.setup_required:
            return _error(409, "setup_required")
        if (r := throttled(request)) is not None:
            return r
        data = await _read_json(request)
        if not await ctx.auth.verify_password(data.get("password")):
            ctx.throttle.failure(_client(request), ctx.clock())
            return _error(401, "bad_password")
        ctx.throttle.success(_client(request))
        return with_session(JSONResponse({"ok": True}), request)

    async def logout(request: Request) -> Response:
        store.delete_session(request.cookies.get(SESSION_COOKIE))
        r = JSONResponse({"ok": True})
        r.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
        return r

    async def phone(request: Request) -> Response:
        pending = ctx.auth.setup_required
        if pending:
            # Nobody can be logged in yet: only for a browser on this computer.
            if not _is_loopback(_client(request)):
                return _error(403, "this_computer_only")
        elif not logged_in(request):
            return _error(401, "not_logged_in")
        data = await _read_json(request)
        url = page_url(ctx.web_host, ctx.web_port)
        if url is None:
            return JSONResponse({"url": None})
        # The page sends the setup code it already has. The server neither
        # checks nor supplies it: whoever asks learns nothing about the real
        # one, which only the installer and `onda setup-code` show.
        code = data.get("setup_code")
        if not (pending and isinstance(code, str) and _SETUP_CODE.fullmatch(code)):
            code = None
        return JSONResponse(
            {"url": url, "qr": qr_svg(with_setup_code(url, code)), "with_code": code is not None}
        )

    async def session(request: Request) -> Response:
        if not logged_in(request):
            return _error(401, "not_logged_in")
        return JSONResponse({"authenticated": True, "node": ctx.node_name})

    async def change_password(request: Request) -> Response:
        if not logged_in(request):
            return _error(401, "not_logged_in")
        if (r := throttled(request)) is not None:
            return r
        data = await _read_json(request)
        if not await ctx.auth.verify_password(data.get("current_password")):
            ctx.throttle.failure(_client(request), ctx.clock())
            return _error(401, "bad_password")
        try:
            await ctx.auth.set_password(data.get("new_password"))  # ends all sessions
        except PasswordRejected as exc:
            return _error(400, "password_rejected", reason=exc.code)
        return with_session(JSONResponse({"ok": True}), request)

    # ---- Wizard (part 2) ----------------------------------------------------

    WizardHandler = Callable[[WizardService, Request], Awaitable[Any]]

    def wizard_endpoint(fn: WizardHandler) -> Handler:
        async def wrapped(request: Request) -> Response:
            if not logged_in(request):
                return _error(401, "not_logged_in")
            if ctx.wizard is None:
                return _error(503, "wizard_unavailable")
            try:
                result = await fn(ctx.wizard, request)
            except _BadRequest as exc:
                return _error(exc.status, exc.code)
            except WizardError as exc:
                return _error(400, exc.code, message=str(exc), **exc.extra)
            return JSONResponse(result)

        return wrapped

    async def wizard_status(w: WizardService, _r: Request) -> Any:
        return w.status()

    async def wizard_complete(w: WizardService, _r: Request) -> Any:
        return await w.complete()

    async def hardware(w: WizardService, _r: Request) -> Any:
        return w.hardware()

    async def interview_state(w: WizardService, _r: Request) -> Any:
        return w.interview_state()

    async def interview_later(w: WizardService, _r: Request) -> Any:
        return await w.postpone_interview()

    async def interview_answer(w: WizardService, r: Request) -> Any:
        data = await _read_json(r)
        return w.answer(data.get("question_id"), data.get("value"))

    async def llm_state(w: WizardService, _r: Request) -> Any:
        return w.llm_state()

    async def llm_detect(w: WizardService, _r: Request) -> Any:
        return {"servers": await w.detect()}

    async def llm_check(w: WizardService, r: Request) -> Any:
        data = await _read_json(r)
        return await w.check(data.get("backend"), data.get("url"), data.get("lang"))

    async def llm_confirm(w: WizardService, r: Request) -> Any:
        data = await _read_json(r)
        return await w.confirm(
            data.get("backend"), data.get("url"), data.get("lang"), data.get("accept")
        )

    async def llm_models(w: WizardService, r: Request) -> Any:
        data = await _read_json(r)
        return await w.models(data.get("backend"), data.get("url"))

    async def llm_select(w: WizardService, r: Request) -> Any:
        data = await _read_json(r)
        return await w.select(data.get("backend"), data.get("url"), data.get("model"))

    async def llm_test(w: WizardService, r: Request) -> Any:
        data = await _read_json(r)
        return await w.test(data.get("lang"))

    # ---- Minimal chat ---------------------------------------------------------

    def chat_endpoint(fn: Callable[[ChatService, Request], Awaitable[Response]]) -> Handler:
        async def wrapped(request: Request) -> Response:
            if not logged_in(request):
                return _error(401, "not_logged_in")
            if ctx.chat is None:
                return _error(503, "chat_unavailable")
            try:
                return await fn(ctx.chat, request)
            except _BadRequest as exc:
                return _error(exc.status, exc.code)
            except ChatError as exc:
                return _error(exc.status, exc.code)

        return wrapped

    async def chat_state(c: ChatService, _r: Request) -> Response:
        return JSONResponse(await c.load())

    async def chat_reset(c: ChatService, _r: Request) -> Response:
        return JSONResponse(await c.new())

    async def chat_send(c: ChatService, r: Request) -> Response:
        data = await _read_json(r, CHAT_MAX_BODY_BYTES)
        turn = c.begin(data.get("message"), data.get("lang"), data.get("pasted"))

        async def lines() -> AsyncIterator[bytes]:
            async for event in turn.run():
                yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")

        # NDJSON, read by the page with fetch() and a stream reader.
        # x-accel-buffering: no tells a reverse proxy, if any, not to buffer.
        return StreamingResponse(
            lines(),
            media_type="application/x-ndjson",
            headers={"x-accel-buffering": "no"},
        )

    # ---- Chat with memory (M3) ----------------------------------------------------

    def saved_chat_route(
        path: str, method: str, fn: Callable[[MemoryChatService, dict[str, Any]], Awaitable[Any]]
    ) -> Route:
        async def endpoint(c: ChatService, request: Request) -> Response:
            if not isinstance(c, MemoryChatService):
                return _error(503, "memory_unavailable")
            return JSONResponse(await fn(c, {} if method == "GET" else await _read_json(request)))

        return Route("/api/chat" + path, chat_endpoint(endpoint), methods=[method])

    # ---- Projects and memory (M3) -----------------------------------------------

    def memory_route(
        path: str, method: str, fn: Callable[[MemoryService, dict[str, Any], dict[str, Any]], Any]
    ) -> Route:
        """`fn(service, path_params, body)` is blocking: it runs in a worker thread (#40)."""

        async def endpoint(request: Request) -> Response:
            if not logged_in(request):
                return _error(401, "not_logged_in")
            service = ctx.memory
            if service is None:
                return _error(503, "memory_unavailable")
            try:
                data = {} if method == "GET" else await _read_json(request)
                result = await trio.to_thread.run_sync(fn, service, request.path_params, data)
            except _BadRequest as exc:
                return _error(exc.status, exc.code)
            except MemoryPageError as exc:
                return _error(exc.status, exc.code)
            return JSONResponse(result)

        return Route("/api/memory" + path, endpoint, methods=[method])

    # ---- The Piccione -----------------------------------------------------------

    def pigeon_route(
        path: str,
        method: str,
        fn: Callable[[PigeonService, dict[str, Any], dict[str, Any]], Awaitable[Any]],
    ) -> Route:
        async def endpoint(request: Request) -> Response:
            if not logged_in(request):
                return _error(401, "not_logged_in")
            if ctx.pigeon is None:
                return _error(503, "pigeon_unavailable")
            try:
                data = {} if method == "GET" else await _read_json(request)
                return JSONResponse(await fn(ctx.pigeon, request.path_params, data))
            except (_BadRequest, PigeonError) as exc:
                return _error(exc.status, exc.code)

        return Route("/api/pigeon" + path, endpoint, methods=[method])

    # ---- Pages ----------------------------------------------------------------

    static = load_static()

    def static_response(name: str) -> Response:
        return Response(
            static[name],
            media_type=STATIC_FILES[name],
            headers={"cache-control": "no-cache"},
        )

    async def index(_request: Request) -> Response:
        return static_response("index.html")

    async def static_file(request: Request) -> Response:
        name = request.path_params["name"]
        if name not in static or name == "index.html":
            return _error(404, "not_found")
        return static_response(name)

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/static/{name}", static_file, methods=["GET"]),
        Route("/api/wizard", wizard_endpoint(wizard_status), methods=["GET"]),
        Route("/api/wizard/complete", wizard_endpoint(wizard_complete), methods=["POST"]),
        Route("/api/hardware", wizard_endpoint(hardware), methods=["GET"]),
        Route("/api/interview", wizard_endpoint(interview_state), methods=["GET"]),
        Route("/api/interview/answer", wizard_endpoint(interview_answer), methods=["POST"]),
        Route("/api/interview/later", wizard_endpoint(interview_later), methods=["POST"]),
        Route("/api/llm", wizard_endpoint(llm_state), methods=["GET"]),
        Route("/api/llm/detect", wizard_endpoint(llm_detect), methods=["GET"]),
        Route("/api/llm/check", wizard_endpoint(llm_check), methods=["POST"]),
        Route("/api/llm/confirm", wizard_endpoint(llm_confirm), methods=["POST"]),
        Route("/api/llm/models", wizard_endpoint(llm_models), methods=["POST"]),
        Route("/api/llm/select", wizard_endpoint(llm_select), methods=["POST"]),
        Route("/api/llm/test", wizard_endpoint(llm_test), methods=["POST"]),
        Route("/api/chat", chat_endpoint(chat_state), methods=["GET"]),
        Route("/api/chat", chat_endpoint(chat_send), methods=["POST"]),
        Route("/api/chat/reset", chat_endpoint(chat_reset), methods=["POST"]),
        saved_chat_route("/history", "GET", lambda c, _d: c.history()),
        saved_chat_route("/open", "POST", lambda c, d: c.open(d.get("id"))),
        saved_chat_route("/delete", "POST", lambda c, d: c.delete(d.get("id"), d.get("with_entries"))),
        saved_chat_route("/delete-all", "POST", lambda c, d: c.delete_all(d.get("with_entries"))),
        saved_chat_route("/remember", "POST", lambda c, d: c.remember(d.get("id"))),
        saved_chat_route("/project", "POST", lambda c, d: c.pin(d.get("project"))),
        memory_route("/projects", "GET", lambda m, _p, _d: m.projects()),
        memory_route("/projects", "POST", lambda m, _p, d: m.add_project(d)),
        memory_route("/projects/{id:int}", "GET", lambda m, p, _d: m.project(p["id"])),
        memory_route("/projects/{id:int}", "POST", lambda m, p, d: m.update_project(p["id"], d)),
        memory_route("/projects/{id:int}/delete", "POST", lambda m, p, _d: m.delete_project(p["id"])),
        memory_route("/about", "GET", lambda m, _p, _d: m.about()),
        memory_route("/entries", "POST", lambda m, _p, d: m.add_entry(d)),
        memory_route("/entries/{id:int}/correct", "POST", lambda m, p, d: m.correct_entry(p["id"], d)),
        memory_route("/entries/{id:int}/move", "POST", lambda m, p, d: m.move_entry(p["id"], d)),
        memory_route("/entries/{id:int}/delete", "POST", lambda m, p, _d: m.delete_entry(p["id"])),
        memory_route("/notes/{id:int}/delete", "POST", lambda m, p, _d: m.delete_note(p["id"])),
        memory_route("/answers/{id}/delete", "POST", lambda m, p, _d: m.delete_answer(p["id"])),
        pigeon_route("", "GET", lambda s, _p, _d: s.state()),
        pigeon_route("/code", "POST", lambda s, _p, d: s.new_code(d)),
        pigeon_route("/pair", "POST", lambda s, _p, d: s.pair(d)),
        pigeon_route("/peers/remove", "POST", lambda s, _p, d: s.remove_peer(d)),
        pigeon_route("/questions", "POST", lambda s, _p, d: s.ask(d)),
        pigeon_route("/questions/{id:int}/decide", "POST", lambda s, p, d: s.decide(p["id"], d)),
        pigeon_route("/questions/{id:int}/forget", "POST", lambda s, p, _d: s.forget_sent(p["id"])),
        pigeon_route("/questions/{id:int}/preview", "POST", lambda s, p, d: s.preview(p["id"], d)),
        pigeon_route("/questions/{id:int}/answer", "POST", lambda s, p, d: s.answer(p["id"], d)),
        pigeon_route("/answers/withdraw", "POST", lambda s, _p, d: s.withdraw(d)),
        Route("/api/status", json_endpoint(status), methods=["GET"]),
        Route("/api/setup", json_endpoint(setup), methods=["POST"]),
        Route("/api/login", json_endpoint(login), methods=["POST"]),
        Route("/api/logout", json_endpoint(logout), methods=["POST"]),
        Route("/api/session", json_endpoint(session), methods=["GET"]),
        Route("/api/password", json_endpoint(change_password), methods=["POST"]),
        Route("/api/phone", json_endpoint(phone), methods=["POST"]),
    ]
    app = Starlette(routes=routes)
    return SecurityMiddleware(app, allowed_hosts=allowed_hosts)


__all__ = [
    "CHAT_MAX_BODY_BYTES",
    "MAX_BODY_BYTES",
    "SECURITY_HEADERS",
    "SESSION_COOKIE",
    "STATIC_FILES",
    "SecurityMiddleware",
    "WebContext",
    "build_app",
    "load_static",
    "host_allowed",
    "same_origin",
]
