"""The messages of the agent API.

The schema is the file messages.schema.json of the client library of the Agent Broker, an installed package.
This project keeps no copy. A message that does not agree with its schema is an error.
"""
from __future__ import annotations

import datetime
import json
import re
from functools import lru_cache
from importlib import resources

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

from .jsontypes import JsonObject

BROKER_CLIENT = "gustaw_agent_broker_client"
SCHEMA_FILE = "messages.schema.json"

# SSE event type -> name of the message of the agent API. The server sends `session`, never `agent`.
EVENT_SCHEMAS = {
    "state": "AgentApiStateEvent",
    "status": "AgentApiStatusEvent",
    "reply": "AgentApiReplyEvent",
    "notice": "AgentApiNoticeEvent",
    "log": "AgentApiLogEvent",
    "chat": "AgentApiChatEvent",
}


class MessageError(ValueError):
    """A message does not agree with its schema."""


class SchemaNotFoundError(MessageError):
    """The schema file of the Agent Broker is not found."""


@lru_cache(maxsize=1)
def schema() -> JsonObject:
    """The schema of the messages. Raise SchemaNotFoundError if the client library has no schema file."""
    try:
        text = resources.files(BROKER_CLIENT).joinpath(SCHEMA_FILE).read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError) as exc:
        raise SchemaNotFoundError(f"{SCHEMA_FILE} of the package {BROKER_CLIENT} is not found: {exc}") from None
    root: JsonObject = json.loads(text)
    return root


DATE_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]([01]\d|2[0-3]):[0-5]\d:([0-5]\d|60)(\.\d+)?([Zz]|[+-]([01]\d|2[0-3]):[0-5]\d)",
    re.ASCII)


def is_date_time(value: object) -> bool:
    """True for an RFC 3339 date and time (format ``date-time``). Other types pass.

    jsonschema checks ``date-time`` only with an extra package. This function replaces it.
    It applies the same rule as the client library of the Agent Broker. Second 60 is a leap second.
    """
    if not isinstance(value, str):
        return True
    match = DATE_TIME.fullmatch(value)
    if match is None:
        return False
    text = value.upper().replace("Z", "+00:00")
    if match.group(2) == "60":
        text = text[:17] + "59" + text[19:]
    try:
        datetime.datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def _format_checker() -> FormatChecker:
    checker = FormatChecker()
    checker.checks("date-time")(is_date_time)
    return checker


@lru_cache(maxsize=None)
def _validator(name: str) -> Draft202012Validator:
    root = schema()
    defs = root["$defs"]
    if not isinstance(defs, dict) or name not in defs:
        raise KeyError(f"unknown message '{name}'")
    sub: JsonObject = {"$schema": root["$schema"], "$defs": defs, "$ref": f"#/$defs/{name}"}
    return Draft202012Validator(sub, format_checker=_format_checker())


def validate[T](name: str, message: T) -> T:
    """Check a message against its schema. Return the message."""
    try:
        _validator(name).validate(message)
    except ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path) or "message"
        raise MessageError(f"{name}: {where}: {exc.message}") from None
    return message


def validate_event[T](event: str, body: T) -> T:
    """Check the body of an event of the agent API. `event` is the SSE event type."""
    if event not in EVENT_SCHEMAS:
        raise MessageError(f"unknown event type '{event}'")
    return validate(EVENT_SCHEMAS[event], body)
