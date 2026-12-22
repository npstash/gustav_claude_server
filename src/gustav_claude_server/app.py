"""Start the Claude server. Exit code 0 stops the launcher. Another code restarts it after 10 seconds.

The server has no route that restarts it. The Agent Broker restarts the container.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from aiohttp import web
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from maya_creds import CredentialStore, CredentialStoreError, CredentialStoreFactory

from . import config as cfg
from . import logs, messages, sysinfo
from .config import as_str
from .jsontypes import JsonValue

from . import settings
from .api import Api, ApiLogin
from .catalogue import Catalogue, ChatStore, ChatStoreError, SdkChatStore
from .hub import AgentEvents, EventHub
from .integrations.github.config import github_config
from .integrations.github.environment import git_env
from .session import AgentClient, Sessions, claude_env
from .status import SERVER_LANGUAGE
from .settings import Credentials, SecretName

log = logs.get("api")
SHUTDOWN_FLUSH_S = 0.2      # the time that the agent streams get to write the stop notice


def _level(number: int) -> str:
    """The level name of the schema. CRITICAL gives ERROR."""
    if number >= logging.ERROR:
        return "ERROR"
    if number >= logging.WARNING:
        return "WARNING"
    return "INFO" if number >= logging.INFO else "DEBUG"


class LogForwardHandler(logging.Handler):
    """Send the server log lines to the agent stream as log events.

    The handler is added with by_level=True: the levels of the server components select the lines.
    At most ``limit`` lines go out in each second. The next line that goes out reports the dropped lines.
    ``logging`` holds the lock of the handler during ``emit``. A line of another thread goes to the loop.
    """

    def __init__(self, hub: AgentEvents, loop: asyncio.AbstractEventLoop, limit: int = 20,
                 clock: Callable[[], float] = time.monotonic):
        super().__init__(logging.DEBUG)
        self.hub = hub
        self.loop = loop
        self.limit = limit
        self.clock = clock
        self._second = -1
        self._sent = 0
        self.dropped = 0

    def emit(self, record: logging.LogRecord) -> None:
        now = int(self.clock())
        if now != self._second:
            self._second, self._sent = now, 0
        if self._sent >= self.limit:
            self.dropped += 1
            return
        self._sent += 1
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            message = str(record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            message += f" ({type(record.exc_info[1]).__name__}: {record.exc_info[1]})"
        dropped, self.dropped = self.dropped, 0
        body = (str(getattr(record, "component", record.name)), _level(record.levelno),
                self.formatter.formatTime(record, logs.DATE_FORMAT) if self.formatter else "", message, dropped)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._publish(*body)
        elif not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self._publish, *body)
            except RuntimeError:
                pass    # the loop closed after the check; a log line must never break the caller

    def _publish(self, component: str, level: str, when: str, message: str, dropped: int) -> None:
        try:
            if dropped:
                self.hub.log("api", "WARNING", when, f"{dropped} log lines were not sent to the clients (limit)")
            self.hub.log(component, level, when, message)
        except Exception:  # noqa: BLE001 - a log line must never break the server
            pass


class Server:
    """The Claude server. It implements ``api.ServerPort``.

    ``secrets`` is the credential store, preloaded with each secret of ``credentials``.
    ``store`` is the session store of Claude Code. The other parameters are for tests.
    """

    def __init__(
        self,
        config: cfg.ConfigFile,
        secrets: CredentialStore,
        store: ChatStore,
        *,
        client_factory: Callable[[ClaudeAgentOptions], AgentClient] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        git_folder: Path = settings.PROJECT,
    ):
        self.config = config
        self.values = cfg.StartValues(config, settings.applies_at_restart)
        self.secrets = secrets
        self.version = sysinfo.version(git_folder)
        self.hub = EventHub(lambda: config.get_float("server.reply_replay_s"))
        # The catalogue logs an ERROR if WORKSPACE_ROOT is not usable.
        self.catalogue = Catalogue(store, self.values.get_str("server.workspace_root"), defaults=lambda: (
            config.get_str("claude.default_model"), config.get_str("claude.default_effort")))
        factory: Callable[[ClaudeAgentOptions], AgentClient] = client_factory or ClaudeSDKClient
        self.sessions = Sessions(
            hub=self.hub, catalogue=self.catalogue, get=self.values.get, env=self._claude_env,
            client_factory=factory, sleep=sleep)
        self.api = Api(self, api_login(secrets, settings.credentials(self.values)))
        self._exit: asyncio.Future[int] | None = None
        self.port: int | None = None

    def _claude_env(self) -> dict[str, str]:
        token = read_secret(self.secrets, settings.credentials(self.values), SecretName.CLAUDE_CODE_TOKEN)
        return claude_env(token) | git_env(github=github_config(self.values))

    def uptime_s(self) -> int:
        return sysinfo.uptime_s()

    def applies_at_restart(self, key: str) -> bool:
        return settings.applies_at_restart(key)

    def _store(self, key: str, value: JsonValue) -> JsonValue:
        """Save a value. Apply the parts that need no ``await``."""
        value = self.config.set(key, value)
        if key.startswith("logging.levels."):
            logs.set_level(key.rsplit(".", 1)[1], as_str(key, value))
        return value

    async def set_config(self, key: str, value: JsonValue) -> JsonValue:
        """Save a value from ``PUT /config/{key}``.

        DEFAULT_MODEL and DEFAULT_EFFORT change only the values that a client sees. No session changes.
        """
        return self._store(key, value)

    def request_exit(self, code: int) -> None:
        if self._exit is not None and not self._exit.done():
            self._exit.set_result(code)

    async def run(self, host: str | None = None, port: int | None = None) -> int:
        loop = asyncio.get_running_loop()
        self._exit = loop.create_future()
        forward = LogForwardHandler(self.hub, loop)
        logs.add_handler(forward, by_level=True)
        runner = web.AppRunner(self.api.app(), handle_signals=False, shutdown_timeout=2)
        await runner.setup()
        host = host if host is not None else self.values.get_str("listen.host")
        port = port if port is not None else self.values.get_int("listen.port")
        site = web.TCPSite(runner, host, port)
        tasks: list[asyncio.Task[None]] = []
        try:
            await site.start()
            self.port = runner.addresses[0][1]
            log.info("Listening on %s:%s", host, self.port)
            if self.catalogue.root_error is not None:
                # The line of the catalogue came before the log handler. This line goes to the agent stream.
                log.error("POST /sessions answers 404 workspace_not_found: %s", self.catalogue.root_error)
            tasks.append(asyncio.create_task(self.sessions.silence_check()))
            tasks.append(asyncio.create_task(self.sessions.heartbeat(
                lambda: f"free memory {sysinfo.free_memory_mb()} MB")))
            return await self._exit
        finally:
            self.hub.agent_notice("lifecycle", "Claude server stops.", language=SERVER_LANGUAGE)
            await asyncio.sleep(SHUTDOWN_FLUSH_S)
            self.hub.close_agent_streams()
            # End the session streams too. Else the cleanup of the runner waits for them and then breaks them.
            self.api.close_streams()
            for task in tasks:
                task.cancel()
            await self.sessions.shutdown()
            await runner.cleanup()
            logs.remove_handler(forward)


def preload(store: CredentialStore, creds: Credentials) -> None:
    """Preload each secret of ``creds`` into ``store``. A missing secret raises SecretNotFoundError."""
    with store.preload() as block:
        for ref in creds.secrets.values():
            block.read(vault=creds.vault, system=ref.system, key=ref.key, env=ref.env)


def read_secret(store: CredentialStore, creds: Credentials, name: SecretName) -> str:
    """The value of the secret ``name`` of ``creds``."""
    ref = creds.secrets[name]
    return store.get_secret(vault=creds.vault, system=ref.system, key=ref.key)


class LoginError(ValueError):
    """The API login is empty. The server does not start."""


def api_login(store: CredentialStore, creds: Credentials) -> ApiLogin:
    """The login of the agent API from ``creds``. An empty username or password raises LoginError."""
    login = ApiLogin(username=read_secret(store, creds, SecretName.API_USERNAME),
                     password=read_secret(store, creds, SecretName.API_PASSWORD))
    if not login.username or not login.password:
        raise LoginError("the login of the agent API has an empty username or password")
    return login


def open_store(creds: Credentials) -> CredentialStore:
    """The credential store of the process, preloaded with each secret of ``creds``."""
    store = CredentialStoreFactory.default(socket=creds.socket)
    preload(store, creds)
    return store


async def serve(server: Server) -> int:
    """Run the server until SIGTERM or SIGINT. Both give exit code 0 (a stop of the container)."""
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, server.request_exit, 0)
    return await server.run()


def main() -> int:
    try:
        conf = settings.load()
    except cfg.ConfigError as exc:
        logs.setup({}, settings.LOG_FILE, settings.COMPONENTS)
        logs.get("api").error("Configuration: %s", exc)
        return 1
    logs.setup(conf.get_str_map("logging.levels"), settings.LOG_FILE, settings.COMPONENTS)
    log.info("Claude server starts, version %s", sysinfo.version(settings.PROJECT))
    try:
        messages.schema()       # each message check needs it
    except (ValueError, OSError) as exc:    # also SchemaNotFoundError and a JSON error
        log.error("The schema of the Agent Broker does not load: %s", exc)
        return 1
    try:
        secrets = open_store(settings.credentials(conf))
        # HOME is the home folder of Claude Code. compose.yaml mounts its session store there.
        store = SdkChatStore(Path.home())
        server = Server(conf, secrets, store)
    except (cfg.ConfigError, CredentialStoreError, OSError, ChatStoreError, LoginError) as exc:
        log.error("Start failed: %s", exc)
        return 1
    try:
        code = asyncio.run(serve(server))
    except KeyboardInterrupt:
        code = 0
    except Exception:  # noqa: BLE001 - write the cause to the log, then let the launcher restart
        log.exception("The server stopped with an error")
        code = 1
    log.info("Claude server ends with exit code %s", code)
    return code
