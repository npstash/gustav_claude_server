"""Tests of the Claude Code processes of the sessions."""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path

import pytest
from claude_agent_sdk import AssistantMessage, Message, TaskNotificationMessage, TaskStartedMessage, TextBlock

from gustav_claude_server.catalogue import ChatInfo

from gustav_claude_server import workspace as workspace_module
from gustav_claude_server.catalogue import (
    Catalogue,
    ChatInUseError,
    ChatNotKnownError,
    ExistingChat,
    NewChat,
    SessionNotFoundError,
    SessionTag,
    Tag,
    decode_tag,
    encode_tag,
)
from gustav_claude_server.hub import EventHub, Item, Subscriber
from gustav_claude_server.process import (
    NOTICE_CRASHED,
    NOTICE_FOREIGN,
    NOTICE_GAVE_UP,
    NOTICE_INTERRUPTED,
    NOTICE_NEW,
    NOTICE_RESUMED,
)
from gustav_claude_server.catalogue import ChatStoreError
from gustav_claude_server import process as process_module
from gustav_claude_server.session import Busy, ProcessNotEndedError, SessionManager, Sessions, claude_env
from gustav_claude_server import logs, messages
from gustav_claude_server.jsontypes import JsonObject, JsonValue
from gustav_claude_server.workspace import WorkspaceNotFoundError

from fake_sdk import UNKNOWN_SESSION, Behaviour, FakeClient, init, result, text
from fake_store import T0, FakeChatStore

CONFIG: dict[str, JsonValue] = {
    "claude.models": ["opus", "sonnet", "haiku"],
    "claude.default_model": "opus",
    "claude.default_effort": "medium",
    "claude.permission_mode": "auto",
    "claude.voice_mode_prefix": "[Voice mode]",
    "claude.silence_restart_s": 3600,
    "claude.background_task_limit_s": 28800,
    "claude.max_buffer_mb": 64,
    "server.session_close_grace_s": 60,
    "watchdog.heartbeat_s": 60,
    "watchdog.claude_restart_backoff_s": [1, 5, 30],
    "watchdog.claude_max_restarts": 3,
}


USER = "anna"           # the user of the sessions of the tests


def folder(root: Path, workspace: str) -> Path:
    """The folder of a workspace of the user of the tests."""
    return root / USER / workspace


def run(make: Callable[[], Coroutine[object, object, None]]) -> None:
    asyncio.run(make())


def cid() -> str:
    return str(uuid.uuid4())


async def settle(rounds: int = 50) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


class Timer:
    """A fake clock. ``sleep`` waits until ``advance`` moves the clock past its end."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((self.now + max(delay, 0.0), future))
        await future

    async def advance(self, seconds: float) -> None:
        target = self.now + seconds
        while True:
            await settle()
            self._waiters = [(due, f) for due, f in self._waiters if not f.done()]
            due_times = [due for due, _ in self._waiters if due <= target]
            if not due_times:
                break
            self.now = max(self.now, min(due_times))
            for due, future in self._waiters:
                if due <= self.now and not future.done():
                    future.set_result(None)
        self.now = target
        await settle()


class RecordingHub(EventHub):
    """The real hub. It also records each notice, also of a session with no stream."""

    def __init__(self, clock: Callable[[], float]) -> None:
        super().__init__(lambda: 600.0, clock)
        self.noticed: list[tuple[str, str, str | None, str]] = []
        self.on_reply: Callable[[], None] | None = None     # runs in the call that publishes a reply

    def reply(self, session_id: str, command_id: str, message: str) -> None:
        super().reply(session_id, command_id, message)
        if self.on_reply is not None:
            self.on_reply()

    def notice(self, session_id: str, kind: str, text: str, command_id: str | None = None,
               language: str | None = None) -> None:
        self.noticed.append((session_id, kind, command_id, text))
        super().notice(session_id, kind, text, command_id, language)


class Rig:
    """Sessions with the real hub, a catalogue over a fake store and a fake SDK client."""

    def __init__(self, root: Path, behaviour: Behaviour | None = None, **config: JsonValue) -> None:
        self.root = root
        self.timer = Timer()
        self.behaviour = behaviour or Behaviour()
        self.behaviour.on_connect = self._chat_file
        self.config: dict[str, JsonValue] = {**CONFIG, **{k.replace("__", "."): v for k, v in config.items()}}
        self.hub = RecordingHub(self.timer.clock)
        self.store = FakeChatStore()
        self.catalogue = Catalogue(self.store, root, now=lambda: T0)
        self.sessions = Sessions(
            hub=self.hub, catalogue=self.catalogue, get=self.config.__getitem__,
            env=lambda: {"CLAUDE_CODE_OAUTH_TOKEN": "token"},
            client_factory=lambda options: FakeClient(options, self.behaviour),
            clock=self.timer.clock, sleep=self.timer.sleep)

    def _chat_file(self, client: FakeClient) -> None:
        """Claude Code writes the chat file of its session."""
        if client.session_id not in self.store.chats:
            self.store.add(str(client.options.cwd), chat_id=client.session_id, tag=None, modified=T0)

    @property
    def clients(self) -> list[FakeClient]:
        return self.behaviour.clients

    async def create(self, workspace: str = "x", *, client: str = "voice_code", tools: JsonObject | None = None,
                     instructions: str | None = None) -> str:
        """A new session with a new chat in a workspace of the user of the tests."""
        record = await self.catalogue.create(
            client=client, user_id=USER, tools=tools, instructions=instructions,
            chat=NewChat(workspace=workspace, model="opus", effort="medium", force=True))
        return record.id

    async def stored(self, workspace: str = "x", tag: Tag | None = None) -> str:
        """A chat file of Claude Code in a workspace of the user of the tests. Give the chat ID."""
        folder(self.root, workspace).mkdir(parents=True, exist_ok=True)
        return self.store.add(folder(self.root, workspace), tag=encode_tag(tag) if tag is not None else None)

    async def session_of(self, chat_id: str) -> str:
        """A new session with an existing chat."""
        record = await self.catalogue.create(client="voice_code", user_id=USER, chat=ExistingChat(id=chat_id))
        return record.id

    async def current(self, session_id: str) -> str:
        """The ID of the current chat of a session."""
        record = await self.catalogue.get(session_id)
        if record is None:
            raise AssertionError(f"no session {session_id}")
        return record.chat.id

    async def subscribe(self, session_id: str) -> Subscriber:
        sub = self.hub.subscribe(session_id)
        await settle()
        return sub

    async def unsubscribe(self, sub: Subscriber) -> None:
        self.hub.unsubscribe(sub)
        await settle()

    async def command(self, session_id: str, value: str, mode: str = "text",
                      command_id: str | None = None) -> tuple[str, str]:
        command_id = command_id or cid()
        answer = await self.sessions.run_command(session_id, command_id, value, mode)
        await settle()
        return command_id, answer


def drain(sub: Subscriber) -> list[Item]:
    items: list[Item] = []
    while not sub.queue.empty():
        item = sub.queue.get_nowait()
        if item is None:
            break
        items.append(item)
    return items


def notices(items: list[Item]) -> list[JsonObject]:
    return [body for name, body in items if name == "notice"]


def texts(items: list[Item]) -> list[JsonValue]:
    return [body["text"] for body in notices(items)]


def no_result(client: FakeClient, prompt: str) -> list[Message]:
    return [init(client.session_id)]


@pytest.fixture(autouse=True)
def own_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The clone of the system is a folder of the test, so that tmp_path is not in it."""
    (tmp_path / ".git").mkdir()
    clone = tmp_path / "system-clone"
    clone.mkdir()
    monkeypatch.setattr(workspace_module, "OWN_CLONE", clone)
    return clone


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "workspaces"
    folder.mkdir()
    return folder.resolve()


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def find(self, component: str, level: int, part: str) -> list[str]:
        return [r.getMessage() for r in self.records
                if r.name.endswith("." + component) and r.levelno == level and part in r.getMessage()]


