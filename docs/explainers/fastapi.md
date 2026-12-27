# Explainer: the FastAPI layer (v2 Stage 1)

The API is a **thin HTTP layer**. It does not contain business logic: every decision (guardrail, RBAC,
FSM transition, patching, PRD conflicts) is still made by the code that the Streamlit UI and the tests
already use. The API only (1) checks who you are, (2) checks you may do it, (3) calls the existing
function, (4) turns the result or the exception into JSON.

```
HTTP request
  -> FastAPI validates the body with a Pydantic model (bad input -> 422)
  -> Depends(): new SQLite connection, user from the verified JWT (bad token -> 401)
  -> route: view/post rule, then the EXISTING function (orchestrator, review, pm_agent, rbac)
  -> exception? errors.py maps it to a status code + {"error": {"code", "message"}}
  -> response validated against its Pydantic model
```

## What each file does

| File | Job |
|---|---|
| `backend/api/main.py` | `create_app()`: builds the app, adds error handlers and routers. **Startup**: create missing tables + safe migrations, seed demo users and knowledge, WAL mode, mark crash-interrupted turns failed, load the RAG index and the embedding model. The only place that reads the real clock. `app = create_app()` is what uvicorn runs. |
| `backend/api/schemas.py` | Pydantic models for every request and response (what `/docs` shows). |
| `backend/api/dependencies.py` | `Services` (settings, RAG models, LLM provider, clock: built once). `get_conn` (one connection per request), `current_user` (JWT -> `User`), `can_view_session` (the view rule), `build_orchestrator` (same wiring as the UI), `choose_llm` (live / replay / none). |
| `backend/api/errors.py` | `ApiError` and one table mapping core exceptions to HTTP codes: `AuthError`/`InvalidToken` 401, `PermissionDenied` 403, `IllegalTransition`/`ReviewError` 409, `LLMError` 503; validation 422; anything else 500 with no details. |
| `backend/api/turns.py` | The `turns` table helpers (create with the 409 check, poll, mark interrupted) and the background runner: own connection -> `running` -> orchestrator -> `done`/`failed`. |
| `backend/api/replay.py` | `ReplayLLM`: recorded scenario answers, only when `API_LLM_MODE=replay`. |
| `backend/api/routes/*.py` | One small file per area: `health`, `auth`, `sessions` (sessions, messages, turns), `prd`, `approvals`, `tickets`, `audit`. |
| `backend/core/schema.sql` | New `turns` table + partial unique index (one active turn per session). |
| `backend/core/db.py` | `rebuild_if_outdated` (old `prd_items` CHECK) and `connect(check_same_thread=...)`. |
| `tests/api/` | TestClient + FakeLLM/replay + temporary DB tests. |

## Who may view a session

1. the **owner**;
2. **engineer, admin** (RBAC action `view_any_session`): they review PRs and read the audit log;
3. **anyone**, for feature/enhancement (PRD) sessions: those are collaborative, because a second
   stakeholder joins by posting a requirement (D-037).

Everything else is private: 403, and the refusal is audited. Posting uses the orchestrator's own rule
(`may_post`: owner, admin, or a PRD session after classification), checked before a turn is queued.

## One request, step by step: Scenario 1

1. **`POST /auth/login`** `{"username": "ops_user", "password": "ops-demo-pass"}`.
   `routes/auth.py` calls `auth.authenticate` (PBKDF2 check, `login_succeeded` audited) and
   `auth.create_access_token` with the injected clock. Response: `access_token` (JWT with `sub`, `role`, `exp`).
2. **`POST /sessions`** `{"title": "Dashboard total", "as_of": "2026-12-13"}` with
   `Authorization: Bearer <token>`. `current_user` runs `auth.verify_token` (signature with the pinned
   algorithm, then expiry against the clock) -> `User(ops_user)`. The route calls
   `orchestrator.create_session` (RBAC `create_request`, audited) and `set_session_as_of`. 201 + session.
