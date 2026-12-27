"""Health, login, JWT checks and LLM-mode selection (replay is never chosen silently)."""

from pydantic import SecretStr

from backend.api.dependencies import LiveLLM, choose_llm
from backend.api.replay import ReplayLLM
from tests.api.conftest import Clock


def test_health_reports_database_and_llm_mode_without_secrets(api):
    response = api.client.get("/health")                      # no login needed
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "llm_mode": "fake", "model": None}
    secrets = [api.services.settings.jwt_secret.get_secret_value(),
               api.services.settings.groq_api_key.get_secret_value()]
    assert not any(secret in response.text for secret in secrets)


def test_valid_login_returns_a_token_that_works(api):
    response = api.client.post("/auth/login", json={"username": "engineer", "password": "eng-demo-pass"})
    assert response.status_code == 200
    body = response.json()
    assert body["role"] == "engineer" and body["token_type"] == "bearer" and body["expires_in_minutes"] == 60
    me = api.client.get("/sessions", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200


def test_wrong_password_is_401_and_audited(api):
    response = api.client.post("/auth/login", json={"username": "engineer", "password": "wrong"})
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "invalid_login", "message": "invalid username or password"}}
    conn = api.db()
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE event_type = 'login_failed'").fetchone()[0] == 1
    conn.close()


def test_missing_expired_and_changed_tokens_are_401(api):
    assert api.client.get("/sessions").status_code == 401                      # no token
    headers = api.headers("ops_user")
    token = headers["Authorization"].removeprefix("Bearer ")

    header, payload, signature = token.split(".")
    changed = f"{header}.{payload}.{signature[:-2]}{'AA' if signature[-2:] != 'AA' else 'BB'}"
    response = api.client.get("/sessions", headers={"Authorization": f"Bearer {changed}"})
    assert response.status_code == 401 and response.json()["error"]["code"] == "invalid_token"

    api.clock.advance(minutes=61)                                                # token lifetime is 60 minutes
    response = api.client.get("/sessions", headers=headers)
    assert response.status_code == 401 and "expired" in response.json()["error"]["message"]


def test_role_comes_from_the_token_not_the_body(api):
    session_id = api.new_session("ops_user")
    # an ops_user claiming to be admin in the body changes nothing: the extra field is ignored
    response = api.client.post("/sessions", headers=api.headers("ops_user"),
                               json={"title": "x", "role": "admin", "user_id": 99})
    assert response.status_code == 201 and response.json()["owner"] == "ops_user"
    assert api.get("/audit", "ops_user").status_code == 403
    assert session_id > 0


def test_llm_mode_auto_is_live_only_with_a_key_and_replay_only_when_asked(api_settings):
    no_key = api_settings.model_copy(update={"groq_api_key": None, "api_llm_mode": "auto"})
    assert choose_llm(no_key) is None                                            # -> 503, never silent replay
    assert choose_llm(no_key.model_copy(update={"api_llm_mode": "live"})) is None
    with_key = no_key.model_copy(update={"groq_api_key": SecretStr("k")})
    assert isinstance(choose_llm(with_key), LiveLLM)
    assert isinstance(choose_llm(with_key.model_copy(update={"api_llm_mode": "replay"})), ReplayLLM)


def test_without_an_llm_health_says_unavailable_and_messages_get_503(start_api):
    api = start_api(no_llm=True, clock=Clock())
    assert api.client.get("/health").json()["llm_mode"] == "unavailable"
    session_id = api.new_session("ops_user")
    response = api.post(f"/sessions/{session_id}/messages", "ops_user", {"text": "dashboard total is wrong"})
    assert response.status_code == 503 and response.json()["error"]["code"] == "llm_unavailable"
    conn = api.db()
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0        # nothing was queued
    conn.close()
