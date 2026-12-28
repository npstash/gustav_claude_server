# Design — Claude server

**SDD template version:** 2

## Terms

- **Open session:** A session that has a Claude Code process.
- **Chat before:** The chat that was the current chat of a session before a change of the current chat.
- **Workspace root:** The folder that holds the user roots.
- **User root:** The folder of one user directly below the workspace root. It holds the workspaces of the user.
- **Session store of Claude Code:** The files in which Claude Code keeps its chats.
- **Tag:** The JSON text that the server keeps with a chat in the session store of Claude Code: the model, the effort and the data of the session that has the chat as its current chat.
- **Hold:** A session holds its chat before until the server writes the tag of its new current chat.
- **Select:** The change of the current chat of a session by a client.
- **Session stream:** The event stream of one session.
- **Agent stream:** The event stream of the server, with the log events and the notices of the server.
- **Tool policy:** The tools of Claude Code that a session allows or denies.
- **Instructions:** The text of a client that the server adds to the end of the system prompt of Claude Code.
- **Background turn:** A turn that Claude Code starts itself, with no open command.
- **Watchdog:** The part of the server that starts a Claude Code process again after a crash.
- **Silence restart:** The end and the new start of a Claude Code process that sent no SDK event for the silence limit.
- **API login:** The username and the password of the agent API.
- **Claude token:** The login of Claude Code at the Claude service.

## 1. Constraints

### 1.1 Design constraints

- **DC-01** — The target platform is Ubuntu Server 26.04 LTS, in a Docker container (section 9). Python 3.14 in the image; 3.12 or later for the tests.
- **DC-02** — The server listens on each address of its container. Only the Agent Broker has the API login.
- **DC-03** — pip installs the Python dependencies. The image adds the system packages (section 9.3). The SDK wheel bundles Claude Code.

### 1.2 PRD map

| Entry | DESIGN items |
| --- | --- |
| D-02 | 6.1, 8.3, 8.4, 9.4, DESIGN-OI-10 |
| D-03 | 9.2, 9.4 |
| C-01 | 3, 4 |
| C-02 | 3, 6.1, 8.2 |
| C-03 | 4, 6.1, 9.3 |
| C-04 | 6.1 |
| DC-01 | 9.1, 9.4 |
| DC-02 | 6.1, 8.4, 9.2 |
| DC-03 | 9.3, 9.4 |

## 2. Architecture choices

None.

## 3. System context (C4 level 1)

System boundary: the Claude server and its Claude Code processes are inside the system. The Agent Broker, hostops, the credential daemon, the vault, the workspaces and Docker are outside.

```mermaid
flowchart TD
    AB["Agent Broker<br/><i>external system, project gustav_agent_broker</i>"]
    S["Claude server<br/><i>this system</i>"]
    A["Claude service<br/><i>external system, Anthropic</i>"]
    G["GitHub<br/><i>external system</i>"]
    V[("Vault<br/><i>vault</i>")]
    VK["Credential daemon<br/><i>external system, maya-creds-vaultkeeper-daemon</i>"]
    W[("Workspaces<br/><i>host folder</i>")]
    HO["hostops<br/><i>external system, project maya_hostops</i>"]
    DK["Docker engine<br/><i>host</i>"]
    C["Clients of the broker<br/><i>e.g. the voice client of voice_code</i>"]

    C -->|commands, events, HTTP| AB
    AB -->|agent API, HTTP, basic authentication| S
    AB -->|restarts the container, Unix socket| HO
    HO -->|restarts the container| DK
    S -->|prompts, HTTPS| A
    S -->|reads and changes files, runs git| W
    W -->|git push, HTTPS| G
    S -->|gets secrets with maya-creds, Unix socket| VK
    VK -->|reads secrets| V
    DK -->|starts, restarts| S
    class AB,A,G,V,VK,W,HO,DK,C external
```

- **Agent Broker:** Gives one API for several agents to its clients. It calls the server through the agent API. It restarts the container of the server through hostops.
- **Claude service:** The model behind Claude Code.
- **GitHub:** The remote of the repositories in the workspaces.
- **Credential daemon:** The credential daemon of maya-creds on the host. It gives the secrets of the granted vault to the server through the socket CREDENTIAL_SOCKET (section 8.4).
- **Vault:** The secrets: the vault VAULT of the host. The container has no vault.
- **Workspaces:** The host folder that holds the user roots and their workspace folders (section 9.4).
- **hostops:** The host operation service of the host. The Agent Broker restarts the container of the server through it.
- **Docker engine:** Starts and restarts the container with the restart policy of the Compose file.

## 4. Containers (C4 level 2)

```mermaid
flowchart TD
    AB["Agent Broker<br/><i>external system</i>"]
    subgraph S["Claude server"]
        CS["Claude server<br/><i>Python, aiohttp, Claude Agent SDK</i>"]
        CC["Claude Code<br/><i>native binary, one child process for each open session</i>"]
    end
    A["Claude service"]
    W[("Workspaces")]
    DK["Docker engine<br/><i>Compose, restart policy</i>"]

    AB -->|agent API, HTTP, basic authentication| CS
    CS -->|events, SSE| AB
    CS -->|prompts, events, Agent SDK, stdio| CC
    CC -->|HTTPS| A
    CC -->|files, git| W
    DK -->|starts, restarts| CS
    class AB,A,W,DK external
```

| Container | Technology | Responsibility |
| --- | --- | --- |
| Claude server | Python, aiohttp, Claude Agent SDK | Implements the agent API. Holds several Claude sessions. Contains nothing about audio or Discord. The code is Python: the package `gustav_claude_server` in `src/`, whose modules are the components. |
| Claude Code | Native binary, bundled in the SDK wheel | Runs the agent. The SDK starts one process for each open session, as a child process of the server. The project holds no code of Claude Code. |

- The container runs on the target machine in the Docker network `agents` (section 9.2).
- Docker Compose defines the container with the restart policy `unless-stopped` (section 9.2).

## 5. Components (C4 level 3)

### 5.1 Claude server

The project has no components in separate folders. The modules of the package `gustav_claude_server` are the components.

```mermaid
flowchart TD
    B["Agent Broker"]
    subgraph CS["Claude server"]
        API["api<br/><i>agent API, SSE</i>"]
        SES["session<br/><i>processes of the sessions, silence check</i>"]
        PROC["process<br/><i>Claude Code process of one session, commands, watchdog</i>"]
        CAT["catalogue<br/><i>sessions, chats, tags</i>"]
        WS["workspace<br/><i>user roots, workspace folders</i>"]
        HUB["hub<br/><i>events of each session, last replies, agent stream</i>"]
        ST["status<br/><i>status texts</i>"]
        SL["slash<br/><i>slash command parser</i>"]
        SET["settings<br/><i>configuration</i>"]
        CFG["config"]
        APP["app<br/><i>start, credential store</i>"]
        GH["integrations.github<br/><i>git configuration, git credential helper, launcher of gh</i>"]
        MSG["messages"]
        SSE["sse"]
    end
    CC["Claude Code<br/><i>one process for each open session</i>"]

    B -->|HTTP| API
    API --> SES
    API --> CAT
    API --> WS
    API --> HUB
    API --> MSG
    API --> SSE
    SES --> PROC
    SES --> CAT
    SES --> HUB
    PROC --> CAT
    PROC --> HUB
    PROC --> ST
    PROC --> SL
    PROC -->|Agent SDK| CC
    CAT --> WS
    SET --> CFG
    APP --> SET
    APP -->|environment of Claude Code, silence check, heartbeat| SES
    APP -->|git configuration| GH
    GH --> SET
    CC -->|git and gh start it| GH
    APP -->|starts| API
```

