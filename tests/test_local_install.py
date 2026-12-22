"""One-command installer: configuration, service files, update, uninstall.

The service manager is faked here; packaging/install/e2e.py runs the real
one on CI runners.
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from onda import local_install as li
from onda.cli import app

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packaging" / "install" / "install.sh"


class Service:
    """Stands for launchd/systemd: which version runs, and which ones start."""

    def __init__(self, paths: li.Paths, monkeypatch: pytest.MonkeyPatch) -> None:
        self.running: str | None = None
        self.broken: set[str] = set()
        self.foreign = False
        self.calls: list[str] = []

        def start(p: li.Paths) -> None:
            self.calls.append("start")
            self.running = p.current.resolve().name

        def stop(p: li.Paths) -> None:
            self.calls.append("stop")
            self.running = None

        def remove(p: li.Paths) -> None:
            stop(p)
            self.calls.append("remove")

        monkeypatch.setattr(li, "start_service", start)
        monkeypatch.setattr(li, "stop_service", stop)
        monkeypatch.setattr(li, "remove_service", remove)
        monkeypatch.setattr(li, "web_answers", lambda port: self.foreign)
        monkeypatch.setattr(li, "wait_until_ready", lambda port: self.running not in self.broken)
        monkeypatch.setattr(li, "_setup_code", lambda path: "ABCD-EFGH")


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> li.Paths:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)  # no .env of the repository
    for key in [k for k in os.environ if k.startswith("ONDA_")]:
        monkeypatch.delenv(key)
    # finish() edits os.environ, as the real one-shot process may.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    return li.Paths(tmp_path, "linux")


@pytest.fixture
def service(paths: li.Paths, monkeypatch: pytest.MonkeyPatch) -> Service:
    return Service(paths, monkeypatch)


def version(paths: li.Paths, name: str) -> Path:
    path = paths.versions / name
    path.mkdir(parents=True)
    return path


def finish(paths: li.Paths, v: Path, **kw: object) -> str:
    out: list[str] = []
    li.finish(paths, v, open_page=False, say=out.append, **kw)  # type: ignore[arg-type]  # test shorthand
    return "\n".join(out)


def data_files(paths: li.Paths) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in paths.data.rglob("*") if p.is_file()}


# ---- Install and update ---------------------------------------------------------


def test_install_configures_a_private_node(paths: li.Paths, service: Service) -> None:
    text = finish(paths, version(paths, "a"), model="small:1b")
    env = li.read_env(paths.env_file)
    assert env["ONDA_HOST"] == "127.0.0.1"
    assert env["ONDA_ENABLE_MDNS"] == "false"
    assert env["ONDA_ENFORCE_LOCAL_LLM"] == "true"
    assert env["ONDA_WEB_HOST"] == "127.0.0.1"
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    assert paths.data.stat().st_mode & 0o777 == 0o700
    assert (paths.data / "default" / "identity.json").exists()
    wizard = json.loads((paths.data / "default" / "wizard.json").read_text())
    assert wizard["llm"]["ollama_model"] == "small:1b"
    assert service.running == "a"
    assert "ABCD-EFGH" in text and "did:key:" in text


def test_model_is_not_fixed_in_the_environment(paths: li.Paths, service: Service) -> None:
    # In onda.env it would lock the choice on the page (decision D5).
    finish(paths, version(paths, "a"), model="small:1b")
    assert not {"ONDA_OLLAMA_MODEL", "ONDA_LLM_BACKEND"} & li.read_env(paths.env_file).keys()


def test_variables_of_the_terminal_do_not_count(paths: li.Paths, service: Service) -> None:
    os.environ["ONDA_NAME"] = "other"
    finish(paths, version(paths, "a"))
    assert (paths.data / "default").is_dir() and not (paths.data / "other").exists()


def test_update_keeps_identity_and_settings(paths: li.Paths, service: Service) -> None:
    finish(paths, version(paths, "a"), model="small:1b", web_host="0.0.0.0")
    with paths.env_file.open("a") as fh:
        fh.write("# mine\n")
    before = data_files(paths)
    finish(paths, version(paths, "b"))
    assert data_files(paths) == before
    assert service.running == "b"
    assert [p.name for p in paths.versions.iterdir()] == ["b"]


def test_changing_access_edits_one_line(paths: li.Paths, service: Service) -> None:
    li.configure_env(paths, None)
    before = paths.env_file.read_text().splitlines()
    li.configure_env(paths, "0.0.0.0")
    after = paths.env_file.read_text().splitlines()
    assert [(a, b) for a, b in zip(before, after, strict=True) if a != b] == [
        ("ONDA_WEB_HOST=127.0.0.1", "ONDA_WEB_HOST=0.0.0.0")
    ]


def test_failed_update_goes_back(paths: li.Paths, service: Service) -> None:
    finish(paths, version(paths, "a"))
    service.broken.add("b")
    with pytest.raises(li.InstallError, match="previous version is running"):
        finish(paths, version(paths, "b"))
    assert service.running == "a" and paths.current.resolve().name == "a"


def test_failed_first_install_leaves_no_service(paths: li.Paths, service: Service) -> None:
    service.broken.add("a")
    with pytest.raises(li.InstallError, match="is kept"):
        finish(paths, version(paths, "a"))
    assert service.calls[-1] == "remove"
    assert not paths.command.exists() and not paths.current.is_symlink()


def test_failed_rollback_shows_both_errors(
    paths: li.Paths, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_service(_paths: li.Paths) -> None:
        raise li.InstallError("launchctl is broken")

    service.broken.add("a")
    monkeypatch.setattr(li, "remove_service", no_service)
    with pytest.raises(li.InstallError, match="(?s)does not start.*launchctl is broken"):
        finish(paths, version(paths, "a"))


def test_another_onda_on_the_port_is_not_taken_for_ours(paths: li.Paths, service: Service) -> None:
    service.foreign = True
    with pytest.raises(li.InstallError, match="another Onda"):
        finish(paths, version(paths, "a"))
    assert "start" not in service.calls


def test_someone_elses_command_is_not_overwritten(paths: li.Paths, service: Service) -> None:
    paths.command.parent.mkdir(parents=True)
    paths.command.write_text("#!/bin/sh\necho mine\n")
    with pytest.raises(li.InstallError, match="not from this installer"):
        finish(paths, version(paths, "a"))
    assert "mine" in paths.command.read_text() and service.calls == []


# ---- Uninstall --------------------------------------------------------------------


def test_uninstall_keeps_the_data(
    paths: li.Paths, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = version(paths, "a")
    finish(paths, v, model="small:1b")
    before = data_files(paths)
    monkeypatch.setattr(sys, "prefix", str(v))
    li.uninstall(paths, delete_data=False, confirm_name=lambda _t: "", say=lambda _t: None)
    assert data_files(paths) == before
    assert not paths.share.exists() and not paths.command.exists()
    assert service.running is None


def test_delete_data_asks_for_the_name(
    paths: li.Paths, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = version(paths, "a")
    finish(paths, v)
    other = paths.data / "second-node"  # started by hand, not ours
    other.mkdir()
    monkeypatch.setattr(sys, "prefix", str(v))
    for wrong in ("", "yes"):
        with pytest.raises(li.InstallError, match="nothing was removed"):
            li.uninstall(paths, delete_data=True, confirm_name=lambda _t, w=wrong: w)
    assert service.running == "a" and paths.share.exists()
    li.uninstall(paths, delete_data=True, confirm_name=lambda _t: "default", say=lambda _t: None)
    assert [p.name for p in paths.data.iterdir()] == ["second-node"]


def test_delete_data_already_gone(
    paths: li.Paths, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = version(paths, "a")
    finish(paths, v)
    shutil.rmtree(paths.data / "default")
    monkeypatch.setattr(sys, "prefix", str(v))
    li.uninstall(paths, delete_data=True, confirm_name=lambda _t: "default", say=lambda _t: None)
    assert not paths.share.exists() and not paths.data.exists()


def test_uninstall_refuses_other_installs(paths: li.Paths) -> None:
    # Here onda runs from the repository's .venv.
    r = CliRunner().invoke(app, ["uninstall"])
    assert r.exit_code == 1
    assert "not installed with the one-command installer" in r.output


# ---- Files ------------------------------------------------------------------------


def test_service_files() -> None:
    mac = li.Paths(Path("/Users/a b"), "darwin")
    plist = plistlib.loads(li.agent_plist(mac))
    assert plist["ProgramArguments"][0] == "/Users/a b/.local/share/onda/current/bin/python"
    assert plist["ProgramArguments"][-2:] == ["run", "start"]
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] == {"SuccessfulExit": False}
    assert mac.service_file.name == plist["Label"] + ".plist"
    unit = li.unit_text(li.Paths(Path("/home/a b%"), "linux"))
    assert 'ExecStart="/home/a b%%/.local/share/onda/current/bin/python" -P' in unit
    assert "WantedBy=default.target" in unit


def test_command_works_with_an_odd_home(tmp_path: Path) -> None:
    paths = li.Paths(tmp_path / "it's a $HOME", "linux")
    python = paths.current / "bin" / "python"
    li.write_file(python, '#!/bin/sh\nprintf "%s|" "$@"\n', 0o755)
    li.write_file(paths.command, li.command_text(paths), 0o755)
    r = subprocess.run([paths.command, "ask", "a b"], capture_output=True, text=True, check=True)
    assert r.stdout == "-P|-m|onda.local_install|run|ask|a b|"


def test_env_file_is_never_run_as_shell(tmp_path: Path) -> None:
    f = tmp_path / "onda.env"
    f.write_text("# x\nONDA_NAME=$(id)\n PATH=/evil\nONDA_WEB_HOST=0.0.0.0 \nbad line\n")
    assert li.read_env(f) == {"ONDA_NAME": "$(id)", "ONDA_WEB_HOST": "0.0.0.0"}


# ---- install.sh ---------------------------------------------------------------------


def test_script_cut_half_way_runs_nothing() -> None:
    lines = SCRIPT.read_text().rstrip().splitlines()
    assert lines[-1] == 'main "$@"'
    r = subprocess.run(
        ["sh", "-s", "--", "--help"], input="\n".join(lines[:-1]), capture_output=True, text=True, check=True
    )  # fmt: skip
    assert r.stdout == "" and r.stderr == ""


def test_script_and_program_agree() -> None:
    script = SCRIPT.read_text()
    text = subprocess.run(["sh", SCRIPT, "--help"], capture_output=True, text=True, check=True)
    assert "--model" in text.stdout
    from onda.config import OndaSettings

    fields = OndaSettings.model_fields
    assert f"WEB_PORT={fields['web_port'].default}\n" in script
    assert f"P2P_PORT={fields['port'].default}\n" in script
    assert "sudo " not in re.sub(r"(?m)^\s*#.*$", "", script).replace("sudo apt remove onda", "")


def test_release_script_lists_every_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("bundle", ROOT / "packaging/release/bundle.py")
    assert spec is not None and spec.loader is not None
    bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bundle)
    onda = "onda-0.3.0-py3-none-any.whl"
    intel = "cryptography-51.0.1-cp311-abi3-macosx_11_0_x86_64.whl"
    names = [onda, intel]
    for target in bundle.TARGETS:
        names += [f"uv-{target}.gz", f"requirements-{target}.txt"]
    for name in names:
        (tmp_path / name).write_text(name)
    bundle.write_installer(tmp_path)
    script = (tmp_path / "install.sh").read_text()
    assert "@" not in re.sub(r'"\$@"', "", script)
    assert 'VERSION="0.3.0"' in script
    for target in bundle.TARGETS:
        listed = re.findall(rf"(?m)^{target} ([0-9a-f]{{64}}) (\S+)$", script)
        assert all(bundle.sha256(tmp_path / name) == digest for digest, name in listed)
        assert (intel in dict((n, d) for d, n in listed)) == (target == "macos-x86_64")
        assert {n for _, n in listed} >= {onda, f"uv-{target}.gz", f"requirements-{target}.txt"}
