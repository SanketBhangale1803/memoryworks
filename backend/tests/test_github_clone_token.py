"""The GitHub clone token must only ever reach github.com over HTTPS."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app.connectors.github import client as github_client
from app.connectors.github.client import GitHubConnector

SECRET = "ghs_clone_secret_token"
# Tests below patch subprocess.run inside the client; keep the real one.
REAL_RUN = subprocess.run


@pytest.fixture(autouse=True)
def github_api(monkeypatch):
    handler = Mock(return_value=httpx.Response(404))
    transport = httpx.MockTransport(handler)

    def request(method, url, *, follow_redirects=False, **kwargs):
        with httpx.Client(transport=transport, follow_redirects=follow_redirects) as client:
            return client.request(method, url, **kwargs)

    monkeypatch.setattr(github_client.httpx, "request", request)
    return handler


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
def test_token_not_attached_to_non_github_hosts(monkeypatch, tmp_path, source, github_api):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)

    connector.clone(source, tmp_path / "repo")

    env = observed["env"] or {}
    assert "RUNBOOK_GITHUB_TOKEN" not in env
    assert "GIT_ASKPASS" not in env
    assert SECRET not in env.values()
    github_api.assert_not_called()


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


def test_renamed_repository_uses_canonical_full_name(monkeypatch, tmp_path, github_api):
    connector = GitHubConnector()
    monkeypatch.setattr(connector, "token", lambda: None)
    observed = _capture_run(monkeypatch)
    github_api.side_effect = [
        httpx.Response(301, headers={"Location": "https://api.github.com/repositories/42"}),
        httpx.Response(200, json={"full_name": "NewOwner/NewRepo"}),
    ]

    connector.clone("https://github.com/OldOwner/OldRepo.git", tmp_path / "repo")

    requests = [call.args[0] for call in github_api.call_args_list]
    assert [(req.method, str(req.url)) for req in requests] == [
        ("GET", "https://api.github.com/repos/OldOwner/OldRepo"),
        ("GET", "https://api.github.com/repositories/42"),
    ]
    assert all("Authorization" not in req.headers for req in requests)
    assert observed["command"][-2] == "https://github.com/NewOwner/NewRepo.git"
    assert "http.followRedirects=false" in observed["command"]


@pytest.mark.parametrize(
    "api_result",
    [
        httpx.Response(503),
        httpx.ConnectError("GitHub unavailable"),
        httpx.Response(200, json={"full_name": "https://["}),
        httpx.Response(200, content=b"invalid JSON"),
    ],
)
def test_failed_lookup_clones_original_url(monkeypatch, tmp_path, github_api, api_result):
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)
    github_api.side_effect = [api_result]
    source = "https://github.com/acme/old-api"

    connector.clone(source, tmp_path / "repo")

    github_api.assert_called_once()
    assert observed["command"][-2] == source
    assert observed["env"]["RUNBOOK_GITHUB_TOKEN"] == SECRET


def test_private_repository_uses_same_token_for_lookup_and_clone(
    monkeypatch, tmp_path, github_api, caplog
):
    caplog.set_level("INFO", logger="httpx")
    connector = _connector_with_token(monkeypatch)
    observed = _capture_run(monkeypatch)
    github_api.side_effect = [
        httpx.Response(301, headers={"Location": "/repositories/42"}),
        httpx.Response(200, json={"full_name": "acme/private-api", "private": True}),
    ]

    connector.clone("https://github.com/acme/api.git", tmp_path / "repo")

    first, redirected = [call.args[0] for call in github_api.call_args_list]
    assert first.url == "https://api.github.com/repos/acme/api"
    assert redirected.url == "https://api.github.com/repositories/42"
    assert (
        first.headers["Authorization"] == redirected.headers["Authorization"] == f"Bearer {SECRET}"
    )
    assert observed["command"][-2] == "https://github.com/acme/private-api.git"
    assert all(SECRET not in arg for arg in observed["command"])
    assert SECRET not in caplog.text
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


def test_clone_failure_redacts_token(monkeypatch, tmp_path, github_api, caplog):
    connector = _connector_with_token(monkeypatch)
    github_api.side_effect = httpx.ConnectError(f"API error containing {SECRET}")

    def fail(*args, **kwargs):
        return SimpleNamespace(returncode=1, stderr=f"Git error containing {SECRET}")

    monkeypatch.setattr(github_client.subprocess, "run", fail)

    with pytest.raises(ValueError, match=r"Git error containing \[redacted\]") as error:
        connector.clone("https://github.com/acme/api.git", tmp_path / "repo")

    assert SECRET not in str(error.value)
    assert SECRET not in caplog.text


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
