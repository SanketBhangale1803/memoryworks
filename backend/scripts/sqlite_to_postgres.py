"""Preview a SQLite snapshot, or copy it atomically into empty DATABASE_URL.

Run with writes paused: python scripts/sqlite_to_postgres.py PATH [--apply].
A repeated apply only accepts an exact replay. Never prints URLs or row values.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import psycopg
from psycopg import sql

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.core.database import SCHEMA, database_url, initialize_postgres

# The shared schema declares parents before children.
TABLES = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA)


def _count(conn, table):
    return conn.execute(
        sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
    ).fetchone()[0]


def _transfer(source, target, table, count, replay):
    # Old files may have a different column order and lack later additions.
    # Name every column and let the shared migration defaults fill new fields.
    columns = [r[1] for r in source.execute(f'PRAGMA table_info("{table}")')]
    names = sql.SQL(",").join(map(sql.Identifier, columns))
    relation = sql.Identifier(table)
    projection = sql.SQL("SELECT {} FROM {}").format(names, relation)
    target.execute(
        sql.SQL("CREATE TEMP TABLE mw_batch ON COMMIT DROP AS {} WITH NO DATA").format(projection)
    )
    target.execute("ALTER TABLE mw_batch ADD COLUMN ordinal BIGINT GENERATED ALWAYS AS IDENTITY")
    select = ",".join('"' + c.replace('"', '""') + '"' for c in columns)
    with (
        target.cursor() as cur,
        cur.copy(sql.SQL("COPY mw_batch ({}) FROM STDIN").format(names)) as stream,
    ):
        for record in source.execute(f'SELECT {select} FROM "{table}" ORDER BY rowid'):
            stream.write_row(record)
    if replay:
        difference = sql.SQL("SELECT {} FROM mw_batch EXCEPT ALL {} LIMIT 1").format(
            names, projection
        )
        if target.execute(difference).fetchone() is not None:
            raise ValueError(f"{table}: target differs from the snapshot")
    else:
        target.execute(
            sql.SQL("INSERT INTO {} ({}) SELECT {} FROM mw_batch ORDER BY ordinal").format(
                relation, names, names
            )
        )
    target.execute("DROP TABLE pg_temp.mw_batch")
    if _count(target, table) != count:
        raise ValueError(f"{table}: count verification failed")


def migrate(path: Path, *, apply: bool = False):
    url = database_url()
    if not url:
        raise ValueError("Set DATABASE_URL to a PostgreSQL target")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        tables = {
            r[0]
            for r in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if "projects" not in tables or tables.difference(TABLES):
            raise ValueError(
                "Unexpected SQLite schema. Check the source file and application version."
            )
        counts = {
            t: source.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] if t in tables else 0
            for t in TABLES
        }
        with psycopg.connect(url) as target:
            if apply:
                initialize_postgres(target)
                target.execute(
                    sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(
                        sql.SQL(",").join(map(sql.Identifier, TABLES))
                    )
                )
            else:
                target.execute("SET TRANSACTION READ ONLY")
            existing = {
                r[0]
                for r in target.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=current_schema()"
                )
            }
            before = {t: _count(target, t) if t in existing else 0 for t in TABLES}
            replay = any(before.values())
            if replay and before != counts:
                raise ValueError("Target is not empty and counts differ. No data copied.")
            for table, count in counts.items():
                if apply and count:
                    _transfer(source, target, table, count, replay)
                print(
                    f"{table}: sqlite={count} postgres={_count(target,table) if apply else before[table]}"
                )
    print("Verified" if apply else "Dry run only. Use --apply to copy and verify.")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        migrate(args.source, apply=args.apply)
    except (sqlite3.Error, psycopg.Error) as exc:
        sys.exit(f"Migration failed ({type(exc).__name__}). No changes committed.")
    except ValueError as exc:
        sys.exit(str(exc))
