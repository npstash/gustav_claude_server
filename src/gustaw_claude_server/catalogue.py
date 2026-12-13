"""The sessions of the agent API and the session store of Claude Code.

A session of the agent API has its own ID. Its current Claude chat carries a
tag with that ID. A new session lives only in memory until Claude Code gives a
Claude session ID. The server keeps no file of its own.
"""
from __future__ import annotations

import asyncio
import builtins
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from claude_agent_sdk import SDKSessionInfo, delete_session, get_session_info, list_sessions, tag_session
from claude_agent_sdk._internal.session_mutations import _find_session_file
from claude_agent_sdk._internal.sessions import _get_projects_dir

from . import logs
from .jsontypes import JsonObject, JsonValue

from .workspace import WorkspaceNotFoundError, WorkspaceRootError, check_root, relative, resolve

log = logs.get("claude_session")

# The schema requires the field agent in a Session. The Agent Broker replaces it with the name
# of the agent in its configuration.
AGENT_NAME = "claude"

type SessionState = Literal["idle", "working", "stopped"]
type StateSource = Callable[[str], SessionState]
type SettingName = Literal["model", "effort", "instructions"]


def _idle(_session_id: str) -> SessionState:
    return "idle"


def _utc(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, tz=UTC)


def iso(moment: datetime) -> str:
    """Give the time as ISO 8601 in UTC with the suffix Z (schema UtcDateTime)."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# The tag of a Claude chat
# ---------------------------------------------------------------------------

TAG_KEYS = frozenset({"client", "session", "created_at"})
SETTING_KEYS = frozenset({"model", "effort", "tools", "instructions"})     # optional: an older tag does not have them
ALL_TOOLS: JsonObject = {"allow": None, "deny": []}       # the tool policy of a session with each tool


def _names(value: JsonValue) -> list[str] | None:
    """Sorted unique tool names, or None if the value is not a list of names."""
    if not isinstance(value, list):
        return None
    names: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item:
            return None
        names.add(item)
    return sorted(names)


def tool_policy(value: JsonValue) -> JsonObject | None:
    """A ToolPolicy of the schema with sorted unique names, or None if the value is not one."""
    if not isinstance(value, dict) or set(value) != {"allow", "deny"}:
        return None
    allow = None if value["allow"] is None else _names(value["allow"])
    deny = _names(value["deny"])
    if deny is None or (value["allow"] is not None and allow is None):
        return None
    allowed: JsonValue = None if allow is None else list[JsonValue](allow)
    return {"allow": allowed, "deny": list[JsonValue](deny)}


@dataclass(frozen=True)
class Tag:
    """The content of the tag of a Claude chat.

    ``model`` and ``effort`` None: an older tag; the session uses DEFAULT_MODEL and DEFAULT_EFFORT.
    ``tools`` None: each tool. ``instructions`` None: the client gave no instructions.
    """

    client: str | None
    session: str
    created_at: datetime
    model: str | None = None
    effort: str | None = None
    tools: JsonObject | None = None
    instructions: str | None = None


def encode_tag(tag: Tag) -> str:
    """Give the tag text. The text is ASCII, so the Unicode filter of the SDK does not change it."""
    body: JsonObject = {"client": tag.client, "session": tag.session, "created_at": iso(tag.created_at),
                        "model": tag.model, "effort": tag.effort, "tools": tag.tools}
    if tag.instructions:
        body["instructions"] = tag.instructions
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True)


def decode_tag(text: str | None) -> Tag | None:
    """Give the tag of a tag text. Give None for a text that is not in the format of the tag."""
    if not text:
        return None
    try:
        body: JsonValue = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict) or not TAG_KEYS <= set(body) <= TAG_KEYS | SETTING_KEYS:
        return None
    client, session, created = body["client"], body["session"], body["created_at"]
    if not (client is None or isinstance(client, str)) or not isinstance(session, str) or not session:
        return None
    model, effort = body.get("model"), body.get("effort")
    if not (model is None or isinstance(model, str)) or not (effort is None or isinstance(effort, str)):
        return None
    raw_tools = body.get("tools")
    tools = tool_policy(raw_tools) if raw_tools is not None else None
    if raw_tools is not None and tools is None:
        return None
    instructions = body.get("instructions")
    if not (instructions is None or isinstance(instructions, str)):
        return None
    if not isinstance(created, str):
        return None
    try:
        moment = datetime.fromisoformat(created)
    except ValueError:
        return None
    offset = moment.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        return None
    return Tag(client=client, session=session, created_at=moment.astimezone(UTC), model=model or None,
               effort=effort or None, tools=tools, instructions=instructions or None)


# ---------------------------------------------------------------------------
# The session store of Claude Code
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ChatInfo:
    """One stored Claude chat."""

    session_id: str                 # the Claude session ID
    cwd: str | None                 # the working folder of the chat
    tag: str | None                 # the raw tag text
    title: str | None               # the custom title, else the summary of the SDK
    created_at: datetime | None
    last_modified: datetime
    size: int | None = None         # the size of the chat file in bytes


class ChatStoreError(Exception):
    """The session store of Claude Code failed."""


class ChatNotFoundError(ChatStoreError):
    """The chat file does not exist (yet)."""


class ChatStore(Protocol):
    """The session store of Claude Code. SdkChatStore implements it; unit tests give a fake."""

    async def list_chats(self) -> list[ChatInfo]:
        """Give all chats of all projects."""
        ...

    async def get_chat(self, session_id: str) -> ChatInfo | None:
        """Give one chat, or None if it does not exist."""
        ...

    async def tag_chat(self, session_id: str, tag: str | None) -> None:
        """Write the tag. None clears it. Raise ChatNotFoundError if the chat file does not exist."""
        ...

    async def read_file_tag(self, session_id: str) -> str | None:
        """Give the last tag of the whole chat file.

        Give None for no tag, a cleared tag or no file. Raise ChatStoreError on a read failure.
        """
        ...

    async def delete_chat(self, session_id: str) -> None:
        """Remove the chat file. Do nothing if it does not exist. Raise ChatStoreError on failure."""
        ...


def _chat(info: SDKSessionInfo) -> ChatInfo:
    return ChatInfo(
        session_id=info.session_id,
        cwd=info.cwd,
        tag=info.tag,
        title=info.custom_title or info.summary or None,
        created_at=_utc(info.created_at) if info.created_at is not None else None,
        last_modified=_utc(info.last_modified),
        size=info.file_size,
    )


TAG_LINE_START = '{"type":"tag"'     # the start of a tag line; the SDK uses the same filter


def last_file_tag(session_id: str) -> str | None:
    """Read the whole chat file and give the text of its last tag line. Blocking file I/O.

    The SDK finds the file. An empty tag (a cleared tag) gives None.
    """
    path = _find_session_file(session_id, None) if _is_uuid(session_id) else None
    if path is None:
        return None
    last: str | None = None
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.startswith(TAG_LINE_START):
                continue
            try:
                body: JsonValue = json.loads(line)
            except ValueError:
                continue
            if isinstance(body, dict):
                value = body.get("tag")
                if isinstance(value, str):
                    last = value
    return last or None


def _better(item: _Found, known: _Found) -> bool:
    """A chat with the tag of the session wins over its untagged chat. Then the newest chat wins."""
    return (item.tagged, item.record.last_modified) > (known.tagged, known.record.last_modified)


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def projects_folder(home: Path) -> Path:
    """Give the folder of the Claude chats for a home folder of Claude Code."""
    return home / ".claude" / "projects"


class SdkChatStore:
    """The session store of Claude Code through the session functions of the Claude Agent SDK.

    The SDK functions do blocking file I/O. Each call runs in a worker thread (asyncio.to_thread).
    The SDK finds the store through CLAUDE_CONFIG_DIR or HOME of this process. The Claude Code
    processes inherit this environment. Do not give them a different HOME or CLAUDE_CONFIG_DIR.
    The constructor makes sure that the SDK uses ``home``.

    The SDK reads the tag only from the last 64 KB of a chat file. Claude Code writes the tag
    again at the end of the file while it adds to the chat, and at its exit.
    """

    def __init__(self, home: Path) -> None:
        self.folder = projects_folder(home)
        found = _get_projects_dir()
        if found.resolve() != self.folder.resolve():
            raise ChatStoreError(
                f"the Claude Agent SDK uses the session store {found}, not {self.folder}: "
                f"set HOME to {home} and do not set CLAUDE_CONFIG_DIR")

    async def list_chats(self) -> list[ChatInfo]:
        try:
            infos = await asyncio.to_thread(list_sessions)
        except OSError as exc:
            raise ChatStoreError(f"the Claude chats cannot be listed: {exc}") from None
        return [_chat(info) for info in infos]

    async def get_chat(self, session_id: str) -> ChatInfo | None:
        try:
            info = await asyncio.to_thread(get_session_info, session_id)
        except OSError as exc:
            raise ChatStoreError(f"the Claude chat {session_id} cannot be read: {exc}") from None
        return _chat(info) if info is not None else None

    async def tag_chat(self, session_id: str, tag: str | None) -> None:
        try:
            await asyncio.to_thread(tag_session, session_id, tag)
        except FileNotFoundError as exc:
            raise ChatNotFoundError(str(exc)) from None
        except (OSError, ValueError) as exc:
            raise ChatStoreError(f"the tag of the Claude chat {session_id} cannot be written: {exc}") from None

    async def read_file_tag(self, session_id: str) -> str | None:
        try:
            return await asyncio.to_thread(last_file_tag, session_id)
        except FileNotFoundError:
            return None     # the file was deleted after the SDK found it
        except OSError as exc:
            raise ChatStoreError(f"the Claude chat {session_id} cannot be read: {exc}") from None

    async def delete_chat(self, session_id: str) -> None:
        try:
            await asyncio.to_thread(delete_session, session_id)
        except (FileNotFoundError, ValueError):
            return      # no such chat; an ID that is not a UUID has no file
        except OSError as exc:
            raise ChatStoreError(f"the Claude chat {session_id} cannot be deleted: {exc}") from None


# ---------------------------------------------------------------------------
# The sessions of the agent API
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SessionRecord:
    """One session of the agent API."""

    id: str                         # the session ID of the agent API
    client: str | None
    workspace: str                  # the relative form, e.g. x; "." for the root
    workspace_path: Path
    created_at: datetime
    claude_session_id: str | None   # None while the session is only in memory
    title: str | None
    last_modified: datetime
    model: str | None               # None: an older session; it uses DEFAULT_MODEL
    effort: str | None              # None: an older session; it uses DEFAULT_EFFORT
    tools: JsonObject | None = None  # the ToolPolicy; None: each tool
    instructions: str | None = None  # the instructions of the client for Claude; None: no instructions


class SessionNotFoundError(KeyError):
    """No session has this ID. The API answers 404."""


def session_body(record: SessionRecord, *, state: SessionState = "idle", agent: str = AGENT_NAME,
                 default_model: str = "opus", default_effort: str = "medium") -> JsonObject:
    """Give the JSON body ``Session`` of the schema of the Agent Broker.

    A session with no model or effort in its tag gets DEFAULT_MODEL and DEFAULT_EFFORT.
    """
    return {
        "id": record.id,
        "agent": agent,
        "client": record.client,
        "workspace": record.workspace,
        "workspace_path": str(record.workspace_path),
        "state": state,
        "title": record.title,
        "created_at": iso(record.created_at),
        "last_modified": iso(record.last_modified),
        "model": record.model or default_model,
        "effort": record.effort or default_effort,
        "tools": record.tools if record.tools is not None else dict(ALL_TOOLS),
    }


class SessionCatalogue(Protocol):
    """The sessions of the agent API. The API and the processes of the sessions use it."""

    @property
    def root_error(self) -> str | None:
        """The reason why WORKSPACE_ROOT is not usable, or None."""
        ...

    async def create(self, client: str | None, workspace: str, force: bool, model: str, effort: str,
                     tools: JsonObject | None = None, instructions: str | None = None) -> SessionRecord:
        """Make a session in memory with its settings.

        Raise InvalidWorkspaceError (400) or WorkspaceNotFoundError (404).
        """
        ...

    async def list(self) -> list[SessionRecord]:
        """Give all sessions under WORKSPACE_ROOT."""
        ...

    async def get(self, session_id: str) -> SessionRecord | None:
        """Give one session, or None."""
        ...

    async def delete(self, session_id: str) -> bool:
        """Remove the session and its chats. Give False if it does not exist."""
        ...

    async def bind(self, session_id: str, claude_session_id: str) -> None:
        """Bind the current Claude chat to the session and write its tag. Raise SessionNotFoundError."""
        ...

    async def set_setting(self, session_id: str, name: SettingName, value: str | None) -> None:
        """Keep the model, the effort or the instructions of the session in its tag.

        Raise SessionNotFoundError. A failed tag write is logged; the next bind writes the tag again.
        """
        ...

    def set_state_source(self, state: StateSource) -> None:
        """Set the function that gives the state of a session."""
        ...

    def body(self, record: SessionRecord) -> JsonObject:
        """Give the body ``Session`` with the current state."""
        ...

    def list_body(self, records: builtins.list[SessionRecord]) -> JsonObject:
        """Give the body ``SessionList``."""
        ...


@dataclass
class _Entry:
    """A session that this server made or bound. Memory wins over the store for this ID."""

    id: str
    client: str | None
    workspace: str
    workspace_path: Path
    created_at: datetime
    claude_session_id: str | None = None
    model: str | None = None
    effort: str | None = None
    tools: JsonObject | None = None
    instructions: str | None = None
    tagged: bool = False                                # the tag of the current chat is written
    old_chats: set[str] = field(default_factory=set)    # earlier chats with a tag to clear


@dataclass(frozen=True)
class _Found:
    record: SessionRecord
    tagged: bool


class Catalogue:
    """The sessions of the agent API over a ChatStore. Implements SessionCatalogue.

    ``root`` is WORKSPACE_ROOT. If it is not usable, the catalogue logs an ERROR, lists no
    session, and ``create`` raises WorkspaceNotFoundError with the reason.
    """

    def __init__(
        self,
        store: ChatStore,
        root: str | Path,
        *,
        state: StateSource = _idle,
        agent: str = AGENT_NAME,
        defaults: Callable[[], tuple[str, str]] = lambda: ("opus", "medium"),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self._store = store
        self._state = state
        self._agent = agent
        self._defaults = defaults       # DEFAULT_MODEL and DEFAULT_EFFORT
        self._now = now
        self._new_id = new_id
        self._entries: dict[str, _Entry] = {}
        self._hints: dict[str, str] = {}        # API session ID -> Claude session ID, from the store
        # Claude session ID -> (last change, size, tag of the whole file): the reads of the fallback search.
        self._file_tags: dict[str, tuple[datetime, int | None, str | None]] = {}
        self._lock = asyncio.Lock()
        self._root: Path | None = None
        self._root_error: str | None = None
        try:
            self._root = check_root(root)
        except WorkspaceRootError as exc:
            self._root_error = str(exc)
            log.error("The workspace root is not usable: %s", exc)

    @property
    def root(self) -> Path | None:
        return self._root

    @property
    def root_error(self) -> str | None:
        return self._root_error

    def set_state_source(self, state: StateSource) -> None:
        self._state = state

    def body(self, record: SessionRecord) -> JsonObject:
        model, effort = self._defaults()
        return session_body(record, state=self._state(record.id), agent=self._agent, default_model=model,
                            default_effort=effort)

    def list_body(self, records: builtins.list[SessionRecord]) -> JsonObject:
        sessions: list[JsonValue] = [self.body(record) for record in records]
        return {"sessions": sessions}

    async def create(self, client: str | None, workspace: str, force: bool, model: str, effort: str,
                     tools: JsonObject | None = None, instructions: str | None = None) -> SessionRecord:
        if self._root is None:
            raise WorkspaceNotFoundError(self._root_error or "the workspace root is not usable")
        name, path = resolve(self._root, workspace, force)
        entry = _Entry(id=self._new_id(), client=client, workspace=name, workspace_path=path,
                       created_at=self._now(), model=model, effort=effort, tools=tools,
                       instructions=instructions or None)
        self._entries[entry.id] = entry
        log.info("Session %s created in the workspace %s", entry.id, name)
        return self._record(entry, None)

    async def list(self) -> list[SessionRecord]:
        if self._root is None:
            return []
        chats = await self._store.list_chats()
        by_id = {chat.session_id: chat for chat in chats}
        claimed = self._claimed()
        found: dict[str, _Found] = {}
        for chat in chats:
            item = self._from_chat(chat, claimed)
            if item is None:
                continue
            known = found.get(item.record.id)
            if known is None or _better(item, known):
                found[item.record.id] = item
        for item in found.values():
            if item.record.claude_session_id is not None:
                self._hints[item.record.id] = item.record.claude_session_id
        records = {key: item.record for key, item in found.items()}
        for entry in self._entries.values():
            current = by_id.get(entry.claude_session_id) if entry.claude_session_id is not None else None
            records[entry.id] = self._record(entry, current)
        return sorted(records.values(), key=lambda record: record.last_modified, reverse=True)

    async def get(self, session_id: str) -> SessionRecord | None:
        entry = self._entries.get(session_id)
        if entry is not None:
            chat: ChatInfo | None = None
            if entry.claude_session_id is not None:
                chat = await self._store.get_chat(entry.claude_session_id)
            return self._record(entry, chat)
        item = await self._find(session_id)
        return item.record if item is not None else None

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            entry = self._entries.get(session_id)
            chats: set[str] = set()
            if entry is not None:
                chats |= entry.old_chats
                if entry.claude_session_id is not None:
                    chats.add(entry.claude_session_id)
            else:
                item = await self._find(session_id)
                if item is None:
                    return False
                if item.record.claude_session_id is not None:
                    chats.add(item.record.claude_session_id)    # also a chat that the fallback search found
            if self._root is not None:
                # Each chat with the tag of this session, also an older duplicate.
                for chat in await self._store.list_chats():
                    tag = decode_tag(chat.tag)
                    api_id = tag.session if tag is not None else chat.session_id
                    if api_id == session_id and relative(self._root, chat.cwd or "") is not None:
                        chats.add(chat.session_id)
            for chat_id in sorted(chats):
                await self._store.delete_chat(chat_id)
            self._entries.pop(session_id, None)
            self._hints.pop(session_id, None)
            log.info("Session %s deleted", session_id)
            return True

    async def bind(self, session_id: str, claude_session_id: str) -> None:
        """Bind the current Claude chat to the session.

        Call it each time a Claude session ID is known, also with the same ID. It writes the tag
        if it is missing or different, e.g. before Claude Code wrote the chat file. It clears the
        tags of the earlier chats only after the tag of the new chat is written. Raise SessionNotFoundError.
        """
        async with self._lock:
            entry = await self._entry(session_id)
            if entry.claude_session_id != claude_session_id:
                if entry.claude_session_id is not None:
                    entry.old_chats.add(entry.claude_session_id)
                    log.info("Session %s: new Claude chat %s replaces %s", session_id, claude_session_id,
                             entry.claude_session_id)
                entry.claude_session_id = claude_session_id
                entry.tagged = False
            entry.old_chats.discard(claude_session_id)
            if entry.tagged:
                entry.tagged = await self._tag_present(entry, claude_session_id)
            if not entry.tagged:
                entry.tagged = await self._write_tag(entry, claude_session_id)
            if entry.tagged:
                await self._clear_old(entry)

    async def set_setting(self, session_id: str, name: SettingName, value: str | None) -> None:
        async with self._lock:
            entry = await self._entry(session_id)
            if name == "model":
                entry.model = value or None
            elif name == "effort":
                entry.effort = value or None
            else:
                entry.instructions = value or None
            if entry.claude_session_id is None:
                return      # the first bind writes the tag
            entry.tagged = await self._write_tag(entry, entry.claude_session_id)

    async def _entry(self, session_id: str) -> _Entry:
        """Give the entry in memory of a session. Make it from the store if necessary. Raise SessionNotFoundError."""
        entry = self._entries.get(session_id)
        if entry is not None:
            return entry
        item = await self._find(session_id)
        if item is None:
            raise SessionNotFoundError(session_id)
        record = item.record
        entry = _Entry(id=record.id, client=record.client, workspace=record.workspace,
                       workspace_path=record.workspace_path, created_at=record.created_at,
                       claude_session_id=record.claude_session_id, model=record.model, effort=record.effort,
                       tools=record.tools, instructions=record.instructions,
                       tagged=item.tagged)
        self._entries[entry.id] = entry
        return entry

    @staticmethod
    def _tag(entry: _Entry) -> Tag:
        return Tag(client=entry.client, session=entry.id, created_at=entry.created_at, model=entry.model,
                   effort=entry.effort, tools=entry.tools, instructions=entry.instructions)

    async def _tag_present(self, entry: _Entry, claude_session_id: str) -> bool:
        """Check the tag in the store. The SDK reads a tag only from the end of the chat file."""
        try:
            chat = await self._store.get_chat(claude_session_id)
        except ChatStoreError as exc:
            log.warning("Session %s: the Claude chat %s cannot be read: %s", entry.id, claude_session_id, exc)
            return True     # no evidence of a missing tag; check again at the next bind
        if chat is None:
            return True     # the store does not show the chat; it keeps the earlier tag
        # Compare all fields: a Claude Code process can write an older tag of the session again.
        # The round trip gives the time in the precision of the tag (milliseconds).
        found = decode_tag(chat.tag)
        return found is not None and found == decode_tag(encode_tag(self._tag(entry)))

    async def _write_tag(self, entry: _Entry, claude_session_id: str) -> bool:
        try:
            await self._store.tag_chat(claude_session_id, encode_tag(self._tag(entry)))
        except ChatNotFoundError:
            log.debug("Session %s: the Claude chat %s has no file yet; the tag waits", entry.id,
                      claude_session_id)
            return False
        except ChatStoreError as exc:
            log.warning("Session %s: the tag of the Claude chat %s is not written: %s", entry.id,
                        claude_session_id, exc)
            return False
        log.debug("Session %s: tag written to the Claude chat %s", entry.id, claude_session_id)
        return True

    async def _clear_old(self, entry: _Entry) -> None:
        """Clear the tags of the earlier chats. Each one becomes a session of its own."""
        for chat_id in sorted(entry.old_chats):
            try:
                await self._store.tag_chat(chat_id, None)
            except ChatNotFoundError:
                log.debug("Session %s: the earlier Claude chat %s has no file", entry.id, chat_id)
            except ChatStoreError as exc:
                log.warning("Session %s: the tag of the earlier Claude chat %s is not cleared: %s", entry.id,
                            chat_id, exc)
                continue
            else:
                log.info("Session %s: the tag of the earlier Claude chat %s is cleared", entry.id, chat_id)
            entry.old_chats.discard(chat_id)

    def _claimed(self) -> set[str]:
        """The Claude session IDs that belong to a session in memory."""
        claimed: set[str] = set()
        for entry in self._entries.values():
            claimed |= entry.old_chats
            if entry.claude_session_id is not None:
                claimed.add(entry.claude_session_id)
        return claimed

    def _from_chat(self, chat: ChatInfo, claimed: set[str]) -> _Found | None:
        """Give the session of a stored chat, or None if the chat is not listed.

        ``claimed`` is the result of _claimed.
        """
        if self._root is None or chat.session_id in claimed:
            return None
        name = relative(self._root, chat.cwd or "")
        if name is None:
            return None
        tag = decode_tag(chat.tag)
        api_id = tag.session if tag is not None else chat.session_id
        if api_id in self._entries:
            return None
        tools: JsonObject | None = None
        instructions: str | None = None
        if tag is not None:
            client, created, model, effort, tools = tag.client, tag.created_at, tag.model, tag.effort, tag.tools
            instructions = tag.instructions
        else:
            client, created, model, effort = None, chat.created_at or chat.last_modified, None, None
        path = self._root if name == "." else self._root / name
        record = SessionRecord(id=api_id, client=client, workspace=name, workspace_path=path,
                               created_at=created, claude_session_id=chat.session_id, title=chat.title,
                               last_modified=chat.last_modified, model=model, effort=effort, tools=tools,
                               instructions=instructions)
        return _Found(record=record, tagged=tag is not None)

    async def _find(self, session_id: str) -> _Found | None:
        """Find a session in the store: first the hint, then all chats.

        A chat with a tag can have a newer chat with the same tag. Only the search in all chats
        finds the newest one. A chat with the tag wins over the untagged chat with the ID itself
       : after /clear, the old chat of a session of an untagged chat has no tag, but its ID is the session ID.
        If no chat has the tag in the tail of its file, search the whole files.
        Do this also if only the untagged chat with the ID matches: the new chat of a session of an untagged chat
        after /clear can have its tag out of the tail.
        """
        if self._root is None:
            return None
        claimed = self._claimed()
        hint = self._hints.get(session_id)
        if hint is not None:
            chat = await self._store.get_chat(hint)
            item = self._from_chat(chat, claimed) if chat is not None else None
            if item is not None and item.record.id == session_id and item.tagged:
                return item
        best: _Found | None = None
        chats = await self._store.list_chats()
        for chat in chats:
            item = self._from_chat(chat, claimed)
            if item is None or item.record.id != session_id:
                continue
            if best is None or _better(item, best):
                best = item
        if best is None or not best.tagged:
            best = await self._search_files(session_id, chats, claimed) or best
        if best is not None and best.record.claude_session_id is not None:
            self._hints[session_id] = best.record.claude_session_id
        return best

    async def _search_files(self, session_id: str, chats: builtins.list[ChatInfo],
                            claimed: set[str]) -> _Found | None:
        """Find the session in the whole files of the untagged chats. Write the tag again.

        The SDK reads a tag only from the last 64 KB of a chat file. Only the last tag line of a
        file counts: an empty tag line or a different tag after it ends the binding. The
        search reads a file again only after a change of the file.
        """
        root = self._root
        # The API session IDs are UUIDs. The ID of a chat with a tag is not an API session ID.
        if root is None or not _is_uuid(session_id) or any(
                chat.session_id == session_id and decode_tag(chat.tag) is not None for chat in chats):
            return None
        reads: dict[str, tuple[datetime, int | None, str | None]] = {}
        best: _Found | None = None
        for chat in chats:
            if chat.session_id in claimed or decode_tag(chat.tag) is not None:
                continue
            if relative(root, chat.cwd or "") is None:
                continue
            known = self._file_tags.get(chat.session_id)
            if known is not None and known[:2] == (chat.last_modified, chat.size):
                text = known[2]
            else:
                text = await self._store.read_file_tag(chat.session_id)
            reads[chat.session_id] = (chat.last_modified, chat.size, text)
            tag = decode_tag(text)
            if tag is None or tag.session != session_id:
                continue
            item = self._from_chat(replace(chat, tag=text), claimed)
            if item is not None and (best is None or item.record.last_modified > best.record.last_modified):
                best = item
        self._file_tags = reads
        if best is None or best.record.claude_session_id is None:
            return None
        chat_id = best.record.claude_session_id
        log.info("Session %s: the tag is found only in the whole file of the Claude chat %s", session_id, chat_id)
        if session_id in self._entries:
            return best         # a bind writes the tag of the session in memory
        record = best.record
        tag = Tag(client=record.client, session=record.id, created_at=record.created_at, model=record.model,
                  effort=record.effort, tools=record.tools, instructions=record.instructions)
        try:
            await self._store.tag_chat(chat_id, encode_tag(tag))
        except ChatStoreError as exc:
            log.warning("Session %s: the tag of the Claude chat %s is not written again: %s", session_id, chat_id,
                        exc)
            return replace(best, tagged=False)
        return best

    def _record(self, entry: _Entry, chat: ChatInfo | None) -> SessionRecord:
        return SessionRecord(
            id=entry.id,
            client=entry.client,
            workspace=entry.workspace,
            workspace_path=entry.workspace_path,
            created_at=entry.created_at,
            claude_session_id=entry.claude_session_id,
            title=chat.title if chat is not None else None,
            last_modified=chat.last_modified if chat is not None else entry.created_at,
            model=entry.model,
            effort=entry.effort,
            tools=entry.tools,
            instructions=entry.instructions,
        )
