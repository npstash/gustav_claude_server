"""Tests of the agent API: the real aiohttp app on 127.0.0.1 with a fake Claude SDK client and a fake session store."""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import shutil
import signal
import threading
import time
import uuid
from collections.abc import Coroutine, Iterator
from datetime import datetime
from pathlib import Path

import aiohttp
import pytest
from maya_creds import CredentialStore
from claude_agent_sdk import Message, SystemMessage

from gustav_claude_server import api as api_module
from gustav_claude_server import app as app_module
from gustav_claude_server import settings
from gustav_claude_server import workspace as workspace_module
from gustav_claude_server.app import LogForwardHandler, serve
from gustav_claude_server.catalogue import ChatInfo, ChatStoreError, SessionTag, Tag, decode_tag, encode_tag
from gustav_claude_server.session import SHELL_PREFIX, claude_env, looks_like_auth_failure
from gustav_claude_server.status import StatusTracker, approval_line, describe_tool
from fake_sdk import text, text_stream, tool
from fake_store import FakeChatStore
from helpers import API_PASSWORD, API_USERNAME, USER, Behaviour, Event, FakeClient, Harness, Reply, answer_with, field, init, result
from gustav_claude_server import logs, messages
from gustav_claude_server.jsontypes import JsonObject, JsonValue


