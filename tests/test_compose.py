"""Tests of compose.yaml: the networks of the container."""
from __future__ import annotations

from pathlib import Path

from ruamel.yaml import YAML

COMPOSE = Path(__file__).resolve().parents[1] / "compose.yaml"


def section(data: object, key: str) -> dict[str, object]:
    assert isinstance(data, dict)
    value = data[key]
    assert isinstance(value, dict)
    return value


def test_container_is_only_in_the_network_agents() -> None:
    compose: object = YAML(typ="safe").load(COMPOSE.read_text())
    server = section(data=section(data=compose, key="services"), key="server")
    assert server["networks"] == ["agents"]
    assert "ports" not in server and "network_mode" not in server
    assert section(data=compose, key="networks") == {"agents": {"name": "agents"}}
