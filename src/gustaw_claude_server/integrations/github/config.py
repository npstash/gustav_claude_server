"""The section ``integrations.github`` of the configuration."""
from __future__ import annotations

from dataclasses import dataclass

from ... import config as cfg
from ...jsontypes import JsonValue

SECTION = "integrations.github"


def _text(value: JsonValue) -> None:
    if not isinstance(value, str) or any(char in value for char in "\r\n\0"):
        raise cfg.ConfigError("give a text of one line")


def _non_empty_text(value: JsonValue) -> None:
    _text(value)
    if not value:
        raise cfg.ConfigError("give a non-empty text")


VALIDATORS: dict[str, cfg.Validator] = {
    f"{SECTION}.system": _text,
    f"{SECTION}.key": _non_empty_text,
    f"{SECTION}.commit_name": _text,
    f"{SECTION}.commit_email": _text,
}


@dataclass(frozen=True)
class GitHubConfig:
    """An empty ``system``: no login. An empty ``commit_name`` or ``commit_email``: git gets no such value."""
    system: str
    key: str
    commit_name: str
    commit_email: str


def github_config(conf: cfg.ConfigFile | cfg.StartValues) -> GitHubConfig:
    return GitHubConfig(
        system=conf.get_str(f"{SECTION}.system"),
        key=conf.get_str(f"{SECTION}.key"),
        commit_name=conf.get_str(f"{SECTION}.commit_name"),
        commit_email=conf.get_str(f"{SECTION}.commit_email"),
    )
