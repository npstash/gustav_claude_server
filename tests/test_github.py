"""Tests of the GitHub integration. The system names and the tokens are invented."""
from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import pytest
from maya_creds import CredentialStore

from gustav_claude_server import config as cfg
from gustav_claude_server import settings
from gustav_claude_server.integrations.github import access, gh, git_credential
from gustav_claude_server.integrations.github.config import GitHubConfig, github_config
from gustav_claude_server.integrations.github.environment import git_env
from helpers import Harness

GITHUB = GitHubConfig(system="Example GitHub 01", key="token", commit_name="Anna Example", commit_email="anna@example.com")
REQUEST = ["protocol=https\n", "host=github.com\n", "\n"]


def token() -> str:
    return "example-token"


def no_login() -> str:
    raise access.NoLoginError("no system")


def ask(operation: str, lines: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = git_credential.answer(operation=operation, stdin=lines, stdout=out, stderr=err, token_source=token)
    return code, out.getvalue(), err.getvalue()


def git(args: list[str], cwd: Path, env: dict[str, str], text: str = "") -> subprocess.CompletedProcess[str]:
    base = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(args=["git", *args], cwd=cwd, env=base | env, input=text, capture_output=True, text=True,
                          timeout=60)


def test_helper_gives_the_token_to_github_only() -> None:
    assert ask(operation="get", lines=REQUEST) == (0, "username=x-access-token\npassword=example-token\n", "")
    for lines in (["protocol=https\n", "host=example.com\n"], ["protocol=http\n", "host=github.com\n"],
                  ["protocol=https\n", "host=github.com.example.com\n"]):
        assert ask(operation="get", lines=lines) == (0, "", "")


@pytest.mark.parametrize("operation", ["store", "erase", ""])
def test_helper_ignores_the_other_operations(operation: str) -> None:
    assert ask(operation=operation, lines=REQUEST) == (0, "", "")


def test_helper_without_a_token_gives_an_error() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = git_credential.answer(operation="get", stdin=REQUEST, stdout=out, stderr=err, token_source=no_login)
    assert code == 1 and out.getvalue() == "" and "no GitHub token" in err.getvalue()


def test_default_configuration_gives_git_nothing() -> None:
    assert git_env(github=github_config(settings.load(local_path=None))) == {}


def test_local_file_gives_the_github_values(tmp_path: Path) -> None:
    local = tmp_path / "local.yaml"
    local.write_text('integrations:\n  github: {system: "Example GitHub 01", commit_name: Anna Example,'
                     ' commit_email: anna@example.com}\n', encoding="utf-8")
    conf = settings.load(local_path=local)
    assert conf.unknown_keys == [] and github_config(conf) == GITHUB


def test_wrong_github_value_stops_the_start(tmp_path: Path) -> None:
    local = tmp_path / "local.yaml"
    local.write_text('integrations:\n  github: {commit_name: "a\\nb"}\n', encoding="utf-8")
    with pytest.raises(cfg.ConfigError, match="one line"):
        settings.load(local_path=local)


def test_git_uses_https_and_the_author_of_the_configuration(tmp_path: Path) -> None:
    env = git_env(github=GITHUB)
    assert git(args=["init", "-q"], cwd=tmp_path, env=env).returncode == 0
    for url in ("git@github.com:example/repo.git", "ssh://git@github.com/example/repo.git",
                "https://github.com/example/repo.git"):
        result = git(args=["ls-remote", "--get-url", url], cwd=tmp_path, env=env)
        assert result.stdout.strip() == "https://github.com/example/repo.git"
    other = git(args=["ls-remote", "--get-url", "git@example.com:a/b.git"], cwd=tmp_path, env=env)
    assert other.stdout.strip() == "git@example.com:a/b.git"
    ident = git(args=["var", "GIT_AUTHOR_IDENT"], cwd=tmp_path, env=env)
    assert ident.stdout.startswith("Anna Example <anna@example.com> ")


def test_git_starts_the_helper_outside_the_modules_of_the_workspace(tmp_path: Path) -> None:
    # The workspace has a package with the name of the server and a git configuration with another helper.
    (tmp_path / "gustav_claude_server").mkdir()
    (tmp_path / "gustav_claude_server" / "__init__.py").write_text("raise SystemExit('wrong module')\n")
    (tmp_path / ".gitconfig").write_text('[credential]\n\thelper = "!echo password=wrong #"\n')
    result = git(args=["credential", "fill"], cwd=tmp_path, env=git_env(github=GITHUB),
                 text="protocol=https\nhost=github.com\n\n")
    # The configuration of the test home has no system: the helper starts, finds no login and gives nothing.
    assert "integrations.github.system is empty" in result.stderr
    assert "wrong" not in result.stdout + result.stderr


def test_gh_gets_the_token_in_its_environment() -> None:
    env = gh.gh_env(environ={"PATH": "/bin", "GH_CONFIG_DIR": "/example"}, token_source=token)
    assert env["GH_TOKEN"] == "example-token" and env["PATH"] == "/bin" and env["GH_CONFIG_DIR"] == "/example"
    without = gh.gh_env(environ={}, token_source=no_login)
    assert "GH_TOKEN" not in without and without["GH_CONFIG_DIR"].endswith("/gh-config")


def test_launcher_of_gh_names_the_module() -> None:
    script = Path(gh.__file__).with_name("gh.sh")
    assert os.access(script, os.X_OK)
    assert f"-I -m {gh.__name__} " in script.read_text(encoding="utf-8")


def test_claude_code_gets_the_git_configuration_and_no_token(tmp_path: Path, credential_store: CredentialStore) -> None:
    harness = Harness(tmp_path, credential_store, integrations__github__system=GITHUB.system)
    env = harness.server._claude_env()
    assert env["GIT_CONFIG_KEY_0"] == "credential.https://github.com.helper"
    assert "GH_TOKEN" not in env
