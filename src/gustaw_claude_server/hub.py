"""The event streams of the server.

The hub has one channel for each API session ID and one agent stream. It sends each
event of a session to each stream of that session. It keeps the state and the last reply
of each session until `forget`. It keeps no other events.

Call each function of the hub in the event loop. The hub has no lock.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from . import logs, messages
from .jsontypes import JsonObject

QUEUE_SIZE = 1000
DEFAULT_STATE = "idle"

# The listener gets the session ID and the new number of streams of that session.
StreamsListener = Callable[[str, int], None]
Item = tuple[str, JsonObject]

log = logs.get("api")


@dataclass
class LastReply:
    """The last reply or background result of a session, for the replay at the next stream."""
    body: JsonObject
    ready_at: float
    sent: bool = False
    event: str = "reply"


def replayed(event: str, body: JsonObject) -> bool:
    """A reply and a background result come again at the next stream if no stream got them."""
    return event == "reply" or (event == "notice" and body.get("kind") == "background_result")


@dataclass(eq=False)
class Subscriber:
    """One stream. Read it with `get`. `get` returns None when the stream must end.

    The stream ends after `close_session_streams`, `forget`, `unsubscribe`,
    `close_agent_streams`, or when the queue holds `limit` events (the client connects again).
    Events that are queued before the end are delivered first, except after a full queue:
    then the queue is cleared.

    The queue itself has no size limit: the end mark always fits. The hub applies `limit`.
    """

    session_id: str | None
    limit: int = QUEUE_SIZE
    queue: asyncio.Queue[Item | None] = field(default_factory=asyncio.Queue)
    ended: bool = False

    async def get(self) -> Item | None:
        item = await self.queue.get()
        if item is None:
            self.queue.put_nowait(None)  # a later get ends too
        return item

    def _put(self, item: Item) -> bool:
        """Add an event. Return False, and add nothing, when the queue holds `limit` events."""
        if self.queue.qsize() >= self.limit:
            return False
        self.queue.put_nowait(item)
        return True

    def _end(self, clear: bool) -> int:
        """End the stream. With `clear`, delete the queued events. Return the number of deleted events."""
        if self.ended:
            return 0
        self.ended = True
        deleted = 0
        if clear:
            while not self.queue.empty():
                self.queue.get_nowait()
                deleted += 1
        self.queue.put_nowait(None)
        return deleted


class SessionEvents(Protocol):
    """What `session` uses: publish events, read stream counts, end streams.

    Each publish function raises `messages.MessageError` for a body that the schema rejects.
    Then it changes nothing and sends nothing.
    """

    def state(self, session_id: str) -> str: ...
    def set_state(self, session_id: str, state: str) -> None: ...
    def status(self, session_id: str, text: str, kind: str = "activity", language: str | None = None) -> None: ...
    def retry(self, session_id: str, text: str, attempt: int, retry_at: str, language: str | None = None) -> None: ...
    def reply(self, session_id: str, command_id: str, message: str) -> None: ...
    def notice(self, session_id: str, kind: str, text: str, command_id: str | None = None,
               language: str | None = None) -> None: ...
    def chat(self, session_id: str, chat: JsonObject) -> None: ...
    def stream_count(self, session_id: str) -> int: ...
    def set_streams_listener(self, listener: StreamsListener | None) -> None: ...
    def close_session_streams(self, session_id: str) -> None: ...
    def forget(self, session_id: str) -> None: ...


class StreamSource(Protocol):
    """What `api` uses: open and close streams, mark a reply as sent, count streams.

    Call `unsubscribe` at the end of each stream, also after `Subscriber.get` returned None.
    Call `mark_sent` after the write of each `reply` event and each `background_result` notice to a client,
    replayed or live.
    """

    def subscribe(self, session_id: str) -> Subscriber: ...
    def unsubscribe(self, sub: Subscriber) -> None: ...
    def subscribe_agent(self) -> Subscriber: ...
    def mark_sent(self, session_id: str, body: JsonObject) -> None: ...
    def total_stream_count(self) -> int: ...


class AgentEvents(Protocol):
    """What `app` and the log handler use: events of the agent stream.

    `log` and `agent_notice` raise `messages.MessageError` for a body that the schema rejects.
    """

    def log(self, component: str, level: str, time: str, message: str) -> None: ...
    def agent_notice(self, kind: str, text: str, language: str | None = None) -> None: ...
    def close_agent_streams(self) -> None: ...


@dataclass
class _Channel:
    state: str = DEFAULT_STATE
    last_reply: LastReply | None = None
    subscribers: set[Subscriber] = field(default_factory=set)


def _with_language(body: JsonObject, language: str | None) -> JsonObject:
    """The body with the language of its text, if the server knows it."""
    return body if language is None else {**body, "language": language}


class EventHub(SessionEvents, StreamSource, AgentEvents):
    def __init__(
        self,
        replay_s: Callable[[], float],
        clock: Callable[[], float] = time.monotonic,
        queue_size: int = QUEUE_SIZE,
    ):
        self._replay_s = replay_s
        self._clock = clock
        self._queue_size = queue_size
        self._channels: dict[str, _Channel] = {}
        self._agent_subscribers: set[Subscriber] = set()
        self._listener: StreamsListener | None = None
        # Log lines of the hub that wait. A log line can come back as a `log` event and fill
        # an agent stream. That gives a new line. The new line waits here: no recursion, no loss.
        self._log_lines: list[tuple[int, str]] = []
        self._log_busy = False

    # Channels.

    def _channel(self, session_id: str) -> _Channel:
        channel = self._channels.get(session_id)
        if channel is None:
            channel = self._channels[session_id] = _Channel()
        return channel

    def _drop_if_empty(self, session_id: str) -> None:
        """Delete a channel that holds no data: no stream, the default state, no last reply."""
        channel = self._channels.get(session_id)
        if channel is None or channel.subscribers or channel.last_reply is not None:
            return
        if channel.state == DEFAULT_STATE:
            del self._channels[session_id]

    def _new_subscriber(self, session_id: str | None) -> Subscriber:
        return Subscriber(session_id, self._queue_size)

    def state(self, session_id: str) -> str:
        channel = self._channels.get(session_id)
        return DEFAULT_STATE if channel is None else channel.state

    def last_reply(self, session_id: str) -> LastReply | None:
        channel = self._channels.get(session_id)
        return None if channel is None else channel.last_reply

    def stream_count(self, session_id: str) -> int:
        channel = self._channels.get(session_id)
        return 0 if channel is None else len(channel.subscribers)

    def total_stream_count(self) -> int:
        """Open session streams of all sessions. The agent stream is not counted."""
        return sum(len(c.subscribers) for c in self._channels.values())

    def agent_stream_count(self) -> int:
        return len(self._agent_subscribers)

    def set_streams_listener(self, listener: StreamsListener | None) -> None:
        """Set the function that runs after each change of the stream count of a session.

        It runs in the call that changed the count, not in a separate task. At that time the
        hub data is complete: the listener can call each function of the hub.
        The hub writes an exception of the listener to the log (ERROR) and continues.
        The count changes in `subscribe`, `unsubscribe`, `close_session_streams`, `forget`,
        and in a publish function that ends a stream with a full queue.
        """
        self._listener = listener

    def _notify(self, session_id: str) -> None:
        listener = self._listener
        if listener is None:
            return
        try:
            listener(session_id, self.stream_count(session_id))
        except Exception as exc:  # the listener is foreign code
            self._log(logging.ERROR, f"Stream listener failed for session {session_id}: {type(exc).__name__}: {exc}")

    def _log(self, level: int, text: str) -> None:
        """Write a log line of the hub. A line that comes during another line waits for its turn."""
        self._log_lines.append((level, text))
        if self._log_busy:
            return
        self._log_busy = True
        try:
            while self._log_lines:
                line_level, line = self._log_lines.pop(0)
                log.log(line_level, "%s", line)
        finally:
            self._log_busy = False

    # Session streams.

    def subscribe(self, session_id: str) -> Subscriber:
        """Add a stream. Its queue starts with the state and, if recent and not sent, the last reply or
        background result."""
        first: JsonObject = {"session": session_id, "state": self.state(session_id)}
        messages.validate_event("state", first)
        channel = self._channel(session_id)
        sub = self._new_subscriber(session_id)
        sub.queue.put_nowait(("state", first))
        reply = channel.last_reply
        if reply is not None and not reply.sent and self._clock() - reply.ready_at <= self._replay_s():
            sub.queue.put_nowait((reply.event, reply.body))
        channel.subscribers.add(sub)
        self._notify(session_id)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        """Remove a stream. Safe to call again and after the stream ended."""
        sub._end(clear=False)
        if sub.session_id is None:
            self._agent_subscribers.discard(sub)
            return
        channel = self._channels.get(sub.session_id)
        if channel is not None and sub in channel.subscribers:
            channel.subscribers.discard(sub)
            self._notify(sub.session_id)
            self._drop_if_empty(sub.session_id)

    def close_session_streams(self, session_id: str) -> None:
        """End each stream of the session. The channel and its data stay (see `forget`)."""
        channel = self._channels.get(session_id)
        if channel is None or not channel.subscribers:
            return
        for sub in list(channel.subscribers):
            sub._end(clear=False)
        channel.subscribers.clear()
        self._notify(session_id)
        self._drop_if_empty(session_id)

    def forget(self, session_id: str) -> None:
        """End each stream of the session and delete its state and its last reply."""
        self.close_session_streams(session_id)
        self._channels.pop(session_id, None)

    def mark_sent(self, session_id: str, body: JsonObject) -> None:
        """A stream got the reply or the background result: do not send it again at the next connection.

        `body` is the body of the reply that the stream got. The hub compares the content, so a
        copy of the body is sufficient. A body of an older reply changes nothing.
        """
        reply = self.last_reply(session_id)
        if reply is not None and reply.body == body:
            reply.sent = True

    def _publish(self, session_id: str, event: str, body: JsonObject) -> None:
        messages.validate_event(event, body)
        channel = self._channel(session_id)
        if replayed(event, body):
            channel.last_reply = LastReply(body, self._clock(), event=event)
        full = [sub for sub in list(channel.subscribers) if not sub._put((event, body))]
        if not full:
            self._drop_if_empty(session_id)
            return
        # First make the hub data complete. Then write the log lines and call the listener.
        lost = [sub._end(clear=True) + 1 for sub in full]  # + 1: the event of this call
        channel.subscribers.difference_update(full)
        for count in lost:
            self._warn_lost(f"Session {session_id}", count)
        self._notify(session_id)
        self._drop_if_empty(session_id)

    def _warn_lost(self, name: str, lost: int) -> None:
        self._log(logging.WARNING, f"{name}: stream closed, queue full, {lost} events lost.")

    # Publish helpers of a session.

    def set_state(self, session_id: str, state: str) -> None:
        """Set the state. The same state again sends nothing."""
        body: JsonObject = {"session": session_id, "state": state}
        messages.validate_event("state", body)
        if self.state(session_id) == state:
            return
        self._channel(session_id).state = state
        self._publish(session_id, "state", body)

    def status(self, session_id: str, text: str, kind: str = "activity", language: str | None = None) -> None:
        """``language``: the language of a text that the server wrote. None: the text is from Claude."""
        self._publish(session_id, "status", _with_language({"session": session_id, "kind": kind, "text": text},
                                                           language))

    def retry(self, session_id: str, text: str, attempt: int, retry_at: str, language: str | None = None) -> None:
        """``status`` ``retry``: ``attempt`` is the number of the next try, ``retry_at`` its time (UtcDateTime)."""
        self._publish(session_id, "status", _with_language(
            {"session": session_id, "kind": "retry", "text": text, "attempt": attempt, "retry_at": retry_at},
            language))

    def reply(self, session_id: str, command_id: str, message: str) -> None:
        body: JsonObject = {"session": session_id, "command_id": command_id, "message": message}
        self._publish(session_id, "reply", body)

    def notice(self, session_id: str, kind: str, text: str, command_id: str | None = None,
               language: str | None = None) -> None:
        body: JsonObject = {"session": session_id, "kind": kind, "command_id": command_id, "text": text}
        self._publish(session_id, "notice", _with_language(body, language))

    def chat(self, session_id: str, chat: JsonObject) -> None:
        """The event ``chat``: ``chat`` is the body ``Chat`` of the new current chat. It is not replayed."""
        self._publish(session_id, "chat", {"session": session_id, "chat": chat})

    # Agent stream.

    def subscribe_agent(self) -> Subscriber:
        """Add a stream of the agent stream. It starts empty."""
        sub = self._new_subscriber(None)
        self._agent_subscribers.add(sub)
        return sub

    def close_agent_streams(self) -> None:
        """End each stream of the agent stream. Events that are queued are delivered first."""
        for sub in list(self._agent_subscribers):
            sub._end(clear=False)
        self._agent_subscribers.clear()

    def _publish_agent(self, event: str, body: JsonObject) -> None:
        messages.validate_event(event, body)
        full = [sub for sub in list(self._agent_subscribers) if not sub._put((event, body))]
        lost = [sub._end(clear=True) + 1 for sub in full]  # + 1: the event of this call
        self._agent_subscribers.difference_update(full)
        for count in lost:
            self._warn_lost("Agent stream", count)

    def log(self, component: str, level: str, time: str, message: str) -> None:
        self._publish_agent("log", {"component": component, "level": level, "time": time, "message": message})

    def agent_notice(self, kind: str, text: str, language: str | None = None) -> None:
        self._publish_agent("notice", _with_language({"kind": kind, "command_id": None, "text": text}, language))
