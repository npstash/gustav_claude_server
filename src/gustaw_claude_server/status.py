"""Short status texts about the current activity of Claude."""
from __future__ import annotations

import json
import re
from pathlib import PurePath

from .jsontypes import JsonObject, JsonValue

CUT_WORDS = 6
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


_OPEN = "\"'`([{<"
_CLOSE = "\"'`)]}>,.;:!?"
_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def _speakable_word(word: str) -> str:
    """A path gives its last part, a URL gives "a link". Other words stay."""
    core = word.lstrip(_OPEN).rstrip(_CLOSE)
    if _URL.match(core):
        short = "a link"
    elif core.startswith(("/", "~/", "./", "../")) or len(re.findall(r"[/\\]", core)) >= 2:
        parts = [part for part in re.split(r"[/\\]", core) if part and part not in (".", "..", "~")]
        if not parts:
            return word
        short = parts[-1]
    else:
        return word
    start = len(word) - len(word.lstrip(_OPEN))
    return word[:start] + short + word[start + len(core):]


def speakable(text: str) -> str:
    """The text with each path shortened to its last part and each URL replaced: a status text is for speech."""
    return " ".join(_speakable_word(word) for word in text.split())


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
    """Make status texts from the SDK stream. ``update()`` returns a new text or None."""

    def __init__(self) -> None:
        self.text = ""
        self.language: str | None = None    # of the last text: SERVER_LANGUAGE, or None for words of Claude
        self._block = ""
        self._block_sent = False

    def reset(self) -> None:
        self.text = ""
        self._block = ""
        self._block_sent = False

    def _set(self, text: str, language: str | None = SERVER_LANGUAGE) -> str | None:
        text = text.strip()
        if not text or text == self.text:
            return None
        self.text = text
        self.language = language
        return text

    def tool(self, name: str, data: JsonObject | None) -> str | None:
        return self._set(describe_tool(name, data))

    def retry(self, attempt: JsonValue, maximum: JsonValue) -> str | None:
        if attempt and maximum:
            return self._set(f"the API failed, retry {attempt} of {maximum}")
        return self._set("the API failed, retrying")

    def stream(self, event: JsonObject) -> str | None:
        """Read one raw API stream event."""
        kind = event.get("type")
        if kind == "content_block_start":
            block = _obj(event.get("content_block"))
            self._block = ""
            self._block_sent = False
            if block.get("type") == "tool_use":
                name = block.get("name", "")
                tool_input = block.get("input")
                return self._set(describe_tool(name if isinstance(name, str) else "", _obj(tool_input) if tool_input else None))
            return None
        if kind == "content_block_delta":
            delta = _obj(event.get("delta"))
            piece = delta.get("thinking") if delta.get("type") == "thinking_delta" else (
                delta.get("text") if delta.get("type") == "text_delta" else None)
            if not isinstance(piece, str) or self._block_sent:
                return None
            self._block += piece
            if len(self._block.split()) > CUT_WORDS:
                self._block_sent = True
                return self._set(_words(speakable(self._block), CUT_WORDS), None)
            return None
        if kind == "content_block_stop":
            if not self._block_sent and self._block.strip():
                self._block_sent = True
                return self._set(_words(speakable(self._block), CUT_WORDS), None)
        return None