3. **`POST /sessions/1/messages`** `{"text": "The collection dashboard shows Rs 10.65 lakh ..."}`.
   - `load_session` (404 if missing), `require_permission(post_action(state))`, `may_post` (403 if not);
   - `require_llm` (503 if no LLM configured);
   - `turns.create_turn`: 409 if a turn is queued/running, otherwise a `queued` row (`llm_mode` saved);
   - `background.add_task(run_message_turn, ...)`; the route returns **202** `{turn_id, poll, llm_mode}`
     in milliseconds. The message text goes to the task in memory, not into the `turns` table.
4. **After the response is sent**, Starlette runs `run_message_turn` in a worker thread:
   own SQLite connection -> `running` -> `build_orchestrator(...)` -> `handle_message`, which does what it
   always did: input guardrail (blocked = no LLM call) -> RBAC -> memory -> typed RAG -> clarifier ->
   classifier (`bug`) -> route -> bug agent (investigate, patch the workspace copy, run the full suite,
   PR) -> AWAITING_APPROVAL. The `TurnResult` becomes a `TurnOutcome` (with `approval_id` from the trace)
   saved as `done`. An LLM error or a paused agent -> `failed` with a reason; a crash -> `internal_error`.
5. **`GET /sessions/1/turns/1`** (polling): `visible_session`, then the turn row: `status`, `result`,
   `error`, timestamps.
6. **`POST /approvals/1/decision`** `{"decision": "approve"}` as ops_user -> `approve_pull_request` ->
   `require_permission(approve_pr)` raises `PermissionDenied` (audited) -> `errors.py` -> **403**.
7. Same as engineer -> **200**: approval saved, release ticket opened, FSM -> TICKET_OPEN. Nothing is
   deployed (RBAC `deploy_production` = nobody).

## Interview questions (short answers)

1. **Why FastAPI and not Flask?** Pydantic validation of every request and response, automatic `/docs`,
   and `Depends()` for the connection and the JWT user, with very little code. The project already uses
   Pydantic, so the API speaks the same models.
2. **Where does the role come from?** Only from the verified JWT (`current_user` -> `auth.verify_token`).
   Extra fields such as `"role": "admin"` in a body are ignored; there is a test for it.
3. **Why 202 + polling instead of waiting for the answer?** A bug turn runs pytest and several LLM calls
   (20 s+ live). A blocking request would hold the connection and hit timeouts. 202 returns at once;
   the client polls the turn. WebSockets/SSE would be more code for no benefit here.
4. **How do you stop two turns on one session?** A check that returns 409, plus a partial UNIQUE index
   `ON turns(session_id) WHERE status IN ('queued','running')`. The index makes the database refuse the
   second one even if two requests arrive at the same instant (race condition).
5. **Why a new SQLite connection per request and per turn?** sqlite3 connections must not be shared
   between threads. Requests and background turns run in different worker threads, so each opens its
   own and closes it. WAL mode lets readers continue while a turn writes.
6. **What happens if the server crashes during a turn?** The turn row stays `running`. On the next startup
   `fail_interrupted_turns` marks it `failed` ("interrupted, send again"). The session's FSM state and the
   agent's journal are in SQLite, so the next message resumes. It is not a durable queue: no automatic retry.
7. **Why not Celery?** It needs Redis and a worker process: more to run and explain than a single-user demo
   needs. The `turns` table already has status/result/timestamps, so swapping the runner later is easy.
8. **How is an LLM failure reported?** Inside a turn: saved as `failed` with `llm_unavailable` (the session
   state is kept, as before). No LLM configured at all: `POST` returns 503 before queueing. `auto` never
   falls back to replay silently; the mode is in `/health` and every turn.
9. **How do you keep secrets and stack traces out of responses?** One error shape in `errors.py`;
   unexpected exceptions are logged on the server and the client gets `internal_error`. Secrets are
   `SecretStr` and never part of a response model; a test checks `/health` does not contain them.
10. **How did you change the database without losing data?** New tables use `CREATE TABLE IF NOT EXISTS`.
    The old `prd_items` CHECK cannot be altered in SQLite, so it is rebuilt (create new, copy, drop,
    rename) in one transaction with a row-count check; it only runs when the stored definition differs,
    so running it twice is safe. Tested on a copy of the old schema and the real file, after a backup.
