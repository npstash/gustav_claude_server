"""Tests of the workspaces and the session catalogue."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from claude_agent_sdk import project_key_for_directory

from gustav_claude_server import catalogue as catalogue_module
from gustav_claude_server import workspace as workspace_module
from gustav_claude_server.catalogue import (
    Catalogue,
    ChatInUseError,
    ChatNotFoundError,
    ChatNotKnownError,
    ChatRecord,
    ChatStore,
    ChatStoreError,
    ExistingChat,
    ForeignChatError,
    NewChat,
    SdkChatStore,
    SessionCatalogue,
    SessionNotFoundError,
    SessionRecord,
    SessionState,
    SessionTag,
    Tag,
    UserDeletionError,
    decode_tag,
    encode_tag,
    projects_folder,
)
from gustav_claude_server.workspace import (
    InvalidUserError,
    InvalidWorkspaceError,
    WorkspaceNotFoundError,
    WorkspaceRootError,
    check_root,
    check_user,
    relative,
    resolve,
    system_root,
)
from gustav_claude_server import messages

from fake_store import T0, FakeChatStore

def run[R](make: Callable[[], Coroutine[object, object, R]]) -> R:
    return asyncio.run(make())


@pytest.fixture(autouse=True)
def own_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The clone of the system is a folder of the test, so that tmp_path is not in it.

    tmp_path is in this clone, which can be a submodule. The folder .git in tmp_path ends the
    search of the repository of a root at tmp_path.
    """
    (tmp_path / ".git").mkdir()
    clone = tmp_path / "system-clone"
    clone.mkdir()
    monkeypatch.setattr(workspace_module, "OWN_CLONE", clone)
    return clone


@pytest.fixture(autouse=True)
def chat_folders(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each chat that a test adds to the fake store has its folder, as a chat of Claude Code has."""
    plain = FakeChatStore.add

    def add(self: FakeChatStore, cwd: Path | str, **values: str | datetime | None) -> str:
        Path(cwd).mkdir(parents=True, exist_ok=True)
        return plain(self, cwd, **values)       # type: ignore[arg-type]

    monkeypatch.setattr(FakeChatStore, "add", add)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "workspaces"
    folder.mkdir()
    return folder.resolve()


USER = "anna"           # the user of the sessions of the tests


def ws(root: Path, name: str = "x", user_id: str = USER) -> Path:
    """The folder of a workspace of a user."""
    return root / user_id / name


def tag_of(store: FakeChatStore, chat_id: str) -> Tag | None:
    return decode_tag(store.chats[chat_id].tag)


def tagged(model: str | None, effort: str | None, session_id: str | None = None, client: str = "c") -> Tag:
    """A tag; with a session ID, the tag of the current chat of that session."""
    return Tag(model, effort, SessionTag(session_id, client) if session_id is not None else None)


def make(store: ChatStore, root: Path | str, **states: SessionState) -> Catalogue:
    return Catalogue(store, root, state=lambda session_id: states.get(session_id, "idle"), now=lambda: T0)


def new_chat(workspace: str = "x", model: str = "opus", effort: str = "medium", force: bool = True) -> NewChat:
    return NewChat(workspace=workspace, model=model, effort=effort, force=force)


async def create(catalogue: Catalogue, workspace: str = "x", client: str = "c", user_id: str = USER) -> SessionRecord:
    """A new session with a new chat."""
    return await catalogue.create(client=client, user_id=user_id, chat=new_chat(workspace))


async def bound(catalogue: Catalogue, store: FakeChatStore, root: Path, workspace: str = "x",
                client: str = "c") -> tuple[str, str]:
    """A new session whose chat has a file and the tag. Give the session ID and the chat ID."""
    record = await create(catalogue, workspace, client)
    store.add(ws(root, workspace), chat_id=record.chat.id)
    await catalogue.bind(session_id=record.id, claude_session_id=record.chat.id)
    return record.id, record.chat.id


async def chat_sessions(catalogue: Catalogue, user_id: str = USER) -> dict[str, str | None]:
    """The chats of a user: chat ID -> the session that has it as its current chat."""
    return {chat.id: chat.session for chat in await catalogue.chats(user_id)}


async def nothing() -> None:
    """A ``before`` of a select that does nothing."""


# ---------------------------------------------------------------------------
# Workspace root
# ---------------------------------------------------------------------------

def test_root_must_exist(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceRootError, match="not a folder"):
        check_root(tmp_path / "missing")
    file = tmp_path / "file"
    file.write_text("x")
    with pytest.raises(WorkspaceRootError, match="not a folder"):
        check_root(file)


def test_root_must_not_be_in_the_clone(own_clone: Path) -> None:
    inside = own_clone / "work"
    inside.mkdir()
    for path in (own_clone, inside):
        with pytest.raises(WorkspaceRootError, match="clone of the system"):
            check_root(path)


def test_root_must_not_be_a_submodule(tmp_path: Path) -> None:
    sub = tmp_path / "parent" / "sub"
    (sub / "inner").mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n")
    for path in (sub, sub / "inner"):
        with pytest.raises(WorkspaceRootError, match="submodule"):
            check_root(path)


@pytest.mark.parametrize("gitdir", [
    "../.git/modules/sub", "/x/.git/modules/a/b", "/x/.git/worktrees/w/modules/sub", "/x/gitdirs/super/modules/sub",
    "C:\\x\\.git\\modules\\sub",
])
def test_submodule_forms(tmp_path: Path, gitdir: str) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / ".git").write_text(f"gitdir: {gitdir}\n")
    with pytest.raises(WorkspaceRootError, match="submodule"):
        check_root(sub)


def test_root_in_a_repository_or_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    assert check_root(repo) == repo.resolve()
    for number, gitdir in enumerate(("/x/.git/worktrees/w", "/home/modules/x/.git/worktrees/w", "/x/modules")):
        worktree = tmp_path / f"worktree{number}"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
        assert check_root(str(worktree)) == worktree.resolve()


def test_system_root_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The image has no .git. The file pyproject.toml marks the folder of the system."""
    system = tmp_path / "image" / "projects" / "gustav" / "gustav_claude_server"
    source = system / "src"
    source.mkdir(parents=True)
    (system / "pyproject.toml").write_text("")
    assert system_root(source) == system
    monkeypatch.setattr(workspace_module, "OWN_CLONE", system_root(source))
    with pytest.raises(WorkspaceRootError, match="clone of the system"):
        check_root(source)
    outside = tmp_path / "image" / "projects-other"
    outside.mkdir()
    assert check_root(outside) == outside.resolve()


def test_own_clone_is_the_clone_of_this_file() -> None:
    clone = system_root(Path(workspace_module.__file__).resolve().parent)
    assert clone is not None and (clone / "src" / "gustav_claude_server").is_dir()


# ---------------------------------------------------------------------------
# User roots and workspace paths
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["/", ".", "./", "/."])
def test_the_user_root_is_no_workspace(root: Path, text: str) -> None:
    with pytest.raises(InvalidWorkspaceError, match="user root is not a workspace"):
        resolve(root, USER, text, True)
    assert not (root / USER).exists()


@pytest.mark.parametrize("text", ["x", "/x", "./x"])
def test_one_level_forms(root: Path, text: str) -> None:
    ws(root).mkdir(parents=True)
    assert resolve(root, USER, text, False) == ("x", ws(root))


@pytest.mark.parametrize("text", ["a/b", "/a/b", "./a/b", "..", "../x", "/..", "./..", "a/..", "a\\b", "", "  ",
                                  "a\nb", "a\0b", ".hidden", "/.git", "x/", " x ", "x ", "//", "//x", " . ",
                                  "x\n", "x" * 256, "\ud800"])
def test_invalid_paths(root: Path, text: str) -> None:
    (ws(root, "a") / "b").mkdir(parents=True)
    before = sorted(root.rglob("*"))
    with pytest.raises(InvalidWorkspaceError):
        resolve(root, USER, text, True)
    assert sorted(root.rglob("*")) == before


