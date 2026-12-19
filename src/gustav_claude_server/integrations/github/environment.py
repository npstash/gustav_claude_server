"""The git configuration of the Claude Code processes, in environment variables. It changes no file."""
from __future__ import annotations

import shlex
import sys

from .config import GitHubConfig

HTTPS_URL = "https://github.com/"
SSH_URLS = ("git@github.com:", "ssh://git@github.com/")


def git_env(github: GitHubConfig) -> dict[str, str]:
    """The variables GIT_CONFIG_*. Git gives them priority over each configuration file."""
    entries: list[tuple[str, str]] = []
    if github.system:
        # -I: Python does not load modules from the current folder, which is a workspace.
        helper = f"!{shlex.quote(sys.executable)} -I -m {__package__}.git_credential"
        # The empty value removes the helpers of the configuration files.
        entries += [("credential.https://github.com.helper", ""), ("credential.https://github.com.helper", helper)]
        # The container has no SSH key: git uses HTTPS for a remote with an SSH address.
        entries += [(f"url.{HTTPS_URL}.insteadOf", url) for url in SSH_URLS]
    if github.commit_name:
        entries.append(("user.name", github.commit_name))
    if github.commit_email:
        entries.append(("user.email", github.commit_email))
    if not entries:
        return {}
    env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": str(len(entries))}
    for number, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{number}"] = key
        env[f"GIT_CONFIG_VALUE_{number}"] = value
    return env
