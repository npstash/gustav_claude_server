"""The sessions and the chats of the agent API, and the session store of Claude Code.

A chat is a Claude chat: its ID is the Claude session ID. A session of the agent API has its own
ID and exactly one current chat. The tag of a chat holds the model and the effort of the chat,
and the data of the session that has it as its current chat. The tag moves with the current
chat. A new chat lives only in memory until Claude Code writes its chat file. The server keeps
no file of its own.
"""
from __future__ import annotations

import asyncio
import builtins
import json
import os
import shutil
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from claude_agent_sdk import (
    SDKSessionInfo,
    delete_session,
    get_session_info,
    list_sessions,
    project_key_for_directory,
    tag_session,
)
from claude_agent_sdk._internal.session_mutations import _find_session_file
from claude_agent_sdk._internal.sessions import _get_projects_dir

from . import logs
from .jsontypes import JsonObject, JsonValue

from .workspace import (
    WorkspaceNotFoundError,
    WorkspaceRootError,
    check_root,
    check_user,
    is_below,
    relative,
    remove_user_root,
    resolve,
    workspace_names,
)

log = logs.get("claude_session")

# The schema requires the field agent in a Session and a Chat. The Agent Broker replaces it with the name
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

TAG_KEYS = frozenset({"model", "effort", "session"})
SESSION_KEYS = frozenset({"id", "client", "tools", "instructions"})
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
class SessionTag:
    """The data of a session in the tag of its current chat.

    ``tools`` None: each tool. ``instructions`` None: the client gave no instructions.
    """

    id: str
    client: str
    tools: JsonObject | None = None
    instructions: str | None = None


@dataclass(frozen=True)
class Tag:
    """The content of the tag of a Claude chat.

    ``model`` and ``effort`` None: the chat uses DEFAULT_MODEL and DEFAULT_EFFORT.
    ``session`` None: no session has the chat as its current chat.
    """

    model: str | None
    effort: str | None
    session: SessionTag | None = None


def encode_tag(tag: Tag) -> str:
    """Give the tag text. The text is ASCII, so the Unicode filter of the SDK does not change it."""
    session: JsonValue = None
    if tag.session is not None:
        session = {"id": tag.session.id, "client": tag.session.client, "tools": tag.session.tools,
                   "instructions": tag.session.instructions}
    body: JsonObject = {"model": tag.model, "effort": tag.effort, "session": session}
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True)


def _optional_text(value: JsonValue) -> tuple[bool, str | None]:
    """(valid, text): a string or null is valid; an empty string gives None."""
    if value is None:
        return True, None
    if isinstance(value, str):
        return True, value or None
    return False, None


def _decode_session(value: JsonValue) -> tuple[bool, SessionTag | None]:
    """(valid, session) of the field session of a tag."""
    if value is None:
        return True, None
    if not isinstance(value, dict) or set(value) != SESSION_KEYS:
        return False, None
    session_id, client = value["id"], value["client"]
    if not isinstance(session_id, str) or not session_id or not isinstance(client, str) or not client:
        return False, None
    raw_tools = value["tools"]
    tools = tool_policy(raw_tools) if raw_tools is not None else None
    if raw_tools is not None and tools is None:
        return False, None
    valid, instructions = _optional_text(value["instructions"])
    if not valid:
        return False, None
    return True, SessionTag(id=session_id, client=client, tools=tools, instructions=instructions)


def decode_tag(text: str | None) -> Tag | None:
    """Give the tag of a tag text. Give None for a text that is not in the format of the tag.

    The tag of an earlier version of the server is in another format: it gives None.
    """
    if not text:
        return None
    try:
        body: JsonValue = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict) or set(body) != TAG_KEYS:
        return None
    model_valid, model = _optional_text(body["model"])
    effort_valid, effort = _optional_text(body["effort"])
    session_valid, session = _decode_session(body["session"])
    if not (model_valid and effort_valid and session_valid):
        return None
    return Tag(model=model, effort=effort, session=session)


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

    async def delete_project(self, folder: str) -> None:
        """Remove all data of a working folder: each chat file and the memory of Claude Code.

        Do nothing if there is no data. Raise ChatStoreError on failure.
        """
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

    async def delete_project(self, folder: str) -> None:
        try:
            await asyncio.to_thread(shutil.rmtree, self.folder / project_key_for_directory(folder))
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ChatStoreError(f"the Claude data of the folder {folder} cannot be deleted: {exc}") from None


# ---------------------------------------------------------------------------
# The sessions and the chats of the agent API
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NewChat:
    """A request for a new chat in a workspace of the user."""

    workspace: str
    model: str
    effort: str
    force: bool = False


@dataclass(frozen=True)
class ExistingChat:
    """A request for an existing chat of the user."""

    id: str


type ChatRequest = NewChat | ExistingChat


