"""Somebody else's words in a message of the owner (v0.3, M3).

Permanent PASS criterion (docs/v0.3-m3.md, 3.7): text that is pasted or quoted
never becomes a fact stated by the owner; at most a source with its address.
The rule is here, in code, so it does not depend on any model.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from .projects import split_words

Spans = Sequence[tuple[int, int]]

_HIDDEN = "\x00"
_ADDRESS = re.compile(r"https?://[^\s\u00bb\u201d\")>\]}\x00]+")
# «...», “...”, "..." (not 27" of a screen) and lines quoted as in a mail.
# A quotation never closed goes on to the end: when in doubt, not the owner's.
_QUOTED = re.compile(
    r"\u00ab[^\u00bb]*\u00bb?|[\u201c\u201e][^\u201c\u201d]*[\u201c\u201d]?|(?<!\d)\"[^\"]*\"?|^[ \t]*>.*$",
    re.MULTILINE,
)


def spans(value: object, length: int) -> list[tuple[int, int]]:
    """What the page says was pasted. Anything malformed: the whole message was."""

    if value is None:
        return []
    out = []
    if isinstance(value, list) and len(value) <= 200:
        for pair in value:
            if not (isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)):
                break
            if not 0 <= pair[0] < pair[1] <= length:
                break
            out.append((pair[0], pair[1]))
        else:
            return out
    return [(0, length)]


def own_words(text: str, pasted: Spans = ()) -> str:
    """The text without what somebody else wrote. An address alone stays: it is a source."""

    chars = list(text)
    for start, end in pasted:
        if not _ADDRESS.fullmatch(text[start:end].strip()):
            chars[start:end] = _HIDDEN * (end - start)
    return _QUOTED.sub(" ", "".join(chars)).replace(_HIDDEN, " ")


def has_foreign_words(text: str, pasted: Spans = ()) -> bool:
    """One word is a name (the "Aurora" boat), more are a quotation."""

    return len(split_words(text)) - len(split_words(own_words(text, pasted))) > 1


def address(text: str) -> str | None:
    """The first web address, without the punctuation of the sentence around it."""

    found = _ADDRESS.search(text)
    return found[0].rstrip(".,;:!?'") if found else None


__all__ = ["address", "has_foreign_words", "own_words", "spans"]
