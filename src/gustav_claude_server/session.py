"""The Claude Code processes of the sessions.

`Sessions` holds one `process.SessionProcess` for each session that the server used since its
start. It starts a process at the first stream or the first command of a session. It runs the
silence check and the heartbeat of all processes. `api` and `app` use it through `SessionManager`.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Protocol

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from . import logs
from .config import as_float
from .jsontypes import JsonValue

from .catalogue import ChatRequest, SessionCatalogue, SessionNotFoundError, SessionRecord, SessionState
from .hub import SessionEvents
from .process import (
    AgentClient,
    Busy,
    ProcessContext,
    ProcessNotEndedError,
    SessionProcess,
    looks_like_auth_failure,
    session_state,
)

__all__ = ["AgentClient", "Busy", "ProcessNotEndedError", "SessionManager", "Sessions", "claude_env", "looks_like_auth_failure"]

log = logs.get("claude_session")
watchdog_log = logs.get("watchdog")

SHELL_PREFIX = Path(__file__).resolve().parent / "shell_prefix.sh"   # runs each tool command without the Claude token
SILENCE_STEP_S = 5.0        # the longest time between two silence checks


class SessionManager(Protocol):
    """What `api` and `app` use of the processes of the sessions.

    The functions that take a session ID raise SessionNotFoundError for a session that the
    catalogue does not know. The API answers 404.
    """

    def state(self, session_id: str) -> SessionState:
        """Give the state of a session. A session with no process is ``idle``."""
        ...

    def open_sessions(self) -> int:
        """Give the number of open Claude Code processes."""
        ...

    async def run_command(self, session_id: str, command_id: str, text: str, mode: str = "text") -> str:
        """Run a command. Give "accepted" or "duplicate". Raise Busy (409) if the session is not idle."""
        ...

    async def interrupt(self, session_id: str) -> SessionState:
        """Interrupt the running command. Give the state. No command or no process: no action."""
        ...

    async def set_settings(self, session_id: str, model: str | None, effort: str | None,
                           instructions: str | None = None) -> None:
        """Change the model, the effort or the instructions of a session. Raise Busy (409) if a command runs."""
        ...

    async def select_chat(self, session_id: str, chat: ChatRequest) -> SessionRecord:
        """Make a chat the current chat of a session. Raise Busy (409) if the session is working.

        The other errors are the errors of ``SessionCatalogue.select``.
        """
        ...

    async def delete(self, session_id: str) -> bool:
        """End the process, delete the session and end its streams. Give False if it does not exist.

        The current chat of the session stays.
        """
        ...

    async def delete_user(self, user_id: str) -> None:
        """End the processes of a user. Delete the sessions, the chats and the workspace folders of the user.

        The errors are the errors of ``SessionCatalogue.delete_user``, and ProcessNotEndedError.
        """
        ...

    async def silence_check(self) -> None:
        """Run the silence check of all processes until the task is cancelled."""
        ...

    async def heartbeat(self, extra: Callable[[], str] | None = None) -> None:
        """Write the heartbeat log line until the task is cancelled. ``extra`` adds text to the line."""
        ...

    async def shutdown(self) -> None:
        """End all processes and the tasks of the sessions."""
        ...


class Sessions(SessionManager):
    """The processes of all sessions. Implements SessionManager.

    The constructor sets the stream listener of the hub and the state source of the catalogue.
    ``get`` gives a configuration value. ``env`` gives the environment of Claude Code: put no
    HOME and no CLAUDE_CONFIG_DIR into it (see catalogue.SdkChatStore). Each session has its own
    model, effort and tool policy; no configuration value changes them.
    ``client_factory``, ``clock`` and ``sleep`` are for tests.
    """

    def __init__(
        self,
        *,
        hub: SessionEvents,
        catalogue: SessionCatalogue,
        get: Callable[[str], JsonValue],
        env: Callable[[], dict[str, str]],
        client_factory: Callable[[ClaudeAgentOptions], AgentClient] = ClaudeSDKClient,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._hub = hub
        self._catalogue = catalogue
        self._get = get
        self._clock = clock
        self._sleep = sleep
        self._tasks: set[asyncio.Task[None]] = set()
        self._processes: dict[str, SessionProcess] = {}
        self._deleted: set[str] = set()     # a deleted session gets no new process
        self._lock = asyncio.Lock()
        self._closed = False
        self._context = ProcessContext(
            hub=hub, catalogue=catalogue, get=get, env=env, client_factory=client_factory,
            clock=clock, sleep=sleep, spawn=self._spawn)
        hub.set_streams_listener(self._streams_changed)
        catalogue.set_state_source(self.state)

    # --- helpers ----------------------------------------------------------------

    def _spawn(self, work: Coroutine[object, object, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error("A task of a session failed: %s: %s", type(error).__name__, error)

    async def _process(self, session_id: str) -> SessionProcess:
        """Give the process object of a session. Raise SessionNotFoundError."""
        known = self._processes.get(session_id)
        if known is not None:
            return known
        async with self._lock:
            known = self._processes.get(session_id)
            if known is not None:
                return known
            if self._closed or session_id in self._deleted or await self._catalogue.get(session_id) is None:
                raise SessionNotFoundError(session_id)
            known = self._processes.get(session_id)
            if known is None:
                known = self._processes[session_id] = SessionProcess(session_id, self._context)
            return known

    def _streams_changed(self, session_id: str, count: int) -> None:
        """The listener of the hub. It runs in the call of the hub: it only starts tasks."""
        process = self._processes.get(session_id)
        if count == 0:
            if process is not None:
                process.check_close()
            return
        if process is not None:
            process.request_start()
            return
        if not self._closed:
            self._spawn(self._start_for_stream(session_id))

    async def _start_for_stream(self, session_id: str) -> None:
        try:
            process = await self._process(session_id)
        except SessionNotFoundError:
            log.warning("Session %s: a stream names a session that does not exist", session_id)
            return
        if self._hub.stream_count(session_id) > 0:
            process.request_start()

    # --- SessionManager ---------------------------------------------------------

    def state(self, session_id: str) -> SessionState:
        return session_state(self._hub.state(session_id))

    def open_sessions(self) -> int:
        return sum(1 for process in self._processes.values() if process.is_open)

    async def run_command(self, session_id: str, command_id: str, text: str, mode: str = "text") -> str:
        process = await self._process(session_id)
        return await process.run_command(command_id, text, mode)

    async def interrupt(self, session_id: str) -> SessionState:
        process = self._processes.get(session_id)
        if process is None:
            if await self._catalogue.get(session_id) is None:
                raise SessionNotFoundError(session_id)
            return self.state(session_id)
        return await process.interrupt()

    async def set_settings(self, session_id: str, model: str | None, effort: str | None,
                           instructions: str | None = None) -> None:
        process = await self._process(session_id)
        await process.apply_settings(model, effort, instructions)

    async def select_chat(self, session_id: str, chat: ChatRequest) -> SessionRecord:
        process = await self._process(session_id)
        return await process.select_chat(chat)

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            self._deleted.add(session_id)       # no new process during the delete
            process = self._processes.pop(session_id, None)
        try:
            # First end the process: Claude Code writes the chat file again at its end.
            if process is not None:
                await process.end(interrupt=True)
            found = await self._catalogue.delete(session_id)
        except BaseException:
            self._deleted.discard(session_id)   # the session still exists
            raise
        if not found and process is None:
            self._deleted.discard(session_id)
            return False
        self._hub.forget(session_id)            # this also ends the streams
        return True

    async def delete_user(self, user_id: str) -> None:
        await self._catalogue.delete_user(user_id=user_id, delete_session=self.delete)

    async def silence_check(self) -> None:
        while True:
            limit = as_float("claude.silence_restart_s", self._get("claude.silence_restart_s"))
            background = max(limit, as_float("claude.background_task_limit_s",
                                              self._get("claude.background_task_limit_s")))
            await self._sleep(min(SILENCE_STEP_S, limit / 4))
            now = self._clock()
            for process in list(self._processes.values()):
                # A command, a background turn or a task of Claude Code waits for SDK events.
                waits = process.current is not None or process.background_turn or bool(process.background_tasks)
                silence = background if process.background_tasks else limit
                if waits and process.is_open and now - process.last_event >= silence:
                    try:
                        await process.silence_restart(silence)
                    except Exception as exc:  # noqa: BLE001 - the check of the other sessions must continue
                        watchdog_log.error("Session %s: the silence restart failed: %s: %s", process.session_id,
                                           type(exc).__name__, exc)

    async def heartbeat(self, extra: Callable[[], str] | None = None) -> None:
        while True:
            await self._sleep(as_float("watchdog.heartbeat_s", self._get("watchdog.heartbeat_s")))
            watchdog_log.debug("%s", self.health(extra))

    def health(self, extra: Callable[[], str] | None = None) -> str:
        """Give the heartbeat line: the number of open processes and the state of each."""
        parts = []
        for session_id, process in sorted(self._processes.items()):
            if process.is_open:
                command = process.current.id if process.current is not None else None
                parts.append(f"{session_id} {process.state}" + (f" command {command}" if command else ""))
        line = f"Health: {len(parts)} open processes"
        if parts:
            line += ": " + ", ".join(parts)
        if extra is not None:
            line += f"; {extra()}"
        return line

    async def shutdown(self) -> None:
        self._closed = True
        results = await asyncio.gather(*(process.end(interrupt=False) for process in self._processes.values()),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                log.error("The end of a Claude Code process failed: %s: %s", type(result).__name__, result)
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def claude_env(token: str) -> dict[str, str]:
    """The environment of Claude Code: the OAuth token, and the shell prefix that removes it from each tool command.

    A tool can still read the token from the environment of the Claude Code process in /proc.
    The environment has no HOME and no CLAUDE_CONFIG_DIR: Claude Code uses the session store of the server.
    """
    return {
        "CLAUDE_CODE_OAUTH_TOKEN": token,
        "CLAUDE_CODE_SHELL_PREFIX": str(SHELL_PREFIX),
        "CLAUDE_AGENT_SDK_CLIENT_APP": "voice-code/0.1",
    }
