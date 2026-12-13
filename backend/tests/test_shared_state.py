"""Two replica clients. CI loads the namespace fixture as a plugin for real Redis."""

import asyncio
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import Redis

from app.core import activity, shared_state, streams
from app.core.api_guard import APIGuardMiddleware
from app.core.config import settings
from app.llm import limits
from app.orgops.sessions import OrgAgentSessionStore
from app.webmcp_agent import AgentSessionStore


@pytest.fixture(autouse=True)
def isolated_namespace(monkeypatch):
    monkeypatch.setattr(shared_state, "PREFIX", f"test:{uuid4().hex}")


@pytest.fixture
def replicas(monkeypatch):
    if url := os.getenv("REDIS_URL"):
        a, b = (Redis.from_url(url, decode_responses=True) for _ in range(2))
    else:
        import fakeredis

        server = fakeredis.FakeServer()
        a, b = (fakeredis.FakeRedis(server=server, decode_responses=True) for _ in range(2))
    monkeypatch.setattr(shared_state, "client", lambda: a)
    yield a, b
    a.close()
    b.close()


def test_slots_and_start_rate_are_atomic_across_replicas(replicas, monkeypatch):
    first, second = map(limits.RedisGate, replicas)
    monkeypatch.setattr(settings, "llm_max_concurrent_requests", 1)
    monkeypatch.setattr(settings, "llm_max_requests_per_minute", 2)
    with first.slot(0), pytest.raises(limits.LLMUnavailable), second.slot(0):
        pass
    with second.slot(0):
        pass
    with pytest.raises(limits.LLMUnavailable), first.slot(0):
        pass


def test_crashed_lease_expires_and_stale_release_cannot_unlock_successor(replicas):
    a, b = replicas
    for group in ("llm", "repository"):
        crashed = shared_state.Lease(a, group, ttl_ms=100)
        successor = shared_state.Lease(b, group)
        assert crashed.acquire()
        assert not successor.acquire()
        time.sleep(0.15)
        assert successor.acquire()
        assert not crashed.release()
        assert not shared_state.Lease(a, group).acquire()
        assert successor.release()


def test_repository_lock_exclusive_and_renewable(replicas):
    a, b = replicas
    other = shared_state.Lease(b, "repository")
    with shared_state.RepositoryLock(a):
        assert not other.acquire()
        assert not other.release()
        assert not other.acquire()
    assert other.acquire()
    other.release()
    short = shared_state.Lease(a, "repository", ttl_ms=300)
    assert short.acquire()
    with short.held():
        time.sleep(0.45)
        assert not other.acquire()


def test_budget_resume_does_not_replenish_calls_time_or_usage(replicas, monkeypatch):
    a, b = replicas
    with limits.llm_budget(15, 1, task_id="answer") as original:
        original.reserve_call()
        original.record("model", {"tokens": 7})
    monkeypatch.setattr(shared_state, "client", lambda: b)
    with limits.llm_budget(60, 100, task_id="answer") as resumed:
        assert resumed.calls == 1 and resumed.max_calls == 1
        assert resumed.models == {"model"} and resumed.usage == {"tokens": 7}
        assert resumed.remaining_seconds() <= 15.01
        with pytest.raises(limits.LLMUnavailable):
            resumed.reserve_call()
    with limits.llm_budget(30, 1, task_id="other") as other:
        other.reserve_call()


def test_resumed_budget_respects_tighter_local_limits(replicas, monkeypatch):
    with limits.llm_budget(60, 5, task_id="answer") as original:
        original.reserve_call()
    monkeypatch.setattr(shared_state, "client", lambda: replicas[1])
    with (
        limits.llm_budget(0.5, 5, task_id="answer") as resumed,
        pytest.raises(limits.LLMUnavailable, match="time"),
    ):
        resumed.reserve_call()
    with (
        limits.llm_budget(60, 1, task_id="answer") as resumed,
        pytest.raises(limits.LLMUnavailable, match="model calls"),
    ):
        resumed.reserve_call()


def test_api_window_preserves_retry_after(replicas, monkeypatch):
    a, b = replicas
    monkeypatch.setattr(settings, "api_rate_limit_public_per_minute", 1)

    def guard(db):
        monkeypatch.setattr(shared_state, "client", lambda: db)
        app = FastAPI()
        app.add_middleware(APIGuardMiddleware)
        app.get("/api/test")(lambda: {})
        return TestClient(app)

    with guard(a) as first:
        assert first.get("/api/test").status_code == 200
        with guard(b) as second:
            response = second.get("/api/test")
            assert response.status_code == 429
            assert 1 <= int(response.headers["retry-after"]) <= 60
            assert response.json() == {"detail": "Rate limit exceeded; slow down and retry"}


def test_activity_visible_to_worker(replicas, monkeypatch):
    _, b = replicas
    with activity.answering():
        monkeypatch.setattr(shared_state, "client", lambda: b)
        assert activity.answers_in_progress() == 1
        assert activity.wait_for_answers(0.1) >= 0.1
    assert activity.answers_in_progress() == 0


