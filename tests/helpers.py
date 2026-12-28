"""A test server: the real aiohttp app on 127.0.0.1 with a fake Claude SDK client and a fake session store."""
from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path

import aiohttp
from claude_agent_sdk import Message
from maya_creds import CredentialStore, FakeSecret

from gustav_claude_server import messages, settings
from gustav_claude_server.app import Server
from gustav_claude_server.hub import Subscriber
from fake_sdk import Behaviour, FakeClient, init, result, text, tool  # noqa: F401 - names of the tests
from gustav_claude_server.jsontypes import JsonObject, JsonValue
from gustav_claude_server.settings import Credentials, SecretName, SecretRef
from doubles import read_events
from fake_store import FakeChatStore

CONFIG = """\
listen:
  host: 127.0.0.1
  port: 0
server:
  reply_replay_s: 600
  workspace_root: "{root}"
  session_close_grace_s: 60
claude:
  permission_mode: auto
  models: [opus, sonnet, haiku]
  default_model: opus
  default_effort: medium
  voice_mode_prefix: "[Voice mode] This command was spoken. The reply will be spoken."
  silence_restart_s: 3600
  background_task_limit_s: 28800
  max_buffer_mb: 64
watchdog:
  heartbeat_s: 60
  claude_restart_backoff_s: [0.01, 0.01, 0.01]
  claude_max_restarts: 3
logging:
  levels:
    api: INFO
    claude_session: INFO
    watchdog: INFO
credentials:
  vault: vault-example
  socket: ""
  secrets:
    claude_code_token: {{system: "Example Claude 01", key: token, env: GUSTAV_CLAUDE_SERVER_CLAUDE_CODE_TOKEN}}
    api_username: {{system: "Example API 01", key: username, env: GUSTAV_CLAUDE_SERVER_API_USERNAME}}
    api_password: {{system: "Example API 01", key: password, env: GUSTAV_CLAUDE_SERVER_API_PASSWORD}}
integrations:
  github: {{system: "", key: token, commit_name: "", commit_email: ""}}
"""

# The secrets of the tests. The system names are invented. The fake credential store stands for the credential daemon.
CREDENTIALS = Credentials(vault="vault-example", socket="", secrets={
    SecretName.CLAUDE_CODE_TOKEN: SecretRef(system="Example Claude 01", key="token",
                                            env="GUSTAV_CLAUDE_SERVER_CLAUDE_CODE_TOKEN"),
    SecretName.API_USERNAME: SecretRef(system="Example API 01", key="username", env="GUSTAV_CLAUDE_SERVER_API_USERNAME"),
    SecretName.API_PASSWORD: SecretRef(system="Example API 01", key="password", env="GUSTAV_CLAUDE_SERVER_API_PASSWORD"),
})
TOKEN = "oauth-token"
API_USERNAME = "broker"
API_PASSWORD = "api-password"
USER = "anna"           # the user of the sessions of the tests
FAKE_SECRETS = [
    FakeSecret(vault=CREDENTIALS.vault, system=CREDENTIALS.secrets[name].system, key=CREDENTIALS.secrets[name].key,
               value=value)
    for name, value in ((SecretName.CLAUDE_CODE_TOKEN, TOKEN), (SecretName.API_USERNAME, API_USERNAME),
                        (SecretName.API_PASSWORD, API_PASSWORD))
]

Event = tuple[str, JsonObject]        # an event of a stream: (type, body)
Reply = tuple[int, JsonObject]        # an answer of the API: (status, body); {} for an empty body


def field(body: JsonObject, key: str) -> str:
    """A text field of a message body."""
    value = body[key]
    if not isinstance(value, str):
        raise AssertionError(f"{key} is no string")
    return value


class Stream:
    """A client of a stream (SSE). Each event is checked against the schema of the Agent Broker."""

    def __init__(self, harness: Harness, path: str):
        self.harness = harness
        self.path = path
        self.events: list[Event] = []
        self.status = 0
        self.ended = asyncio.Event()
        self.error: Exception | None = None     # set when the stream broke; None after a normal end
        self._task: asyncio.Task[None] | None = None

    async def open(self) -> Stream:
        ready = asyncio.Event()

        async def reader() -> None:
            http = self.harness.http
            if http is None:
                raise AssertionError("the harness is not started")
            try:
                async with http.get(self.harness.url + self.path, timeout=aiohttp.ClientTimeout(total=None)) as resp:
                    self.status = resp.status
                    ready.set()
                    if resp.status != 200:
                        return
                    async for name, body in read_events(resp.content):
                        if not isinstance(body, dict):
                            raise AssertionError(f"the event {name} has no object")
                        messages.validate_event(name, body)
                        self.events.append((name, body))
            except (aiohttp.ClientError, OSError) as exc:
                self.error = exc
            finally:
                ready.set()
                self.ended.set()

        self._task = asyncio.create_task(reader())
        await asyncio.wait_for(ready.wait(), 5)
        return self

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def wait_for(self, check: Callable[[Event], bool], timeout: float = 5.0, start: int = 0) -> Event:
        for _ in range(int(timeout / 0.01)):
            for event in self.events[start:]:
                if check(event):
                    return event
            await asyncio.sleep(0.01)
        raise AssertionError(f"no matching event; events: {self.events}")

    async def wait_end(self, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self.ended.wait(), timeout)

    def kinds(self) -> list[str]:
        return [name for name, _ in self.events]