| Component | Responsibility |
| --- | --- |
| `api` | The agent API (section 6.1) and the streams. No TLS. HTTP basic authentication with the API login (section 8.4). Checks each message against the schema of the Agent Broker. Sends no heartbeat. |
| `session` | The processes of the sessions: one `process` for each session that the server used since its start. Starts a process at the first stream or command. Gives each call to the process of its session. Deletes a session. Ends the processes of a user that is deleted. Runs the silence check of all processes. Makes the part of the environment of Claude Code with the Claude token and the shell prefix. The session store of Claude Code holds the chats, their workspaces and their tags (section 8.1). The server keeps no file of its own. |
| `catalogue` | The sessions and the chats, and the tags of the chats in the session store of Claude Code: create, select, find, bind, list, delete (section 8.1). Lists the workspaces of a user. Deletes all data of a user. |
| `process` | The Claude Code process of one open session: start, resume, end after SESSION_CLOSE_GRACE (60 s). Commands, one at a time, interrupt, slash commands, permissions, the change of the current chat, the watchdog and the silence restart (KF-02, KF-03, KF-06 and KF-07). |
| `workspace` | The workspace root, the user roots and the workspace folders of the chats. The check of a user ID. The list of the workspaces and the removal of a user root. |
| `jsontypes` | The types of JSON values. |
| `hub` | Sends the events of a session to each stream of that session, also the event `chat`. Keeps the last reply or background result of each session for REPLY_REPLAY (600 s) of gustav_agent_broker. Sends the notices and the log events on the agent stream. |
| `status` | Makes the short status texts from the activity of Claude. |
| `slash` | Finds a slash command in a command text. |
| `settings` | The configuration of the server: validators, keys that apply at restart, the credentials section (section 8.3). |
| `app` | Starts the server: configuration, logs, the check of the schema of the Agent Broker, the credential store of maya-creds with the preload of each secret (section 8.4), API. Builds the environment of Claude Code from the part of `session` and the git configuration of `integrations.github`. The log handler of `app` gives the log lines at or above the level of each component to `hub`. It gives a maximum of LOG_EVENT_RATE (20 events/s) log events in each second. If it drops lines, a log event of level WARNING gives their number before the next line that goes out. Ends with the exit code. |
| `config` | Reads the default values and the local values (YAML) and merges them. A local value can add a field to a mapping value with a validator. Writes changes only to the local file and keeps its comments. Checks the types and the validators. |
| `logs` | Log lines with time, level, component and message. Each record is one line: a line break in a message is written as the two characters `\n`; a traceback keeps its lines. The log file gets all levels. One level for each component selects the lines that go to the agent stream. Log file rotation. |
| `messages` | Checks each message against `messages.schema.json` of the client library of the Agent Broker (section 8.2). Keeps no copy of the schema. |
| `sse` | Encodes the events of the streams. |
| `sysinfo` | Uptime, free memory, and the version for the status. |
| `integrations.github` | GitHub for the workspaces: the git configuration of the Claude Code processes, the git credential helper and the launcher of `gh`. The package `integrations` holds one package for each external system of the workspaces. |

## 6. Interfaces

### 6.1 Container interfaces

**Agent API.** The Claude server implements the agent API of gustav_agent_broker. HTTP on each address of SERVER_HOST (`0.0.0.0`), port SERVER_PORT (38444). No TLS. Each request needs HTTP basic authentication with the API login (section 8.4). A request without the login gets `401` `unauthorized` and the header `WWW-Authenticate`. The server compares the login in constant time. The messages are in the message schema `messages.schema.json` of gustav_agent_broker. What the Claude server does:

| Operation | Claude server |
| --- | --- |
| `GET /status` | `AgentStatus`: uptime, version, number of open sessions. |
| `GET /models` | `ModelList`: the models of CLAUDE_MODELS (`opus`, `sonnet`, `haiku`), and DEFAULT_MODEL (`opus`). An alias gets the name "Claude" and the alias, e.g. "Claude Opus"; a full model ID is its own name. |
| `GET /efforts` | `EffortList`: `low`, `medium`, `high`, `xhigh`, `max` (the efforts of Claude Code), and DEFAULT_EFFORT (`medium`). |
| `POST /sessions` | Creates a session of the user with its client ID, its tool policy and the instructions of the client, if it gives them. The first chat is an existing chat of the user, or a new chat. A new chat is in the workspace folder WORKSPACE_ROOT (`~/workspaces`)/`<user_id>`/`<workspace>`, with its model and its effort (DEFAULT_EFFORT (`medium`) if none). A model that is not in CLAUDE_MODELS or an unknown effort gives `400` `invalid_setting`. With `force`, creates the user root and the workspace folder if they do not exist. The server writes the tag of a new chat at the first command (KF-07). |
| `POST /sessions/{id}/chat` | Makes an existing chat of the user of the session, or a new chat, the current chat of the session (KF-07). `409` `busy` while a command runs, checked before each other rule. `409` `chat_in_use` for a chat that another session has, holds or selects now (KF-07). `404` `not_found` for a chat that does not exist, a chat of another user and a chat outside each workspace of a user: one answer for each. An existing chat whose workspace folder is missing gives `404` `workspace_not_found`; a folder that is a symbolic link gives `400` `bad_request`. The current chat again: no change and no event. A select is possible in the states `idle` and `stopped`. The server never gives `unsupported_tools`: Claude Code applies each tool policy. |
| `PUT /sessions/{id}/settings` | Keeps the new model or effort in the tag of the current chat, and new instructions in the data of the session in that tag. Instructions that are the same as the instructions of the session change nothing; other instructions end the open process as a new effort does; an empty text removes them. `409` `busy` while a command runs. An open process gets a new model at once (`set_model`). A new effort ends the open process: the next start resumes the chat with the new effort. A stream that is open starts the process again at once. |
| `GET /sessions` | Lists all sessions of all users, each with its current chat. |
| `GET /sessions/{id}` | The session with its current state and its current chat. |
| `DELETE /sessions/{id}` | Stops a command that runs as an interrupt does (`notice` `command_dropped`). Ends the Claude Code process of the session before it changes a tag, so that no process of the session writes the tag again. If the process does not end within DISCONNECT_WAIT (25 s), the answer is `503` `agent_unavailable`, and the session and the tags stay. Removes the data of the session from the tag of each chat that has it or holds it. A failed tag write gives `503` and keeps the session. The chats stay, with `session` `null`. |
| `GET /chats?user_id={user_id}` | Lists the chats in the workspaces of the user root of the user, the newest first. A chat that a session has as its current chat names that session. A chat that a session only holds has `session` `null` (KF-07). A chat in a folder that is a symbolic link is not listed. |
| `DELETE /chats/{chat}` | Removes the chat from the session store of Claude Code. `409` `chat_in_use` for a chat that a session has, holds or selects now. `404` `not_found` for a chat that does not exist or is outside each workspace of a user. |
| `GET /workspaces?user_id={user_id}` | `WorkspaceList`: the names of the workspace folders of the user, sorted, also of a folder with no chat. A symbolic link and a folder whose name is no workspace name are not listed. A user with no user root has an empty list. |
| `DELETE /users/{user_id}` | Deletes the sessions, the chats and the user root of the user ("Deletion of a user"). `204` after the end, also for a user with no data. `503` `agent_unavailable` for a deletion that is not complete. |
| `GET /sessions/{id}/events` | Session stream. Starts the Claude Code process of the session if none runs, but not in the state `stopped`. The first event is the `state`. Then the last reply or background result, if it is not older than REPLY_REPLAY (600 s) and no stream got it. |
| `POST /sessions/{id}/commands` | Starts the Claude Code process of the session if none runs. Runs one command at a time in each session: `409` `busy` in the state `working`. `duplicate` for the ID of the last command of the session. |
| `POST /sessions/{id}/interrupt` | Interrupts the command that runs in the session. |
| `GET /events` | Agent stream: `notice` with the kind `lifecycle`, and `log`. |
| `GET /config`, `GET /config/{key}`, `PUT /config/{key}` | The configuration of the server (section 8.3). `GET /config` gives `ConfigValues`. `PUT /config/{key}` applies and saves the value. It gives `ConfigSetResult` with `now` or `at_restart`. |