@pytest.fixture
def lines() -> Iterator[Lines]:
    handler = Lines()
    logger = logging.getLogger(logs.get("api").name.rsplit(".", 1)[0])
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(level)


# ---------------------------------------------------------------------------
# Start and end of a process
# ---------------------------------------------------------------------------

def test_protocol_is_implemented(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        manager: SessionManager = rig.sessions
        assert manager.open_sessions() == 0
    run(scenario)


def test_stream_starts_the_process_and_grace_ends_it(root: Path, lines: Lines) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        assert len(rig.clients) == 1 and rig.sessions.open_sessions() == 1
        client = rig.clients[0]
        assert client.options.cwd == str(folder(root, "x")) and client.options.resume is None
        assert client.options.session_id == await rig.current(sid)          # a new chat gets its ID
        assert client.options.model == "opus" and client.options.effort == "medium"
        assert client.options.disallowed_tools == ["AskUserQuestion"]
        assert client.options.max_buffer_size == 64 * 1024 * 1024
        assert "HOME" not in client.options.env and "CLAUDE_CONFIG_DIR" not in client.options.env
        assert drain(sub) == [("state", {"session": sid, "state": "idle"})]    # no notice at a normal start
        await rig.unsubscribe(sub)
        await rig.timer.advance(59)
        assert rig.sessions.open_sessions() == 1 and not client.disconnected
        await rig.timer.advance(2)
        assert rig.sessions.open_sessions() == 0 and client.disconnected
        assert rig.sessions.state(sid) == "idle"
        assert lines.find("claude_session", logging.INFO, f"Session {sid}: Claude Code ends")
        await rig.sessions.shutdown()
    run(scenario)


def test_new_stream_or_command_cancels_the_close(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        await rig.unsubscribe(await rig.subscribe(sid))
        await rig.timer.advance(30)
        sub = await rig.subscribe(sid)
        await rig.timer.advance(100)
        assert rig.sessions.open_sessions() == 1 and len(rig.clients) == 1
        await rig.unsubscribe(sub)
        await rig.timer.advance(30)
        command, answer = await rig.command(sid, "long work")
        assert answer == "accepted"
        await rig.timer.advance(100)
        client = rig.clients[0]
        assert rig.sessions.open_sessions() == 1 and not client.disconnected
        client.send(result(client.session_id, "finished"))
        await settle()
        await rig.timer.advance(59)
        assert rig.sessions.open_sessions() == 1
        await rig.timer.advance(2)
        assert rig.sessions.open_sessions() == 0 and len(rig.clients) == 1
        await rig.sessions.shutdown()
    run(scenario)


def test_a_running_task_keeps_the_process_after_the_grace(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "start a task")
        client = rig.clients[0]
        client.send(task_started(client.session_id))
        await settle()
        await rig.unsubscribe(sub)
        await rig.timer.advance(120)
        assert not client.disconnected
        client.send(task_ended(client.session_id))
        await settle()
        await rig.timer.advance(61)
        assert client.disconnected
        await rig.sessions.shutdown()
    run(scenario)


def test_a_turn_without_a_command_gives_working_and_a_background_result(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "In 30 seconds, tell me a joke.")
        client = rig.clients[0]
        drain(sub)
        # A subagent in the background starts no turn.
        client.send(AssistantMessage([TextBlock("sub")], "model", parent_tool_use_id="t9",
                                     session_id=client.session_id))
        await settle()
        assert rig.sessions.state(sid) == "idle"
        client.send(text(client.session_id, "Here is the joke."))
        await settle()
        assert rig.sessions.state(sid) == "working"
        with pytest.raises(Busy):
            await rig.sessions.run_command(sid, cid(), "more")
        client.send(result(client.session_id, "Here is the joke."))
        await settle()
        assert drain(sub) == [("state", {"session": sid, "state": "working"}),
                              ("notice", {"session": sid, "kind": "background_result", "command_id": None,
                                          "text": "Here is the joke."}),
                              ("state", {"session": sid, "state": "idle"})]
        # A failed turn without a command gives no notice.
        client.send(text(client.session_id, "x"), result(client.session_id, "Limit.", error=True))
        await settle()
        assert notices(drain(sub)) == [] and rig.sessions.state(sid) == "idle"
        await rig.sessions.shutdown()
    run(scenario)


def test_change_of_the_grace_applies_at_once(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.unsubscribe(await rig.subscribe(sid))
        await rig.timer.advance(10)
        rig.config["server.session_close_grace_s"] = 5
        await rig.timer.advance(1)
        assert rig.sessions.open_sessions() == 0
        await rig.sessions.shutdown()
    run(scenario)


def test_command_starts_the_process_and_the_answer_does_not_wait(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        gate = asyncio.Event()
        rig.behaviour.connect_gate = gate
        sid = await rig.create()
        command, answer = await rig.command(sid, "fix the file", mode="voice")
        assert answer == "accepted"
        assert rig.sessions.state(sid) == "working"
        record = await rig.catalogue.get(sid)
        assert record is not None and rig.catalogue.body(record)["state"] == "working"
        with pytest.raises(Busy):
            await rig.sessions.run_command(sid, cid(), "other", "text")
        gate.set()
        await settle()
        client = rig.clients[0]
        assert client.prompts == ["[Voice mode]\n\nfix the file"]
        reply = rig.hub.last_reply(sid)
        assert reply is not None and reply.body["command_id"] == command
        assert reply.body["message"] == "All good. The file is fixed."
        assert rig.sessions.state(sid) == "idle"
        record = await rig.catalogue.get(sid)
        assert record is not None and record.chat.id == client.session_id   # bound
        await rig.sessions.shutdown()
    run(scenario)


def test_busy_and_duplicate(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        command, _ = await rig.command(sid, "long work")
        assert await rig.sessions.run_command(sid, command, "long work") == "duplicate"
        with pytest.raises(Busy):
            await rig.sessions.run_command(sid, cid(), "other")
        client = rig.clients[0]
        client.send(result(client.session_id, "finished"))
        await settle()
        assert await rig.sessions.run_command(sid, command, "long work") == "duplicate"
        assert client.prompts == ["long work"]
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.run_command(str(uuid.uuid4()), cid(), "x")
        await rig.sessions.shutdown()
    run(scenario)


def test_slash_commands(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)

        def answer(client: FakeClient, prompt: str) -> list[Message]:
            sid = client.session_id
            if prompt == "/compact":
                return [init(sid), result(sid, "")]
            return [init(sid), result(sid, "Set model to `Sonnet` for this session only")]

        rig.behaviour.answer = answer
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        replies = []
        for value in ("/compact", "/claude model sonnet", "/status"):
            command, status = await rig.command(sid, value, mode="voice")
            assert status == "accepted"
            reply = rig.hub.last_reply(sid)
            assert reply is not None and reply.body["command_id"] == command
            replies.append(reply.body)
        assert rig.clients[0].prompts == ["/compact", "/model sonnet"]   # no voice-mode prefix
        assert [r["message"] for r in replies] == ["Done.", "Set model to `Sonnet` for this session only",
                                                  "Unknown command /status"]
        assert all("language" not in r for r in replies)
        record = await rig.catalogue.get(sid)
        assert record is not None and record.chat.model == "sonnet"          # only this session
        assert rig.config["claude.default_model"] == "opus"
        for name, body in drain(sub):
            messages.validate_event(name, body)
        await rig.sessions.shutdown()
    run(scenario)


def test_sessions_work_in_parallel(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        first, second = await rig.create("a"), await rig.create("b")
        sub_a, sub_b = await rig.subscribe(first), await rig.subscribe(second)
        cmd_a, _ = await rig.command(first, "work a")
        cmd_b, _ = await rig.command(second, "work b")
        assert rig.sessions.state(first) == rig.sessions.state(second) == "working"
        assert rig.sessions.open_sessions() == 2
        client_a, client_b = rig.clients
        assert client_a.options.cwd == str(folder(root, "a")) and client_b.options.cwd == str(folder(root, "b"))
        client_b.send(result(client_b.session_id, "b done"))
        await settle()
        assert rig.sessions.state(first) == "working" and rig.sessions.state(second) == "idle"
        client_a.send(result(client_a.session_id, "a done"))
        await settle()
        replies_a = [b for n, b in drain(sub_a) if n == "reply"]
        replies_b = [b for n, b in drain(sub_b) if n == "reply"]
        assert replies_a == [{"session": first, "command_id": cmd_a, "message": "a done"}]
        assert replies_b == [{"session": second, "command_id": cmd_b, "message": "b done"}]
        await rig.sessions.shutdown()
        assert client_a.disconnected and client_b.disconnected
        assert rig.sessions.open_sessions() == 0
    run(scenario)


# ---------------------------------------------------------------------------
# Resume and new Claude chats
# ---------------------------------------------------------------------------

def test_resume_after_the_grace(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.command(sid, "hello")
        claude_id = rig.clients[0].session_id
        await rig.timer.advance(61)
        assert rig.sessions.open_sessions() == 0
        await rig.subscribe(sid)
        assert len(rig.clients) == 2 and rig.clients[1].options.resume == claude_id
        await rig.sessions.shutdown()
    run(scenario)


def test_stored_chat_is_resumed_and_tagged(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        chat = await rig.stored()               # a chat of another tool: no tag
        sid = await rig.session_of(chat)
        await rig.command(sid, "hello")
        assert rig.clients[0].options.resume == chat and rig.clients[0].options.session_id is None
        assert decode_tag(rig.store.chats[chat].tag) == Tag(None, None, SessionTag(sid, "voice_code"))
        await rig.sessions.shutdown()
    run(scenario)


@pytest.mark.parametrize("at_connect", [False, True])
def test_failed_resume_gives_a_new_chat_and_sends_the_command(root: Path, lines: Lines, at_connect: bool) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        old = await rig.stored(tag=Tag("sonnet", "high"))
        sid = await rig.session_of(old)
        rig.behaviour.unknown_sessions = {old}
        rig.behaviour.refuse_unknown_at_connect = at_connect
        sub = await rig.subscribe(sid)
        command, _ = await rig.command(sid, "hello")
        await settle()
        new_client = rig.clients[-1]
        new = new_client.session_id
        assert rig.clients[0].options.resume == old and new_client.options.resume is None
        assert new_client.options.session_id == new and new != old
        assert new_client.options.cwd == str(folder(root, "x"))           # the same workspace
        assert (new_client.options.model, new_client.options.effort) == ("sonnet", "high")
        assert new_client.prompts == ["hello"]
        items = drain(sub)
        assert {"session": sid, "kind": "lifecycle", "command_id": None, "text": NOTICE_NEW, "language": "en"} in notices(items)
        events = [body for name, body in items if name == "chat"]
        assert len(events) == 1 and events[0]["session"] == sid
        chat = events[0]["chat"]
        assert isinstance(chat, dict) and chat["id"] == new and chat["session"] == sid and chat["workspace"] == "x"
        assert any(n == "reply" and b["command_id"] == command for n, b in items)
        assert lines.find("claude_session", logging.WARNING, f"Session {sid}: resume of the Claude chat {old}")
        record = await rig.catalogue.get(sid)
        assert record is not None and record.id == sid and record.chat.id == new
        assert rig.store.deleted == [] and old in rig.store.chats   # the old chat stays
        assert decode_tag(rig.store.chats[new].tag) == Tag("sonnet", "high", SessionTag(sid, "voice_code"))
        assert decode_tag(rig.store.chats[old].tag) == Tag("sonnet", "high")
        assert [c.session for c in await rig.catalogue.chats(USER) if c.id == old] == [None]
        await rig.sessions.shutdown()
    run(scenario)


def test_clear_binds_the_new_claude_chat(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        new_id = str(uuid.uuid4())

        def answer(client: FakeClient, prompt: str) -> list[Message]:
            if prompt == "/clear":
                rig.store.add(str(client.options.cwd), chat_id=new_id)
                return [init(new_id), result(new_id, "")]
            return [init(client.session_id), result(client.session_id, "ok")]

        rig.behaviour.answer = answer
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "hello")
        first = rig.clients[0].session_id
        drain(sub)
        await rig.command(sid, "/clear")
        record = await rig.catalogue.get(sid)
        assert record is not None and record.id == sid and record.chat.id == new_id
        assert record.chat.workspace == "x" and (record.chat.model, record.chat.effort) == ("opus", "medium")
        assert first in rig.store.chats and rig.store.deleted == []
        assert decode_tag(rig.store.chats[first].tag) == Tag("opus", "medium")           # no session
        assert decode_tag(rig.store.chats[new_id].tag) == Tag("opus", "medium", SessionTag(sid, "voice_code"))
        items = drain(sub)
        names = [name for name, _ in items]
        assert names.index("chat") < names.index("reply") < len(names) - 1 and items[-1][0] == "state"
        event = dict(items)["chat"]
        assert event["session"] == sid and isinstance(event["chat"], dict) and event["chat"]["id"] == new_id
        await rig.unsubscribe(sub)
        await rig.timer.advance(61)
        await rig.subscribe(sid)
        assert rig.clients[-1].options.resume == new_id
        await rig.sessions.shutdown()
    run(scenario)


def test_select_ends_the_process_and_the_next_process_uses_the_new_chat(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "hello")
        first_client = rig.clients[0]
        first = first_client.session_id
        drain(sub)
        record = await rig.sessions.select_chat(sid, NewChat(workspace="y", model="sonnet", effort="high", force=True))
        await settle()
        new = record.chat.id
        assert record.id == sid and new != first and record.chat.workspace == "y" and record.chat.session == sid
        assert first_client.disconnected and len(rig.clients) == 2          # a stream is open: a new process
        options = rig.clients[1].options
        assert options.cwd == str(folder(root, "y")) and options.resume is None and options.session_id == new
        assert (options.model, options.effort) == ("sonnet", "high")
        events = [body for name, body in drain(sub) if name == "chat"]
        assert len(events) == 1 and isinstance(events[0]["chat"], dict) and events[0]["chat"]["id"] == new
        assert [c.session for c in await rig.catalogue.chats(USER) if c.id == first] == [None]
        # The tag of the old chat changes only after the tag of the new chat is written.
        assert decode_tag(rig.store.chats[first].tag) == Tag("opus", "medium", SessionTag(sid, "voice_code"))
        await rig.command(sid, "in the new chat")
        assert rig.clients[1].prompts == ["in the new chat"]
        assert decode_tag(rig.store.chats[new].tag) == Tag("sonnet", "high", SessionTag(sid, "voice_code"))
        assert decode_tag(rig.store.chats[first].tag) == Tag("opus", "medium")

        # Back to the old chat: the process resumes it in its own workspace.
        record = await rig.sessions.select_chat(sid, ExistingChat(id=first))
        await settle()
        assert record.chat.id == first and rig.clients[1].disconnected and len(rig.clients) == 3
        assert rig.clients[2].options.resume == first and rig.clients[2].options.cwd == str(folder(root, "x"))
        # The same chat again: no change, no event, no new process.
        drain(sub)
        record = await rig.sessions.select_chat(sid, ExistingChat(id=first))
        await settle()
        assert record.chat.id == first and len(rig.clients) == 3 and drain(sub) == []
        await rig.sessions.shutdown()
    run(scenario)


def test_select_without_a_stream_starts_no_process(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.command(sid, "hello")
        assert rig.sessions.open_sessions() == 1
        record = await rig.sessions.select_chat(sid, NewChat(workspace="y", model="opus", effort="medium", force=True))
        await settle()
        assert rig.sessions.open_sessions() == 0 and len(rig.clients) == 1
        await rig.command(sid, "next")
        assert rig.clients[1].options.session_id == record.chat.id and rig.clients[1].prompts == ["next"]
        await rig.sessions.shutdown()
    run(scenario)


def test_select_is_refused_while_the_session_works(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        chat = await rig.current(sid)
        await rig.command(sid, "long")
        with pytest.raises(Busy):
            await rig.sessions.select_chat(sid, NewChat(workspace="y", model="opus", effort="medium", force=True))
        assert await rig.current(sid) == chat and not rig.clients[0].disconnected
        assert not folder(root, "y").exists()
        await rig.sessions.shutdown()
    run(scenario)


def test_select_errors_change_nothing(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid, other = await rig.create(), await rig.create()
        await rig.subscribe(sid)
        taken = await rig.current(other)
        foreign = rig.store.add(root / "bob" / "x")
        with pytest.raises(ChatInUseError):
            await rig.sessions.select_chat(sid, ExistingChat(id=taken))
        for chat_id in (foreign, "no-such-chat"):
            with pytest.raises(ChatNotKnownError):
                await rig.sessions.select_chat(sid, ExistingChat(id=chat_id))
        with pytest.raises(WorkspaceNotFoundError):
            await rig.sessions.select_chat(sid, NewChat(workspace="missing", model="opus", effort="medium"))
        assert len(rig.clients) == 1 and not rig.clients[0].disconnected
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.select_chat(str(uuid.uuid4()), ExistingChat(id=taken))
        await rig.sessions.shutdown()
    run(scenario)


def test_a_new_chat_with_a_chat_file_is_resumed(root: Path) -> None:
    """Claude Code refuses the ID of a new chat that has a chat file already. The server resumes the chat."""
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        chat = await rig.current(sid)
        rig.behaviour.connect_errors = [RuntimeError(f"Error: Session ID {chat} is already in use.")]
        await rig.command(sid, "hello")
        assert [c.options.session_id for c in rig.clients] == [chat, None]
        assert [c.options.resume for c in rig.clients] == [None, chat]
        assert rig.clients[1].prompts == ["hello"] and await rig.current(sid) == chat
        await rig.sessions.shutdown()
    run(scenario)


def test_command_and_settings_during_a_select_are_busy(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid, other = await rig.create(), await rig.create("y")
        await rig.command(other, "hello")                # the chat of the other session has a file
        await rig.sessions.delete(other)
        free = rig.clients[0].session_id
        rig.store.tag_gate = asyncio.Event()
        task = asyncio.create_task(rig.sessions.select_chat(sid, ExistingChat(id=free)))
        await settle()                                  # the select waits in the store
        with pytest.raises(Busy):
            await rig.sessions.run_command(sid, cid(), "hello")
        with pytest.raises(Busy):
            await rig.sessions.set_settings(sid, "sonnet", None)
        with pytest.raises(Busy):
            await rig.sessions.select_chat(sid, ExistingChat(id=free))
        rig.store.tag_gate.set()
        record = await task
        assert record.chat.id == free and record.chat.workspace == "y"
        await rig.command(sid, "now")
        assert rig.clients[-1].options.resume == free and rig.clients[-1].prompts == ["now"]
        await rig.sessions.shutdown()
    run(scenario)


def test_failed_resume_during_a_select_keeps_the_selected_chat(root: Path) -> None:
    """The resume of the old chat fails while a select runs: the session gets the selected chat, not a new chat."""
    async def scenario() -> None:
        rig = Rig(root)
        old = await rig.stored(tag=Tag("sonnet", "high"))
        target = await rig.stored("y")
        sid = await rig.session_of(old)
        rig.behaviour.unknown_sessions = {old}
        rig.behaviour.refuse_unknown_at_connect = True
        rig.behaviour.connect_gate = asyncio.Event()
        gate = asyncio.Event()
        plain = rig.store.get_chat

        async def slow_get(session_id: str) -> ChatInfo | None:
            if session_id == target and not gate.is_set():
                await gate.wait()
            return await plain(session_id)

        rig.store.get_chat = slow_get      # type: ignore[method-assign]
        sub = await rig.subscribe(sid)     # the start resumes the old chat and waits in connect
        select = asyncio.ensure_future(rig.sessions.select_chat(sid, ExistingChat(id=target)))
        await settle()
        rig.behaviour.connect_gate.set()   # the resume fails during the select
        await settle()
        gate.set()
        record = await select
        await settle()
        assert record.chat.id == target and await rig.current(sid) == target
        chats = [body["chat"] for name, body in drain(sub) if name == "chat"]
        assert chats and isinstance(chats[-1], dict) and chats[-1]["id"] == target
        assert rig.clients[-1].options.resume == target
        await rig.sessions.shutdown()
    run(scenario)


def test_select_in_the_state_stopped_keeps_it_until_a_command(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        for delay in (1, 5, 30):
            rig.clients[-1].crash()
            await rig.timer.advance(delay)
        rig.clients[-1].crash()
        await rig.timer.advance(1)
        assert rig.sessions.state(sid) == "stopped"
        count = len(rig.clients)
        drain(sub)
        record = await rig.sessions.select_chat(sid, NewChat(workspace="y", model="opus", effort="medium", force=True))
        await settle()
        assert rig.sessions.state(sid) == "stopped" and len(rig.clients) == count
        assert [name for name, _ in drain(sub)] == ["chat"]
        await rig.command(sid, "again")
        assert rig.sessions.state(sid) == "idle" and rig.clients[-1].options.session_id == record.chat.id
        await rig.sessions.shutdown()
    run(scenario)


def test_tool_policy_and_instructions_reach_the_process_of_a_selected_chat(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create(tools={"allow": ["WebFetch"], "deny": ["Bash"]}, instructions="Answer short.")
        await rig.subscribe(sid)
        other = await rig.stored("y", Tag("haiku", "low"))
        await rig.sessions.select_chat(sid, ExistingChat(id=other))
        await settle()
        options = rig.clients[-1].options
        assert options.resume == other and (options.model, options.effort) == ("haiku", "low")
        assert options.tools == ["WebFetch"] and options.disallowed_tools == ["AskUserQuestion", "Bash"]
        assert options.system_prompt == {"type": "preset", "preset": "claude_code", "append": "Answer short."}
        await rig.sessions.shutdown()
    run(scenario)


def test_select_ends_the_running_tasks_of_claude_code(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "start a task")
        client = rig.clients[0]
        client.send(task_started(client.session_id))
        await settle()
        assert rig.sessions.state(sid) == "idle"
        await rig.sessions.select_chat(sid, NewChat(workspace="y", model="opus", effort="medium", force=True))
        await settle()
        assert client.disconnected and len(rig.clients) == 2
        await rig.unsubscribe(sub)
        await rig.timer.advance(61)
        assert rig.sessions.open_sessions() == 0                # no task keeps the new process
        await rig.sessions.shutdown()
    run(scenario)


def test_last_reply_comes_again_after_a_chat_change(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        command, _ = await rig.command(sid, "hello")
        await rig.sessions.select_chat(sid, NewChat(workspace="y", model="opus", effort="medium", force=True))
        sub = await rig.subscribe(sid)
        items = drain(sub)
        assert [name for name, _ in items] == ["state", "reply"] and items[1][1]["command_id"] == command
        await rig.sessions.shutdown()
    run(scenario)


def test_a_chat_of_another_session_stops_the_session(root: Path, lines: Lines) -> None:
    """Claude Code reports the chat of another session: the server binds nothing and stops the session."""
    async def scenario() -> None:
        rig = Rig(root)
        other = await rig.create("y")
        await rig.command(other, "hello")
        taken = await rig.current(other)
        sid = await rig.create()
        mine = await rig.current(sid)
        rig.behaviour.answer = lambda client, prompt: [init(taken), result(taken, "wrong chat")]
        sub = await rig.subscribe(sid)
        command, _ = await rig.command(sid, "hello")
        await settle()
        assert rig.sessions.state(sid) == "stopped" and await rig.current(sid) == mine
        assert await rig.current(other) == taken
        items = drain(sub)
        assert not any(name == "reply" for name, _ in items) and not any(name == "chat" for name, _ in items)
        assert (sid, "command_failed", command, NOTICE_FOREIGN) in rig.hub.noticed
        assert lines.find("claude_session", logging.ERROR, f"Session {sid}: Claude Code reports the chat {taken}")
        rig.behaviour.answer = rig.behaviour.default_answer
        await rig.command(sid, "again")
        assert rig.clients[-1].options.resume == mine and rig.sessions.state(sid) == "idle"   # its own chat
        await rig.sessions.shutdown()
    run(scenario)


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------

def test_crash_with_a_command_fails_it_and_resumes(root: Path, lines: Lines) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        command, _ = await rig.command(sid, "work")
        sub = await rig.subscribe(sid)
        claude_id = rig.clients[0].session_id
        rig.clients[0].crash("exit code 1")
        await settle()
        assert rig.sessions.state(sid) == "idle" and len(rig.clients) == 1
        await rig.timer.advance(1)
        assert len(rig.clients) == 2 and rig.clients[1].options.resume == claude_id
        items = drain(sub)
        assert notices(items) == [{"session": sid, "kind": "command_failed", "command_id": command,
                                   "text": "Claude Code stopped during the command. The session resumes. "
                                           "Send the command again.", "language": "en"}]
        assert lines.find("watchdog", logging.ERROR, f"Session {sid}: Claude Code stopped: exit code 1")
        await rig.sessions.shutdown()
    run(scenario)


def test_crash_with_a_stream_and_no_command_resumes(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        rig.clients[0].crash()
        await rig.timer.advance(1)
        assert len(rig.clients) == 2
        assert texts(drain(sub)) == [NOTICE_CRASHED, NOTICE_RESUMED]
        await rig.sessions.shutdown()
    run(scenario)


def test_crash_with_no_user_restarts_nothing(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.command(sid, "hello")                 # the process stays open for the grace time
        claude_id = rig.clients[0].session_id
        rig.hub.noticed.clear()
        rig.clients[0].crash()
        await rig.timer.advance(100)
        assert len(rig.clients) == 1 and rig.sessions.open_sessions() == 0
        assert rig.sessions.state(sid) == "idle"
        assert rig.hub.noticed == []
        await rig.subscribe(sid)                        # the next stream resumes
        assert len(rig.clients) == 2 and rig.clients[1].options.resume == claude_id
        await rig.sessions.shutdown()
    run(scenario)


def test_backoff_give_up_and_restart_by_a_command(root: Path, lines: Lines) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        for delay in (1, 5, 30):
            rig.clients[-1].crash()
            await settle()
            count = len(rig.clients)
            await rig.timer.advance(delay - 0.5)
            assert len(rig.clients) == count            # the back-off is not over
            await rig.timer.advance(0.5)
            assert len(rig.clients) == count + 1
        rig.clients[-1].crash()
        await rig.timer.advance(100)
        assert len(rig.clients) == 4
        assert rig.sessions.state(sid) == "stopped"
        assert texts(drain(sub))[-1] == NOTICE_GAVE_UP
        assert lines.find("watchdog", logging.ERROR, "no more restarts")
        await rig.unsubscribe(sub)
        sub = await rig.subscribe(sid)                  # a stream starts nothing
        assert len(rig.clients) == 4
        assert drain(sub) == [("state", {"session": sid, "state": "stopped"})]
        command, answer = await rig.command(sid, "again")
        assert answer == "accepted" and len(rig.clients) == 5
        assert rig.clients[-1].prompts == ["again"]
        assert rig.sessions.state(sid) == "idle"
        for delay in (1, 5, 30):                        # a fresh failure count
            rig.clients[-1].crash()
            await rig.timer.advance(delay)
        assert len(rig.clients) == 8 and rig.sessions.state(sid) == "idle"
        await rig.sessions.shutdown()
    run(scenario)


def test_failed_start_for_a_stream_is_retried(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.connect_errors = [RuntimeError("no binary")]
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        assert rig.sessions.open_sessions() == 0 and rig.sessions.state(sid) == "idle"
        await rig.timer.advance(1)
        assert rig.sessions.open_sessions() == 1
        assert texts(drain(sub)) == [NOTICE_CRASHED, NOTICE_RESUMED]
        await rig.sessions.shutdown()
    run(scenario)


def test_failed_start_fails_the_command(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        rig.behaviour.connect_errors = [RuntimeError("no binary")]
        command, answer = await rig.command(sid, "hello")
        assert answer == "accepted"
        assert (sid, "command_failed", command, "Claude Code did not start: no binary") in rig.hub.noticed
        assert rig.hub.last_reply(sid) is None
        assert rig.sessions.state(sid) == "idle" and rig.sessions.open_sessions() == 0
        await rig.timer.advance(1)
        assert len(rig.clients) == 1                    # no user: no resume
        await rig.sessions.shutdown()
    run(scenario)


# ---------------------------------------------------------------------------
# Silence restart
# ---------------------------------------------------------------------------

def test_silence_restart_ends_only_the_silent_process(root: Path, lines: Lines) -> None:
    async def scenario() -> None:
        rig = Rig(root, claude__silence_restart_s=20)
        rig.behaviour.answer = no_result
        first, second = await rig.create("a"), await rig.create("b")
        sub_a, sub_b = await rig.subscribe(first), await rig.subscribe(second)
        cmd_a, _ = await rig.command(first, "hang")
        cmd_b, _ = await rig.command(second, "slow")
        client_a, client_b = rig.clients
        task = asyncio.create_task(rig.sessions.silence_check())
        for _ in range(4):
            await rig.timer.advance(5)
            client_b.send(init(client_b.session_id))   # b sends events
            await settle()
        await rig.timer.advance(5)
        assert client_a.disconnected and not client_b.disconnected
        assert len(rig.clients) == 3 and rig.clients[2].options.cwd == str(folder(root, "a"))
        assert rig.clients[2].options.resume == client_a.session_id
        assert {"session": first, "kind": "command_dropped", "command_id": cmd_a,
                "text": "Claude sent nothing for too long. The Claude Code process of the session restarts. "
                        "The command is dropped.", "language": "en"} in notices(drain(sub_a))
        assert notices(drain(sub_b)) == []
        assert rig.sessions.state(first) == "idle" and rig.sessions.state(second) == "working"
        assert lines.find("watchdog", logging.ERROR, f"Session {first}: command {cmd_a}: no SDK event for 20 s")
        task.cancel()
        await rig.sessions.shutdown()
    run(scenario)


def task_started(session_id: str, task_id: str = "task1") -> TaskStartedMessage:
    return TaskStartedMessage("task_started", {}, task_id=task_id, description="sleep 30", uuid="u", session_id=session_id)


def task_ended(session_id: str, task_id: str = "task1") -> TaskNotificationMessage:
    return TaskNotificationMessage("task_notification", {}, task_id=task_id, status="completed", output_file="",
                                   summary="done", uuid="u", session_id=session_id)


def test_silence_limit_of_a_background_task(root: Path, lines: Lines) -> None:
    """While a task runs, the limit is the larger of SILENCE_RESTART and BACKGROUND_TASK_LIMIT, also with no command."""
    async def scenario() -> None:
        rig = Rig(root, claude__silence_restart_s=20, claude__background_task_limit_s=100)
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "start a task")
        client = rig.clients[0]
        client.send(task_started(client.session_id))
        await settle()
        task = asyncio.create_task(rig.sessions.silence_check())
        await rig.timer.advance(95)
        assert not client.disconnected                      # no command, but the task runs: limit 100 s
        await rig.timer.advance(10)
        assert client.disconnected
        assert lines.find("watchdog", logging.ERROR, f"Session {sid}: no SDK event for 100 s")
        assert notices(drain(sub)) == []
        task.cancel()
        await rig.sessions.shutdown()
    run(scenario)


# ---------------------------------------------------------------------------
# Interrupt and delete
# ---------------------------------------------------------------------------

def test_interrupt(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        assert await rig.sessions.interrupt(sid) == "idle"       # no process: no start
        assert rig.clients == []
        sub = await rig.subscribe(sid)
        assert await rig.sessions.interrupt(sid) == "idle"       # no command
        assert not rig.clients[0].interrupted
        command, _ = await rig.command(sid, "long")
        assert await rig.sessions.interrupt(sid) == "working"
        await settle()
        assert rig.clients[0].interrupted and rig.sessions.state(sid) == "idle"
        assert {"session": sid, "kind": "command_dropped", "command_id": command,
                "text": NOTICE_INTERRUPTED, "language": "en"} in notices(drain(sub))
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.interrupt(str(uuid.uuid4()))
        await rig.sessions.shutdown()
    run(scenario)


def test_delete_interrupts_ends_and_forgets(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        command, _ = await rig.command(sid, "long")
        client = rig.clients[0]
        assert await rig.sessions.delete(sid) is True
        await settle()
        items = drain(sub)
        assert {"session": sid, "kind": "command_dropped", "command_id": command,
                "text": NOTICE_INTERRUPTED, "language": "en"} in notices(items)
        assert sub.ended
        assert client.interrupted and client.disconnected
        assert rig.store.deleted == [] and decode_tag(rig.store.chats[client.session_id].tag) == Tag("opus", "medium")
        assert await rig.catalogue.get(sid) is None
        assert rig.hub.last_reply(sid) is None and rig.sessions.open_sessions() == 0
        assert await rig.sessions.delete(sid) is False
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.run_command(sid, cid(), "again")
        await rig.subscribe(sid)
        assert len(rig.clients) == 1                    # a deleted session gets no process
        await rig.sessions.shutdown()
    run(scenario)


def test_delete_of_a_session_whose_process_does_not_end_keeps_the_session(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(process_module, "DISCONNECT_WAIT_S", 0.05)
        monkeypatch.setattr(process_module, "DELETE_WAIT_S", 0.05)
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        await rig.command(sid, "long")
        chat = await rig.current(sid)
        tag = rig.store.chats[chat].tag
        rig.behaviour.disconnect_gate = asyncio.Event()     # the process does not end
        with pytest.raises(ProcessNotEndedError):
            await rig.sessions.delete(sid)
        assert await rig.current(sid) == chat and rig.store.chats[chat].tag == tag
        rig.behaviour.disconnect_gate.set()
        assert await rig.sessions.delete(sid) is True
        assert decode_tag(rig.store.chats[chat].tag) == Tag("opus", "medium")
        await rig.sessions.shutdown()
    run(scenario)


def test_delete_user_ends_the_processes_of_the_user(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        sub = await rig.subscribe(sid)
        await rig.command(sid, "long")
        await rig.sessions.delete_user(USER)
        await settle()
        assert rig.clients[0].interrupted and rig.clients[0].disconnected and sub.ended
        assert rig.sessions.open_sessions() == 0 and rig.store.chats == {} and not (root / USER).exists()
        await rig.sessions.shutdown()
    run(scenario)


def test_delete_of_a_session_with_no_process(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        assert await rig.sessions.delete(sid) is True
        assert await rig.sessions.delete(str(uuid.uuid4())) is False
        await rig.sessions.shutdown()
    run(scenario)


# ---------------------------------------------------------------------------
# Settings, heartbeat
# ---------------------------------------------------------------------------

def test_default_values_change_no_session(root: Path) -> None:
    """DEFAULT_MODEL and DEFAULT_EFFORT are for the clients. Only a session without values in its tag uses them."""
    async def scenario() -> None:
        rig = Rig(root)
        first = await rig.create("a")
        sub = await rig.subscribe(first)
        drain(sub)
        rig.config["claude.default_model"], rig.config["claude.default_effort"] = "sonnet", "high"
        await settle()
        client = rig.clients[0]
        assert client.models == [] and client.prompts == [] and drain(sub) == []
        second = await rig.create("b")
        await rig.subscribe(second)
        assert (rig.clients[1].options.model, rig.clients[1].options.effort) == ("opus", "medium")
        assert (client.options.model, client.options.effort) == ("opus", "medium")
        # An older session: its tag has no model and no effort.
        chat = await rig.stored("old", Tag(None, None, SessionTag("api-old", "old")))
        await rig.subscribe("api-old")
        assert rig.clients[2].options.resume == chat
        assert (rig.clients[2].options.model, rig.clients[2].options.effort) == ("sonnet", "high")
        await rig.sessions.shutdown()
    run(scenario)


def test_slash_setting_changes_only_its_session(root: Path) -> None:
    """/model and /effort go into the tag of the session only. No default and no other session changes."""
    async def scenario() -> None:
        rig = Rig(root)

        def answer(client: FakeClient, prompt: str) -> list[Message]:
            sid = client.session_id
            if prompt.startswith("/model"):
                return [init(sid), result(sid, "Set model to `Sonnet` for this session only")]
            if prompt.startswith("/effort"):
                value = prompt.split()[1] if " " in prompt else "medium"
                return [init(sid), result(sid, f"Set effort level to {value} (this session only)")]
            return [init(sid), result(sid, "ok")]

        rig.behaviour.answer = answer
        first, second = await rig.create("a"), await rig.create("b")
        await rig.command(second, "hello")
        await rig.command(first, "hello")
        await rig.command(first, "/model sonnet")
        await rig.command(first, "/effort low")
        await rig.command(first, "/effort")                  # no value: nothing is kept
        assert (rig.config["claude.default_model"], rig.config["claude.default_effort"]) == ("opus", "medium")
        client_b, client_a = rig.clients
        assert client_b.prompts == ["hello"] and client_b.models == []   # no other session changes
        chat_a = rig.store.chats[client_a.session_id]
        assert decode_tag(chat_a.tag) == Tag("sonnet", "low", SessionTag(first, "voice_code"))
        chat_b = rig.store.chats[client_b.session_id]
        assert decode_tag(chat_b.tag) == Tag("opus", "medium", SessionTag(second, "voice_code"))

        # The next process of a session uses the values of its tag.
        await rig.timer.advance(61)
        assert rig.sessions.open_sessions() == 0
        await rig.command(first, "again")
        await rig.command(second, "again")
        new_a, new_b = rig.clients[2:]
        assert (new_a.options.model, new_a.options.effort) == ("sonnet", "low")
        assert (new_b.options.model, new_b.options.effort) == ("opus", "medium")

        # After a restart of the server, the tag gives the values.
        later = Catalogue(rig.store, root, now=lambda: T0)
        record = await later.get(first)
        assert record is not None and (record.chat.model, record.chat.effort) == ("sonnet", "low")
        await rig.sessions.shutdown()
    run(scenario)


def test_refused_slash_setting_is_not_kept(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = lambda client, prompt: [init(client.session_id),
                                                       result(client.session_id, "Invalid model: nonsense")]
        sid = await rig.create()
        await rig.command(sid, "/model nonsense")
        record = await rig.catalogue.get(sid)
        assert record is not None and record.chat.model == "opus"
        await rig.sessions.shutdown()
    run(scenario)


def test_slash_setting_outside_the_lists_is_not_kept(root: Path) -> None:
    """Claude Code knows /effort ultracode for one session. The tag keeps only a value of GET /efforts."""
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = lambda client, prompt: [
            init(client.session_id), result(client.session_id, "Set effort level to ultracode (this session only)")]
        sid = await rig.create()
        await rig.command(sid, "/effort ultracode")
        record = await rig.catalogue.get(sid)
        assert record is not None and record.chat.effort == "medium"
        reply = rig.hub.last_reply(sid)
        assert reply is not None and str(reply.body["message"]).startswith("Set effort level to ultracode")
        await rig.sessions.shutdown()
    run(scenario)


def test_instructions_go_to_the_system_prompt_and_a_change_restarts_the_process(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create(instructions="Answer short.")
        await rig.subscribe(sid)
        await rig.command(sid, "hello")
        client = rig.clients[0]
        assert client.options.system_prompt == {"type": "preset", "preset": "claude_code", "append": "Answer short."}
        await rig.sessions.set_settings(sid, None, None, "Answer short.")
        await settle()
        assert len(rig.clients) == 1                                       # the same instructions: no change
        await rig.sessions.set_settings(sid, None, None, "Answer long.")
        await settle()
        assert len(rig.clients) == 2 and rig.clients[1].options.resume == client.session_id
        assert rig.clients[1].options.system_prompt == {"type": "preset", "preset": "claude_code",
                                                        "append": "Answer long."}
        stored = await rig.catalogue.get(sid)
        assert stored is not None and stored.instructions == "Answer long."
        await rig.sessions.set_settings(sid, None, None, "")              # an empty text removes them
        await settle()
        assert len(rig.clients) == 3 and rig.clients[2].options.system_prompt is None
        plain = await rig.create()
        await rig.subscribe(plain)
        assert rig.clients[3].options.system_prompt is None               # no instructions: as before
        await rig.sessions.shutdown()
    run(scenario)


def test_settings_change_the_model_at_once_and_restart_for_the_effort(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.subscribe(sid)
        await rig.command(sid, "hello")
        client = rig.clients[0]
        await rig.sessions.set_settings(sid, "sonnet", None)
        assert client.models == ["sonnet"] and len(rig.clients) == 1      # the same process
        record = await rig.catalogue.get(sid)
        assert record is not None and (record.chat.model, record.chat.effort) == ("sonnet", "medium")
        await rig.sessions.set_settings(sid, None, "high")
        await settle()
        assert len(rig.clients) == 2                                       # a new process for the effort
        assert rig.clients[1].options.resume == client.session_id         # the chat continues
        assert (rig.clients[1].options.model, rig.clients[1].options.effort) == ("sonnet", "high")
        await rig.sessions.shutdown()
    run(scenario)


def test_settings_of_a_working_session_are_refused(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = lambda client, prompt: [init(client.session_id)]   # no result: it works
        sid = await rig.create()
        await rig.command(sid, "long")
        with pytest.raises(Busy):
            await rig.sessions.set_settings(sid, "sonnet", None)
        record = await rig.catalogue.get(sid)
        assert record is not None and record.chat.model == "opus"
        await rig.sessions.shutdown()
    run(scenario)


def test_tool_policy_gives_the_tools_of_claude_code(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create("web", client="scanner", tools={"allow": ["WebFetch", "WebSearch"], "deny": ["Bash"]})
        await rig.subscribe(sid)
        options = rig.clients[0].options
        assert options.tools == ["WebFetch", "WebSearch"]
        assert options.disallowed_tools == ["AskUserQuestion", "Bash"]
        each = await rig.create("each")
        await rig.subscribe(each)
        assert rig.clients[1].options.tools is None and rig.clients[1].options.disallowed_tools == ["AskUserQuestion"]
        await rig.sessions.shutdown()
    run(scenario)


# ---------------------------------------------------------------------------
# Races
# ---------------------------------------------------------------------------

def test_failed_start_with_a_resume_keeps_the_chat(root: Path) -> None:
    """An error that is not the error text of a failed resume does not make a new chat."""
    async def scenario() -> None:
        rig = Rig(root)
        old = await rig.stored()
        sid = await rig.session_of(old)
        rig.behaviour.connect_errors = [RuntimeError("Control request timeout: initialize")]
        sub = await rig.subscribe(sid)
        assert len(rig.clients) == 1 and rig.sessions.open_sessions() == 0
        await rig.timer.advance(1)
        assert len(rig.clients) == 2 and rig.clients[1].options.resume == old
        await rig.command(sid, "hello")
        assert texts(drain(sub)) == [NOTICE_CRASHED, NOTICE_RESUMED]
        assert "chat" not in [name for name, _ in drain(sub)] and await rig.current(sid) == old
        assert rig.store.deleted == [] and old in rig.store.chats
        await rig.sessions.shutdown()
    run(scenario)


def test_stream_and_command_during_the_end_of_a_process(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        await rig.command(sid, "first")
        first = rig.clients[0]
        first.send(result(first.session_id, "ok"))
        await settle()
        gate = asyncio.Event()
        rig.behaviour.disconnect_gate = gate
        await rig.timer.advance(61)                     # the close waits in disconnect
        assert rig.sessions.open_sessions() == 0 and not first.disconnected
        sub = await rig.subscribe(sid)
        command, answer = await rig.command(sid, "second")
        assert answer == "accepted" and rig.sessions.state(sid) == "working"
        assert len(rig.clients) == 1                    # the start waits for the end of the first process
        gate.set()
        await settle()
        assert first.disconnected and len(rig.clients) == 2
        assert rig.clients[1].options.resume == first.session_id and rig.clients[1].prompts == ["second"]
        assert rig.sessions.state(sid) == "working" and rig.sessions.open_sessions() == 1
        assert [body for name, body in drain(sub) if name == "state"] == [
            {"session": sid, "state": "idle"}, {"session": sid, "state": "working"}]
        await rig.sessions.shutdown()
    run(scenario)


def test_command_during_the_end_of_a_crashed_process(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        await rig.command(sid, "first")
        first = rig.clients[0]
        first.send(result(first.session_id, "ok"))
        await settle()
        gate = asyncio.Event()
        rig.behaviour.disconnect_gate = gate
        first.crash()
        await settle()                                  # the end of the process waits in disconnect
        command, answer = await rig.command(sid, "second")
        assert answer == "accepted"
        gate.set()
        await settle()
        assert rig.sessions.state(sid) == "working" and len(rig.clients) == 2
        assert rig.clients[1].prompts == ["second"]
        with pytest.raises(Busy):
            await rig.sessions.run_command(sid, cid(), "third")
        await rig.sessions.shutdown()
    run(scenario)


def test_stream_during_a_silence_restart_starts_one_process(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root, claude__silence_restart_s=20)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        await rig.subscribe(sid)
        await rig.command(sid, "hang")
        gate = asyncio.Event()
        rig.behaviour.disconnect_gate = gate
        task = asyncio.create_task(rig.sessions.silence_check())
        await rig.timer.advance(25)                     # the restart waits in disconnect
        assert rig.sessions.state(sid) == "idle" and not rig.clients[0].disconnected
        await rig.subscribe(sid)
        gate.set()
        await settle()
        assert len(rig.clients) == 2 and rig.clients[0].disconnected and rig.sessions.open_sessions() == 1
        task.cancel()
        await rig.sessions.shutdown()
    run(scenario)


def test_delete_during_a_start(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.connect_gate = asyncio.Event()
        sid = await rig.create()
        command, answer = await rig.command(sid, "hello")
        assert answer == "accepted" and len(rig.clients) == 1
        assert await rig.sessions.delete(sid) is True
        rig.behaviour.connect_gate.set()
        await settle()
        client = rig.clients[0]
        assert len(rig.clients) == 1 and not client.connected and client.disconnected and client.prompts == []
        assert (sid, "command_dropped", command, NOTICE_INTERRUPTED) in rig.hub.noticed
        assert rig.sessions.open_sessions() == 0 and rig.sessions.state(sid) == "idle"
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.run_command(sid, cid(), "again")
        await rig.sessions.shutdown()
    run(scenario)


def test_command_and_stream_during_a_delete(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        chat = await rig.stored()
        sid = await rig.session_of(chat)                # a session with no process
        rig.store.tag_gate = asyncio.Event()
        task = asyncio.create_task(rig.sessions.delete(sid))
        await settle()                                  # the delete waits in the store
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.run_command(sid, cid(), "hello")
        await rig.subscribe(sid)
        rig.store.tag_gate.set()
        assert await task is True
        await settle()
        assert rig.clients == [] and rig.store.deleted == []      # the chat stays
        assert decode_tag(rig.store.chats[chat].tag) == Tag(None, None)
        await rig.sessions.shutdown()
    run(scenario)


def test_failed_delete_keeps_the_session_usable(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        sid = await rig.create()
        await rig.command(sid, "long")
        rig.store.tag_error = ChatStoreError("no access")
        with pytest.raises(ChatStoreError):
            await rig.sessions.delete(sid)
        assert rig.clients[0].disconnected and rig.sessions.state(sid) == "idle"
        rig.store.tag_error = None
        command, answer = await rig.command(sid, "again")
        assert answer == "accepted" and rig.clients[-1].prompts == ["again"]
        assert await rig.sessions.delete(sid) is True
        await rig.sessions.shutdown()
    run(scenario)


def test_watchdog_counts_each_session(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        first, second = await rig.create("a"), await rig.create("b")
        await rig.subscribe(first)
        await rig.subscribe(second)

        def last(workspace: str) -> FakeClient:
            return [c for c in rig.clients if c.options.cwd == str(folder(root, workspace))][-1]

        for delay in (1, 5, 30):
            last("a").crash()
            await rig.timer.advance(delay)
        last("a").crash()
        await rig.timer.advance(1)
        assert rig.sessions.state(first) == "stopped"
        last("b").crash()
        await rig.timer.advance(1)                      # the first back-off value: b has its own count
        assert rig.sessions.state(second) == "idle" and rig.sessions.open_sessions() == 1
        assert last("b").connected and not last("b").disconnected
        await rig.sessions.shutdown()
    run(scenario)


def test_failures_out_of_the_window_do_not_count(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.subscribe(sid)
        for _ in range(6):
            rig.clients[-1].crash()
            await rig.timer.advance(300)                # two failures in each window of 600 s
        assert rig.sessions.state(sid) == "idle" and len(rig.clients) == 7
        await rig.sessions.shutdown()
    run(scenario)


def test_shutdown_ends_each_task(root: Path) -> None:
    async def scenario() -> None:
        rig = Rig(root)
        rig.behaviour.answer = no_result
        ids = [await rig.create(name) for name in ("a", "b", "c", "d")]
        await rig.subscribe(ids[0])
        rig.clients[-1].crash()
        await settle()                                  # a: the back-off runs
        await rig.unsubscribe(await rig.subscribe(ids[1]))      # b: the close timer runs
        await rig.command(ids[2], "long")               # c: a command runs
        rig.behaviour.connect_gate = asyncio.Event()
        await rig.command(ids[3], "waits")              # d: the start waits
        checks = [asyncio.create_task(rig.sessions.silence_check()), asyncio.create_task(rig.sessions.heartbeat())]
        await settle()
        await rig.sessions.shutdown()
        for task in checks:
            task.cancel()
        await asyncio.gather(*checks, return_exceptions=True)
        assert asyncio.all_tasks() == {asyncio.current_task()}
        assert all(client.disconnected for client in rig.clients)
        assert rig.sessions.open_sessions() == 0
        with pytest.raises(SessionNotFoundError):
            await rig.sessions.run_command(ids[0], cid(), "late")
        await rig.subscribe(ids[1])
        assert rig.sessions.open_sessions() == 0        # no start after the shutdown
    run(scenario)


def test_environment_of_claude_code_has_no_home(tmp_path: Path) -> None:
    env = claude_env("token")
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "token"
    assert "HOME" not in env and "CLAUDE_CONFIG_DIR" not in env
