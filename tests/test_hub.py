"""Tests of the event hub: replay, state, streams, validation, queue limit."""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Coroutine

import pytest

from gustav_claude_server.hub import AgentEvents, EventHub, SessionEvents, StreamSource, Subscriber
from gustav_claude_server import messages
from gustav_claude_server.jsontypes import JsonObject

S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
REPLAY = 600.0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(queue_size: int = 1000) -> tuple[EventHub, Clock]:
    clock = Clock()
    return EventHub(lambda: REPLAY, clock, queue_size), clock


def drain(sub: Subscriber) -> list[str]:
    names: list[str] = []
    while not sub.queue.empty():
        item = sub.queue.get_nowait()
        names.append("END" if item is None else item[0])
    return names


def cid() -> str:
    return str(uuid.uuid4())


def run(test: Callable[[], Coroutine[object, object, None]]) -> None:
    asyncio.run(test())


def test_protocols_are_implemented() -> None:
    hub, _ = make()
    events: SessionEvents = hub
    source: StreamSource = hub
    agent: AgentEvents = hub
    assert events.state(S1) == "idle"
    assert source.total_stream_count() == 0
    assert agent is hub


def test_first_event_is_state_with_session_and_no_agent() -> None:
    async def body() -> None:
        hub, _ = make()
        sub = hub.subscribe(S1)
        item = await sub.get()
        assert item == ("state", {"session": S1, "state": "idle"})

    run(body)


def test_state_dedup_and_sessions_are_separate() -> None:
    hub, _ = make()
    a, b = hub.subscribe(S1), hub.subscribe(S2)
    drain(a)
    drain(b)
    hub.set_state(S1, "idle")
    assert drain(a) == []
    hub.set_state(S1, "working")
    hub.set_state(S1, "working")
    assert drain(a) == ["state"]
    assert drain(b) == []
    assert hub.state(S1) == "working"
    assert hub.state(S2) == "idle"
    assert drain(hub.subscribe(S1)) == ["state"]


def test_replay_rules() -> None:
    hub, clock = make()
    hub.reply(S1, cid(), "text")  # no stream: not sent
    hub.reply(S2, cid(), "other")
    first = hub.subscribe(S1)
    assert drain(first) == ["state", "reply"]
    # No stream got it: a second stream also gets it, until mark_sent.
    second = hub.subscribe(S1)
    item = second.queue.get_nowait()
    reply = second.queue.get_nowait()
    assert item is not None and reply is not None
    hub.mark_sent(S1, reply[1])
    assert drain(hub.subscribe(S1)) == ["state"]
    assert drain(hub.subscribe(S2)) == ["state", "reply"]  # per session


def test_replay_age_limit() -> None:
    hub, clock = make()
    hub.reply(S1, cid(), "text")
    clock.now += REPLAY
    assert drain(hub.subscribe(S1)) == ["state", "reply"]
    clock.now += 0.1
    assert drain(hub.subscribe(S1)) == ["state"]


def test_mark_sent_ignores_other_body_and_new_reply_resets() -> None:
    hub, _ = make()
    hub.reply(S1, cid(), "one")
    hub.mark_sent(S1, {"x": "y"})
    assert drain(hub.subscribe(S1)) == ["state", "reply"]
    reply = hub.last_reply(S1)
    assert reply is not None
    hub.mark_sent(S1, reply.body)
    hub.reply(S1, cid(), "two")
    assert drain(hub.subscribe(S1)) == ["state", "reply"]


def test_a_background_result_comes_again_until_a_stream_got_it() -> None:
    hub, _ = make()
    hub.reply(S1, cid(), "one")
    hub.notice(S1, "command_failed", "Limit.", cid())          # another notice: not replayed
    hub.notice(S1, "background_result", "Here is the joke.")
    assert drain(hub.subscribe(S1)) == ["state", "notice"]
    reply = hub.last_reply(S1)
    assert reply is not None and reply.event == "notice"
    hub.mark_sent(S1, dict(reply.body))
    assert drain(hub.subscribe(S1)) == ["state"]


def test_live_events_reach_each_stream_of_the_session_only() -> None:
    hub, _ = make()
    a1, a2, b = hub.subscribe(S1), hub.subscribe(S1), hub.subscribe(S2)
    for sub in (a1, a2, b):
        drain(sub)
    hub.status(S1, "Reads a file")
    hub.notice(S1, "lifecycle", "Session started.")
    hub.notice(S1, "command_failed", "Limit.", cid())
    assert drain(a1) == ["status", "notice", "notice"]
    assert drain(a2) == ["status", "notice", "notice"]
    assert drain(b) == []