@dataclass(frozen=True)
class ChatRecord:
    """One chat of the agent API."""

    id: str                         # the Claude session ID
    user_id: str
    workspace: str                  # the relative form below the user root, e.g. x
    workspace_path: Path
    model: str | None               # None: the chat uses DEFAULT_MODEL
    effort: str | None              # None: the chat uses DEFAULT_EFFORT
    title: str | None
    created_at: datetime
    last_modified: datetime
    session: str | None             # the session that has this chat as its current chat
    stored: bool                    # Claude Code has written the chat file


@dataclass(frozen=True)
class SessionRecord:
    """One session of the agent API with its current chat."""

    id: str                         # the session ID of the agent API
    client: str
    user_id: str
    tools: JsonObject | None        # the ToolPolicy; None: each tool
    instructions: str | None        # the instructions of the client for Claude; None: no instructions
    chat: ChatRecord


class SessionNotFoundError(KeyError):
    """No session has this ID. The API answers 404."""


class ChatNotKnownError(KeyError):
    """No chat of the user has this ID. The API answers 404."""


class ChatInUseError(Exception):
    """A session has the chat as its current chat. The API answers 409 chat_in_use."""


class UserDeletionError(Exception):
    """The deletion of a user runs, or it is not complete. The API answers 503."""


class ForeignChatError(Exception):
    """Claude Code reports a chat of another session or of another user."""


def chat_body(record: ChatRecord, *, agent: str = AGENT_NAME, default_model: str = "opus",
              default_effort: str = "medium") -> JsonObject:
    """Give the JSON body ``Chat`` of the schema of the Agent Broker.

    A chat with no model or effort in its tag gets DEFAULT_MODEL and DEFAULT_EFFORT.
    """
    return {
        "id": record.id,
        "agent": agent,
        "user_id": record.user_id,
        "workspace": record.workspace,
        "workspace_path": str(record.workspace_path),
        "model": record.model or default_model,
        "effort": record.effort or default_effort,
        "title": record.title,
        "created_at": iso(record.created_at),
        "last_modified": iso(record.last_modified),
        "session": record.session,
    }


def session_body(record: SessionRecord, *, state: SessionState = "idle", agent: str = AGENT_NAME,
                 default_model: str = "opus", default_effort: str = "medium") -> JsonObject:
    """Give the JSON body ``Session`` of the schema of the Agent Broker, with the current chat."""
    return {
        "id": record.id,
        "agent": agent,
        "client": record.client,
        "user_id": record.user_id,
        "state": state,
        "tools": record.tools if record.tools is not None else dict(ALL_TOOLS),
        "chat": chat_body(record.chat, agent=agent, default_model=default_model, default_effort=default_effort),
    }


