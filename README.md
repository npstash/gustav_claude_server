# gustav_claude_server

The Claude server: the agent for Claude Code behind the Agent Broker. It runs one Claude Code process for each open session through the Claude Agent SDK, and gives the agent API of the Agent Broker over HTTP.

- Design: [sdd/DESIGN.md](sdd/DESIGN.md)

The server runs in a Docker container in the Docker network `agents`. Other containers in that network reach it as
`gustav_claude_server:38444`. The Agent Broker reaches it through its forwarder in that network. Each request needs the API login, with HTTP basic authentication. The vault of the host
gives the login: the secrets `api_username` and `api_password` in the configuration of the host.

A run without Docker sets `listen.host` to `127.0.0.1` in `local.yaml`. Else the server listens on each address of
the machine.

## Tests

Test plan: [sdd/STP.md](sdd/STP.md)
