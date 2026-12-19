"""The type of a JSON or YAML value. Code that has no more exact type uses these."""
from __future__ import annotations

type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]