- The Claude server has no operation that restarts it. The Agent Broker restarts its container `gustav_claude_server` through hostops.
- The Claude server makes the session ID of the agent API itself at the creation of a session. It is not a Claude session ID. The session ID does not change during the life of the session.
- The chat ID is the Claude session ID of the chat. The server makes the ID of a new chat (a UUID). Claude Code starts the new chat with this ID as its session ID.

**Behaviour.** The server follows the session states and the failures of the broker API of gustav_agent_broker ("Session state", "Failures"). It adds the behaviour below, which the agent API leaves open. KF-02, KF-03 and KF-06 show a crash, a silence restart and a command.

- The user root of a user is WORKSPACE_ROOT (`~/workspaces`)/`<user_id>`. A user ID has 1 to USER_ID_MAX (32) characters of `a-z`, `0-9`, `_` and `-`: USER_ID_MAX of gustav_agent_broker. A workspace is one folder directly below a user root. The user root is not a workspace.
- `x`, `/x` and `./x` give the workspace `x`. The server removes or trims no other character. It refuses a nested path, a path with `..`, a trailing `/`, a space at the start or the end, a name with a first `.` or a control character, a name that is not valid UTF-8 and a name longer than 255 bytes.
- The server detects a symbolic link. It refuses a user root and a workspace folder that is a symbolic link or resolves outside its parent folder.
- A chat belongs to the user whose user root holds its folder (`cwd`). A chat of another tool in a workspace of a user is a chat of that user.
- The server does not list a Claude chat with a folder outside each workspace of a user. Examples: a chat of an earlier version directly below WORKSPACE_ROOT (`~/workspaces`), a chat in a user root. Its ID gives `404`.
- A new chat is only in memory until its first command gives the Claude chat file. Then the server writes the tag. The paragraph "Change of the current chat" gives what a restart does to a new chat.
- A chat with no valid tag uses DEFAULT_MODEL (`opus`) and DEFAULT_EFFORT (`medium`). It has no session. A tag of an earlier version of the server counts as no tag.
- Each chat keeps its model and its effort in its tag, also when no session has it. A new chat gets them from the request. Each session keeps its client ID, its tool policy and its instructions in the tag of its current chat. A process start uses the values of the tag. `/model` and `/effort` in a session change the current chat only. No default, no other chat and no other session changes.
- The SDK reads a tag only in the last 64 KB of a chat file. The catalogue can fail to find a session ID in a get, a stream, a command or a delete. Then the server reads the whole file of each chat of a user with no tag in the tail. It looks for a tag line with this session ID. If it finds one, the server binds the session again and writes the tag at the end of the file. `GET /sessions` and `GET /chats` do not search the whole files.
- A select, a new session with an existing chat and `DELETE /chats/{chat}` read the whole file of that one chat if its tail has no tag.
- The `title` of a chat is the custom title of the Claude chat. If the chat has none, it is the summary of the SDK. A chat that is only in memory has the `title` `null`.
- `created_at` of a chat is the time of the first entry of the chat file, else its last change. For a chat that is only in memory, it is the creation time. `last_modified` is the time of the chat file.
- WORKSPACE_ROOT (`~/workspaces`) can be invalid at the start. It is invalid if it is missing, inside the clone of the system, or a submodule. Then the server starts. Each new chat gives `404` `workspace_not_found` with the reason. At the start and at each such answer, the agent stream gets a `log` event of the level ERROR with the reason. The lists are empty. `GET /status` and the configuration routes work.
- The instructions of a session go to the end of the system prompt of Claude Code (`--append-system-prompt`) at each process start, also in a new current chat. A session with no instructions starts with no system prompt option of the server.
- A select and a new session with an existing chat check its user root and its workspace folder again, with no `force`.
- Claude Code can report a Claude session ID of the current chat of another session, of a chat that another session holds, or of a chat of another user. Then the server binds nothing. It ends the process, and the session becomes `stopped` with its current chat. The open command gets `notice` `command_failed`, else the session gets `notice` `lifecycle`, both with the text "Claude Code reported a chat of another session. The session is stopped. Send a command to start it again." The next command resumes the current chat.
- Nothing separates the users (DESIGN-OI-01). Each Claude Code process can read each folder below WORKSPACE_ROOT (`~/workspaces`) and each stored chat.
- The server loads the schema of the Agent Broker before it starts. If the schema is missing, the server ends with exit code 1.
- The server preloads each secret before it starts (section 8.4). If a secret is missing, the server ends with exit code 1.
- A session with no process has the state `idle`. The state `stopped` occurs only after the watchdog gives up (more than CLAUDE_MAX_RESTARTS (3) failures in CLAUDE_RESTART_WINDOW (10 min), KF-02). A new command in `stopped` starts with a fresh failure count.
- A crash during a command gives one notice, `command_failed`: it tells that Claude Code stopped, that the session resumes and that the client must send the command again. The server does not send the command again. If the watchdog gives up, the text tells only that Claude Code stopped during the command, and the notice `lifecycle` (stopped) follows.
- A crash of a process that no stream and no command uses causes no restart and no notice. The session becomes `idle` with no process. The next stream or command resumes it.
- The number of open processes has no limit.
- Claude Code can start a turn itself, e.g. when a background task of an earlier command ends. The first message of the model with no open command starts a background turn. A message of a subagent does not start one. During a background turn, the session is `working` and sends `status` events. A new command gets `409` `busy`.
- A background turn that ends with a result text gives `notice` `background_result` with the text and no `command_id`. A failed or interrupted background turn, or one without text, gives no notice.
- The server keeps the IDs of the tasks of Claude Code that run (task started; task notification or task update with an end status). The process does not end after SESSION_CLOSE_GRACE (60 s) while a task runs. The end of a process ends its tasks.
- The agent stream carries `log` events and server `lifecycle` notices only. At shutdown, it gets "Claude server stops.".
- REPLY_REPLAY (600 s) is a value of gustav_agent_broker. The broker and its clients connect again by their own rules.
- The end of a process after SESSION_CLOSE_GRACE (60 s) is not a crash. SESSION_CLOSE_GRACE starts only when no stream is open, and no command, background turn or task runs.
- CLAUDE_MAX_RESTARTS (3) counts the failures of each session separately.
- The steps of KF-02 apply to a process that a stream or a command uses.
- The silence limit is SILENCE_RESTART (3600 s). While a task of Claude Code runs, it is the larger of SILENCE_RESTART and BACKGROUND_TASK_LIMIT (8 h). This applies also with no open command.
- The notice `command_dropped` comes only for an open command.
- The silence restart ends only the process of that session. The other sessions and the server continue.

**Commands.** KF-06 shows a command in a session.

