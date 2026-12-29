"""The page follows an answer while it arrives (the part of app.js between two marks).

Run by Node with a small fake page: no browser in CI. What a real iPhone draws
can only be seen on a real iPhone.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

import pytest

from onda.web.app import load_static

# A page of lines of 24 px, 40 characters each, in a window of 600 px.
PAGE = """
let frames = [], log = [], frame = 0, changed = false, text = "", y = 0;
const HEIGHT = 600, height = () => 500 + 24 * Math.ceil(text.length / 40);
const status = { hidden: true };
const screen = { hidden: false };
const $ = (id) => (id === "#chat-status" ? status : { closest: () => screen });
const chatStatus = () => {};
const requestAnimationFrame = (f) => frames.push(f);
const document = { documentElement: { get scrollHeight() { return height(); }, clientHeight: HEIGHT - 80 } };
const window = {
  innerHeight: HEIGHT,
  get scrollY() { return y; },
  scrollTo(_x, to) {
    log.push({ frame, changed, beyond: to > height() - HEIGHT, still: to <= y });
    move(to);
  },
};
const node = { append(t) { text += t; changed = true; } };
const move = (to) => { y = Math.max(0, Math.min(to, height() - HEIGHT)); onScroll(); };
const tick = () => {
  frame += 1;
  changed = false;
  const now = frames;
  frames = [];
  now.forEach((f) => f());
};
const below = () => height() - HEIGHT - y;
"""


def run(steps: str) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        assert not os.environ.get("CI"), "Node is needed in CI"
        pytest.skip("needs Node")
    js = load_static()["app.js"].decode()
    part = js[js.index("// ---- Following the answer") : js.index("// ---- End of following")]
    out = subprocess.run(
        [node, "-e", f"{PAGE}\n{part}\n{steps}\nconsole.log(JSON.stringify(result));"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    result: dict[str, Any] = json.loads(out.stdout)
    return result


def test_many_pieces_one_scroll_for_each_frame_at_most() -> None:
    r = run("""
        for (let i = 0; i < 2000; i++) { addToAnswer(node, "parola "); if (i % 10 === 9) tick(); }
        for (let i = 0; i < 5; i++) tick();
        const result = { log, below: below(), length: text.length, idle: frames.length };
    """)
    scrolled = [s["frame"] for s in r["log"]]
    assert 0 < len(scrolled) == len(set(scrolled)) <= 105  # 200 frames: text, scroll, text, ...
    assert not any(s["changed"] or s["beyond"] or s["still"] for s in r["log"])
    assert r["below"] == 0 and r["length"] == 7 * 2000 and r["idle"] == 0


def test_no_scroll_when_the_page_did_not_grow() -> None:
    r = run("""
        addToAnswer(node, "x".repeat(401)); for (let i = 0; i < 5; i++) tick();
        const before = log.length;
        for (let i = 0; i < 30; i++) { addToAnswer(node, "x"); tick(); tick(); }
        const result = { before, after: log.length };
    """)
    assert r["before"] == r["after"] == 1


def test_who_scrolls_up_is_left_there() -> None:
    r = run("""
        const more = (n) => { for (let i = 0; i < n; i++) { addToAnswer(node, "parola ".repeat(9)); tick(); } };
        more(40); tick(); tick();
        // Also when a scroll was already waiting for its frame.
        addToAnswer(node, "x".repeat(200)); tick();
        move(y - 30);
        const up = y, scrolls = log.length;
        more(40);
        const kept = y === up && log.length === scrolls;
        move(1e9);  // back at the end: it follows again
        more(40); tick(); tick();
        const result = { kept, below: below() };
    """)
    assert r == {"kept": True, "below": 0}


def test_another_screen_is_not_scrolled() -> None:
    r = run("""
        screen.hidden = true;
        addToAnswer(node, "x".repeat(4000)); for (let i = 0; i < 5; i++) tick();
        const result = { scrolls: log.length, length: text.length };
    """)
    assert r == {"scrolls": 0, "length": 4000}
