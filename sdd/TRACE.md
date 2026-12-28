# Requirement Trace (TRACE) — Claude server

**SDD template version:** 2/Service

## Terms

None.

## 1. Requirements

| DESIGN item | Container | Component | Module |
| --- | --- | --- | --- |
| DESIGN 6.1 | Claude server | — | — |
| DESIGN 6.1: Agent API | Claude server | `api` | — |
| DESIGN 6.1: Commands | Claude server | `process` | — |
| DESIGN 6.1: Commands | Claude server | `status` | — |
| DESIGN 6.1: Commands | Claude server | `slash` | — |
| DESIGN 6.1: Change of the current chat | Claude server | `catalogue` | — |
| DESIGN 6.1: Change of the current chat | Claude server | `process` | — |
| DESIGN 6.1: Deletion of a user | Claude server | `catalogue` | — |
| DESIGN 6.1: Deletion of a user | Claude server | `session` | — |
| DESIGN 6.1: Deletion of a user | Claude server | `workspace` | — |
| DESIGN 6.1: Configuration | Claude server | `settings` | — |
| DESIGN 6.1: Configuration | Claude server | `config` | — |
| DESIGN 6.1: Configuration | Claude server | `app` | — |
| DESIGN 6.1: Command line | host | — | `run.sh` |
| DESIGN 6.1: Command line | host | — | `prepare.sh` |
| DESIGN 6.1: Claude Code: Claude Agent SDK | Claude server | `process` | — |
| DESIGN 6.1: Claude Code: Claude Agent SDK | Claude server | `session` | — |
| DESIGN 6.1: Claude Code: Claude Agent SDK | Claude server | `app` | — |
| DESIGN 6.1: Claude Code: Claude Agent SDK | Claude server | `integrations.github` | — |
| DESIGN 6.1: Credentials of the workspaces | Claude server | `session` | — |
| DESIGN 6.1: Credentials of the workspaces | Claude server | — | `src/gustav_claude_server/shell_prefix.sh` |
| DESIGN 6.1: GitHub: git and gh | Claude server | `integrations.github` | — |
| DESIGN 6.2: api | Claude server | `api` | — |
| DESIGN 6.2: session | Claude server | `session` | — |
| DESIGN 6.2: catalogue | Claude server | `catalogue` | — |
| DESIGN 6.2: process | Claude server | `process` | — |
| DESIGN 6.2: workspace | Claude server | `workspace` | — |
| DESIGN 6.2: jsontypes | Claude server | `jsontypes` | — |
| DESIGN 6.2: hub | Claude server | `hub` | — |
| DESIGN 6.2: status | Claude server | `status` | — |
| DESIGN 6.2: slash | Claude server | `slash` | — |
| DESIGN 6.2: settings | Claude server | `settings` | — |
| DESIGN 6.2: config | Claude server | `config` | — |
| DESIGN 6.2: logs | Claude server | `logs` | — |
| DESIGN 6.2: messages | Claude server | `messages` | — |
| DESIGN 6.2: sse | Claude server | `sse` | — |
| DESIGN 6.2: sysinfo | Claude server | `sysinfo` | — |
| DESIGN 6.2: integrations.github | Claude server | `integrations.github` | — |
| DESIGN 6.2: app | Claude server | `app` | — |
| DESIGN 8.1 | Claude server | `catalogue` | — |
| DESIGN 8.1 | Claude server | `process` | — |
| DESIGN 8.1 | Claude server | `hub` | — |
| DESIGN 8.2 | Claude server | `messages` | — |
| DESIGN 8.3 | Claude server | `config` | — |
| DESIGN 8.3 | Claude server | `settings` | — |
| DESIGN 8.3 | Claude server | — | `config/config.yaml` |
| DESIGN 8.4 | Claude server | `app` | — |
| DESIGN 8.4 | Claude server | `settings` | — |
| DESIGN 8.4 | host | — | `compose.yaml` |
| DESIGN 8.5 | Claude server | `settings` | — |
| DESIGN 8.5 | Claude server | `logs` | — |
| DESIGN 8.5 | host | — | `compose.yaml` |
| DESIGN 8.5 | host | — | `prepare.sh` |

## 2. Open issues

None.
