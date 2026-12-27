"""ApiClient on its own: error messages, login expiry, API down, the polling time limit. No network:
httpx.MockTransport answers in-process, or FastAPI's TestClient runs the real app."""

import json

import httpx
import pytest

from backend.api.replay import ReplayLLM
from tests.api.conftest import PASSWORDS
from ui.api_client import ApiClient
from ui.client_base import LLM_DOWN, REPLAY_NO_STEP, REPLAY_ONLY, ClientError, turn_problem


def answering(status: int, code: str, message: str) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, json={"error": {"code": code, "message": message}}))


def client_with(transport: httpx.MockTransport, **kwargs) -> ApiClient:
    return ApiClient("http://api.test", username="ops_user", token="secret-token-value",
                     http=httpx.Client(transport=transport), **kwargs)


@pytest.mark.parametrize("status, code, expected_code, expected_start", [
    (403, "forbidden", "forbidden", "Permission denied: "),
    (409, "session_busy", "conflict", "Not possible right now: "),
    (501, "not_implemented", "not_implemented", "Not built yet: "),
    (503, "llm_unavailable", "llm_unavailable", "The AI model is unavailable: "),
    (401, "invalid_token", "login_expired", "Your login has expired"),
    (401, "invalid_login", "invalid_login", "Wrong username or password."),
    (500, "internal_error", "server_error", "The server could not do this"),
])
def test_http_errors_become_clear_messages(status, code, expected_code, expected_start):
    client = client_with(answering(status, code, "server says why"))
    with pytest.raises(ClientError) as error:
        client.list_sessions()
    assert error.value.code == expected_code and error.value.message.startswith(expected_start)
    assert error.value.status == status
    if status in (403, 409, 501, 503):
        assert error.value.message.endswith("server says why")       # the server's reason is kept


def test_api_not_running_says_how_to_start_it():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)
    with pytest.raises(ClientError) as error:
        client_with(httpx.MockTransport(refuse)).info()
    assert error.value.code == "api_down"
    assert "http://api.test" in error.value.message and "uvicorn backend.api.main:app" in error.value.message


def test_the_token_is_sent_only_in_the_header_and_never_shown():
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])
    client = client_with(httpx.MockTransport(record))
    client.list_sessions()
    assert seen[0].headers["Authorization"] == "Bearer secret-token-value"
    assert "secret-token-value" not in repr(client) and "secret-token-value" not in str(seen[0].url)


def test_polling_stops_at_the_time_limit_without_resending_and_check_again_finds_the_result():
    posts, status = [], {"now": "running"}

    def server(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(json.loads(request.content))
            return httpx.Response(202, json={"turn_id": 7, "session_id": 3, "status": "queued", "llm_mode": "live",
                                             "poll": "/sessions/3/turns/7"})
        done = status["now"] == "done"
        return httpx.Response(200, json={"id": 7, "session_id": 3, "status": status["now"], "llm_mode": "live",
                                         "error": None, "result": {"fsm_state": "CLASSIFIED"} if done else None})

    clock = iter(range(0, 1000, 2))                       # each look at the clock: +2 s
    progress: list[str] = []
    client = client_with(httpx.MockTransport(server), timeout_s=10, sleep=lambda _s: None,
                         monotonic=lambda: float(next(clock)))
    turn = client.send(3, "the dashboard is wrong", progress=progress.append)

    assert turn["status"] == "running" and len(posts) == 1           # the message was sent exactly once
    assert "NOT sent again" in turn_problem(turn) and "Check again" in turn_problem(turn)
    assert progress and progress[0].startswith("Turn #7 running on the server")
    status["now"] = "done"
    assert client.turn(3, 7)["status"] == "done" and len(posts) == 1   # "Check again" = one GET, no resend


@pytest.mark.parametrize("error, mode, expected", [
    ("llm_unavailable: ... Replay mode only has recorded answers ...", "replay", REPLAY_ONLY),
    ("llm_unavailable: the AI model could not be reached", "live", LLM_DOWN),
    ("agent_paused: no recorded answer", "replay", REPLAY_NO_STEP),
])
def test_failed_turns_get_a_specific_explanation(error, mode, expected):
    assert turn_problem({"id": 1, "status": "failed", "error": error, "llm_mode": mode}) == expected


def test_an_expired_login_asks_to_log_in_again(start_api):
    api = start_api(ReplayLLM())
    token = ApiClient("http://testserver", http=api.client).login("ops_user", PASSWORDS["ops_user"])["access_token"]
    client = ApiClient("http://testserver", username="ops_user", token=token, http=api.client)
    assert client.list_sessions() == []

    api.clock.advance(minutes=61)                       # JWT_EXPIRY_MINUTES is 60
    with pytest.raises(ClientError) as error:
        client.list_sessions()
    assert error.value.code == "login_expired" and "log in again" in error.value.message


def test_a_wrong_password_is_refused_with_a_clear_message(start_api):
    api = start_api(ReplayLLM())
    with pytest.raises(ClientError) as error:
        ApiClient("http://testserver", http=api.client).login("ops_user", "wrong-password")
    assert error.value.code == "invalid_login" and error.value.message == "Wrong username or password."
