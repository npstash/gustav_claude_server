"""The Claude Code process of one session and its watchdog.

One `SessionProcess` exists for each session that this server used since its start. It holds
at most one `ClaudeSDKClient`. It keeps the last command ID for the life of the server.
`session.Sessions` makes the objects and gives them the events of the hub.

Call each function in the event loop. Each log line names the session ID of the agent API.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    Message,
    PermissionResultAllow,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TERMINAL_TASK_STATUSES,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
)

from . import logs
from .config import as_float, as_int, as_list, as_str
from .jsontypes import JsonObject, JsonValue

from .catalogue import (
    ChatRequest,
    ChatStoreError,
    ForeignChatError,
    SessionCatalogue,
    SessionNotFoundError,
    SessionRecord,
    SessionState,
    SettingName,
    iso,
)
from .settings import EFFORTS
from .hub import SessionEvents
from .slash import Slash, names, parse
from .status import SERVER_LANGUAGE, StatusTracker, approval_line

log = logs.get("claude_session")
watchdog_log = logs.get("watchdog")

ABORTED = ("aborted_streaming", "aborted_tools")
FAILURE_WINDOW_S = 600          # CLAUDE_RESTART_WINDOW
DELETE_WAIT_S = 5.0             # the time for the interrupt and the end of the command at a delete
MEBIBYTE = 1024 * 1024
INTERRUPT_WAIT_S = 5.0          # the time for the answer of Claude Code to an interrupt
# The time for the end of a Claude Code process. The SDK needs a maximum of 20 s: it closes the
# input, then it sends SIGTERM, then SIGKILL. A shorter time can leave a process that runs.
DISCONNECT_WAIT_S = 25.0
CLOSE_STEP_S = 1.0              # the close check reads SESSION_CLOSE_GRACE again after this time
AUTH_PATTERN = re.compile(
    r"(authenticat|login|log in|oauth|invalid api key|401|unauthori[sz]ed|token (has )?expired)", re.I)
# The error text of Claude Code for a resume ID that its session store does not have.
# With claude_agent_sdk 0.2.159, connect raises ResultError with this text.
RESUME_PATTERN = re.compile(r"no conversation found", re.I)
# The error text of Claude Code for a new session ID that has a chat file already.
IN_USE_PATTERN = re.compile(r"already in use", re.I)

NOTICE_NEW = "New Claude chat. Earlier context is lost."
NOTICE_RESUMED = "Claude session resumed."
NOTICE_INTERRUPTED = "The command was interrupted."
NOTICE_CRASHED = "Claude Code stopped. The session resumes."
NOTICE_GAVE_UP = "Claude Code stopped too often. The session is stopped. Send a command to start it again."
NOTICE_LOGIN = "Claude login expired"
NOTICE_COMMAND_CRASHED = "Claude Code stopped during the command."
NOTICE_COMMAND_CRASHED_RESUMES = "Claude Code stopped during the command. The session resumes. " \
                                 "Send the command again."
NOTICE_NOT_STARTED = "Claude Code did not start: {reason}"
NOTICE_FOREIGN = "Claude Code reported a chat of another session. The session is stopped. " \
                 "Send a command to start it again."
NOTICE_DROPPED = "Claude sent nothing for too long. The Claude Code process of the session restarts. " \
                 "The command is dropped."
REPLY_DONE = "Done."
REPLY_UNKNOWN = "Unknown command /{name}"
# A slash command whose confirmation starts with this text is kept in the tag of this session only.
KEPT: dict[str, tuple[str, SettingName]] = {
    "model": ("Set model to", "model"),
    "effort": ("Set effort level to", "effort"),
}


class ProcessNotEndedError(RuntimeError):
    """The Claude Code process of a deleted session did not end in time. The API answers 503."""


class Busy(RuntimeError):
    """The session is not idle. The API answers 409 busy."""


@dataclass
class Command:
    id: str
    text: str
    mode: str
    prompt: str
    slash: Slash | None = None
    sent: bool = False          # the prompt went to Claude Code


def looks_like_auth_failure(text: str) -> bool:
    return bool(AUTH_PATTERN.search(text or ""))


def session_state(value: str) -> SessionState:
    """Give the state of the schema for a state text of the hub."""
    if value == "working":
        return "working"
    if value == "stopped":
        return "stopped"
    return "idle"


class AgentClient(Protocol):
    """What a process uses of the Claude Code client. ClaudeSDKClient implements it; tests give a fake."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def query(self, prompt: str) -> None: ...

    async def interrupt(self) -> None: ...

    async def set_model(self, model: str | None = None) -> None: ...

    async def get_server_info(self) -> Mapping[str, object] | None: ...

    def receive_messages(self) -> AsyncIterator[Message]: ...


@dataclass(frozen=True)
class ProcessContext:
    """The parts of the server that each process uses."""

    hub: SessionEvents
    catalogue: SessionCatalogue
    get: Callable[[str], JsonValue]                         # a value of the configuration
    env: Callable[[], dict[str, str]]                       # the environment of Claude Code
    client_factory: Callable[[ClaudeAgentOptions], AgentClient]
    clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    spawn: Callable[[Coroutine[object, object, None]], asyncio.Task[None]]  # a task that ends at shutdown