def test_chat_event_goes_to_the_streams_of_its_session_and_is_not_replayed() -> None:
    hub, _ = make()
    a, b = hub.subscribe(S1), hub.subscribe(S2)
    drain(a)
    drain(b)
    chat: JsonObject = {"id": "c-1", "agent": "claude", "user_id": "anna", "workspace": "x", "workspace_path": "/w/anna/x",
                        "model": "opus", "effort": "medium", "title": None, "created_at": "2026-11-16T10:00:00.000Z",
                        "last_modified": "2026-11-16T10:00:00.000Z", "session": S1}
    hub.chat(S1, chat)
    item = a.queue.get_nowait()
    assert item == ("chat", {"session": S1, "chat": chat})
    assert drain(b) == []
    assert drain(hub.subscribe(S1)) == ["state"]          # a new stream does not get the chat event
    with pytest.raises(messages.MessageError):
        hub.chat(S1, {"id": "c-1"})
    assert drain(a) == []


def test_bodies_have_session_and_no_agent() -> None:
    hub, _ = make()
    sub = hub.subscribe(S1)
    drain(sub)
    hub.status(S1, "x")
    hub.reply(S1, cid(), "m")
    hub.notice(S1, "lifecycle", "t")
    while not sub.queue.empty():
        item = sub.queue.get_nowait()
        assert item is not None
        assert item[1]["session"] == S1
        assert "agent" not in item[1]


def test_validation_errors() -> None:
    hub, _ = make()
    with pytest.raises(messages.MessageError):
        hub.set_state(S1, "broken")
    assert hub.state(S1) == "idle"
    with pytest.raises(messages.MessageError):
        hub.status(S1, "x", kind="other")
    with pytest.raises(messages.MessageError):
        hub.reply(S1, "not-a-uuid", "m")
    with pytest.raises(messages.MessageError):
        hub.notice(S1, "unknown", "t")
    with pytest.raises(messages.MessageError):
        hub.notice(S1, "command_failed", "t", "not-a-uuid")
    with pytest.raises(messages.MessageError):
        hub.log("api", "LOUD", "now", "m")
    with pytest.raises(messages.MessageError):
        hub.agent_notice("command_failed", "no session")
    assert hub.last_reply(S1) is None


def test_notice_command_id_null_for_lifecycle() -> None:
    hub, _ = make()
    sub = hub.subscribe(S1)
    drain(sub)
    hub.notice(S1, "lifecycle", "t")
    item = sub.queue.get_nowait()
    assert item is not None and item[1]["command_id"] is None


def test_close_session_streams_ends_only_that_session() -> None:
    async def body() -> None:
        hub, _ = make()
        a, b = hub.subscribe(S1), hub.subscribe(S2)
        await a.get()
        await b.get()
        hub.status(S1, "last")
        hub.close_session_streams(S1)
        assert hub.stream_count(S1) == 0
        assert hub.stream_count(S2) == 1
        first = await a.get()
        assert first is not None and first[0] == "status"  # queued event first
        assert await a.get() is None
        assert await a.get() is None  # stays ended
        assert b.queue.empty()
        hub.unsubscribe(a)  # safe after the end
        assert hub.state(S1) == "idle"

    run(body)


def test_forget_deletes_data_and_ends_streams() -> None:
    hub, _ = make()
    sub = hub.subscribe(S1)
    hub.set_state(S1, "working")
    hub.reply(S1, cid(), "m")
    hub.forget(S1)
    assert drain(sub)[-1] == "END"
    assert hub.state(S1) == "idle"
    assert hub.last_reply(S1) is None
    assert drain(hub.subscribe(S1)) == ["state"]


def test_stream_count_and_listener() -> None:
    hub, _ = make()
    calls: list[tuple[str, int]] = []
    hub.set_streams_listener(lambda s, n: calls.append((s, n)))
    a = hub.subscribe(S1)
    b = hub.subscribe(S1)
    c = hub.subscribe(S2)
    assert hub.stream_count(S1) == 2
    assert hub.total_stream_count() == 3
    hub.unsubscribe(a)
    hub.unsubscribe(a)  # second call changes nothing
    hub.unsubscribe(b)
    hub.close_session_streams(S2)
    hub.unsubscribe(c)  # already removed
    assert calls == [(S1, 1), (S1, 2), (S2, 1), (S1, 1), (S1, 0), (S2, 0)]
    hub.set_streams_listener(None)
    hub.subscribe(S1)
    assert len(calls) == 6