- A command without a mode is a `text` command. A command has no time limit while Claude Code sends events.
- The server accepts a message of Claude Code of up to MAX_BUFFER (64 MiB), e.g. a tool result with an image. A larger message ends the process of that session: the watchdog handles it as a crash. A change of MAX_BUFFER applies to the next process of a session.
- Claude Code runs in PERMISSION_MODE (`auto`). The server allows each permission prompt. A client never sees a prompt. The tool `AskUserQuestion` is disallowed: Claude asks clarifying questions in the reply text.
- The tool policy of a session: `allow` (not `null`) gives the only tools of Claude Code (`tools`); `deny` adds tools to `disallowed_tools`. The names are the tool names of Claude Code, e.g. `WebSearch`, `WebFetch`, `Bash`.
- The status text names the tool action, or is "thinking" when Claude starts to think. A text of the response or of the thinking never gives a status. A status text is for speech and shows no command line, pattern, path or URL: a shell command gives "running a command", a search gives "searching files".
- The reply has no language. The Agent Broker gives the language of each reply (the broker API of gustav_agent_broker, "Text language").
- A `status` and a `notice` have the `language` `en` when the code of the server wrote the text: each status and each fixed notice. A text from Claude or from Claude Code has no language: a background result, the error text of a failed command. The Agent Broker gives the language of a text that has none.
- A slash command: the server sends a name from the command list of the session. An unknown name gets the reply "Unknown command /name". With no command list, the server sends each slash command. The reply is the output of the command in English, or "Done." if there is no output.
- `/model` and `/effort` change the tag of the current chat only. The tag keeps only a value of `GET /models` or `GET /efforts`: e.g. `/effort ultracode` works for the open process, but the next process uses the effort of the tag. `/clear` starts a new Claude chat (KF-07).
- An authentication failure gives `command_failed` with the text "Claude login expired". The server does not check the token before.
- A result with no open command is the end of a background turn.

How the server sees the end of a command:

| Condition | What Claude Code reports | Server action |
| --- | --- | --- |
| Normal end | `ResultMessage`, subtype `success` | `reply` |
| Usage limit or spend limit | Error result, e.g. "You've hit your session limit · resets 3:45pm" | `notice` `command_failed` |
| Authentication failure, low credit, context too long, failed compaction | Error result | `notice` `command_failed` |
| API errors (5xx, 529, timeouts) | Up to 10 retries with back-off, each a `system` event `api_retry`, then an error result | `status` `retry` for each retry: `attempt` is the retry number of Claude Code plus 1 (the next try), `retry_at` is the time plus `retry_delay_ms`. Without a number or a delay, `status` `activity`. Then `notice` `command_failed` |
| Connection lost during a response | Up to 3 automatic continuations, then an incomplete result | `reply` or `notice` `command_failed` |
| Interrupt | Result with `terminal_reason` `aborted_streaming` or `aborted_tools` | `notice` `command_dropped` |
| Process ends | `ProcessError` or `ResultError` | Watchdog (KF-02) |

**Change of the current chat.** The current chat of a session changes in three cases: a select by a client, `/clear`, and a failed resume. The key flow gustav_agent_broker:KF-04 gives the rules for the clients. KF-07 shows the three cases.

- A new chat of a select or a failed resume gets the model and the effort of the request, or of the chat before. The new chat of `/clear` gets the model and the effort of the chat before.
- The tag of a chat holds the data of a session only while the chat is the current chat of that session (section 8.1). At each change, the server writes the tag of the new current chat. Then it writes the tag of the chat before without the session.
- The tag of a new chat is written at its first command. Until then, the chat before keeps the session in its tag: the session holds the chat before. A restart before the first command in a new chat loses the new chat. The session then has its chat before again.
- A chat that a session holds is not the current chat of a session. `GET /chats` gives it with `session` `null`. A select, a new session and `DELETE /chats/{chat}` of it get `409` `chat_in_use`, except a select by the session that holds it. The chat is free when the tag of the new current chat is written, or when the session is deleted. A chat before that never had a tag is not held.
- A select checks and reserves the chat under the lock of the catalogue. It ends the process outside the lock, then it changes the chat. While it runs, the reserved chat is in use for each other session.
- A failed resume during a select does not replace the selected chat: the select cancels the new chat of the failed resume, and the new chat of a failed resume applies only if the chat that failed is still the current chat.
- A restart loses a new session whose chat had no command. The clients get `404`. A new chat with no session and no command is in the chat list until a restart or `DELETE /chats/{chat}`.
- The change ends the process of the session, also each task of Claude Code that runs. The process starts again only for an open stream or a command. Its workspace folder can change.
- A command, a change of the settings and a second select during a select get `409` `busy`. `busy` comes before the check of the same chat.
- The chat before stays, with `session` `null`. Its tag keeps its model and its effort.
- Claude Code refuses the session ID of a new chat if the chat file exists. Then the server resumes the chat. The server knows the refusal only by the words "already in use" in the error text of Claude Code. If Claude Code changes this text, the server does not resume the chat.
- The event `chat` is not sent at the start of a stream, and it is not sent again.
- A select is possible in the states `idle` and `stopped`. It does not change the state. In `stopped`, the state stays `stopped` and no process starts until the next command tries the session again.

**Deletion of a user.** The Agent Broker repeats `DELETE /users/{user_id}` until the answer is `204`.

- The server deletes in this order: each session with its process, each chat, the Claude data of the folders, the user root. The user root is last: a repeat after a failure finds the folders again.
- A session is deleted as in `DELETE /sessions/{id}`. A command that runs stops first.
- A chat of the user is a chat with a folder at any level of the user root, also a chat that `GET /chats` does not list.
- The Claude data of a folder is its folder in the session store of Claude Code. It holds the memory of Claude Code and chats without a prompt.
- Two folders can have the same name in the session store. The server keeps the Claude data of a folder that a chat of another folder uses.
- The server removes a symbolic link in the user root, and a user root that is a symbolic link. It never deletes the target.
- While the deletion runs, `POST /sessions` for this user gives `503` `agent_unavailable`. A second deletion waits for the first one.
- The deletion continues if the client goes away. A stop of the server ends it.
- If WORKSPACE_ROOT (`~/workspaces`) is not usable or is missing, the answer is `503`: the folders of the user can still exist.

**Configuration.** `GET /config` and `PUT /config/{key}` work on the files of section 8.3. When a change applies:

- A change by hand applies after a restart of the container.
- A change from `PUT /config/{key}` applies at once, except for `listen.*`, `credentials.*`, `integrations.*`, `claude.permission_mode` and `server.workspace_root`. The process keeps the start values of these keys until it restarts.
- A change of `claude.default_model` or `claude.default_effort` by `PUT /config/{key}` changes the defaults of `GET /models` and `GET /efforts`, and the effort of a new chat that gives none. It does not change a chat that has its values in its tag. `claude.models` changes the list of `GET /models` at once.
- GUSTAV_CLAUDE_SERVER_WORKSPACES comes from `config.env` of the configuration folder on the host (section 9.4). A variable of the environment of `prepare.sh` replaces the value of `config.env`.
- A client of the broker, e.g. the server configuration menu of voice_code, starts these requests through the broker.

**Command line.**

| Command | Description |
| --- | --- |
| `run.sh test [pytest args]` | Makes the venv of the project, installs the test requirements and runs the tests. Measures the line coverage and writes the report into `.local_assets/coverage/`. CI uses it. |
| `prepare.sh [--dry-run] [--override FILE]` | Host, in the deploy bundle: makes the host folders and the deploy folder with `compose.yaml` and `.env`. With `--override FILE`: the override, the service user and the grants files (section 9.4). `--dry-run` prints the steps and changes nothing. |