@pytest.mark.parametrize("user_id", ["", "Anna", "a b", "x" * 33, "a/b", "..", ".", "a\n", "a.b"])
def test_invalid_users(root: Path, user_id: str) -> None:
    with pytest.raises(InvalidUserError):
        check_user(user_id)
    with pytest.raises(InvalidUserError):
        resolve(root, user_id, "x", True)
    assert list(root.iterdir()) == []


def test_valid_users() -> None:
    for user_id in ("a", "x" * 32, "a-b_0", "contract-other"):
        assert check_user(user_id) == user_id


def test_symlinks_are_refused(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    user_root = root / USER
    user_root.mkdir()
    (user_root / "link").symlink_to(outside, target_is_directory=True)
    (user_root / "inner").mkdir()
    (user_root / "alias").symlink_to(user_root / "inner", target_is_directory=True)
    (user_root / "dangling").symlink_to(tmp_path / "nothing")
    for name in ("link", "alias", "dangling"):
        with pytest.raises(InvalidWorkspaceError, match="symlink"):
            resolve(root, USER, name, True)
    (root / "bob").symlink_to(outside, target_is_directory=True)        # a user root that is a link
    (root / "eve").symlink_to(tmp_path / "nothing")
    for user_id in ("bob", "eve"):
        with pytest.raises(InvalidWorkspaceError, match="symlink"):
            resolve(root, user_id, "x", True)
    assert not (tmp_path / "nothing").exists() and list(outside.iterdir()) == []


def test_a_file_is_no_workspace(root: Path) -> None:
    (root / USER).mkdir()
    (root / USER / "file").write_text("x")
    with pytest.raises(InvalidWorkspaceError, match="not a folder"):
        resolve(root, USER, "file", False)
    (root / "bob").write_text("x")
    with pytest.raises(InvalidWorkspaceError, match="not a folder"):
        resolve(root, "bob", "x", True)


def test_missing_folder_and_force(root: Path) -> None:
    with pytest.raises(WorkspaceNotFoundError, match="user root"):
        resolve(root, USER, "new", False)
    assert not (root / USER).exists()
    (root / USER).mkdir()
    with pytest.raises(WorkspaceNotFoundError, match="workspace folder"):
        resolve(root, USER, "new", False)
    assert not ws(root, "new").exists()
    assert resolve(root, "bob", "/new", True) == ("new", ws(root, "new", "bob"))      # force makes both levels
    assert ws(root, "new", "bob").is_dir()


def test_relative_forms(root: Path, tmp_path: Path) -> None:
    assert relative(root, str(ws(root))) == (USER, "x")
    assert relative(root, str(ws(root)) + "/") == (USER, "x")
    assert relative(root, str(ws(root) / "y" / "..")) == (USER, "x")
    for cwd in (str(root), str(root) + "/", str(root / USER), str(ws(root) / "y"), str(root / "x"),
                str(ws(root, "x", "Anna")), str(ws(root, ".x")), str(ws(root) / ".."), str(tmp_path), "", "x"):
        assert relative(root, cwd) is None, cwd


# ---------------------------------------------------------------------------
# Tag format
# ---------------------------------------------------------------------------

def test_tag_round_trip() -> None:
    plain = Tag("opus", "medium")
    assert json.loads(encode_tag(plain)) == {"model": "opus", "effort": "medium", "session": None}
    assert decode_tag(encode_tag(plain)) == plain
    assert decode_tag(encode_tag(Tag(None, None))) == Tag(None, None)
    session = SessionTag("s-1", "voice_code", {"allow": ["WebFetch"], "deny": []}, "Mów krótko.\nThe reply will be spoken.")
    full = Tag("sonnet", "high", session)
    text = encode_tag(full)
    assert text.isascii()
    assert json.loads(text)["session"] == {"id": "s-1", "client": "voice_code",
                                           "tools": {"allow": ["WebFetch"], "deny": []},
                                           "instructions": "Mów krótko.\nThe reply will be spoken."}
    assert decode_tag(text) == full
    each = Tag("opus", None, SessionTag("s-2", "c"))
    assert json.loads(encode_tag(each))["session"] == {"id": "s-2", "client": "c", "tools": None, "instructions": None}
    assert decode_tag(encode_tag(each)) == each
    assert decode_tag('{"model":"","effort":"","session":null}') == Tag(None, None)


@pytest.mark.parametrize("text", [
    '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z"}',
    '{"client":null,"session":"s","created_at":"2026-11-16T10:00:00Z","model":"opus","effort":"high","tools":null}',
])
def test_tag_of_an_earlier_version_is_no_tag(text: str) -> None:
    assert decode_tag(text) is None


@pytest.mark.parametrize("text", [
    None, "", "experiment", "[1]", "{",
    '{"model":"opus","effort":"high"}',
    '{"model":"opus","effort":"high","session":null,"x":1}',
    '{"model":1,"effort":"high","session":null}',
    '{"model":"opus","effort":["high"],"session":null}',
    '{"model":"opus","effort":"high","session":"s"}',
    '{"model":"opus","effort":"high","session":{"id":"s","client":"c","tools":null}}',
    '{"model":"opus","effort":"high","session":{"id":"","client":"c","tools":null,"instructions":null}}',
    '{"model":"opus","effort":"high","session":{"id":"s","client":null,"tools":null,"instructions":null}}',
    '{"model":"opus","effort":"high","session":{"id":"s","client":"c","tools":{"allow":"x","deny":[]},"instructions":null}}',
    '{"model":"opus","effort":"high","session":{"id":"s","client":"c","tools":null,"instructions":5}}',
])
def test_invalid_tags(text: str | None) -> None:
    assert decode_tag(text) is None


# ---------------------------------------------------------------------------
# Catalogue over the fake store
# ---------------------------------------------------------------------------

def test_new_session_and_new_chat_live_in_memory(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue: SessionCatalogue = make(store, root)
        record = await catalogue.create(client="voice_code", user_id=USER, chat=new_chat("/project"))
        chat = record.chat
        assert uuid.UUID(record.id) and uuid.UUID(chat.id) and chat.id != record.id
        assert (record.client, record.user_id, record.tools, record.instructions) == ("voice_code", USER, None, None)
        assert (chat.workspace, chat.workspace_path, chat.user_id) == ("project", ws(root, "project"), USER)
        assert (chat.model, chat.effort, chat.title, chat.session, chat.stored) == ("opus", "medium", None, record.id,
                                                                                    False)
        assert chat.created_at == chat.last_modified == T0
        assert [r.id for r in await catalogue.list()] == [record.id]
        assert await catalogue.get(record.id) == record
        assert await catalogue.chats(USER) == [chat] and await catalogue.chats("bob") == []
        body = messages.validate("Session", catalogue.body(record))
        assert body["agent"] == "claude" and body["state"] == "idle" and body["user_id"] == USER
        assert body["tools"] == {"allow": None, "deny": []}
        assert messages.validate("Chat", catalogue.chat_body(chat))["workspace_path"] == str(ws(root, "project"))
        messages.validate("SessionList", catalogue.list_body(await catalogue.list()))
        messages.validate("ChatList", catalogue.chat_list_body(await catalogue.chats(USER)))
        # A restart before the first command loses the session and the chat.
        later = make(store, root)
        assert await later.get(record.id) is None and await later.chats(USER) == []

    run(scenario)
    assert store.tags_written == []


def test_create_errors(root: Path) -> None:
    store = FakeChatStore()
    foreign = store.add(ws(root, "x", "bob"))

    async def scenario() -> None:
        catalogue = make(store, root)
        with pytest.raises(WorkspaceNotFoundError):
            await catalogue.create(client="c", user_id=USER, chat=new_chat("missing", force=False))
        with pytest.raises(InvalidWorkspaceError):
            await catalogue.create(client="c", user_id=USER, chat=new_chat("a/b"))
        with pytest.raises(InvalidUserError):
            await catalogue.create(client="c", user_id="Anna", chat=new_chat())
        for chat_id in (foreign, str(uuid.uuid4()), "not-a-uuid"):
            with pytest.raises(ChatNotKnownError):
                await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=chat_id))
        assert await catalogue.list() == []

    run(scenario)


