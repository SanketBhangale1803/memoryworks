"""Opt-in coordination. All expiry and admission decisions use Redis time."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager, suppress
from functools import lru_cache
from uuid import uuid4

from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

PREFIX = "memoryworks:v1"
RUN_TTL = 3600


def key(group: str, identity: str = "") -> str:
    suffix = hashlib.sha256(identity.encode()).hexdigest() if identity else ""
    return f"{PREFIX}:{group}:{suffix}"


@lru_cache(maxsize=1)
def _client(url: str) -> Redis:
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=0.2,
        socket_timeout=0.2,
        retry=Retry(NoBackoff(), 0),
    )


def client() -> Redis | None:
    url = os.getenv("REDIS_URL")
    return _client(url) if url else None


_CLOCK = """
local t = redis.call('TIME')
local now = t[1]*1000 + math.floor(t[2]/1000)
"""
# Check capacity before consuming a start. A unique member distinguishes
# simultaneous requests, including ones made in the very same millisecond.
_ADMIT = (
    _CLOCK
    + """
local token, capacity, ttl, rate, window = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
if capacity > 0 then
    redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
    if redis.call('ZCARD', KEYS[1]) >= capacity then return -1 end
end
if rate > 0 then
    redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now-window)
    if redis.call('ZCARD', KEYS[2]) >= rate then
        local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
        return math.max(1, math.floor((oldest[2]+window-now)/1000))
    end
    redis.call('ZADD', KEYS[2], now, token)
    redis.call('PEXPIRE', KEYS[2], window)
end
if capacity > 0 then
    redis.call('ZADD', KEYS[1], now+ttl, token)
    redis.call('PEXPIRE', KEYS[1], ttl)
end
return 0
"""
)

_RENEW = (
    _CLOCK
    + """
local expiry = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not expiry or tonumber(expiry) <= now then return 0 end
redis.call('ZADD', KEYS[1], now+ARGV[2], ARGV[1])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""
)


