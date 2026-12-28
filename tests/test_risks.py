"""Reproduction tests of the open risks of the sessions.

Each test asserts the correct behaviour. It fails today, thus it has ``xfail(strict=True)``. After a fix, the test passes and the strict mark fails the run. Then remove the mark.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from gustav_claude_server import workspace as workspace_module
from gustav_claude_server.catalogue import Catalogue, ChatStoreError, NewChat, decode_tag

from fake_store import T0, FakeChatStore
from test_session import USER, Rig, run, settle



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


def make(store: FakeChatStore, root: Path) -> Catalogue:
    return Catalogue(store, root, now=lambda: T0)


@pytest.mark.xfail(strict=True, reason="risk: a lookup without a binding reads whole chat files")
def test_lookup_without_a_binding_reads_no_whole_file(root: Path) -> None:
    """Look up a session ID that no tag names."""
    store = FakeChatStore()
    store.add(root / USER / "x")
    store.add(root / USER / "y")

    async def scenario() -> None:
        assert await make(store, root).get(str(uuid.uuid4())) is None
        assert store.file_reads == []

    run(scenario)


@pytest.mark.xfail(strict=True, reason="risk: an old chat with a failed tag change brings a deleted session back")
def test_deleted_session_stays_deleted_after_a_failed_tag_change(root: Path) -> None:
    store = FakeChatStore()

    async def scenario() -> None:
        first_run = make(store, root)
        record = await first_run.create(client="c", user_id=USER, chat=NewChat(workspace="x", model="opus",
                                                                            effort="medium", force=True))
        old = record.chat.id
        store.add(root / USER / "x", chat_id=old)
        await first_run.bind(session_id=record.id, claude_session_id=old)
        new = store.add(root / USER / "x")
        store.tag_errors[old] = ChatStoreError("busy")
        await first_run.bind(session_id=record.id, claude_session_id=new)    # /clear: the old tag stays
        del store.tag_errors[old]
        store.push_out_tag(old)                             # the tag leaves the 64 KB tail of the old chat
        assert await make(store, root).delete(record.id)    # after a restart
        assert await make(store, root).get(record.id) is None   # after another restart

    run(scenario)


def test_new_session_keeps_the_default_model_of_its_creation(root: Path) -> None:
    """A fixed risk: a session has its own model and effort from its creation; a new default does not change it."""
    async def scenario() -> None:
        rig = Rig(root)
        sid = await rig.create()
        await rig.command(sid, "first")
        tag = decode_tag(rig.store.chats[rig.clients[0].session_id].tag)
        assert tag is not None and (tag.model, tag.effort) == ("opus", "medium")
        await rig.timer.advance(61)                          # the grace ends the process
        assert rig.sessions.open_sessions() == 0
        rig.config["claude.default_model"], rig.config["claude.default_effort"] = "sonnet", "high"
        await rig.command(sid, "second")
        await settle()
        assert len(rig.clients) == 2
        assert (rig.clients[1].options.model, rig.clients[1].options.effort) == ("opus", "medium")
        await rig.sessions.shutdown()

    run(scenario)
