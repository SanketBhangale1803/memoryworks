"""The GitHub clone token must only ever reach github.com over HTTPS."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.connectors.github import client as github_client
from app.connectors.github.client import GitHubConnector

SECRET = "ghs_clone_secret_token"
# Tests below patch subprocess.run inside the client; keep the real one.
REAL_RUN = subprocess.run


def _connector_with_token(monkeypatch) -> GitHubConnector:
    connector = GitHubConnector()
    monkeypatch.setattr(connector, "token", lambda: SECRET)
    return connector


def _capture_run(monkeypatch) -> dict:
    observed: dict = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["env"] = kwargs.get("env")
        askpass = (kwargs.get("env") or {}).get("GIT_ASKPASS")
        if askpass:
            observed["askpass"] = Path(askpass).read_text()
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(github_client.subprocess, "run", fake_run)
    return observed


@pytest.mark.parametrize(
    "source",
    [
        "https://evil.example/a/b",
        "ssh://git@github.com/a/b",
        "file:///etc",
        "https://github.com.evil.example/a/b",
        "http://github.com/a/b",
        "https://evil.example/github.com/a/b",
    ],
)
def test_token_not_attached_to_non_github_hosts(monkeypatch, tmp_path, source):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)

    connector.clone(source, tmp_path / "repo")

    env = observed["env"] or {}
    assert "RUNBOOK_GITHUB_TOKEN" not in env
    assert "GIT_ASKPASS" not in env
    assert SECRET not in env.values()


def test_clone_always_disables_helpers_and_redirects(monkeypatch, tmp_path):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)

    connector.clone("https://evil.example/a/b", tmp_path / "repo")

    command = observed["command"]
    assert "-c" in command
    assert "credential.helper=" in command
    assert "http.followRedirects=false" in command
    # Global options must precede the clone subcommand to take effect.
    assert command.index("credential.helper=") < command.index("clone")
    assert command.index("http.followRedirects=false") < command.index("clone")


def test_token_attached_for_github_over_https(monkeypatch, tmp_path):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)

    connector.clone("https://github.com/acme/api.git", tmp_path / "repo")

    env = observed["env"]
    assert env["RUNBOOK_GITHUB_TOKEN"] == SECRET
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert Path(env["GIT_ASKPASS"]).name == ".runbook-askpass.sh"
    # The helper is deleted once the clone finishes.
    assert not Path(env["GIT_ASKPASS"]).exists()
    # The askpass script answers the password only for the GitHub host.
    script = observed["askpass"]
    assert "github.com" in script
    assert "RUNBOOK_GITHUB_TOKEN" in script
    assert "exit 1" in script


def test_token_host_match_is_case_insensitive(monkeypatch, tmp_path):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)

    connector.clone("https://GitHub.com/acme/api.git", tmp_path / "repo")

    assert (observed["env"] or {}).get("RUNBOOK_GITHUB_TOKEN") == SECRET


@pytest.mark.parametrize(
    ("prompt", "answer"),
    [
        ("Username for 'https://github.com': ", "x-access-token"),
        ("Password for 'https://x-access-token@github.com': ", SECRET),
        ("Password for 'https://x-access-token@github.com.evil.example': ", None),
        ("Password for 'https://x-access-token@evil.example': ", None),
    ],
)
def test_askpass_answers_only_github_prompts(monkeypatch, tmp_path, prompt, answer):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)
    connector.clone("https://github.com/acme/api.git", tmp_path / "repo")
    script = tmp_path / "askpass.sh"
    script.write_text(observed["askpass"])

    result = REAL_RUN(
        ["sh", str(script), prompt],
        capture_output=True,
        text=True,
        env={"RUNBOOK_GITHUB_TOKEN": SECRET},
    )

    if answer is None:
        assert result.returncode != 0 and SECRET not in result.stdout
    else:
        assert result.stdout.strip() == answer