class SessionCatalogue(Protocol):
    """The sessions and the chats of the agent API. The API and the processes of the sessions use it."""

    @property
    def root_error(self) -> str | None:
        """The reason why WORKSPACE_ROOT is not usable, or None."""
        ...

    async def create(self, *, client: str, user_id: str, chat: ChatRequest, tools: JsonObject | None = None,
                     instructions: str | None = None) -> SessionRecord:
        """Make a session in memory with its first chat.

        Raise InvalidUserError or InvalidWorkspaceError (400), WorkspaceNotFoundError (404),
        ChatNotKnownError (404) or ChatInUseError (409). Raise UserDeletionError (503) while the
        deletion of the user runs.
        """
        ...

    async def select(self, *, session_id: str, chat: ChatRequest,
                     before: Callable[[], Awaitable[None]]) -> tuple[SessionRecord, bool]:
        """Make a chat the current chat of the session. Give the session and True if the chat changed.

        ``before`` runs after the checks and before the change. The errors are the errors of ``create``,
        and SessionNotFoundError.
        """
        ...

    async def list(self) -> list[SessionRecord]:
        """Give all sessions."""
        ...

    async def get(self, session_id: str) -> SessionRecord | None:
        """Give one session, or None."""
        ...

    async def delete(self, session_id: str) -> bool:
        """Remove the session. Its current chat stays. Give False if the session does not exist."""
        ...

    async def chats(self, user_id: str) -> builtins.list[ChatRecord]:
        """Give the chats of a user. Raise InvalidUserError."""
        ...

    async def delete_chat(self, chat_id: str) -> bool:
        """Remove a chat. Give False if it does not exist. Raise ChatInUseError."""
        ...

    def workspaces(self, user_id: str) -> builtins.list[str]:
        """Give the names of the workspaces of a user. Raise InvalidUserError."""
        ...

    async def delete_user(self, *, user_id: str, delete_session: Callable[[str], Awaitable[bool]]) -> None:
        """Delete the sessions, the chats and the workspace folders of a user.

        ``delete_session`` deletes one session and ends its process. A user with no data is no error.
        A repeat completes a partial deletion. Raise InvalidUserError, UserDeletionError,
        ChatStoreError or an error of ``delete_session``.
        """
        ...

    async def bind(self, *, session_id: str, claude_session_id: str) -> SessionRecord | None:
        """Note the Claude session ID of the process of the session and write the tag.

        A Claude session ID that is not the ID of the current chat is a new chat, e.g. after /clear:
        it becomes the current chat. Give the session if the current chat changed, else None.
        Raise SessionNotFoundError, or ForeignChatError for a chat of another session or of another user.
        """
        ...

    async def new_chat(self, *, session_id: str, replaces: str) -> SessionRecord | None:
        """Give the session a new chat in the workspace of its chat ``replaces``.

        Give None and change nothing if ``replaces`` is no longer the current chat. Raise SessionNotFoundError.
        """
        ...

    async def set_setting(self, *, session_id: str, name: SettingName, value: str | None) -> None:
        """Keep the model or the effort of the current chat, or the instructions of the session, in the tag.

        Raise SessionNotFoundError. A failed tag write is logged; the next change or bind writes the tag again.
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

    def chat_body(self, record: ChatRecord) -> JsonObject:
        """Give the body ``Chat``."""
        ...

    def chat_list_body(self, records: builtins.list[ChatRecord]) -> JsonObject:
        """Give the body ``ChatList``."""
        ...


@dataclass
class _Session:
    """A session that this server made or changed. Memory wins over the store for this ID."""

    id: str
    client: str
    user_id: str
    tools: JsonObject | None
    instructions: str | None
    chat: str                       # the ID of the current chat; the chat is in Catalogue._chats


@dataclass
class _Chat:
    """A chat that this server made or changed. Memory wins over the store for this ID."""

    id: str
    user_id: str
    workspace: str
    workspace_path: Path
    model: str | None
    effort: str | None
    created_at: datetime
    stored: bool                    # Claude Code has written the chat file


@dataclass(frozen=True)
class _Stored:
    """A chat of the store in a workspace of a user."""

    info: ChatInfo
    user_id: str
    workspace: str
    path: Path
    tag: Tag | None


@dataclass(frozen=True)
class _Found:
    """A session of the store and its current chat."""

    session: SessionTag
    chat: _Stored
    tagged: bool                    # the tag is in the tail of the chat file


@dataclass
class _View:
    chats: dict[str, _Stored]       # each chat of the store in a workspace of a user
    sessions: dict[str, _Found]     # each session of the store that is not in memory, with its newest chat


class Catalogue:
    """The sessions and the chats of the agent API over a ChatStore. Implements SessionCatalogue.

    ``root`` is WORKSPACE_ROOT. If it is not usable, the catalogue logs an ERROR, lists no
    session and no chat, and a new chat raises WorkspaceNotFoundError with the reason.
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
        self._sessions: dict[str, _Session] = {}
        self._chats: dict[str, _Chat] = {}
        self._dirty: set[str] = set()               # chats whose tag in the store can differ from memory
        self._released: dict[str, str] = {}         # chat -> the session that had it as its current chat
        self._reserved: dict[str, str] = {}         # chat -> the session that selects it now
        self._hints: dict[str, str] = {}            # session ID -> chat ID, from the store
        # Chat ID -> (last change, size, tag of the whole file): the reads of the fallback search.
        self._file_tags: dict[str, tuple[datetime, int | None, str | None]] = {}
        self._lock = asyncio.Lock()
        self._deleting: set[str] = set()            # the users whose deletion runs: they get no new session
        self._user_lock = asyncio.Lock()            # one deletion of a user at a time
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

    def chat_body(self, record: ChatRecord) -> JsonObject:
        model, effort = self._defaults()
        return chat_body(record, agent=self._agent, default_model=model, default_effort=effort)

    def body(self, record: SessionRecord) -> JsonObject:
        model, effort = self._defaults()
        return session_body(record, state=self._state(record.id), agent=self._agent, default_model=model,
                            default_effort=effort)

    def list_body(self, records: builtins.list[SessionRecord]) -> JsonObject:
        sessions: list[JsonValue] = [self.body(record) for record in records]
        return {"sessions": sessions}

    def chat_list_body(self, records: builtins.list[ChatRecord]) -> JsonObject:
        chats: list[JsonValue] = [self.chat_body(record) for record in records]
        return {"chats": chats}

    # --- reads ------------------------------------------------------------------

    async def list(self) -> list[SessionRecord]:
        view = await self._view()
        records = [self._store_record(found) for found in view.sessions.values()]
        records += [self._memory_record(session, view.chats.get(session.chat)) for session in self._sessions.values()]
        return sorted(records, key=lambda record: record.chat.last_modified, reverse=True)

    async def get(self, session_id: str) -> SessionRecord | None:
        session = self._sessions.get(session_id)
        if session is not None:
            return self._memory_record(session, await self._stored_chat(session.chat))
        found = await self._find(session_id)
        return self._store_record(found) if found is not None else None

    async def chats(self, user_id: str) -> builtins.list[ChatRecord]:
        check_user(user_id)
        view = await self._view()
        current = {found.chat.info.session_id: session_id for session_id, found in view.sessions.items()}
        current.update({session.chat: session.id for session in self._sessions.values()})
        ids = {chat_id for chat_id, stored in view.chats.items() if stored.user_id == user_id}
        ids |= {chat.id for chat in self._chats.values() if chat.user_id == user_id}
        records = [self._chat_record(chat_id, view.chats.get(chat_id), current.get(chat_id)) for chat_id in ids]
        return sorted(records, key=lambda record: record.last_modified, reverse=True)

    def workspaces(self, user_id: str) -> builtins.list[str]:
        check_user(user_id)
        return workspace_names(root=self._root, user_id=user_id) if self._root is not None else []

    # --- changes ----------------------------------------------------------------

    async def create(self, *, client: str, user_id: str, chat: ChatRequest, tools: JsonObject | None = None,
                     instructions: str | None = None) -> SessionRecord:
        self._usable_root()
        check_user(user_id)
        async with self._lock:
            if user_id in self._deleting:
                raise UserDeletionError(f"the deletion of the user {user_id} runs")
            current = await self._take(user_id=user_id, chat=chat, session_id=None)
            session = _Session(id=self._new_id(), client=client, user_id=user_id, tools=tools,
                               instructions=instructions or None, chat=current.id)
            self._chats[current.id] = current
            self._released.pop(current.id, None)
            self._sessions[session.id] = session
            self._dirty.add(current.id)
            await self._flush()
            log.info("Session %s created with the chat %s in the workspace %s of the user %s", session.id,
                     current.id, current.workspace, user_id)
            return self._memory_record(session, await self._stored_chat(current.id))

    async def select(self, *, session_id: str, chat: ChatRequest,
                     before: Callable[[], Awaitable[None]]) -> tuple[SessionRecord, bool]:
        """Check and reserve the chat under the lock, run ``before`` outside the lock, then change.

        While ``before`` runs, the reserved chat is in use for each other session.
        """
        async with self._lock:
            session = await self._session(session_id)
            if isinstance(chat, ExistingChat) and chat.id == session.chat:
                return self._memory_record(session, await self._stored_chat(session.chat)), False
            if isinstance(chat, NewChat):
                self._usable_root()
            target = await self._take(user_id=session.user_id, chat=chat, session_id=session.id)
            self._reserved[target.id] = session.id
        try:
            await before()
            async with self._lock:
                session = self._sessions.get(session_id) or await self._session(session_id)
                old = session.chat
                self._chats[target.id] = target
                self._released.pop(target.id, None)
                self._released[old] = session.id
                session.chat = target.id
                self._dirty |= {old, target.id}
                await self._flush()
                log.info("Session %s: the chat %s replaces the chat %s", session.id, target.id, old)
                return self._memory_record(session, await self._stored_chat(target.id)), True
        finally:
            if self._reserved.get(target.id) == session_id:
                del self._reserved[target.id]

    async def bind(self, *, session_id: str, claude_session_id: str) -> SessionRecord | None:
        """Call it each time a Claude session ID is known, also with the same ID.

        It writes the tag if it is missing or different, e.g. before Claude Code wrote the chat file.
        The tag of the chat before is changed only after the tag of the new chat is written.
        """
        async with self._lock:
            session = await self._session(session_id)
            changed = claude_session_id != session.chat
            if changed:
                await self._check_foreign(session=session, claude_session_id=claude_session_id)
                old = self._chats[session.chat]
                new = self._chats.get(claude_session_id) or _Chat(
                    id=claude_session_id, user_id=old.user_id, workspace=old.workspace,
                    workspace_path=old.workspace_path, model=old.model, effort=old.effort, created_at=self._now(),
                    stored=True)
                self._chats[new.id] = new
                self._released.pop(new.id, None)
                self._released[old.id] = session.id
                session.chat = new.id
                self._dirty |= {old.id, new.id}
                log.info("Session %s: the new Claude chat %s replaces the chat %s", session_id, new.id, old.id)
            current = self._chats[session.chat]
            current.stored = True
            if current.id not in self._dirty and not await self._tag_present(current):
                self._dirty.add(current.id)
            await self._flush()
            if not changed:
                return None
            return self._memory_record(session, await self._stored_chat_or_none(current.id))

    async def new_chat(self, *, session_id: str, replaces: str) -> SessionRecord | None:
        async with self._lock:
            session = await self._session(session_id)
            if session.chat != replaces:
                log.info("Session %s: no new chat for %s: the current chat is %s", session_id, replaces, session.chat)
                return None
            old = self._chats[session.chat]
            new = _Chat(id=self._new_id(), user_id=old.user_id, workspace=old.workspace,
                        workspace_path=old.workspace_path, model=old.model, effort=old.effort, created_at=self._now(),
                        stored=False)
            self._chats[new.id] = new
            self._released[old.id] = session.id
            session.chat = new.id
            self._dirty |= {old.id, new.id}
            await self._flush()
            log.info("Session %s: the new chat %s replaces the chat %s", session_id, new.id, old.id)
            return self._memory_record(session, None)

    async def set_setting(self, *, session_id: str, name: SettingName, value: str | None) -> None:
        async with self._lock:
            session = await self._session(session_id)
            chat = self._chats[session.chat]
            if name == "model":
                chat.model = value or None
            elif name == "effort":
                chat.effort = value or None
            else:
                session.instructions = value or None
            self._dirty.add(chat.id)
            await self._flush()

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            if session_id not in self._sessions and await self._find(session_id) is None:
                return False
            session = await self._session(session_id)
            # Each chat of the store with the tag of this session in its tail, also an older duplicate.
            claims: list[_Stored] = []
            for info in await self._store.list_chats() if self._root is not None else []:
                stored = self._stored(info)
                tag = stored.tag if stored is not None else None
                if stored is not None and tag is not None and tag.session is not None \
                        and tag.session.id == session_id and info.session_id != session.chat:
                    claims.append(stored)
            held = [chat_id for chat_id, former in self._released.items() if former == session_id]
            del self._sessions[session_id]
            current = self._chats[session.chat]
            try:
                if current.stored:
                    await self._write_strict(chat_id=current.id, tag=self._desired(current))
                for chat_id in sorted(held):
                    chat = self._chats.get(chat_id)
                    if chat is not None and chat.stored:
                        await self._write_strict(chat_id=chat_id, tag=self._desired(chat))
                for stored in claims:
                    if stored.info.session_id in self._chats:
                        self._dirty.add(stored.info.session_id)
                    elif stored.tag is not None:
                        await self._write_strict(chat_id=stored.info.session_id, tag=replace(stored.tag, session=None))
            except ChatStoreError:
                self._sessions[session_id] = session    # the session still exists
                raise
            for chat_id in [current.id, *held]:
                self._dirty.discard(chat_id)
                self._released.pop(chat_id, None)
            self._hints.pop(session_id, None)
            await self._flush()
            log.info("Session %s deleted; its chat %s stays", session_id, current.id)
            return True

    async def delete_chat(self, chat_id: str) -> bool:
        async with self._lock:
            try:
                _, current = await self._lookup(chat_id)
            except ChatNotKnownError:
                return False
            if current is not None:
                raise ChatInUseError(f"the chat {chat_id} is in use by the session {current}")
            await self._remove_chat(chat_id)
            log.info("Chat %s deleted", chat_id)
            return True

    async def delete_user(self, *, user_id: str, delete_session: Callable[[str], Awaitable[bool]]) -> None:
        """Delete the user root last: while it exists, a repeat finds the folders of the user."""
        check_user(user_id)
        if self._root is None:
            raise UserDeletionError(self._root_error or "the workspace root is not usable")
        if not self._root.is_dir():     # e.g. a missing mount: the folders of the user can still exist
            raise UserDeletionError(f"the workspace root does not exist: {self._root}")
        async with self._user_lock:
            async with self._lock:          # a create that runs now ends first
                self._deleting.add(user_id)
            try:
                for record in await self.list():
                    if record.user_id == user_id:
                        await delete_session(record.id)
                async with self._lock:
                    await self._delete_chats(root=self._root, user_id=user_id)
                try:
                    await asyncio.to_thread(remove_user_root, root=self._root, user_id=user_id)
                except OSError as exc:
                    raise UserDeletionError(f"the user root of {user_id} cannot be deleted: {exc}") from None
            finally:
                self._deleting.discard(user_id)
            log.info("User %s deleted", user_id)

    async def _delete_chats(self, *, root: Path, user_id: str) -> None:
        """Delete each chat with a folder in the user root, and the Claude data of these folders."""
        folders = {str(root / user_id / name) for name in workspace_names(root=root, user_id=user_id)}
        chat_ids = {chat.id for chat in self._chats.values() if chat.user_id == user_id}
        others: set[str] = set()        # the keys of the Claude data that chats of other folders use
        for info in await self._store.list_chats():
            if info.cwd is None:
                continue
            if is_below(root=root, user_id=user_id, cwd=info.cwd):
                chat_ids.add(info.session_id)
                folders.add(info.cwd)
            else:
                others.add(project_key_for_directory(info.cwd))
        for chat_id in sorted(chat_ids):
            await self._remove_chat(chat_id)
        for folder in sorted(folders):
            # Two folders can have the same key. A link can lead to a folder of another user.
            if os.path.realpath(folder) == folder and project_key_for_directory(folder) not in others:
                await self._store.delete_project(folder)

    async def _remove_chat(self, chat_id: str) -> None:
        await self._store.delete_chat(chat_id)
        self._chats.pop(chat_id, None)
        self._dirty.discard(chat_id)
        self._released.pop(chat_id, None)
        self._file_tags.pop(chat_id, None)

    # --- helpers ----------------------------------------------------------------

    def _usable_root(self) -> Path:
        if self._root is None:
            raise WorkspaceNotFoundError(self._root_error or "the workspace root is not usable")
        return self._root

    def _stored(self, info: ChatInfo, *, links: bool = False) -> _Stored | None:
        """The chat of the store with its user and workspace, or None if it is not in a workspace of a user.

        A chat whose user root or workspace folder is a symbolic link gives None, unless ``links``.
        """
        if self._root is None:
            return None
        place = relative(root=self._root, cwd=info.cwd or "")
        if place is None:
            return None
        user_id, name = place
        path = self._root / user_id / name
        if not links and (path.parent.is_symlink() or path.is_symlink()):
            return None
        return _Stored(info=info, user_id=user_id, workspace=name, path=path, tag=decode_tag(info.tag))

    async def _stored_chat(self, chat_id: str) -> _Stored | None:
        info = await self._store.get_chat(chat_id)
        return self._stored(info) if info is not None else None

    async def _stored_chat_or_none(self, chat_id: str) -> _Stored | None:
        try:
            return await self._stored_chat(chat_id)
        except ChatStoreError as exc:
            log.warning("The Claude chat %s cannot be read: %s", chat_id, exc)
            return None

    def _owner(self, chat_id: str) -> _Session | None:
        """The session in memory that has the chat as its current chat."""
        return next((session for session in self._sessions.values() if session.chat == chat_id), None)

    def _holder(self, chat_id: str) -> str | None:
        """The session whose data is still in the tag of its chat before, or that selects the chat now.

        The tag of the chat before changes only after the tag of the new current chat is written.
        """
        former = self._sessions.get(self._released.get(chat_id, ""))
        if former is not None and (former.chat in self._dirty or not self._chats[former.chat].stored):
            return former.id
        return self._reserved.get(chat_id)

    async def _check_foreign(self, *, session: _Session, claude_session_id: str) -> None:
        """Raise ForeignChatError if the Claude chat belongs to another session or to another user."""
        owner = self._owner(claude_session_id)
        holder = self._holder(claude_session_id)
        memory = self._chats.get(claude_session_id)
        stored = await self._stored_chat_or_none(claude_session_id)
        reason: str | None = None
        if owner is not None and owner.id != session.id:
            reason = f"the current chat of the session {owner.id}"
        elif holder is not None and holder != session.id:
            reason = f"a chat of the session {holder}"
        elif any(chat is not None and chat.user_id != session.user_id for chat in (memory, stored)):
            reason = "a chat of another user"
        elif stored is not None and stored.tag is not None and stored.tag.session is not None \
                and stored.tag.session.id != session.id and memory is None:
            reason = f"a chat with the tag of the session {stored.tag.session.id}"
        if reason is not None:
            log.error("Session %s: Claude Code reports the chat %s, %s; the chat is not bound", session.id,
                      claude_session_id, reason)
            raise ForeignChatError(f"the chat {claude_session_id} is {reason}")

    async def _whole_tag(self, info: ChatInfo) -> Tag | None:
        """The last tag of the whole chat file. Read the file only after a change of the file."""
        known = self._file_tags.get(info.session_id)
        if known is not None and known[:2] == (info.last_modified, info.size):
            return decode_tag(known[2])
        text = await self._store.read_file_tag(info.session_id)
        self._file_tags[info.session_id] = (info.last_modified, info.size, text)
        return decode_tag(text)

    def _desired(self, chat: _Chat) -> Tag:
        owner = self._owner(chat.id)
        session = None if owner is None else SessionTag(id=owner.id, client=owner.client, tools=owner.tools,
                                                        instructions=owner.instructions)
        return Tag(model=chat.model, effort=chat.effort, session=session)

    def _chat_record(self, chat_id: str, stored: _Stored | None, session: str | None) -> ChatRecord:
        memory = self._chats.get(chat_id)
        info = stored.info if stored is not None else None
        if memory is not None:
            return ChatRecord(id=chat_id, user_id=memory.user_id, workspace=memory.workspace,
                              workspace_path=memory.workspace_path, model=memory.model, effort=memory.effort,
                              title=info.title if info is not None else None, created_at=memory.created_at,
                              last_modified=info.last_modified if info is not None else memory.created_at,
                              session=session, stored=memory.stored or info is not None)
        if stored is None:
            raise ChatNotKnownError(chat_id)
        tag = stored.tag
        return ChatRecord(id=chat_id, user_id=stored.user_id, workspace=stored.workspace, workspace_path=stored.path,
                          model=tag.model if tag is not None else None, effort=tag.effort if tag is not None else None,
                          title=stored.info.title, created_at=stored.info.created_at or stored.info.last_modified,
                          last_modified=stored.info.last_modified, session=session, stored=True)

    def _memory_record(self, session: _Session, stored: _Stored | None) -> SessionRecord:
        return SessionRecord(id=session.id, client=session.client, user_id=session.user_id, tools=session.tools,
                             instructions=session.instructions,
                             chat=self._chat_record(session.chat, stored, session.id))

    def _store_record(self, found: _Found) -> SessionRecord:
        tag = found.session
        return SessionRecord(id=tag.id, client=tag.client, user_id=found.chat.user_id, tools=tag.tools,
                             instructions=tag.instructions,
                             chat=self._chat_record(found.chat.info.session_id, found.chat, tag.id))

    def _claim(self, stored: _Stored) -> _Found | None:
        """The session that the tag of a stored chat names, if memory knows nothing of the chat or the session."""
        tag = stored.tag
        if tag is None or tag.session is None:
            return None
        if stored.info.session_id in self._chats or tag.session.id in self._sessions:
            return None
        return _Found(session=tag.session, chat=stored, tagged=True)

    async def _view(self) -> _View:
        view = _View(chats={}, sessions={})
        if self._root is None:
            return view
        for info in await self._store.list_chats():
            stored = self._stored(info)
            if stored is None:
                continue
            view.chats[info.session_id] = stored
            found = self._claim(stored)
            if found is None:
                continue
            known = view.sessions.get(found.session.id)
            if known is None or info.last_modified > known.chat.info.last_modified:
                view.sessions[found.session.id] = found
        for session_id, found in view.sessions.items():
            self._hints[session_id] = found.chat.info.session_id
        return view

    def _load_chat(self, stored: _Stored) -> _Chat:
        """Give the chat in memory. Make it from the store if necessary."""
        known = self._chats.get(stored.info.session_id)
        if known is not None:
            return known
        tag = stored.tag
        chat = _Chat(id=stored.info.session_id, user_id=stored.user_id, workspace=stored.workspace,
                     workspace_path=stored.path, model=tag.model if tag is not None else None,
                     effort=tag.effort if tag is not None else None,
                     created_at=stored.info.created_at or stored.info.last_modified, stored=True)
        self._chats[chat.id] = chat
        return chat

    async def _session(self, session_id: str) -> _Session:
        """Give the session in memory. Make it from the store if necessary. Raise SessionNotFoundError."""
        session = self._sessions.get(session_id)
        if session is not None:
            return session
        found = await self._find(session_id)
        if found is None:
            raise SessionNotFoundError(session_id)
        chat = self._load_chat(found.chat)
        session = _Session(id=found.session.id, client=found.session.client, user_id=found.chat.user_id,
                           tools=found.session.tools, instructions=found.session.instructions, chat=chat.id)
        self._sessions[session.id] = session
        self._hints.pop(session.id, None)
        if not found.tagged:
            self._dirty.add(chat.id)
        return session

    async def _lookup(self, chat_id: str) -> tuple[_Stored | None, str | None]:
        """Give the stored chat and the session that has it, holds it or selects it now.

        The stored chat is None for a chat that is only in memory. A chat in a linked folder is found
        here: ``_take`` refuses it. Raise ChatNotKnownError.
        """
        owner = self._owner(chat_id)
        current = owner.id if owner is not None else self._holder(chat_id)
        info = await self._store.get_chat(chat_id)
        stored = self._stored(info, links=True) if info is not None else None
        if chat_id in self._chats:
            return stored, current
        if stored is None:
            raise ChatNotKnownError(chat_id)
        if stored.tag is None:
            # The SDK reads a tag only from the end of the chat file.
            whole = await self._whole_tag(stored.info)
            if whole is not None:
                stored = replace(stored, tag=whole)
        tag = stored.tag
        if current is None and tag is not None and tag.session is not None and tag.session.id not in self._sessions:
            found = await self._find(tag.session.id)
            if found is not None and found.chat.info.session_id == chat_id:
                return stored, found.session.id
        return stored, current

    async def _take(self, *, user_id: str, chat: ChatRequest, session_id: str | None) -> _Chat:
        """Give the chat of a request for a session of the user. Do not keep a new chat in memory yet."""
        if isinstance(chat, NewChat):
            name, path = resolve(root=self._usable_root(), user_id=user_id, workspace=chat.workspace, force=chat.force)
            return _Chat(id=self._new_id(), user_id=user_id, workspace=name, workspace_path=path, model=chat.model,
                         effort=chat.effort, created_at=self._now(), stored=False)
        stored, current = await self._lookup(chat.id)
        memory = self._chats.get(chat.id)
        owner = memory.user_id if memory is not None else stored.user_id if stored is not None else None
        if owner != user_id:
            raise ChatNotKnownError(chat.id)    # one answer for a missing chat and a chat of another user
        if current is not None and current != session_id:
            raise ChatInUseError(f"the chat {chat.id} is in use by the session {current}")
        # The folder can have changed since the start of the chat: check it again, with no force.
        workspace = memory.workspace if memory is not None else stored.workspace if stored is not None else ""
        resolve(root=self._usable_root(), user_id=user_id, workspace=workspace, force=False)
        if memory is not None:
            return memory
        if stored is None:
            raise ChatNotKnownError(chat.id)
        return self._load_chat(stored)

    async def _tag_present(self, chat: _Chat) -> bool:
        """Check the tag in the store. The SDK reads a tag only from the end of the chat file."""
        try:
            info = await self._store.get_chat(chat.id)
        except ChatStoreError as exc:
            log.warning("The Claude chat %s cannot be read: %s", chat.id, exc)
            return True     # no evidence of a missing tag; check again at the next bind
        if info is None:
            return True     # the store does not show the chat; it keeps the earlier tag
        # A Claude Code process can write an older tag of the chat again.
        return decode_tag(info.tag) == self._desired(chat)

    async def _flush(self) -> None:
        """Write the tag of each changed chat that has a chat file.

        The tag of a current chat comes first. A chat that a session had before waits until the
        tag of the current chat of that session is written.
        """
        for chat_id in sorted(self._dirty, key=lambda key: (self._owner(key) is None, key)):
            chat = self._chats.get(chat_id)
            if chat is None:
                self._dirty.discard(chat_id)
                continue
            if not chat.stored:
                if self._owner(chat_id) is None:
                    self._dirty.discard(chat_id)    # a new chat with no session has no tag to write
                    self._released.pop(chat_id, None)   # and no tag that holds a session
                continue        # only in memory: the first bind writes the tag
            owner = self._owner(chat_id)
            former = self._sessions.get(self._released.get(chat_id, ""))
            if owner is None and former is not None and former.chat in self._dirty:
                continue
            try:
                await self._store.tag_chat(chat_id, encode_tag(self._desired(chat)))
            except ChatNotFoundError:
                log.debug("The Claude chat %s has no file yet; the tag waits", chat_id)
                if owner is None:
                    self._dirty.discard(chat_id)    # no file: no tag to change
                    self._released.pop(chat_id, None)
                continue
            except ChatStoreError as exc:
                log.warning("The tag of the Claude chat %s is not written: %s", chat_id, exc)
                continue
            self._dirty.discard(chat_id)
            self._released.pop(chat_id, None)
            log.debug("The tag of the Claude chat %s is written", chat_id)

    async def _write_strict(self, *, chat_id: str, tag: Tag) -> None:
        """Write a tag. A chat with no file needs no tag. Raise ChatStoreError on each other failure."""
        try:
            await self._store.tag_chat(chat_id, encode_tag(tag))
        except ChatNotFoundError:
            return

    async def _find(self, session_id: str) -> _Found | None:
        """Find a session of the store that is not in memory: first the hint, then all chats.

        A chat with a tag can have a newer chat with the same tag. Only the search in all chats
        finds the newest one. If no chat has the tag in the tail of its file, search the whole files.
        """
        if self._root is None or session_id in self._sessions:
            return None
        hint = self._hints.get(session_id)
        if hint is not None:
            stored = await self._stored_chat(hint)
            found = self._claim(stored) if stored is not None else None
            if found is not None and found.session.id == session_id:
                return found
        view = await self._view()
        found = view.sessions.get(session_id)
        if found is None:
            found = await self._search_files(session_id, view)
        if found is not None:
            self._hints[session_id] = found.chat.info.session_id
        return found

    async def _search_files(self, session_id: str, view: _View) -> _Found | None:
        """Find the session in the whole files of the chats with no tag in the tail. Write the tag again.

        The SDK reads a tag only from the last 64 KB of a chat file. Only the last tag line of a
        file counts: a tag after the tag of the session ends the binding. The search reads a file
        again only after a change of the file.
        """
        # The session IDs are UUIDs. The ID of a stored chat is no session ID.
        if not _is_uuid(session_id) or session_id in view.chats:
            return None
        reads: dict[str, tuple[datetime, int | None, str | None]] = {}
        best: _Found | None = None
        for chat_id, stored in view.chats.items():
            if chat_id in self._chats or stored.tag is not None:
                continue
            info = stored.info
            known = self._file_tags.get(chat_id)
            if known is not None and known[:2] == (info.last_modified, info.size):
                text = known[2]
            else:
                text = await self._store.read_file_tag(chat_id)
            reads[chat_id] = (info.last_modified, info.size, text)
            tag = decode_tag(text)
            if tag is None or tag.session is None or tag.session.id != session_id:
                continue
            if best is None or info.last_modified > best.chat.info.last_modified:
                best = _Found(session=tag.session, chat=replace(stored, tag=tag), tagged=False)
        # Keep the reads of the files that exist now.
        self._file_tags = {key: value for key, value in self._file_tags.items() if key in view.chats} | reads
        if best is None or best.chat.tag is None:
            return None
        chat_id = best.chat.info.session_id
        log.info("Session %s: the tag is found only in the whole file of the Claude chat %s", session_id, chat_id)
        try:
            await self._store.tag_chat(chat_id, encode_tag(best.chat.tag))
        except ChatStoreError as exc:
            log.warning("Session %s: the tag of the Claude chat %s is not written again: %s", session_id, chat_id,
                        exc)
            return best
        return replace(best, tagged=True)
