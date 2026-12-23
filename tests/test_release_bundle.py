"""packaging/release/: lock files of the installer, and pinned downloads."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / "packaging" / "release"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bundle", RELEASE / "bundle.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bundle = _load()
LOCK = """\
fastecdsa==2.3.2 \\
    --hash=sha256:aaaa
httpx==0.28.1 \\
    --hash=sha256:bbbb \\
    --hash=sha256:cccc
"""


def test_lock_accepts_only_our_wheels_for_what_we_build() -> None:
    out = bundle.with_our_hashes(LOCK, {"fastecdsa": ("2.3.2", "dddd"), "onda": ("0.3.0", "eeee")})
    assert out == (
        "onda[web]==0.3.0 \\\n    --hash=sha256:eeee\n"
        "fastecdsa==2.3.2 \\\n    --hash=sha256:dddd\n"  # not PyPI's aaaa
        "httpx==0.28.1 \\\n    --hash=sha256:bbbb \\\n    --hash=sha256:cccc\n"
    )


@pytest.mark.parametrize(
    ("lock", "ours", "message"),
    [
        (LOCK, {"fastecdsa": ("9", "d"), "onda": ("1", "e")}, "we built 9"),
        (LOCK, {"varint": ("1", "d"), "onda": ("1", "e")}, "not needed: varint"),
        (LOCK, {"fastecdsa": ("2.3.2", "d")}, "onda: no wheel"),
        ("httpx==0.28.1\n", {"onda": ("1", "e")}, "no hash"),
        ("-e .\n", {"onda": ("1", "e")}, "unexpected line"),
    ],
)
def test_lock_refuses_what_does_not_match(
    lock: str, ours: dict[str, tuple[str, str]], message: str
) -> None:
    with pytest.raises(SystemExit, match=message):
        bundle.with_our_hashes(lock, ours)


def test_our_wheels_are_split_by_system(tmp_path: Path) -> None:
    for name in (
        "onda-0.3.0-py3-none-any.whl",
        "fastecdsa-2.3.2-cp313-cp313-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
        "fastecdsa-2.3.2-cp313-cp313-manylinux_2_28_aarch64.whl",
        "fastecdsa-2.3.2-cp313-cp313-macosx_11_0_arm64.whl",
        "fastecdsa-2.3.2-cp313-cp313-macosx_11_0_x86_64.whl",
        "argon2_cffi_bindings-26.2.0-cp310-abi3-macosx_11_0_x86_64.whl",
    ):
        (tmp_path / name).write_bytes(name.encode())
    found = {t: set(bundle.our_wheels(tmp_path, p[1])) for t, p in bundle.TARGETS.items()}
    assert found.pop("macos-x86_64") == {"onda", "fastecdsa", "argon2-cffi-bindings"}
    assert all(names == {"onda", "fastecdsa"} for names in found.values())

    (tmp_path / "fastecdsa-2.3.2-cp313-cp313-manylinux_2_17_x86_64.whl").touch()
    with pytest.raises(SystemExit, match="two wheels of fastecdsa"):
        bundle.our_wheels(tmp_path, bundle.TARGETS["linux-x86_64"][1])


def test_sums(tmp_path: Path) -> None:
    (tmp_path / "b").write_bytes(b"onda")
    (tmp_path / "a").write_bytes(b"")
    bundle.write_sums(tmp_path)
    bundle.write_sums(tmp_path)  # does not list itself
    lines = (tmp_path / "SHA256SUMS").read_text().splitlines()
    assert [line.split("  ")[1] for line in lines] == ["a", "b"]
    assert lines[0].startswith("e3b0c44298fc1c149afbf4c8996fb924")


@pytest.mark.parametrize("script", ["build-gmp.sh", "build-openssl-macos.sh"])
def test_build_scripts_check_what_they_download(script: str) -> None:
    path = RELEASE / script
    text = path.read_text(encoding="utf-8")
    subprocess.run(["bash", "-n", str(path)], check=True)
    assert os.access(path, os.X_OK)
    assert len(re.findall(r"^\w+_SHA256=[0-9a-f]{64}$", text, re.M)) == 1
    assert text.index("-a 256 -c") < text.index("tar -x")


def test_workflow_jobs_cannot_write_and_actions_are_pinned() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    # Only the last job may (see test_release_publish.py).
    before_publish = text[: text.index("\n  publish:\n")]
    assert "contents: write" not in before_publish
    assert "secrets." not in text
    for ref in re.findall(r"uses: (\S+)", text):
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", ref), ref
    for target in bundle.TARGETS:  # every lock file is installed somewhere
        assert f"target: {target}}}" in text
