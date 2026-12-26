"""The way from the computer to the phone: the page's address as a QR code.

Shown by the installer in the terminal and by the page on the computer.
While the setup is not completed the QR code can carry the one-time setup
code, after "#": browsers do not send that part to the server.

`segno` (pure Python, no dependencies) belongs to the `onda[web]` extra, so
it is imported only when a QR code is drawn.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import sys
from collections.abc import Sequence


def lan_address() -> str | None:
    """This computer's address on the network (no packet is sent)."""

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # documentation address, never reached
            address = str(s.getsockname()[0])
        except OSError:
            return None
    return None if address.startswith("127.") else address


def page_url(web_host: str, port: int) -> str | None:
    """The page's address for another device; None if only this computer opens it."""

    host: str | None = web_host
    try:
        ip = ipaddress.ip_address(web_host)
    except ValueError:
        if web_host == "localhost":
            return None
    else:
        if ip.is_loopback:
            return None
        if ip.is_unspecified:  # 0.0.0.0: every address of this computer
            host = lan_address()
        elif ip.version == 6:
            host = f"[{web_host}]"
    return None if host is None else f"http://{host}:{port}/"


def with_setup_code(url: str, code: str | None) -> str:
    return url if code is None else f"{url}#setup={code}"


def qr_svg(text: str) -> str:
    """As a `data:` address for an <img>. Always dark on white: phones need it."""

    import segno

    return str(segno.make_qr(text).svg_data_uri(scale=6, border=4, dark="#000", light="#fff"))


class WindowTooSmall(Exception):
    """The terminal has no room for the QR code; how much it needs."""

    def __init__(self, columns: int, rows: int) -> None:
        super().__init__(f"{columns} columns x {rows} rows")
        self.columns = columns
        self.rows = rows


def qr_lines(text: str) -> list[str]:
    """For a terminal: each module is two spaces on a coloured background.

    Only spaces: with half blocks, two rows of modules in each line, a real
    iPhone did not read the code from the macOS Terminal (2026-12-26). A cell is
    about twice as tall as wide, hence two of them. The colours are written
    explicitly: with the terminal's own, a dark theme would invert the code. The
    border of 4 modules is the one the QR standard asks for.
    """

    import segno

    dark, light = "\x1b[48;5;16m", "\x1b[48;5;231m"
    return [
        "".join((dark if module else light) + "  " for module in row) + "\x1b[0m"
        for row in segno.make_qr(text).matrix_iter(border=4)
    ]


def terminal_qr(text: str, below: Sequence[str] = ()) -> str | None:
    """The QR code, if it fits together with the lines printed `below` it.

    None where there is no window (a file). A cut code cannot be read, so a
    window too small raises `WindowTooSmall`.
    """

    if not sys.stdout.isatty() or os.environ.get("TERM", "dumb") == "dumb":
        return None
    lines = qr_lines(text)
    columns = lines[0].count(" ")
    window = shutil.get_terminal_size()
    # A long line below wraps; one more row is for the prompt that comes after.
    width = max(columns, window.columns)
    rows = len(lines) + sum(max(1, -(-len(line) // width)) for line in below) + 1
    if window.columns < columns or window.lines < rows:
        raise WindowTooSmall(columns, rows)
    return "\n".join(lines)
