"""`onda info` must not look like an open network when nothing is open."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from onda.config import OndaSettings
from onda.node import Node

FLAGS = {"enable_internet", "enable_lan", "enable_bluetooth", "enable_wifi_direct", "enable_proximity"}


async def info(tmp_path: Path, **settings: Any) -> dict[str, Any]:
    node = Node(OndaSettings(home_dir=tmp_path, llm_backend="echo", **settings))
    answer = await node._ipc_info({})
    assert isinstance(answer, dict)
    return answer


@pytest.mark.parametrize(
    ("settings", "network"),
    [
        ({"host": "127.0.0.1", "enable_mdns": False}, "off: reachable from this computer only, not announced"),
        ({"host": "localhost", "enable_mdns": False}, "off: reachable from this computer only, not announced"),
        ({"host": "0.0.0.0", "enable_mdns": False}, "on: reachable at 0.0.0.0:9001"),
        ({"host": "0.0.0.0"}, "on: reachable at 0.0.0.0:9001, announced on the local network"),
        ({"host": "127.0.0.1"}, "on: reachable at this computer only, announced on the local network"),
    ],
)
async def test_v1(tmp_path: Path, settings: dict[str, Any], network: str) -> None:
    answer = await info(tmp_path, **settings)
    assert answer["network"] == network
    assert not FLAGS & set(answer["settings"])


async def test_v2(tmp_path: Path) -> None:
    answer = await info(tmp_path, transport_mode="v2")
    assert answer["network"] == "on: transports internet, lan"
    assert set(answer["settings"]) >= FLAGS
    answer = await info(tmp_path, transport_mode="v2", enable_internet=False, enable_lan=False)
    assert answer["network"] == "off: no transport enabled"
