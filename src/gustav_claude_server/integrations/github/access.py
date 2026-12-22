"""Read the GitHub token from the credential store. The helper of git and the launcher of gh use it."""
from __future__ import annotations

from maya_creds import CredentialStoreFactory

from ... import settings
from .config import github_config


class NoLoginError(Exception):
    """The configuration names no system for GitHub."""


def read_token() -> str:
    """The token, read at each call: a new token in the vault applies at the next command.

    It raises NoLoginError, ConfigError or CredentialStoreError.
    """
    conf = settings.load()
    github = github_config(conf)
    if not github.system:
        raise NoLoginError("integrations.github.system is empty")
    creds = settings.credentials(conf)
    store = CredentialStoreFactory.default(socket=creds.socket)
    return store.get_secret(vault=creds.vault, system=github.system, key=github.key)