def test_remote_stop_wakes_queued_model_call(replicas, monkeypatch):
    a, b = replicas
    monkeypatch.setattr(settings, "llm_max_concurrent_requests", 1)
    event = streams.open_stream("answer_id", "owner")
    try:
        with limits.cancellable(event), limits.RedisGate(a).slot(0):
            assert not shared_state.request_stop(b, "answer_id", "someone")
            assert shared_state.request_stop(b, "answer_id", "owner")
            start = time.monotonic()
            with pytest.raises(limits.AnswerCancelled), limits.RedisGate(b).slot(5):
                pass
            assert time.monotonic() - start < 0.5
    finally:
        streams.close_stream("answer_id")
    assert not shared_state.request_stop(b, "answer_id", "owner")


def test_concurrent_appends_are_not_lost(replicas):
    a, b = map(shared_state.RedisRuns, replicas)
    a.create(dict(id="run", status="running", steps=[]))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: (a if i % 2 else b).update("run", {}, {"i": i}), range(12)))
    assert sorted(x["i"] for x in b.get("run")["steps"]) == list(range(12))


def test_live_reader_follows_new_steps_until_completion(graph, replicas, monkeypatch):
    writer = OrgAgentSessionStore()
    rid = writer.create("Question", "model", "workspace", principal_id="owner")
    monkeypatch.setattr(shared_state, "client", lambda: replicas[1])
    reader = OrgAgentSessionStore()

    async def follow():
        events = reader.events(reader.get(rid, "workspace"))
        assert json.loads(await anext(events))["type"] == "start"
        writer.append_step(rid, {"summary": "progress"})
        assert json.loads(await anext(events)) == {"type": "step", "step": {"summary": "progress"}}
        writer.update(rid, status="complete", answer="finished")
        done = json.loads(await anext(events))
        assert done["type"] == "done" and done["session"]["answer"] == "finished"
        assert await anext(events, None) is None

    asyncio.run(asyncio.wait_for(follow(), timeout=3))


def test_other_instance_polls_streams_and_stops_authorized_run(graph, monkeypatch, replicas):
    from app.api import org_routes
    from app.auth.app_auth import create_dev_session
    from app.auth.middleware import AuthenticationBoundaryMiddleware

    _, b = replicas
    login = create_dev_session("replica@example.test")
    user = login["user"]
    owner = user["id"]
    workspace = user["active_workspace_id"]
    writer = OrgAgentSessionStore()
    rid = writer.create("Where?", "model", workspace, principal_id=owner)
    writer.append_step(rid, {"summary": "one"})
    monkeypatch.setattr(shared_state, "client", lambda: b)
    reader = OrgAgentSessionStore()
    monkeypatch.setattr(org_routes, "org_sessions", reader)
    assert reader.get(rid, "other") is None
    assert AgentSessionStore().get(rid, workspace) is None
    app = FastAPI()
    app.add_middleware(AuthenticationBoundaryMiddleware)
    app.add_middleware(APIGuardMiddleware)
    app.include_router(org_routes.org_router)
    client = TestClient(app)
    path = f"/api/org/ask/{rid}"
    headers = {"Authorization": f"Bearer {login['token']}"}
    assert client.get(path, headers=headers).json()["steps"] == [{"summary": "one"}]
    assert client.get(path, headers={"Accept": "application/x-ndjson"}).status_code == 401
    assert client.post(path + "/cancel").status_code == 401
    # B has no local event. Its endpoint must reach A via Redis.
    event = threading.Event()
    with shared_state.watch_stop(replicas[0], event):
        assert not event.is_set()
    with monkeypatch.context() as patch:
        patch.setattr(streams, "cancel", lambda *args: False)
        event = streams.open_stream(rid, owner)
        try:
            with shared_state.watch_stop(replicas[0], event):
                assert client.post(path + "/cancel", headers=headers).json() == {"cancelled": True}
                assert event.wait(0.5)
        finally:
            streams.close_stream(rid)
    writer.update(rid, status="cancelled", error="Stopped")
    response = client.get(path, headers={**headers, "Accept": "application/x-ndjson"})
    assert [json.loads(line)["type"] for line in response.text.splitlines()] == [
        "start",
        "step",
        "cancelled",
    ]
    b.delete(shared_state.key("org-run", rid))
    assert reader.get(rid, workspace)["status"] == "cancelled"


def test_redis_outage_falls_back_to_the_local_limit(replicas, monkeypatch, caplog):
    monkeypatch.setattr(settings, "api_rate_limit_public_per_minute", 1)

    def down(*args):
        raise shared_state.RedisError("connection refused")

    monkeypatch.setattr(shared_state.RedisWindow, "check", down)
    app = FastAPI()
    app.add_middleware(APIGuardMiddleware)
    app.get("/api/test")(lambda: {})
    with TestClient(app) as client, caplog.at_level("WARNING", logger="app.core.api_guard"):
        assert client.get("/api/test").status_code == 200
        limited = client.get("/api/test")
    assert limited.status_code == 429
    assert caplog.text.count("Redis rate limiter unavailable") == 1


def test_stop_elsewhere_reports_false_without_redis_or_when_it_fails(monkeypatch):
    monkeypatch.setattr(shared_state, "client", lambda: None)
    assert shared_state.stop_elsewhere("run", "owner") is False

    def down(*args):
        raise shared_state.RedisError("down")

    monkeypatch.setattr(shared_state, "client", lambda: object())
    monkeypatch.setattr(shared_state, "request_stop", down)
    assert shared_state.stop_elsewhere("run", "owner") is False