def test_unusable_root(tmp_path: Path, own_clone: Path) -> None:
    store = FakeChatStore()
    store.add(ws(own_clone))

    async def scenario() -> None:
        for root in (tmp_path / "missing", own_clone):
            catalogue = make(store, root)
            assert catalogue.root_error is not None
            with pytest.raises(WorkspaceNotFoundError, match=re.escape(catalogue.root_error)):
                await create(catalogue)
            assert await catalogue.list() == [] and await catalogue.chats(USER) == []

    run(scenario)


def test_bind_writes_the_tag_when_the_chat_file_exists(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await create(catalogue, client="voice_code")
        chat = record.chat.id
        assert await catalogue.bind(session_id=record.id, claude_session_id=chat) is None    # no file yet
        assert store.tags_written == []
        current = await catalogue.get(record.id)
        assert current is not None and current.chat.stored and current.chat.title is None
        store.add(ws(root), chat_id=chat, title="Fix the build", modified=T0 + timedelta(minutes=5))
        assert [r.id for r in await catalogue.list()] == [record.id]
        await catalogue.bind(session_id=record.id, claude_session_id=chat)
        assert tag_of(store, chat) == tagged("opus", "medium", record.id, "voice_code")
        await catalogue.bind(session_id=record.id, claude_session_id=chat)          # idempotent
        assert len(store.tags_written) == 1
        current = await catalogue.get(record.id)
        assert current is not None and current.chat.title == "Fix the build"
        assert current.chat.last_modified > T0 + timedelta(minutes=5)       # the tag write changed the file

        # After a restart, the tag gives the same session and chat.
        later = make(store, root)
        found = await later.list()
        assert [(r.id, r.client, r.user_id, r.chat.id, r.chat.workspace, r.chat.model) for r in found] == [
            (record.id, "voice_code", USER, chat, "x", "opus")]
        assert await later.get(record.id) == found[0]
        assert await chat_sessions(later) == {chat: record.id}

    run(scenario)


def test_bind_writes_the_tag_again_when_it_is_lost(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, chat = await bound(catalogue, store, root)
        store.chats[chat] = replace(store.chats[chat], tag=None)       # out of the tail of the file
        await catalogue.bind(session_id=sid, claude_session_id=chat)
        assert len(store.tags_written) == 2
        assert tag_of(store, chat) == tagged("opus", "medium", sid)

    run(scenario)


def test_failed_tag_write_is_retried(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await create(catalogue)
        store.add(ws(root), chat_id=record.chat.id)
        store.tag_error = ChatStoreError("disk full")
        await catalogue.bind(session_id=record.id, claude_session_id=record.chat.id)
        assert tag_of(store, record.chat.id) is None
        assert [r.id for r in await catalogue.list()] == [record.id]
        store.tag_error = None
        await catalogue.bind(session_id=record.id, claude_session_id=record.chat.id)
        assert tag_of(store, record.chat.id) == tagged("opus", "medium", record.id)

    run(scenario)


def test_new_chat_after_clear_moves_the_tag(root: Path) -> None:
    """The old chat stays. The tag of the session moves to the new chat; the old chat keeps its model and effort."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        await catalogue.set_setting(session_id=sid, name="effort", value="high")
        second = str(uuid.uuid4())
        changed = await catalogue.bind(session_id=sid, claude_session_id=second)    # /clear; no file yet
        assert changed is not None and changed.id == sid and changed.chat.id == second
        assert (changed.chat.workspace, changed.chat.model, changed.chat.effort) == ("x", "opus", "high")
        assert tag_of(store, first) == tagged("opus", "high", sid)          # the old tag stays until the new tag
        assert await chat_sessions(catalogue) == {first: None, second: sid}
        store.add(ws(root), chat_id=second, modified=T0 + timedelta(minutes=1))
        assert await catalogue.bind(session_id=sid, claude_session_id=second) is None
        assert tag_of(store, second) == tagged("opus", "high", sid)
        assert tag_of(store, first) == tagged("opus", "high")
        count = len(store.tags_written)
        await catalogue.bind(session_id=sid, claude_session_id=second)
        assert len(store.tags_written) == count                             # one time only
        for catalogue_ in (catalogue, make(store, root)):
            assert [(r.id, r.chat.id) for r in await catalogue_.list()] == [(sid, second)]
            assert await chat_sessions(catalogue_) == {first: None, second: sid}
        assert store.deleted == []

    run(scenario)


def test_failed_tag_change_of_the_old_chat_is_retried(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        second = store.add(ws(root))
        store.tag_errors[first] = ChatStoreError("busy")
        await catalogue.bind(session_id=sid, claude_session_id=second)
        assert tag_of(store, second) == tagged("opus", "medium", sid) and tag_of(store, first) == tagged("opus", "medium", sid)
        assert [(r.id, r.chat.id) for r in await catalogue.list()] == [(sid, second)]
        assert await chat_sessions(catalogue) == {first: None, second: sid}
        del store.tag_errors[first]
        await catalogue.bind(session_id=sid, claude_session_id=second)
        assert tag_of(store, first) == tagged("opus", "medium")

    run(scenario)


def test_new_chat_after_a_failed_resume(root: Path) -> None:
    """The old chat has no file. The session gets a new chat in memory in the same workspace."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await create(catalogue)
        old = record.chat.id
        await catalogue.bind(session_id=record.id, claude_session_id=old)      # no file
        await catalogue.set_setting(session_id=record.id, name="model", value="sonnet")
        changed = await catalogue.new_chat(session_id=record.id, replaces=old)
        assert changed is not None
        new = changed.chat
        assert new.id != old and not new.stored and (new.workspace, new.model, new.effort) == ("x", "sonnet", "medium")
        assert new.session == record.id
        assert await chat_sessions(catalogue) == {old: None, new.id: record.id}
        store.add(ws(root), chat_id=new.id)
        await catalogue.bind(session_id=record.id, claude_session_id=new.id)
        assert store.tags_written == [(new.id, encode_tag(tagged("sonnet", "medium", record.id)))]
        store.add(ws(root), chat_id=old)                    # a file after the change: no second try
        await catalogue.bind(session_id=record.id, claude_session_id=new.id)
        assert len(store.tags_written) == 1
        with pytest.raises(SessionNotFoundError):
            await catalogue.new_chat(session_id=str(uuid.uuid4()), replaces=old)

    run(scenario)


def test_select_of_an_existing_or_a_new_chat(root: Path) -> None:
    store = FakeChatStore()
    other_tool = store.add(ws(root, "y"), modified=T0 + timedelta(hours=1))     # a chat with no tag

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        calls: list[str] = []

        async def before() -> None:
            current = await catalogue.get(sid)
            calls.append(current.chat.id if current is not None else "")

        record, changed = await catalogue.select(session_id=sid, chat=ExistingChat(id=other_tool), before=before)
        assert changed and record.chat.id == other_tool and record.chat.workspace == "y" and record.chat.session == sid
        assert calls == [first]                             # before runs before the change
        assert (record.chat.model, record.chat.effort) == (None, None)     # no tag: the defaults
        assert tag_of(store, other_tool) == tagged(None, None, sid)
        assert tag_of(store, first) == tagged("opus", "medium")
        # The current chat again: no change, and before does not run.
        record, changed = await catalogue.select(session_id=sid, chat=ExistingChat(id=other_tool), before=before)
        assert not changed and calls == [first]
        # A new chat in memory: the tag of the chat before waits for the tag of the new chat.
        record, changed = await catalogue.select(session_id=sid, chat=new_chat("z", "haiku", "low"), before=nothing)
        assert changed and record.chat.workspace == "z" and not record.chat.stored and ws(root, "z").is_dir()
        assert tag_of(store, other_tool) == tagged(None, None, sid)
        assert await chat_sessions(catalogue) == {first: None, other_tool: None, record.chat.id: sid}
        store.add(ws(root, "z"), chat_id=record.chat.id)
        await catalogue.bind(session_id=sid, claude_session_id=record.chat.id)
        assert tag_of(store, other_tool) == tagged(None, None)
        assert tag_of(store, record.chat.id) == tagged("haiku", "low", sid)

        # Errors: a chat of another session, a chat of another user, an unknown chat, an unknown session.
        other, taken = await bound(catalogue, store, root, "w")
        foreign = store.add(ws(root, "x", "bob"))
        with pytest.raises(ChatInUseError):
            await catalogue.select(session_id=sid, chat=ExistingChat(id=taken), before=before)
        for chat_id in (foreign, str(uuid.uuid4())):
            with pytest.raises(ChatNotKnownError):
                await catalogue.select(session_id=sid, chat=ExistingChat(id=chat_id), before=before)
        with pytest.raises(WorkspaceNotFoundError):
            await catalogue.select(session_id=sid, chat=new_chat("missing", force=False), before=before)
        with pytest.raises(SessionNotFoundError):
            await catalogue.select(session_id=str(uuid.uuid4()), chat=ExistingChat(id=first), before=before)
        assert calls == [first] and await chat_sessions(catalogue) == {
            first: None, other_tool: None, record.chat.id: sid, taken: other}

    run(scenario)


def test_restart_after_the_select_of_a_new_chat_gives_the_chat_before(root: Path) -> None:
    """A new chat is only in memory until its first command. A restart loses it; the session keeps its chat before."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        record, _ = await catalogue.select(session_id=sid, chat=new_chat("y"), before=nothing)
        later = make(store, root)
        found = await later.get(sid)
        assert found is not None and found.chat.id == first
        assert await chat_sessions(later) == {first: sid}

    run(scenario)


def test_settings_go_into_the_tag_of_the_current_chat(root: Path) -> None:
    """The model and the effort belong to the chat. The instructions belong to the session."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await create(catalogue)
        other = await create(catalogue)
        await catalogue.set_setting(session_id=record.id, name="model", value="sonnet")   # only in memory: no tag yet
        assert store.tags_written == []
        current = await catalogue.get(record.id)
        assert current is not None and (current.chat.model, current.chat.effort) == ("sonnet", "medium")
        store.add(ws(root), chat_id=record.chat.id)
        await catalogue.bind(session_id=record.id, claude_session_id=record.chat.id)
        assert tag_of(store, record.chat.id) == tagged("sonnet", "medium", record.id)
        await catalogue.set_setting(session_id=record.id, name="effort", value="high")
        await catalogue.set_setting(session_id=record.id, name="instructions", value="Answer short.")
        assert tag_of(store, record.chat.id) == Tag("sonnet", "high", SessionTag(record.id, "c", None, "Answer short."))
        unchanged = await catalogue.get(other.id)
        assert unchanged is not None and (unchanged.chat.model, unchanged.chat.effort) == ("opus", "medium")
        later = await make(store, root).get(record.id)
        assert later is not None and (later.chat.model, later.chat.effort, later.instructions) == (
            "sonnet", "high", "Answer short.")
        await catalogue.set_setting(session_id=record.id, name="model", value=None)
        await catalogue.set_setting(session_id=record.id, name="instructions", value="")
        assert tag_of(store, record.chat.id) == tagged(None, "high", record.id)
        with pytest.raises(SessionNotFoundError):
            await catalogue.set_setting(session_id=str(uuid.uuid4()), name="model", value="x")
        # The chat keeps its values when it is no longer the current chat.
        await catalogue.select(session_id=record.id, chat=new_chat("y"), before=nothing)
        assert {chat.id: (chat.model, chat.effort) for chat in await catalogue.chats(USER)}[record.chat.id] == (
            None, "high")

        # A session from the store: the setting makes its entry in memory.
        stored = store.add(ws(root, "z"), tag=encode_tag(tagged("opus", None, "api-2", "d")))
        fresh = make(store, root)
        await fresh.set_setting(session_id="api-2", name="effort", value="low")
        assert tag_of(store, stored) == tagged("opus", "low", "api-2", "d")

    run(scenario)


def test_bind_repairs_an_older_tag_of_the_chat(root: Path) -> None:
    """A Claude Code process can write an older tag of the chat again. The next bind repairs it."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, chat = await bound(catalogue, store, root)
        await catalogue.set_setting(session_id=sid, name="model", value="sonnet")
        store.chats[chat] = replace(store.chats[chat], tag=encode_tag(tagged("opus", "medium", sid)))
        await catalogue.bind(session_id=sid, claude_session_id=chat)
        assert tag_of(store, chat) == tagged("sonnet", "medium", sid)
        count = len(store.tags_written)
        await catalogue.bind(session_id=sid, claude_session_id=chat)
        assert len(store.tags_written) == count

    run(scenario)


def test_chats_of_a_user(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    plain = store.add(ws(root, "x"), title="plain", created=None, modified=T0 - timedelta(hours=1))
    free = store.add(ws(root, "y"), tag=encode_tag(tagged("sonnet", "high")), modified=T0 - timedelta(hours=2))
    current = store.add(ws(root, "y"), tag=encode_tag(tagged("opus", "low", "api-1")), modified=T0)
    foreign = store.add(ws(root, "x", "bob"))
    for cwd in (root, root / USER, root / "x", ws(root) / "deep", ws(root, ".x"), root / "Anna" / "x",
                tmp_path / "elsewhere"):
        store.add(cwd)
    store.add(root / "x", tag='{"client":"c","session":"old","created_at":"2026-11-16T10:00:00Z"}')

    async def scenario() -> None:
        catalogue = make(store, root)
        chats = await catalogue.chats(USER)
        assert [chat.id for chat in chats] == [current, plain, free]       # the newest first
        found = {chat.id: chat for chat in chats}
        assert (found[plain].model, found[plain].effort, found[plain].session) == (None, None, None)
        assert found[plain].created_at == T0 - timedelta(hours=1)          # no time in the chat: the last change
        assert (found[free].model, found[free].effort, found[free].session) == ("sonnet", "high", None)
        assert (found[current].session, found[current].workspace) == ("api-1", "y")
        for chat in chats:
            body = messages.validate("Chat", catalogue.chat_body(chat))
            assert body["user_id"] == USER and body["agent"] == "claude"
        assert found[plain].title == "plain"
        assert catalogue.chat_body(found[plain])["model"] == "opus"        # the default
        assert [chat.id for chat in await catalogue.chats("bob")] == [foreign]
        assert await catalogue.chats("nobody") == []
        with pytest.raises(InvalidUserError):
            await catalogue.chats("Anna")
        assert [r.id for r in await catalogue.list()] == ["api-1"]       # a chat with no session is no session

    run(scenario)


def test_delete_session_keeps_the_chat(root: Path) -> None:
    store = FakeChatStore()
    tag = encode_tag(tagged("opus", "medium", "api-1"))
    older = store.add(ws(root), tag=tag)
    current = store.add(ws(root), tag=tag, modified=T0 + timedelta(hours=1))

    async def scenario() -> None:
        catalogue = make(store, root)
        assert await catalogue.delete("api-1")                     # a session of the store
        assert tag_of(store, older) == tag_of(store, current) == tagged("opus", "medium")
        assert await catalogue.get("api-1") is None and await make(store, root).get("api-1") is None
        assert not await catalogue.delete("api-1") and not await catalogue.delete("unknown")
        record = await create(catalogue)
        assert await catalogue.delete(record.id)                   # only in memory
        assert await catalogue.get(record.id) is None
        assert (await chat_sessions(catalogue))[record.chat.id] is None
        sid, chat = await bound(catalogue, store, root)
        assert await catalogue.delete(sid)
        assert tag_of(store, chat) == tagged("opus", "medium") and store.deleted == []
        assert await chat_sessions(make(store, root)) == {older: None, current: None, chat: None}

    run(scenario)


def test_delete_failure_keeps_the_session(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, chat = await bound(catalogue, store, root)
        store.tag_error = ChatStoreError("busy")
        with pytest.raises(ChatStoreError):
            await catalogue.delete(sid)
        assert await catalogue.get(sid) is not None
        assert await chat_sessions(catalogue) == {chat: sid}

    run(scenario)


def test_delete_chat(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    stored_session = store.add(ws(root, "y"), tag=encode_tag(tagged("opus", "medium", "api-1")))
    free = store.add(ws(root, "y"))
    outside = store.add(tmp_path / "elsewhere")
    old = store.add(root / "x")

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, chat = await bound(catalogue, store, root)
        memory = (await create(catalogue)).chat.id
        for in_use in (chat, memory, stored_session):
            with pytest.raises(ChatInUseError):
                await catalogue.delete_chat(in_use)
        for unknown in (outside, old, str(uuid.uuid4()), "not-a-uuid"):
            assert not await catalogue.delete_chat(unknown)
        assert await catalogue.delete_chat(free)
        assert free not in store.chats and not await catalogue.delete_chat(free)
        assert await catalogue.delete(sid)
        assert await catalogue.delete_chat(chat)
        assert chat not in store.chats and chat not in await chat_sessions(catalogue)
        assert outside in store.chats and old in store.chats

    run(scenario)


def test_workspaces_of_a_user(root: Path, tmp_path: Path) -> None:
    catalogue = make(FakeChatStore(), root)
    assert catalogue.workspaces("nobody") == []
    for name in ("b", "a", ".hidden"):
        ws(root, name).mkdir(parents=True, exist_ok=True)
    (root / USER / "file").write_text("x", encoding="utf-8")
    (root / USER / "link").symlink_to(tmp_path)
    (root / "linked").symlink_to(root / USER)
    assert catalogue.workspaces(USER) == ["a", "b"]
    assert catalogue.workspaces("linked") == []
    with pytest.raises(InvalidUserError):
        catalogue.workspaces("Anna")
    assert make(FakeChatStore(), root / "missing").workspaces(USER) == []


def test_delete_user_removes_all_data_of_the_user_only(root: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        store = FakeChatStore()
        catalogue = make(store, root)
        gone, _ = await bound(catalogue, store, root)
        memory_only = await create(catalogue, "y")
        nested = store.add(ws(root) / "sub" / "deep")
        in_root = store.add(root / USER)
        kept = await create(catalogue, "x", user_id="bob")
        other = store.add(ws(root, user_id="bob"))
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x", encoding="utf-8")
        (ws(root) / "link").symlink_to(outside)
        locked = ws(root) / "locked"
        locked.mkdir()
        (locked / "file").write_text("x", encoding="utf-8")
        locked.chmod(0o500)
        await catalogue.delete_user(user_id=USER, delete_session=catalogue.delete)
        assert not (root / USER).exists() and (outside / "keep").exists() and ws(root, user_id="bob").is_dir()
        assert set(store.chats) == {other} and {nested, in_root} <= set(store.deleted)
        assert str(ws(root)) in store.projects_deleted and str(ws(root, user_id="bob")) not in store.projects_deleted
        assert [record.id for record in await catalogue.list()] == [kept.id]
        assert await catalogue.chats(USER) == [] and catalogue.workspaces(USER) == []
        for session_id in (gone, memory_only.id):
            assert await catalogue.get(session_id) is None
        await catalogue.delete_user(user_id=USER, delete_session=catalogue.delete)      # a repeat is no error
        assert (await create(catalogue)).user_id == USER                                # the lock of the user is gone
        with pytest.raises(InvalidUserError):
            await catalogue.delete_user(user_id="..", delete_session=catalogue.delete)
    run(scenario)


def test_delete_user_removes_a_linked_user_root_and_keeps_its_target(root: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        target = tmp_path / "target"
        (target / "x").mkdir(parents=True)
        (root / "eve").symlink_to(target)
        catalogue = make(FakeChatStore(), root)
        await catalogue.delete_user(user_id="eve", delete_session=catalogue.delete)
        assert not (root / "eve").is_symlink() and (target / "x").is_dir()
    run(scenario)


def test_delete_user_keeps_the_claude_data_that_another_user_shares(root: Path) -> None:
    """The folders a/b-c and a-b/c have the same key in the session store of Claude Code."""
    async def scenario() -> None:
        store = FakeChatStore()
        catalogue = make(store, root)
        ws(root, "b-c", user_id="a").mkdir(parents=True)
        store.add(ws(root, "b-c", user_id="a"))
        other = store.add(ws(root, "c", user_id="a-b"))
        await catalogue.delete_user(user_id="a", delete_session=catalogue.delete)
        assert store.projects_deleted == [] and set(store.chats) == {other}
    run(scenario)


def test_failed_deletion_of_a_user_is_completed_by_a_repeat(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        store = FakeChatStore()
        catalogue = make(store, root)
        await bound(catalogue, store, root)
        store.delete_error = ChatStoreError("disk")
        with pytest.raises(ChatStoreError):
            await catalogue.delete_user(user_id=USER, delete_session=catalogue.delete)
        assert ws(root).is_dir() and store.chats
        store.delete_error = None

        def refuse(root: Path, user_id: str) -> None:
            raise OSError("busy")

        with monkeypatch.context() as patch:
            patch.setattr(catalogue_module, "remove_user_root", refuse)
            with pytest.raises(UserDeletionError, match="busy"):
                await catalogue.delete_user(user_id=USER, delete_session=catalogue.delete)
        await catalogue.delete_user(user_id=USER, delete_session=catalogue.delete)
        assert not (root / USER).exists() and store.chats == {}
        with pytest.raises(UserDeletionError):
            await make(store, root / "missing").delete_user(user_id=USER, delete_session=catalogue.delete)
        root.rename(root.parent / "moved")
        with pytest.raises(UserDeletionError):
            await catalogue.delete_user(user_id=USER, delete_session=catalogue.delete)
    run(scenario)


def test_no_new_session_while_the_deletion_of_the_user_runs(root: Path) -> None:
    async def scenario() -> None:
        store = FakeChatStore()
        catalogue = make(store, root)
        await bound(catalogue, store, root)
        store.delete_gate = asyncio.Event()
        first = asyncio.create_task(catalogue.delete_user(user_id=USER, delete_session=catalogue.delete))
        second = asyncio.create_task(catalogue.delete_user(user_id=USER, delete_session=catalogue.delete))
        await asyncio.sleep(0.01)
        refused = asyncio.create_task(create(catalogue))
        await asyncio.sleep(0.01)
        store.delete_gate.set()
        with pytest.raises(UserDeletionError):
            await refused
        await asyncio.gather(first, second)
        assert not (root / USER).exists() and await catalogue.list() == []
    run(scenario)


def test_state_source(root: Path) -> None:
    async def scenario() -> None:
        catalogue = make(FakeChatStore(), root)
        record = await create(catalogue)
        states: dict[str, SessionState] = {record.id: "working"}
        catalogue.set_state_source(lambda session_id: states.get(session_id, "idle"))
        assert messages.validate("Session", catalogue.body(record))["state"] == "working"
        states[record.id] = "stopped"
        body = messages.validate("SessionList", catalogue.list_body([record]))
        assert body == {"sessions": [catalogue.body(record)]}

    run(scenario)


def test_chat_before_is_held_until_the_new_chat_is_written(root: Path) -> None:
    """The tag of the chat before still names the session. Nobody else can take or delete that chat."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        record, _ = await catalogue.select(session_id=sid, chat=new_chat("y"), before=nothing)
        assert await chat_sessions(catalogue) == {first: None, record.chat.id: sid}
        other = await create(catalogue, "z")
        with pytest.raises(ChatInUseError):
            await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=first))
        with pytest.raises(ChatInUseError):
            await catalogue.select(session_id=other.id, chat=ExistingChat(id=first), before=nothing)
        with pytest.raises(ChatInUseError):
            await catalogue.delete_chat(first)
        assert tag_of(store, first) == tagged("opus", "medium", sid) and first in store.chats
        later = make(store, root)                           # a restart in this time keeps the session
        found = await later.get(sid)
        assert found is not None and found.chat.id == first
        # The session itself can go back to the chat.
        back, changed = await catalogue.select(session_id=sid, chat=ExistingChat(id=first), before=nothing)
        assert changed and back.chat.id == first
        # After the tag of the new chat is written, the chat before is free.
        record, _ = await catalogue.select(session_id=sid, chat=new_chat("y"), before=nothing)
        store.add(ws(root, "y"), chat_id=record.chat.id)
        await catalogue.bind(session_id=sid, claude_session_id=record.chat.id)
        taken = await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=first))
        assert taken.chat.id == first and tag_of(store, first) == tagged("opus", "medium", taken.id, "c")
        found = await make(store, root).get(sid)
        assert found is not None and found.chat.id == record.chat.id

    run(scenario)


