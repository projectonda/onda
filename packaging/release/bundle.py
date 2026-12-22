#!/usr/bin/env python3
"""Lock files and checksums of a release (run by .github/workflows/release.yml).

    bundle.py fetch OUT NAME...    download and unpack sources in OUT/NAME
    bundle.py lock WHEELS OUT      one requirements file per system in OUT
    bundle.py sums DIR             write DIR/SHA256SUMS

Each lock file lists every package with its hashes, so the installer can use
`--require-hashes`. The versions are the .deb's (packaging/deb/constraints.txt).
For the packages we build, the hashes are those of our own wheels only: the
installer must not accept anything else under those names.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
CONSTRAINTS = ROOT / "packaging" / "deb" / "constraints.txt"
PYTHON = "3.13"
# File name -> (uv's platform, how our wheels for it end). glibc 2.28 and
# macOS 11 are the oldest systems the wheels we build run on.
TARGETS: dict[str, tuple[str, str]] = {
    "linux-x86_64": ("x86_64-manylinux_2_28", r"manylinux\w*_x86_64"),
    "linux-aarch64": ("aarch64-manylinux_2_28", r"manylinux\w*_aarch64"),
    "macos-x86_64": ("x86_64-apple-darwin", r"macosx_\w*_x86_64"),
    "macos-arm64": ("aarch64-apple-darwin", r"macosx_\w*_arm64"),
}


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def constraints() -> dict[str, str]:
    lines = CONSTRAINTS.read_text(encoding="utf-8").splitlines()
    pins = (line.split("==", 1) for line in lines if line and not line.startswith("#"))
    return {normalize(name): version.strip() for name, version in pins}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fetch(name: str, out: Path) -> None:
    """Unpack the pinned version's source archive from PyPI in out/name.

    The hash comes from PyPI's own index over HTTPS: the same trust as the
    hashes of all the other packages in the lock files.
    """

    version = constraints()[normalize(name)]
    index = f"https://pypi.org/pypi/{name}/{version}/json"
    with urllib.request.urlopen(index, timeout=60) as r:
        files = [f for f in json.load(r)["urls"] if f["packagetype"] == "sdist"]
    if len(files) != 1 or not files[0]["filename"].endswith(".tar.gz"):
        raise SystemExit(f"{name}=={version}: no single .tar.gz source on PyPI")
    with urllib.request.urlopen(files[0]["url"], timeout=60) as r:
        data = r.read()
    if (digest := hashlib.sha256(data).hexdigest()) != files[0]["digests"]["sha256"]:
        raise SystemExit(f"{name}=={version}: wrong hash")
    unpacked = out / f".{name}"
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(unpacked, filter="data")
    (top,) = unpacked.iterdir()  # one folder, name-version
    top.rename(out / name)
    unpacked.rmdir()
    print(f"{name}=={version} sha256:{digest}")


def our_wheels(directory: Path, platform: str) -> dict[str, tuple[str, str]]:
    """{package: (version, sha256)} of the wheels in `directory` for a system."""

    out: dict[str, tuple[str, str]] = {}
    for wheel in sorted(directory.glob("*.whl")):
        name, version = wheel.name.split("-")[:2]
        tag = wheel.stem.rsplit("-", 1)[1]
        if tag != "any" and not re.search(rf"(^|\.){platform}($|\.)", tag):
            continue
        key = normalize(name)
        if key in out:
            raise SystemExit(f"two wheels of {key} for the same system: {wheel.name}")
        out[key] = (version, sha256(wheel))
    return out


def with_our_hashes(lock: str, ours: dict[str, tuple[str, str]]) -> str:
    """Replace the hashes of the packages we build; add `onda` itself."""

    left = dict(ours)
    out: list[str] = []
    for block in re.split(r"\n(?=\S)", lock.strip()):
        m = re.match(r"([A-Za-z0-9._-]+)==([^\s;\\]+)", block)
        if m is None:
            raise SystemExit(f"unexpected line in the lock: {block.splitlines()[0]!r}")
        name = normalize(m[1])
        if "--hash=sha256:" not in block:
            raise SystemExit(f"{name}: no hash")
        if name in left:
            version, digest = left.pop(name)
            if version != m[2]:
                raise SystemExit(f"{name}: we built {version}, the lock wants {m[2]}")
            block = f"{m[1]}=={version} \\\n    --hash=sha256:{digest}"
        out.append(block)
    if "onda" not in left:
        raise SystemExit("onda: no wheel in the directory")
    version, digest = left.pop("onda")
    if left:
        raise SystemExit(f"built but not needed: {', '.join(sorted(left))}")
    return "\n".join([f"onda[web]=={version} \\\n    --hash=sha256:{digest}", *out]) + "\n"


def resolve(platform: str) -> str:
    cmd = [
        *("uv", "pip", "compile", str(ROOT / "pyproject.toml"), "--extra", "web"),
        *("--constraints", str(CONSTRAINTS), "--python-version", PYTHON),
        *("--python-platform", platform, "--generate-hashes"),
        *("--no-header", "--no-annotate", "--quiet"),
    ]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def lock_all(wheels: Path, out: Path) -> None:
    pins = constraints()
    out.mkdir(parents=True, exist_ok=True)
    for target, (platform, ours) in TARGETS.items():
        text = with_our_hashes(resolve(platform), our_wheels(wheels, ours))
        names = {normalize(n) for n in re.findall(r"^([A-Za-z0-9._-]+)==", text, re.M)}
        if unpinned := names - pins.keys():
            raise SystemExit(f"{target}: not in constraints.txt: {', '.join(sorted(unpinned))}")
        (out / f"requirements-{target}.txt").write_text(text, encoding="utf-8")
        print(f"{target}: {len(names) + 1} packages")


def write_sums(directory: Path) -> None:
    files = sorted(p for p in directory.iterdir() if p.is_file() and p.name != "SHA256SUMS")
    text = "".join(f"{sha256(p)}  {p.name}\n" for p in files)
    (directory / "SHA256SUMS").write_text(text, encoding="utf-8")


def main(argv: list[str]) -> None:
    match argv:
        case ["fetch", out, *names] if names:
            for name in names:
                fetch(name, Path(out))
        case ["lock", wheels, out]:
            lock_all(Path(wheels), Path(out))
        case ["sums", directory]:
            write_sums(Path(directory))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