def test_listener_exception_does_not_break_hub() -> None:
    hub, _ = make()

    def bad(session_id: str, count: int) -> None:
        raise RuntimeError("boom")

    hub.set_streams_listener(bad)
    sub = hub.subscribe(S1)
    assert hub.stream_count(S1) == 1
    hub.status(S1, "x")
    assert drain(sub) == ["state", "status"]
    hub.unsubscribe(sub)
    assert hub.stream_count(S1) == 0


def test_agent_stream() -> None:
    hub, _ = make()
    sub = hub.subscribe_agent()
    assert drain(sub) == []
    other = hub.subscribe(S1)
    drain(other)
    hub.log("api", "INFO", "2026-11-16T10:00:00Z", "line")
    hub.agent_notice("lifecycle", "Claude server stops.")
    items = []
    while not sub.queue.empty():
        items.append(sub.queue.get_nowait())
    assert [i[0] for i in items if i is not None] == ["log", "notice"]
    notice = items[1]
    assert notice is not None
    assert "session" not in notice[1] and "agent" not in notice[1]
    assert notice[1]["command_id"] is None
    assert drain(other) == []
    assert hub.agent_stream_count() == 1
    assert hub.total_stream_count() == 1  # the session stream only
    hub.close_agent_streams()
    assert drain(sub) == ["END"]
    assert hub.agent_stream_count() == 0


def test_agent_unsubscribe() -> None:
    hub, _ = make()
    sub = hub.subscribe_agent()
    hub.unsubscribe(sub)
    assert hub.agent_stream_count() == 0
    assert drain(sub) == ["END"]


def test_queue_full_ends_stream_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    hub, _ = make(queue_size=3)
    calls: list[tuple[str, int]] = []
    hub.set_streams_listener(lambda s, n: calls.append((s, n)))
    slow, fast = hub.subscribe(S1), hub.subscribe(S1)
    drain(fast)  # slow keeps its state event; fast has room
    fast_seen: list[str] = []
    logger = logging.getLogger("claude_server")
    old = logger.propagate
    logger.propagate = True
    try:
        with caplog.at_level(logging.WARNING):
            for text in ("1", "2", "3", "4"):  # slow: state, 1, 2 fill the queue
                hub.status(S1, text)
                fast_seen.extend(drain(fast))
    finally:
        logger.propagate = old
    assert hub.stream_count(S1) == 1
    assert drain(slow) == ["END"]  # queue cleared, then the end
    assert fast_seen == ["status"] * 4
    assert any("4 events lost" in r.getMessage() for r in caplog.records)
    assert calls[-1] == (S1, 1)


def test_queue_full_on_agent_stream_ends_it() -> None:
    hub, _ = make(queue_size=2)
    sub = hub.subscribe_agent()
    for i in range(3):
        hub.log("api", "INFO", "t", str(i))
    assert hub.agent_stream_count() == 0
    assert drain(sub) == ["END"]


def test_default_queue_size_is_1000() -> None:
    hub = EventHub(lambda: REPLAY)
    sub = hub.subscribe(S1)
    assert sub.limit == 1000
    for i in range(999):
        hub.status(S1, str(i))
    assert hub.stream_count(S1) == 1
    hub.status(S1, "one too many")
    assert hub.stream_count(S1) == 0


def test_end_of_a_stream_with_a_full_queue_keeps_the_events() -> None:
    hub, _ = make(queue_size=2)
    session, agent = hub.subscribe(S1), hub.subscribe_agent()
    hub.status(S1, "x")  # the session queue is full: state, status
    hub.log("api", "INFO", "t", "1")
    hub.log("api", "INFO", "t", "2")  # the agent queue is full
    hub.close_session_streams(S1)
    hub.close_agent_streams()
    assert drain(session) == ["state", "status", "END"]
    assert drain(agent) == ["log", "log", "END"]


