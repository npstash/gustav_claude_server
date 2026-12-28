# Releases

## 0.2.0 — 2026-12-28 — 9cc9de3d77ee

### Functional changes
- The field `user` and the query parameter `user` are `user_id` in the agent API. The old names are removed. The server needs the Agent Broker 0.2.0.
- `GET /workspaces?user_id=` lists the workspaces of a user, also a workspace with no chat.
- `DELETE /users/{user_id}` deletes the sessions, the chats, the Claude data and the workspace folders of a user.

## 0.1.7 — 2026-12-28 — c6394f9b90fc

### Functional changes
- The release signs the image with a GitHub artifact attestation, `image-signature.json`. `prepare.sh` copies it into the deploy folder.
- The host mounts `/run/maya` in place of `/run/gustav`: the sockets of the host daemons moved. Change the mount in `compose.override.yaml` and `credentials.socket`.
- The labels `org.opencontainers.image.base.name`, `org.opencontainers.image.base.digest` and `org.opencontainers.image.created` replace the labels `gustav.base.image` and `gustav.build.time`.

## 0.1.6 — 2026-12-22 — b2e405d97f94

### Functional changes
- The server uses the credential store of maya-creds 0.0.6. The image contains the wheel `maya-creds`.
- The server needs the credential daemon `maya-creds-vaultkeeper-daemon`. Its socket is `/run/gustav/maya-creds-vaultkeeper-daemon.sock`. Set `credentials.socket` to this path.
- The grants file of the credential daemon has the new name `maya-creds-vaultkeeper-daemon-grants.yaml`, and its override file has the name `maya-creds-vaultkeeper-daemon-grants.override.yaml`. `prepare.sh` writes the grants files for the daemon `maya-creds-vaultkeeper-daemon`.
- With an empty `credentials.socket`, the server uses the socket of `CREDS_TRANSPORT_SOCKET`.

## 0.1.5 — 2026-12-21 — 8c096c850ee1

### Functional changes
- The agent API needs HTTP basic authentication. The login comes from the vault: the secrets `api_username` and `api_password`. A request without the login gets 401. The server does not start without the login.
- The container is in the Docker network `gustav` and has no host network. Other containers in `gustav` reach the server as `gustav_claude_server:38444`.
- The server listens on each address of its container by default. A run without Docker sets `listen.host` to `127.0.0.1`.

## 0.1.4 — 2026-12-19 — 38b8f32020ce

### Functional changes
- The project has the new name gustav. The image is `ghcr.io/npstash/gustav_claude_server`, and the service, its environment variables and its folders use the name `gustav_claude_server`.

## 0.1.3 — 2026-12-17 — bfdfd447c338

### Functional changes
- The start of a thinking block gives the fixed status "thinking".

### Bug fixes
- A status never holds text of the response. The voice client does not speak the start of a reply two times.

## 0.1.2 — 2026-12-16 — 41171a37186b

### Functional changes
- Docker gives the container 30 s to stop, not 20 s. The Claude Code processes of the sessions can end first.

## 0.1.1 — 2026-12-16 — c42a4e5a4839

### Functional changes
- Git and gh in the workspaces use a GitHub token from the vault over HTTPS.
- Git uses HTTPS also for a GitHub remote with an SSH address.
- The commits of the workspaces have the configured name and e-mail address as their author.
- A missing GitHub token does not stop the start of the server.
- The image has more tools for the workspaces: gh, ffmpeg, a virtual display, fonts, graphics libraries, zip and rsync.

## 0.1.0 — 2026-12-14 — 4a3f3d25f0a7

### Functional changes
- A session has a user, the instructions of its client and exactly one current chat.
- A chat has a user, a workspace, a model and an effort. Its folder is `WORKSPACE_ROOT/<user>/<workspace>`.
- A client can list the chats of a user, select a chat for a session and start a new chat.
- `/clear` and a failed resume give the session a new chat in the same workspace and the event `chat`.
- The server does not list a chat of an earlier version outside the workspaces of the user.
- A request for a chat that another session uses gets `chat_in_use`.
- A delete of a session whose Claude Code process does not end gives 503 `agent_unavailable`.
- The server uses the client library 0.1.0 of the Agent Broker.

## 0.0.3 — 2026-12-14 — 1faa8760ba56

### Functional changes
- A session keeps the instructions of its client. They go to the end of the system prompt of Claude Code.
- The new key `claude.max_buffer_mb` sets the largest message of Claude Code. The default is 64 MiB.
- `claude.voice_mode_prefix` has the short default `[Voice mode]`. The client gives the instructions for a spoken command.
- Each log record is one line.
- The server uses the client library 0.0.3 of the Agent Broker.

### Bug fixes
- A large message of Claude Code, e.g. an image from a Read, does not end Claude Code.
- A stop of Claude Code during a command gives one notice. The notice tells the client to send the command again.
- Each status and notice that the server writes has the language `en`.

## 0.0.2 — 2026-12-11 — abb4d3c44a8b

### Functional changes
- The server needs a credential daemon of maya-auth 0.0.5.

## 0.0.1 — 2026-12-11 — c7627d0d28a0

### Functional changes
- The server gives the agent API of the Agent Broker over HTTP.
- Each open session has its own Claude Code process, with a watchdog and a restart after silence.
- Each session has its model, effort and tool policy.
- The server sends short status texts for speech, a status for each API retry and the results of background tasks.
- The server gets its secrets from the credential store of maya-auth 0.0.4.
- A version tag publishes the image and a release with the deploy bundle.
