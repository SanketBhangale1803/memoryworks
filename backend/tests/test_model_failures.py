import logging

import httpx
import pytest

from app.llm import providers
from app.llm.limits import reset_limits

PROVIDER = providers.ModelProvider("glm", "GLM", "Z.AI", "test-model", "key", "openai_compatible")


@pytest.fixture(autouse=True)
def one_provider(monkeypatch):
    reset_limits()
    monkeypatch.setattr(providers, "configured_model", lambda _requested=None: PROVIDER)
    yield
    reset_limits()


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://example.invalid/chat/completions")
    return httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(code, request=request)
    )


def _replies(monkeypatch, *outcomes):
    calls = []

    def fake(provider, prompt, seconds):
        calls.append(prompt)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(providers, "_openai_compatible", fake)
    return calls


def test_a_passing_provider_error_is_retried_once_and_logged(monkeypatch, caplog):
    calls = _replies(monkeypatch, _status(503), '{"answer": "Paris"}')
    with caplog.at_level(logging.WARNING, logger="app.llm.providers"):
        result = providers.generate_grounded_json("Where?")
    assert result == ({"answer": "Paris"}, PROVIDER)
    assert len(calls) == 2
    assert "status=503" in caplog.text and "retrying once" in caplog.text


def test_a_rejected_request_is_not_retried(monkeypatch, caplog):
    calls = _replies(monkeypatch, _status(401), '{"answer": "Paris"}')
    with (
        caplog.at_level(logging.WARNING, logger="app.llm.providers"),
        pytest.raises(httpx.HTTPStatusError),
    ):
        providers.generate_grounded_json("Where?")
    assert len(calls) == 1
    assert "status=401" in caplog.text and "retrying" not in caplog.text


def test_failures_are_logged_without_the_prompt(monkeypatch, caplog):
    _replies(monkeypatch, httpx.ConnectError("down"), httpx.ConnectError("down"))
    with (
        caplog.at_level(logging.WARNING, logger="app.llm.providers"),
        pytest.raises(httpx.ConnectError),
    ):
        providers.generate_grounded_json("secret roadmap question")
    assert caplog.text.count("ConnectError") == 2
    assert "secret roadmap" not in caplog.text


def test_a_reply_that_is_not_json_is_logged(monkeypatch, caplog):
    _replies(monkeypatch, "Sure! Paris.")
    with caplog.at_level(logging.WARNING, logger="app.llm.providers"):
        assert providers.generate_grounded_json("Where?") is None
    assert "not JSON" in caplog.text and "Paris" not in caplog.text


def _stream(monkeypatch, *outcomes):
    calls = []

    def fake(provider, prompt, on_text, on_reasoning, seconds):
        calls.append(prompt)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, tuple):
            on_text(outcome[0])
            raise outcome[1]
        if isinstance(outcome, Exception):
            raise outcome
        on_text(outcome)
        return outcome, provider

    monkeypatch.setattr(providers, "_stream_text", fake)
    return calls


def test_a_stream_that_fails_before_any_words_is_retried(monkeypatch, caplog):
    calls = _stream(monkeypatch, _status(429), "Paris")
    shown = []
    with caplog.at_level(logging.WARNING, logger="app.llm.providers"):
        result = providers.stream_text("Where?", on_text=shown.append)
    assert result == ("Paris", PROVIDER)
    assert shown == ["Paris"] and len(calls) == 2
    assert "status=429" in caplog.text and "retrying once" in caplog.text


def test_a_stream_that_failed_mid_answer_is_not_repeated(monkeypatch, caplog):
    calls = _stream(monkeypatch, ("Par", httpx.ReadError("cut")), "Paris")
    shown = []
    with (
        caplog.at_level(logging.WARNING, logger="app.llm.providers"),
        pytest.raises(httpx.ReadError),
    ):
        providers.stream_text("Where?", on_text=shown.append)
    assert shown == ["Par"] and len(calls) == 1
    assert "ReadError" in caplog.text and "retrying" not in caplog.text
