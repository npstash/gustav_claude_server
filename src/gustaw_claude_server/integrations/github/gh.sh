#!/bin/sh
# The command gh of the image: /usr/local/bin/gh is a link to this file, before /usr/bin/gh in the PATH.
# -I: Python does not load modules from the current folder, which is a workspace.
exec /opt/venv/bin/python -I -m gustaw_claude_server.integrations.github.gh "$@"