def run[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def own_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The pytest folders are in the real clone. A fake clone lets the tests use a workspace root.
    monkeypatch.setattr(workspace_module, "OWN_CLONE", tmp_path / "server-clone")


@pytest.fixture(autouse=True)
def quiet_logs(tmp_path: Path) -> Iterator[None]:
    # The default of the committed configuration: only ERROR lines go to the agent stream.
    logs.setup({c: "ERROR" for c in settings.COMPONENTS}, tmp_path / "server.log", settings.COMPONENTS)
    yield
    logs.setup({}, None)


def check(name: str, reply: Reply) -> Reply:
    """Check the body of an answer against the schema of the Agent Broker."""
    messages.validate(name, reply[1])
    return reply


def sessions_in(reply: Reply) -> list[JsonObject]:
    items = reply[1]["sessions"]
    if not isinstance(items, list):
        raise AssertionError("sessions is no list")
    return [item for item in items if isinstance(item, dict)]


def chats_in(reply: Reply) -> list[JsonObject]:
    items = reply[1]["chats"]
    if not isinstance(items, list):
        raise AssertionError("chats is no list")
    return [item for item in items if isinstance(item, dict)]


def chat_of(body: JsonValue) -> JsonObject:
    """The current chat of a body Session, or the chat of a chat event."""
    if not isinstance(body, dict) or not isinstance(body["chat"], dict):
        raise AssertionError(f"no chat: {body!r}")
    return body["chat"]


def new_session(workspace: str = "x", user_id: str = USER, **extra: JsonValue) -> JsonObject:
    """The body of POST /sessions with a new chat."""
    return {"model": "opus", "client": "c", "user_id": user_id, "workspace": workspace, **extra}


class FailingStore(FakeChatStore):
    """A session store that fails."""

    async def list_chats(self) -> list[ChatInfo]:
        raise ChatStoreError("the store is broken")


class BrokenStore(FakeChatStore):
    """A session store with an error that the server does not expect."""

    async def list_chats(self) -> list[ChatInfo]:
        raise RuntimeError("not expected")


# --- /status -------------------------------------------------------------------------

def test_status(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            first = check("AgentStatus", await h.call("GET", "/status"))
            sid = await h.create()
            await h.session_stream(sid)
            return first, check("AgentStatus", await h.call("GET", "/status"))

    first, second = run(scenario())
    assert first[0] == 200 and first[1]["open_sessions"] == 0
    assert isinstance(first[1]["uptime_s"], int) and field(first[1], "version")
    assert set(first[1]) == {"uptime_s", "version", "open_sessions"}
    assert second[1]["open_sessions"] == 1


def test_no_tls(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, bool]:
        async with Harness(tmp_path, credential_store) as h:
            plain = await h.call("GET", "/status")
            https_failed = False
            async with aiohttp.ClientSession() as http:
                try:
                    async with http.get(h.url.replace("http:", "https:") + "/status", ssl=False):
                        pass
                except aiohttp.ClientError:
                    https_failed = True
            return plain, https_failed

    plain, https_failed = run(scenario())
    assert plain[0] == 200
    assert https_failed


def basic(username: str, password: str) -> dict[str, str]:
    """The Authorization header of HTTP basic authentication."""
    value = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {value}"}


@pytest.mark.parametrize("headers", [{}, basic(API_USERNAME, "wrong"), basic("wrong", API_PASSWORD),
                                     {"Authorization": "Bearer x"}, {"Authorization": "Basic %%%"},
                                     {"Authorization": "Basic \u00e9"}])
def test_request_without_the_login_gets_401(tmp_path: Path, credential_store: CredentialStore,
                                             headers: dict[str, str]) -> None:
    async def scenario() -> list[tuple[int, str, JsonObject]]:
        async with Harness(tmp_path, credential_store) as h:
            answers: list[tuple[int, str, JsonObject]] = []
            async with aiohttp.ClientSession(headers=headers) as http:
                for method, path in (("GET", "/status"), ("GET", "/sessions/x/events"), ("POST", "/sessions")):
                    async with http.request(method, h.address + path, json={}) as resp:
                        answers.append((resp.status, resp.headers.get("WWW-Authenticate", ""), await resp.json()))
            return answers

    for status, challenge, body in run(scenario()):
        assert status == 401 and challenge.startswith("Basic ")
        assert check("ErrorResponse", (status, body))[1]["error"] == "unauthorized"


def test_request_with_the_login_is_served(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> int:
        async with Harness(tmp_path, credential_store) as h:
            async with aiohttp.ClientSession(headers=basic(API_USERNAME, API_PASSWORD)) as http:
                async with http.get(h.address + "/status") as resp:
                    return resp.status

    assert run(scenario()) == 200


# --- sessions ---------------------------------------------------------------------------

def test_create_get_list_session(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, Reply, Reply, Reply, Path]:
        async with Harness(tmp_path, credential_store) as h:
            created = check("Session", await h.call("POST", "/sessions", {"model": "opus", "client": "voice_code",
                                                                            "user_id": USER, "workspace": "x", "force": True}))
            other = check("Session", await h.call("POST", "/sessions", new_session("y", "bob", client="web", force=True)))
            one = check("Session", await h.call("GET", f"/sessions/{field(created[1], 'id')}"))
            listed = check("SessionList", await h.call("GET", "/sessions"))
            return created, other, one, listed, h.root

    created, other, one, listed, root = run(scenario())
    assert created[0] == 201 and other[0] == 201 and one[0] == 200
    body = created[1]
    uuid.UUID(field(body, "id"))
    assert body["agent"] == "claude" and body["client"] == "voice_code" and body["user_id"] == USER
    assert body["state"] == "idle" and body["tools"] == {"allow": None, "deny": []}
    chat = chat_of(body)
    uuid.UUID(field(chat, "id"))
    assert chat["id"] != body["id"] and chat["session"] == body["id"] and chat["user_id"] == USER
    assert chat["workspace"] == "x" and chat["workspace_path"] == str((root / USER / "x").resolve())
    assert (chat["model"], chat["effort"], chat["title"]) == ("opus", "medium", None)
    assert (root / USER / "x").is_dir()                  # force made the user root and the folder
    assert other[1]["user_id"] == "bob" and chat_of(other[1])["workspace_path"] == str((root / "bob" / "y").resolve())
    assert one[1] == body
    assert {item["id"] for item in sessions_in(listed)} == {body["id"], other[1]["id"]}


def test_create_without_force_and_errors(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> dict[str, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            (h.tmp / "elsewhere").mkdir()
            user_root = h.root / USER
            (user_root / "have").mkdir(parents=True)
            (user_root / "link").symlink_to(h.tmp / "elsewhere")
            (h.root / "linked").symlink_to(h.tmp / "elsewhere")
            out: dict[str, Reply] = {}
            out["missing"] = await h.call("POST", "/sessions", new_session("nothing"))
            out["force_false"] = await h.call("POST", "/sessions", new_session("nothing", force=False))
            out["no_user_root"] = await h.call("POST", "/sessions", new_session("x", "nobody"))
            out["have"] = await h.call("POST", "/sessions", new_session("./have"))
            out["nested"] = await h.call("POST", "/sessions", new_session("a/b", force=True))
            out["outside"] = await h.call("POST", "/sessions", new_session("../x", force=True))
            out["symlink"] = await h.call("POST", "/sessions", new_session("link"))
            out["user_symlink"] = await h.call("POST", "/sessions", new_session("x", "linked", force=True))
            out["dot"] = await h.call("POST", "/sessions", new_session(".hidden", force=True))
            out["long"] = await h.call("POST", "/sessions", new_session("x" * 256, force=True))
            for name, root_form in (("root", "/"), ("dot_root", "."), ("dot_slash", "./")):
                out[name] = await h.call("POST", "/sessions", new_session(root_form, force=True))
            out["no_client"] = await h.call("POST", "/sessions", {"workspace": "x", "user_id": USER, "model": "opus"})
            out["no_user"] = await h.call("POST", "/sessions", {"workspace": "x", "client": "c", "model": "opus"})
            out["bad_user"] = await h.call("POST", "/sessions", new_session("x", "Anna", force=True))
            out["empty"] = await h.call("POST", "/sessions", new_session(""))
            out["force_type"] = await h.call("POST", "/sessions", new_session("x", force="yes"))
            out["extra"] = await h.call("POST", "/sessions", new_session("x", agent="claude"))
            out["both"] = await h.call("POST", "/sessions", new_session("x", force=True, chat=str(uuid.uuid4())))
            out["not_json"] = await h.call("POST", "/sessions", raw="not json")
            out["no_folder"] = await h.call("GET", "/sessions")
            return out

    out = run(scenario())
    for name in ("missing", "force_false", "no_user_root"):
        assert out[name][0] == 404 and out[name][1]["error"] == "workspace_not_found", name
    assert out["have"][0] == 201 and chat_of(out["have"][1])["workspace"] == "have"
    bad = ("nested", "outside", "symlink", "user_symlink", "dot", "long", "root", "dot_root", "dot_slash", "no_client",
           "no_user", "bad_user", "empty", "force_type", "extra", "both", "not_json")
    for name in bad:
        assert out[name][0] == 400 and out[name][1]["error"] == "bad_request", name
    for name in ("missing", "force_false", "no_user_root", *bad):
        messages.validate("ErrorResponse", out[name][1])
    assert len(sessions_in(out["no_folder"])) == 1       # the session of "have" only


def test_unknown_session_gives_404(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> dict[str, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            sid = str(uuid.uuid4())
            body: JsonValue = {"id": str(uuid.uuid4()), "text": "hi"}
            out: dict[str, Reply] = {}
            out["get"] = await h.call("GET", f"/sessions/{sid}")
            out["delete"] = await h.call("DELETE", f"/sessions/{sid}")
            out["command"] = await h.call("POST", f"/sessions/{sid}/commands", body)
            out["interrupt"] = await h.call("POST", f"/sessions/{sid}/interrupt")
            out["chat"] = await h.call("POST", f"/sessions/{sid}/chat", {"chat": str(uuid.uuid4())})
            out["settings"] = await h.call("PUT", f"/sessions/{sid}/settings", {"model": "opus"})
            stream = await h.stream(f"/sessions/{sid}/events")
            out["stream"] = (stream.status, {})
            return out

    out = run(scenario())
    for name in ("get", "delete", "command", "interrupt", "chat", "settings"):
        assert out[name][0] == 404 and out[name][1]["error"] == "not_found", name
        messages.validate("ErrorResponse", out[name][1])
    assert out["stream"][0] == 404


def test_unknown_paths_and_old_routes_give_404(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> list[Reply]:
        async with Harness(tmp_path, credential_store) as h:
            calls = [("GET", "/nothing"), ("PATCH", "/sessions"), ("DELETE", "/status"), ("PUT", "/sessions/x"),
                     ("POST", "/commands"), ("POST", "/session/start"), ("POST", "/session/stop"),
                     ("POST", "/session/restart"), ("POST", "/server/restart")]
            return [await h.call(method, path, {"id": str(uuid.uuid4()), "text": "hi"}) for method, path in calls]

    for status, body in run(scenario()):
        assert status == 404 and body["error"] == "not_found"
        messages.validate("ErrorResponse", body)


def test_store_failure_gives_503(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, Reply]:
        async with Harness(tmp_path, credential_store, store=FailingStore()) as h:
            return await h.call("GET", "/sessions"), await h.call("GET", "/status")

    listed, status = run(scenario())
    assert listed[0] == 503 and listed[1]["error"] == "agent_unavailable"
    messages.validate("ErrorResponse", listed[1])
    assert status[0] == 200


def test_unexpected_error_gives_500_with_an_error_body(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, Reply]:
        async with Harness(tmp_path, credential_store, store=BrokenStore()) as h:
            return await h.call("GET", "/sessions"), await h.call("GET", "/status")

    listed, status = run(scenario())
    assert listed[0] == 500 and listed[1]["error"] == "agent_unavailable"
    assert "RuntimeError" in field(listed[1], "message")
    messages.validate("ErrorResponse", listed[1])
    assert status[0] == 200                              # the server continues


def test_body_that_is_too_large_gives_400(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> Reply:
        async with Harness(tmp_path, credential_store) as h:
            return await h.call("POST", "/sessions", raw="x" * (1024 ** 2 + 1))

    status, body = run(scenario())
    assert status == 400 and body["error"] == "bad_request"
    messages.validate("ErrorResponse", body)


def test_chats_of_the_store(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[str, str, Reply, Reply, Reply, Reply, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            root = h.root.resolve()
            for folder in (root / USER / "x", root / USER / "y"):
                folder.mkdir(parents=True)
            plain = h.store.add(root / USER / "x", title="from the store")       # a chat of another tool
            free = h.store.add(root / USER / "y", tag=encode_tag(Tag("sonnet", "high")))
            h.store.add(root / "bob" / "x")                       # a chat of another user
            h.store.add(root / "x", tag=encode_tag(Tag("opus", "low", SessionTag("old", "c"))))   # not of a user
            h.store.add(root)                                     # the workspace root
            h.store.add(root / USER)                              # the user root
            h.store.add(h.tmp / "outside")                        # not under the root
            listed = check("ChatList", await h.call("GET", f"/chats?user_id={USER}"))
            sessions = check("SessionList", await h.call("GET", "/sessions"))
            created = check("Session", await h.call("POST", "/sessions", {"client": "c", "user_id": USER, "chat": plain}))
            foreign = await h.call("POST", "/sessions", {"client": "c", "user_id": "bob", "chat": plain})
            again = check("ChatList", await h.call("GET", f"/chats?user_id={USER}"))
            return plain, free, listed, sessions, created, foreign, again

    plain, free, listed, sessions, created, foreign, again = run(scenario())
    chats = {chat["id"]: chat for chat in chats_in(listed)}
    assert set(chats) == {plain, free}
    assert chats[plain]["title"] == "from the store" and chats[plain]["session"] is None
    assert (chats[plain]["model"], chats[plain]["effort"]) == ("opus", "medium")     # no tag: the defaults
    assert (chats[free]["model"], chats[free]["effort"], chats[free]["workspace"]) == ("sonnet", "high", "y")
    assert sessions_in(sessions) == []                    # a chat of an earlier version is not a session
    assert created[0] == 201 and chat_of(created[1])["id"] == plain and chat_of(created[1])["session"] == created[1]["id"]
    assert foreign[0] == 404 and foreign[1]["error"] == "not_found"
    assert {chat["id"]: chat["session"] for chat in chats_in(again)} == {plain: created[1]["id"], free: None}


def test_first_command_writes_the_tag(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[str, list[tuple[str, str]]]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create("x", client="voice_code")
            stream = await h.session_stream(sid)
            await h.command(sid, "work")
            await stream.wait_for(lambda e: e[0] == "reply")
            await asyncio.sleep(0.1)
            return sid, list(h.store.tags_written)

    sid, tags = run(scenario())
    assert len(tags) == 1
    assert decode_tag(tags[0][1]) == Tag("opus", "medium", SessionTag(sid, "voice_code"))


def test_delete_session(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, Reply, Reply, list[str], list[str], bool, JsonValue, Tag | None, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            await h.command(sid, "work")
            await stream.wait_for(lambda e: e[0] == "reply")
            await asyncio.sleep(0.1)
            chats_before = list(h.store.chats)
            deleted = await h.call("DELETE", f"/sessions/{sid}")
            await stream.wait_end()
            again = await h.call("GET", f"/sessions/{sid}")
            second = await h.call("DELETE", f"/sessions/{sid}")
            client = h.behaviour.clients[-1]
            open_sessions = check("AgentStatus", await h.call("GET", "/status"))[1]["open_sessions"]
            listed = check("ChatList", await h.call("GET", f"/chats?user_id={USER}"))
            return (deleted, again, second, chats_before, list(h.store.chats), client.disconnected, open_sessions,
                    decode_tag(h.store.chats[client.session_id].tag), listed)

    deleted, again, second, before, after, disconnected, open_sessions, tag, listed = run(scenario())
    assert deleted == (204, {})
    assert again[0] == 404 and second[0] == 404
    assert len(before) == 1 and after == before          # the chat stays
    assert tag == Tag("opus", "medium")                   # with no session
    assert [(chat["id"], chat["session"]) for chat in chats_in(listed)] == [(before[0], None)]
    assert disconnected and open_sessions == 0


def test_chat_select_through_the_api(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> dict[str, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            sid, other = await h.create(), await h.create("z")
            first = chat_of((await h.call("GET", f"/sessions/{sid}"))[1])["id"]
            taken = chat_of((await h.call("GET", f"/sessions/{other}"))[1])["id"]
            stream = await h.session_stream(sid)
            out: dict[str, Reply] = {}
            out["new"] = check("Session", await h.call("POST", f"/sessions/{sid}/chat", {
                "workspace": "y", "model": "sonnet", "force": True}))
            event = await stream.wait_for(lambda e: e[0] == "chat")
            out["event"] = (0, event[1])
            out["chats"] = check("ChatList", await h.call("GET", f"/chats?user_id={USER}"))
            out["old"] = check("Session", await h.call("POST", f"/sessions/{sid}/chat", {"chat": first}))
            out["same"] = check("Session", await h.call("POST", f"/sessions/{sid}/chat", {"chat": first}))
            out["in_use"] = await h.call("POST", f"/sessions/{sid}/chat", {"chat": taken})
            out["unknown"] = await h.call("POST", f"/sessions/{sid}/chat", {"chat": str(uuid.uuid4())})
            bob = check("Session", await h.call("POST", "/sessions", new_session("x", "bob", force=True)))
            out["foreign"] = await h.call("POST", f"/sessions/{sid}/chat", {"chat": chat_of(bob[1])["id"]})
            out["missing"] = await h.call("POST", f"/sessions/{sid}/chat", {"workspace": "nothing", "model": "opus"})
            out["bad_model"] = await h.call("POST", f"/sessions/{sid}/chat", {"workspace": "y", "model": "gpt"})
            out["both"] = await h.call("POST", f"/sessions/{sid}/chat", {"chat": first, "workspace": "y",
                                                                         "model": "opus"})
            out["root"] = await h.call("POST", f"/sessions/{sid}/chat", {"workspace": "/", "model": "opus"})
            out["empty"] = await h.call("POST", f"/sessions/{sid}/chat", {})
            out["events"] = (0, {"names": [name for name, _ in stream.events]})
            return out

    out = run(scenario())
    new = chat_of(out["new"][1])
    assert out["new"][0] == 200 and new["workspace"] == "y" and new["model"] == "sonnet" and new["effort"] == "medium"
    assert new["session"] == out["new"][1]["id"]
    assert out["event"][1]["session"] == out["new"][1]["id"] and chat_of(out["event"][1]) == new
    first = chat_of(out["old"][1])["id"]
    assert {chat["id"]: chat["session"] for chat in chats_in(out["chats"])}[first] is None
    assert out["same"][0] == 200 and chat_of(out["same"][1])["id"] == first
    assert out["events"][1]["names"] == ["state", "chat", "chat"]     # the same chat again: no event
    assert out["foreign"] == out["unknown"]                # one answer: the chat of another user is not found
    expected = {"in_use": (409, "chat_in_use"), "unknown": (404, "not_found"), "missing": (404, "workspace_not_found"),
                "bad_model": (400, "invalid_setting"), "both": (400, "bad_request"), "root": (400, "bad_request"),
                "empty": (400, "bad_request")}
    for name, (status, error) in expected.items():
        assert (out[name][0], out[name][1]["error"]) == (status, error), name
        messages.validate("ErrorResponse", out[name][1])


def test_chat_select_is_busy_while_a_command_runs(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    behaviour.answer = lambda client, prompt: [init(client.session_id)]       # no result: the command runs

    async def scenario() -> Reply:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            await h.command(sid, "long")
            return await h.call("POST", f"/sessions/{sid}/chat", {"workspace": "y", "model": "opus", "force": True})

    status, body = run(scenario())
    assert status == 409 and body["error"] == "busy"


def test_workspace_list_and_user_deletion_through_the_api(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> dict[str, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            out: dict[str, Reply] = {}
            await h.create("b")
            await h.create("a")
            out["listed"] = check("WorkspaceList", await h.call("GET", f"/workspaces?user_id={USER}"))
            out["no_user"] = await h.call("GET", "/workspaces")
            out["bad_user"] = await h.call("DELETE", "/users/Anna")
            h.store.delete_error = ChatStoreError("disk")
            out["failed"] = await h.call("DELETE", f"/users/{USER}")
            h.store.delete_error = None
            out["deleted"] = await h.call("DELETE", f"/users/{USER}")
            out["again"] = await h.call("DELETE", f"/users/{USER}")
            out["empty"] = await h.call("GET", f"/workspaces?user_id={USER}")
            shutil.rmtree(h.root)
            h.root.write_text("no folder", encoding="utf-8")
            out["no_root"] = await h.call("DELETE", f"/users/{USER}")
            return out

    out = run(scenario())
    assert out["listed"] == (200, {"workspaces": ["a", "b"]}) and out["empty"] == (200, {"workspaces": []})
    for name in ("no_user", "bad_user"):
        assert out[name][0] == 400 and out[name][1]["error"] == "bad_request", name
    assert out["failed"][0] == 503 and out["failed"][1]["error"] == "agent_unavailable"
    assert out["deleted"] == (204, {}) and out["again"] == (204, {})
    assert out["no_root"][0] == 503 and out["no_root"][1]["error"] == "agent_unavailable"


def test_chat_list_and_delete_through_the_api(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> dict[str, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            chat = chat_of((await h.call("GET", f"/sessions/{sid}"))[1])["id"]
            out: dict[str, Reply] = {}
            for name, query in (("no_user", ""), ("empty_user", "?user_id="), ("bad_user", "?user_id=An%20na")):
                out[name] = await h.call("GET", f"/chats{query}")
            out["other_user"] = check("ChatList", await h.call("GET", "/chats?user_id=bob"))
            out["in_use"] = await h.call("DELETE", f"/chats/{chat}")
            await h.call("DELETE", f"/sessions/{sid}")
            out["deleted"] = await h.call("DELETE", f"/chats/{chat}")
            out["again"] = await h.call("DELETE", f"/chats/{chat}")
            out["listed"] = check("ChatList", await h.call("GET", f"/chats?user_id={USER}"))
            return out

    out = run(scenario())
    for name in ("no_user", "empty_user", "bad_user"):
        assert out[name][0] == 400 and out[name][1]["error"] == "bad_request", name
    assert out["other_user"] == (200, {"chats": []})
    assert out["in_use"][0] == 409 and out["in_use"][1]["error"] == "chat_in_use"
    assert out["deleted"] == (204, {})
    assert out["again"][0] == 404 and out["again"][1]["error"] == "not_found"
    assert out["listed"] == (200, {"chats": []})


# --- commands -----------------------------------------------------------------------------

def test_voice_command_gives_status_and_reply(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[list[Event], str, str, FakeClient, Path]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            cid, status, body = await h.command(sid, "fix the config file")
            assert status == 202 and body == {"id": cid, "status": "accepted"}
            messages.validate("CommandAccepted", body)
            reply = await stream.wait_for(lambda e: e[0] == "reply")
            await stream.wait_for(lambda e: e == ("state", {"session": sid, "state": "idle"}),
                                  start=stream.events.index(reply))
            return list(stream.events), cid, sid, h.behaviour.clients[-1], h.root.resolve()

    events, cid, sid, client, root = run(scenario())
    assert events[0] == ("state", {"session": sid, "state": "idle"})
    assert [e[1]["text"] for e in events if e[0] == "status"] == ["thinking", "editing config.yaml"]
    assert all(e[1]["language"] == "en" for e in events if e[0] == "status")
    assert ("reply", {"session": sid, "command_id": cid, "message": "All good. The file is fixed."}) in events
    assert ("state", {"session": sid, "state": "working"}) in events
    assert all("agent" not in body for _, body in events)
    assert client.prompts == ["[Voice mode] This command was spoken. The reply will be spoken."
                              "\n\nfix the config file"]
    assert client.options.permission_mode == "auto" and client.options.cwd == str(root / USER / "x")
    assert client.options.disallowed_tools == ["AskUserQuestion"]
    assert client.options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token"


def test_text_of_the_response_gives_no_status(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    comment = "Now I look at the address of the clone"
    answer_text = "Git works here. The clone's remote address is correct."

    def answer(client: FakeClient, prompt: str) -> list[Message]:
        sid = client.session_id
        return [init(sid), *text_stream(sid, comment), text(sid, comment), tool(sid, "Bash", {"command": "git remote"}),
                *text_stream(sid, answer_text), text(sid, answer_text), result(sid, answer_text)]

    behaviour.answer = answer

    async def scenario() -> list[tuple[str, JsonObject]]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            await h.command(sid, "does git work")
            await stream.wait_for(lambda e: e[0] == "reply")
            return list(stream.events)

    events = run(scenario())
    assert [body["text"] for name, body in events if name == "status"] == ["running a command"]
    assert [body["message"] for name, body in events if name == "reply"] == [answer_text]


def test_api_retries_give_retry_status(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()

    def answer(client: FakeClient, prompt: str) -> list[Message]:
        sid = client.session_id
        retry: JsonObject = {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10,
                             "retry_delay_ms": 2000, "error_status": 529, "error": "overloaded"}
        no_delay: JsonObject = {"type": "system", "subtype": "api_retry", "attempt": 2, "max_retries": 10}
        return [init(sid), SystemMessage("api_retry", retry), SystemMessage("api_retry", no_delay),
                result(sid, "done")]
    behaviour.answer = answer

    async def scenario() -> tuple[list[Event], float]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            sent = time.time()
            _, status, _ = await h.command(sid, "fix it")
            assert status == 202
            await stream.wait_for(lambda e: e[0] == "reply")
            return [e for e in stream.events if e[0] == "status"], sent

    statuses, sent = run(scenario())
    for event in statuses:
        messages.validate("AgentApiStatusEvent", event[1])
    first, second = (event[1] for event in statuses)
    assert (first["kind"], first["attempt"], first["text"]) == ("retry", 2, "the API failed, retry 1 of 10")
    at = datetime.fromisoformat(str(first["retry_at"])).timestamp()
    assert sent + 1.5 <= at <= time.time() + 2.5        # now + retry_delay_ms
    assert (second["kind"], second["text"]) == ("activity", "the API failed, retry 2 of 10")   # no delay: no time


def test_text_mode_has_no_prefix_and_the_reply_has_no_language(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    behaviour.answer = answer_with("Zrobione, plik jest już poprawiony.")

    async def scenario() -> tuple[list[str], Event]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            _, status, _ = await h.command(sid, "napraw plik", mode="text")
            assert status == 202
            reply = await stream.wait_for(lambda e: e[0] == "reply")
            return behaviour.clients[-1].prompts, reply

    prompts, reply = run(scenario())
    assert prompts == ["napraw plik"]
    assert "language" not in reply[1]          # the Agent Broker gives the language


def test_command_with_no_mode_is_a_text_command(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[int, list[str]]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            status, _ = await h.call("POST", f"/sessions/{sid}/commands", {"id": str(uuid.uuid4()), "text": "hi"})
            await asyncio.sleep(0.1)
            return status, h.behaviour.clients[-1].prompts

    status, prompts = run(scenario())
    assert status == 202 and prompts == ["hi"]


def test_duplicate_and_busy(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    behaviour.answer = lambda client, prompt: [init(client.session_id)]   # no result yet

    async def scenario() -> tuple[str, Reply, Reply, Reply, Reply, int, Reply]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            cid, _, _ = await h.command(sid, "long work")
            again = await h.command(sid, "long work", command_id=cid)
            other = await h.command(sid, "other work")
            second = await h.create("y")                  # another session is free
            second_command = await h.command(second, "other session work")
            session = check("Session", await h.call("GET", f"/sessions/{sid}"))
            client = behaviour.clients[0]
            client.queue.put_nowait(result(client.session_id, "finished"))
            await stream.wait_for(lambda e: e[0] == "reply")
            await h.idle(sid)
            after = await h.command(sid, "long work", command_id=cid)
            return (cid, (again[1], again[2]), (other[1], other[2]), (second_command[1], second_command[2]),
                    session, len(client.prompts), (after[1], after[2]))

    cid, again, other, second, session, count, after = run(scenario())
    assert again == (202, {"id": cid, "status": "duplicate"})
    assert other[0] == 409 and other[1]["error"] == "busy"
    messages.validate("ErrorResponse", other[1])
    assert second[0] == 202 and second[1]["status"] == "accepted"
    assert session[1]["state"] == "working"
    assert after == (202, {"id": cid, "status": "duplicate"})
    assert count == 1


def test_bad_commands(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> dict[str, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            path = f"/sessions/{sid}/commands"
            good = str(uuid.uuid4())
            out: dict[str, Reply] = {}
            out["bad_id"] = await h.call("POST", path, {"id": "x", "text": "hi"})
            out["empty"] = await h.call("POST", path, {"id": good, "text": ""})
            out["no_text"] = await h.call("POST", path, {"id": good})
            out["mode"] = await h.call("POST", path, {"id": good, "text": "hi", "mode": "shout"})
            out["extra"] = await h.call("POST", path, {"id": good, "text": "hi", "other": 1})
            out["not_json"] = await h.call("POST", path, raw="{")
            out["list"] = await h.call("POST", path, raw="[]")
            out["started"] = (len(h.behaviour.clients), {})
            return out

    out = run(scenario())
    for name in ("bad_id", "empty", "no_text", "mode", "extra", "not_json", "list"):
        assert out[name][0] == 400 and out[name][1]["error"] == "bad_request", name
        messages.validate("ErrorResponse", out[name][1])
    assert out["started"][0] == 0                       # a bad request starts no process


def test_interrupt_without_process_changes_nothing(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, int]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            reply = check("SessionResult", await h.call("POST", f"/sessions/{sid}/interrupt"))
            return reply, len(h.behaviour.clients)

    reply, started = run(scenario())
    assert reply == (200, {"session_state": "idle"})
    assert started == 0                                 # no process starts


def test_interrupt_of_a_running_command(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    behaviour.answer = lambda client, prompt: [init(client.session_id)]

    async def scenario() -> tuple[Reply, bool, Reply]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            await h.command(sid, "long work")
            await stream.wait_for(lambda e: e == ("state", {"session": sid, "state": "working"}))
            reply = check("SessionResult", await h.call("POST", f"/sessions/{sid}/interrupt"))
            await h.idle(sid)
            return reply, behaviour.clients[-1].interrupted, check(
                "Session", await h.call("GET", f"/sessions/{sid}"))

    reply, interrupted, session = run(scenario())
    assert reply[0] == 200 and reply[1]["session_state"] in ("idle", "working")
    assert interrupted
    assert session[1]["state"] == "idle"


def test_process_ends_after_the_close_grace(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[int, int]:
        async with Harness(tmp_path, credential_store, server__session_close_grace_s=1) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            during = (await h.call("GET", "/status"))[1]["open_sessions"]
            await stream.close()
            for _ in range(500):
                if (await h.call("GET", "/status"))[1]["open_sessions"] == 0:
                    break
                await asyncio.sleep(0.01)
            return int(str(during)), int(str((await h.call("GET", "/status"))[1]["open_sessions"]))

    assert run(scenario()) == (1, 0)


# --- session streams --------------------------------------------------------------------------

def test_stream_has_the_state_first_and_each_session_its_own_events(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[str, str, list[Event], list[Event]]:
        async with Harness(tmp_path, credential_store) as h:
            first, second = await h.create("x"), await h.create("y")
            one = await h.session_stream(first)
            two = await h.session_stream(second)
            await h.command(first, "work")
            await one.wait_for(lambda e: e[0] == "reply")
            await asyncio.sleep(0.1)
            return first, second, list(one.events), list(two.events)

    first, second, one, two = run(scenario())
    assert one[0] == ("state", {"session": first, "state": "idle"})
    assert two == [("state", {"session": second, "state": "idle"})]
    assert all(body["session"] == first for _, body in one)


def test_last_reply_replay(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[list[Event], list[Event], str]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            cid, _, _ = await h.command(sid, "no listener")
            for _ in range(500):
                if h.server.hub.last_reply(sid) is not None:
                    break
                await asyncio.sleep(0.01)
            first = await h.session_stream(sid)
            await first.wait_for(lambda e: e[0] == "reply")
            await asyncio.sleep(0.05)
            await first.close()
            second = await h.session_stream(sid)
            await asyncio.sleep(0.1)
            return list(first.events), list(second.events), cid

    first, second, cid = run(scenario())
    assert first[0][0] == "state"
    assert first[1][0] == "reply" and first[1][1]["command_id"] == cid
    assert [name for name, _ in second] == ["state"]    # the first stream got the reply


def test_reply_too_old_is_not_replayed(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> list[Event]:
        async with Harness(tmp_path, credential_store, server__reply_replay_s=0) as h:
            sid = await h.create()
            await h.command(sid, "no listener")
            for _ in range(500):
                if h.server.hub.last_reply(sid) is not None:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.02)
            stream = await h.session_stream(sid)
            await asyncio.sleep(0.1)
            return list(stream.events)

    assert [name for name, _ in run(scenario())] == ["state"]


def test_error_results_make_notices(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    behaviour.answer = lambda client, prompt: [init(client.session_id),
                                               result(client.session_id, "failed", error=True,
                                                      subtype="error_during_execution")]

    async def scenario() -> tuple[Event, str]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            cid, _, _ = await h.command(sid, "work")
            notice = await stream.wait_for(lambda e: e[0] == "notice")
            return notice, cid

    notice, cid = run(scenario())
    assert notice[1]["kind"] == "command_failed" and notice[1]["command_id"] == cid


def test_quiet_stream_stays_open_and_loses_no_event(tmp_path: Path, credential_store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "DISCONNECT_CHECK_S", 0.02)    # many checks of the connection

    async def scenario() -> tuple[list[Event], str, str, bool]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            await asyncio.sleep(0.3)                     # no event: the server only looks at the connection
            open_after_wait = not stream.ended.is_set() and h.server.hub.stream_count(sid) == 1
            cid, _, _ = await h.command(sid, "fix the config file")
            reply = await stream.wait_for(lambda e: e[0] == "reply")
            await stream.wait_for(lambda e: e == ("state", {"session": sid, "state": "idle"}),
                                  start=stream.events.index(reply))
            return list(stream.events), sid, cid, open_after_wait

    events, sid, cid, open_after_wait = run(scenario())
    assert open_after_wait
    assert [name for name, _ in events] == ["state", "state", "status", "status", "reply", "state"]
    assert events[4][1]["command_id"] == cid and all(body["session"] == sid for _, body in events)


def test_stream_of_a_client_that_left_ends(tmp_path: Path, credential_store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "DISCONNECT_CHECK_S", 0.02)

    async def scenario() -> tuple[int, int, int, int]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            hub = h.server.hub
            others = hub.agent_stream_count()            # the stream of the harness
            stream = await h.session_stream(sid)
            agent = await h.stream("/events")
            before = (hub.stream_count(sid), hub.agent_stream_count() - others)
            await stream.close()                         # the client drops the connection; the server writes nothing
            await agent.close()
            for _ in range(300):
                if hub.stream_count(sid) == 0 and hub.agent_stream_count() == others:
                    break
                await asyncio.sleep(0.01)
            return before[0], before[1], hub.stream_count(sid), hub.agent_stream_count() - others

    assert run(scenario()) == (1, 1, 0, 0)


# --- agent stream -----------------------------------------------------------------------------

def test_log_lines_at_the_level_go_to_the_agent_stream(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Event, list[Event], list[str]]:
        async with Harness(tmp_path, credential_store) as h:
            stream = await h.stream("/events")
            logs.set_level("watchdog", "WARNING")
            logs.get("watchdog").info("not sent")
            logs.get("watchdog").warning("sent %d", 1)
            logs.get("watchdog").critical("critical line")
            event = await stream.wait_for(lambda e: e[0] == "log" and e[1]["message"] == "sent 1")
            critical = await stream.wait_for(lambda e: e[0] == "log" and e[1]["message"] == "critical line")
            await asyncio.sleep(0.1)
            return event, [critical], [field(e[1], "message") for e in stream.events if e[0] == "log"]

    event, critical, texts = run(scenario())
    assert event[1]["component"] == "watchdog" and event[1]["level"] == "WARNING" and event[1]["time"]
    assert critical[0][1]["level"] == "ERROR"            # CRITICAL is not a level of the schema
    assert "not sent" not in texts
    assert "session" not in event[1] and "agent" not in event[1]


def test_stop_sends_the_notice_and_ends_each_stream(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[list[Event], list[Event], int, float, list[Exception | None]]:
        async with Harness(tmp_path, credential_store) as h:
            stream = await h.stream("/events")
            sid = await h.create()
            session_stream = await h.session_stream(sid)
            loop = asyncio.get_running_loop()
            start = loop.time()
            stopping = asyncio.create_task(h.stop())
            await stream.wait_end()
            await session_stream.wait_end()
            code = await stopping
            return (list(stream.events), list(session_stream.events), code, loop.time() - start,
                    [stream.error, session_stream.error])

    events, session_events, code, seconds, errors = run(scenario())
    notices = [body for name, body in events if name == "notice"]
    assert notices == [{"kind": "lifecycle", "command_id": None, "text": "Claude server stops.", "language": "en"}]
    assert [name for name, _ in session_events] == ["state"]     # a server-level notice is not in a session stream
    assert code == 0
    assert errors == [None, None]                        # each stream has a normal end; the connection did not break
    assert seconds < 1.5                                 # the stop does not wait for the time limit of the runner


def test_stream_request_during_the_stop_gives_503(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[int, int, Reply]:
        async with Harness(tmp_path, credential_store) as h:
            sid = await h.create()
            h.server.api.close_streams()
            agent = await h.stream("/events")
            session_stream = await h.stream(f"/sessions/{sid}/events")
            return agent.status, session_stream.status, await h.call("GET", "/events")

    agent, session_stream, reply = run(scenario())
    assert agent == 503 and session_stream == 503
    assert reply[1]["error"] == "agent_unavailable"
    messages.validate("ErrorResponse", reply[1])


def test_sigterm_and_sigint_stop_the_server_with_exit_code_0(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario(number: signal.Signals) -> tuple[int, int]:
        h = Harness(tmp_path, credential_store)
        task = asyncio.create_task(serve(h.server))
        for _ in range(500):
            if h.server.port:
                break
            await asyncio.sleep(0.01)
        async with aiohttp.ClientSession() as http:
            async with http.get(h.url + "/status") as resp:
                status = resp.status
        os.kill(os.getpid(), number)
        return status, await asyncio.wait_for(task, 10)

    assert run(scenario(signal.SIGTERM)) == (200, 0)
    assert run(scenario(signal.SIGINT)) == (200, 0)


def test_agent_stream_has_no_session_events(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> list[Event]:
        async with Harness(tmp_path, credential_store) as h:
            stream = await h.stream("/events")
            sid = await h.create()
            await h.command(sid, "work")
            await asyncio.sleep(0.2)
            return list(stream.events)

    assert all(name in ("log", "notice") for name, _ in run(scenario()))


class RecordingAgentEvents:
    """A double of ``hub.AgentEvents``: it keeps the log lines."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str, str, str]] = []
        self.threads: list[int] = []

    def log(self, component: str, level: str, time: str, message: str) -> None:
        self.lines.append((component, level, time, message))
        self.threads.append(threading.get_ident())

    def agent_notice(self, kind: str, text: str, language: str | None = None) -> None:
        raise AssertionError("the log handler sends no notice")

    def close_agent_streams(self) -> None:
        raise AssertionError("the log handler closes no stream")


def log_record(msg: str, level: int = logging.ERROR) -> logging.LogRecord:
    return logging.LogRecord("claude_server.api", level, __file__, 1, msg, None, None)


def test_a_log_record_is_one_line() -> None:
    record = logging.LogRecord("claude_server.api", logging.INFO, __file__, 1, "a reply\nwith two lines", None, None)
    record.component = "api"
    line = logs.formatter().format(record)
    assert "\n" not in line and line.endswith("INFO api a reply\\nwith two lines")


def test_log_forwarding_limit() -> None:
    hub = RecordingAgentEvents()
    now = [100.0]
    loop = asyncio.new_event_loop()
    try:
        handler = LogForwardHandler(hub, loop, limit=2, clock=lambda: now[0])
        handler.setFormatter(logs.formatter())
        for i in range(5):
            handler.emit(log_record(f"line {i}"))
        loop.run_until_complete(asyncio.sleep(0))
        now[0] = 101.0
        handler.emit(log_record("next second", logging.CRITICAL))
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
    handler.emit(log_record("after the loop closed"))    # no error and no line
    assert [line[3] for line in hub.lines] == ["line 0", "line 1", "3 log lines were not sent to the clients (limit)",
                                               "next second"]
    assert [line[1] for line in hub.lines] == ["ERROR", "ERROR", "WARNING", "ERROR"]
    assert all(line[2] for line in hub.lines)            # each line has its time


def test_log_line_of_another_thread_goes_through_the_loop() -> None:
    hub = RecordingAgentEvents()

    async def scenario() -> int:
        handler = LogForwardHandler(hub, asyncio.get_running_loop())
        handler.setFormatter(logs.formatter())
        await asyncio.to_thread(handler.handle, log_record("from a thread", logging.WARNING))
        for _ in range(200):
            if hub.lines:
                break
            await asyncio.sleep(0.01)
        return threading.get_ident()

    loop_thread = run(scenario())
    assert [(line[1], line[3]) for line in hub.lines] == [("WARNING", "from a thread")]
    assert hub.threads == [loop_thread]                  # the hub has no lock: only the loop thread calls it


# --- the workspace root ----------------------------------------------------------

def test_invalid_root_gives_404_and_an_error_log(tmp_path: Path, credential_store: CredentialStore) -> None:
    missing = tmp_path / "no-such-root"

    async def scenario() -> tuple[Reply, Reply, Reply, Reply, list[Event]]:
        async with Harness(tmp_path, credential_store, root=missing) as h:
            late = await h.stream("/events")             # as the Agent Broker: it opens the stream after the start
            created = await h.call("POST", "/sessions", new_session("x", force=True))
            chats = check("ChatList", await h.call("GET", f"/chats?user_id={USER}"))
            assert chats == (200, {"chats": []})
            refused = await late.wait_for(lambda e: e[0] == "log" and e[1]["level"] == "ERROR")
            assert str(missing) in field(refused[1], "message")
            status = check("AgentStatus", await h.call("GET", "/status"))
            conf = check("ConfigValues", await h.call("GET", "/config"))
            listed = check("SessionList", await h.call("GET", "/sessions"))
            lines: list[Event] = []
            while not h.start_log.queue.empty():
                item = h.start_log.queue.get_nowait()
                if item is not None:
                    lines.append(item)
            return created, status, conf, listed, lines

    created, status, conf, listed, lines = run(scenario())
    assert created[0] == 404 and created[1]["error"] == "workspace_not_found"
    assert str(missing) in field(created[1], "message")
    messages.validate("ErrorResponse", created[1])
    assert status[0] == 200 and conf[0] == 200 and listed == (200, {"sessions": []})
    assert not missing.exists()                          # nothing is made
    errors = [body for name, body in lines if name == "log" and body["level"] == "ERROR"]
    assert any(str(missing) in field(body, "message") for body in errors)


def test_root_in_the_clone_of_the_system_gives_404(tmp_path: Path, credential_store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = tmp_path / "clone"
    (clone / "inside").mkdir(parents=True)
    monkeypatch.setattr(workspace_module, "OWN_CLONE", clone)

    async def scenario() -> Reply:
        async with Harness(tmp_path, credential_store, root=clone / "inside") as h:
            return await h.call("POST", "/sessions", new_session("x", force=True))

    status, body = run(scenario())
    assert status == 404 and body["error"] == "workspace_not_found"
    assert "clone of the system" in field(body, "message")


# --- configuration ------------------------------------------------------------------------------

def test_configuration_api(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[dict[str, Reply], int, str]:
        async with Harness(tmp_path, credential_store) as h:
            out: dict[str, Reply] = {}
            out["all"] = check("ConfigValues", await h.call("GET", "/config"))
            out["one"] = check("ConfigValue", await h.call("GET", "/config/watchdog.heartbeat_s"))
            out["level"] = check("ConfigSetResult", await h.call("PUT", "/config/logging.levels.api",
                                                                 {"value": "DEBUG"}))
            out["port"] = check("ConfigSetResult", await h.call("PUT", "/config/listen.port", {"value": 9443}))
            out["root"] = check("ConfigSetResult", await h.call("PUT", "/config/server.workspace_root",
                                                                {"value": "/other"}))
            out["grace"] = check("ConfigSetResult", await h.call("PUT", "/config/server.session_close_grace_s",
                                                                 {"value": 5}))
            out["type"] = await h.call("PUT", "/config/listen.port", {"value": "x"})
            out["range"] = await h.call("PUT", "/config/watchdog.heartbeat_s", {"value": 0})
            out["missing"] = await h.call("PUT", "/config/nothing.here", {"value": 1})
            out["get_missing"] = await h.call("GET", "/config/nothing.here")
            out["no_value"] = await h.call("PUT", "/config/listen.port", {})
            out["not_json"] = await h.call("PUT", "/config/listen.port", raw="x")
            out["after"] = await h.call("GET", "/config/listen.port")
            return out, logging.getLogger("claude_server.api").level, h.config.path.read_text(encoding="utf-8")

    out, level, text_now = run(scenario())
    values = out["all"][1]["values"]
    assert isinstance(values, list)
    keys = [v["key"] for v in values if isinstance(v, dict)]
    assert "server.workspace_root" in keys and "server.session_close_grace_s" in keys
    assert "credentials.secrets.claude_code_token.system" in keys
    assert "credentials.secrets.api_username.system" in keys and "credentials.secrets.api_password.system" in keys
    for removed in ("claude.repo_path", "listen.cert_file", "credentials.vaultkeeper",
                    "credentials.secrets.tls_private_key.system"):
        assert removed not in keys
    assert out["one"] == (200, {"key": "watchdog.heartbeat_s", "value": 60})
    assert not any(str(key).startswith("language.") for key in keys)      # the Agent Broker gives the language
    assert out["level"][1] == {"key": "logging.levels.api", "value": "DEBUG", "applied": "now"}
    assert level == logging.DEBUG
    assert out["port"][1] == {"key": "listen.port", "value": 9443, "applied": "at_restart"}
    assert out["root"][1]["applied"] == "at_restart" and out["grace"][1]["applied"] == "now"
    assert all(out[name][0] == 400 for name in ("type", "range", "no_value", "not_json"))
    assert out["missing"][0] == 404 and out["get_missing"][0] == 404
    assert out["after"][1]["value"] == 9443              # the API shows the saved value
    assert "port: 9443" in text_now and "api: DEBUG" in text_now
    for name in ("type", "range", "missing", "get_missing", "no_value", "not_json"):
        messages.validate("ErrorResponse", out[name][1])


def test_workspace_root_keeps_the_start_value_until_restart(tmp_path: Path, credential_store: CredentialStore) -> None:
    async def scenario() -> tuple[Reply, str]:
        async with Harness(tmp_path, credential_store) as h:
            await h.call("PUT", "/config/server.workspace_root", {"value": (h.tmp / "other").as_posix()})
            return await h.call("POST", "/sessions", new_session("x", force=True)), str(h.root)

    (status, body), root = run(scenario())
    assert status == 201 and field(chat_of(body), "workspace_path").startswith(str(Path(root).resolve()))


def test_default_values_change_no_session(tmp_path: Path, credential_store: CredentialStore) -> None:
    """PUT /config of DEFAULT_MODEL and DEFAULT_EFFORT changes only the lists. Each session keeps its settings."""
    behaviour = Behaviour()
    behaviour.answer = answer_with("ok")

    async def scenario() -> tuple[list[FakeClient], dict[str, str], list[Event], JsonValue, JsonValue]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            first = await h.create("x")
            one = await h.session_stream(first)
            await h.idle(first)
            applied: dict[str, str] = {}
            for key, value in (("claude.default_model", "sonnet"), ("claude.default_effort", "high")):
                status, body = await h.call("PUT", f"/config/{key}", {"value": value})
                assert status == 200, body
                applied[key] = field(body, "applied")
            await asyncio.sleep(0.1)
            second = await h.create("y")
            await h.session_stream(second)
            await h.idle(second)
            _, models = await h.call("GET", "/models")
            _, efforts = await h.call("GET", "/efforts")
            return list(behaviour.clients), applied, [e for e in one.events if e[0] in ("reply", "state")], \
                models, efforts

    clients, applied, events, models, efforts = run(scenario())
    assert applied == {"claude.default_model": "now", "claude.default_effort": "now"}
    assert len(clients) == 2
    assert clients[0].models == [] and clients[0].prompts == []
    assert (clients[0].options.model, clients[0].options.effort) == ("opus", "medium")
    assert (clients[1].options.model, clients[1].options.effort) == ("opus", "high")   # no effort: the default
    assert events == [events[0]]                          # no reply and no state change
    assert isinstance(models, dict) and models["default"] == "sonnet"
    assert models["models"] == [{"id": "opus", "name": "Claude Opus"}, {"id": "sonnet", "name": "Claude Sonnet"},
                                {"id": "haiku", "name": "Claude Haiku"}]
    assert efforts == {"efforts": ["low", "medium", "high", "xhigh", "max"], "default": "high"}


def test_session_settings_and_tools_through_the_api(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    behaviour.answer = answer_with("ok")

    async def scenario() -> dict[str, tuple[int, JsonValue]]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            out: dict[str, tuple[int, JsonValue]] = {}
            out["created"] = await h.call("POST", "/sessions", {
                "client": "scanner", "user_id": USER, "workspace": "web", "force": True, "model": "sonnet", "effort": "low",
                "tools": {"allow": ["WebSearch", "WebFetch"], "deny": []}})
            created = out["created"][1]
            sid = str(created["id"]) if isinstance(created, dict) else ""
            out["changed"] = await h.call("PUT", f"/sessions/{sid}/settings", {"model": "opus"})
            out["bad_model"] = await h.call("POST", "/sessions", new_session("x", force=True, model="gpt"))
            out["instructions"] = await h.call("PUT", f"/sessions/{sid}/settings", {"instructions": "Answer short."})
            out["bad_effort"] = await h.call("PUT", f"/sessions/{sid}/settings", {"effort": "ultracode"})
            out["no_model"] = await h.call("POST", "/sessions", {"client": "c", "user_id": USER, "workspace": "x",
                                                                 "force": True})
            out["unknown"] = await h.call("PUT", f"/sessions/{uuid.uuid4()}/settings", {"model": "opus"})
            return out

    out = run(scenario())
    status, created = out["created"]
    assert status == 201 and isinstance(created, dict)
    assert (chat_of(created)["model"], chat_of(created)["effort"]) == ("sonnet", "low")
    assert created["tools"] == {"allow": ["WebFetch", "WebSearch"], "deny": []}
    status, changed = out["changed"]
    assert status == 200 and (chat_of(changed)["model"], chat_of(changed)["effort"]) == ("opus", "low")
    assert chat_of(changed)["id"] == chat_of(created)["id"]            # the current chat changes
    assert out["instructions"][0] == 200
    for key in ("bad_model", "bad_effort"):
        status, body = out[key]
        assert status == 400 and isinstance(body, dict) and body["error"] == "invalid_setting", key
    assert out["no_model"][0] == 400 and out["unknown"][0] == 404


def test_slash_setting_changes_its_session_only(tmp_path: Path, credential_store: CredentialStore) -> None:
    """/effort typed in a session changes its tag only: not the default and not the other sessions."""
    behaviour = Behaviour()

    def respond(client: FakeClient, prompt: str) -> list[Message]:
        sid = client.session_id
        if prompt.startswith("/effort"):
            return [init(sid), result(sid, f"Set effort level to {prompt.split()[1]} (this session only)")]
        return [init(sid), result(sid, "ok")]

    behaviour.answer = respond

    async def scenario() -> tuple[list[FakeClient], str, JsonValue, Tag | None]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            first, second = await h.create("x"), await h.create("y")
            await h.session_stream(first)
            await h.session_stream(second)
            _, status, body = await h.command(first, "/effort high", mode="text")
            assert status == 202, body
            await h.idle(first)
            await asyncio.sleep(0.2)
            await h.idle(second)
            record = await h.server.catalogue.get(first)
            assert record is not None
            tag = decode_tag(h.store.chats[record.chat.id].tag)
            return list(behaviour.clients), first, h.config.get("claude.default_effort"), tag

    clients, first, effort, tag = run(scenario())
    assert len(clients) == 2
    origin = next(client for client in clients if client.prompts == ["/effort high"])
    other = next(client for client in clients if client is not origin)
    assert other.prompts == [] and other.models == []
    assert effort == "medium"                              # the default does not change
    assert tag == Tag("opus", "high", SessionTag(first, "voice_code"))


def test_slash_commands_have_no_prefix_done_and_unknown(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()

    def respond(client: FakeClient, prompt: str) -> list[Message]:
        sid = client.session_id
        if prompt == "/compact":
            return [init(sid), result(sid, "")]
        if prompt.startswith("/effort"):
            return [init(sid), result(sid, "Set effort level to high (this session only): more work")]
        return [init(sid), result(sid, "Set model to `Sonnet` for this session only")]

    behaviour.answer = respond

    async def scenario() -> tuple[FakeClient, list[JsonObject], JsonValue, JsonValue]:
        async with Harness(tmp_path, credential_store, behaviour) as h:
            sid = await h.create()
            stream = await h.session_stream(sid)
            replies: list[JsonObject] = []
            for text_ in ("/compact", "/claude model sonnet", "/status", "/effort high"):
                start = len(stream.events)
                cid, status, _ = await h.command(sid, text_)
                assert status == 202
                reply = await stream.wait_for(lambda e: e[0] == "reply" and e[1]["command_id"] == cid, start=start)
                await h.idle(sid)
                replies.append(reply[1])
            await asyncio.sleep(0.1)
            return behaviour.clients[-1], replies, h.config.get("claude.default_model"), \
                h.config.get("claude.default_effort")

    client, replies, model, effort = run(scenario())
    assert client.prompts[:3] == ["/compact", "/model sonnet", "/effort high"]      # no voice-mode prefix
    assert client.options.model == "opus" and client.options.effort == "medium"
    assert [r["message"] for r in replies[:3]] == ["Done.", "Set model to `Sonnet` for this session only",
                                                  "Unknown command /status"]
    assert all("language" not in r for r in replies)
    assert model == "opus" and effort == "medium"          # a slash command changes no default


# --- small parts ----------------------------------------------------------------------------------

def test_status_tracker() -> None:
    tracker = StatusTracker()
    assert tracker.stream({"type": "content_block_start", "content_block": {"type": "thinking"}}) == "thinking"
    assert tracker.stream({"type": "content_block_delta",
                           "delta": {"type": "thinking_delta", "thinking": "I will read the file with the notes"}}) is None
    assert tracker.stream({"type": "content_block_stop"}) is None
    assert tracker.stream({"type": "content_block_start", "content_block": {"type": "thinking"}}) is None
    assert tracker.stream({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}) is None
    assert tracker.stream({"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "Partly yes. Whisper is not a chat model"}}) is None
    assert tracker.stream({"type": "content_block_stop"}) is None
    assert tracker.tool("Read", {"file_path": "/a/b/notes.md"}) == "reading notes.md"
    assert tracker.tool("Read", {"file_path": "/a/b/notes.md"}) is None
    assert tracker.retry(2, 10) == "the API failed, retry 2 of 10"
    assert describe_tool("Bash", {"command": "git status --short && echo"}) == "running a command"
    assert describe_tool("mcp__github__create_pr", {}) == "using github"
    assert describe_tool("Grep", {"pattern": "src/**/*.py"}) == "searching files"
    assert describe_tool("Glob", {"pattern": "*.md"}) == "searching files"
    assert approval_line("Edit", {"file_path": "C:\\r\\a.py", "old_string": "x"}) == "Approved: Edit C:\\r\\a.py"


def test_auth_pattern() -> None:
    assert looks_like_auth_failure("Invalid API key · Please run /login")
    assert not looks_like_auth_failure("You've hit your session limit · resets 3:45pm")


def test_claude_env() -> None:
    env = claude_env("tok")
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert env["CLAUDE_CODE_SHELL_PREFIX"] == str(SHELL_PREFIX)
    assert not [key for key in env if key.startswith("GIT_") or key.startswith("GUSTAV_CLAUDE_SERVER_")]


def test_shell_prefix_runs_the_command_without_the_claude_token() -> None:
    import os
    import subprocess

    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "tok", "OTHER_VALUE": "kept"}
    command = 'printenv CLAUDE_CODE_OAUTH_TOKEN || echo "unset"; printenv OTHER_VALUE; [[ 1 == 1 ]] && echo bash'
    result = subprocess.run([str(SHELL_PREFIX), command], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["unset", "kept", "bash"]


def test_committed_configuration_loads() -> None:
    conf = settings.load(local_path=None)
    keys = [key for key, _ in conf.items()]
    assert conf.get_str("claude.voice_mode_prefix") == "[Voice mode]"
    assert conf.get("listen.host") == "0.0.0.0" and conf.get("listen.port") == 38444
    assert conf.get("server.workspace_root") == "~/workspaces" and conf.get("server.session_close_grace_s") == 60
    assert [key for key in keys if key.startswith("credentials.secrets.")] == [
        "credentials.secrets.claude_code_token.system", "credentials.secrets.claude_code_token.key",
        "credentials.secrets.claude_code_token.env", "credentials.secrets.api_username.system",
        "credentials.secrets.api_username.key", "credentials.secrets.api_username.env",
        "credentials.secrets.api_password.system", "credentials.secrets.api_password.key",
        "credentials.secrets.api_password.env"]
    assert conf.get("credentials.vault") == "" and conf.get("credentials.socket") == ""
    assert "listen.cert_file" not in keys and "claude.repo_path" not in keys
    assert settings.applies_at_restart("listen.port") and settings.applies_at_restart("server.workspace_root")
    assert not settings.applies_at_restart("server.reply_replay_s")
    assert not settings.applies_at_restart("server.session_close_grace_s")


def test_slash_parse() -> None:
    from gustav_claude_server.slash import Slash, names, parse

    assert parse("/model opus") == Slash("model", "opus")
    assert parse("  /claude model opus ") == Slash("model", "opus")
    assert parse("/claude /compact keep the plan") == Slash("compact", "keep the plan")
    adr = parse("/create-adr 20261008-073000-00")
    assert adr is not None and adr.text == "/create-adr 20261008-073000-00"
    assert parse("/claude") == Slash("claude", "")
    assert parse("/home/x is broken") is None
    assert parse("fix /model") is None
    assert parse("") is None
    assert names([{"name": "clear", "aliases": ["reset"]}, "model", {"x": 1}]) == {"clear", "reset", "model"}


def test_no_tls_left_in_the_component() -> None:
    root = Path(__file__).resolve().parent.parent
    words = ("certtool", "tls_private_key", "CLAUDE_REPO", "ssl_context")
    found = [f"{path.name}: {word}" for path in sorted((root / "src").rglob("*.py"))
             for word in words if word in path.read_text(encoding="utf-8")]
    assert found == []


# --- start without the broker schema ---------------------------------------------

def test_missing_broker_schema_ends_the_start_with_exit_code_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> JsonObject:
        raise messages.SchemaNotFoundError("the schema file is missing")

    log_file = tmp_path / "start.log"
    monkeypatch.setattr(settings, "LOG_FILE", log_file)
    monkeypatch.setattr(messages, "schema", missing)
    try:
        assert app_module.main() == 1
        text = log_file.read_text(encoding="utf-8")
    finally:
        logs.setup({}, None)
    assert "ERROR" in text and "the schema file is missing" in text


def test_claude_code_does_not_get_the_api_login(tmp_path: Path, credential_store: CredentialStore) -> None:
    env = Harness(tmp_path, credential_store).server._claude_env()
    assert API_PASSWORD not in env.values() and API_USERNAME not in env.values()
    assert not any("API_USERNAME" in key or "API_PASSWORD" in key for key in env)
