from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.core import database as db
from app.core.config import settings
from app.graph.memory_graph import InMemoryGraphStore, set_graph_store
from app.retrieval.semantic import get_reranker, get_semantic_provider

# Test modules import ``app.main`` (which runs ``init_db()``) at collection
# time, before any fixture can point SQLite somewhere private. Without this,
# every pytest-xdist worker migrates the same default ``data/runbook.db`` at
# once ("database schema has changed") and tests write into the developer's
# real database. Give each worker its own throwaway file up front.
_WORKER = os.getenv("PYTEST_XDIST_WORKER", "main")
settings.sqlite_path = Path(tempfile.mkdtemp(prefix=f"memoryworks-tests-{_WORKER}-")) / "test.db"


@pytest.fixture
def graph(tmp_path):
    settings.sqlite_path = tmp_path / "test.db"
    settings.generated_runbooks_dir = tmp_path / "generated"
    store = InMemoryGraphStore()
    set_graph_store(store)
    return store


@pytest.fixture(autouse=True)
def hermetic_deployment_settings(monkeypatch):
    """Keep a developer's deployment .env out of the test environment.

    The root .env legitimately pins production values (FRONTEND_URL,
    PUBLIC_BASE_URL, …) for the hosted deployment. Those values would flip
    cookie flags and redirect targets under the http TestClient, so every
    test starts from local defaults and pins what it actually asserts on.

    LLM credentials are cleared for the same reason: with a real key present,
    every ask-path test silently fired live provider calls (minutes of network
    latency per test, non-deterministic answers, and real API spend). With no
    key configured, generate_grounded_json() returns None and the answer path
    stays local and deterministic — which is what these tests assert against.
    """
    monkeypatch.setattr(settings, "frontend_url", "http://localhost:3000")
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "public_demo_mode", False)
    monkeypatch.setattr(settings, "auth_dev_mode", True)
    for key in (
        "openai_api_key",
        "anthropic_api_key",
        "google_api_key",
        "openrouter_api_key",
        "xai_api_key",
        "kimi_api_key",
    ):
        monkeypatch.setattr(settings, key, "")
    monkeypatch.setattr(settings, "org_memory_default_model_provider", "none")
    monkeypatch.setattr(settings, "org_memory_answer_candidates", 1)
    monkeypatch.setattr(settings, "org_memory_answer_judge_enabled", False)
    # Local FastEmbed models exist on a developer machine (data/models) but not
    # in CI, so a test that reached them passed or failed by machine — and by
    # order, since a few tests switched them off globally and never back.
    # Retrieval tests that need a reranker or embeddings inject their own.
    monkeypatch.setattr(settings, "runbook_embedding_provider", "deterministic")
    monkeypatch.setattr(settings, "runbook_reranker_provider", "disabled")
    get_semantic_provider.cache_clear()
    get_reranker.cache_clear()
    yield
    get_semantic_provider.cache_clear()
    get_reranker.cache_clear()


@pytest.fixture(autouse=True)
def isolated_postgres(monkeypatch):
    """Give each test its own schema, including tests running on parallel workers."""
    if url := db.database_url():
        with _empty_schema(url) as isolated:
            monkeypatch.setenv("DATABASE_URL", isolated)
            yield
    else:
        yield


@contextmanager
def _empty_schema(url):
    schema = "test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            base, _, query = url.partition("?")
            options = dict(parse_qsl(query))
            options["options"] = f"-csearch_path={schema}"
            yield f"{base}?{urlencode(options)}"
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def fresh_database(monkeypatch, tmp_path):
    """Simulate another instance with no local users, memberships or sessions."""
    if url := db.database_url():
        with _empty_schema(url) as fresh:
            yield lambda: monkeypatch.setenv("DATABASE_URL", fresh)
    else:
        yield lambda: monkeypatch.setattr(settings, "sqlite_path", tmp_path / "fresh.db")


@pytest.fixture
def legacy_database():
    """Seed the pre-upgrade schema without running the application's init_db."""

    @contextmanager
    def create(schema):
        if url := db.database_url():
            with psycopg.connect(url, cursor_factory=psycopg.ClientCursor) as raw:
                raw.execute(db._postgres_schema(schema))
                yield db.PostgresConnection(raw)
        else:
            with closing(sqlite3.connect(settings.sqlite_path)) as conn, conn:
                conn.executescript(schema)
                yield conn

    return create


def pytest_collection_modifyitems(items):
    """Interleave parametrized cases so each CI shard gets the same mix of tests."""
    if shard := os.getenv("MW_TEST_SHARD"):
        index, count = map(int, shard.split("/"))
        if not 1 <= index <= count:
            raise pytest.UsageError("MW_TEST_SHARD expects a one-based index/count")
        items[:] = items[index - 1 :: count]