class SessionProcess:
    """The Claude Code process of one session. One command at a time.

    States: no process gives ``idle``. A command gives ``working``. A turn that Claude Code starts itself
    (a background turn), e.g. after the end of a background task, also gives ``working``.
    ``stopped`` comes only when the watchdog gives up. Then only a command starts the process again.
    """

    def __init__(self, session_id: str, context: ProcessContext) -> None:
        self.session_id = session_id
        self._ctx = context
        self.commands: set[str] | None = None     # the slash commands of the session; None: not known
        self.current: Command | None = None
        self.last_command_id: str | None = None
        self.background_turn = False               # a turn without a command runs
        self.background_tasks: set[str] = set()    # the IDs of the tasks of Claude Code that run
        self.claude_session_id: str | None = None
        self._client: AgentClient | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._opening: asyncio.Task[None] | None = None
        self._restart_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._generation = 0
        self._resumed = False
        self._seen_session = False
        self._chat_change: asyncio.Task[None] | None = None     # makes a new chat after a failed resume
        self._selecting = False                    # a client selects a chat
        self._failures: list[float] = []
        self._tracker = StatusTracker()
        self._last_text = ""
        self._auth_failed = False
        self.last_event = context.clock()
        self._done = asyncio.Event()
        self._done.set()
        self._ended = False                       # the session is deleted or the server stops
        # One start or one end of a Claude Code process at a time. A start waits for the end
        # of the earlier process.
        self._switch = asyncio.Lock()

    # --- state ----------------------------------------------------------------

    @property
    def state(self) -> SessionState:
        return session_state(self._ctx.hub.state(self.session_id))

    @property
    def is_open(self) -> bool:
        """The process runs."""
        return self._client is not None

    @property
    def active(self) -> bool:
        """The process runs or starts."""
        return self._client is not None or _running(self._opening)

    def _set_state(self, state: SessionState) -> None:
        self._ctx.hub.set_state(self.session_id, state)

    def _clear_current(self) -> Command | None:
        command, self.current = self.current, None
        self._done.set()
        return command

    def _str(self, key: str) -> str:
        return as_str(key, self._ctx.get(key))

    def _streams(self) -> int:
        return self._ctx.hub.stream_count(self.session_id)

    def _in_use(self) -> bool:
        """A stream of the session is open, a command or a background turn runs, or a task of Claude Code runs."""
        return self._streams() > 0 or self.current is not None or self.background_turn or bool(self.background_tasks)

    def _note_session(self, claude_session_id: object) -> bool:
        """Note a Claude session ID of a message. Return True if it is new."""
        if not isinstance(claude_session_id, str) or not claude_session_id:
            return False
        self._seen_session = True
        if claude_session_id == self.claude_session_id:
            return False
        self.claude_session_id = claude_session_id
        log.info("Session %s: Claude session ID %s", self.session_id, claude_session_id)
        return True

    async def _bind(self) -> bool:
        """Bind the Claude chat of the process to the session. A new Claude chat, e.g. after /clear, becomes
        the current chat of the session: the session stream gets the event ``chat``.

        Give False if Claude Code reports a chat of another session or user: the process ends and the
        session is ``stopped``. The next command resumes the current chat.
        """
        claude_session_id = self.claude_session_id
        if claude_session_id is None or self._ended:
            return True
        try:
            record = await self._ctx.catalogue.bind(session_id=self.session_id, claude_session_id=claude_session_id)
        except SessionNotFoundError:
            log.warning("Session %s: the session is not known; the Claude chat %s is not bound",
                        self.session_id, claude_session_id)
            return True
        except ChatStoreError as exc:
            log.warning("Session %s: the Claude chat %s is not bound: %s", self.session_id, claude_session_id, exc)
            return True
        except ForeignChatError:
            await self._stop_foreign()
            return False
        if record is not None:
            self._publish_chat(record)
        return True

    async def _stop_foreign(self) -> None:
        """End the process that works in a foreign chat. The session keeps its chat and is ``stopped``."""
        command = self._clear_current()
        client, _ = self._detach()      # a message of this process is stale now
        self.claude_session_id = None
        self._set_state("stopped")
        if command is not None:
            self._notice("command_failed", NOTICE_FOREIGN, command.id)
        else:
            self._notice("lifecycle", NOTICE_FOREIGN)
        await self._release(client, None)

    def _publish_chat(self, record: SessionRecord) -> None:
        """Send the event ``chat`` with the new current chat of the session."""
        try:
            self._ctx.hub.chat(self.session_id, self._ctx.catalogue.chat_body(record.chat))
        except Exception:  # noqa: BLE001 - e.g. an event that the schema refuses; the session must continue
            log.exception("Session %s: the event chat could not be sent", self.session_id)

    # --- options ----------------------------------------------------------------

    def options(self, cwd: Path, resume: str | None, model: str | None = None,
                effort: str | None = None, tools: JsonObject | None = None,
                instructions: str | None = None, chat_id: str | None = None) -> ClaudeAgentOptions:
        """The options of Claude Code for the settings of the session and of its current chat.

        ``resume``: the ID of a stored chat. ``chat_id``: the ID of a new chat; Claude Code uses it as its
        session ID. ``instructions``: the instructions of the client. They go to the end of the system prompt
        of Claude Code.

        A model or an effort of None (an older session) gives DEFAULT_MODEL or DEFAULT_EFFORT.
        The tool policy: ``allow`` gives the only available tools; ``deny`` removes tools.
        """
        session_id = self.session_id
        allow = tools.get("allow") if tools is not None else None
        deny = tools.get("deny") if tools is not None else None
        available = [str(name) for name in allow] if isinstance(allow, list) else None
        removed = [str(name) for name in deny] if isinstance(deny, list) else []
        return ClaudeAgentOptions(
            cwd=str(cwd),
            resume=resume,
            session_id=chat_id if resume is None else None,
            model=model or self._str("claude.default_model"),
            effort=effort or self._str("claude.default_effort"),  # type: ignore[arg-type]  # the SDK takes a fixed set of names
            permission_mode=self._str("claude.permission_mode"),  # type: ignore[arg-type]  # the SDK takes a fixed set of names
            can_use_tool=self._approve,
            tools=available,
            disallowed_tools=["AskUserQuestion", *removed],
            env=self._ctx.env(),
            include_partial_messages=True,
            system_prompt={"type": "preset", "preset": "claude_code", "append": instructions} if instructions else None,
            # One message of Claude Code is one line. A tool result with an image is larger than the
            # limit of the SDK, and a message above the limit ends the message stream.
            max_buffer_size=int(as_float("claude.max_buffer_mb", self._ctx.get("claude.max_buffer_mb"))
                                * MEBIBYTE),
            stderr=lambda line: log.debug("Session %s: Claude Code: %s", session_id, line.rstrip()),
        )

    async def _approve(self, tool_name: str, tool_input: JsonObject,
                       context: ToolPermissionContext) -> PermissionResultAllow:
        """Answer each permission prompt with "allow". Log each approval."""
        log.info("Session %s: %s", self.session_id, approval_line(tool_name, tool_input))
        return PermissionResultAllow()

    # --- start and end ----------------------------------------------------------

    def request_start(self) -> None:
        """Start the process for a stream. Do nothing in ``stopped``."""
        self.cancel_close()
        if self._ended or self.active or _running(self._restart_task) or self.state == "stopped":
            return
        self._launch()

    def _launch(self, announce: bool = False) -> None:
        """Start the process in a task. After the start, send the open command if it is not sent."""
        self._opening = self._ctx.spawn(self._open_and_send(announce))

    async def _open_and_send(self, announce: bool) -> None:
        try:
            await self._open(announce)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure of the SDK counts
            reason = str(exc) or type(exc).__name__
            watchdog_log.error("Session %s: Claude Code did not start: %s", self.session_id, reason)
            command = self._clear_current()
            if command is not None:
                self._notice("command_failed",
                                     NOTICE_NOT_STARTED.format(reason=reason), command.id)
            if isinstance(exc, SessionNotFoundError):
                self._set_state("idle")
                return
            self._failed()
            return
        finally:
            if self._opening is asyncio.current_task():
                self._opening = None
        if self._ended:
            return
        command = self.current
        if command is not None and not command.sent:
            await self._send(command)
        else:
            self.check_close()

    async def _open(self, announce: bool) -> None:
        """Start Claude Code in the current chat: resume a stored chat, else start the new chat with its ID."""
        await self._chat_settled()
        record = await self._record()
        chat = record.chat
        resume = chat.id if chat.stored else None
        self.claude_session_id = chat.id
        try:
            client = await self._connect(self._options(record, resume))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure of the SDK counts
            reason = str(exc) or type(exc).__name__
            # Only the error text of Claude Code shows a failed resume. A different error is a
            # failed start. A new chat would end the binding of the earlier chat.
            if resume is not None and RESUME_PATTERN.search(reason):
                self._resume_failed(resume, reason)
                await self._chat_settled()
                record = await self._record()
                resume = None
            elif resume is None and IN_USE_PATTERN.search(reason):
                log.info("Session %s: the chat %s has a chat file already; resume it", self.session_id, chat.id)
                resume = chat.id
            else:
                raise
            self.claude_session_id = record.chat.id
            client = await self._connect(self._options(record, resume))
        if self._ended:
            await self._release(client, None)
            return
        self._client = client
        await self._read_commands(client)
        self._generation += 1
        self._resumed = resume is not None
        self._seen_session = False
        self.last_event = self._ctx.clock()
        self._pump_task = self._ctx.spawn(self._pump(client, self._generation))
        if self.current is None:
            self._set_state("idle")
        log.info("Session %s: Claude Code %s", self.session_id,
                 f"resumed {resume}" if resume else f"started in the new chat {record.chat.id}")
        if announce:
            self._notice("lifecycle", NOTICE_RESUMED)

    async def _record(self) -> SessionRecord:
        record = await self._ctx.catalogue.get(self.session_id)
        if record is None:
            raise SessionNotFoundError(self.session_id)
        return record

    def _options(self, record: SessionRecord, resume: str | None) -> ClaudeAgentOptions:
        chat = record.chat
        return self.options(cwd=chat.workspace_path, resume=resume, model=chat.model, effort=chat.effort,
                            tools=record.tools, instructions=record.instructions, chat_id=chat.id)

    async def _connect(self, options: ClaudeAgentOptions) -> AgentClient:
        async with self._switch:
            client = self._ctx.client_factory(options)
            try:
                await client.connect()
            except BaseException:
                await _disconnect(client)
                raise
            return client

    def _resume_failed(self, resume: str, reason: str) -> None:
        """The resume failed: the session gets a new chat in the same workspace. The next start uses it."""
        log.warning("Session %s: resume of the Claude chat %s failed: %s", self.session_id, resume, reason)
        self.claude_session_id = None
        self._notice("lifecycle", NOTICE_NEW)
        self._chat_change = self._ctx.spawn(self._new_chat(replaces=resume))

    async def _new_chat(self, *, replaces: str) -> None:
        """Replace the chat whose resume failed. Nothing changes if a select changed the chat before."""
        try:
            record = await self._ctx.catalogue.new_chat(session_id=self.session_id, replaces=replaces)
        except (SessionNotFoundError, ChatStoreError) as exc:
            log.warning("Session %s: no new chat after the failed resume: %s", self.session_id, exc)
            return
        if record is not None:
            self._publish_chat(record)

    async def _chat_settled(self) -> None:
        """Wait for the new chat after a failed resume."""
        task = self._chat_change
        if task is None or task is asyncio.current_task():
            return
        with contextlib.suppress(Exception):
            await asyncio.shield(task)
        if self._chat_change is task:
            self._chat_change = None

    async def _read_commands(self, client: AgentClient) -> None:
        """Read the slash commands that Claude Code knows."""
        self.commands = None
        try:
            info = await client.get_server_info()
        except Exception as exc:  # noqa: BLE001 - without the list, all slash commands go to Claude Code
            log.warning("Session %s: the list of slash commands is not available: %s", self.session_id, exc)
            return
        commands = info.get("commands") if info else None
        if isinstance(commands, list):
            self.commands = names(commands)
            log.debug("Session %s: slash commands: %s", self.session_id, ", ".join(sorted(self.commands)))

    def _detach(self) -> tuple[AgentClient | None, asyncio.Task[None] | None]:
        """Take the process away from the session. Give its client and its pump to `_release`.

        After this call the session has no process, and a message of the earlier pump is stale.
        Change the state of the session before the first ``await`` that follows this call.
        """
        client, self._client = self._client, None
        self._generation += 1
        self.background_turn = False
        self.background_tasks.clear()          # the tasks end with the process
        pump, self._pump_task = self._pump_task, None
        return client, pump

    async def _release(self, client: AgentClient | None, pump: asyncio.Task[None] | None,
                       strict: bool = False) -> None:
        """End a process that `_detach` gave. The pump ends with no watchdog action.

        With no client, wait for the end of each earlier process. With ``strict``, raise
        ProcessNotEndedError if the process does not end within DISCONNECT_WAIT_S.
        """
        async with self._switch:
            if pump is not None and pump is not asyncio.current_task():
                pump.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pump
            if client is None:
                return
            if not strict:
                await _disconnect(client)
                return
            try:
                await asyncio.wait_for(client.disconnect(), DISCONNECT_WAIT_S)
            except TimeoutError:
                raise ProcessNotEndedError(
                    f"the Claude Code process of the session {self.session_id} did not end") from None
            except Exception as exc:  # noqa: BLE001 - another failure of the end still ends the process
                log.warning("Session %s: the end of Claude Code failed: %s", self.session_id, exc)

    def cancel_close(self) -> None:
        _cancel(self._close_task)
        self._close_task = None

    def check_close(self) -> None:
        """Start the close timer if no stream is open and no command runs."""
        if self._ended or not self.active or self._in_use() or _running(self._close_task):
            return
        self._close_task = self._ctx.spawn(self._close_after_grace())

    async def _close_after_grace(self) -> None:
        since = self._ctx.clock()
        while True:
            grace = as_float("server.session_close_grace_s", self._ctx.get("server.session_close_grace_s"))
            left = since + grace - self._ctx.clock()
            if left <= 0:
                break
            await self._ctx.sleep(min(left, CLOSE_STEP_S))
            if self._in_use():
                self._close_task = None
                return
        self._close_task = None
        if self._in_use() or not self.active:
            return
        if _running(self._opening):
            return          # the start ends with a new close check
        client, pump = self._detach()
        self._set_state("idle")
        log.info("Session %s: Claude Code ends: no stream and no command for %s s", self.session_id,
                 _seconds(self._ctx.clock() - since))
        await self._release(client, pump)

    async def end(self, interrupt: bool) -> None:
        """End the process for a delete (``interrupt``) or a shutdown. The object is not used again.

        For a delete, raise ProcessNotEndedError if the process does not end in time: the session stays.
        """
        self._ended = True
        self.cancel_close()
        _cancel(self._restart_task)
        self._restart_task = None
        _cancel(self._chat_change)
        self._chat_change = None
        opening, self._opening = self._opening, None
        if opening is not None and opening is not asyncio.current_task():
            opening.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await opening
        command = self.current
        if interrupt and command is not None:
            client = self._client
            if client is not None and command.sent:
                log.info("Session %s: interrupt of command %s", self.session_id, command.id)
                with contextlib.suppress(Exception):    # also the timeout
                    await asyncio.wait_for(self._interrupt_and_wait(client), DELETE_WAIT_S)
            command = self._clear_current()
            if command is not None:
                self._notice("command_dropped", NOTICE_INTERRUPTED, command.id)
        self._clear_current()
        client, pump = self._detach()
        if interrupt and self.state == "working":
            self._set_state("idle")     # the session stays usable if the delete of the chat fails
        await self._release(client, pump, strict=interrupt)

    async def _interrupt_and_wait(self, client: AgentClient) -> None:
        await client.interrupt()
        await self._done.wait()

    # --- commands ---------------------------------------------------------------

    async def run_command(self, command_id: str, text: str, mode: str = "text") -> str:
        """Start a command. Return "accepted" or "duplicate". Raise Busy if the session is not idle.

        Without a process, the command starts it and the answer does not wait
        for the start. In ``stopped``, a command starts the process with a new failure count.
        """
        if command_id == self.last_command_id:
            return "duplicate"
        if self._ended:
            raise SessionNotFoundError(self.session_id)
        state = self.state
        if state == "working" or self.current is not None or self._selecting:
            raise Busy("the session is working")
        if state == "stopped":
            self._failures.clear()
            watchdog_log.info("Session %s: a command starts the stopped session again", self.session_id)
        self.last_command_id = command_id
        self.cancel_close()
        slash = parse(text)
        if slash is not None:
            if self.commands is not None and slash.name not in self.commands:
                reply = REPLY_UNKNOWN.format(name=slash.name)
                log.info("Session %s: slash command %s (%s) refused: %s", self.session_id, command_id, mode, text)
                log.info("Session %s: reply %s: %s", self.session_id, command_id, reply)
                if state == "stopped":
                    self._set_state("idle")
                self._ctx.hub.reply(self.session_id, command_id, reply)
                self.check_close()
                return "accepted"
            # A slash command must be the start of the prompt: no voice-mode prefix.
            log.info("Session %s: slash command %s (%s): %s", self.session_id, command_id, mode, slash.text)
            command = Command(command_id, text, mode, slash.text, slash)
        else:
            prompt = text
            if mode == "voice":
                prompt = f"{self._str('claude.voice_mode_prefix')}\n\n{text}"
            log.info("Session %s: command %s (%s): %s", self.session_id, command_id, mode, text)
            command = Command(command_id, text, mode, prompt)
        if self._client is not None:
            await self._send(command)
            return "accepted"
        self.current = command
        self._done.clear()
        self._set_state("working")
        _cancel(self._restart_task)
        self._restart_task = None
        if not _running(self._opening):
            self._launch()
        return "accepted"

    async def interrupt(self) -> SessionState:
        """Interrupt the open command. With no command or no process, do nothing."""
        command, client = self.current, self._client
        if command is None or client is None or not command.sent:
            return self.state
        log.info("Session %s: interrupt of command %s", self.session_id, command.id)
        try:
            await asyncio.wait_for(client.interrupt(), INTERRUPT_WAIT_S)
        except Exception as exc:  # noqa: BLE001 - the watchdog handles a process that ended
            log.warning("Session %s: the interrupt failed: %s", self.session_id, str(exc) or type(exc).__name__)
        return self.state

    async def _send(self, command: Command) -> None:
        self.cancel_close()
        self.current = command
        self._done.clear()
        command.sent = True
        self._tracker.reset()
        self._last_text = ""
        self._auth_failed = False
        self.last_event = self._ctx.clock()
        self._set_state("working")
        client = self._client
        try:
            if client is None:
                raise RuntimeError("the process is closed")
            await client.query(command.prompt)
        except Exception as exc:  # noqa: BLE001
            log.error("Session %s: the command %s could not go to Claude Code: %s", self.session_id, command.id, exc)
            # The pump sees the end of the process and starts the watchdog.

    # --- message stream ---------------------------------------------------------

    async def _pump(self, client: AgentClient, generation: int) -> None:
        reason = "the message stream ended"
        try:
            async for message in client.receive_messages():
                if generation != self._generation:
                    return
                self.last_event = self._ctx.clock()
                try:
                    await self._handle(message)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - one bad message must not stop the session
                    log.exception("Session %s: a message from Claude Code could not be processed", self.session_id)
                if generation != self._generation:
                    return      # the process was taken away, e.g. for a foreign chat
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = str(exc) or type(exc).__name__
        if generation != self._generation:
            return
        await self._process_ended(reason)

    @property
    def _turn(self) -> bool:
        """A command or a background turn runs."""
        return self.current is not None or self.background_turn

    def _status(self, text: str | None) -> None:
        if text and self._turn:
            self._ctx.hub.status(self.session_id, text, language=self._tracker.language)

    def _notice(self, kind: str, text: str, command_id: str | None = None) -> None:
        """A notice with a text of the server."""
        self._ctx.hub.notice(self.session_id, kind, text, command_id, language=SERVER_LANGUAGE)

    def _retry(self, data: JsonObject) -> None:
        """A retry of Claude Code: ``status`` ``retry``, or ``activity`` without the number or the delay."""
        text = self._tracker.retry(data.get("attempt"), data.get("max_retries"))
        attempt, delay = data.get("attempt"), data.get("retry_delay_ms")
        if text is None or not self._turn:
            return
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1 \
                or isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0:
            self._status(text)
            return
        # attempt counts the retries of Claude Code: retry 1 is the second try.
        at = datetime.now(UTC) + timedelta(milliseconds=delay)
        self._ctx.hub.retry(self.session_id, text, attempt + 1, iso(at), language=SERVER_LANGUAGE)

    def _start_background_turn(self) -> None:
        """A message of the model with no command: Claude Code started a turn itself."""
        if self._turn:
            return
        self.background_turn = True
        self.cancel_close()
        self._tracker.reset()
        self._last_text = ""
        self._auth_failed = False
        log.info("Session %s: Claude Code starts a turn without a command", self.session_id)
        self._set_state("working")

    def _track_task(self, message: SystemMessage) -> None:
        """Keep the IDs of the tasks of Claude Code that run, e.g. background shell commands and subagents."""
        if isinstance(message, TaskStartedMessage):
            self.background_tasks.add(message.task_id)
            log.info("Session %s: task %s starts: %s", self.session_id, message.task_id, message.description)
            return
        if not isinstance(message, (TaskNotificationMessage, TaskUpdatedMessage)):
            return
        task_id, status = message.task_id, message.status
        if status not in TERMINAL_TASK_STATUSES or task_id not in self.background_tasks:
            return
        self.background_tasks.discard(task_id)
        log.info("Session %s: task %s ends: %s", self.session_id, task_id, status)
        if not self.background_tasks:
            self._after_command()

    async def _handle(self, message: Message) -> None:
        if isinstance(message, (StreamEvent, AssistantMessage)) and message.parent_tool_use_id is None:
            self._start_background_turn()       # a subagent that runs in the background starts no turn
        if isinstance(message, StreamEvent):
            if self._note_session(message.session_id) and not await self._bind():
                return
            self._status(self._tracker.stream(message.event))
        elif isinstance(message, AssistantMessage):
            if self._note_session(message.session_id) and not await self._bind():
                return
            if message.error == "authentication_failed":
                self._auth_failed = True
            texts = []
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    self._status(self._tracker.tool(block.name, block.input))
                elif isinstance(block, TextBlock):
                    texts.append(block.text)
            if texts and message.parent_tool_use_id is None:
                self._last_text = "\n".join(texts)
        elif isinstance(message, SystemMessage):
            self._track_task(message)
            data = message.data or {}
            new = self._note_session(data.get("session_id"))
            if message.subtype == "init" and isinstance(data.get("slash_commands"), list):
                self.commands = names(data["slash_commands"])
            elif message.subtype == "commands_changed" and isinstance(data.get("commands"), list):
                self.commands = names(data["commands"])
            if message.subtype == "api_retry":
                self._retry(data)
                log.info("Session %s: API retry %s of %s", self.session_id, data.get("attempt"),
                         data.get("max_retries"))
            if (new or message.subtype == "init") and not await self._bind():
                return
        elif isinstance(message, RateLimitEvent):
            info = message.rate_limit_info
            level = logging.DEBUG if info.status == "allowed" else logging.WARNING
            log.log(level, "Session %s: rate limit: %s %s", self.session_id, info.status, info.rate_limit_type or "")
        elif isinstance(message, ResultMessage):
            self._note_session(message.session_id)
            if not await self._bind():
                return
            await self._result(message)
            self._after_command()

    async def _result(self, message: ResultMessage) -> None:
        command = self.current
        if command is None:
            try:
                self._publish_background(message)
            except Exception:  # noqa: BLE001 - e.g. an event that the schema refuses; the session must not stay working
                log.exception("Session %s: the background result could not be sent", self.session_id)
            self.background_turn = False
            self._set_state("idle")
            return
        # The state stays working until the reply is out: a new command gets busy.
        self._clear_current()
        try:
            await self._publish_result(command, message)
        except Exception:  # noqa: BLE001 - e.g. an event that the schema refuses; the session must not stay working
            log.exception("Session %s: the result of command %s could not be sent", self.session_id, command.id)
        self._set_state("idle")

    def _publish_background(self, message: ResultMessage) -> None:
        """The result of a turn without a command: notice background_result. A failed turn only gives a log line."""
        origin = message.origin["kind"] if message.origin else "none"
        if message.terminal_reason in ABORTED or message.is_error or message.subtype != "success":
            text = (message.result or "; ".join(message.errors or []) or message.subtype or "error").strip()
            log.warning("Session %s: a turn without a command (origin %s) failed: %s", self.session_id, origin, text)
            return
        text = message.result if message.result else self._last_text
        if not text.strip():
            log.info("Session %s: a turn without a command (origin %s) ended with no text", self.session_id, origin)
            return
        log.info("Session %s: background result (origin %s): %s", self.session_id, origin, text)
        self._ctx.hub.notice(self.session_id, "background_result", text)

    async def _publish_result(self, command: Command, message: ResultMessage) -> None:
        if message.terminal_reason in ABORTED:
            log.info("Session %s: command %s interrupted", self.session_id, command.id)
            self._notice("command_dropped", NOTICE_INTERRUPTED, command.id)
        elif message.is_error or message.subtype != "success":
            text = (message.result or "; ".join(message.errors or []) or message.subtype or "error").strip()
            if self._auth_failed or looks_like_auth_failure(text):
                text = NOTICE_LOGIN
            log.warning("Session %s: command %s failed: %s", self.session_id, command.id, text)
            self._ctx.hub.notice(self.session_id, "command_failed", text, command.id,
                                 language=SERVER_LANGUAGE if text == NOTICE_LOGIN else None)
        else:
            reply = message.result if message.result else self._last_text
            if command.slash is not None:
                # The output of Claude Code commands is English.
                reply = reply if reply.strip() else REPLY_DONE
                await self._keep_setting(command.slash, reply)
                if self._ended:
                    return      # a delete or a shutdown came during the write of the tag: send no reply
            # The Agent Broker gives the language of the reply.
            log.info("Session %s: reply %s: %s", self.session_id, command.id, reply)
            self._ctx.hub.reply(self.session_id, command.id, reply)

    def _after_command(self) -> None:
        if self.current is not None or self._ended:
            return
        self.check_close()

    async def _keep_setting(self, slash: Slash, reply: str) -> None:
        """/model and /effort: keep the value in the tag of this session only.

        The tag gives the value to the next process of this session. No other session and no default
        changes. A value that the agent API does not offer, e.g. ``/effort ultracode``, is not kept.
        """
        if slash.name not in KEPT or not slash.args:
            return
        confirmation, name = KEPT[slash.name]
        if not reply.startswith(confirmation):
            return
        value = slash.args.split()[0]
        allowed = self.models() if name == "model" else list(EFFORTS)
        if value not in allowed:
            log.warning("Session %s: %s %s is not kept: it is not in %s", self.session_id, name, value,
                        ", ".join(allowed))
            return
        try:
            await self._ctx.catalogue.set_setting(session_id=self.session_id, name=name, value=value)
        except (SessionNotFoundError, ChatStoreError) as exc:
            log.warning("Session %s: the %s of the session was not saved: %s", self.session_id, name, exc)
        else:
            log.info("Session %s: %s is now %s", self.session_id, name, value)

    def models(self) -> list[str]:
        return [str(m) for m in as_list("claude.models", self._ctx.get("claude.models"))]

    async def apply_settings(self, model: str | None, effort: str | None, instructions: str | None = None) -> None:
        """Change the model, the effort or the instructions of this session. Raise Busy if a command runs.

        The tag keeps the values. A running process gets a new model at once. A new effort, or instructions
        that differ from the instructions of the session, end the process: the next start resumes the chat
        with the new values. The same instructions change nothing.
        """
        if self.current is not None or self.state == "working" or self._selecting:
            raise Busy("a command runs")
        if instructions is not None:
            record = await self._ctx.catalogue.get(self.session_id)
            if record is not None and (record.instructions or "") == instructions:
                instructions = None
        if model is not None:
            await self._ctx.catalogue.set_setting(session_id=self.session_id, name="model", value=model)
        if effort is not None:
            await self._ctx.catalogue.set_setting(session_id=self.session_id, name="effort", value=effort)
        if instructions is not None:
            await self._ctx.catalogue.set_setting(session_id=self.session_id, name="instructions",
                                                  value=instructions)
        client = self._client
        if client is None:
            return
        if effort is not None or instructions is not None:
            in_use = self._in_use()
            detached, pump = self._detach()
            self._set_state("idle")
            log.info("Session %s: Claude Code ends for the new %s", self.session_id,
                     f"effort {effort}" if effort is not None else "instructions")
            await self._release(detached, pump)
            if in_use:
                self.request_start()
        elif model is not None:
            await client.set_model(model)
            log.info("Session %s: the model is now %s", self.session_id, model)

    async def select_chat(self, chat: ChatRequest) -> SessionRecord:
        """Make a chat the current chat of this session. Raise Busy if a command or a background turn runs.

        A change ends the process of the session. If a stream is open, a new process starts in the new chat.
        The session stream gets the event ``chat``.
        """
        if self.current is not None or self.state == "working" or self._selecting:
            raise Busy("the session is working")
        self._selecting = True
        restart = False

        async def end_process() -> None:
            nonlocal restart
            restart = self._in_use()
            await self._end_for_change()

        try:
            await self._chat_settled()
            record, changed = await self._ctx.catalogue.select(session_id=self.session_id, chat=chat,
                                                               before=end_process)
        finally:
            self._selecting = False
        if changed:
            self._publish_chat(record)
            if restart:
                self.request_start()
        return record

    async def _end_for_change(self) -> None:
        """End the process and each start of a process before a change of the current chat."""
        self.cancel_close()
        _cancel(self._restart_task)
        self._restart_task = None
        opening, self._opening = self._opening, None
        if opening is not None and opening is not asyncio.current_task():
            opening.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await opening
        change, self._chat_change = self._chat_change, None
        if change is not None and change is not asyncio.current_task():
            change.cancel()     # a new chat after a failed resume must not replace the selected chat
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await change
        self.claude_session_id = None
        if self._client is None:
            return
        client, pump = self._detach()
        self._set_state("idle")
        log.info("Session %s: Claude Code ends for the change of the chat", self.session_id)
        await self._release(client, pump)

    # --- watchdog ---------------------------------------------------------------

    async def _process_ended(self, reason: str) -> None:
        """The process ended with no request of the server: a crash."""
        command = self.current
        # A crash before the first message is a failed resume only with the error text of Claude Code.
        # A failed resume clears the tag of the earlier chat.
        resume_failed = self._resumed and not self._seen_session and bool(RESUME_PATTERN.search(reason))
        resume = self.claude_session_id
        # First change the state with no ``await``. Then end the process. A command or a stream
        # that comes during the end of the process sees the new state.
        client, _ = self._detach()      # the pump is this task
        try:
            self._after_end(command, reason, resume if resume_failed else None)
        finally:
            await self._release(client, None)

    def _after_end(self, command: Command | None, reason: str, failed_resume: str | None) -> None:
        """Do the watchdog action for a process that ended. ``failed_resume``: the resume ID that failed."""
        resume = failed_resume
        if self._ended:
            self._done.set()        # a delete waits for the end of the command
            return
        if resume is not None:
            self._resume_failed(resume, reason)
            if not self._in_use():
                self._set_state("idle")
                return
            if command is not None:
                command.sent = False        # the command goes to the new Claude chat
                log.info("Session %s: command %s goes to the new Claude chat", self.session_id, command.id)
            self._launch()
            return
        if command is None and self._streams() == 0:
            # Nobody uses the session. The next stream or command resumes it.
            watchdog_log.info("Session %s: Claude Code ended with no stream and no command: %s",
                              self.session_id, reason)
            self._set_state("idle")
            return
        watchdog_log.error("Session %s: Claude Code stopped: %s", self.session_id, reason)
        if command is not None:
            self._clear_current()
        self._failed(command)

    def _failed(self, command: Command | None = None) -> None:
        """Count a failure. Resume after the back-off, or give up (CLAUDE_MAX_RESTARTS).

        ``command``: the command that the failure ended. Its client gets one notice for the failure
        and the resume.
        """
        if self._ended:
            return
        now = self._ctx.clock()
        self._failures = [t for t in self._failures if now - t < FAILURE_WINDOW_S] + [now]
        key = "watchdog.claude_restart_backoff_s"
        backoff = [as_float(key, v) for v in as_list(key, self._ctx.get(key))]
        maximum = as_int("watchdog.claude_max_restarts", self._ctx.get("watchdog.claude_max_restarts"))
        if len(self._failures) > maximum:
            watchdog_log.error("Session %s: Claude Code stopped %d times in %d minutes; no more restarts",
                               self.session_id, len(self._failures), FAILURE_WINDOW_S // 60)
            self._set_state("stopped")
            if command is not None:
                self._notice("command_failed", NOTICE_COMMAND_CRASHED, command.id)
            self._notice("lifecycle", NOTICE_GAVE_UP)
            return
        delay = backoff[min(len(self._failures) - 1, len(backoff) - 1)]
        self._set_state("idle")
        if command is not None:
            self._notice("command_failed", NOTICE_COMMAND_CRASHED_RESUMES, command.id)
        else:
            self._notice("lifecycle", NOTICE_CRASHED)
        self._restart_task = self._ctx.spawn(self._restart_after(delay, announce=command is None))

    async def _restart_after(self, delay: float, announce: bool) -> None:
        watchdog_log.info("Session %s: resume in %s s", self.session_id, delay)
        await self._ctx.sleep(delay)
        self._restart_task = None
        if self._ended or self.active:
            return
        if not self._in_use():
            watchdog_log.info("Session %s: no stream and no command; no resume", self.session_id)
            return
        self._launch(announce=announce)

    async def silence_restart(self, limit: float) -> None:
        """End the process of a command with no SDK event for ``limit`` s."""
        command = self._clear_current()
        if command is not None:
            self._notice("command_dropped", NOTICE_DROPPED, command.id)
            watchdog_log.error("Session %s: command %s: no SDK event for %s s; the process restarts",
                               self.session_id, command.id, _seconds(limit))
        else:
            watchdog_log.error("Session %s: no SDK event for %s s; the process restarts", self.session_id,
                               _seconds(limit))
        client, pump = self._detach()
        self._set_state("idle")
        if self._streams() > 0 and not self._ended:
            self._launch()          # the start waits for the end of the earlier process
        await self._release(client, pump)


def _running(task: asyncio.Task[None] | None) -> bool:
    return task is not None and not task.done()


def _cancel(task: asyncio.Task[None] | None) -> None:
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()


def _seconds(value: float) -> str:
    return f"{value:g}"


async def _disconnect(client: AgentClient) -> None:
    with contextlib.suppress(Exception, asyncio.TimeoutError):
        await asyncio.wait_for(client.disconnect(), DISCONNECT_WAIT_S)
