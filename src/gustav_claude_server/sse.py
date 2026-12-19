"""Server-Sent Events of the agent API.

Each event has the field ``event`` (the type) and one ``data`` line with a JSON body. Events have no ``id``.
"""
from __future__ import annotations

import json

from .jsontypes import JsonValue


def encode(event: str, body: JsonValue) -> bytes:
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")
