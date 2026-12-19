#!/bin/sh
# Claude Code starts each Bash command, hook and stdio MCP server with this script. The command is the first argument.
# Run the command without the Claude token in its environment.
exec env -u CLAUDE_CODE_OAUTH_TOKEN /bin/bash -c "$1"
