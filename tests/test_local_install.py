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
    monkeypatch.setattr(li, "system_language", lambda: "en")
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


# ---- Last messages: phone, command, language ----------------------------------------


@pytest.fixture
def lan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(li.phone, "lan_address", lambda: "192.168.1.5")


def test_phone_gets_a_qr_code_with_the_setup_code(
    paths: li.Paths, service: Service, lan: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(li.phone, "terminal_qr", lambda text, below: f"<{text}>")
    text = finish(paths, version(paths, "a"), web_host="0.0.0.0")
    # Address and code right under it, for when it cannot be read.
    assert (
        "<http://192.168.1.5:7466/#setup=ABCD-EFGH>\n"
        "Address: http://192.168.1.5:7466/\n"
        "Setup code: ABCD-EFGH\n"
        "On your phone, scan the QR code, or open the address and type the code.\n"
    ) in text

    # Set up already: no code any more. And here the browser opens.
    monkeypatch.setattr(li, "_setup_code", lambda path: None)
    opened: list[str] = []
    monkeypatch.setattr(li, "_open_browser", lambda _p, url: opened.append(url) or True)
    out: list[str] = []
    li.finish(paths, version(paths, "b"), say=out.append)
    assert "<http://192.168.1.5:7466/>\nAddress: http://192.168.1.5:7466/\n" in "\n".join(out)
    assert "Setup code" not in "\n".join(out)
    assert "The browser has opened here; on your phone, scan the QR code" in "\n".join(out)
    assert opened == ["http://127.0.0.1:7466/"]


def test_phone_without_a_qr_code_gets_the_address(
    paths: li.Paths, service: Service, lan: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(li.phone, "terminal_qr", lambda text, below: None)
    text = finish(paths, version(paths, "a"), web_host="0.0.0.0")
    assert "Address: http://192.168.1.5:7466/\nSetup code: ABCD-EFGH\n" in text
    assert "On your phone, open the address and type the code." in text
    assert "QR code" not in text  # not "QR": the random DID may contain it


@pytest.mark.parametrize(("columns", "rows"), [(80, 24), (60, 100), (200, 40)])
def test_small_window_gets_address_and_code_instead_of_a_cut_qr_code(
    paths: li.Paths,
    service: Service,
    lan: None,
    monkeypatch: pytest.MonkeyPatch,
    columns: int,
    rows: int,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", str(columns))
    monkeypatch.setenv("LINES", str(rows))
    text = finish(paths, version(paths, "a"), web_host="0.0.0.0")
    assert "\x1b" not in text
    assert "enlarge the window to at least 74 x 42 (columns x rows)" in text
    assert "Address: http://192.168.1.5:7466/\nSetup code: ABCD-EFGH\n" in text

    monkeypatch.setenv("COLUMNS", "74")
    monkeypatch.setenv("LINES", "42")
    text = finish(paths, version(paths, "b"), web_host="0.0.0.0")
    assert "\x1b[48;5;16m" in text and "enlarge" not in text
    assert "\x1b[0m\nAddress: http://192.168.1.5:7466/\nSetup code: ABCD-EFGH\n" in text


def test_no_phone_when_only_this_computer(paths: li.Paths, service: Service, lan: None) -> None:
    text = finish(paths, version(paths, "a"))
    assert "192.168.1.5" not in text and "your phone" not in text


def test_uninstall_command_can_be_typed_as_it_is(paths: li.Paths, service: Service) -> None:
    os.environ["PATH"] = "/usr/bin"
    text = finish(paths, version(paths, "a"))
    assert f"To remove it: {paths.command} uninstall" in text
    os.environ["PATH"] = f"/usr/bin:{paths.command.parent}"
    assert "To remove it: onda uninstall" in finish(paths, version(paths, "b"))


@pytest.mark.parametrize(
    ("answer", "code", "said"),
    [("yes\n", 0, False), ("no\n", 0, True), ("", 1, True), (None, 0, True)],
)
def test_linger_is_suggested_only_when_it_is_off(
    paths: li.Paths,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    answer: str | None,
    code: int,
    said: bool,
) -> None:
    asked: list[tuple[str, ...]] = []

    def call(*cmd: str) -> subprocess.CompletedProcess[str]:
        asked.append(cmd)
        if answer is None:
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, code, answer, "")

    monkeypatch.setattr(li, "_call", call)
    text = finish(paths, version(paths, "a"))
    assert asked == [("loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value")]
    assert ("while you are logged in" in text) is said
    assert ("enable-linger" in text) is said


def test_messages_in_italian(
    paths: li.Paths, service: Service, lan: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(li, "system_language", lambda: "it")
    monkeypatch.setattr(li.phone, "terminal_qr", lambda text, below: "<QR>")
    text = finish(paths, version(paths, "a"), web_host="0.0.0.0")
    assert "Onda è pronta" in text and "Codice di setup: ABCD-EFGH" in text
    assert "Dal telefono inquadra il QR" in text
    assert not re.search(r"\b(your|setup code|remove|phone)\b", text, re.IGNORECASE)


APPLE = '(\n    "it-IT",\n    "en-IT"\n)\n'


@pytest.mark.parametrize(
    ("env", "apple", "language"),
    [
        ({"LANG": "it_IT.UTF-8"}, None, "it"),
        ({"LANG": "de_DE.UTF-8"}, None, "en"),
        ({}, None, "en"),
        ({"LANG": "it_IT.UTF-8", "LC_ALL": "C"}, None, "en"),
        ({"LANG": "en_US.UTF-8", "LC_MESSAGES": "it_IT.UTF-8"}, None, "it"),
        ({"LANG": "en_US.UTF-8"}, APPLE, "it"),
        ({"LANG": "it_IT.UTF-8"}, "(\n    en\n)\n", "en"),
        ({"LANG": "it_IT.UTF-8"}, "", "it"),
    ],
)
def test_script_and_program_choose_the_same_language(
    env: dict[str, str],
    apple: str | None,
    language: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("LANG", "LC_ALL", "LC_MESSAGES"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Stand-ins for the two commands the choice depends on.
    system = "Linux" if apple is None else "Darwin"
    (tmp_path / "apple").write_text(apple or "")
    li.write_file(tmp_path / "bin" / "uname", f"#!/bin/sh\necho {system}\n", 0o755)
    li.write_file(tmp_path / "bin" / "defaults", f"#!/bin/sh\ncat '{tmp_path}/apple'\n", 0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr(sys, "platform", system.lower())

    li.system_language.cache_clear()
    assert li.system_language() == language
    li.system_language.cache_clear()
    r = subprocess.run(["sh", SCRIPT, "--help"], capture_output=True, text=True, check=True)
    assert r.stdout.startswith("Uso:" if language == "it" else "Usage:")


def test_the_page_names_commands_that_work_here() -> None:
    mac, linux = li.Paths(Path("/Users/ada"), "darwin"), li.Paths(Path("/home/ada"), "linux")
    on_mac = li.owner_commands(mac, mac.versions / "a")
    assert on_mac["onda"] == "~/.local/bin/onda" and "launchctl" in on_mac["restart"]
    on_linux = li.owner_commands(linux, linux.versions / "a")
    assert "--user" in on_linux["restart"]
    assert "ada" not in str([on_mac, on_linux])  # shown before the login
    deb = li.owner_commands(linux, Path("/opt/onda/venv"))
    assert deb["onda"] == "sudo -u onda onda" and deb["env_file"] == "/etc/onda/onda.env"
    assert li.owner_commands(linux, Path("/home/ada/onda/.venv"))["onda"] == "onda"

    # Nothing written in the texts themselves, and every placeholder is known.
    texts = (ROOT / "src/onda/web/static/i18n.json").read_text()
    assert not re.search(r"sudo|/etc/onda|systemctl", texts)
    assert {"{onda}", "{env_file}", "{restart}"} <= set(re.findall(r"\{\w+\}", texts))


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
    for lang in ("C", "it_IT.UTF-8"):
        env = {**os.environ, "LC_ALL": lang}
        text = subprocess.run(["sh", SCRIPT, "--help"], env=env, capture_output=True, text=True, check=True)
        assert set(re.findall(r"--[a-z-]+", text.stdout)) == {
            "--model", "--lan", "--local", "--no-open", "--help"
        }  # fmt: skip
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