**Claude Code: Claude Agent SDK.** The `process` component uses one `ClaudeSDKClient` for each open session: connect with the options (the workspace folder of the current chat, resume of a stored chat or the session ID of a new chat, model, effort, permission mode, `can_use_tool`, `tools` (the allowlist of the tool policy), `disallowed_tools` (`AskUserQuestion` and the denylist of the tool policy), environment with the Claude token, the shell prefix and the git configuration, partial messages), send a prompt, receive the messages, change the model of an open session with `set_model`, interrupt, read the slash commands with `get_server_info`. The model and the effort come from the current chat. The tool policy and the instructions come from the session. The server builds the environment at each connect (section 5.1). Claude Code keeps its chats in its home folder, in the data folder of the server: a resume works after a new image.

**Credentials of the workspaces.** Claude Code starts each Bash command, hook and stdio MCP server through `shell_prefix.sh` (`CLAUDE_CODE_SHELL_PREFIX`). The script removes `CLAUDE_CODE_OAUTH_TOKEN` from the environment of the command. A command can still read the token in `/proc` of the Claude Code process, because both run as the same user.

**GitHub: git and gh.** If GITHUB_SYSTEM is set, git and `gh` in a workspace use the GitHub token of the vault:

- The server gives each Claude Code process a git configuration. It has priority over each git configuration file.
- git starts the git credential helper for `https://github.com`. The helper gives the token for the operation `get` and keeps no token. It gives no token to another host or protocol.
- git uses HTTPS for a remote with the address `git@github.com:` or `ssh://git@github.com/`. The stored address does not change.
- The command `gh` is a launcher. It gives the token only to the process of the GitHub CLI.
- The helper and the launcher read the token at each use. A new token in the vault needs no restart.
- If the token is not available, the helper and the launcher write the cause to stderr and end with exit code 1. The server starts without a check of the token.
- COMMIT_NAME and COMMIT_EMAIL are the author of the commits. They have priority over the author in a repository.
- If GITHUB_SYSTEM is empty, git and `gh` have no login.
- Each command of a workspace can read the token through the credential daemon. Only the permissions of the token limit the access.

#### Known limits

- The chats of earlier versions directly below WORKSPACE_ROOT are not chats of a user. No list gives them.
- The end of a Claude Code process waits a maximum of DISCONNECT_WAIT (25 s). For a delete of a session, a process that does not end in this time gives `503`, and the session stays. For a select, a settings change and a shutdown, the server continues: such a process can still write an older tag of its chat.
- A select, a new session with an existing chat and a delete of a chat read the whole chat file when its tail has no valid tag, e.g. a chat of another tool or of the server 0.0.3. The server reads a file again only after a change of its size or time.

### 6.2 Component interfaces

| Component | Interface | Used by |
| --- | --- | --- |
| `api` | aiohttp application with the routes of the agent API | `app` |
| `session` | Open and close the process of a session; run a command, interrupt, change the settings, select a chat, delete a session; silence check, heartbeat; state of each session; its part of the environment of Claude Code | `api`, `app` |
| `catalogue` | Create, select, find, bind, list and delete a session with its current chat; list and delete the chats of a user; change the model and the effort of the current chat and the instructions of a session; a new chat after a failed resume | `api`, `session`, `process` |
| `process` | Open and close the process of a session; run a command, interrupt, change the settings, select a chat, silence check | `session` |
| `workspace` | Check the workspace root and a user ID; resolve the workspace of a chat | `catalogue`, `api` |
| `jsontypes` | The JSON value types | all |
| `hub` | Subscribe to a session or to the agent stream, publish, state, status, reply, notice, chat, log; last reply of each session | `api`, `session`, `process` |
| `status` | Status text of a tool, a retry or a stream event | `process` |
| `slash` | Parse a slash command; names from the SDK command list | `process` |
| `settings` | Load the default and local configuration; keys that apply at restart; the credentials section | `app`, `api`, `process` |
| `config` | Configuration file: get, set, items, save; validators | `settings`, `api`, `app`, `session`, `process` |
| `logs` | Logger of a component; set levels; setup; handlers | all |
| `messages` | Validate a message or an event against the schema of the Agent Broker | `api`, `hub`, `app` |
| `sse` | Encode an event | `api` |
| `sysinfo` | Uptime, version, free memory | `app` |
| `integrations.github` | The GitHub values of the configuration and their validators; the git configuration of a Claude Code process; the commands of git and `gh` | `app`, `settings`, Claude Code |
| `app` | Start the server; preload the secrets; read a secret | `__main__` |

## 7. Key flows

### KF-02 — Crash of Claude Code

- **Story, requirements or operations:** `GET /sessions/{id}/events`, `POST /sessions/{id}/commands`

```mermaid
sequenceDiagram
    participant CS as Claude server
    participant CC as Claude Code
    participant AB as Agent Broker
    CC-xCS: process ends
    alt command open in s
        CS-->>AB: session stream of s: notice command_failed (stopped, resumes, send the command again)
    else no command
        CS-->>AB: session stream of s: notice lifecycle (stopped, resumes)
    end
    loop each value of CLAUDE_RESTART_BACKOFF, up to CLAUDE_MAX_RESTARTS in CLAUDE_RESTART_WINDOW
        CS->>CC: start with resume (current chat of s)
    end
    alt resumed
        opt no command was open
            CS-->>AB: session stream of s: notice lifecycle (resumed)
        end
    else limit reached
        CS-->>AB: session stream of s: notice lifecycle (stopped)
    end
```

### KF-03 — Silence restart

- **Story, requirements or operations:** `GET /sessions/{id}/events`, `POST /sessions/{id}/commands`

```mermaid
sequenceDiagram
    participant CC as Claude Code
    participant CS as Claude server
    participant AB as Agent Broker
    Note over CC,CS: command, background turn or task in s, no SDK event for the silence limit
    CS-->>AB: session stream of s: notice command_dropped
    CS->>CC: end the process of s
    opt a stream of s is open
        CS->>CC: start with resume (current chat of s)
    end
```

### KF-06 — Command in a session

- **Story, requirements or operations:** `POST /sessions/{id}/commands`, `GET /sessions/{id}/events`

```mermaid
sequenceDiagram
    participant AB as Agent Broker
    participant CS as Claude server
    participant CC as Claude Code
    participant A as Claude service
    participant W as Workspaces
    AB->>CS: POST /sessions/{id}/commands (command ID, text, mode)
    alt the ID of the last command of s
        CS-->>AB: 202 duplicate
    else the state is working
        CS-->>AB: 409 busy
    else
        CS-->>AB: 202 accepted
        CS->>CC: start with resume, if no process runs
        alt slash command
            CS->>CC: the command, without the prefix /claude and without VOICE_MODE_PREFIX
        else mode voice
            CS->>CC: VOICE_MODE_PREFIX + text
        else mode text
            CS->>CC: text
        end
        loop while Claude Code sends events
            CC->>A: request to the model, HTTPS
            A-->>CC: response of the model
            opt tool call
                CC->>W: read and change files, run git
            end
            CC-->>CS: SDK event, a permission prompt gets allow
            CS-->>AB: status
        end
        CC-->>CS: result
        alt success
            CS-->>AB: reply (command ID, message)
        else error result
            CS-->>AB: notice command_failed (error text)
        end
    end
```

### KF-07 — Change of the current chat

- **Story, requirements or operations:** `POST /sessions/{id}/chat`, `POST /sessions/{id}/commands`, `GET /sessions/{id}/events`

