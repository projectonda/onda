"""The confirmation inside the page (the part of app.js between two marks).

Run by Node with a small fake page: no browser in CI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

import pytest

from onda.web.app import load_static

PAGE = """
const nodes = {}, errors = [];
const $ = (id) => (nodes[id] = nodes[id] || {});
const t = (key) => key;
const showError = (e) => errors.push(e.error);
let now = 1000;
Date.now = () => now;
const box = $("#ask");
box.showModal = () => { box.open = true; };
box.close = (value) => { box.returnValue = value; box.open = false; box.onclose(); };
"""


def run(steps: str) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        assert not os.environ.get("CI"), "Node is needed in CI"
        pytest.skip("needs Node")
    js = load_static()["app.js"].decode()
    part = js[js.index("// ---- Asking before") : js.index("// ---- End of asking")]
    out = subprocess.run(
        [node, "-e", f"{PAGE}\n{part}\n(async () => {{ {steps} }})();"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    result: dict[str, Any] = json.loads(out.stdout)
    return result


def test_only_the_button_of_the_action_is_a_yes() -> None:
    r = run("""
        const answers = [];
        const after = async (act, option) => {
          const p = ask("Sure?", "pigeon.withdraw", option);
          now += 1000;
          act();
          answers.push(await p);
        };
        await after(() => $("#ask-yes").onclick());
        await after(() => $("#ask-cancel").onclick());
        await after(() => { box.open = false; box.onclose(); });  // Esc: no value
        await after(() => { $("#ask-check").checked = true; $("#ask-yes").onclick(); }, "Also");
        await after(() => $("#ask-yes").onclick(), "Also");  // the box starts off again
        console.log(JSON.stringify({ answers, label: $("#ask-yes").textContent, errors }));
    """)
    assert r["answers"] == [{"checked": False}, None, None, {"checked": True}, {"checked": False}]
    assert r["label"] == "pigeon.withdraw" and r["errors"] == []


def test_a_double_tap_does_not_confirm() -> None:
    r = run("""
        const p = ask("Sure?", "memory.delete");
        now += 200;
        $("#ask-yes").onclick();
        const open = box.open;
        $("#ask-cancel").onclick();
        console.log(JSON.stringify({ open, answer: await p }));
    """)
    assert r == {"open": True, "answer": None}


def test_a_browser_that_cannot_open_it_says_so_and_does_nothing() -> None:
    r = run("""
        box.showModal = undefined;
        console.log(JSON.stringify({ answer: await ask("Sure?", "memory.delete"), errors }));
    """)
    assert r == {"answer": None, "errors": ["no_dialog"]}
    assert "err.no_dialog" in json.loads(load_static()["i18n.json"])["it"]


def test_the_windows_of_the_browser_are_not_used() -> None:
    js = load_static()["app.js"].decode()
    assert not re.search(r"window\.(confirm|alert|prompt)|\b(confirm|alert|prompt)\(", js)
    # Without "await" the answer is a promise, which is always a yes.
    calls = re.findall(r"(\w+) ask\(", js)
    assert calls.count("function") == 1 and calls.count("await") == len(calls) - 1 == 9
    assert len(re.findall(r"\bask\(", js)) == len(calls)
