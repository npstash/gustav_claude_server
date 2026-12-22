"""Keep the temporary folders of pytest in the project. Give the credential store of the test process.

pytest makes --basetemp without its parent folder. .local_assets/ is gitignored, so a
new clone has no such folder. Make the parent folder before the first test.

maya-creds gives one store and one preload to each process. The fixture ``credential_store`` makes the fake store one
time and preloads each secret of the tests, as ``main`` does at the start of the server.
"""
from pathlib import Path

import pytest
from helpers import CREDENTIALS, FAKE_SECRETS
from maya_creds import CredentialStore, CredentialStoreFactory

from gustav_claude_server import app

BASETEMP: Path = Path(__file__).resolve().parent / ".local_assets" / "pytest"


def pytest_configure(config: pytest.Config) -> None:
    if config.option.basetemp:
        return
    BASETEMP.parent.mkdir(parents=True, exist_ok=True)
    config.option.basetemp = str(BASETEMP)


@pytest.fixture(scope="session")
def credential_store() -> CredentialStore:
    made = CredentialStoreFactory.fake(secrets=FAKE_SECRETS)
    app.preload(made, CREDENTIALS)
    return made
