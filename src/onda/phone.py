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


def qr_lines(text: str) -> list[str]:
    """For a terminal: two rows of modules in each line of text.

    The colours are written explicitly. With the terminal's own, a dark
    theme would show the code inverted, and not every phone reads that.
    """

    import segno

    rows = [list(row) for row in segno.make_qr(text).matrix_iter(border=2)]
    if len(rows) % 2:
        rows.append([0] * len(rows[0]))
    blocks = {(0, 0): " ", (1, 0): "\u2580", (0, 1): "\u2584", (1, 1): "\u2588"}
    return [
        "\x1b[38;5;16;48;5;231m"  # black on white
        + "".join(blocks[bool(a), bool(b)] for a, b in zip(top, bottom, strict=True))
        + "\x1b[0m"
        for top, bottom in zip(rows[::2], rows[1::2], strict=True)
    ]


def terminal_qr(text: str) -> str | None:
    """None where it would not be readable: a file, a very narrow window."""

    if not sys.stdout.isatty() or os.environ.get("TERM", "dumb") == "dumb":
        return None
    if "utf" not in (sys.stdout.encoding or "").lower():
        return None
    lines = qr_lines(text)
    width = lines[0].count(" ") + sum(lines[0].count(c) for c in "\u2580\u2584\u2588")
    return "\n".join(lines) if width <= shutil.get_terminal_size().columns else None
