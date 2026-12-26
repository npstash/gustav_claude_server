# ADR-20261214-session_chat_user: Sessions, chats and users

- SDD template version: 2
- ADL entry: `20261214-01` in [ADL.md](../ADL.md)
- Name: Nestor
- Commit: 9b7bf28877b8
- Status: Accepted

## Context

The agent API of the Agent Broker 0.1.0 separates the session and the chat, and adds users. Its design is the source of the rules for the clients.

Before this change, a session of the Claude server was one Claude chat. The session owned its workspace, its model and its effort. A tag in the Claude chat file connected the chat to the session. The tag held the client, the model, the effort, the tool policy and the instructions. After `/clear` or a failed resume, the tag moved to the new Claude chat. The old chat became a session of its own with no tag. The workspaces were folders directly below WORKSPACE_ROOT. The server had no users.

## Decision

- A session has a client ID, a user, a tool policy, instructions and exactly one current chat. The session ID never changes.
- A chat is a Claude chat. Its ID is the Claude session ID. The server makes the ID of a new chat. Claude Code starts the new chat with this ID.
- A chat has a user, a workspace, a model and an effort. It keeps its workspace for its whole life.
- The folder of a chat is WORKSPACE_ROOT/`<user>`/`<workspace>`. The user root is not a workspace. `force` makes the user root and the workspace folder. The rules for names, symbolic links and paths outside the root apply at both levels.
- A chat belongs to the user whose user root holds its folder. A chat of another tool in a workspace of a user is a chat of that user.
- A chat with a folder outside each workspace of a user is not listed and cannot be selected. This includes the chats of earlier versions directly below WORKSPACE_ROOT.
- The tag of a chat holds its model and its effort. While the chat is the current chat of a session, the tag also holds the data of the session. At each change of the current chat, the data of the session moves to the tag of the new chat. The server keeps no file of its own.
- A change of the current chat ends the Claude Code process of the session. The next process starts in the new chat, also in another folder. A select while a command runs gets `409` `busy`.
- A new chat lives only in memory until its first command. Until then, the chat before keeps the session in its tag.
- `/clear` and a failed resume give the session a new chat in the same workspace. The session stream gets the event `chat`.
- Nothing separates the users. Each Claude Code process can read each folder and each stored chat ([#16](https://github.com/npstash/gustav_agent_broker/issues/16) of the Agent Broker).

## Consequences

- The agent API of the server is not compatible with the server 0.0.3. The server 0.1.0 needs the Agent Broker 0.1.0 and the client library 0.1.0.
- The tag of the server 0.0.3 counts as no tag. A chat with such a tag has the default model and effort and no session.
- The existing workspaces directly below WORKSPACE_ROOT are not workspaces of a user. Their chats are not listed. Claude Code finds a chat by the path of its folder. A folder that moves into a user root does not take its chats with it.
- A restart loses a new chat that had no command. A session whose new current chat had no command has its chat before again after a restart.
- A select ends each task of Claude Code that runs in the session.
- A delete of a session stops a command that runs, as an interrupt does. The server ends the Claude Code process before it changes a tag.
- An old workspace folder directly below WORKSPACE_ROOT whose name is a valid user ID becomes the user root of that user.
- Until the tag of a new current chat is written, the session holds its chat before. No other session can take or delete that chat.
