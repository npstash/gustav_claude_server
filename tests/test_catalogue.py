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

from gustaw_claude_server import workspace as workspace_module
from gustaw_claude_server.catalogue import (
    Catalogue,
    ChatInfo,
    ChatNotFoundError,
    ChatStore,
    ChatStoreError,
    SdkChatStore,
    SessionCatalogue,
    SessionNotFoundError,
    SessionState,
    Tag,
    decode_tag,
    encode_tag,
    projects_folder,
)
from gustaw_claude_server.workspace import (
    InvalidWorkspaceError,
    WorkspaceNotFoundError,
    WorkspaceRootError,
    check_root,
    relative,
    resolve,
    system_root,
)
from gustaw_claude_server import messages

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


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "workspaces"
    folder.mkdir()
    return folder.resolve()


def tag_of(store: FakeChatStore, chat_id: str) -> Tag | None:
    return decode_tag(store.chats[chat_id].tag)


def make(store: ChatStore, root: Path | str, **states: SessionState) -> Catalogue:
    return Catalogue(store, root, state=lambda session_id: states.get(session_id, "idle"), now=lambda: T0)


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
    system = tmp_path / "image" / "projects" / "gustaw" / "gustaw_claude_server"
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
    assert clone is not None and (clone / "src" / "gustaw_claude_server").is_dir()


# ---------------------------------------------------------------------------
# Workspace paths
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["/", ".", "./", "//", " . ", "/."])
def test_root_forms(root: Path, text: str) -> None:
    assert resolve(root, text, False) == (".", root)


@pytest.mark.parametrize("text", ["x", "/x", "./x", " x ", "x/"])
def test_one_level_forms(root: Path, text: str) -> None:
    (root / "x").mkdir()
    assert resolve(root, text, False) == ("x", root / "x")


@pytest.mark.parametrize("text", ["a/b", "/a/b", "./a/b", "..", "../x", "/..", "./..", "a/..", "a\\b", "", "  ",
                                  "a\nb", "a\0b"])
def test_invalid_paths(root: Path, text: str) -> None:
    (root / "a" / "b").mkdir(parents=True)
    with pytest.raises(InvalidWorkspaceError):
        resolve(root, text, True)