def test_mark_sent_accepts_a_copy_and_ignores_an_older_reply() -> None:
    hub, _ = make()
    sub = hub.subscribe(S1)
    drain(sub)
    hub.reply(S1, cid(), "old")
    old = sub.queue.get_nowait()
    hub.reply(S1, cid(), "new")
    new = sub.queue.get_nowait()
    assert old is not None and new is not None
    hub.mark_sent(S1, dict(old[1]))  # the stream wrote the old reply: the new one is not sent
    assert drain(hub.subscribe(S1)) == ["state", "reply"]
    hub.mark_sent(S1, dict(new[1]))
    assert drain(hub.subscribe(S1)) == ["state"]


def test_mark_sent_of_unknown_session_changes_nothing() -> None:
    hub, _ = make()
    hub.mark_sent(S1, {"session": S1})
    assert hub.last_reply(S1) is None


class ToAgentStream(logging.Handler):
    """Does what the log handler of `app` does: each log line becomes a `log` event."""

    def __init__(self, hub: AgentEvents) -> None:
        super().__init__()
        self.hub = hub
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {record.getMessage()}")
        self.hub.log("api", record.levelname, "t", record.getMessage())


def test_warning_that_fills_an_agent_stream_gives_a_second_warning() -> None:
    hub, _ = make(queue_size=2)
    handler = ToAgentStream(hub)
    logger = logging.getLogger("claude_server")
    logger.addHandler(handler)
    try:
        slow_agent, agent = hub.subscribe_agent(), hub.subscribe_agent()
        hub.log("api", "INFO", "t", "1")
        hub.log("api", "INFO", "t", "2")  # both agent queues are full
        drain(agent)
        slow_session = hub.subscribe(S1)
        hub.status(S1, "1")
        hub.status(S1, "2")  # ends slow_session; its warning ends slow_agent
    finally:
        logger.removeHandler(handler)
    assert handler.lines == [
        f"WARNING Session {S1}: stream closed, queue full, 3 events lost.",
        "WARNING Agent stream: stream closed, queue full, 3 events lost.",
    ]
    assert drain(slow_session) == ["END"]
    assert drain(slow_agent) == ["END"]
    assert drain(agent) == ["log", "log"]  # the two warnings
    assert hub.agent_stream_count() == 1


def test_listener_exception_is_logged_as_error() -> None:
    hub, _ = make()
    handler = ToAgentStream(hub)
    logger = logging.getLogger("claude_server")
    logger.addHandler(handler)

    def bad(session_id: str, count: int) -> None:
        raise RuntimeError("boom")

    hub.set_streams_listener(bad)
    try:
        hub.subscribe(S1)
    finally:
        logger.removeHandler(handler)
    assert handler.lines == [f"ERROR Stream listener failed for session {S1}: RuntimeError: boom"]


def test_listener_can_publish_and_close() -> None:
    hub, _ = make()

    def listener(session_id: str, count: int) -> None:
        if count == 1:
            hub.set_state(session_id, "working")
            hub.notice(session_id, "lifecycle", "Session resumed.")
        if count == 2:
            hub.forget(session_id)

    hub.set_streams_listener(listener)
    first = hub.subscribe(S1)
    assert drain(first) == ["state", "state", "notice"]  # the state of the stream start is first
    second = hub.subscribe(S1)
    assert drain(first) == ["END"]
    assert drain(second) == ["state", "END"]
    assert hub.stream_count(S1) == 0
    assert hub.state(S1) == "idle"


def test_subscribe_rejects_an_empty_session_id() -> None:
    hub, _ = make()
    with pytest.raises(messages.MessageError):
        hub.subscribe("")
    assert hub.total_stream_count() == 0
    assert hub._channels == {}


def test_channel_with_no_data_is_deleted() -> None:
    hub, _ = make()
    sub = hub.subscribe(S1)
    hub.status(S2, "no stream")
    hub.notice(S2, "lifecycle", "no stream")
    hub.set_state(S2, "idle")
    assert set(hub._channels) == {S1}
    hub.set_state(S1, "working")
    hub.set_state(S1, "idle")
    hub.unsubscribe(sub)
    assert hub._channels == {}
    # A state or a last reply keeps the channel until forget.
    hub.set_state(S1, "stopped")
    hub.reply(S2, cid(), "m")
    hub.close_session_streams(S1)
    assert set(hub._channels) == {S1, S2}
    hub.forget(S1)
    hub.forget(S2)
    assert hub._channels == {}
