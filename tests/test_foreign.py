"""Somebody else's words in a message (docs/v0.3-m3.md, 3.7)."""

from __future__ import annotations

import pytest

from onda.foreign import address, has_foreign_words, own_words, spans


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, []),
        ([], []),
        ([[0, 4], [2, 9]], [(0, 4), (2, 9)]),  # overlapping is fine
        # Malformed: when in doubt, all of it was pasted.
        *[
            (bad, [(0, 10)])
            for bad in (
                "x", {}, 5, [5], [[1]], [[1, 2, 3]], [[2, 2]], [[5, 3]], [[-1, 3]], [[0, 11]],
                [[0, True]], [[0, 1.5]], [[0, "4"]], [[0, 4], None], [[0, 1]] * 201,
            )
        ],
    ],
)
def test_spans(value: object, expected: list[tuple[int, int]]) -> None:
    assert spans(value, 10) == expected


@pytest.mark.parametrize(
    "text",
    [
        "scrive \u00abvendo la casa\u00bb e basta",
        "scrive \u201cvendo la casa\u201d e basta",
        "scrive \u201evendo la casa\u201c e basta",
        'scrive "vendo la casa" e basta',
        "scrive \u00abvendo la casa",  # never closed
        "scrive\n> vendo la casa\ne basta",
        "scrive\n  > vendo la casa",
        "scrive \u00abvendo\nla casa\u00bb e basta",
        "\u00abvendo\u00bb e poi \u00abcasa\u00bb",  # one word each, two in all
    ],
)
def test_quotations(text: str) -> None:
    assert has_foreign_words(text)
    assert "vendo" not in own_words(text) and "casa" not in own_words(text)


@pytest.mark.parametrize(
    "text",
    ["", "i vasi sono 9", 'uno schermo da 27" in cucina, tavolo da 90', "la \u00abAurora\u00bb \u00e8 lunga 12 metri", "se 5 > 3 va bene"],
)
def test_the_owners_words(text: str) -> None:
    assert not has_foreign_words(text)


def test_pasted_parts() -> None:
    text = "guarda: vendo la casa subito"
    assert own_words(text, [(8, 21)]).split() == ["guarda:", "subito"]
    assert has_foreign_words(text, [(8, 21)]) and has_foreign_words(text, [(8, 13), (10, 21)])
    assert not has_foreign_words(text, [(8, 13)])  # one word
    url = "https://example.org/a"
    assert own_words(url, [(0, len(url))]) == url  # an address alone is a source
    assert not has_foreign_words(url, [(0, len(url))])
    more = url + " compra subito"
    assert has_foreign_words(more, [(0, len(more))]) and address(own_words(more, [(0, len(more))])) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("vedi https://example.org/a.", "https://example.org/a"),
        ("(http://example.org/a?b=1&c=2), poi", "http://example.org/a?b=1&c=2"),
        ("\u00abhttps://example.org\u00bb", "https://example.org"),
        ("[https://example.org/a] e {https://example.org/b}", "https://example.org/a"),
        ("example.org", None),
        ("ftp://example.org", None),
    ],
)
def test_address(text: str, expected: str | None) -> None:
    assert address(text) == expected
