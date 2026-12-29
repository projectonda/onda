"""Typer CLI for Onda.

Two roles:
  * `onda start` runs the long-lived daemon (libp2p host + IPC server).
  * `onda ask|remember|peers|recv|info` are short-lived clients that talk
    to a running daemon over its Unix socket.

The `--name` option selects which daemon to talk to (each named node has
its own subdirectory under `~/.onda/<name>/`). This is what makes it
possible to have "AI di Leonardo" and "AI di Pietro" running side by side
on the same laptop, as the spec demo requires.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, TypeVar

import trio
import typer

from .config import OndaSettings
from .identity import Identity
from .ipc import IPCClient, IPCError
from .log import configure as configure_logging
from .node import Node

app = typer.Typer(
    name="onda",
    help="Onda — peer-to-peer protocol for personal AIs (https://projectonda.com)",
    no_args_is_help=True,
    add_completion=False,
)


# ---- Helpers ------------------------------------------------------------

_T = TypeVar("_T")


def _from_cli(ctx: typer.Context | None, param: str, value: _T) -> _T | None:
    """`value` if the option was given on the command line, else None.

    Option defaults (`--port 9001`, `--name default`, ...) are the same as
    the `OndaSettings` defaults, but passing them as explicit overrides made
    every `ONDA_*` variable for those options ineffective (issue #11).
    Returning None for an option left at its default lets pydantic-settings
    apply env vars, then its own (identical) defaults. Without a context
    (direct calls), the value is passed through as before.

    The source is compared by name: Typer >= 0.26 vendors Click privately,
    so `click.core.ParameterSource` is not importable on every version.
    """

    if ctx is None:
        return value
    source = ctx.get_parameter_source(param)
    if source is None or source.name in ("DEFAULT", "DEFAULT_MAP"):
        return None
    return value


def _settings_from_args(
    *,
    name: str | None,
    port: int | None = None,
    host: str | None = None,
    bootstrap: list[str] | None = None,
    enable_mdns: bool | None = None,
    enable_encryption: bool | None = None,
    llm_backend: str | None = None,
    ollama_model: str | None = None,
    transport_mode: str | None = None,
    enable_internet: bool | None = None,
    enable_lan: bool | None = None,
    enable_bluetooth: bool | None = None,
    enable_wifi_direct: bool | None = None,
    enable_proximity: bool | None = None,
    log_level: str | None = None,
) -> OndaSettings:
    """Construct settings, with CLI flags overriding env vars + defaults."""

    overrides: dict[str, object] = {}
    if name is not None:
        overrides["name"] = name
    if log_level is not None:
        overrides["log_level"] = log_level
    if port is not None:
        overrides["port"] = port
    if host is not None:
        overrides["host"] = host
    if bootstrap:
        overrides["bootstrap"] = list(bootstrap)
    if enable_mdns is not None:
        overrides["enable_mdns"] = enable_mdns
    if enable_encryption is not None:
        overrides["enable_encryption"] = enable_encryption
    if llm_backend is not None:
        overrides["llm_backend"] = llm_backend
    if ollama_model is not None:
        overrides["ollama_model"] = ollama_model
    if transport_mode is not None:
        overrides["transport_mode"] = transport_mode
    if enable_internet is not None:
        overrides["enable_internet"] = enable_internet
    if enable_lan is not None:
        overrides["enable_lan"] = enable_lan
    if enable_bluetooth is not None:
        overrides["enable_bluetooth"] = enable_bluetooth
    if enable_wifi_direct is not None:
        overrides["enable_wifi_direct"] = enable_wifi_direct
    if enable_proximity is not None:
        overrides["enable_proximity"] = enable_proximity
    return OndaSettings(**overrides)  # type: ignore[arg-type]


def _client(name: str, ctx: typer.Context | None = None) -> IPCClient:
    settings = _settings_from_args(name=_from_cli(ctx, "name", name))
    return IPCClient(settings.ipc_socket_path)


def _print_json(data: object) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False))


# ---- Daemon command -----------------------------------------------------


@app.command(help="Start the Onda node daemon (libp2p host + IPC).")
def start(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Human-friendly node name.")] = "default",
    port: Annotated[int, typer.Option("--port", help="TCP port for libp2p.")] = 9001,
    host: Annotated[str, typer.Option("--host", help="Bind address.")] = "0.0.0.0",
    bootstrap: Annotated[
        list[str] | None,
        typer.Option(
            "--bootstrap",
            help="Multiaddr to dial on startup. Repeat for multiple bootstraps.",
        ),
    ] = None,
    no_mdns: Annotated[bool, typer.Option("--no-mdns", help="Disable mDNS announce/browse.")] = False,
    encrypt: Annotated[
        bool, typer.Option("--encrypt", help="Wrap payloads in NaCl box (X25519).")
    ] = False,
    llm_backend: Annotated[
        str | None, typer.Option("--llm-backend", help="ollama | echo")
    ] = None,
    ollama_model: Annotated[
        str | None, typer.Option("--ollama-model", help="Ollama model tag.")
    ] = None,
    log_level: Annotated[str, typer.Option("--log-level")] = "INFO",
    transport_mode: Annotated[
        str,
        typer.Option(
            "--transport-mode",
            help="`v1` (default; single libp2p host) or `v2` (multi-transport stack).",
        ),
    ] = "v1",
    enable_bluetooth: Annotated[
        bool, typer.Option("--enable-bluetooth", help="(v2) advertise + scan via BLE.")
    ] = False,
    enable_wifi_direct: Annotated[
        bool,
        typer.Option(
            "--enable-wifi-direct",
            help="(v2) scan for Onda-prefixed Wi-Fi SSIDs (Linux/Windows only).",
        ),
    ] = False,
    enable_proximity: Annotated[
        bool,
        typer.Option(
            "--enable-proximity",
            help="(v2) accept/forward store-and-forward carriers via other transports.",
        ),
    ] = False,
) -> None:
    # Only options given on the command line override ONDA_* (issue #11).
    settings = _settings_from_args(
        name=_from_cli(ctx, "name", name),
        port=_from_cli(ctx, "port", port),
        host=_from_cli(ctx, "host", host),
        bootstrap=bootstrap,
        enable_mdns=None if _from_cli(ctx, "no_mdns", no_mdns) is None else not no_mdns,
        enable_encryption=_from_cli(ctx, "encrypt", encrypt),
        llm_backend=llm_backend,
        ollama_model=ollama_model,
        transport_mode=_from_cli(ctx, "transport_mode", transport_mode),
        enable_bluetooth=_from_cli(ctx, "enable_bluetooth", enable_bluetooth),
        enable_wifi_direct=_from_cli(ctx, "enable_wifi_direct", enable_wifi_direct),
        enable_proximity=_from_cli(ctx, "enable_proximity", enable_proximity),
        log_level=_from_cli(ctx, "log_level", log_level),
    )
    configure_logging(level=settings.log_level)
    node = Node(settings)

    typer.echo(
        f"Onda node '{settings.name}' starting on tcp/{settings.port}\n"
        f"  DID:     {node.identity.did}\n"
        f"  IPC:     {settings.ipc_socket_path}\n"
        f"  LLM:     {settings.llm_backend} ({settings.ollama_model})\n"
        f"  mDNS:    {'on' if settings.enable_mdns else 'off'}\n"
        f"  encrypt: {'on' if settings.enable_encryption else 'off'}",
        err=True,
    )

    try:
        trio.run(node.run)
    except KeyboardInterrupt:
        typer.echo("shutdown.", err=True)


# ---- Client commands ----------------------------------------------------


@app.command(help="Send a task (prompt) to peers via the running daemon.")
def ask(
    ctx: typer.Context,
    prompt: Annotated[str, typer.Argument(help="Natural-language task.")],
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
    to: Annotated[
        str | None,
        typer.Option("--to", help="Target a specific recipient by DID."),
    ] = None,
    max_tokens: Annotated[int, typer.Option("--max-tokens")] = 512,
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            help="Seconds to wait for the daemon's reply. Includes peer LLM time.",
        ),
    ] = 600.0,
) -> None:
    try:
        result = _client(name, ctx).call(
            "ask",
            {"prompt": prompt, "max_tokens": max_tokens, "to": to},
            timeout=timeout,
        )
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc

    answers = result.get("answers", [])
    if not answers:
        typer.echo("(no answers received)", err=True)
        raise typer.Exit(code=1)

    for a in answers:
        attribution = a.get("from_did") or "unknown"
        peer_name = a.get("from_name") or ""
        if a.get("error"):
            typer.echo(f"--- error from {attribution} ({peer_name}): {a['error']} ---")
            continue
        typer.echo(f"--- Risposta da {attribution} ('{peer_name}') ---")
        typer.echo(a.get("answer", ""))


@app.command(help="Add a fragment of knowledge to the local node's memory.")
def remember(
    ctx: typer.Context,
    content: Annotated[str, typer.Argument(help="Text fragment to remember.")],
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
    tags: Annotated[str, typer.Option("--tags")] = "",
) -> None:
    try:
        result = _client(name, ctx).call("remember", {"content": content, "tags": tags})
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"remembered #{result.get('id')} at {result.get('created_at')}")


@app.command(help="List peers known to the running daemon.")
def peers(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
) -> None:
    try:
        result = _client(name, ctx).call("peers")
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc
    _print_json(result)


@app.command(
    help="List recent inbound tasks the daemon has answered. Always empty since "
    "v0.3: a node does not answer other nodes by itself."
)
def recv(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
) -> None:
    try:
        result = _client(name, ctx).call("recv")
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc
    _print_json(result)


@app.command(help="Show the daemon's identity and listen addresses.")
def info(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
) -> None:
    try:
        result = _client(name, ctx).call("info")
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc
    _print_json(result)


@app.command(
    "setup-code",
    help="Show the one-time code the web UI asks for at first access (v0.3).",
)
def setup_code(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
) -> None:
    try:
        result = _client(name, ctx).call("web.setup_code")
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc
    code = result.get("setup_code")
    if code is None:
        typer.echo("setup already completed (use `onda passwd` to set a new password)", err=True)
        raise typer.Exit(code=1)
    typer.echo(code)


@app.command(help="Set a new web UI password; ends every web session (v0.3).")
def passwd(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Which daemon to use.")] = "default",
) -> None:
    password = typer.prompt(
        "New password (at least 10 characters)",
        hide_input=True,
        confirmation_prompt="Repeat the password",
    )
    try:
        _client(name, ctx).call("web.set_password", {"password": password})
    except IPCError as exc:
        typer.echo(f"error: {exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo("password changed; all web sessions ended")


@app.command(help="Generate a fresh DID identity in ~/.onda/<name>/ without starting a daemon.")
def init(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="Node name.")] = "default",
) -> None:
    settings = _settings_from_args(name=_from_cli(ctx, "name", name))
    settings.ensure_dirs()
    if settings.identity_path.exists():
        typer.echo(f"identity already exists at {settings.identity_path}", err=True)
        raise typer.Exit(code=1)
    ident = Identity.load_or_create(name=settings.name, path=settings.identity_path)
    typer.echo(f"created {ident.did} at {settings.identity_path}")


@app.command(
    help="Remove an Onda installed with the one-command installer. Your data stays "
    "unless you ask to delete it (v0.3)."
)
def uninstall(
    delete_data: Annotated[
        bool,
        typer.Option("--delete-data", help="Also delete identity and memory, for ever."),
    ] = False,
) -> None:
    from . import local_install

    try:
        local_install.uninstall(
            local_install.Paths(Path.home()),
            delete_data=delete_data,
            confirm_name=lambda text: str(typer.prompt(text, default="", show_default=False)),
            say=typer.echo,
        )
    except (local_install.InstallError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def main() -> None:
    app()


if __name__ == "__main__":
    main()
