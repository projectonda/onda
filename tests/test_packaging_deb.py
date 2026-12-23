"""Static checks on the Debian packaging (packaging/deb/, scripts/verify_deb.sh).

The .deb itself can only be built and verified on Debian 13 (see
scripts/verify_deb.sh). These tests catch, on any dev machine, the mistakes
that would otherwise only show up on the target: a missing hardening
directive, an env key that no setting reads, a maintainer script that
deletes user data, a shell syntax error.
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from onda.config import OndaSettings

ROOT = Path(__file__).resolve().parent.parent
DEB = ROOT / "packaging" / "deb"
SHELL_SCRIPTS = [
    DEB / "postinst",
    DEB / "prerm",
    DEB / "postrm",
    DEB / "onda-wrapper.sh",
    DEB / "build.sh",
    ROOT / "scripts" / "verify_deb.sh",
]


def _unit() -> configparser.ConfigParser:
    # systemd units are INI-like; ours has no repeated keys, so strict parsing works.
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # keep systemd's CamelCase keys
    cp.read(DEB / "onda.service")
    return cp


def _env_lines() -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in (DEB / "onda.env").read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert re.fullmatch(r"[A-Z][A-Z0-9_]*=[^\"'$`]*", line), f"not plain KEY=VALUE: {line!r}"
        key, value = line.split("=", 1)
        out[key] = value
    return out


def test_unit_runs_as_onda_with_hardening() -> None:
    svc = _unit()["Service"]
    assert svc["User"] == "onda"
    assert svc["Group"] == "onda"
    assert svc["EnvironmentFile"] == "/etc/onda/onda.env"
    assert svc["ExecStart"].startswith("/opt/onda/venv/bin/onda start")
    assert svc["Restart"] == "on-failure"
    assert svc["ProtectSystem"] == "strict"
    assert svc["ProtectHome"] == "yes"
    assert svc["NoNewPrivileges"] == "yes"
    assert svc["PrivateTmp"] == "yes"
    assert svc["StateDirectory"] == "onda"
    assert svc["ReadWritePaths"] == "/var/lib/onda"
    assert svc["StandardOutput"] == "journal"
    assert svc["StandardError"] == "journal"


def test_unit_is_enabled_for_boot() -> None:
    assert _unit()["Install"]["WantedBy"] == "multi-user.target"


def test_env_file_points_home_dir_to_var_lib() -> None:
    assert _env_lines()["ONDA_HOME_DIR"] == "/var/lib/onda"


def test_env_file_keys_are_real_settings() -> None:
    # A typo here would be silently ignored by pydantic-settings (extra="ignore").
    fields = {f"ONDA_{name.upper()}" for name in OndaSettings.model_fields}
    for key in _env_lines():
        if key == "ONDA_START_ARGS":  # consumed by the unit's ExecStart, not a setting
            continue
        assert key in fields, f"{key} is not an OndaSettings field"


def test_network_is_off_but_web_ui_is_on_the_lan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Decision 3b: off until v0.4, only through onda.env (library defaults stay).
    for key in list(os.environ):
        if key.startswith("ONDA_"):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)  # no .env from the repository
    assert OndaSettings().host == "0.0.0.0"
    assert OndaSettings().enable_mdns is True
    for key, value in _env_lines().items():
        monkeypatch.setenv(key, value)
    s = OndaSettings()
    assert s.host == "127.0.0.1"
    assert s.enable_mdns is False
    assert s.web_enabled is True and s.web_host == "0.0.0.0"
    # ONDA_START_ARGS wins over the variables, so it must not turn it back on.
    assert "--host" not in _env_lines()["ONDA_START_ARGS"]


def test_env_file_is_the_only_conffile() -> None:
    assert (DEB / "conffiles").read_text().split() == ["/etc/onda/onda.env"]


def test_postinst_sets_env_permissions() -> None:
    text = (DEB / "postinst").read_text()
    assert "chown root:onda /etc/onda/onda.env" in text
    assert "chmod 0640 /etc/onda/onda.env" in text
    assert "install -D -m 0640" in (DEB / "build.sh").read_text()  # never world-readable


@pytest.mark.parametrize("script", ["postinst", "prerm", "postrm"])
def test_maintainer_scripts_never_delete_node_data(script: str) -> None:
    for line in (DEB / script).read_text().splitlines():
        code = line.split("#", 1)[0]
        assert not ("rm " in code and "/var/lib/onda" in code), f"{script}: {line.strip()}"
        assert "deluser" not in code and "userdel" not in code, f"{script}: {line.strip()}"


@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda p: p.name)
def test_shell_scripts_parse(script: Path) -> None:
    shell = "bash" if script.read_text().startswith("#!/usr/bin/env bash") else "sh"
    assert os.access(script, os.X_OK), f"{script.name} is not executable"
    subprocess.run([shell, "-n", str(script)], check=True)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs /bin/sh")
def test_wrapper_exports_env_without_executing_it(tmp_path: Path) -> None:
    env_file = tmp_path / "onda.env"
    marker = tmp_path / "pwned"
    env_file.write_text(
        "# comment\n"
        "ONDA_HOME_DIR=/var/lib/onda\n"
        "ONDA_START_ARGS=--transport-mode v2\n"
        f"ONDA_LOG_LEVEL=$(touch {marker})\n"
        "ONDA_NAME=from-file\n"
        "NOT_ONDA=x\n"
        "ONDA_bad-key=x\n"
    )
    fake_bin = tmp_path / "fake-onda"
    fake_bin.write_text('#!/bin/sh\nenv | grep "^ONDA_" | sort\necho "args:$*"\n')
    fake_bin.chmod(0o755)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ONDA_ENV_FILE": str(env_file),
        "ONDA_BIN": str(fake_bin),
        "ONDA_NAME": "from-caller",  # caller's environment wins over the file
    }
    out = subprocess.run(
        ["sh", str(DEB / "onda-wrapper.sh"), "info", "--name", "x"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    assert "ONDA_HOME_DIR=/var/lib/onda" in out
    assert "ONDA_NAME=from-caller" in out
    assert f"ONDA_LOG_LEVEL=$(touch {marker})" in out  # literal value, not run
    assert not marker.exists()
    assert not any(line.startswith("ONDA_START_ARGS=") for line in out)
    assert not any(line.startswith("NOT_ONDA") or "bad-key" in line for line in out)
    assert out[-1] == "args:info --name x"


def test_constraints_pin_the_tested_libp2p() -> None:
    pins = dict(
        line.split("==", 1)
        for line in (DEB / "constraints.txt").read_text().splitlines()
        if line and not line.startswith("#")
    )
    assert pins["libp2p"] == "0.6.0"
    assert "onda" not in pins


# ---- v0.3 web UI (M2 web part) ------------------------------------------------

# Settings the first-boot wizard chooses and stores in the node directory.
# Order of precedence (decision D5): CLI flags, then ONDA_* variables, then
# the wizard's choice, then defaults. If onda.env defined any of these, the
# wizard's choice would be silently ignored on every boot.
WIZARD_KEYS = {
    "ONDA_LLM_BACKEND",
    "ONDA_OLLAMA_URL",
    "ONDA_OLLAMA_MODEL",
    "ONDA_OPENAI_COMPAT_URL",
    "ONDA_OPENAI_COMPAT_MODEL",
    "ONDA_OPENAI_COMPAT_API_KEY",
}


def test_env_file_leaves_wizard_settings_alone() -> None:
    fields = {f"ONDA_{name.upper()}" for name in OndaSettings.model_fields}
    assert fields >= WIZARD_KEYS  # the list itself stays in sync with the settings
    defined = set(_env_lines())
    assert not defined & WIZARD_KEYS, f"onda.env must not set {sorted(defined & WIZARD_KEYS)}"
    # ONDA_START_ARGS must not smuggle them in as flags either.
    start_args = _env_lines().get("ONDA_START_ARGS", "")
    for flag in ("--llm-backend", "--ollama-model"):
        assert flag not in start_args


def test_env_file_enables_the_web_ui_on_the_lan() -> None:
    env = _env_lines()
    assert env["ONDA_WEB_ENABLED"] == "true"
    assert env["ONDA_WEB_HOST"] == "0.0.0.0"
    assert "ONDA_WEB_PORT" not in env  # default 7466


def test_build_installs_the_web_extra_pinned() -> None:
    build = (DEB / "build.sh").read_text()
    assert '"${whl}[web]"' in build
    assert '-c "$here/constraints.txt"' in build
    pins = dict(
        line.split("==", 1)
        for line in (DEB / "constraints.txt").read_text().splitlines()
        if line and not line.startswith("#")
    )
    for dist in ("starlette", "hypercorn", "argon2-cffi", "argon2-cffi-bindings", "h2", "segno"):
        assert dist in pins, f"{dist} is not pinned"
