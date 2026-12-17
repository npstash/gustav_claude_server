"""Short status texts about the current activity of Claude."""
from __future__ import annotations

import json
import re
from pathlib import PurePath

from .jsontypes import JsonObject, JsonValue

THINKING = "thinking"
SERVER_LANGUAGE = "en"      # the language of each text that the server writes itself


def _obj(value: JsonValue) -> JsonObject:
    """The value if it is a mapping, else an empty mapping."""
    return value if isinstance(value, dict) else {}


def _name(path: JsonValue) -> str:
    text = str(path or "").strip()
    if not text:
        return "a file"
    return PurePath(text.replace("\\", "/")).name or text


def _words(text: str, count: int) -> str:
    words = re.sub(r"[`*_#>\[\]]", "", text).split()
    return " ".join(words[:count])


def describe_tool(name: str, data: JsonObject | None) -> str:
    """A few words about one tool call, for example "editing config.yaml"."""
    data = data or {}
    if name == "Bash":
        return "running a command"          # a command line is not for speech
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return f"editing {_name(data.get('file_path') or data.get('notebook_path'))}"
    if name == "Write":
        return f"writing {_name(data.get('file_path'))}"
    if name == "Read":
        return f"reading {_name(data.get('file_path'))}"
    if name in ("Grep", "Glob"):
        return "searching files"            # a pattern is not for speech
    if name == "WebSearch":
        return "searching the web"
    if name == "WebFetch":
        return "reading a web page"
    if name in ("Task", "Agent"):
        what = _words(str(data.get("description", "")), 4)
        return f"running a subagent: {what}" if what else "running a subagent"
    if name == "TodoWrite":
        return "updating the plan"
    if name.startswith("mcp__"):
        parts = name.split("__")
        return f"using {parts[1] if len(parts) > 1 else name}"
    return f"using {name}"


def approval_line(name: str, data: JsonObject | None) -> str:
    """The log line of an approved action, for example "Approved: Bash git push --force"."""
    data = data or {}
    if name == "Bash":
        detail = str(data.get("command", ""))
    elif "file_path" in data:
        detail = str(data["file_path"])
    elif "url" in data:
        detail = str(data["url"])
    else:
        detail = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    detail = " ".join(detail.split())
    if len(detail) > 300:
        detail = detail[:297] + "..."
    return f"Approved: {name} {detail}".rstrip()


class StatusTracker:
    """Make status texts from the SDK stream. Each method returns a new text or None.

    Each text is a text of the server. Words of Claude give no status: they can be the start of the reply.
    """

    def __init__(self) -> None:
        self.text = ""

    def reset(self) -> None:
        self.text = ""

    def _set(self, text: str) -> str | None:
        text = text.strip()
        if not text or text == self.text:
            return None
        self.text = text
        return text

    def tool(self, name: str, data: JsonObject | None) -> str | None:
        return self._set(describe_tool(name, data))

    def retry(self, attempt: JsonValue, maximum: JsonValue) -> str | None:
        if attempt and maximum:
            return self._set(f"the API failed, retry {attempt} of {maximum}")
        return self._set("the API failed, retrying")

    def stream(self, event: JsonObject) -> str | None:
        """Read one raw API stream event. Only the start of a thinking or tool block gives a status."""
        if event.get("type") != "content_block_start":
            return None
        block = _obj(event.get("content_block"))
        kind = block.get("type")
        if kind == "thinking":
            return self._set(THINKING)
        if kind == "tool_use":
            name = block.get("name", "")
            tool_input = block.get("input")
            return self._set(describe_tool(name if isinstance(name, str) else "", _obj(tool_input) if tool_input else None))
        return None
