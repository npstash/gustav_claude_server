# Product Requirements Document (PRD) — Claude server

**SDD template version:** 2

## Terms

- **Agent Broker:** The service of the project gustav_agent_broker. It gives one API for several agents to its clients, and it calls the Claude server.
- **Agent API:** The HTTP API that gustav_agent_broker defines for an agent. The Claude server implements it.
- **Client:** A program that uses the Agent Broker, e.g. the voice client of voice_code.
- **Claude Code:** The agent program of Anthropic. The Claude Agent SDK starts it as a process.
- **Claude service:** The service of Anthropic with the model behind Claude Code.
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

- **D-01** — All components are free.

## 7. Constraints

- **C-01** — The Claude service is the only remote service for the conversation. GitHub is used for git.
- **C-02** — Only the Agent Broker calls the server. The server implements the agent API of the Agent Broker.
- **C-03** — Claude Code runs only through the Claude Agent SDK for Python, never by UI automation.

## 8. Open issues

None.
