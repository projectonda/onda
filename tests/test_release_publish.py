"""packaging/release/publish.sh, with a fake `gh`: what it publishes and refuses."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packaging" / "release" / "publish.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
FAKE_GH = """\
#!/bin/sh
if [ "$1" = api ]; then printf '%s' "$TAGS"; exit "$API_STATUS"; fi
printf '%s\\n' "$@" > "$CALLS"
while [ $# -gt 0 ]; do [ "$1" != --notes-file ] || cp "$2" "$CALLS.notes"; shift; done
"""


def publish(
    tmp_path: Path, version: str, tags: str = "", api_status: int = 0, damage: bool = False
) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
    files = tmp_path / "files"
    files.mkdir()
    script = files / "install.sh"
    script.write_text(f'#!/bin/sh\nVERSION="{version}"\n')
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    (files / "SHA256SUMS").write_text(f"{digest}  install.sh\n")
    if damage:
        script.write_text(script.read_text() + "# changed\n")
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": f"{gh.parent}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "TAGS": tags,
        "API_STATUS": str(api_status),
        "GH_REPO": "o/r",
        "COMMIT": "abc123",
    }
    r = subprocess.run(["bash", SCRIPT, files], env=env, capture_output=True, text=True)
    notes = Path(f"{calls}.notes")
    return (
        r,
        calls.read_text().splitlines() if calls.exists() else [],
        notes.read_text() if notes.exists() else "",
    )


def test_publishes_a_prerelease_of_that_commit(tmp_path: Path) -> None:
    # A longer tag that only starts the same way is not in the way.
    r, args, notes = publish(tmp_path, "0.3.0.dev0", tags="refs/tags/v0.3.0.dev01\n")
    assert r.returncode == 0, r.stderr
    assert args[:3] == ["release", "create", "v0.3.0.dev0"]
    assert "--prerelease" in args and "--latest=false" in args
    assert args[args.index("--target") + 1] == "abc123"
    assert {Path(a).name for a in args if a.startswith("/")} >= {"install.sh", "SHA256SUMS"}
    assert "/download/v0.3.0.dev0/install.sh" in notes and "@VERSION@" not in notes


@pytest.mark.parametrize("version", ["0.3.0", "0.3.0-dev0", "", "@VERSION@"])
def test_refuses_what_is_not_a_prerelease(tmp_path: Path, version: str) -> None:
    r, args, _ = publish(tmp_path, version)
    assert r.returncode != 0 and args == []


def test_refuses_an_existing_tag(tmp_path: Path) -> None:
    r, args, _ = publish(tmp_path, "0.3.0rc1", tags="refs/tags/v0.3.0rc1\n")
    assert r.returncode != 0 and "already exists" in r.stderr and args == []


def test_stops_when_tags_cannot_be_read(tmp_path: Path) -> None:
    r, args, _ = publish(tmp_path, "0.3.0rc1", api_status=1)
    assert r.returncode != 0 and args == []


def test_stops_on_altered_files(tmp_path: Path) -> None:
    r, args, _ = publish(tmp_path, "0.3.0rc1", damage=True)
    assert r.returncode != 0 and args == []


def test_only_the_publish_job_can_write_and_only_by_hand() -> None:
    text = WORKFLOW.read_text()
    assert text.count("contents: write") == 1
    publish_job = text[text.index("\n  publish:\n") :]
    assert "contents: write" in publish_job
    assert "needs: [install, attest]" in publish_job
    condition = re.search(r"\n    if: (.*)", publish_job)
    assert condition is not None
    for part in ("'workflow_dispatch'", "'refs/heads/main'", "inputs.publish"):
        assert part in condition[1]
