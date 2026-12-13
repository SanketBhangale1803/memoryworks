"""Caps on model requests.

Every model call in the backend goes through :func:`llm_slot`, which applies two
kinds of limit:

* **Process-wide or shared via Redis.** At most ``LLM_MAX_CONCURRENT_REQUESTS`` calls in flight and
  ``LLM_MAX_REQUESTS_PER_MINUTE`` started per minute, whoever asked. An import
  that extracts memory, an Agent run, and five people asking at once share them.
* **Per task.** A task — one answer, one Agent run — opens a :func:`llm_budget`
  with a wall-clock limit and a maximum number of calls. Its calls share both;
  once either runs out, further calls are refused instead of queued.

A refused or timed-out call raises :class:`LLMUnavailable`. Every caller already
treats a failed model call as "no model answer" and falls back to deterministic
grounding, so a cap degrades an answer rather than hanging it.

Budgets live in a context variable. Work handed to a thread pool must carry it
along with :func:`carry_budget`, or its calls would escape the task's limits.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any, TypeVar
from uuid import uuid4

from redis import RedisError

from app.core import shared_state
from app.core.config import settings

T = TypeVar("T")


class LLMUnavailable(RuntimeError):
    """A model call was refused by a cap or ran out of time."""


class AnswerCancelled(BaseException):  # noqa: N818 - it is a signal, not an error
    """The person stopped this answer or Agent run.

    A BaseException on purpose: the answer path has many ``except Exception``
    fallbacks that would otherwise swallow it and carry on to the next lane.
    """


_cancel: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "answer_cancel", default=None
)


_task_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("stream_id", default=None)


@contextmanager
def cancellable(event: threading.Event) -> Iterator[None]:
    """Make the work inside the block stoppable by setting ``event``."""
    db = shared_state.client()
    with shared_state.watch_stop(db, event) if db is not None else nullcontext() as task_id:
        token = _cancel.set(event)
        task_token = _task_id.set(task_id)
        try:
            yield
        finally:
            _task_id.reset(task_token)
            _cancel.reset(token)


def cancel_event() -> threading.Event | None:
    """The stop signal for the work in progress, if it can be stopped."""
    return _cancel.get()


def raise_if_cancelled() -> None:
    event = _cancel.get()
    if event is not None and event.is_set():
        raise AnswerCancelled()


@dataclass
class LLMBudget:
    deadline: float
    max_calls: int
    calls: int = 0
    parent: LLMBudget | None = None
    # What the calls in this task consumed, by the model that served them.
    usage: dict[str, int] = field(default_factory=dict)
    models: set[str] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    task_id: str = ""
    _shared: shared_state.TaskBudget | None = field(default=None, repr=False)
    # Why model calls in this task failed ("402", "ConnectError", ...), so an
    # answer that fell back can say the model was unavailable.
    failures: list[str] = field(default_factory=list)

    def note_failure(self, reason: str) -> None:
        if self.parent:
            self.parent.note_failure(reason)
        with self._lock:
            self.failures.append(reason)

    def _sync(self, snapshot):
        state, remaining = snapshot
        if state is None:
            if remaining <= 1:
                raise LLMUnavailable("This task's time for model calls has run out.")
            raise LLMUnavailable(f"This task already made {self.max_calls} model calls.")
        self.deadline = min(self.deadline, time.monotonic() + remaining)
        self.max_calls = min(self.max_calls, state["max_calls"])
        self.calls = state["calls"]
        self.usage = state["usage"]
        self.models = set(state["models"])

    def record(self, model: str, usage: dict[str, int]) -> None:
        if self.parent:
            self.parent.record(model, usage)
        with self._lock:
            if self._shared:
                self._sync(self._shared.change(model=model, usage=usage))
                return
            if model:
                self.models.add(model)
            for key, value in usage.items():
                self.usage[key] = self.usage.get(key, 0) + int(value or 0)

    def remaining_seconds(self) -> float:
        return self.deadline - time.monotonic()

    def reserve_call(self) -> None:
        # The enclosing task is asked first, so a refusal there is not counted here.
        if self.parent:
            self.parent.reserve_call()
        with self._lock:
            if self.calls >= self.max_calls:
                raise LLMUnavailable(f"This task already made {self.max_calls} model calls.")
            if self.remaining_seconds() <= 1:
                raise LLMUnavailable("This task's time for model calls has run out.")
            if self._shared:
                self._sync(self._shared.change(cap=self.max_calls))
                return
            self.calls += 1


_budget: contextvars.ContextVar[LLMBudget | None] = contextvars.ContextVar(
    "llm_budget", default=None
)


def current_budget() -> LLMBudget | None:
    return _budget.get()


@contextmanager
def llm_budget(
    seconds: float, max_calls: int, *, task_id: str | None = None
) -> Iterator[LLMBudget]:
    """Bound the model calls made inside the block. Nested budgets also count
    against, and never outlast, the budget they sit in."""
    parent = _budget.get()
    deadline = time.monotonic() + max(0.0, seconds)
    if parent:
        deadline = min(deadline, parent.deadline)
    budget = LLMBudget(deadline=deadline, max_calls=max(0, max_calls), parent=parent)
    db = shared_state.client()
    if db is not None and parent is None:
        budget.task_id = task_id or _task_id.get() or uuid4().hex
        budget._shared = shared_state.TaskBudget(db, budget.task_id)
        budget._sync(budget._shared.open(max(0, seconds), budget.max_calls))
    token = _budget.set(budget)
    try:
        yield budget
    finally:
        _budget.reset(token)


def carry_budget(fn: Callable[..., T]) -> Callable[..., T]:
    """Wrap ``fn`` so it runs under the caller's budget on another thread."""
    context = contextvars.copy_context()

    def run(*args: Any, **kwargs: Any) -> T:
        return context.copy().run(fn, *args, **kwargs)

    return run


