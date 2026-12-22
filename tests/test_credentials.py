"""Tests of the secrets: the credentials section of local.yaml and the credential store of maya-creds.

The system names are invented. The fake store of the fixture ``credential_store`` stands for the credential daemon
and the vault.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from maya_creds import CredentialStore, SecretNotFoundError

from gustav_claude_server import app as app_module
from gustav_claude_server import config as cfg
from gustav_claude_server import logs, settings
from gustav_claude_server.settings import Credentials, SecretName
from helpers import API_PASSWORD, API_USERNAME, CREDENTIALS, TOKEN

LOCAL = """\
credentials:
  vault: vault-example
  socket: /run/example/maya-creds-vaultkeeper-daemon.sock
  secrets:
    claude_code_token: {system: "Example Claude 01"}
    api_username: {system: "Example API 01"}
    api_password: {system: "Example API 01"}
listen:
  extra: 1
"""


def write_local(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "local.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_committed_configuration_has_no_vault_and_no_system() -> None:
    creds = settings.credentials(settings.load(local_path=None))
    assert creds.vault == "" and creds.socket == ""
    assert creds.secrets == {name: dataclasses.replace(ref, system="") for name, ref in CREDENTIALS.secrets.items()}


def test_local_file_gives_the_vault_the_socket_and_the_system(tmp_path: Path) -> None:
    conf = settings.load(local_path=write_local(tmp_path, LOCAL))
    # A new key below a section without a validator stays unknown.
    assert conf.unknown_keys == ["listen.extra"]
    assert settings.credentials(conf) == dataclasses.replace(
        CREDENTIALS, socket="/run/example/maya-creds-vaultkeeper-daemon.sock")


@pytest.mark.parametrize("text", [
    "credentials:\n  secrets:\n    claude_code_token: {entry: x}\n",
    "credentials:\n  secrets:\n    claude_code_token: {system: x, key: \"\", env: X}\n",
])
def test_wrong_secret_reference_stops_the_start(tmp_path: Path, text: str) -> None:
    with pytest.raises(cfg.ConfigError):
        settings.load(local_path=write_local(tmp_path, text))


def test_socket_must_be_an_absolute_path(tmp_path: Path) -> None:
    with pytest.raises(cfg.ConfigError, match="absolute"):
        settings.load(local_path=write_local(tmp_path, "credentials:\n  socket: run/daemon.sock\n"))


def test_store_gives_the_preloaded_value_of_each_secret(credential_store: CredentialStore) -> None:
    assert app_module.read_secret(credential_store, CREDENTIALS, SecretName.CLAUDE_CODE_TOKEN) == TOKEN


def test_api_login_comes_from_the_store(credential_store: CredentialStore) -> None:
    login = app_module.api_login(credential_store, CREDENTIALS)
    assert (login.username, login.password) == (API_USERNAME, API_PASSWORD)


def test_empty_api_login_is_refused(credential_store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def read(store: CredentialStore, creds: Credentials, name: SecretName) -> str:
        return "" if name == SecretName.API_PASSWORD else "value"

    monkeypatch.setattr(app_module, "read_secret", read)
    with pytest.raises(app_module.LoginError, match="empty"):
        app_module.api_login(credential_store, CREDENTIALS)


def test_missing_api_login_ends_the_start_with_exit_code_1(tmp_path: Path, credential_store: CredentialStore,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    def open_store(creds: Credentials) -> CredentialStore:
        # The vault has no API login: the preload of the real store raises the same error.
        ref = dataclasses.replace(creds.secrets[SecretName.API_PASSWORD], system="No such system")
        app_module.read_secret(credential_store, dataclasses.replace(
            CREDENTIALS, secrets={SecretName.API_PASSWORD: ref}), SecretName.API_PASSWORD)
        return credential_store

    log_file = tmp_path / "start.log"
    monkeypatch.setattr(settings, "LOG_FILE", log_file)
    conf = settings.load(local_path=write_local(tmp_path, LOCAL))
    monkeypatch.setattr(settings, "load", lambda: conf)
    monkeypatch.setattr(app_module, "open_store", open_store)
    try:
        assert app_module.main() == 1
        text = log_file.read_text(encoding="utf-8")
    finally:
        logs.setup({}, None)
    assert "ERROR" in text and "Start failed" in text


def test_missing_secret_raises(credential_store: CredentialStore) -> None:
    ref = dataclasses.replace(CREDENTIALS.secrets[SecretName.CLAUDE_CODE_TOKEN], key="no_such_key")
    creds = dataclasses.replace(CREDENTIALS, secrets={SecretName.CLAUDE_CODE_TOKEN: ref})
    with pytest.raises(SecretNotFoundError):
        app_module.read_secret(credential_store, creds, SecretName.CLAUDE_CODE_TOKEN)


def test_missing_secret_ends_the_start_with_exit_code_1(tmp_path: Path, credential_store: CredentialStore,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    def open_store(creds: Credentials) -> CredentialStore:
        # The fake store does not hold the key: the same error as a preload of the real store.
        ref = dataclasses.replace(creds.secrets[SecretName.CLAUDE_CODE_TOKEN], key="no_such_key")
        app_module.read_secret(credential_store, dataclasses.replace(
            CREDENTIALS, secrets={SecretName.CLAUDE_CODE_TOKEN: ref}), SecretName.CLAUDE_CODE_TOKEN)
        return credential_store

    log_file = tmp_path / "start.log"
    monkeypatch.setattr(settings, "LOG_FILE", log_file)
    conf = settings.load(local_path=write_local(tmp_path, LOCAL))
    monkeypatch.setattr(settings, "load", lambda: conf)
    monkeypatch.setattr(app_module, "open_store", open_store)
    try:
        assert app_module.main() == 1
        text = log_file.read_text(encoding="utf-8")
    finally:
        logs.setup({}, None)
    assert "ERROR" in text and "Start failed" in text


def test_empty_api_login_ends_the_start_with_exit_code_1(tmp_path: Path, credential_store: CredentialStore,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    def read(store: CredentialStore, creds: Credentials, name: SecretName) -> str:
        return "" if name == SecretName.API_USERNAME else "value"

    log_file = tmp_path / "start.log"
    monkeypatch.setattr(settings, "LOG_FILE", log_file)
    conf = settings.load(local_path=write_local(tmp_path, LOCAL))
    monkeypatch.setattr(settings, "load", lambda: conf)
    monkeypatch.setattr(app_module, "open_store", lambda creds: credential_store)
    monkeypatch.setattr(app_module, "read_secret", read)
    try:
        assert app_module.main() == 1
        text = log_file.read_text(encoding="utf-8")
    finally:
        logs.setup({}, None)
    assert "Start failed" in text and "empty username or password" in text