```mermaid
sequenceDiagram
    participant AB as Agent Broker
    participant CS as Claude server
    participant CC as Claude Code
    alt select
        AB->>CS: POST /sessions/{id}/chat (chat, or workspace, model, effort, force)
        alt a command runs
            CS-->>AB: 409 busy
        else other session has the chat, or no such chat of the user
            CS-->>AB: 409 chat_in_use, or 404 not_found
        else
            CS->>CC: end the process of s
            CS->>CS: the chat becomes the current chat, the tag of the session moves
            CS-->>AB: Session
            CS-->>AB: session stream of s: chat
            opt a stream of s is open
                CS->>CC: start in the new chat
            end
        end
    else /clear
        CC-->>CS: messages with a new Claude session ID
        CS->>CS: a new chat in the same workspace becomes the current chat, the tag of the session moves
        CS-->>AB: session stream of s: chat, then the events of the command
    else failed resume
        CS-->>AB: session stream of s: notice lifecycle (new Claude chat)
        CS->>CS: a new chat in the same workspace becomes the current chat
        CS-->>AB: session stream of s: chat
        CS->>CC: start the new chat, the open command goes to it
    end
```

### KF-08 — Start of the server

- **Story, requirements or operations:** none

```mermaid
sequenceDiagram
    participant DK as Docker engine
    participant CS as Claude server
    participant VK as Credential daemon
    DK->>CS: start the container
    CS->>CS: load the configuration, set up the logs, load the schema of the Agent Broker
    break the configuration or the schema does not load
        CS-->>DK: exit code 1
    end
    CS->>VK: preload, get each configured secret, maya-creds, Unix socket
    VK-->>CS: the secrets of the granted vault
    break a secret is missing, or the API login is empty
        CS-->>DK: exit code 1
    end
    CS->>CS: start the agent API
```

## 8. Data model

### 8.1 State of the Claude server

| Item | Where | Content |
| --- | --- | --- |
| Chats | the session store of Claude Code (`.claude/` and `.claude.json` in `HOME`) | Each Claude chat with its workspace folder and its tag: the model, the effort, and the data of the session that has it as its current chat |
| Sessions and chats in memory | memory | Each session and each chat that the server made or changed since its start. Memory wins over the store for these IDs. A new chat before its first command is only here |
| Open session | memory, one for each open session | The `ClaudeSDKClient` and its process, the state (`idle`, `working`, `stopped`), the slash command names, the open streams |
| Last command ID | memory, one for each session | Detects a duplicate command |
| Last reply | memory, one for each session | The reply or the background result, the time when it was ready, the flag "sent" |

The server keeps no status or notice events. It keeps no file of its own.

- The tag of a Claude chat is JSON with exactly these fields: `model` and `effort` (a string or `null`), and `session` (an object or `null`). `null` gives DEFAULT_MODEL (`opus`) or DEFAULT_EFFORT (`medium`).
- `session` holds the data of the session that has the chat as its current chat, with exactly these fields: `id` (the session ID of the agent API), `client` (the client ID), `tools` (a `ToolPolicy`, or `null` for each tool) and `instructions` (a text or `null`). A chat with no session has `session` `null`.
- The user and the workspace of a chat and of its session come from the folder of the chat. The tag does not hold them.
- A tag in another format counts as no tag, also the tag of an earlier version of the server. The server writes its tag over it.
- If two chats have the data of the same session, the chat with the newest change is the current chat. The other chat has no session.

#### Known limits

- The hold of a chat before is in memory only. After a restart, the tag of the chat before gives the same result: the session has that chat again.

### 8.2 Message schemas

The Agent Broker owns the message schema: `messages.schema.json`, the message schema of gustav_agent_broker. This project keeps no copy. The server reads the file from the installed package `gustav_agent_broker_client`, the wheel of the client library of the Agent Broker (section 9.3). A message that does not agree with its schema is an error.

Notice kinds that the Claude server sends, as the broker API of gustav_agent_broker defines them ("Failures"):

| Kind | Meaning |
| --- | --- |
| `lifecycle` | The Claude session started, was resumed, has a new chat ("New Claude chat. Earlier context is lost."), crashed, or stopped, also for a foreign chat (section 6.1). |
| `command_failed` | A command ended with an error result: `text` holds the error text of Claude Code. Or Claude Code stopped during the command (KF-02). |
| `command_dropped` | An interrupt, or the silence check ends the process of the session. The open command is dropped. |
| `background_result` | A background turn ended with a result text (section 6.1). `command_id` is `null`. |

- The session stream also carries the event `chat` with the new current chat at each change (KF-07).

### 8.3 Configuration files

The server has two YAML files:

- The default values: `config/config.yaml` of the project, committed, in the image. It is the reference of the keys. A comment gives the meaning of each setting.
- The local values: `local.yaml` of the configuration folder `${XDG_CONFIG_HOME:-$HOME/.config}/gustav_claude_server/`, on the host. It holds only the keys that differ from the defaults. `PUT /config/{key}` writes only this file. The owner can edit it by hand.

At start, the local values replace the defaults of the same keys. A local key that the defaults do not have is not used. A relative path starts at the folder of the project. The files hold no secrets, only the vault, the systems, the secret keys and the environment variables.

| Section | Content |
| --- | --- |
| `listen` | SERVER_PORT (38444) on SERVER_HOST (`0.0.0.0`) |
| `server` | REPLY_REPLAY (600 s), WORKSPACE_ROOT (`~/workspaces`), SESSION_CLOSE_GRACE (60 s) |
| `claude` | PERMISSION_MODE (`auto`), CLAUDE_MODELS (`opus`, `sonnet`, `haiku`), DEFAULT_MODEL (`opus`), DEFAULT_EFFORT (`medium`), VOICE_MODE_PREFIX, SILENCE_RESTART (3600 s), BACKGROUND_TASK_LIMIT (28800 s), MAX_BUFFER (64 MiB) |
| `watchdog` | HEARTBEAT (60 s), CLAUDE_RESTART_BACKOFF (1, 5, 30 s), CLAUDE_MAX_RESTARTS (3) |
| `logging` | SERVER_LOG_LEVEL (ERROR) of each component. It selects the lines that go to the agent stream. |
| `credentials` | VAULT, CREDENTIAL_SOCKET, and for each secret its system, its key and its environment variable: `{system, key, env}`. The local file gives VAULT and the system of each secret |
| `integrations` | `github`: GITHUB_SYSTEM, GITHUB_KEY (`token`), COMMIT_NAME, COMMIT_EMAIL. The local file gives the system and the author |

### 8.4 Secrets

The server gets its secrets from the credential store of maya-creds (wheel 0.0.6, pinned by URL). The process has one store and one preload. At the start, the server makes the store with the preset `CredentialStoreFactory.default(socket=CREDENTIAL_SOCKET)`. In the preload, it reads each configured secret by VAULT, its system and its key. Later reads give the preloaded values.

- The sources are the credential daemon at CREDENTIAL_SOCKET, then the environment variable of the secret, or the file of `<variable>_FILE`.
- A missing secret stops the start with exit code 1. There is no other fallback.
- An empty API username or API password stops the start with exit code 1.
- The Agent Broker has the same API login in its own vault. The processes of Claude Code do not get the login in their environment.
- The preload removes the variables from the environment of the server. The processes of Claude Code do not get them.

| Secret | Vault key | Environment variable | Used by |
| --- | --- | --- | --- |
| Claude token (from `claude setup-token`) | `token` | `GUSTAV_CLAUDE_SERVER_CLAUDE_CODE_TOKEN` | `session`: the login of Claude Code |
| API username | `username` | `GUSTAV_CLAUDE_SERVER_API_USERNAME` | `api`: the login of the agent API |
| API password | `password` | `GUSTAV_CLAUDE_SERVER_API_PASSWORD` | `api`: the login of the agent API |

