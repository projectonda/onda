"""Starlette application for the web UI (v0.3, M2 web part 1: access).

JSON API only in this step; the wizard pages arrive with the next PR.

  GET  /api/status    setup_required / authenticated / node name (no login)
  POST /api/setup     {setup_code, password}: first access, then logged in
  POST /api/login     {password}
  POST /api/logout
  GET  /api/session   200 if logged in, 401 otherwise
  POST /api/password  {current_password, new_password} (logged in)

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
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import (
    Authenticator,
    LoginThrottle,
    PasswordRejected,
    SetupError,
)

SESSION_COOKIE = "onda_session"
MAX_BODY_BYTES = 16 * 1024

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


async def _read_json(request: Request) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise _BadRequest(413, "body_too_large")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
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


@dataclass
class WebContext:
    auth: Authenticator
    throttle: LoginThrottle
    node_name: str
    session_ttl_s: float
    session_idle_s: float
    clock: Callable[[], float] = time.time


Handler = Callable[[Request], Awaitable[Response]]


def build_app(ctx: WebContext, *, allowed_hosts: frozenset[str] = frozenset()) -> ASGIApp:
    store = ctx.auth.store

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

    routes = [
        Route("/api/status", json_endpoint(status), methods=["GET"]),
        Route("/api/setup", json_endpoint(setup), methods=["POST"]),
        Route("/api/login", json_endpoint(login), methods=["POST"]),
        Route("/api/logout", json_endpoint(logout), methods=["POST"]),
        Route("/api/session", json_endpoint(session), methods=["GET"]),
        Route("/api/password", json_endpoint(change_password), methods=["POST"]),
    ]
    app = Starlette(routes=routes)
    return SecurityMiddleware(app, allowed_hosts=allowed_hosts)


__all__ = [
    "MAX_BODY_BYTES",
    "SECURITY_HEADERS",
    "SESSION_COOKIE",
    "SecurityMiddleware",
    "WebContext",
    "build_app",
    "host_allowed",
    "same_origin",
]
