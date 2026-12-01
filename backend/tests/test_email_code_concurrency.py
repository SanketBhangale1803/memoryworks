"""Concurrency safety for one-time email sign-in codes."""

from __future__ import annotations

import threading

from app.auth import app_auth
from app.auth.app_auth import request_email_login_code, verify_email_login_code
from app.core.config import settings
from app.core.database import row


def _enable_development_email(monkeypatch) -> None:
    monkeypatch.setattr(settings, "auth_dev_mode", True)
    monkeypatch.setattr(settings, "email_auth_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "email_from", "")


def _run_concurrently(callables: list) -> list[tuple[str, BaseException | None]]:
    """Run callables at the same instant and collect successes/failures."""
    barrier = threading.Barrier(len(callables))
    results: list[tuple[str, BaseException | None]] = []
    lock = threading.Lock()

    def invoke(callable_):
        barrier.wait()
        try:
            callable_()
        except BaseException as exc:  # noqa: BLE001 - reported to the assertions
            outcome: tuple[str, BaseException | None] = ("error", exc)
        else:
            outcome = ("ok", None)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=invoke, args=(item,)) for item in callables]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads), "a worker deadlocked"
    assert len(results) == len(callables)
    return results


def test_no_more_than_five_guesses_are_evaluated(graph, monkeypatch):
    _enable_development_email(monkeypatch)
    issued = request_email_login_code("race@example.com")
    actual = issued["development_code"]
    wrong = f"{(int(actual) + 1) % 1_000_000:06d}"

    evaluations = 0
    lock = threading.Lock()
    real_hash = app_auth._hash_email_code

    def counting_hash(email: str, code: str) -> str:
        nonlocal evaluations
        with lock:
            evaluations += 1
        return real_hash(email, code)

    monkeypatch.setattr(app_auth, "_hash_email_code", counting_hash)

    def guess():
        verify_email_login_code("race@example.com", wrong)

    results = _run_concurrently([guess] * 8)

    assert all(kind == "error" for kind, _ in results)
    assert all(isinstance(exc, ValueError) for _, exc in results)
    assert evaluations == app_auth.EMAIL_CODE_MAX_ATTEMPTS
    assert evaluations <= 5
    record = row(
        "SELECT attempts, used_at FROM email_login_codes WHERE email=? "
        "ORDER BY created_at DESC LIMIT 1",
        ("race@example.com",),
    )
    assert record is not None
    assert record["attempts"] == 5
    assert record["used_at"] is None


def test_correct_code_can_only_be_consumed_once(graph, monkeypatch):
    _enable_development_email(monkeypatch)
    issued = request_email_login_code("winner@example.com")
    code = issued["development_code"]

    def attempt():
        verify_email_login_code("winner@example.com", code)

    results = _run_concurrently([attempt] * 6)

    successes = [item for item in results if item[0] == "ok"]
    failures = [item for item in results if item[0] == "error"]
    assert len(successes) == 1, (
        f"a one-time code was accepted {len(successes)} times; "
        f"errors={[str(exc) for _, exc in failures]!r}"
    )
    assert len(failures) == 5
    assert all(isinstance(exc, ValueError) for _, exc in failures)
