"""Onda installed by the one-command installer: configure, start, remove.

`packaging/install/install.sh` checks the system and downloads a private
Python and the libraries; then it runs `finish` from here. Everything is in
the owner's home folder, no administrator rights:

    ~/.local/share/onda/versions/<id>/   program (one virtual environment)
    ~/.local/share/onda/current          link to the version in use
    ~/.local/share/onda/python/          private Python
    ~/.local/bin/onda                    command
    ~/.onda/onda.env                     configuration (0600)
    ~/.onda/<name>/                      identity, memory (as in v0.1)
    service file: LaunchAgent on macOS, systemd user unit on Linux

An update prepares the new version next to the old one, then moves the
link; if the new version does not answer, the link goes back.

The command and the service both go through `run`, which loads `onda.env`
like the .deb's wrapper does. Python instead of a second shell parser: one
reader for the file, and it is tested.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from . import phone

LABEL = "com.projectonda.onda"
UNIT = "onda.service"
MARKER = "Written by the Onda installer"
START_TIMEOUT = 90.0  # seconds; the first start on a slow disk takes a while

ENV_TEMPLATE = f"""\
# {MARKER}. Your changes here are kept by updates.
# KEY=VALUE, one per line, no quotes. After a change, restart Onda:
#   macOS: launchctl kickstart -k gui/$(id -u)/{LABEL}
#   Linux: systemctl --user restart onda

# Peer-to-peer network: off until v0.4. The identity is created and ready.
ONDA_HOST=127.0.0.1
ONDA_ENABLE_MDNS=false

# The AI engine must be on this computer, or on your network after you
# confirm it on the page.
ONDA_ENFORCE_LOCAL_LLM=true

# The page. ONDA_WEB_HOST: 127.0.0.1 = this computer only; 0.0.0.0 = also
# your phone, on your home network (not encrypted).
ONDA_WEB_ENABLED=true
ONDA_WEB_HOST=127.0.0.1
"""


class InstallError(Exception):
    """Something the owner has to know; the message is shown as it is."""


# ---- Language ---------------------------------------------------------------------


@lru_cache(maxsize=1)
def system_language() -> str:
    """"it" or "en". Same rules as `find_language` in install.sh."""

    wanted = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or ""
    if not wanted and sys.platform == "darwin":
        # The language chosen in System Settings; LANG can follow the region.
        found = _call("defaults", "read", "-g", "AppleLanguages").stdout
        wanted = found.strip(' ()"\n')
    wanted = wanted or os.environ.get("LANG", "")
    return "it" if wanted.startswith("it") else "en"


def tr(en: str, it: str) -> str:
    return it if system_language() == "it" else en


@dataclass(frozen=True)
class Paths:
    home: Path
    platform: str = sys.platform

    @property
    def share(self) -> Path:
        return self.home / ".local" / "share" / "onda"

    @property
    def current(self) -> Path:
        return self.share / "current"

    @property
    def versions(self) -> Path:
        return self.share / "versions"

    @property
    def command(self) -> Path:
        return self.home / ".local" / "bin" / "onda"

    @property
    def data(self) -> Path:
        return self.home / ".onda"

    @property
    def env_file(self) -> Path:
        return self.data / "onda.env"

    @property
    def log_file(self) -> Path:  # macOS only; Linux has the journal
        return self.data / "onda.log"

    @property
    def service_file(self) -> Path:
        if self.platform == "darwin":
            return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        return self.home / ".config" / "systemd" / "user" / UNIT


# ---- Files ------------------------------------------------------------------------


def read_env(path: Path) -> dict[str, str]:
    """ONDA_* lines of the configuration file; never executed as shell."""

    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return out
    for line in text.splitlines():
        m = re.fullmatch(r"\s*(ONDA_[A-Z0-9_]+)=(.*?)\s*", line)
        if m:
            out[m[1]] = m[2]
    return out


def write_file(path: Path, content: str | bytes, mode: int) -> None:
    """Atomic: a temporary file in the same folder, then rename."""

    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode() if isinstance(content, str) else content
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    tmp.chmod(mode)
    tmp.replace(path)


def configure_env(paths: Paths, web_host: str | None) -> None:
    """Create onda.env, or change only ONDA_WEB_HOST in the existing one."""

    exists = paths.env_file.exists()
    text = paths.env_file.read_text(encoding="utf-8") if exists else ENV_TEMPLATE
    if web_host is not None:
        line = f"ONDA_WEB_HOST={web_host}"
        text, n = re.subn(r"(?m)^\s*ONDA_WEB_HOST=.*$", line, text)
        if n == 0:
            text = text.rstrip("\n") + f"\n{line}\n"
    paths.data.mkdir(mode=0o700, exist_ok=True)
    write_file(paths.env_file, text, 0o600)


def _sh_quote(path: Path) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"


def command_text(paths: Paths) -> str:
    python = _sh_quote(paths.current / "bin" / "python")
    # -P: never import from the folder the owner happens to be in.
    return (
        f"#!/bin/sh\n# {MARKER}. Loads ~/.onda/onda.env, then runs onda.\n"
        f'exec {python} -P -m onda.local_install run "$@"\n'
    )


def check_command_is_ours(paths: Paths) -> None:
    path = paths.command
    if not path.exists() and not path.is_symlink():
        return
    try:
        ours = MARKER in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        ours = False
    if not ours:
        raise InstallError(
            tr(
                f"{path} already exists and is not from this installer. Move it away.",
                f"{path} esiste già e non è di questo installatore. Spostalo.",
            )
        )


def unit_text(paths: Paths) -> str:
    # systemd: % starts a specifier, and quotes and backslashes need escaping.
    def quote(p: Path) -> str:
        s = str(p).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        return f'"{s}"'

    folder = str(paths.share).replace("%", "%%")
    return f"""\
