"""The contract suite of the agent API from the Agent Broker, run against this server with a fake Claude Code."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from gustav_agent_broker_client.contract import run_contract
from maya_creds import CredentialStore

from gustav_claude_server import workspace as workspace_module

from claude_agent_sdk import Message

from fake_sdk import Behaviour, FakeClient, init
from helpers import Harness


@pytest.fixture(autouse=True)
def own_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The clone of the system is a folder of the test, so that the workspace root is not in it."""
    clone = tmp_path / "system-clone"
    clone.mkdir()
    monkeypatch.setattr(workspace_module, "OWN_CLONE", clone)


def test_server_passes_the_contract_of_the_agent_api(tmp_path: Path, credential_store: CredentialStore) -> None:
    behaviour = Behaviour()
    default = behaviour.default_answer

    def answer(client: FakeClient, prompt: str) -> list[Message]:
        # The command "contract" runs until an interrupt: the suite selects a chat while it runs.
        return [init(client.session_id)] if prompt == "contract" else default(client, prompt)

    behaviour.answer = answer

    async def scenario() -> dict[str, str]:
        async with Harness(tmp_path, credential_store, behaviour) as harness:
            return await run_contract(harness.url, workspace="contract", user_id="contract",
                                      other_user_id="contract-other")

    failed = asyncio.run(scenario())
    assert failed == {}, failed
