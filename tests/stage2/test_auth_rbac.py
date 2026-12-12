import base64
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from backend.core import auth
from backend.core.config import Settings
from backend.core.rbac import PERMISSIONS, PermissionDenied, is_allowed, require_permission

NOW = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def users(conn: sqlite3.Connection, settings: Settings) -> dict[str, auth.User]:
    return {user.username: user for user in auth.seed_demo_users(conn, settings)}


def test_password_hash_roundtrip() -> None:
    stored = auth.hash_password("s3cret", iterations=1000)
    assert stored.startswith("pbkdf2_sha256$1000$")
    assert auth.verify_password("s3cret", stored)
    assert not auth.verify_password("wrong", stored)
    assert auth.hash_password("s3cret", 1000) != stored  # random salt each time


def test_seed_demo_users_is_idempotent(conn: sqlite3.Connection, settings: Settings) -> None:
    auth.seed_demo_users(conn, settings)
    auth.seed_demo_users(conn, settings)
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 4


def test_login_and_jwt_roundtrip(conn: sqlite3.Connection, settings: Settings, users: dict) -> None:
    token = auth.login(conn, "ops_user", "ops-demo-pass", settings, NOW)
    user = auth.verify_token(token, settings, NOW + timedelta(minutes=5))
    assert user.username == "ops_user" and user.role == "ops_user"


def test_wrong_password_is_rejected_and_audited(conn: sqlite3.Connection, settings: Settings, users: dict) -> None:
    with pytest.raises(auth.AuthError):
        auth.login(conn, "ops_user", "nope", settings, NOW)
    assert conn.execute("SELECT event_type FROM audit_logs ORDER BY id DESC").fetchone()[0] == "login_failed"


def test_expired_token_is_rejected(conn: sqlite3.Connection, settings: Settings, users: dict) -> None:
    token = auth.login(conn, "engineer", "eng-demo-pass", settings, NOW)
    with pytest.raises(auth.InvalidToken, match="expired"):
        auth.verify_token(token, settings, NOW + timedelta(minutes=settings.jwt_expiry_minutes))


def test_tampered_token_is_rejected(conn: sqlite3.Connection, settings: Settings, users: dict) -> None:
    """An ops_user edits their own token to say role=admin, without being able to re-sign it."""
    token = auth.login(conn, "ops_user", "ops-demo-pass", settings, NOW)
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["role"] = "admin"
    forged_payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()

    with pytest.raises(auth.InvalidToken):
        auth.verify_token(f"{header}.{forged_payload}.{signature}", settings, NOW)


def test_token_signed_with_other_secret_is_rejected(settings: Settings) -> None:
    forged = jwt.encode({"sub": "1", "username": "x", "role": "admin", "exp": 9_999_999_999},
                        "attacker-controlled-secret-0123456789abcdef", algorithm="HS256")
    with pytest.raises(auth.InvalidToken):
        auth.verify_token(forged, settings, NOW)


def test_rbac_approve_pr(conn: sqlite3.Connection, users: dict) -> None:
    with pytest.raises(PermissionDenied):
        require_permission(conn, users["ops_user"], "approve_pr")
    with pytest.raises(PermissionDenied):
        require_permission(conn, users["pm_stakeholder"], "approve_pr")
    require_permission(conn, users["engineer"], "approve_pr")   # no exception
    require_permission(conn, users["admin"], "approve_pr")


def test_nobody_can_deploy_production(users: dict) -> None:
    assert PERMISSIONS["deploy_production"] == ()
    for user in users.values():
        assert not is_allowed(user.role, "deploy_production")


def test_unknown_action_is_denied(users: dict) -> None:
    assert not is_allowed("admin", "launch_missiles")


def test_denials_are_audited(conn: sqlite3.Connection, users: dict) -> None:
    with pytest.raises(PermissionDenied, match="may not 'approve_pr'"):
        require_permission(conn, users["ops_user"], "approve_pr", session_id=None)
    row = conn.execute("SELECT * FROM audit_logs WHERE event_type = 'permission_denied'").fetchone()
    assert row["actor"] == "ops_user"
    assert '"action": "approve_pr"' in row["payload_json"]


@pytest.mark.parametrize(("role", "action", "allowed"), [
    ("ops_user", "create_request", True),
    ("pm_stakeholder", "approve_prd", True),
    ("engineer", "approve_prd", False),
    ("pm_stakeholder", "resolve_prd_conflict", True),
    ("engineer", "approve_config_change", False),
    ("admin", "approve_config_change", True),
    ("engineer", "update_ticket_status", True),
    ("ops_user", "view_audit", False),
])
def test_permission_table(role: str, action: str, allowed: bool) -> None:
    assert is_allowed(role, action) is allowed
