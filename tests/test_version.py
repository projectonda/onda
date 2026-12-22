"""The version is written in two places; they must agree (issue #3)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import onda

ROOT = Path(__file__).resolve().parent.parent


def test_version_is_the_same_everywhere() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == onda.__version__
    # The .deb of the same release line (0.3.0~m1-1 for 0.3.0.dev0).
    build = (ROOT / "packaging/deb/build.sh").read_text(encoding="utf-8")
    deb = re.search(r'^version="([0-9.]+)', build, re.M)
    assert deb is not None and onda.__version__.startswith(deb[1])