class _Gate:
    """Process-wide concurrency and rate limit."""

    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._in_flight = 0
        self._started: deque[float] = deque()

    def acquire(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                now = time.monotonic()
                while self._started and now - self._started[0] >= 60:
                    self._started.popleft()
                concurrent_ok = self._in_flight < max(1, settings.llm_max_concurrent_requests)
                rate_ok = len(self._started) < max(1, settings.llm_max_requests_per_minute)
                if concurrent_ok and rate_ok:
                    self._in_flight += 1
                    self._started.append(now)
                    return
                wait = deadline - now
                if wait <= 0:
                    raise LLMUnavailable(
                        "MemoryWorks is at its limit for model requests right now."
                    )
                # A rate-limited caller wakes when the oldest start leaves the window.
                if not rate_ok and self._started:
                    wait = min(wait, 60 - (now - self._started[0]) + 0.01)
                # wake at least every half second so a stopped answer stops waiting
                self._lock.wait(min(wait, 0.5))
                raise_if_cancelled()

    def release(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._lock.notify_all()

    @contextmanager
    def slot(self, timeout):
        self.acquire(timeout)
        try:
            yield
        finally:
            self.release()

    def reset(self) -> None:
        with self._lock:
            self._in_flight = 0
            self._started.clear()
            self._lock.notify_all()


class RedisGate:
    def __init__(self, db):
        self.db = db

    @contextmanager
    def slot(self, timeout):
        lease = shared_state.Lease(self.db, "llm")
        deadline = time.monotonic() + timeout
        while True:
            raise_if_cancelled()
            try:
                if lease.acquire(
                    max(1, settings.llm_max_concurrent_requests),
                    max(1, settings.llm_max_requests_per_minute),
                ):
                    break
            except RedisError as exc:
                raise LLMUnavailable("Shared model limits are unavailable.") from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LLMUnavailable("MemoryWorks is at its limit for model requests right now.")
            time.sleep(min(remaining, 0.1))
        with lease.held():
            raise_if_cancelled()
            yield


_gate = _Gate()


@contextmanager
def llm_slot() -> Iterator[float]:
    """Hold a slot for one model call; yields the seconds that call may take."""
    raise_if_cancelled()
    budget = _budget.get()
    if budget:
        budget.reserve_call()
        allowed = budget.remaining_seconds()
    else:
        allowed = settings.llm_request_max_seconds
    allowed = min(allowed, settings.llm_request_max_seconds)
    started = time.monotonic()
    db = shared_state.client()
    gate = RedisGate(db) if db is not None else _gate
    with gate.slot(max(0.0, allowed)):
        yield max(1.0, allowed - (time.monotonic() - started))


def reset_limits() -> None:
    """Forget in-flight and recent calls (tests)."""
    _gate.reset()
    db = shared_state.client()
    if db is not None:
        lease = shared_state.Lease(db, "llm")
        db.delete(lease.slots, lease.starts)
