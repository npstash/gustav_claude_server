"""A fake Claude Agent SDK client and the messages that it sends."""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    Message,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)
from claude_agent_sdk.types import AssistantMessageError

from gustav_claude_server.jsontypes import JsonObject, JsonValue

END = object()
UNKNOWN_SESSION = "No conversation found with session ID"
# The text of the ResultError that connect of claude_agent_sdk 0.2.159 raises for an unknown resume ID.
CONNECT_ERROR = "Claude Code returned an error result: " + UNKNOWN_SESSION + ": {resume} (exit code: 1)"


def init(session_id: str) -> SystemMessage:
    return SystemMessage("init", {"type": "system", "subtype": "init", "session_id": session_id})


def result(session_id: str, text: str | None = "done", *, error: bool = False, subtype: str = "success",
           terminal: str | None = "completed", errors: list[str] | None = None) -> ResultMessage:
    return ResultMessage(subtype=subtype, duration_ms=1, duration_api_ms=1, is_error=error, num_turns=1,
                         session_id=session_id, result=text, terminal_reason=terminal, errors=errors)


def thinking(session_id: str, text: str) -> list[StreamEvent]:
    return [
        StreamEvent("u1", session_id, {"type": "content_block_start", "index": 0,
                                       "content_block": {"type": "thinking", "thinking": ""}}),
        StreamEvent("u2", session_id, {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "thinking_delta", "thinking": text}}),
        StreamEvent("u3", session_id, {"type": "content_block_stop", "index": 0}),
    ]


def text_stream(session_id: str, value: str) -> list[StreamEvent]:
    """The stream events of a text block: Claude Code sends them before the complete message."""
    return [
        StreamEvent("u1", session_id, {"type": "content_block_start", "index": 0,
                                       "content_block": {"type": "text", "text": ""}}),
        StreamEvent("u2", session_id, {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "text_delta", "text": value}}),
        StreamEvent("u3", session_id, {"type": "content_block_stop", "index": 0}),
    ]


def tool(session_id: str, name: str, data: JsonObject) -> AssistantMessage:
    return AssistantMessage([ToolUseBlock("t1", name, data)], "model", session_id=session_id)


def text(session_id: str, value: str, error: AssistantMessageError | None = None) -> AssistantMessage:
    return AssistantMessage([TextBlock(value)], "model", session_id=session_id, error=error)


class Behaviour:
    """What the fake Claude does. Override ``answer`` in a test."""

    def __init__(self) -> None:
        self.connect_errors: list[Exception | None] = []   # one item for each connect, in order
        self.connect_gate: asyncio.Event | None = None      # connect waits for this event
        self.disconnect_gate: asyncio.Event | None = None   # disconnect waits for this event
        self.session_ids: list[str] = []
        self.clients: list[FakeClient] = []
        self.unknown_sessions: set[str] = set()
        self.refuse_unknown_at_connect = False              # connect raises for an unknown session
        self.on_connect: Callable[[FakeClient], None] | None = None   # runs after each connect and each new chat
        # A test replaces ``answer``: it gives the messages that Claude sends for a prompt.
        self.answer: Callable[[FakeClient, str], list[Message]] = self.default_answer
        # The slash commands that get_server_info reports, in the format of Claude Code.
        self.commands: list[JsonValue] = [{"name": "compact"}, {"name": "model"}, {"name": "effort"},
                                          {"name": "clear", "aliases": ["reset", "new"]}]

    def new_session_id(self, resume: str | None, chat_id: str | None = None) -> str:
        """The Claude session ID of a new process: the resumed chat, else the given ID of a new chat."""
        if resume and resume not in self.unknown_sessions:
            return resume
        sid = chat_id if chat_id and not resume else str(uuid.uuid4())
        self.session_ids.append(sid)
        return sid

    def default_answer(self, client: FakeClient, prompt: str) -> list[Message]:
        if prompt == "/clear":
            return client.clear()
        sid = client.session_id
        return [init(sid), *thinking(sid, "Let me look at the configuration file now please"),
                tool(sid, "Edit", {"file_path": "C:/repo/config.yaml"}),
                text(sid, "All good."), result(sid, "All good. The file is fixed.")]


class FakeClient:
    def __init__(self, options: ClaudeAgentOptions, behaviour: Behaviour):
        self.options = options
        self.behaviour = behaviour
        self.queue: asyncio.Queue[Message | BaseException | object] = asyncio.Queue()
        self.prompts: list[str] = []
        self.connected = False
        self.disconnected = False
        self.interrupted = False
        self.session_id: str = ""
        self.models: list[str | None] = []
        behaviour.clients.append(self)

    async def connect(self) -> None:
        if self.behaviour.connect_gate is not None:
            await self.behaviour.connect_gate.wait()
        if self.behaviour.connect_errors:
            error = self.behaviour.connect_errors.pop(0)
            if error is not None:
                raise error
        resume = self.options.resume
        if resume and resume in self.behaviour.unknown_sessions:
            if self.behaviour.refuse_unknown_at_connect:
                raise RuntimeError(CONNECT_ERROR.format(resume=resume))
            # The CLI starts, then ends: the session is not known.
            self.queue.put_nowait(RuntimeError(f"{UNKNOWN_SESSION} {resume}"))
        self.session_id = self.behaviour.new_session_id(resume, self.options.session_id)
        self.connected = True
        if self.behaviour.on_connect is not None:
            self.behaviour.on_connect(self)

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)
        for message in self.behaviour.answer(self, prompt):
            self.queue.put_nowait(message)

    async def set_model(self, model: str | None = None) -> None:
        self.models.append(model)

    async def get_server_info(self) -> dict[str, JsonValue]:
        return {"commands": self.behaviour.commands}

    async def receive_messages(self) -> AsyncIterator[Message]:
        while True:
            item = await self.queue.get()
            if item is END:
                return
            if isinstance(item, BaseException):
                raise item
            assert isinstance(item, Message)
            yield item

    async def interrupt(self) -> None:
        self.interrupted = True
        self.queue.put_nowait(result(self.session_id, None, error=True, subtype="error_during_execution",
                                     terminal="aborted_streaming"))

    async def disconnect(self) -> None:
        if self.behaviour.disconnect_gate is not None:
            await self.behaviour.disconnect_gate.wait()
        self.disconnected = True

    def clear(self) -> list[Message]:
        """The answer of Claude Code to /clear: a new Claude chat with a new session ID, and no output."""
        self.session_id = str(uuid.uuid4())
        self.behaviour.session_ids.append(self.session_id)
        if self.behaviour.on_connect is not None:
            self.behaviour.on_connect(self)
        return [init(self.session_id), result(self.session_id, "")]

    def send(self, *messages: Message) -> None:
        for message in messages:
            self.queue.put_nowait(message)

    def crash(self, reason: str = "process ended") -> None:
        self.queue.put_nowait(RuntimeError(reason))
