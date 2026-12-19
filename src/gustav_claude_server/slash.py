"""Slash commands in the command text.

A slash command is "/name args" or "/claude name args" at the start of the text.
The prefix "/claude" prevents a collision with the Discord command picker.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from collections.abc import Sequence

from .jsontypes import JsonValue

PREFIX = "claude"
NAME = re.compile(r"/?([A-Za-z0-9_:.-]+)")


@dataclass(frozen=True)
class Slash:
    name: str
    args: str

    @property
    def text(self) -> str:
        """The command as Claude Code reads it."""
        return f"/{self.name} {self.args}".rstrip()


def parse(text: str) -> Slash | None:
    """Return the slash command of a text, or None for a normal prompt."""
    words = text.strip().split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        return None
    match = NAME.fullmatch(words[0])
    if match is None:
        return None             # for example a path: /home/x
    name, rest = match.group(1), words[1] if len(words) > 1 else ""
    if name == PREFIX and rest:
        inner = rest.split(maxsplit=1)
        match = NAME.fullmatch(inner[0])
        if match is None:
            return None
        name, rest = match.group(1), inner[1] if len(inner) > 1 else ""
    return Slash(name, rest.strip())


def names(commands: Sequence[JsonValue]) -> set[str]:
    """The names and aliases of the commands that Claude Code reports."""
    out: set[str] = set()
    for command in commands:
        if isinstance(command, str):
            out.add(command)
        elif isinstance(command, dict):
            name = command.get("name")
            if isinstance(name, str) and name:
                out.add(name)
                aliases = command.get("aliases")
                if isinstance(aliases, list):
                    out.update(a for a in aliases if isinstance(a, str))
    return out
