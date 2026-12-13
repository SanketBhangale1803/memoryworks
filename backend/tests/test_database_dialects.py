"""Also loaded as a pytest plugin by the Postgres CI job for per-test isolation."""

import os
import sqlite3
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from app.core import database as db
from app.core.config import settings
from scripts.sqlite_to_postgres import migrate


@pytest.fixture(autouse=True)
def isolated_store(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sqlite_path", tmp_path / "test.db")
    url = os.getenv("DATABASE_URL")
    if not url:
        yield
        return
    schema = "test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        separator = "&" if "?" in url else "?"
        monkeypatch.setenv("DATABASE_URL", f"{url}{separator}options=-csearch_path%3D{schema}")
        try:
            yield
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture(params=["sqlite", "postgres"])
def dialect(request, monkeypatch):
    if request.param == "postgres":
        if not os.getenv("DATABASE_URL"):
            pytest.skip("Set DATABASE_URL to a disposable PostgreSQL database")
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    return request.param


def test_upsert_ignore_and_transactions(dialect):
    statement = db.upsert("projects", "id name repository status created_at updated_at", "id")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(statement, ("p", "old", "", "ready", "a", "b"))
        conn.execute(statement, ("p", "new", "", "ready", "a", "c"))
        ignored = conn.execute(
            "INSERT OR IGNORE INTO projects VALUES (?,?,?,?,?,?)",
            ("p", "ignored", "", "ready", "d", "e"),
        )
        assert ignored.rowcount == 0
        record = conn.execute("SELECT name FROM projects WHERE id=:id", {"id": "p"}).fetchone()
        assert record[0] == record["name"] == "new"
    with pytest.raises(RuntimeError), db.connect() as conn:
        conn.execute("DELETE FROM projects")
        raise RuntimeError
    assert db.rows("SELECT name FROM projects") == [{"name": "new"}]


def test_json_paths_arrays_dates_and_literals(dialect):
    field = db.json_get("doc", "$.nested.team")
    start = db.julian_day(":start")
    end = db.julian_day(":end")
    result = db.row(
        f"""SELECT {field} AS team, {end}-{start} AS elapsed,
        ':name? 100%' AS literal, doc AS payload_json
        FROM (SELECT :doc AS doc) sample""",
        {
            "start": "2025-05-01T02:00:00+02:00",
            "end": "2025-05-02T00:00:00Z",
            "doc": '{"nested":{"team":"blue"}}',
        },
    )
    assert result["team"] == "blue"
    assert result["elapsed"] == pytest.approx(1)
    assert result["literal"] == ":name? 100%"
    assert db.decode(result)["payload"]["nested"]["team"] == "blue"
    assert (
        db.rows(
            """SELECT member.value FROM json_each(?) packet,
        json_each(packet.value,'$.ids') member""",
            ('[{"ids":["x","y"]}]',),
        )
        == [{"value": "x"}, {"value": "y"}]
    )
    assert db.row("SELECT 'ok' AS result WHERE ? IS NULL", (None,))["result"] == "ok"


def test_revocation_and_legacy_migration(dialect):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO users VALUES ('u','test@example.org','name','test','key','member','a','b')"
        )
        conn.execute("INSERT INTO sessions VALUES ('s','u','w','hash','later','now')")
        conn.execute("DELETE FROM sessions")
        conn.execute("ALTER TABLE memory_work DROP COLUMN worker")
        conn.execute("ALTER TABLE ingestion_jobs DROP COLUMN result_json")
    db._initialized_paths.clear()
    db.init_db()
    assert db.row("SELECT token_hash FROM revoked_sessions") == {"token_hash": "hash"}
    assert db.rows("SELECT worker FROM memory_work") == []
    assert db.rows("SELECT result_json FROM ingestion_jobs") == []


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="requires test Postgres")
def test_copy_is_read_only_by_default_atomic_and_repeatable(tmp_path):
    path = tmp_path / "source.db"
    with sqlite3.connect(path) as source:
        source.executescript(db.SCHEMA)
        source.execute("INSERT INTO projects VALUES ('p','a','','ready','a','a')")
        source.execute("INSERT INTO workspaces VALUES ('w','one','slug','a','a')")
        source.execute("INSERT INTO workspace_projects VALUES ('w','p')")
    assert migrate(path)["projects"] == 1
    with psycopg.connect(db.database_url()) as target:
        assert target.execute("SELECT to_regclass('projects')").fetchone() == (None,)
    counts = migrate(path, apply=True)
    assert counts == migrate(path, apply=True)
    assert db.rows("SELECT * FROM workspace_projects") == [{"project_id": "p", "workspace_id": "w"}]
    with db.connect() as conn:
        conn.execute("UPDATE projects SET name='different'")
    with pytest.raises(ValueError, match="differs"):
        migrate(path, apply=True)
    assert db.row("SELECT name FROM projects")["name"] == "different"


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="requires test Postgres")
def test_bad_snapshot_rolls_back_the_entire_copy(tmp_path):
    path = tmp_path / "broken.db"
    with sqlite3.connect(path) as source:
        source.executescript(db.SCHEMA)
        source.execute("PRAGMA foreign_keys=OFF")
        source.execute("INSERT INTO projects VALUES ('p','a','','ready','a','a')")
        source.execute("INSERT INTO workspace_projects VALUES ('missing','p')")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        migrate(path, apply=True)
    assert db.rows("SELECT * FROM projects") == []


def test_named_upsert_and_ledger_order_after_update(dialect):
    statement = db.upsert("context_events", "id project_id query created_at", "id", named=True)
    with db.connect() as conn:
        for key in ("z", "a"):
            conn.execute(statement, dict(id=key, project_id="p", query="query", created_at="now"))
        conn.execute("UPDATE context_events SET query='updated' WHERE id='z'")
    records = db.rows("SELECT * FROM context_events ORDER BY created_at,rowid")
    assert [r["id"] for r in records] == ["z", "a"]
    assert all("mw_sequence" not in r for r in records)


def test_large_revision_number_after_upgrade(dialect):
    with db.connect() as conn:
        conn.execute("ALTER TABLE context_events DROP COLUMN github_pr_number")
    db._initialized_paths.clear()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO context_events(id,project_id,query,created_at,github_pr_number) VALUES ('c','p','question','now',?)",
            (2**40,),
        )
    assert db.row("SELECT github_pr_number FROM context_events")["github_pr_number"] == 2**40


def test_batch_execution_rolls_back_partial_writes(dialect):
    statement = "INSERT INTO answer_activity VALUES (?,?)"
    with db.connect() as conn:
        cursor = conn.executemany(statement, [("a", "first"), ("b", "second")])
        assert cursor.rowcount == 2
    with pytest.raises(db.DATABASE_ERRORS), db.connect() as conn:
        conn.executemany(statement, [("c", "third"), ("a", "duplicate")])
    assert db.rows("SELECT id FROM answer_activity ORDER BY id") == [{"id": "a"}, {"id": "b"}]


def pytest_collection_modifyitems(config, items):
    """Interleave heavy parametrized tests evenly across the CI runners."""
    if "TEST_SHARD" in os.environ:
        index = int(os.environ["TEST_SHARD"])
        count = int(os.environ["TEST_SHARDS"])
        assert 0 <= index < count
        items[:] = items[index::count]