- The project names no vault and no system. The local file of the host gives them (section 8.3). The start needs them also without the credential daemon.
- A host without the credential daemon gives the secrets in `gustav_claude_server.env` of the configuration folder, mode 600. The Compose file reads it, if the file exists.
- A host with the credential daemon mounts `/run/maya` read-only with `compose.override.yaml` (section 9.4). Its grants file `maya-creds-vaultkeeper-daemon-grants.override.yaml` grants the vault. The container has no vault and no vault tool.
- The GitHub token is in VAULT, at GITHUB_SYSTEM and GITHUB_KEY (section 6.1, "GitHub: git and gh"). The server does not preload it. It needs the credential daemon: there is no environment variable for this token.

### 8.5 Local files

The local files are in the XDG folders of the host user, below `gustav_claude_server/`. They stay when the image,
the container or the clone changes. The paths below `HOME` in the container are the same as on the host (section 9.4).

| File | Content |
| --- | --- |
| Configuration folder: `local.yaml` | The local configuration values (section 8.3) |
| Configuration folder: `config.env` | The operator values of `prepare.sh` (section 9.4) |
| Configuration folder: `gustav_claude_server.env` | The secrets without the credential daemon (section 8.4) |
| Data folder: `claude/`, `claude.json` | The session store and the settings of Claude Code |
| State folder: `logs/` | Log files with all levels (LOG_FILE_SIZE (5 MB), LOG_FILE_COUNT (5 files)) |

## 9. Deployment

### 9.1 Target environment

The target host: Intel Core Ultra 5 225H, 32 GB, Ubuntu Server 26.04 LTS, Docker Engine with the rootful daemon. Other services run there in their own containers, e.g. the Agent Broker.

### 9.2 Processes and network

- Docker Compose defines the container `gustav_claude_server` with the restart policy `unless-stopped`. Docker starts it again after an end and at boot, unless the owner stopped it.
- The image holds the code. A release builds the image. `deploy.sh` of the deployment project of the host deploys it (section 9.4).
- The Agent Broker restarts the container by its name `gustav_claude_server`.
- The container is in the Docker network `agents` and in no other network. It publishes no port. The server listens on SERVER_HOST (`0.0.0.0`), port SERVER_PORT (38444): each container in `agents` reaches it as `gustav_claude_server:38444`.
- Each request needs the API login (section 8.4). The server has no TLS.
- A run without Docker sets `listen.host` to `127.0.0.1` in `local.yaml`.
- The container runs as the service user of the host, if the host names one (section 9.4). Else it runs as the user of `prepare.sh`. `prepare.sh` gives the UID and the GID.
- The container has a read-only rootfs and `no-new-privileges`. The credential daemon refuses a caller without them.

### 9.3 Dependencies

| Dependency | Container | Use |
| --- | --- | --- |
| `claude-agent-sdk` 0.2.159 | Claude server | Claude Code. The Linux wheel bundles Claude Code. |
| `aiohttp` | Claude server | HTTP server, SSE |
| `ruamel.yaml` | Claude server | Configuration |
| `jsonschema` | Claude server | Check of the messages |
| `gustav-agent-broker-client` (wheel 0.2.0, pinned by URL) | Claude server | The message schema `messages.schema.json`. The tests also use its contract suite of the agent API. |
| maya-creds (wheel 0.0.6, pinned by URL), `cryptography`, `keyring`, `argcomplete` | Claude server | Secrets: the credential store, through the credential daemon or the environment |
| maya-creds-vaultkeeper-daemon | Claude server with a vault | Secrets of the granted vault, through CREDENTIAL_SOCKET |
| `pytest`, `pytest-cov`, `mypy` | Tests | Tests, line coverage and type check |
| Ubuntu packages | Claude server | `python3`, `python3-venv`, `python3-pip`, `ca-certificates`, `git`, and the tools of Claude Code: `nodejs`, `npm`, `build-essential`, `curl`, `ripgrep`, `jq`, `gh`, `unzip`, `zip`, `rsync`, `procps`, `less`, `file`; for media, rendering and a virtual display: `ffmpeg`, `libpango-1.0-0`, `libcairo2`, `xvfb`, `x11-xkb-utils`, `fonts-liberation`, `fonts-dejavu-core`, `fonts-noto-color-emoji`; and the packages of the build argument EXTRA_APT_PACKAGES (empty) |
| Docker Engine, Compose | Host | Container |

- The Agent Broker is a direct dependency: the server implements its agent API. The server does not call the broker.
- The project installs other projects only as release wheels, pinned by URL. The image holds no file of another repository.

### 9.4 Images

- The tag `gustav_claude_server-vX.Y.Z` runs the image release workflow. It runs `run.sh test`, then builds the image `ghcr.io/npstash/gustav_claude_server:X.Y.Z` and `:latest` from the files of the tag, and pushes both with the token of the repository. The tag version must be the version of `pyproject.toml`. The package of the image is public.
- The release has the deploy bundle `gustav_claude_server-deploy-X.Y.Z.tar.gz`, `image-signature.json` and `SHA256SUMS`. The bundle holds `compose.yaml` with the image of its version, `prepare.sh`, the grants file and `image-signature.json`. The grants file of the project names only the repository that signs the image. The workflow signs the image with a GitHub artifact attestation: `image-signature.json` of the release and of the bundle. The daemons of a host accept the container only with it. `deploy.sh` of the deployment project of the host downloads the bundle, checks `SHA256SUMS` and runs `prepare.sh`. Then `docker compose up -d` in the deploy folder starts the container. The deployment project keeps the version for a rollback.
- Only a new release and `deploy.sh` change the code of the container. A restart of the container does not update the code.
- The image holds the files of the repository in `/opt/gustav_claude_server/`. It holds no git data, no secret and no vault.
- Base image: `ubuntu:26.04`. Python 3.14 of Ubuntu; a venv with the pinned requirements.
- The `Dockerfile` names the base image by tag in `BASE_IMAGE`. The release workflow pulls the tag and builds from its digest. The labels `org.opencontainers.image.base.name` and `org.opencontainers.image.base.digest` of the image hold the tag and the digest. Each build upgrades the apt packages from the live Ubuntu archive. For fixes of OS packages, make a new release.
- The image gives the commit, its date and its subject in `GUSTAV_CLAUDE_SERVER_COMMIT`, `GUSTAV_CLAUDE_SERVER_COMMIT_DATE` and `GUSTAV_CLAUDE_SERVER_COMMIT_SUBJECT`. `GET /status` gives them.
- `compose.yaml` defines the container `gustav_claude_server`. It holds no value of a host. `prepare.sh` copies it into the deploy folder `${HOME}/containers/gustav_claude_server/` and writes `.env` beside it. Run `prepare.sh` as the user that deploys, not as root.
- `HOME` is a tmpfs: `/home/gustav_claude_server`. The mounts below it have the same path as on the host.
- `/tmp` is a tmpfs of the process user: Claude Code and the tools of the sessions write there. The rootfs is read-only.