class Harness:
    """A running server with a fake Claude, a fake session store, a temporary workspace root and an HTTP client.

    ``secrets`` is the credential store of the test process. ``root`` is the workspace root. A test that gives
    ``None`` gets a folder in ``tmp_path``.
    ``config_changes`` use ``__`` for ``.`` in a key.
    """

    def __init__(self, tmp_path: Path, secrets: CredentialStore, behaviour: Behaviour | None = None,
                 root: Path | None = None, store: FakeChatStore | None = None, **config_changes: JsonValue):
        self.tmp = tmp_path
        (tmp_path / ".git").mkdir(exist_ok=True)     # the pytest folders are in a submodule: a git folder ends the search
        self.root = root if root is not None else tmp_path / "workspaces"
        if root is None:
            self.root.mkdir(exist_ok=True)
        self.behaviour = behaviour or Behaviour()
        self.store = store if store is not None else FakeChatStore()
        self.behaviour.on_connect = self._chat_file
        conf_file = tmp_path / "config.yaml"
        conf_file.write_text(CONFIG.format(root=self.root.as_posix()), encoding="utf-8")
        self.config = settings.load(conf_file, None)
        for key, value in config_changes.items():
            self.config.set(key.replace("__", "."), value)
        self.server = Server(self.config, secrets, self.store,
                             client_factory=lambda options: FakeClient(options, self.behaviour))
        # An agent stream from before the start: it gets the log lines of the start.
        self.start_log: Subscriber = self.server.hub.subscribe_agent()
        self._task: asyncio.Task[int] | None = None
        self._streams: list[Stream] = []
        self.http: aiohttp.ClientSession | None = None
        self.exit_code: int | None = None

    def _chat_file(self, client: FakeClient) -> None:
        """Claude Code writes the chat file of its session."""
        if client.session_id not in self.store.chats:
            self.store.add(str(client.options.cwd), chat_id=client.session_id, tag=None)

    @property
    def url(self) -> str:
        """The address of the server with the API login: aiohttp gives it with HTTP basic authentication."""
        return f"http://{API_USERNAME}:{API_PASSWORD}@127.0.0.1:{self.server.port}"

    @property
    def address(self) -> str:
        """The address of the server without a login."""
        return f"http://127.0.0.1:{self.server.port}"

    async def __aenter__(self) -> Harness:
        self._task = asyncio.create_task(self.server.run())
        for _ in range(500):
            if self.server.port:
                break
            await asyncio.sleep(0.01)
        self.http = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *exc: object) -> None:
        for stream in self._streams:
            await stream.close()
        if self.http:
            await self.http.close()
        if self._task is not None:
            self.server.request_exit(0)
            self.exit_code = await asyncio.wait_for(self._task, 10)

    async def stop(self) -> int:
        """Stop the server. Give its exit code."""
        if self._task is None:
            raise AssertionError("the server is not started")
        self.server.request_exit(0)
        self.exit_code = await asyncio.wait_for(self._task, 10)
        return self.exit_code

    async def stream(self, path: str) -> Stream:
        stream = await Stream(self, path).open()
        self._streams.append(stream)
        return stream

    async def session_stream(self, session_id: str) -> Stream:
        stream = await self.stream(f"/sessions/{session_id}/events")
        if stream.status == 200:
            await stream.wait_for(lambda e: e[0] == "state")
        return stream

    async def call(self, method: str, path: str, body: JsonValue = None, raw: str | None = None) -> Reply:
        if self.http is None:
            raise AssertionError("the harness is not started")
        data = raw if raw is not None else (None if body is None else json.dumps(body))
        async with self.http.request(method, self.url + path, data=data) as resp:
            content = await resp.read()
            if not content:
                return resp.status, {}
            answer = json.loads(content)
            if not isinstance(answer, dict):
                raise AssertionError(f"the answer is no object: {answer!r}")
            return resp.status, answer

    async def create(self, workspace: str = "x", client: str = "voice_code", force: bool = True,
                     user_id: str = USER) -> str:
        status, body = await self.call("POST", "/sessions", {"model": "opus", "client": client, "user_id": user_id,
                                                             "workspace": workspace, "force": force})
        if status != 201:
            raise AssertionError(f"create gave {status}: {body}")
        return field(body, "id")

    async def command(self, session_id: str, text_value: str, mode: str = "voice",
                      command_id: str | None = None) -> tuple[str, int, JsonObject]:
        command_id = command_id or str(uuid.uuid4())
        status, body = await self.call("POST", f"/sessions/{session_id}/commands",
                                       {"id": command_id, "text": text_value, "mode": mode})
        return command_id, status, body

    async def idle(self, session_id: str) -> None:
        for _ in range(500):
            if self.server.sessions.state(session_id) == "idle":
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the session did not become idle")


def answer_with(*texts: str) -> Callable[[FakeClient, str], list[Message]]:
    """A behaviour that answers each prompt with the next text (the last text repeats)."""
    remaining = list(texts)

    def answer(client: FakeClient, prompt: str) -> list[Message]:
        value = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return [init(client.session_id), result(client.session_id, value)]
    return answer


__all__ = ["Behaviour", "FakeClient", "Harness", "Stream", "Event", "Reply", "USER", "field", "init", "result",
           "text", "tool", "answer_with"]