# {MARKER}.
[Unit]
Description=Onda personal AI node
Documentation=https://github.com/projectonda/onda

[Service]
ExecStart={quote(paths.current / "bin" / "python")} -P -m onda.local_install run start
WorkingDirectory={folder}
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
"""


def agent_plist(paths: Paths) -> bytes:
    python = str(paths.current / "bin" / "python")
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [python, "-P", "-m", "onda.local_install", "run", "start"],
            "WorkingDirectory": str(paths.share),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10,
            "Umask": 0o077,
            "StandardOutPath": str(paths.log_file),
            "StandardErrorPath": str(paths.log_file),
        }
    )


# ---- Service ----------------------------------------------------------------------


def _call(*cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _must(*cmd: str) -> None:
    r = _call(*cmd)
    if r.returncode != 0:
        raise InstallError(
            f"`{' '.join(cmd)}` {tr('failed', 'non è riuscito')}: {(r.stderr or r.stdout).strip()}"
        )


def _domain() -> str:
    return f"gui/{os.getuid()}"


def stop_service(paths: Paths, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Stop it if it runs; not an error if it does not."""

    if paths.platform != "darwin":
        if paths.service_file.exists():
            _must("systemctl", "--user", "stop", UNIT)
        return
    _call("launchctl", "bootout", f"{_domain()}/{LABEL}")
    for _ in range(60):  # bootout returns before the program has ended
        if _call("launchctl", "print", f"{_domain()}/{LABEL}").returncode != 0:
            return
        sleep(0.5)
    raise InstallError(
        tr(
            "Onda does not stop. Restart the computer and try again.",
            "Onda non si ferma. Riavvia il computer e riprova.",
        )
    )


def start_service(paths: Paths) -> None:
    """Write the service file, enable it at login and start it."""

    if paths.platform == "darwin":
        write_file(paths.service_file, agent_plist(paths), 0o644)
        _call("launchctl", "enable", f"{_domain()}/{LABEL}")
        _must("launchctl", "bootstrap", _domain(), str(paths.service_file))
        return
    write_file(paths.service_file, unit_text(paths), 0o644)
    _must("systemctl", "--user", "daemon-reload")
    _must("systemctl", "--user", "enable", UNIT)
    _must("systemctl", "--user", "restart", UNIT)


def remove_service(paths: Paths) -> None:
    stop_service(paths)
    if paths.platform != "darwin" and paths.service_file.exists():
        _call("systemctl", "--user", "disable", UNIT)
    paths.service_file.unlink(missing_ok=True)
    if paths.platform != "darwin":
        _call("systemctl", "--user", "daemon-reload")


def _stays_on() -> bool:
    """Linux: do the owner's services run also when nobody is logged in?"""

    try:
        asked = _call("loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value")
    except OSError:  # no loginctl
        return False
    return asked.returncode == 0 and asked.stdout.strip() == "yes"


def log_hint(paths: Paths) -> str:
    if paths.platform == "darwin":
        return f"tail -n 50 {_sh_quote(paths.log_file)}"
    return "journalctl --user -u onda -n 50"


def web_answers(port: int) -> bool:
    # No proxy: the page is on this computer.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/status", timeout=3) as r:
            return "setup_required" in json.load(r)
    except (OSError, ValueError, urllib.error.URLError):
        return False