def test_symlinks_are_refused(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    (root / "inner").mkdir()
    (root / "alias").symlink_to(root / "inner", target_is_directory=True)
    (root / "dangling").symlink_to(tmp_path / "nothing")
    for name in ("link", "alias", "dangling"):
        with pytest.raises(InvalidWorkspaceError, match="symlink"):
            resolve(root, name, True)
    assert not (tmp_path / "nothing").exists()


def test_a_file_is_no_workspace(root: Path) -> None:
    (root / "file").write_text("x")
    with pytest.raises(InvalidWorkspaceError, match="not a folder"):
        resolve(root, "file", False)


def test_missing_folder_and_force(root: Path) -> None:
    with pytest.raises(WorkspaceNotFoundError):
        resolve(root, "new", False)
    assert not (root / "new").exists()
    assert resolve(root, "/new", True) == ("new", root / "new")
    assert (root / "new").is_dir()


def test_relative_forms(root: Path, tmp_path: Path) -> None:
    assert relative(root, str(root)) == "."
    assert relative(root, str(root) + "/") == "."
    assert relative(root, str(root / "x")) == "x"
    assert relative(root, str(root / "x" / "y")) is None
    assert relative(root, str(tmp_path)) is None
    assert relative(root, str(root / "x" / "..")) == "."
    assert relative(root, "") is None
    assert relative(root, "x") is None


# ---------------------------------------------------------------------------
# Tag format
# ---------------------------------------------------------------------------

def test_tag_round_trip() -> None:
    tag = Tag(client="voice_code", session="s-1", created_at=T0)
    text = encode_tag(tag)
    assert json.loads(text) == {"client": "voice_code", "session": "s-1", "created_at": "2026-11-16T10:00:00.000Z",
                                "model": None, "effort": None, "tools": None}
    assert decode_tag(text) == tag
    assert decode_tag(encode_tag(replace(tag, client=None))) == replace(tag, client=None)
    assert decode_tag('{"client":null,"session":"s","created_at":"2026-11-16T10:00:00+00:00"}') == Tag(None, "s", T0)
    with_settings = replace(tag, model="sonnet", effort="high", tools={"allow": ["WebFetch"], "deny": []})
    assert json.loads(encode_tag(with_settings))["model"] == "sonnet"
    assert decode_tag(encode_tag(with_settings)) == with_settings
    with_instructions = replace(tag, instructions="Mów krótko.\nThe reply will be spoken.")
    assert encode_tag(with_instructions).isascii()
    assert decode_tag(encode_tag(with_instructions)) == with_instructions
    assert "instructions" not in json.loads(encode_tag(tag))        # no instructions: the tag of an older server
    bad_tools = '{"client":null,"session":"s","created_at":"2026-11-16T10:00:00Z","tools":{"allow":"x","deny":[]}}'
    assert decode_tag(bad_tools) is None


def test_tag_without_the_settings_stays_valid() -> None:
    """An older tag has no model and no effort."""
    old = '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z"}'
    assert decode_tag(old) == Tag("c", "s", T0, None, None)
    only_model = '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z","model":"opus"}'
    assert decode_tag(only_model) == Tag("c", "s", T0, "opus", None)
    empty = '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z","model":"","effort":null}'
    assert decode_tag(empty) == Tag("c", "s", T0, None, None)


@pytest.mark.parametrize("text", [
    None, "", "experiment", "[1]", "{",
    '{"client":"c","session":"s"}',
    '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z","x":1}',
    '{"client":1,"session":"s","created_at":"2026-11-16T10:00:00Z"}',
    '{"client":"c","session":"","created_at":"2026-11-16T10:00:00Z"}',
    '{"client":"c","session":5,"created_at":"2026-11-16T10:00:00Z"}',
    '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00"}',
    '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00+01:00"}',
    '{"client":"c","session":"s","created_at":"yesterday"}',
    '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z","model":1}',
    '{"client":"c","session":"s","created_at":"2026-11-16T10:00:00Z","effort":["high"]}',
])
def test_invalid_tags(text: str | None) -> None:
    assert decode_tag(text) is None


# ---------------------------------------------------------------------------
# Catalogue over the fake store
# ---------------------------------------------------------------------------

def test_new_session_lives_in_memory(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue: SessionCatalogue = make(store, root)
        record = await catalogue.create("voice_code", "/project", True, "opus", "medium")
        assert uuid.UUID(record.id)
        assert (record.workspace, record.workspace_path) == ("project", root / "project")
        assert (record.claude_session_id, record.title, record.client) == (None, None, "voice_code")
        assert record.created_at == record.last_modified == T0
        assert [r.id for r in await catalogue.list()] == [record.id]
        assert await catalogue.get(record.id) == record
        body = messages.validate("Session", catalogue.body(record))
        assert body["workspace_path"] == str(root / "project")
        assert body["created_at"] == "2026-11-16T10:00:00.000Z"
        assert body["agent"] == "claude" and body["state"] == "idle"
        messages.validate("SessionList", catalogue.list_body(await catalogue.list()))
        # A restart before the first command loses the session.
        assert await make(store, root).get(record.id) is None

    run(scenario)
    assert store.tags_written == []


def test_create_errors(root: Path) -> None:
    async def scenario() -> None:
        catalogue = make(FakeChatStore(), root)
        with pytest.raises(WorkspaceNotFoundError):
            await catalogue.create("c", "missing", False, "opus", "medium")
        with pytest.raises(InvalidWorkspaceError):
            await catalogue.create("c", "a/b", True, "opus", "medium")
        assert await catalogue.list() == []

    run(scenario)


def test_unusable_root(tmp_path: Path, own_clone: Path) -> None:
    store = FakeChatStore()
    store.add(own_clone)

    async def scenario() -> None:
        for root in (tmp_path / "missing", own_clone):
            catalogue = make(store, root)
            assert catalogue.root_error is not None
            with pytest.raises(WorkspaceNotFoundError, match=re.escape(catalogue.root_error)):
                await catalogue.create("c", ".", True, "opus", "medium")
            assert await catalogue.list() == []

    run(scenario)


def test_bind_writes_the_tag_when_the_chat_file_exists(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("voice_code", ".", False, "opus", "medium")
        claude_id = str(uuid.uuid4())
        await catalogue.bind(record.id, claude_id)          # Claude Code has no file yet
        assert store.tags_written == []
        current = await catalogue.get(record.id)
        assert current is not None and current.claude_session_id == claude_id and current.title is None
        store.add(root, chat_id=claude_id, title="Fix the build", modified=T0 + timedelta(minutes=5))
        assert [r.id for r in await catalogue.list()] == [record.id]   # no second session for the chat
        await catalogue.bind(record.id, claude_id)
        assert tag_of(store, claude_id) == Tag("voice_code", record.id, T0, "opus", "medium")
        await catalogue.bind(record.id, claude_id)          # idempotent
        assert len(store.tags_written) == 1
        current = await catalogue.get(record.id)
        assert current is not None and current.title == "Fix the build"
        assert current.last_modified == T0 + timedelta(minutes=5)

        # After a restart, the tag gives the same session.
        later = make(store, root)
        found = await later.list()
        assert [(r.id, r.client, r.workspace, r.claude_session_id, r.created_at) for r in found] == [
            (record.id, "voice_code", ".", claude_id, T0)]
        assert await later.get(record.id) == found[0]

    run(scenario)


def test_bind_writes_the_tag_again_when_it_is_lost(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        claude_id = store.add(root)
        await catalogue.bind(record.id, claude_id)
        store.chats[claude_id] = replace(store.chats[claude_id], tag=None)   # out of the tail of the file
        await catalogue.bind(record.id, claude_id)
        assert len(store.tags_written) == 2
        assert tag_of(store, claude_id) == Tag("c", record.id, T0, "opus", "medium")

    run(scenario)


def test_bind_with_a_time_finer_than_the_tag_writes_one_tag(root: Path) -> None:
    """The tag keeps milliseconds. The comparison of the tag does not see a change."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = Catalogue(store, root, now=lambda: T0 + timedelta(microseconds=123456))
        record = await catalogue.create("c", ".", False, "opus", "medium")
        chat = store.add(root)
        for _ in range(3):
            await catalogue.bind(record.id, chat)
        assert len(store.tags_written) == 1

    run(scenario)


def test_failed_tag_write_is_retried(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        claude_id = store.add(root)
        store.tag_error = ChatStoreError("disk full")
        await catalogue.bind(record.id, claude_id)
        assert tag_of(store, claude_id) is None
        assert [r.id for r in await catalogue.list()] == [record.id]
        store.tag_error = None
        await catalogue.bind(record.id, claude_id)
        assert tag_of(store, claude_id) == Tag("c", record.id, T0, "opus", "medium")

    run(scenario)


def test_untagged_chats(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    plain = store.add(root / "x", created=T0 - timedelta(days=1))
    foreign = store.add(root, tag="experiment", created=None, modified=T0 - timedelta(hours=1))
    store.add(tmp_path / "elsewhere")                     # outside the root
    deep = store.add(root / "x" / "y")                     # nested
    store.add(root / "z", tag=encode_tag(Tag("other", "api-z", T0)))

    async def scenario() -> None:
        catalogue = make(store, root)
        found = {r.id: r for r in await catalogue.list()}
        assert set(found) == {plain, foreign, "api-z"}
        assert (found[plain].client, found[plain].workspace, found[plain].claude_session_id) == (None, "x", plain)
        assert found[plain].created_at == T0 - timedelta(days=1)
        assert found[foreign].created_at == T0 - timedelta(hours=1)    # no time in the chat: last change
        assert found["api-z"].client == "other"
        assert await catalogue.get(deep) is None
        for record in found.values():
            messages.validate("Session", catalogue.body(record))

        # the first bind writes the tag with this ID and the client null.
        await catalogue.bind(plain, plain)
        assert tag_of(store, plain) == Tag(None, plain, T0 - timedelta(days=1))
        await catalogue.bind(foreign, foreign)
        assert tag_of(store, foreign) == Tag(None, foreign, T0 - timedelta(hours=1))
        assert {r.id for r in await make(store, root).list()} == {plain, foreign, "api-z"}
        with pytest.raises(SessionNotFoundError):
            await catalogue.bind(deep, deep)

    run(scenario)


def test_new_chat_after_clear_clears_the_tag_of_the_old_chat(root: Path) -> None:
    """The old chat stays. Its tag is cleared, so it is a session of its own."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        first = store.add(root)
        await catalogue.bind(record.id, first)
        second = str(uuid.uuid4())
        await catalogue.bind(record.id, second)              # /clear; no file of the new chat yet
        assert tag_of(store, first) is not None and store.cleared == []   # the old tag stays until the new tag
        assert [r.claude_session_id for r in await catalogue.list()] == [second]
        store.add(root, chat_id=second, modified=T0 + timedelta(minutes=1))
        await catalogue.bind(record.id, second)
        assert store.cleared == [first] and store.deleted == []
        assert first in store.chats and tag_of(store, first) is None
        assert tag_of(store, second) == Tag("c", record.id, T0, "opus", "medium")
        await catalogue.bind(record.id, second)
        assert store.cleared == [first]                      # one time only
        for catalogue_ in (catalogue, make(store, root)):
            found = await catalogue_.list()
            assert [(r.id, r.claude_session_id) for r in found] == [(record.id, second), (first, first)]
        assert await catalogue.delete(record.id)
        assert store.deleted == [second] and first in store.chats   # the old chat is no part of the session

    run(scenario)


def test_clear_in_a_session_of_an_untagged_chat(root: Path) -> None:
    """A session of an untagged chat keeps the ID of its first chat. After /clear, that chat has no tag."""
    store = FakeChatStore()
    old = store.add(root)

    async def scenario() -> None:
        catalogue = make(store, root)
        await catalogue.bind(old, old)
        new = store.add(root)
        await catalogue.bind(old, new)
        assert tag_of(store, old) is None and tag_of(store, new) == Tag(None, old, T0)
        # The old chat changes later, e.g. in the CLI. The chat with the tag still wins.
        store.chats[old] = replace(store.chats[old], last_modified=T0 + timedelta(hours=2))
        found = await make(store, root).get(old)
        assert found is not None and found.claude_session_id == new
        assert [(r.id, r.claude_session_id) for r in await make(store, root).list()] == [(old, new)]

    run(scenario)


def test_clear_in_a_session_of_an_untagged_chat_with_the_new_tag_out_of_the_tail(root: Path) -> None:
    """The untagged old chat has the session ID. The tag of the new chat is only in the whole file."""
    store = FakeChatStore()
    old = store.add(root)

    async def scenario() -> None:
        catalogue = make(store, root)
        await catalogue.bind(old, old)
        new = store.add(root)
        await catalogue.bind(old, new)
        store.push_out_tag(new)
        later = make(store, root)                              # a restart of the server
        await later.list()                                     # the list gives the hint of the old chat
        found = await later.get(old)
        assert found is not None and found.claude_session_id == new
        assert tag_of(store, new) == Tag(None, old, T0)        # the tag is in the tail again
        again = make(store, root)
        found = await again.get(old)
        assert found is not None and found.claude_session_id == new

    run(scenario)


def test_failed_clear_of_the_old_tag_is_retried(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        first, second = store.add(root), store.add(root)
        await catalogue.bind(record.id, first)
        store.clear_error = ChatStoreError("busy")
        await catalogue.bind(record.id, second)
        assert tag_of(store, second) == Tag("c", record.id, T0, "opus", "medium") and tag_of(store, first) is not None
        assert [(r.id, r.claude_session_id) for r in await catalogue.list()] == [(record.id, second)]
        store.clear_error = None
        await catalogue.bind(record.id, second)
        assert store.cleared == [first] and tag_of(store, first) is None

    run(scenario)


def test_missing_old_chat_needs_no_clear(root: Path) -> None:
    """A failed resume: the old chat has no file. The bind of the new chat succeeds."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        gone = str(uuid.uuid4())
        await catalogue.bind(record.id, gone)               # no file
        new = store.add(root)
        await catalogue.bind(record.id, new)
        assert store.cleared == [] and tag_of(store, new) == Tag("c", record.id, T0, "opus", "medium")
        store.add(root, chat_id=gone)                        # a file after the bind: no second try
        await catalogue.bind(record.id, new)
        assert store.cleared == []

    run(scenario)


def test_settings_of_a_session_go_into_its_tag(root: Path) -> None:
    """Each session keeps its own model and effort."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        other = await catalogue.create("c", ".", False, "opus", "medium")
        await catalogue.set_setting(record.id, "model", "sonnet")     # only in memory: no tag yet
        assert store.tags_written == []
        current = await catalogue.get(record.id)
        assert current is not None and (current.model, current.effort) == ("sonnet", "medium")
        chat = store.add(root)
        await catalogue.bind(record.id, chat)
        assert tag_of(store, chat) == Tag("c", record.id, T0, "sonnet", "medium")
        await catalogue.set_setting(record.id, "effort", "high")
        assert tag_of(store, chat) == Tag("c", record.id, T0, "sonnet", "high")
        unchanged = await catalogue.get(other.id)
        assert unchanged is not None and (unchanged.model, unchanged.effort) == ("opus", "medium")
        later = await make(store, root).get(record.id)
        assert later is not None and (later.model, later.effort) == ("sonnet", "high")
        await catalogue.set_setting(record.id, "model", None)
        assert tag_of(store, chat) == Tag("c", record.id, T0, None, "high")
        with pytest.raises(SessionNotFoundError):
            await catalogue.set_setting(str(uuid.uuid4()), "model", "x")

        # A session from the store: the setting makes its entry in memory.
        stored = store.add(root, tag=encode_tag(Tag("d", "api-2", T0, "opus", None)))
        fresh = make(store, root)
        await fresh.set_setting("api-2", "effort", "low")
        assert tag_of(store, stored) == Tag("d", "api-2", T0, "opus", "low")

    run(scenario)


def test_bind_repairs_an_older_tag_of_the_session(root: Path) -> None:
    """A Claude Code process can write an older tag of the session again. The next bind repairs it."""
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        chat = store.add(root)
        await catalogue.bind(record.id, chat)
        await catalogue.set_setting(record.id, "model", "sonnet")
        store.chats[chat] = replace(store.chats[chat], tag=encode_tag(Tag("c", record.id, T0, "opus", "medium")))
        await catalogue.bind(record.id, chat)
        assert tag_of(store, chat) == Tag("c", record.id, T0, "sonnet", "medium")
        count = len(store.tags_written)
        await catalogue.bind(record.id, chat)
        assert len(store.tags_written) == count

    run(scenario)


# ---------------------------------------------------------------------------
# Fallback search in the whole chat files
# ---------------------------------------------------------------------------

def test_fallback_finds_a_tag_out_of_the_tail_and_writes_it_again(root: Path) -> None:
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    tag = encode_tag(Tag("voice_code", api_id, T0, "sonnet", None))
    chat = store.add(root / "x", tag=tag, modified=T0 + timedelta(hours=1))
    store.push_out_tag(chat)
    store.add(root / "x")                                  # an untagged chat with no tag in its file

    async def scenario() -> None:
        (root / "x").mkdir()
        catalogue = make(store, root)
        assert {r.id for r in await catalogue.list()} >= {chat}      # GET /sessions stays the same
        found = await catalogue.get(api_id)
        assert found is not None and (found.id, found.claude_session_id) == (api_id, chat)
        assert (found.client, found.workspace, found.model, found.created_at) == ("voice_code", "x", "sonnet", T0)
        assert store.tags_written == [(chat, tag)]               # the tag is in the tail again
        assert sorted(store.file_reads) == sorted(c for c in store.chats)
        reads = len(store.file_reads)
        assert await catalogue.get(api_id) is not None           # the tail and the hint find it
        assert await make(store, root).get(api_id) is not None
        assert len(store.file_reads) == reads
        assert [r.id for r in await make(store, root).list() if r.claude_session_id == chat] == [api_id]

    run(scenario)


def test_fallback_for_a_bind_and_a_delete(root: Path) -> None:
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    first = store.add(root, tag=encode_tag(Tag("c", api_id, T0)))
    store.push_out_tag(first)
    second_api = str(uuid.uuid4())
    second = store.add(root, tag=encode_tag(Tag("c", second_api, T0)))
    other = str(uuid.uuid4())
    store.push_out_tag(second)

    async def scenario() -> None:
        store.tag_error = ChatStoreError("disk full")       # the fallback cannot write the tag again
        catalogue = make(store, root)
        await catalogue.bind(api_id, first)                  # a command: the bind finds the session
        store.tag_error = None
        await catalogue.bind(api_id, first)
        assert tag_of(store, first) == Tag("c", api_id, T0)

        assert await make(store, root).get(other) is None    # no chat has this tag
        assert await make(store, root).delete(second_api)
        assert second not in store.chats and first in store.chats

    run(scenario)


def test_fallback_ignores_a_cleared_or_replaced_tag(root: Path) -> None:
    """Only the last tag line of a file counts: a clear or a foreign tag ends the binding."""
    store = FakeChatStore()
    api_id = str(uuid.uuid4())
    cleared = store.add(root, tag=None)
    foreign = store.add(root, tag="experiment")

    async def scenario() -> None:
        store.file_tags[cleared] = None                    # the tag of api_id, then an empty tag line
        store.file_tags[foreign] = "experiment"            # the tag of api_id, then a foreign tag
        catalogue = make(store, root)
        assert await catalogue.get(api_id) is None
        assert store.tags_written == []

    run(scenario)


def test_fallback_reads_each_file_only_after_a_change(root: Path) -> None:
    store = FakeChatStore()
    chat = store.add(root)
    missing = str(uuid.uuid4())

    async def scenario() -> None:
        catalogue = make(store, root)
        assert await catalogue.get(missing) is None
        assert store.file_reads == [chat]
        assert await catalogue.get(missing) is None
        assert store.file_reads == [chat]                   # no change of the file: no read
        store.file_tags[chat] = encode_tag(Tag(None, missing, T0))
        store.chats[chat] = replace(store.chats[chat], last_modified=T0 + timedelta(seconds=1))
        found = await catalogue.get(missing)
        assert found is not None and found.claude_session_id == chat
        assert store.file_reads == [chat, chat]

    run(scenario)


def test_fallback_skips_ids_that_are_not_api_ids(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    tagged = store.add(root, tag=encode_tag(Tag(None, "api-1", T0)))
    outside = store.add(tmp_path / "elsewhere")
    store.add(root)

    async def scenario() -> None:
        catalogue = make(store, root)
        assert await catalogue.get("not-a-uuid") is None
        assert await catalogue.get(tagged) is None          # a Claude session ID of a chat with a tag
        assert store.file_reads == []
        assert await catalogue.get(str(uuid.uuid4())) is None
        assert tagged not in store.file_reads and outside not in store.file_reads   # only untagged chats

    run(scenario)


def test_duplicate_tags_give_the_newest_chat(root: Path) -> None:
    store = FakeChatStore()
    tag = encode_tag(Tag("c", "api-1", T0))
    store.add(root, tag=tag, modified=T0)
    newer = store.add(root, tag=tag, modified=T0 + timedelta(hours=1))

    async def scenario() -> None:
        catalogue = make(store, root)
        found = await catalogue.list()
        assert [(r.id, r.claude_session_id) for r in found] == [("api-1", newer)]
        found_again = await make(store, root).get("api-1")
        assert found_again is not None and found_again.claude_session_id == newer

    run(scenario)


def test_get_gives_the_newest_chat_of_a_session_with_its_own_chat_id(root: Path) -> None:
    """A chat with no tag got a command, then /clear. The old chat was not deleted."""
    store = FakeChatStore()
    old = store.add(root)
    store.chats[old] = replace(store.chats[old], tag=encode_tag(Tag(None, old, T0)))
    newer = store.add(root, tag=encode_tag(Tag(None, old, T0)), modified=T0 + timedelta(hours=1))

    async def scenario() -> None:
        found = await make(store, root).get(old)             # no list before it: no hint
        assert found is not None and found.claude_session_id == newer
        catalogue = make(store, root)
        assert [(r.id, r.claude_session_id) for r in await catalogue.list()] == [(old, newer)]
        found = await catalogue.get(old)
        assert found is not None and found.claude_session_id == newer

    run(scenario)


def test_delete(root: Path, tmp_path: Path) -> None:
    store = FakeChatStore()
    tag = encode_tag(Tag("c", "api-1", T0))
    old = store.add(root, tag=tag)
    current = store.add(root, tag=tag, modified=T0 + timedelta(hours=1))
    plain = store.add(root)
    outside = store.add(tmp_path)

    async def scenario() -> None:
        catalogue = make(store, root)
        assert await catalogue.delete("api-1")
        assert old not in store.chats and current not in store.chats
        assert await catalogue.get("api-1") is None
        assert await catalogue.delete(plain)
        assert plain not in store.chats
        assert not await catalogue.delete(outside)
        assert outside in store.chats
        assert not await catalogue.delete("unknown")

        record = await catalogue.create("c", ".", False, "opus", "medium")
        assert await catalogue.delete(record.id)            # only in memory
        assert await catalogue.get(record.id) is None
        record = await catalogue.create("c", ".", False, "opus", "medium")
        chat = store.add(root)
        await catalogue.bind(record.id, chat)
        assert await catalogue.delete(record.id)
        assert chat not in store.chats and await catalogue.get(record.id) is None

    run(scenario)


def test_delete_failure_keeps_the_session(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        chat = store.add(root)
        await catalogue.bind(record.id, chat)
        store.delete_error = ChatStoreError("busy")
        with pytest.raises(ChatStoreError):
            await catalogue.delete(record.id)
        assert await catalogue.get(record.id) is not None

    run(scenario)


def test_state_source(root: Path) -> None:
    async def scenario() -> None:
        catalogue = make(FakeChatStore(), root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        states: dict[str, SessionState] = {record.id: "working"}
        catalogue.set_state_source(lambda session_id: states.get(session_id, "idle"))
        assert messages.validate("Session", catalogue.body(record))["state"] == "working"
        states[record.id] = "stopped"
        body = messages.validate("SessionList", catalogue.list_body([record]))
        assert body == {"sessions": [catalogue.body(record)]}

    run(scenario)


# ---------------------------------------------------------------------------
# The store of the Claude Agent SDK, on real files in a temporary home
# ---------------------------------------------------------------------------

def write_chat(home: Path, cwd: Path, chat_id: str, prompt: str, when: datetime) -> Path:
    """Write a chat file in the format that Claude Code writes and the SDK reads."""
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
    (root / "x").mkdir()
    plain = str(uuid.uuid4())
    file = write_chat(home, root / "x", plain, "Fix the build", T0)
    other = str(uuid.uuid4())
    write_chat(home, root.parent, other, "Outside", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        chats = {chat.session_id: chat for chat in await store.list_chats()}
        assert set(chats) == {plain, other}
        assert chats[plain].cwd == str(root / "x")
        assert chats[plain].title == "Fix the build"
        assert chats[plain].created_at == T0
        with pytest.raises(ChatNotFoundError):
            await store.tag_chat(str(uuid.uuid4()), "x")
        await store.delete_chat(str(uuid.uuid4()))          # no error for a missing chat
        assert await store.get_chat("not-a-uuid") is None

        catalogue = make(store, root)
        found = await catalogue.list()
        assert [(r.id, r.client, r.workspace) for r in found] == [(plain, None, "x")]
        messages.validate("Session", catalogue.body(found[0]))

        record = await catalogue.create("voice_code", "x", False, "opus", "medium")
        await catalogue.bind(record.id, plain)              # the API session takes over the chat
        info = await store.get_chat(plain)
        assert info is not None and decode_tag(info.tag) == Tag("voice_code", record.id, T0, "opus", "medium")
        assert await make(store, root).get(record.id) is not None
        assert await make(store, root).get(plain) is None

        assert await make(store, root).delete(record.id)
        assert not file.exists()

    run(scenario)


def test_sdk_store_reads_the_last_tag_of_the_whole_file(home: Path, root: Path) -> None:
    chat = str(uuid.uuid4())
    file = write_chat(home, root, chat, "Hello", T0)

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


def test_sdk_store_tag_with_a_different_offset_is_no_tag(home: Path, root: Path) -> None:
    chat = str(uuid.uuid4())
    write_chat(home, root, chat, "Hello", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        tag = encode_tag(Tag("c", "api", T0)).replace("Z", "+02:00")
        await store.tag_chat(chat, tag)
        found = await make(store, root).list()
        assert [r.id for r in found] == [chat]
        assert found[0].created_at == T0

    run(scenario)


def test_sdk_store_tag_out_of_the_tail_is_written_again(home: Path, root: Path) -> None:
    """The SDK reads the tag only from the last 64 KB of the chat file. The next bind repairs it."""
    chat = str(uuid.uuid4())
    file = write_chat(home, root, chat, "Hello", T0)

    async def scenario() -> None:
        store = SdkChatStore(home)
        catalogue = make(store, root)
        record = await catalogue.create("c", ".", False, "opus", "medium")
        await catalogue.bind(record.id, chat)
        assert [r.id for r in await make(store, root).list()] == [record.id]
        line = {"type": "assistant", "uuid": str(uuid.uuid4()), "sessionId": chat, "cwd": str(root),
                "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 70000}]}}
        with file.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line) + "\n")
        info = await store.get_chat(chat)
        assert info is not None and info.tag is None
        assert [r.id for r in await make(store, root).list()] == [chat]    # a restart now gives the Claude ID
        await catalogue.bind(record.id, chat)
        info = await store.get_chat(chat)
        assert info is not None and decode_tag(info.tag) == Tag("c", record.id, T0, "opus", "medium")
        assert file.read_text(encoding="utf-8").count('{"type":"tag"') == 2

    run(scenario)


def test_sdk_store_fallback_finds_the_session_after_a_restart(home: Path, root: Path) -> None:
    """On real files: the tag is out of the last 64 KB, and the server restarts."""
    chat = str(uuid.uuid4())
    file = write_chat(home, root, chat, "Hello", T0)
    cleared = str(uuid.uuid4())
    write_chat(home, root, cleared, "Old chat", T0)

    def push_out() -> None:
        for chat_id in (chat, cleared):
            line = {"type": "assistant", "uuid": str(uuid.uuid4()), "sessionId": chat_id, "cwd": str(root),
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 70000}]}}
            path = file.parent / f"{chat_id}.jsonl"
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(line) + "\n")

    async def scenario() -> None:
        store = SdkChatStore(home)
        catalogue = make(store, root)
        record = await catalogue.create("voice_code", ".", False, "opus", "medium")
        await catalogue.bind(record.id, cleared)
        await catalogue.set_setting(record.id, "effort", "high")
        await catalogue.bind(record.id, chat)                # /clear: the tag of the old chat is cleared
        push_out()
        info = await store.get_chat(chat)
        assert info is not None and info.tag is None

        later = make(store, root)                            # a restart of the server
        assert {r.id for r in await later.list()} == {chat, cleared}    # GET /sessions is not changed
        found = await later.get(record.id)
        assert found is not None and found.claude_session_id == chat
        assert (found.client, found.created_at, found.effort) == ("voice_code", T0, "high")
        info = await store.get_chat(chat)
        assert info is not None and decode_tag(info.tag) == Tag("voice_code", record.id, T0, "opus", "high")
        assert {r.id for r in await make(store, root).list()} == {record.id, cleared}

    run(scenario)
