import sqlite3
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient

from app.auth.app_auth import (
    REAL_SESSION_PREFIX,
    _hash_token,
    _issue_portable_session,
    create_oauth_session,
    invite_member,
    issue_session,
    logout,
    me_from_token,
)
from app.core.config import settings
from app.core.database import SCHEMA, connect, init_db, row, rows
from app.main import app


def sign_in(label):
    return create_oauth_session(
        "github", label, f"{label}@example.com", label, f"{label} workspace"
    )


def headers(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def team(graph):
    owner = sign_in("owner")
    member = sign_in("member")
    workspace_id = owner["user"]["active_workspace_id"]
    user_id = member["user"]["id"]
    invite_member(workspace_id, member["user"]["email"])
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET status='active' WHERE workspace_id=? AND user_id=?",
            (workspace_id, user_id),
        )
    portable = _issue_portable_session(user_id, workspace_id)["token"]
    return owner, member, workspace_id, user_id, portable


@pytest.mark.parametrize("kind", ["portable", "db"])
@pytest.mark.parametrize("transport", ["cookie", "bearer"])
def test_logout_revokes_presented_token(graph, kind, transport):
    session = sign_in("logout")
    token = session["token"]
    if kind == "db":
        token = issue_session(session["user"]["id"], session["user"]["active_workspace_id"])[
            "token"
        ]
    client = TestClient(app)
    kwargs = {"headers": headers(token)} if transport == "bearer" else {}
    if transport == "cookie":
        client.cookies.set(settings.session_cookie_name, token)
    assert client.get("/api/auth/me", **kwargs).status_code == 200
    assert client.post("/api/auth/logout", **kwargs).status_code == 200
    assert client.get("/api/auth/me", headers=headers(token)).status_code == 401
    assert row("SELECT * FROM sessions WHERE token_hash=?", (_hash_token(token),)) is None
    assert row("SELECT * FROM revoked_sessions WHERE token_hash=?", (_hash_token(token),))


@pytest.mark.parametrize("status", ["removed", "invited", "suspended", None])
def test_hydration_preserves_inactive_or_deleted_membership(team, status):
    _, _, workspace_id, user_id, token = team
    with connect() as conn:
        if status is None:
            conn.execute(
                "DELETE FROM workspace_members WHERE workspace_id=? AND user_id=?",
                (workspace_id, user_id),
            )
        else:
            conn.execute(
                "UPDATE workspace_members SET status=? WHERE workspace_id=? AND user_id=?",
                (status, workspace_id, user_id),
            )
    response = TestClient(app).get(f"/api/workspaces/{workspace_id}/teams", headers=headers(token))
    assert response.status_code in {401, 403}
    membership = row(
        "SELECT status FROM workspace_members WHERE workspace_id=? AND user_id=?",
        (workspace_id, user_id),
    )
    assert membership == ({"status": status} if status else None)


@pytest.mark.parametrize("legacy", [False, True])
def test_fresh_instance_hydrates_and_registers_portable_session(
    graph, monkeypatch, tmp_path, legacy
):
    session = sign_in("fresh")
    token = session["token"]
    claims = jwt.decode(
        token[len(REAL_SESSION_PREFIX) :],
        settings.jwt_secret,
        audience="orgmemory-session",
        algorithms=["HS256"],
    )
    if legacy:
        claims.pop("jti")
        token = REAL_SESSION_PREFIX + jwt.encode(claims, settings.jwt_secret, algorithm="HS256")
    monkeypatch.setattr(settings, "sqlite_path", tmp_path / "fresh.db")
    assert rows("SELECT * FROM sessions") == []
    assert rows("SELECT * FROM revoked_sessions") == []
    principal = me_from_token(token)
    assert principal["id"] == session["user"]["id"]
    assert principal["active_workspace_id"] == session["user"]["active_workspace_id"]
    assert principal["role"] == "owner"
    assert principal["workspaces"][0]["name"] == "fresh workspace"
    stored = row("SELECT * FROM sessions WHERE token_hash=?", (_hash_token(token),))
    assert stored and stored["user_id"] == session["user"]["id"]
    if not legacy:
        assert stored["id"] == claims["jti"]


def test_logout_of_unseen_token_prevents_first_sight_hydration(graph, monkeypatch, tmp_path):
    token = sign_in("unseen")["token"]
    monkeypatch.setattr(settings, "sqlite_path", tmp_path / "fresh.db")
    logout(token)
    assert me_from_token(token) is None
    assert rows("SELECT * FROM users") == []


@pytest.mark.parametrize("change", ["deleted", "expired", "revoked"])
def test_local_session_decisions_prevent_portable_hydration(graph, change):
    token = sign_in("local")["token"]
    with connect() as conn:
        if change == "deleted":
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (_hash_token(token),))
        elif change == "expired":
            conn.execute(
                "UPDATE sessions SET expires_at=? WHERE token_hash=?",
                ((datetime.now(UTC) - timedelta(days=1)).isoformat(), _hash_token(token)),
            )
        else:
            conn.execute(
                "INSERT INTO revoked_sessions VALUES (?,?)",
                (_hash_token(token), datetime.now(UTC).isoformat()),
            )
    assert me_from_token(token) is None


