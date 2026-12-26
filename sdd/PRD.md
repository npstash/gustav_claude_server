# Product Requirements Document (PRD) — Claude server

**SDD template version:** 2/Service

## Terms

- **Agent API:** The HTTP API that gustav_agent_broker defines for an agent. The Claude server implements it.
- **Client:** A program that uses the Agent Broker, e.g. the voice client of voice_code.
- **Session:** The work of one client and one user with the server. Each session has exactly one current chat.
- **Chat:** A Claude chat in a workspace of its user.
- **Current chat:** The chat of a session in whose workspace the Claude Code process of the session runs.
- **Workspace:** One folder of a user in which Claude Code works.

## 1. Goal and context

- **Vision:** The Claude server runs Claude Code for the clients of the Agent Broker.

The Claude server is an agent behind the Agent Broker. The Agent Broker (project gustav_agent_broker) defines the agent API and the message schema. The server came from the project voice_code. A client, e.g. the voice client of voice_code, sees the server only as the agent `claude` of the broker.

## 4. Scope

### In scope

- The server holds the sessions and the chats of several users.
- A chat is a Claude chat in a workspace folder of its user.
- Each session has exactly one current chat.
- While a session is open, it has its own Claude Code process in the folder of its current chat.

### Out of scope (non-goals)

- Audio and Discord.

## 6. Drivers

- **D-02** — The server holds secrets of other systems. No image, repository file, log or client gets them.
- **D-03** — A fault in the container of the server must not give access to the host.

## 7. Constraints

- **C-01** — The Claude service is the only remote service for the conversation. GitHub is used for git.
- **C-02** — Only the Agent Broker calls the server. The server implements the agent API of the Agent Broker.
- **C-03** — Claude Code runs only through the Claude Agent SDK for Python, never by UI automation.
- **C-04** — The server does not check the user that a caller names. The client proves the user.

## 8. Open issues

None.