def wait_until_ready(
    port: int,
    *,
    timeout: float = START_TIMEOUT,
    ready: Callable[[int], bool] = web_answers,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    end = clock() + timeout
    while clock() < end:
        if ready(port):
            return True
        sleep(0.5)
    return False


# ---- Install ----------------------------------------------------------------------


def _point_current_to(paths: Paths, version: Path) -> None:
    tmp = paths.share / "current.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(version)
    tmp.replace(paths.current)


def _remove_old(paths: Paths, version: Path) -> None:
    for old in paths.versions.iterdir():
        if old != version:
            shutil.rmtree(old, ignore_errors=True)
    # The private Pythons of earlier versions (uv: one folder each, plus links).
    pythons = paths.share / "python"
    base = Path(sys.base_prefix).resolve()
    if base.parent != pythons.resolve():
        return
    for old in pythons.glob("cpython-*"):
        if old.resolve() == base:
            continue
        if old.is_symlink():
            old.unlink()
        else:
            shutil.rmtree(old, ignore_errors=True)


def _load_env(paths: Paths) -> None:
    for key, value in read_env(paths.env_file).items():
        os.environ.setdefault(key, value)  # the caller's environment wins


def _save_model(model: str) -> None:
    from . import wizard_config
    from .config import OndaSettings

    path = wizard_config.config_path(OndaSettings())
    llm = wizard_config.validate_llm_values(
        {
            "llm_backend": "ollama",
            "ollama_url": "http://127.0.0.1:11434",
            "ollama_model": model,
        }
    )
    old = wizard_config.load(path)
    if old.llm != llm:
        wizard_config.save(path, replace(old, llm=llm, llm_tested_at=None))


def _open_browser(paths: Paths, url: str) -> bool:
    """True when a browser was asked to open the page."""

    if paths.platform == "darwin":
        return _call("open", url).returncode == 0
    if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which(
        "xdg-open"
    ):
        return _call("xdg-open", url).returncode == 0
    return False


def finish(
    paths: Paths,
    version: Path,
    *,
    model: str | None = None,
    web_host: str | None = None,
    open_page: bool = True,
    say: Callable[[str], None] = print,
) -> None:
    """Configure and start `version`; put the previous one back if it fails."""

    if version.parent != paths.versions:
        raise InstallError(
            tr(
                "this program was not prepared by the installer",
                "questo programma non è stato preparato dall'installatore",
            )
        )
    check_command_is_ours(paths)
    previous = paths.current.resolve() if paths.current.is_symlink() else None
    if previous is not None and not previous.exists():
        previous = None
    # The service will see only onda.env, not this terminal's variables.
    for key in [k for k in os.environ if k.startswith("ONDA_")]:
        del os.environ[key]
    try:
        _activate(paths, version, model=model, web_host=web_host, say=say)
    except BaseException as exc:
        say(tr("Putting things back ...", "Rimetto tutto com'era ..."))
        try:
            note = _go_back(paths, previous)
        except (InstallError, OSError) as second:
            # Both: the first says what went wrong, the second what is left.
            note = tr(
                f"Putting things back failed too: {second}\nYour data in {paths.data} is kept.",
                f"Anche il ripristino non è riuscito: {second}\n"
                f"I tuoi dati in {paths.data} sono conservati.",
            )
        if isinstance(exc, (InstallError, OSError)):
            raise InstallError(f"{exc}\n{note}") from exc
        raise
    _remove_old(paths, version)
    _report(paths, open_page=open_page, say=say)


def _go_back(paths: Paths, previous: Path | None) -> str:
    if previous is not None:
        stop_service(paths)
        _point_current_to(paths, previous)
        start_service(paths)
        return tr("The previous version is running again.", "È di nuovo attiva la versione precedente.")
    remove_service(paths)
    paths.command.unlink(missing_ok=True)
    paths.current.unlink(missing_ok=True)
    return tr(
        f"Your data in {paths.data} is kept.", f"I tuoi dati in {paths.data} sono conservati."
    )


def _activate(
    paths: Paths,
    version: Path,
    *,
    model: str | None,
    web_host: str | None,
    say: Callable[[str], None],
) -> None:
    # Stopped first: the running node keeps wizard.json in memory and would
    # write its own copy over the one saved here.
    stop_service(paths)
    configure_env(paths, web_host)
    _load_env(paths)

    from .config import OndaSettings
    from .identity import Identity

    settings = OndaSettings()
    if web_answers(settings.web_port):
        # Otherwise the check below would take its answers for ours.
        raise InstallError(
            tr(
                f"another Onda is running on port {settings.web_port}. Close it and try again.",
                f"un'altra Onda è attiva sulla porta {settings.web_port}. Chiudila e riprova.",
            )
        )
    settings.ensure_dirs()
    Identity.load_or_create(name=settings.name, path=settings.identity_path)
    if model is not None:
        _save_model(model)

    _point_current_to(paths, version)
    write_file(paths.command, command_text(paths), 0o755)
    say(tr("Starting Onda ...", "Avvio Onda ..."))
    start_service(paths)
    if not wait_until_ready(settings.web_port):
        raise InstallError(
            tr(
                f"it does not start. To see why: {log_hint(paths)}",
                f"non parte. Per capire perché: {log_hint(paths)}",
            )
        )


def _report(paths: Paths, *, open_page: bool, say: Callable[[str], None]) -> None:
    from .config import OndaSettings
    from .identity import Identity

    settings = OndaSettings()
    identity = Identity.load_or_create(name=settings.name, path=settings.identity_path)
    url = f"http://127.0.0.1:{settings.web_port}/"
    code = _setup_code(settings.ipc_socket_path)
    say(tr(f"\nOnda is ready: {url}", f"\nOnda è pronta: {url}"))
    if code is not None:
        say(tr(f"Setup code: {code}", f"Codice di setup: {code}"))
    say(tr(f"Your identity: {identity.did}", f"La tua identità: {identity.did}"))
    if paths.platform != "darwin" and not _stays_on():
        say(
            tr(
                "Onda runs while you are logged in. To keep it on: loginctl enable-linger",
                "Onda è attiva mentre sei collegato. Per tenerla sempre accesa: "
                "loginctl enable-linger",
            )
        )
    # The command as it can be typed now: its folder may not be in the PATH.
    in_path = str(paths.command.parent) in os.environ.get("PATH", "").split(os.pathsep)
    command = "onda" if in_path else shlex.quote(str(paths.command))
    say(tr(f"To remove it: {command} uninstall", f"Per rimuoverla: {command} uninstall"))
    # The code goes after "#": the browser does not send that part.
    opened = open_page and _open_browser(paths, phone.with_setup_code(url, code))
    _report_phone(settings.web_host, settings.web_port, code, opened=opened, say=say)


def _report_phone(
    web_host: str, port: int, code: str | None, *, opened: bool, say: Callable[[str], None]
) -> None:
    """Last lines of the install: where to go on, here or on the phone."""

    address = phone.page_url(web_host, port)
    here = tr("The browser has opened here", "Si è aperto il browser qui")
    if address is None:
        if opened:
            say(f"\n{here}.")
        return
    # Right under the QR code: enough to go on by hand if it cannot be read.
    below = [tr(f"Address: {address}", f"Indirizzo: {address}")]
    if code is not None:
        below.append(tr(f"Setup code: {code}", f"Codice di setup: {code}"))
        by_hand = tr("open the address and type the code", "apri l'indirizzo e scrivi il codice")
    else:
        by_hand = tr("open the address", "apri l'indirizzo")
    scan = tr(f"scan the QR code, or {by_hand}", f"inquadra il QR, oppure {by_hand}")

    def last(act: str) -> list[str]:
        if opened:
            go_on = tr(f"{here}; on your phone, {act}.", f"{here}; dal telefono {act}.")
        else:
            go_on = tr(f"On your phone, {act}.", f"Dal telefono {act}.")
        return [
            *below,
            go_on,
            tr(
                "The phone must be on the same network as this computer.",
                "Il telefono deve essere sulla stessa rete di questo computer.",
            ),
        ]

    lines = last(scan)
    try:
        qr = phone.terminal_qr(phone.with_setup_code(address, code), lines)
    except phone.WindowTooSmall as small:
        lines = last(by_hand)
        size = f"{small.columns} x {small.rows}"
        say(
            tr(
                f"\nThis window is too small for the QR code. To see it, enlarge the window "
                f"to at least {size} (columns x rows) and run the same command again.",
                f"\nQuesta finestra è troppo piccola per il QR. Per vederlo, allarga la finestra "
                f"ad almeno {size} (colonne x righe) e ripeti lo stesso comando.",
            )
        )
    else:
        if qr is None:
            lines = last(by_hand)
        say(f"\n{qr}" if qr is not None else "")
    for line in lines:
        say(line)


def _setup_code(socket_path: Path) -> str | None:
    """The one-time code, or None when the password is already set."""

    from .ipc import IPCClient, IPCError

    try:
        code = IPCClient(socket_path).call("web.setup_code").get("setup_code")
    except (IPCError, OSError):
        return None
    return str(code) if code else None


# ---- Uninstall --------------------------------------------------------------------


def installed_here(paths: Paths, prefix: Path | None = None) -> bool:
    """True when the running program is the one the installer put there."""

    prefix = Path(sys.prefix) if prefix is None else prefix
    return paths.versions.resolve() in prefix.resolve().parents


def owner_commands(paths: Paths, prefix: Path | None = None) -> dict[str, str]:
    """What the page tells the owner to type, for this kind of installation.

    Shown before the login too: `~`, not the path with the owner's name.
    """

    if installed_here(paths, prefix):
        if paths.platform == "darwin":
            restart = f"launchctl kickstart -k gui/$(id -u)/{LABEL}"
        else:
            restart = "systemctl --user restart onda"
        return {"onda": "~/.local/bin/onda", "env_file": "~/.onda/onda.env", "restart": restart}
    prefix = Path(sys.prefix) if prefix is None else prefix
    if prefix.is_relative_to("/opt/onda"):  # the .deb
        return {
            "onda": "sudo -u onda onda",
            "env_file": "/etc/onda/onda.env",
            "restart": "sudo systemctl restart onda",
        }
    return {"onda": "onda", "env_file": ".env", "restart": "onda start"}


def uninstall(
    paths: Paths,
    *,
    delete_data: bool,
    confirm_name: Callable[[str], str],
    say: Callable[[str], None] = print,
) -> None:
    """Remove the program. The data goes only if the owner types the node's name."""

    if not installed_here(paths):
        raise InstallError(
            tr(
                "this Onda was not installed with the one-command installer.",
                "questa Onda non è stata installata con il comando unico.",
            )
        )
    from .config import OndaSettings

    settings = OndaSettings()
    # Asked before anything is removed: a wrong name changes nothing.
    if delete_data:
        prompt = tr(
            f"This deletes the identity and the memory in {settings.node_dir}, for ever.\n"
            f"Type the name of the node ({settings.name}) to confirm",
            f"Cancella per sempre l'identità e la memoria in {settings.node_dir}.\n"
            f"Per confermare scrivi il nome del nodo ({settings.name})",
        )
        if confirm_name(prompt).strip() != settings.name:
            raise InstallError(
                tr(
                    "the name does not match; nothing was removed.",
                    "il nome non corrisponde; non è stato rimosso niente.",
                )
            )
    check_command_is_ours(paths)
    remove_service(paths)
    if delete_data:
        # Errors are not ignored: "deleted" must be true.
        if settings.node_dir.exists():
            shutil.rmtree(settings.node_dir)
        for path in (paths.env_file, paths.log_file):
            path.unlink(missing_ok=True)
        if paths.data.is_dir() and not any(paths.data.iterdir()):
            paths.data.rmdir()
    paths.command.unlink(missing_ok=True)
    shutil.rmtree(paths.share)
    say(
        tr(
            "Onda was removed. Ollama and its models were not touched.",
            "Onda è stata rimossa. Ollama e i suoi modelli non sono stati toccati.",
        )
    )
    if not delete_data:
        say(
            tr(
                f"Your data is still in {paths.data} (identity, memory, configuration).",
                f"I tuoi dati sono ancora in {paths.data} (identità, memoria, configurazione).",
            )
        )


# ---- Entry point ------------------------------------------------------------------


def run(paths: Paths, argv: list[str]) -> None:
    """`onda ARGV` with the settings of onda.env."""

    _load_env(paths)
    from .cli import app

    app(args=argv, prog_name="onda")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    paths = Paths(Path.home())
    if argv[:1] == ["run"]:
        return run(paths, argv[1:])
    parser = argparse.ArgumentParser(prog="onda.local_install")
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("finish")
    p.add_argument("--model")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--lan", dest="web_host", action="store_const", const="0.0.0.0")
    where.add_argument("--local", dest="web_host", action="store_const", const="127.0.0.1")
    p.add_argument("--no-open", dest="open_page", action="store_false")
    args = parser.parse_args(argv)
    try:
        finish(
            paths,
            Path(sys.prefix),
            model=args.model,
            web_host=args.web_host,
            open_page=args.open_page,
        )
    except InstallError as exc:
        raise SystemExit(
            f"\n{tr('Onda was not installed', 'Onda non è stata installata')}: {exc}"
        ) from None


if __name__ == "__main__":
    main()
