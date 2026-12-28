"""The ONE interface the Streamlit screens use, whichever UI mode is active.

    DirectClient (ui/direct_client.py)  UI_MODE=direct: calls the API's route functions inside the UI process
    ApiClient    (ui/api_client.py)     UI_MODE=api:    calls the same routes over HTTP, with a JWT

Both return the same JSON-like dicts (the API's response models, e.g. a turn = TurnOut) and raise only
ClientError, with the same friendly message for the same HTTP status. So the screens never ask which mode
is active. This module imports nothing from backend/: api mode must not load the orchestrator or the DB.
"""

from collections.abc import Callable
from datetime import date
from typing import Any, Protocol

JSON = dict[str, Any]
Progress = Callable[[str], None]          # shows a progress line ("Turn #3 running... 12 s")

API_DOWN = ("The API is not running (or not answering) at {url}. Start it in another terminal:\n"
            ".\\.venv\\Scripts\\python.exe -m uvicorn backend.api.main:app --port 8000")
REPLAY_ONLY = ("Replay mode only has recorded answers for the listed demo scenarios (the scenario buttons). "
               "This message is not one of them, so the AI did not answer it and no label was given. Start a "
               "new session from a scenario button, or use live mode (a Groq key) to type your own message.")
REPLAY_ONLY_PUBLIC = ("This public demo only has recorded AI answers for the listed scenarios (the scenario buttons "
                      "in the sidebar). This message is not one of them, so the AI did not answer it and no "
                      "label was given. Please start a scenario from its button.")
PLEASE_WAIT = ("Please wait: another visitor's agent run is in progress. This demo runs one at a time; yours "
               "starts automatically.")
STILL_BUSY = ("Please wait: other visitors' agent runs are still in progress. Nothing was sent or changed; "
              "please try again in a minute.")
DEMO_EXPIRED = "Your demo data was deleted after {hours} hours without use. This is a fresh start."
REPLAY_NO_STEP = ("Replay mode has no recorded answer for this step (the recordings cover each scenario's "
                  "main path only, e.g. not a second investigation after a rejected PR). The session state "
                  "was kept.")
LLM_DOWN = ("The AI model could not be reached (rate limit or outage). The session state was kept; "
            "try again later.")
STILL_RUNNING = ("Turn #{turn_id} is still running (status: {status}). The message was NOT sent again. "
                 "Click \"Check again\" in a moment.")


class ClientError(Exception):
    """Any failure the screens should show to the user. `code` lets them react (e.g. log in again)."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def error_from(status: int, code: str, message: str) -> ClientError:
    """HTTP status + the API's error code/message -> the friendly ClientError. Both clients use this."""
    if status == 401:
        if code == "invalid_login":
            return ClientError("invalid_login", "Wrong username or password.", status)
        return ClientError("login_expired", "Your login has expired or is no longer valid. Please log in again.",
                           status)
    friendly = {
        403: ("forbidden", "Permission denied: {}"),
        404: ("not_found", "Not found: {}"),
        409: ("conflict", "Not possible right now: {}"),
        422: ("invalid_request", "Invalid input: {}"),
        501: ("not_implemented", "Not built yet: {}"),
        503: ("llm_unavailable", "The AI model is unavailable: {}"),
    }
    kind, template = friendly.get(status, ("server_error", "The server could not do this ({}). Try again."))
    return ClientError(kind, template.format(message), status)


def turn_problem(turn: JSON, public_demo: bool = False) -> str | None:
    """What to tell the user about a turn that did not finish normally; None if it is done."""
    status, error, replay = turn["status"], turn.get("error") or "", turn.get("llm_mode") == "replay"
    if status in ("queued", "running"):
        return STILL_RUNNING.format(turn_id=turn["id"], status=status)
    if status == "done":
        return None
    if error.startswith("llm_unavailable"):
        if replay:
            return REPLAY_ONLY_PUBLIC if public_demo else REPLAY_ONLY
        return LLM_DOWN
    if error.startswith("agent_paused"):
        return REPLAY_NO_STEP if replay else f"The agent paused: {error.removeprefix('agent_paused: ')}"
    return f"The turn failed: {error}"


class AgentClient(Protocol):
    """Everything the screens can do. One client acts as ONE user (direct: picked user; api: JWT)."""
    username: str

    def info(self) -> JSON: ...          # {"ui_mode", "llm_mode", "model"} (+ "public_demo": True in the demo)
    def list_sessions(self) -> list[JSON]: ...                     # only the sessions this user may view
    def create_session(self, title: str, as_of: date | None) -> JSON: ...
    def session(self, session_id: int) -> JSON: ...                # messages, fsm_path, labels, ...
    def send(self, session_id: int, text: str, progress: Progress | None = None) -> JSON: ...   # a turn
    def turn(self, session_id: int, turn_id: int) -> JSON: ...     # one look at a turn ("Check again")
    def evidence(self, session_id: int) -> JSON: ...
    def patches(self, session_id: int) -> JSON: ...
    def prd(self, session_id: int) -> JSON: ...
    def approvals(self, session_id: int) -> list[JSON]: ...
    def decide(self, approval_id: int, decision: str, comment: str = "",
               progress: Progress | None = None) -> JSON: ...      # + "turn_result" if it started a turn
    def resolve(self, conflict_id: int, choice: str, merged_text: str = "") -> JSON: ...
    def audit(self, session_id: int) -> list[JSON]: ...
