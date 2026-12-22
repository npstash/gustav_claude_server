"""The credential helper of git. Git starts it with the operation as the argument: get, store or erase.

Git writes the request to stdin, one key=value in each line. For get, the helper writes the user name and the token
to stdout, only for https://github.com. The other operations do nothing: the helper keeps no token.
"""
from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from typing import TextIO

from maya_creds import CredentialStoreError

from ...config import ConfigError
from .access import NoLoginError, read_token

HOST = "github.com"
# GitHub ignores the user name of a token.
USER_NAME = "x-access-token"


def parse_request(lines: Iterable[str]) -> dict[str, str]:
    request: dict[str, str] = {}
    for line in lines:
        text = line.rstrip("\n")
        if not text:
            break
        key, _, value = text.partition("=")
        request[key] = value
    return request


def answer(operation: str, stdin: Iterable[str], stdout: TextIO, stderr: TextIO,
           token_source: Callable[[], str]) -> int:
    """Answer one request of git. Give the exit code."""
    request = parse_request(lines=stdin)
    if operation != "get" or request.get("protocol") != "https" or request.get("host") != HOST:
        return 0
    try:
        token = token_source()
    except (NoLoginError, ConfigError, CredentialStoreError, OSError) as exc:
        stderr.write(f"git credential helper: no GitHub token: {exc}\n")
        return 1
    stdout.write(f"username={USER_NAME}\npassword={token}\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(answer(operation=sys.argv[1] if len(sys.argv) > 1 else "", stdin=sys.stdin, stdout=sys.stdout,
                    stderr=sys.stderr, token_source=read_token))
