"""UI_MODE=api: the screens' AgentClient over HTTP. Imports only httpx (no orchestrator, no database).

- Login: POST /auth/login -> JWT. The Streamlit app keeps the token in st.session_state and gives it to
  the client for each call; it is sent only in the Authorization header, never printed, logged or shown
  (repr() leaves it out).
- A message is a background turn on the server: POST -> 202 + turn_id, then GET the turn every
  `poll_every_s` until it is done/failed or `timeout_s` has passed. After the time limit the turn is
  returned as it is ("running"): the message is NOT sent again; the screen offers "Check again".
- Every HTTP error becomes a ClientError with a friendly message (client_base.error_from); a connection
  failure becomes code "api_down".
"""

import time
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx

from ui.client_base import API_DOWN, JSON, ClientError, Progress, error_from


class ApiClient:
    def __init__(self, base_url: str, username: str = "", token: str | None = None,
                 http: httpx.Client | None = None, timeout_s: float = 300.0, poll_every_s: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self._token = token
        self.http = http or httpx.Client(timeout=15.0)
        self.timeout_s, self.poll_every_s = timeout_s, poll_every_s
        self.sleep, self.monotonic = sleep, monotonic   # injected so tests need no real waiting

    def __repr__(self) -> str:   # never the token
        return f"ApiClient({self.base_url!r}, username={self.username!r})"

    # ------------------------------------------------------------------ one HTTP call
    def _call(self, method: str, path: str, body: JSON | None = None, params: JSON | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            response = self.http.request(method, self.base_url + path, json=body, params=params, headers=headers)
        except httpx.TransportError as error:       # refused, DNS, timeout: the API is not there
            raise ClientError("api_down", API_DOWN.format(url=self.base_url)) from error
        if response.status_code >= 400:
            try:
                problem = response.json()["error"]
                code, message = str(problem["code"]), str(problem["message"])
            except (ValueError, KeyError, TypeError):
                code, message = "http_error", response.text[:200]
            raise error_from(response.status_code, code, message)
        return response.json()

    # ------------------------------------------------------------------ login + server info
    def login(self, username: str, password: str) -> JSON:
        """Returns the TokenOut dict; the caller keeps access_token in Streamlit session state."""
        return self._call("POST", "/auth/login", {"username": username, "password": password})

    def info(self) -> JSON:
        health = self._call("GET", "/health")
        return {"ui_mode": "api", "llm_mode": health["llm_mode"], "model": health["model"]}

    # ------------------------------------------------------------------ sessions + turns
    def list_sessions(self) -> list[JSON]:
        return self._call("GET", "/sessions")

    def create_session(self, title: str, as_of: date | None) -> JSON:
        return self._call("POST", "/sessions", {"title": title[:200], "as_of": as_of.isoformat() if as_of else None})

    def session(self, session_id: int) -> JSON:
        return self._call("GET", f"/sessions/{session_id}")

    def send(self, session_id: int, text: str, progress: Progress | None = None) -> JSON:
        accepted = self._call("POST", f"/sessions/{session_id}/messages", {"text": text})   # 202, once
        return self.wait_for_turn(session_id, accepted["turn_id"], progress)

    def turn(self, session_id: int, turn_id: int) -> JSON:
        return self._call("GET", f"/sessions/{session_id}/turns/{turn_id}")

    def wait_for_turn(self, session_id: int, turn_id: int, progress: Progress | None = None) -> JSON:
        """Poll until done/failed, or until the time limit: then the still-running turn is returned."""
        started = self.monotonic()
        while True:
            turn = self.turn(session_id, turn_id)
            elapsed = self.monotonic() - started
            if turn["status"] in ("done", "failed") or elapsed >= self.timeout_s:
                return turn
            if progress:
                progress(f"Turn #{turn_id} {turn['status']} on the server... {elapsed:.0f} s "
                         f"(time limit {self.timeout_s:.0f} s)")
            self.sleep(self.poll_every_s)

    # ------------------------------------------------------------------ what the tabs show
    def evidence(self, session_id: int) -> JSON:
        return self._call("GET", f"/sessions/{session_id}/evidence")

    def patches(self, session_id: int) -> JSON:
        return self._call("GET", f"/sessions/{session_id}/patches")

    def prd(self, session_id: int) -> JSON:
        return self._call("GET", f"/sessions/{session_id}/prd")

    def approvals(self, session_id: int) -> list[JSON]:
        return self._call("GET", "/approvals", params={"session_id": session_id})

    def audit(self, session_id: int) -> list[JSON]:
        return self._call("GET", "/audit", params={"session_id": session_id, "limit": 500})

    # ------------------------------------------------------------------ human decisions
    def decide(self, approval_id: int, decision: str, comment: str = "",
               progress: Progress | None = None) -> JSON:
        result: JSON = self._call("POST", f"/approvals/{approval_id}/decision",
                                  {"decision": decision, "comment": comment})
        if result.get("turn"):         # a rejected PR: the re-investigation runs as a background turn
            turn = result["turn"]
            result["turn_result"] = self.wait_for_turn(turn["session_id"], turn["turn_id"], progress)
        return result

    def resolve(self, conflict_id: int, choice: str, merged_text: str = "") -> JSON:
        return self._call("POST", f"/prd-conflicts/{conflict_id}/resolve",
                          {"choice": choice, "merged_text": merged_text})
