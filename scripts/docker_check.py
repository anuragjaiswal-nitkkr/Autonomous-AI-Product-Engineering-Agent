"""Docker check: play Scenario 1 against a running API, through the UI's own ApiClient (login, poll, approve).

    docker compose exec ui python scripts/docker_check.py

Run inside the `ui` container it also proves that the UI container reaches the API container (API_BASE_URL).
Needs replay mode (the compose default). Exit code 1 if any step differs from what is expected.
"""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.auth import DEMO_USERS  # noqa: E402
from backend.core.config import get_settings  # noqa: E402
from tests.stage4.fakes import S1_REQUEST  # noqa: E402
from ui.api_client import ApiClient  # noqa: E402
from ui.client_base import ClientError  # noqa: E402

BASE_URL = get_settings().api_base_url


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    if not ok:
        sys.exit(1)


def logged_in(username: str) -> ApiClient:
    token = ApiClient(BASE_URL).login(username, DEMO_USERS[username][1])["access_token"]
    return ApiClient(BASE_URL, username, token)


def main() -> None:
    info = ApiClient(BASE_URL).info()
    check("API is up in replay mode", info["llm_mode"] == "replay", BASE_URL)
    ops, engineer = logged_in("ops_user"), logged_in("engineer")

    session_id = ops.create_session("Docker check: scenario 1", date(2026, 12, 13))["id"]
    turn = ops.send(session_id, S1_REQUEST, progress=lambda line: print(f"      {line}", flush=True))
    check("Scenario 1 turn finished", turn["status"] == "done", turn.get("error") or "")
    check("waiting for the engineer", turn["result"]["fsm_state"] == "AWAITING_APPROVAL", turn["result"]["fsm_state"])

    attempt = ops.patches(session_id)["attempts"][-1]
    check("patch tested in the container", bool(attempt["tests_passed"]), attempt["test_summary"])

    approval_id = turn["result"]["approval_id"]
    try:
        ops.decide(approval_id, "approve")
        check("ops_user may not approve the PR", False, "it was allowed")
    except ClientError as error:
        check("ops_user may not approve the PR", error.code == "forbidden", error.code)

    decision = engineer.decide(approval_id, "approve", "docker check")
    check("engineer approves", decision["fsm_state"] == "TICKET_OPEN", decision["fsm_state"])
    print("DOCKER CHECK PASSED")


if __name__ == "__main__":
    main()