def test_a_new_chat_that_never_had_a_tag_is_not_held(root: Path) -> None:
    """A session leaves a new chat with no command: that chat has no tag, so the session does not hold it."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await create(catalogue)
        never, _ = await catalogue.select(session_id=record.id, chat=new_chat("b"), before=nothing)
        worked, _ = await catalogue.select(session_id=record.id, chat=new_chat("c"), before=nothing)
        store.add(ws(root, "c"), chat_id=worked.chat.id)
        await catalogue.bind(session_id=record.id, claude_session_id=worked.chat.id)
        await catalogue.select(session_id=record.id, chat=new_chat("d"), before=nothing)
        other = await create(catalogue, "e")
        taken, changed = await catalogue.select(session_id=other.id, chat=ExistingChat(id=never.chat.id),
                                                before=nothing)
        assert changed and taken.chat.id == never.chat.id
        await catalogue.select(session_id=other.id, chat=new_chat("e"), before=nothing)
        assert await catalogue.delete_chat(never.chat.id)

    run(scenario)


def test_new_chat_after_a_failed_resume_changes_nothing_after_another_change(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        record, _ = await catalogue.select(session_id=sid, chat=new_chat("y"), before=nothing)
        assert await catalogue.new_chat(session_id=sid, replaces=first) is None
        current = await catalogue.get(sid)
        assert current is not None and current.chat.id == record.chat.id
        changed = await catalogue.new_chat(session_id=sid, replaces=record.chat.id)
        assert changed is not None and changed.chat.id not in (first, record.chat.id)

    run(scenario)


def test_delete_of_a_session_writes_its_held_chat(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, first = await bound(catalogue, store, root)
        await catalogue.select(session_id=sid, chat=new_chat("y"), before=nothing)
        store.tag_errors[first] = ChatStoreError("disk")
        with pytest.raises(ChatStoreError):
            await catalogue.delete(sid)
        assert await catalogue.get(sid) is not None
        del store.tag_errors[first]
        assert await catalogue.delete(sid)
        assert tag_of(store, first) == tagged("opus", "medium")
        assert await make(store, root).get(sid) is None

    run(scenario)


def test_select_ends_the_process_outside_the_lock_and_reserves_the_chat(root: Path) -> None:
    """While ``before`` of one select waits, other sessions work; a second select of the same chat is refused."""
    store = FakeChatStore()
    free = store.add(ws(root, "y"))

    async def scenario() -> None:
        catalogue = make(store, root)
        first, second, third = await create(catalogue), await create(catalogue, "z"), await create(catalogue, "w")
        gate = asyncio.Event()

        async def slow() -> None:
            await gate.wait()

        task = asyncio.create_task(catalogue.select(session_id=first.id, chat=ExistingChat(id=free), before=slow))
        for _ in range(20):
            await asyncio.sleep(0)
        made = await asyncio.wait_for(create(catalogue, "v"), 1)
        await asyncio.wait_for(catalogue.set_setting(session_id=second.id, name="model", value="sonnet"), 1)
        with pytest.raises(ChatInUseError):
            await asyncio.wait_for(catalogue.select(session_id=third.id, chat=ExistingChat(id=free),
                                                    before=nothing), 1)
        with pytest.raises(ChatInUseError):
            await catalogue.delete_chat(free)
        gate.set()
        record, changed = await task
        assert changed and record.chat.id == free and made.id
        assert await chat_sessions(catalogue) == {first.chat.id: None, free: first.id, second.chat.id: second.id,
                                                  third.chat.id: third.id, made.chat.id: made.id}

    run(scenario)


def test_select_fails_when_the_session_is_deleted_during_before(root: Path) -> None:
    store = FakeChatStore()
    free = store.add(ws(root, "y"))

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await create(catalogue)

        async def delete() -> None:
            assert await catalogue.delete(record.id)

        with pytest.raises(SessionNotFoundError):
            await catalogue.select(session_id=record.id, chat=ExistingChat(id=free), before=delete)
        assert await chat_sessions(catalogue) == {record.chat.id: None, free: None}

    run(scenario)


def test_existing_chat_in_a_changed_folder(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / USER).mkdir()
    (root / USER / "link").symlink_to(outside, target_is_directory=True)
    linked = store.add(ws(root, "link"))
    gone = store.add(ws(root, "gone"))
    ws(root, "gone").rmdir()
    (root / "eve").symlink_to(outside, target_is_directory=True)
    store.add(ws(root, "x", "eve"))

    async def scenario() -> None:
        catalogue = make(store, root)
        assert set(await chat_sessions(catalogue)) == {gone}            # a chat in a linked folder is not listed
        assert await catalogue.chats("eve") == []
        with pytest.raises(InvalidWorkspaceError, match="symlink"):
            await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=linked))
        with pytest.raises(WorkspaceNotFoundError):
            await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=gone))
        record = await create(catalogue)
        with pytest.raises(WorkspaceNotFoundError):
            await catalogue.select(session_id=record.id, chat=ExistingChat(id=gone), before=nothing)
        ws(root, "gone").mkdir()
        made = await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=gone))
        assert made.chat.id == gone

    run(scenario)


def test_bind_refuses_a_chat_of_another_session_or_user(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        sid, chat = await bound(catalogue, store, root)
        other = await catalogue.create(client="c", user_id="bob", chat=new_chat())
        store.add(ws(root, "x", "bob"), chat_id=other.chat.id)
        await catalogue.bind(session_id=other.id, claude_session_id=other.chat.id)
        foreign = store.add(ws(root, "y", "bob"))
        mine = await create(catalogue, "z")
        for claude_id in (other.chat.id, foreign, chat):
            with pytest.raises(ForeignChatError):
                await catalogue.bind(session_id=mine.id, claude_session_id=claude_id)
        assert (await chat_sessions(catalogue, "bob")) == {other.chat.id: other.id, foreign: None}
        current = await catalogue.get(mine.id)
        assert current is not None and current.chat.id == mine.chat.id
        assert tag_of(store, other.chat.id) == tagged("opus", "medium", other.id)

    run(scenario)


def test_chat_lookup_reads_an_unchanged_file_once(root: Path) -> None:
    """A chat with no valid tag in the tail, e.g. a tag of 0.0.3: its whole file is read once until it changes."""
    store = FakeChatStore()
    old = store.add(ws(root), tag='{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z"}')

    async def scenario() -> None:
        catalogue = make(store, root)
        for _ in range(3):
            with pytest.raises(ChatNotKnownError):
                await catalogue.create(client="c", user_id="bob", chat=ExistingChat(id=old))
        assert store.file_reads == [old]
        store.chats[old] = replace(store.chats[old], last_modified=T0 + timedelta(seconds=1))
        with pytest.raises(ChatNotKnownError):
            await catalogue.create(client="c", user_id="bob", chat=ExistingChat(id=old))
        assert store.file_reads == [old, old]

    run(scenario)


def test_restart_after_each_change(root: Path) -> None:
    """A restart after a session with an existing chat, /clear, a failed resume and a chat delete."""
    store = FakeChatStore()
    free = store.add(ws(root, "y"))
    other = store.add(ws(root, "w"))

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=free))
        found = await make(store, root).get(record.id)
        assert found is not None and found.chat.id == free
        cleared = str(uuid.uuid4())
        await catalogue.bind(session_id=record.id, claude_session_id=cleared)        # /clear, no file yet
        found = await make(store, root).get(record.id)
        assert found is not None and found.chat.id == free
        store.add(ws(root, "y"), chat_id=cleared)
        await catalogue.bind(session_id=record.id, claude_session_id=cleared)
        found = await make(store, root).get(record.id)
        assert found is not None and found.chat.id == cleared
        changed = await catalogue.new_chat(session_id=record.id, replaces=cleared)    # a failed resume
        assert changed is not None
        found = await make(store, root).get(record.id)
        assert found is not None and found.chat.id == cleared       # the new chat had no command
        assert await catalogue.delete_chat(other)
        assert other not in await chat_sessions(make(store, root))

    run(scenario)


# ---------------------------------------------------------------------------
# Fallback search in the whole chat files
# ---------------------------------------------------------------------------

def test_fallback_finds_a_tag_out_of_the_tail_and_writes_it_again(root: Path) -> None:
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    tag = encode_tag(Tag("sonnet", None, SessionTag(api_id, "voice_code")))
    chat = store.add(ws(root), tag=tag, modified=T0 + timedelta(hours=1))
    store.push_out_tag(chat)
    store.add(ws(root))                                     # a chat with no tag in its file

    async def scenario() -> None:
        catalogue = make(store, root)
        assert await catalogue.list() == []                 # GET /sessions reads no whole file
        found = await catalogue.get(api_id)
        assert found is not None and (found.id, found.chat.id) == (api_id, chat)
        assert (found.client, found.user_id, found.chat.workspace, found.chat.model) == ("voice_code", USER, "x", "sonnet")
        assert store.tags_written == [(chat, tag)]           # the tag is in the tail again
        assert sorted(store.file_reads) == sorted(c for c in store.chats)
        reads = len(store.file_reads)
        assert await catalogue.get(api_id) is not None       # the tail and the hint find it
        assert await make(store, root).get(api_id) is not None
        assert len(store.file_reads) == reads
        assert [r.id for r in await make(store, root).list()] == [api_id]

    run(scenario)


def test_fallback_for_a_bind_and_a_delete(root: Path) -> None:
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    first = store.add(ws(root), tag=encode_tag(tagged("opus", "medium", api_id)))
    store.push_out_tag(first)
    second_api = str(uuid.uuid4())
    second = store.add(ws(root), tag=encode_tag(tagged("opus", "medium", second_api)))
    other = str(uuid.uuid4())
    store.push_out_tag(second)

    async def scenario() -> None:
        store.tag_error = ChatStoreError("disk full")       # the fallback cannot write the tag again
        catalogue = make(store, root)
        await catalogue.bind(session_id=api_id, claude_session_id=first)      # a command: the bind finds the session
        store.tag_error = None
        await catalogue.bind(session_id=api_id, claude_session_id=first)
        assert tag_of(store, first) == tagged("opus", "medium", api_id)

        assert await make(store, root).get(other) is None    # no chat has this tag
        assert await make(store, root).delete(second_api)
        assert tag_of(store, second) == tagged("opus", "medium") and tag_of(store, first) == tagged("opus", "medium", api_id)

    run(scenario)


def test_fallback_ignores_a_changed_or_replaced_tag(root: Path) -> None:
    """Only the last tag line of a file counts: a later tag or a foreign tag ends the binding."""
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    cleared = store.add(ws(root), tag=None)
    foreign = store.add(ws(root), tag="experiment")

    async def scenario() -> None:
        store.file_tags[cleared] = None                    # the tag of api_id, then an empty tag line
        store.file_tags[foreign] = "experiment"            # the tag of api_id, then a foreign tag
        catalogue = make(store, root)
        assert await catalogue.get(api_id) is None
        assert store.tags_written == []

    run(scenario)


def test_fallback_reads_each_file_only_after_a_change(root: Path) -> None:
    store = FakeChatStore()
    chat = store.add(ws(root))
    missing = str(uuid.uuid4())

    async def scenario() -> None:
        catalogue = make(store, root)
        assert await catalogue.get(missing) is None
        assert store.file_reads == [chat]
        assert await catalogue.get(missing) is None
        assert store.file_reads == [chat]                   # no change of the file: no read
        store.file_tags[chat] = encode_tag(tagged(None, None, missing))
        store.chats[chat] = replace(store.chats[chat], last_modified=T0 + timedelta(seconds=1))
        found = await catalogue.get(missing)
        assert found is not None and found.chat.id == chat
        assert store.file_reads == [chat, chat]

    run(scenario)


def test_fallback_skips_ids_that_are_no_session_ids(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    tagged_chat = store.add(ws(root), tag=encode_tag(tagged(None, None, "api-1")))
    plain = store.add(ws(root))
    outside = store.add(tmp_path / "elsewhere")
    old = store.add(root / "x")

    async def scenario() -> None:
        catalogue = make(store, root)
        for not_a_session in ("not-a-uuid", tagged_chat, plain):
            assert await catalogue.get(not_a_session) is None
        assert store.file_reads == []
        assert await catalogue.get(str(uuid.uuid4())) is None
        assert store.file_reads == [plain]                  # only the chats of a user with no tag in the tail
        assert outside not in store.file_reads and old not in store.file_reads

    run(scenario)


def test_chat_lookup_reads_the_whole_file_of_its_chat(root: Path) -> None:
    """A chat whose tag is out of the tail: its whole file gives its settings and its session."""
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    taken = store.add(ws(root, "y"), tag=encode_tag(tagged("haiku", "low", api_id)))
    store.push_out_tag(taken)
    free = store.add(ws(root, "y"), tag=encode_tag(tagged("sonnet", "high")))
    store.push_out_tag(free)

    async def scenario() -> None:
        catalogue = make(store, root)
        with pytest.raises(ChatInUseError):
            await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=taken))
        record = await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=free))
        assert (record.chat.model, record.chat.effort) == ("sonnet", "high")
        assert tag_of(store, free) == tagged("sonnet", "high", record.id)

    run(scenario)


def test_duplicate_tags_give_the_newest_chat(root: Path) -> None:
    store = FakeChatStore()
    tag = encode_tag(tagged("opus", "medium", "api-1"))
    older = store.add(ws(root), tag=tag, modified=T0)
    newer = store.add(ws(root), tag=tag, modified=T0 + timedelta(hours=1))

    async def scenario() -> None:
        catalogue = make(store, root)
        found = await catalogue.list()
        assert [(r.id, r.chat.id) for r in found] == [("api-1", newer)]
        assert await chat_sessions(catalogue) == {older: None, newer: "api-1"}
        found_again = await make(store, root).get("api-1")
        assert found_again is not None and found_again.chat.id == newer
        assert not await catalogue.delete_chat(str(uuid.uuid4()))
        assert await catalogue.delete_chat(older)           # the older chat is no current chat

    run(scenario)


# ---------------------------------------------------------------------------
# The store of the Claude Agent SDK, on real files in a temporary home
# ---------------------------------------------------------------------------

def write_chat(home: Path, cwd: Path, chat_id: str, prompt: str, when: datetime) -> Path:
    """Write a chat file in the format that Claude Code writes and the SDK reads."""
    cwd.mkdir(parents=True, exist_ok=True)
    folder = projects_folder(home) / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{chat_id}.jsonl"
    lines = [
        {"type": "user", "uuid": str(uuid.uuid4()), "parentUuid": None, "sessionId": chat_id,
         "cwd": str(cwd), "timestamp": when.isoformat().replace("+00:00", "Z"),
         "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "uuid": str(uuid.uuid4()), "sessionId": chat_id, "cwd": str(cwd),
         "timestamp": when.isoformat().replace("+00:00", "Z"),
         "message": {"role": "assistant", "content": [{"type": "text", "text": "OK"}]}},
    ]
    file.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return file


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return folder


def test_sdk_store_needs_the_same_home(home: Path, tmp_path: Path) -> None:
    SdkChatStore(home)
    with pytest.raises(ChatStoreError, match="set HOME"):
        SdkChatStore(tmp_path / "other")


def test_sdk_store_on_real_files(home: Path, root: Path) -> None:
    ws(root).mkdir(parents=True)
    plain = str(uuid.uuid4())
    file = write_chat(home, ws(root), plain, "Fix the build", T0)
    other = str(uuid.uuid4())
    write_chat(home, root.parent, other, "Outside", T0)
    old = str(uuid.uuid4())
    write_chat(home, root / "x", old, "A chat of an earlier version", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        chats = {chat.session_id: chat for chat in await store.list_chats()}
        assert set(chats) == {plain, other, old}
        assert chats[plain].cwd == str(ws(root))
        assert chats[plain].title == "Fix the build"
        assert chats[plain].created_at == T0
        with pytest.raises(ChatNotFoundError):
            await store.tag_chat(str(uuid.uuid4()), "x")
        await store.delete_chat(str(uuid.uuid4()))          # no error for a missing chat
        assert await store.get_chat("not-a-uuid") is None

        catalogue = make(store, root)
        found = await catalogue.chats(USER)
        assert [(c.id, c.workspace, c.title, c.session) for c in found] == [(plain, "x", "Fix the build", None)]
        messages.validate("Chat", catalogue.chat_body(found[0]))
        assert await catalogue.list() == []

        record = await catalogue.create(client="voice_code", user_id=USER, chat=ExistingChat(id=plain))
        info = await store.get_chat(plain)
        assert info is not None and decode_tag(info.tag) == Tag(None, None, SessionTag(record.id, "voice_code"))
        later = await make(store, root).get(record.id)
        assert later is not None and later.chat.id == plain
        assert await make(store, root).delete(record.id)
        info = await store.get_chat(plain)
        assert info is not None and decode_tag(info.tag) == Tag(None, None) and file.exists()
        assert await make(store, root).delete_chat(plain)
        assert not file.exists()

    run(scenario)


def test_sdk_store_reads_the_last_tag_of_the_whole_file(home: Path, root: Path) -> None:
    chat = str(uuid.uuid4())
    file = write_chat(home, ws(root), chat, "Hello", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        assert await store.read_file_tag(chat) is None
        assert await store.read_file_tag(str(uuid.uuid4())) is None
        assert await store.read_file_tag("not-a-uuid") is None
        await store.tag_chat(chat, "first")
        await store.tag_chat(chat, "second")
        assert await store.read_file_tag(chat) == "second"
        await store.tag_chat(chat, None)
        assert await store.read_file_tag(chat) is None
        info = await store.get_chat(chat)
        assert info is not None and info.tag is None and info.size == file.stat().st_size

    run(scenario)


def test_sdk_store_tag_of_an_earlier_version_is_no_tag(home: Path, root: Path) -> None:
    chat = str(uuid.uuid4())
    write_chat(home, ws(root), chat, "Hello", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        await store.tag_chat(chat, '{"client":"c","session":"api","created_at":"2026-11-16T10:00:00.000Z",'
                                   '"model":"sonnet","effort":"high","tools":null}')
        catalogue = make(store, root)
        assert await catalogue.list() == []
        found = await catalogue.chats(USER)
        assert [(c.id, c.model, c.effort, c.session) for c in found] == [(chat, None, None, None)]

    run(scenario)


def test_sdk_store_tag_out_of_the_tail_is_written_again(home: Path, root: Path) -> None:
    """The SDK reads the tag only from the last 64 KB of the chat file. The next bind repairs it."""
    chat = str(uuid.uuid4())
    file = write_chat(home, ws(root), chat, "Hello", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        catalogue = make(store, root)
        record = await catalogue.create(client="c", user_id=USER, chat=ExistingChat(id=chat))
        assert [r.id for r in await make(store, root).list()] == [record.id]
        line = {"type": "assistant", "uuid": str(uuid.uuid4()), "sessionId": chat, "cwd": str(ws(root)),
                "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 70000}]}}
        with file.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line) + "\n")
        info = await store.get_chat(chat)
        assert info is not None and info.tag is None
        assert await make(store, root).list() == []         # the list of a restart reads no whole file
        await catalogue.bind(session_id=record.id, claude_session_id=chat)
        info = await store.get_chat(chat)
        assert info is not None and decode_tag(info.tag) == Tag(None, None, SessionTag(record.id, "c"))
        assert file.read_text(encoding="utf-8").count('{"type":"tag"') == 2

    run(scenario)


def test_sdk_store_fallback_finds_the_session_after_a_restart(home: Path, root: Path) -> None:
    """On real files: the tags are out of the last 64 KB, and the server restarts."""
    chat = str(uuid.uuid4())
    file = write_chat(home, ws(root), chat, "Hello", T0)
    before = str(uuid.uuid4())
    write_chat(home, ws(root), before, "Old chat", T0)

    def push_out() -> None:
        for chat_id in (chat, before):
            line = {"type": "assistant", "uuid": str(uuid.uuid4()), "sessionId": chat_id, "cwd": str(ws(root)),
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 70000}]}}
            path = file.parent / f"{chat_id}.jsonl"
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(line) + "\n")

    async def scenario() -> None:
        store = SdkChatStore(home)
        catalogue = make(store, root)
        record = await catalogue.create(client="voice_code", user_id=USER, chat=ExistingChat(id=before))
        await catalogue.set_setting(session_id=record.id, name="effort", value="high")
        await catalogue.bind(session_id=record.id, claude_session_id=chat)     # /clear: the tag moves
        push_out()
        info = await store.get_chat(chat)
        assert info is not None and info.tag is None

        later = make(store, root)                            # a restart of the server
        assert await later.list() == []                      # GET /sessions reads no whole file
        found = await later.get(record.id)
        assert found is not None and found.chat.id == chat
        assert (found.client, found.chat.effort) == ("voice_code", "high")
        info = await store.get_chat(chat)
        assert info is not None and decode_tag(info.tag) == Tag(None, "high", SessionTag(record.id, "voice_code"))
        assert [r.id for r in await make(store, root).list()] == [record.id]
        assert await chat_sessions(make(store, root)) == {chat: record.id, before: None}

    run(scenario)


def test_sdk_store_deletes_the_data_of_a_folder(home: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        store = SdkChatStore(home)
        folder = tmp_path / "w" / "a_b"
        data = store.folder / project_key_for_directory(folder)
        (data / "memory").mkdir(parents=True)
        (data / "memory" / "MEMORY.md").write_text("x", encoding="utf-8")
        kept = store.folder / "kept"
        kept.mkdir()
        await store.delete_project(str(folder))
        assert not data.exists() and kept.is_dir()
        await store.delete_project(str(folder))         # no data is no error
        data.write_text("x", encoding="utf-8")
        with pytest.raises(ChatStoreError):
            await store.delete_project(str(folder))
    run(scenario)
