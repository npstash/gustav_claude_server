"""Start the GitHub CLI with the token in the environment of its process only."""
from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from maya_creds import CredentialStoreError

from ...config import ConfigError
from .access import NoLoginError, read_token

GH = "/usr/bin/gh"


def gh_env(environ: Mapping[str, str], token_source: Callable[[], str]) -> dict[str, str]:
    """The environment of gh. Without a configured login, gh starts without a token."""
    env = dict(environ)
    # The home folder of the container is not writable for gh.
    env.setdefault("GH_CONFIG_DIR", str(Path(tempfile.gettempdir()) / "gh-config"))
    env.setdefault("GH_NO_UPDATE_NOTIFIER", "1")
    env.setdefault("GH_PROMPT_DISABLED", "1")
    try:
        env["GH_TOKEN"] = token_source()
    except NoLoginError:
        pass
    return env


def main() -> int:
    try:
        env = gh_env(environ=os.environ, token_source=read_token)
    except (ConfigError, CredentialStoreError, OSError) as exc:
        sys.stderr.write(f"gh: no GitHub token: {exc}\n")
        return 1
    os.execve(GH, [GH, *sys.argv[1:]], env)


if __name__ == "__main__":
    sys.exit(main())