| Mount (host → container) | Use |
| --- | --- |
| `${HOST_CONFIG_HOME}/gustav_claude_server/` → `~/.config/gustav_claude_server/` | Configuration, read-write |
| `${HOST_DATA_HOME}/gustav_claude_server/claude/` → `~/.claude/` | Session store of Claude Code |
| `${HOST_DATA_HOME}/gustav_claude_server/claude.json` → `~/.claude.json` | Settings of Claude Code |
| `${HOST_STATE_HOME}/gustav_claude_server/` → `~/.local/state/gustav_claude_server/` | Log files |
| GUSTAV_CLAUDE_SERVER_WORKSPACES (default: `workspaces/` of the data folder) → WORKSPACE_ROOT (`~/workspaces`) | The user roots and their workspaces: `<user_id>/<workspace>` |
| `compose.override.yaml` of a host with the credential daemon: `/run/maya/` → `/run/maya/` | Socket of the credential daemon, read-only |

- The host path of the workspaces is GUSTAV_CLAUDE_SERVER_WORKSPACES in `config.env` of the configuration folder. It must be absolute.
- The folder of a user root has the user ID as its name. `POST /sessions` with `force` makes it.
- Claude Code finds the chats of a folder by the path of the folder. A chat keeps the path of its folder at its start. A workspace folder that moves into a user root does not take its chats with it: the server does not list them.
- Migration: an old workspace folder directly below WORKSPACE_ROOT whose name is a valid user ID becomes the user root of that user. Its files are then in a user root, not in a workspace. Move or rename such a folder before the first start of the server 0.1.0.
- `prepare.sh` makes the host folders and the file `claude.json`. It writes `HOST_UID`, `HOST_GID`, `HOST_CONFIG_HOME`, `HOST_DATA_HOME`, `HOST_STATE_HOME` and GUSTAV_CLAUDE_SERVER_WORKSPACES into `.env`. With `--override FILE`, it copies the file as `compose.override.yaml`.
- Service user: `SERVICE_USER` of `config/service.env` in the folder of FILE. The process then runs as the service user, and the host folders are the XDG folders of the service user. `prepare.sh` makes them with `sudo -u`. The deploy folder stays in the home of the user that runs `prepare.sh`.
- Grants files: `prepare.sh` copies `hostops-grants.yaml` and `maya-creds-vaultkeeper-daemon-grants.yaml` of the project, and each `.override.yaml` of the folder of FILE, into the deploy folder, mode 644. It replaces each `${NAME}` with its value in `.env`. It also copies `image-signature.json` of the bundle.
- First start on a host: put the Claude token into the vault, or into the env file (section 8.4). Give VAULT and the system of the secret in `local.yaml`. Then deploy the release with `deploy.sh`.

## 10. Open issues

- **DESIGN-OI-01** — No separation of the users: each Claude Code process can read each folder below WORKSPACE_ROOT and each stored chat of each user ([#16](https://github.com/npstash/gustav_agent_broker/issues/16) of the Agent Broker).
- **DESIGN-OI-05** — The lookup of a session needs a change: a read of an unknown session ID reads the whole file of each chat of a user with no tag in the tail ([#4](https://github.com/npstash/gustav_claude_server/issues/4)).
- **DESIGN-OI-06** — The delete of a session needs a change: a deleted session can come back after a restart. This occurs when the tag change of its chat before failed and that tag left the last 64 KB of the chat file ([#5](https://github.com/npstash/gustav_claude_server/issues/5)).
- **DESIGN-OI-09** — No separation of the secrets of the server from the agents: the design does not keep the Claude token, the API login and the GitHub token from a command that an agent runs in the container. The separation of the agents is the place of the solution ([#16](https://github.com/npstash/gustav_agent_broker/issues/16) of the Agent Broker).
- **DESIGN-OI-10** — No means that keeps a secret out of a log line, an error text or a `log` event. A log line can hold the error text of a library or of Claude Code. Each `log` event of the agent stream carries a log line to a client. The git credential helper and the launcher of `gh` write the cause of an error to stderr ([#35](https://github.com/npstash/gustav_claude_server/issues/35)).

## 11. Default values

| Name | Default | Unit | Configuration key | Meaning |
| --- | --- | --- | --- | --- |
| SERVER_HOST | `0.0.0.0` | — | `listen.host` | Address of the agent API: each address of the container |
| SERVER_PORT | 38444 | — | `listen.port` | Port of the agent API |
| WORKSPACE_ROOT | `~/workspaces` | — | `server.workspace_root` | Root of the user roots |
| DISCONNECT_WAIT | 25 | s | — | Longest wait for the end of a Claude Code process |
| SESSION_CLOSE_GRACE | 60 | s | `server.session_close_grace_s` | Time before the process of an unused session ends |
| SERVER_LOG_LEVEL | ERROR | — | `logging.levels.[component]` | Default log level of each server component |
| LOG_EVENT_RATE | 20 | events/s | — | Maximum log events that the server sends in each second |
| COMMIT_SUBJECT_MAX | 80 | characters | — | Maximum length of the commit subject in the version of `GET /status` |
| LOG_FILE_SIZE | 5 | MB | — | Size of a log file before a new file starts |
| LOG_FILE_COUNT | 5 | files | — | Old log files kept |
| HEARTBEAT | 60 | s | `watchdog.heartbeat_s` | Interval of the health line |
| VAULT | empty | — | `credentials.vault` | The name of the vault of the secrets. The local file of the host gives it |
| CREDENTIAL_SOCKET | empty | — | `credentials.socket` | The socket of the credential daemon, e.g. `/run/maya/maya-creds-vaultkeeper-daemon.sock`. Empty: no credential daemon, or the socket of `CREDS_TRANSPORT_SOCKET` |
| GITHUB_SYSTEM | empty | — | `integrations.github.system` | The system of the GitHub token in VAULT. Empty: git and `gh` have no login |
| GITHUB_KEY | `token` | — | `integrations.github.key` | The key of the GitHub token |
| COMMIT_NAME | empty | — | `integrations.github.commit_name` | The author name of the commits |
| COMMIT_EMAIL | empty | — | `integrations.github.commit_email` | The author email of the commits |
| CLAUDE_MODELS | `opus`, `sonnet`, `haiku` | — | `claude.models` | The models of `GET /models`: aliases or full model IDs of Claude Code |
| DEFAULT_MODEL | `opus` | — | `claude.default_model` | The default of `GET /models`, and the model of a chat with no model in its tag. DEFAULT_MODEL of the Agent Broker |
| DEFAULT_EFFORT | `medium` | — | `claude.default_effort` | The default of `GET /efforts`, the effort of a new chat that gives none, and of a chat with no effort in its tag. DEFAULT_EFFORT of the Agent Broker |
| VOICE_MODE_PREFIX | `[Voice mode]` | — | `claude.voice_mode_prefix` | Line before the text of a voice command: the marker of a spoken command. The client gives the instructions for spoken commands with the session |
| PERMISSION_MODE | `auto` | — | `claude.permission_mode` | Permission mode of Claude Code |
| CLAUDE_RESTART_BACKOFF | 1, 5, 30 | s | `watchdog.claude_restart_backoff_s` | Waits before the resumes after a crash |
| CLAUDE_MAX_RESTARTS | 3 | — | `watchdog.claude_max_restarts` | Maximum failures of one session in CLAUDE_RESTART_WINDOW |
| CLAUDE_RESTART_WINDOW | 10 | min | — | Time window of CLAUDE_MAX_RESTARTS |
| SILENCE_RESTART | 3600 | s | `claude.silence_restart_s` | Time without SDK events that ends the process of a session |
| BACKGROUND_TASK_LIMIT | 28800 | s | `claude.background_task_limit_s` | While a task of Claude Code runs, the silence limit is the larger of this and SILENCE_RESTART |
| MAX_BUFFER | 64 | MiB | `claude.max_buffer_mb` | Largest message that the server accepts from Claude Code |
