from __future__ import annotations

import json
from contextlib import nullcontext
from sqlite3 import Connection
from typing import Any

from app.core.database import connect, new_id, row, rows, utcnow


class ScopeService:
    """Team ownership and visibility boundaries for company memory.

    Existing unscoped projects and sources remain workspace-visible. As soon as
    a project or source is assigned to teams, membership becomes an allow-list.
    """

    def project_visibility_sql(
        self, project: str, team_ids: list[str] | None, *, write: bool = False
    ) -> tuple[str, tuple]:
        """SQL predicates accept trusted column expressions, never request text.

        None is the owner/admin bypass; an empty list has no team grants.
        Apply these predicates before ORDER BY/LIMIT, including nested evidence.
        """
        if team_ids is None:
            return "1", ()
        marks = ",".join("?" for _ in team_ids) or "NULL"
        levels = "'write','owner'" if write else "'read','write','owner'"
        return (
            f"(NOT EXISTS (SELECT 1 FROM project_teams pv WHERE pv.project_id={project}) "
            f"OR EXISTS (SELECT 1 FROM project_teams pv WHERE pv.project_id={project} "
            f"AND pv.team_id IN ({marks}) AND pv.access_level IN ({levels})))",
            tuple(team_ids),
        )

    def visible_project_ids(self, workspace_id: str, team_ids: list[str] | None) -> set[str]:
        predicate, params = self.project_visibility_sql("wp.project_id", team_ids)
        return {
            item["project_id"]
            for item in rows(
                f"SELECT wp.project_id FROM workspace_projects wp WHERE wp.workspace_id=? "
                f"AND {predicate}",
                (workspace_id, *params),
            )
        }

    def source_visibility_sql(
        self, project: str, source: str, team_ids: list[str] | None
    ) -> tuple[str, tuple]:
        if team_ids is None:
            return "1", ()
        marks = ",".join("?" for _ in team_ids) or "NULL"
        return (
            f"(NOT EXISTS (SELECT 1 FROM source_scopes sv WHERE sv.project_id={project} "
            f"AND sv.source_id={source}) OR EXISTS (SELECT 1 FROM source_scopes sv "
            f"WHERE sv.project_id={project} AND sv.source_id={source} "
            f"AND sv.team_id IN ({marks})))",
            tuple(team_ids),
        )

    def memory_visibility_sql(self, memory: str, team_ids: list[str] | None) -> tuple[str, tuple]:
        if team_ids is None:
            return "1", ()
        marks = ",".join("?" for _ in team_ids) or "NULL"
        source_sql, source_params = self.source_visibility_sql(
            f"{memory}.project_id", "msource.value", team_ids
        )
        return (
            f"((NOT EXISTS (SELECT 1 FROM memory_scopes mv WHERE mv.memory_id={memory}.id) "
            f"OR EXISTS (SELECT 1 FROM memory_scopes mv WHERE mv.memory_id={memory}.id "
            f"AND mv.team_id IN ({marks}))) AND NOT EXISTS "
            f"(SELECT 1 FROM json_each({memory}.source_ids_json) msource WHERE NOT {source_sql}))",
            (*team_ids, *source_params),
        )

    def memory_references_sql(
        self, references: str, team_ids: list[str] | None, project_ids: set[str] | None = None
    ) -> tuple[str, tuple]:
        if team_ids is None and project_ids is None:
            return "1", ()
        predicate, params = self.memory_visibility_sql("ref_memory", team_ids)
        project_sql, project_params = self.ids_sql("ref_memory.project_id", project_ids)
        return (
            f"NOT EXISTS (SELECT 1 FROM json_each({references}) mref "
            f"JOIN memory_units ref_memory ON ref_memory.id=mref.value "
            f"WHERE NOT {predicate} OR NOT {project_sql})",
            (*params, *project_params),
        )

    def context_visibility_sql(self, team_ids: list[str] | None) -> tuple[str, tuple]:
        source_sql, source_params = self.source_visibility_sql(
            "context_events.project_id", "context_source.value", team_ids
        )
        memory_sql, memory_params = self.memory_references_sql(
            "context_events.evidence_ids_json", team_ids
        )
        return (
            f"NOT EXISTS (SELECT 1 FROM json_each(context_events.source_ids_json) context_source "
            f"WHERE NOT {source_sql}) AND {memory_sql}",
            (*source_params, *memory_params),
        )

    def ingestion_job_visibility_sql(self, team_ids: list[str] | None) -> tuple[str, tuple]:
        if team_ids is None:
            return "1", ()
        marks = ",".join("?" for _ in team_ids) or "NULL"
        source = "json_extract(j.result_json,'$.source_id')"
        source_sql, source_params = self.source_visibility_sql("j.project_id", source, team_ids)
        fallback_sql, fallback_params = self.source_visibility_sql(
            "j.project_id", "job_source.source_id", team_ids
        )
        # Older/aggregate jobs have no exact source provenance. Fail closed if
        # any source in that project is hidden, rather than guessing from a title.
        return (
            f"(j.team_ids_json IS NULL OR j.team_ids_json='[]' OR EXISTS "
            f"(SELECT 1 FROM json_each(j.team_ids_json) jt WHERE jt.value IN ({marks}))) "
            f"AND (({source} IS NOT NULL AND {source_sql}) OR ({source} IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM source_scopes job_source WHERE job_source.project_id=j.project_id "
            f"AND NOT {fallback_sql})))",
            (*team_ids, *source_params, *fallback_params),
        )

    def project_sources_visibility_sql(
        self, project: str, team_ids: list[str] | None
    ) -> tuple[str, tuple]:
        """Conservative boundary for saved aggregates without exact source provenance."""
        if team_ids is None:
            return "1", ()
        source_sql, params = self.source_visibility_sql(
            project, "aggregate_source.source_id", team_ids
        )
        return (
            f"NOT EXISTS (SELECT 1 FROM source_scopes aggregate_source "
            f"WHERE aggregate_source.project_id={project} AND NOT {source_sql})",
            params,
        )

    @staticmethod
    def ids_sql(column: str, ids: set[str] | None) -> tuple[str, tuple]:
        if ids is None:
            return "1", ()
        values = sorted(ids)
        return f"{column} IN ({','.join('?' for _ in values) or 'NULL'})", tuple(values)

    def work_visibility_sql(
        self, team_ids: list[str] | None, project_ids: set[str] | None
    ) -> tuple[str, tuple]:
        """A saved work packet is visible only when all of its evidence is visible."""
        clauses, params = [], []
        for field in ("memory_units", "evidence"):
            project = "COALESCE(NULLIF(json_extract(packet.value,'$.project_id'),''),w.project_id)"
            project_sql, project_params = self.ids_sql(project, project_ids)
            source_sql, source_params = self.source_visibility_sql(
                project, "packet_source.value", team_ids
            )
            single_sql, single_params = self.source_visibility_sql(
                project, "json_extract(packet.value,'$.source_id')", team_ids
            )
            memory_sql, memory_params = self.memory_visibility_sql("packet_memory", team_ids)
            clauses.append(
                f"NOT EXISTS (SELECT 1 FROM json_each(w.context_json,'$.{field}') packet WHERE "
                f"NOT {project_sql} OR NOT {single_sql} OR EXISTS (SELECT 1 FROM "
                f"json_each(packet.value,'$.source_ids') packet_source WHERE NOT {source_sql}) "
                "OR EXISTS (SELECT 1 FROM memory_units packet_memory WHERE "
                "packet_memory.id=COALESCE(json_extract(packet.value,'$.memory_id'),"
                f"json_extract(packet.value,'$.id')) AND NOT {memory_sql}))"
            )
            params.extend((*project_params, *single_params, *source_params, *memory_params))
        return " AND ".join(clauses), tuple(params)

    def create_team(
        self, workspace_id: str, name: str, parent_team_id: str | None = None
    ) -> dict[str, Any]:
        if parent_team_id and not row(
            "SELECT id FROM teams WHERE id=? AND workspace_id=?", (parent_team_id, workspace_id)
        ):
            raise ValueError("Parent team is not in this workspace")
        now = utcnow()
        slug = self._slug(name)
        existing = row("SELECT * FROM teams WHERE workspace_id=? AND slug=?", (workspace_id, slug))
        team_id = existing["id"] if existing else new_id("team")
        with connect() as conn:
            conn.execute(
                """INSERT INTO teams(id,workspace_id,name,slug,parent_team_id,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,parent_team_id=excluded.parent_team_id,updated_at=excluded.updated_at""",
                (
                    team_id,
                    workspace_id,
                    name.strip(),
                    slug,
                    parent_team_id,
                    existing["created_at"] if existing else now,
                    now,
                ),
            )
        return row("SELECT * FROM teams WHERE id=?", (team_id,)) or {}

    def add_member(self, team_id: str, user_id: str, role: str = "member") -> dict[str, Any]:
        if role not in {"lead", "member", "viewer"}:
            raise ValueError("Unsupported team role")
        if not row("SELECT id FROM teams WHERE id=?", (team_id,)):
            raise ValueError("Team not found")
        if not row("SELECT id FROM users WHERE id=?", (user_id,)):
            raise ValueError("User not found")
        with connect() as conn:
            conn.execute(
                """INSERT INTO team_members(team_id,user_id,role,created_at) VALUES (?,?,?,?)
                ON CONFLICT(team_id,user_id) DO UPDATE SET role=excluded.role""",
                (team_id, user_id, role, utcnow()),
            )
        return {"team_id": team_id, "user_id": user_id, "role": role}

    def assign_project(
        self,
        project_id: str,
        team_id: str,
        access_level: str = "read",
        *,
        connection: Connection | None = None,
    ) -> dict[str, Any]:
        if access_level not in {"read", "write", "owner"}:
            raise ValueError("Unsupported project access level")
        with nullcontext(connection) if connection is not None else connect() as conn:
            conn.execute(
                """INSERT INTO project_teams(project_id,team_id,access_level,created_at)
                VALUES (?,?,?,?) ON CONFLICT(project_id,team_id) DO UPDATE SET
                access_level=excluded.access_level""",
                (project_id, team_id, access_level, utcnow()),
            )
        return {"project_id": project_id, "team_id": team_id, "access_level": access_level}

    def list_teams(self, workspace_id: str) -> list[dict[str, Any]]:
        return rows(
            """SELECT t.*,count(DISTINCT tm.user_id) member_count,
            count(DISTINCT pt.project_id) project_count FROM teams t
            LEFT JOIN team_members tm ON tm.team_id=t.id
            LEFT JOIN project_teams pt ON pt.team_id=t.id
            WHERE t.workspace_id=? GROUP BY t.id ORDER BY t.name""",
            (workspace_id,),
        )

    def team_ids_for_user(self, workspace_id: str, user_id: str) -> list[str]:
        return [
            item["id"]
            for item in rows(
                """SELECT t.id FROM teams t JOIN team_members tm ON tm.team_id=t.id
                WHERE t.workspace_id=? AND tm.user_id=?""",
                (workspace_id, user_id),
            )
        ]

    def project_team_ids(self, project_id: str) -> list[str]:
        return [
            item["team_id"]
            for item in rows("SELECT team_id FROM project_teams WHERE project_id=?", (project_id,))
        ]

    def can_access_project(
        self, project_id: str, team_ids: list[str], *, write: bool = False
    ) -> bool:
        grants = rows(
            "SELECT team_id,access_level FROM project_teams WHERE project_id=?", (project_id,)
        )
        if not grants:
            return True
        allowed = set(team_ids)
        levels = {"write", "owner"} if write else {"read", "write", "owner"}
        return any(item["team_id"] in allowed and item["access_level"] in levels for item in grants)

    def bind_source(self, project_id: str, source_id: str, team_ids: list[str]) -> None:
        if not team_ids:
            return
        now = utcnow()
        with connect() as conn:
            for team_id in sorted(set(team_ids)):
                conn.execute(
                    "INSERT OR IGNORE INTO source_scopes VALUES (?,?,?,?)",
                    (source_id, team_id, project_id, now),
                )

    def bind_memory_from_source(self, project_id: str, memory_id: str, source_id: str) -> None:
        grants = rows("SELECT team_id FROM source_scopes WHERE source_id=?", (source_id,))
        if not grants:
            return
        now = utcnow()
        with connect() as conn:
            for grant in grants:
                conn.execute(
                    "INSERT OR IGNORE INTO memory_scopes VALUES (?,?,?,?)",
                    (memory_id, grant["team_id"], project_id, now),
                )

    def visible_memory_ids(self, project_id: str, team_ids: list[str] | None) -> set[str] | None:
        if team_ids is None:
            return None
        predicate, params = self.memory_visibility_sql("m", team_ids)
        return {
            item["id"]
            for item in rows(
                f"SELECT m.id FROM memory_units m WHERE m.project_id=? AND {predicate}",
                (project_id, *params),
            )
        }

    def visible_source_ids(
        self, project_id: str, candidate_ids: set[str], team_ids: list[str] | None
    ) -> set[str]:
        if team_ids is None or not candidate_ids:
            return candidate_ids
        predicate, params = self.source_visibility_sql("?", "candidate.value", team_ids)
        return {
            item["source_id"]
            for item in rows(
                f"SELECT candidate.value source_id FROM json_each(?) candidate WHERE {predicate}",
                (json.dumps(sorted(candidate_ids)), project_id, project_id, *params),
            )
        }

    @staticmethod
    def _slug(value: str) -> str:
        return (
            "-".join(
                part
                for part in "".join(c.lower() if c.isalnum() else " " for c in value).split()
                if part
            )[:80]
            or "team"
        )
