"""CLI and ONDA_* environment variables (issue #11) and the settings fixture (#15).

`onda start` and the client commands must let ONDA_* variables apply to
options that were not given on the command line; an option that *is* given
still wins. With no ONDA_* variables the result is exactly the v0.1/v0.2
behaviour.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from onda import cli
from onda.config import OndaSettings


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    # `make test-no-llm` sets ONDA_LLM_BACKEND; start from no ONDA_* at all.
    for key in list(os.environ):
        if key.startswith("ONDA_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("ONDA_HOME_DIR", str(tmp_path / "home"))
    return monkeypatch


@pytest.fixture
def captured_start(monkeypatch: pytest.MonkeyPatch) -> list[OndaSettings]:
    """Run `onda start` up to the point where the node would start."""

    seen: list[OndaSettings] = []

    class FakeNode:
        def __init__(self, settings: OndaSettings) -> None:
            seen.append(settings)
            self.identity = SimpleNamespace(did="did:key:z6MkTest")

        async def run(self) -> None:  # pragma: no cover - never awaited
            pass

    monkeypatch.setattr(cli, "Node", FakeNode)
    monkeypatch.setattr(cli.trio, "run", lambda *a, **k: None)
    return seen


@pytest.fixture
def captured_client(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    paths: list[Path] = []

    class FakeClient:
        def __init__(self, socket_path: Path, **_: Any) -> None:
            paths.append(socket_path)

        def call(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(cli, "IPCClient", FakeClient)
    return paths


def _invoke(args: list[str]) -> None:
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output


START_ENV = {
    "ONDA_NAME": "envnode",
    "ONDA_PORT": "9123",
    "ONDA_HOST": "127.0.0.1",
    "ONDA_ENABLE_MDNS": "false",
    "ONDA_ENABLE_ENCRYPTION": "true",
    "ONDA_TRANSPORT_MODE": "v2",
    "ONDA_ENABLE_BLUETOOTH": "true",
    "ONDA_ENABLE_WIFI_DIRECT": "true",
    "ONDA_ENABLE_PROXIMITY": "true",
    "ONDA_LOG_LEVEL": "DEBUG",
}


def _start_fields(s: OndaSettings) -> dict[str, Any]:
    return {
        "name": s.name,
        "port": s.port,
        "host": s.host,
        "enable_mdns": s.enable_mdns,
        "enable_encryption": s.enable_encryption,
        "transport_mode": s.transport_mode,
        "enable_bluetooth": s.enable_bluetooth,
        "enable_wifi_direct": s.enable_wifi_direct,
        "enable_proximity": s.enable_proximity,
        "log_level": s.log_level,
    }


V01_DEFAULTS = {
    "name": "default",
    "port": 9001,
    "host": "0.0.0.0",
    "enable_mdns": True,
    "enable_encryption": False,
    "transport_mode": "v1",
    "enable_bluetooth": False,
    "enable_wifi_direct": False,
    "enable_proximity": False,
    "log_level": "INFO",
}


def test_start_without_env_keeps_v01_defaults(
    clean_env: pytest.MonkeyPatch, captured_start: list[OndaSettings]
) -> None:
    _invoke(["start"])
    assert _start_fields(captured_start[0]) == V01_DEFAULTS


def test_start_reads_env_when_flags_are_absent(
    clean_env: pytest.MonkeyPatch, captured_start: list[OndaSettings]
) -> None:
    for key, value in START_ENV.items():
        clean_env.setenv(key, value)
    _invoke(["start"])
    assert _start_fields(captured_start[0]) == {
        "name": "envnode",
        "port": 9123,
        "host": "127.0.0.1",
        "enable_mdns": False,
        "enable_encryption": True,
        "transport_mode": "v2",
        "enable_bluetooth": True,
        "enable_wifi_direct": True,
        "enable_proximity": True,
        "log_level": "DEBUG",
    }


def test_start_flags_beat_env(
    clean_env: pytest.MonkeyPatch, captured_start: list[OndaSettings]
) -> None:
    for key, value in {**START_ENV, "ONDA_ENABLE_MDNS": "true", "ONDA_ENABLE_ENCRYPTION": "false"}.items():
        clean_env.setenv(key, value)
    _invoke(
        [
            "start",
            "--name",
            "flagnode",
            "--port",
            "9200",
            "--host",
            "0.0.0.0",
            "--no-mdns",
            "--encrypt",
            "--transport-mode",
            "v1",
            "--log-level",
            "WARNING",
        ]
    )
    fields = _start_fields(captured_start[0])
    assert fields["name"] == "flagnode"
    assert fields["port"] == 9200
    assert fields["host"] == "0.0.0.0"
    assert fields["enable_mdns"] is False
    assert fields["enable_encryption"] is True
    assert fields["transport_mode"] == "v1"
    assert fields["log_level"] == "WARNING"


def test_start_flag_equal_to_default_still_wins(
    clean_env: pytest.MonkeyPatch, captured_start: list[OndaSettings]
) -> None:
    # Giving `--port 9001` explicitly must override ONDA_PORT, even though
    # 9001 is also the default: the source matters, not the value.
    clean_env.setenv("ONDA_PORT", "9123")
    _invoke(["start", "--port", "9001"])
    assert captured_start[0].port == 9001


@pytest.mark.parametrize("command", ["info", "peers", "recv"])
def test_client_commands_use_onda_name(
    clean_env: pytest.MonkeyPatch, captured_client: list[Path], tmp_path: Path, command: str
) -> None:
    clean_env.setenv("ONDA_NAME", "envnode")
    _invoke([command])
    _invoke([command, "--name", "flagnode"])
    home = tmp_path / "home"
    assert captured_client == [home / "envnode" / "ipc.sock", home / "flagnode" / "ipc.sock"]


def test_client_commands_without_env_use_default_name(
    clean_env: pytest.MonkeyPatch, captured_client: list[Path], tmp_path: Path
) -> None:
    _invoke(["remember", "hello"])
    # `ask` exits 1 ("no answers received") with the fake client: only the
    # socket path matters here.
    CliRunner().invoke(cli.app, ["ask", "hello?"])
    default_sock = tmp_path / "home" / "default" / "ipc.sock"
    assert captured_client == [default_sock, default_sock]


def test_init_uses_onda_name(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clean_env.setenv("ONDA_NAME", "envnode")
    _invoke(["init"])
    assert (tmp_path / "home" / "envnode" / "identity.json").exists()
    assert not (tmp_path / "home" / "default").exists()


def test_direct_calls_outside_the_cli_are_unchanged(clean_env: pytest.MonkeyPatch) -> None:
    # No Click context: values are passed through as explicit overrides.
    clean_env.setenv("ONDA_PORT", "9123")
    s = cli._settings_from_args(name="x", port=9001)
    assert (s.name, s.port) == ("x", 9001)


def test_settings_factory_default_is_valid(settings_factory: Callable[..., OndaSettings]) -> None:
    # Issue #15: the fixture used port=0, which OndaSettings rejects (ge=1).
    s = settings_factory()
    assert 1 <= s.port <= 65535
    assert s.llm_backend == "echo"