class RedisWindow:
    def __init__(self, db: Redis):
        self.db = db

    def check(self, identity: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        if limit <= 0:
            return False, 1
        bucket = key("api", identity)
        retry = self.db.eval(
            _ADMIT, 2, bucket, bucket, uuid4().hex, 0, 0, limit, window_seconds * 1000
        )
        return retry == 0, retry


class Lease:
    """A renewable semaphore member. Only its random token can remove it."""

    def __init__(self, db: Redis, group: str, ttl_ms: int = 30000):
        self.db = db
        self.slots = key("{" + group + "}:slots")
        self.starts = key("{" + group + "}:starts")
        self.ttl_ms = ttl_ms
        self.token = uuid4().hex
        self._done = threading.Event()

    def acquire(self, capacity: int = 1, rate: int = 0) -> bool:
        return (
            self.db.eval(
                _ADMIT, 2, self.slots, self.starts, self.token, capacity, self.ttl_ms, rate, 60000
            )
            == 0
        )

    def release(self) -> bool:
        self._done.set()
        return bool(self.db.zrem(self.slots, self.token))

    def _heartbeat(self):
        while not self._done.wait(self.ttl_ms / 3000):
            with suppress(RedisError):
                if not self.db.eval(_RENEW, 1, self.slots, self.token, self.ttl_ms):
                    return

    @contextmanager
    def held(self):
        try:
            threading.Thread(target=self._heartbeat, daemon=True, name="redis-lease").start()
            yield
        finally:
            # A cleanup failure must not mask cancellation. The lease expires.
            with suppress(RedisError):
                self.release()


class RepositoryLock:
    def __init__(self, db: Redis):
        self.db = db
        self._local = threading.local()

    def __enter__(self):
        lease = Lease(self.db, "repository")
        while not lease.acquire():
            time.sleep(0.2)
        self._local.guard = lease.held()
        self._local.guard.__enter__()
        return self

    def __exit__(self, *exc):
        return self._local.guard.__exit__(*exc)


def repository_lock():
    db = client()
    return RepositoryLock(db) if db is not None else threading.Lock()


def active_answers(db: Redis) -> int:
    return db.eval(
        _CLOCK
        + """
        redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
        return redis.call('ZCARD', KEYS[1])
        """,
        1,
        key("{answers}:slots"),
    )


class RedisRuns:
    """One expiring JSON snapshot per run. WATCH preserves concurrent step appends."""

    def __init__(self, db: Redis, group: str = "run"):
        self.db = db
        self.group = group

    def create(self, record):
        self.db.set(key(self.group, record["id"]), json.dumps(record), ex=RUN_TTL)

    def get(self, run_id):
        data = self.db.get(key(self.group, run_id))
        return json.loads(data) if data else None

    def update(self, run_id, fields, step=None):
        name = key(self.group, run_id)

        def change(pipe):
            data = pipe.get(name)
            if not data:
                return None
            record = json.loads(data)
            if record["status"] != "running":
                return None
            record.update(fields)
            if step is not None:
                record["steps"].append(step)
            pipe.multi()
            pipe.set(name, json.dumps(record, default=str), ex=RUN_TTL)
            return record

        return self.db.transaction(change, name, value_from_callable=True)


def stop_elsewhere(run_id: str, owner: str) -> bool:
    """Ask whichever instance runs ``run_id`` to stop it.

    False without Redis, when ``owner`` did not start the run, or when Redis
    cannot be reached: a stop that cannot be delivered is reported, not raised.
    """
    db = client()
    if db is None:
        return False
    try:
        return request_stop(db, run_id, owner)
    except RedisError:
        return False


def request_stop(db: Redis, run_id: str, owner: str) -> bool:
    return bool(
        db.eval(
            """
        if redis.call('GET',KEYS[1]) ~= ARGV[1] then return 0 end
        redis.call('SET',KEYS[2],'1','EX',ARGV[2])
        return 1
        """,
            2,
            key("{stop}:owner", run_id),
            key("{stop}:signal", run_id),
            owner,
            RUN_TTL,
        )
    )


@contextmanager
def watch_stop(db: Redis, event: threading.Event):
    # The existing routes pass the event alone to cancellable(). Resolve
    # its ID once, under the stream registry lock, never during Redis I/O.
    from app.core import streams

    with streams._lock:
        registration = next(
            ((rid, owner) for rid, (owner, signal) in streams._active.items() if signal is event),
            None,
        )
    if not registration:
        yield None
        return
    run_id, owner = registration
    active = key("{stop}:owner", run_id)
    signal = key("{stop}:signal", run_id)
    db.set(active, owner, ex=RUN_TTL)
    done = threading.Event()

    def poll():
        while not done.wait(0.1):
            with suppress(RedisError):
                if db.exists(signal):
                    event.set()
                    return

    try:
        threading.Thread(target=poll, daemon=True, name="redis-stop").start()
        yield run_id
    finally:
        done.set()
        with suppress(RedisError):
            db.delete(active, signal)


class TaskBudget:
    """Atomic task snapshot. Retain exhausted budgets for the resume window."""

    def __init__(self, db: Redis, task_id: str):
        self.db = db
        self.name = key("budget", task_id)

    def open(self, seconds, max_calls):
        # A resumed task keeps its original cap and absolute Redis deadline.
        now, micros = self.db.time()
        initial = dict(
            calls=0, max_calls=max_calls, deadline=now + micros / 1e6 + seconds, usage={}, models=[]
        )
        self.db.set(self.name, json.dumps(initial), nx=True, ex=RUN_TTL + int(seconds))
        return self.change()

    def change(self, *, cap=None, model="", usage=None):
        def update(pipe):
            raw = pipe.get(self.name)
            if not raw:
                return None, 0
            state = json.loads(raw)
            now, micros = pipe.time()
            remaining = state["deadline"] - now - micros / 1e6
            if cap is not None:
                if state["calls"] >= min(cap, state["max_calls"]) or remaining <= 1:
                    return None, remaining
                state["calls"] += 1
            if model and model not in state["models"]:
                state["models"].append(model)
            for key_, value in (usage or {}).items():
                state["usage"][key_] = state["usage"].get(key_, 0) + int(value or 0)
            if cap is not None or usage or model:
                pipe.multi()
                pipe.set(self.name, json.dumps(state), keepttl=True)
            return state, remaining

        return self.db.transaction(update, self.name, value_from_callable=True)