def test_token_never_upgrades_role_or_overwrites_workspace_name(graph):
    session = sign_in("downgraded")
    workspace_id = session["user"]["active_workspace_id"]
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET role='viewer' WHERE workspace_id=?", (workspace_id,)
        )
        conn.execute("UPDATE workspaces SET name='Renamed locally' WHERE id=?", (workspace_id,))
    principal = me_from_token(session["token"])
    assert principal["role"] == "viewer"
    assert principal["workspaces"][0]["name"] == "Renamed locally"
    assert (
        TestClient(app)
        .delete(
            f"/api/workspaces/{workspace_id}/members/{session['user']['id']}",
            headers=headers(session["token"]),
        )
        .status_code
        == 403
    )


@pytest.mark.parametrize("role", ["owner", "admin", "member", "viewer"])
def test_only_owner_or_admin_can_remove_and_all_workspace_sessions_are_revoked(team, role):
    owner, member, workspace_id, user_id, token = team
    actor_id = owner["user"]["id"]
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?",
            (role, workspace_id, actor_id),
        )
    db_token = issue_session(user_id, workspace_id)["token"]
    another_portable = _issue_portable_session(user_id, workspace_id)["token"]
    legacy_db_token = issue_session(user_id)["token"]
    response = TestClient(app).delete(
        f"/api/workspaces/{workspace_id}/members/{user_id}", headers=headers(owner["token"])
    )
    allowed = role in {"owner", "admin"}
    assert response.status_code == (200 if allowed else 403)
    membership = row(
        "SELECT status FROM workspace_members WHERE workspace_id=? AND user_id=?",
        (workspace_id, user_id),
    )
    assert membership["status"] == ("removed" if allowed else "active")
    for old_token in (token, db_token, another_portable, legacy_db_token):
        if allowed:
            assert me_from_token(old_token) is None
            assert row(
                "SELECT * FROM revoked_sessions WHERE token_hash=?", (_hash_token(old_token),)
            )
        else:
            assert me_from_token(old_token)
    # Removal is scoped: the member's personal workspace session still works.
    assert me_from_token(member["token"])
    if allowed:
        # Reinstating membership later must not revive stolen sessions.
        with connect() as conn:
            conn.execute(
                "UPDATE workspace_members SET status='active' WHERE workspace_id=? AND user_id=?",
                (workspace_id, user_id),
            )
        assert me_from_token(token) is None


@pytest.mark.parametrize("actor", ["owner", "admin"])
def test_last_owner_cannot_be_removed(team, actor):
    owner, _, workspace_id, user_id, member_token = team
    if actor == "admin":
        with connect() as conn:
            conn.execute(
                "UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",
                (workspace_id, user_id),
            )
    response = TestClient(app).delete(
        f"/api/workspaces/{workspace_id}/members/{owner['user']['id']}",
        headers=headers(owner["token"] if actor == "owner" else member_token),
    )
    assert response.status_code == 400
    assert "last owner" in response.json()["detail"]
    assert me_from_token(owner["token"])["role"] == "owner"


def test_owner_can_be_removed_when_another_active_owner_remains(team):
    owner, _, workspace_id, user_id, token = team
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",
            (workspace_id, user_id),
        )
    response = TestClient(app).delete(
        f"/api/workspaces/{workspace_id}/members/{owner['user']['id']}", headers=headers(token)
    )
    assert response.status_code == 200
    assert me_from_token(owner["token"]) is None
    assert me_from_token(token)["role"] == "owner"


def test_member_removal_rejects_other_workspace_owner(team):
    _, _, workspace_id, user_id, _ = team
    outsider = sign_in("outsider")
    assert (
        TestClient(app)
        .delete(
            f"/api/workspaces/{workspace_id}/members/{user_id}", headers=headers(outsider["token"])
        )
        .status_code
        == 403
    )


def test_existing_database_gains_revocation_table_and_delete_trigger(graph):
    # Simulate the schema shipped before revocation support.
    start = SCHEMA.index("CREATE TABLE IF NOT EXISTS revoked_sessions")
    end = SCHEMA.index("CREATE TABLE IF NOT EXISTS knowledge_items", start)
    with sqlite3.connect(settings.sqlite_path) as conn:
        conn.executescript(SCHEMA[:start] + SCHEMA[end:])
    init_db()
    session = sign_in("upgrade")
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_hash_token(session["token"]),))
    assert row(
        "SELECT * FROM revoked_sessions WHERE token_hash=?", (_hash_token(session["token"]),)
    )
    assert me_from_token(session["token"]) is None
