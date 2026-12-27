# Explainer: the Streamlit UI in two modes (v2 Stage 2)

The screens in `ui/app.py` talk to ONE interface, `AgentClient` (`ui/client_base.py`). Two classes
implement it:

| | `DirectClient` (`UI_MODE=direct`, default) | `ApiClient` (`UI_MODE=api`) |
|---|---|---|
| where the agent runs | inside the Streamlit process | inside the FastAPI server |
| how it calls the backend | the API's route functions, as plain Python calls | the same routes over HTTP (`httpx`) |
| who you are | the user picked in the dropdown | a JWT from `POST /auth/login`, kept in `st.session_state` |
| a long turn | runs before `send()` returns | 202 + `turn_id`, then polled every second |
| live / replay | the sidebar switch | the server decides (`API_LLM_MODE`), the switch is disabled |

Both return the same JSON-like dicts (the API's response models) and raise only `ClientError`, with the
same text for the same HTTP status (`error_from`). Only `setup_direct()` and `setup_api()` in `app.py`
know which mode is active.

```
button click
  -> app.py: do("ops_user", lambda c: c.create_session(...)) then send_message(...)
  -> client_for("ops_user")      direct: DirectClient(services, user)   api: ApiClient(url, token)
  -> client.send(session_id, text, progress)
       direct: sessions.post_message(...) (the route function) -> run its background task now
       api:    POST /sessions/{id}/messages -> 202 -> GET /sessions/{id}/turns/{turn_id} every 1 s
  -> a turn dict {status, result, error, llm_mode}
  -> turn_problem(turn): None (done) | "still running" | "replay supports only the listed scenarios" | ...
  -> st.rerun(): the screens re-read the session, evidence, patches, PRD, approvals, audit
```

## One request, step by step: the "1 Dashboard total" button in api mode

Start: the API runs (`API_LLM_MODE=replay`), the UI runs with `UI_MODE=api`, and ops_user has logged in.
The login form called `ApiClient.login` -> `POST /auth/login`, and `state.logins["ops_user"]` holds the
JWT. It is not shown anywhere.

1. **Startup of every rerun.** `setup_api()` calls `GET /health`. If the connection fails, `httpx`
   raises a `TransportError`, which `ApiClient._call` turns into `ClientError("api_down", ...)`. The page
   shows "The API is not running at ..." with the uvicorn command and stops. Otherwise the sidebar shows
   "LLM: OFFLINE replay (chosen by the API server)" and the offline switch is shown disabled.
2. **Click.** The scenario loop runs
   `do("ops_user", lambda c: c.create_session("1 Dashboard total", date(2026, 12, 13)))`. `do()` asks
   `client_for("ops_user")` for an `ApiClient` holding ops_user's token. `create_session` sends
   `POST /sessions {"title", "as_of"}` with `Authorization: Bearer <token>`. The server verifies the JWT,
   checks RBAC `create_request`, saves the session and its as_of, and answers 201 with the session. The
   UI remembers `session_id` and the scenario's suggested messages, and sets `state.pending_send`.
3. **Send.** In the main area, `pending_send` calls `send_message("ops_user", sid, S1_REQUEST)`. An
   `st.empty()` box is the progress line. `ApiClient.send` sends `POST /sessions/{sid}/messages` once and
   gets back **202** `{turn_id, poll}`.
4. **Server side** (see `docs/explainers/fastapi.md`). The route checks the posting rules, saves a
   `queued` turn and returns. A background task then runs the orchestrator: guardrail -> RBAC -> typed RAG
   -> clarifier -> classifier (`bug`) -> bug agent (SQL, code search, patch on a workspace copy, full test
   suite, PR) -> AWAITING_APPROVAL. The turn row becomes `done`, with a `TurnOutcome`.
5. **Polling.** `wait_for_turn` sends `GET /sessions/{sid}/turns/{turn_id}` every second and shows
   "Turn #N running on the server... 4 s". It stops when the status is `done`/`failed`, or when
   `UI_TURN_TIMEOUT_SECONDS` has passed. In that last case it returns the running turn. `report_turn` then
   saves `state.pending_turn` and the screen shows "still running, NOT sent again" with a **Check again**
   button, which makes one `GET` for the same `turn_id`.
6. **Answer.** `turn_problem(turn)` is `None` (done), so nothing is shown as an error. `st.rerun()`. The
   sidebar's `GET /sessions` now lists the session `[AWAITING_APPROVAL]`, and the main area reads
   `GET /sessions/{sid}` (messages, FSM path, labels), `/evidence`, `/patches`, `/prd`,
   `/approvals?session_id=` and `/audit?session_id=`.
7. **What ops_user sees.** The chat with the agent's reply, the metrics (AWAITING_APPROVAL, bug), and the
   evidence. The Audit tab says "Permission denied: ... may not 'view_audit'" (403). Clicking **Approve**
   on the PR sends `POST /approvals/{id}/decision`, which returns 403 and shows "Permission denied: ...
   'approve_pr'; allowed: engineer, admin".
8. **The engineer logs in** (the form; the new user becomes "Acting as") and clicks Approve. The answer
   is 200: the review's message is shown as a success, a release ticket is opened and the state
   becomes TICKET_OPEN.

**In direct mode** the same click runs the same steps 2-8. Only the transport differs: `DirectClient`
calls `sessions.create(...)`, `sessions.post_message(...)` and `approvals.decide(...)` directly, with a new
SQLite connection for each call. The background task that FastAPI would start after the response
(`turns.run_message_turn`) runs before `send()` returns, so the turn is already `done`.

## Interview questions (short answers)

1. **Why one interface instead of `if mode == "api"` in the screens?** The screens then have one code
   path, so a feature cannot work in one mode and be forgotten in the other. Only the two `setup_*`
   functions differ (the login widget and the LLM switch). A test plays every scenario through both
   clients and requires identical results.
2. **How does direct mode follow the same view rules without copying them?** `DirectClient` calls the
   API's own route functions as plain Python functions: the routes ARE the rules
   (`visible_session` -> `can_view_session`, `require_permission` -> `rbac.PERMISSIONS`). Errors go
   through the same `errors.describe_error`. The user comes from the dropdown instead of a JWT.
3. **Where is the JWT, and how do you keep it secret?** Only in `st.session_state.logins` (server
   memory, per browser tab). It is sent only in the `Authorization` header. It is never printed, logged
   or rendered, and `ApiClient.__repr__` leaves it out (a test checks this). On a 401 the UI drops it and
   asks you to log in again.
4. **Why polling, and what happens at the time limit?** The API answers 202 at once because a bug turn
   takes 5-20 s or more. The UI polls `GET .../turns/{id}` every second. At `UI_TURN_TIMEOUT_SECONDS` it
   stops waiting but does NOT resend, because the turn is still running on the server and a resend would
   get 409. It shows **Check again**, which makes one GET for the same `turn_id`.
5. **How do you prove api mode loads no orchestrator or database?** `tests/ui/test_app_starts.py` runs
   `ui/app.py` with Streamlit's AppTest in a fresh Python process, with `UI_MODE=api` and an API that is
   down. It checks the "API is not running" message and that no `backend.engine`, `backend.agents`,
   `backend.api`, `backend.core.db` or RAG module was imported. The backend imports in `app.py` sit inside
   `direct_backend()` / `setup_direct()`.
6. **How do you test api mode without a network?** `ApiClient` takes any `httpx.Client`. The tests pass
   FastAPI's `TestClient` (an httpx client that calls the app in-process: real routes, JSON, JWTs) or an
   `httpx.MockTransport` that fakes 403/409/501/503, a refused connection or a turn that never finishes.
   The sleep and the clock are injected, so the time-limit test does not really wait.
7. **Why is live/replay disabled in the UI in api mode?** The server chooses the LLM (`API_LLM_MODE`),
   and every turn records `llm_mode`. A UI switch could not change that, it would only pretend to. So the
   UI shows the server's mode from `/health`. In replay, an unrecorded message gets "replay supports only
   the listed scenarios" instead of a generic error.
8. **What would you fix before deploying direct mode publicly?** Its dropdown is not a login: anyone can
   pick admin. The view rules and RBAC hold for the chosen user, but identity is not checked. Add a
   password step with the existing `auth.authenticate`, or deploy api mode. Also: demo passwords are
   public, turns block the page, and there is no durable job queue (LIMITATIONS.md).
