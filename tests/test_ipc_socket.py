"""IPC socket start-up: the socket path appears only once it is listening.

Regression test for the bind/listen race: the server used to bind the final
path and call listen() afterwards, so a client that saw the file could get
ECONNREFUSED (seen as a flaky `test_two_nodes_exchange_signed_task`).
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import trio

from onda import ipc
from onda.ipc import IPCClient, IPCServer


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # pytest's tmp_path is too long for AF_UNIX on macOS (104 bytes).
    d = Path(tempfile.mkdtemp(prefix="onda-ipc-", dir="/tmp"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _connectable(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        try:
            s.connect(str(path))
        except OSError:
            return False
        return True


async def _ping(_params: dict[str, Any]) -> dict[str, Any]:
    return {"pong": True}


async def _wait_for(path: Path) -> None:
    with trio.fail_after(5):
        while not path.exists():
            await trio.sleep(0.01)


@pytest.mark.trio
async def test_final_path_appears_listening_and_private(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_path = short_dir / "ipc.sock"
    seen: list[dict[str, Any]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        # The moment before the socket gets its public name.
        seen.append(
            {
                "src": Path(src),
                "dst": Path(dst),
                "dst_exists": Path(dst).exists(),
                "listening": _connectable(Path(src)),
                "mode": stat.S_IMODE(os.stat(src).st_mode),
            }
        )
        real_replace(src, dst)

    monkeypatch.setattr(ipc.os, "replace", spy_replace)

    server = IPCServer(sock_path)
    server.register("ping", _ping)
    async with trio.open_nursery() as nursery:
        nursery.start_soon(server.serve)
        await _wait_for(sock_path)
        assert _connectable(sock_path)
        reply = await trio.to_thread.run_sync(lambda: IPCClient(sock_path).call("ping"))
        assert reply == {"pong": True}
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
        assert not (short_dir / "ipc.tmp").exists()
        nursery.cancel_scope.cancel()

    assert seen == [
        {
            "src": short_dir / "ipc.tmp",
            "dst": sock_path,
            "dst_exists": False,
            "listening": True,
            "mode": 0o600,
        }
    ]
    assert not sock_path.exists()  # removed on shutdown


@pytest.mark.trio
async def test_stale_files_are_replaced(short_dir: Path) -> None:
    sock_path = short_dir / "ipc.sock"
    sock_path.write_text("stale socket from a crashed daemon")
    (short_dir / "ipc.tmp").write_text("stale temporary socket")

    server = IPCServer(sock_path)
    server.register("ping", _ping)
    async with trio.open_nursery() as nursery:
        nursery.start_soon(server.serve)
        with trio.fail_after(5):
            while not _connectable(sock_path):
                await trio.sleep(0.01)
        reply = await trio.to_thread.run_sync(lambda: IPCClient(sock_path).call("ping"))
        assert reply == {"pong": True}
        nursery.cancel_scope.cancel()
    assert sorted(p.name for p in short_dir.iterdir()) == []


@pytest.mark.trio
async def test_failed_start_leaves_no_files(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_replace(src: Any, dst: Any) -> None:
        raise OSError("simulated rename failure")

    monkeypatch.setattr(ipc.os, "replace", broken_replace)
    with pytest.raises(OSError, match="simulated rename failure"):
        await IPCServer(short_dir / "ipc.sock").serve()
    assert sorted(p.name for p in short_dir.iterdir()) == []


def test_tmp_socket_path_never_equals_the_final_path(tmp_path: Path) -> None:
    assert IPCServer(tmp_path / "ipc.sock")._tmp_socket_path() == tmp_path / "ipc.tmp"
    assert IPCServer(tmp_path / "x.tmp")._tmp_socket_path() == tmp_path / "x.tmp~"
    assert IPCServer(tmp_path / "sock")._tmp_socket_path() == tmp_path / "sock.tmp"
