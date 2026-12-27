# Autonomous AI Product & Engineering Agent

An AI agent for a "Collections & Dialer" product team. It takes user complaints and feature requests,
asks clarifying questions, classifies them, and then does what the case needs:

- **bug** -> investigates real evidence (logs, read-only DB, code, config, policies), patches an isolated
  copy of the app, adds a regression test, runs the full test suite, and opens a PR for engineer review;
- **config/ops or intended policy** -> explains it with a policy citation, or proposes a config change
  that only an admin can approve (never applied automatically);
- **feature / enhancement** -> writes a versioned PRD for pm_stakeholder approval, and detects when a new
  stakeholder requirement contradicts an agreed one (conflict review instead of overwriting);
- **business conflict or unknown cause** -> escalates to humans with a full report.

No agent frameworks: a pure-Python finite state machine decides what is allowed; the LLM decides what
to do among the allowed options. The app under test is `sandbox_app/` (a small, runnable Collections &
Dialer app with planted, realistic issues, documented in `docs/sandbox_scenarios.md`).

## Pipeline (every user turn)

```
input guardrail -> RBAC -> memory (facts, history) -> typed RAG (policies, tickets, past bugs, PRDs, docs,
feedback; versioned by date) -> FSM + LLM (clarifier, classifier, bug agent / PM agent) -> verifier
(numbers + citations must come from evidence) -> audit log (tokens, latency, cost per step)
```

- **FSM** (`backend/engine/fsm.py`): states, allowed transitions, and which tools exist in each state.
- **Bug agent** (`backend/agents/bug_agent.py`): bounded ReAct loop (max 12 tool calls, token cap), a
  verified report, search/replace patches in `runtime/workspaces/<session>/` (git branch `fix/<id>`),
  existing tests protected by hashes in code, max 2 patch attempts, then escalation.
- **PM agent** (`backend/agents/pm_agent.py`): Pydantic PRD (problem, users, goals, KPIs with
  baseline/target, solution + alternatives, edge cases, open questions, acceptance criteria), versions,
  approval -> tickets, conflict review.
- **LLM**: Groq `openai/gpt-oss-120b` with fallback `openai/gpt-oss-20b`, retry-after aware, cached.

## Setup (Windows, PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env          # put your Groq key in .env (optional: offline mode and tests need none)
.\.venv\Scripts\streamlit.exe run ui\app.py   # direct mode; api mode: see "Demo (Streamlit)"
```

The first run downloads two small RAG models from Hugging Face (~90 MB each).

## Demo (Streamlit)

The UI has two modes, set with `UI_MODE` in `.env` (or the environment). The screens are the same in both.

| `UI_MODE` | How it works | Login | Live / replay |
|---|---|---|---|
| `direct` (default) | the agent runs inside the Streamlit process; no API needed; database `runtime/demo/demo.db` | demo-user dropdown | the sidebar switch **Offline demo mode (FakeLLM replay)** |
| `api` | every action goes through the FastAPI server at `API_BASE_URL` (default `http://127.0.0.1:8000`); turns are polled until done (limit `UI_TURN_TIMEOUT_SECONDS`, default 300) | username + password form (the demo users below); the JWT stays in Streamlit's session state only | chosen by the API server (`API_LLM_MODE`); shown in the sidebar, the switch is disabled |

```powershell
# direct mode (default)
.\.venv\Scripts\streamlit.exe run ui\app.py
# api mode: terminal 1 = the API (replay: no Groq key needed), terminal 2 = the UI
$env:API_LLM_MODE = "replay"; .\.venv\Scripts\python.exe -m uvicorn backend.api.main:app --port 8000
$env:UI_MODE = "api"; .\.venv\Scripts\streamlit.exe run ui\app.py
```

Both modes apply the **same view rules and RBAC** (direct mode calls the API's own route functions
in-process): you see your own sessions, engineers/admins see all, PRD sessions are visible to everyone;
the audit log is for engineer/admin only. Sidebar: who you are, "Today (as_of)" for new sessions, the LLM
mode, scenario buttons (each starts a NEW session as ops_user), and the session list. **New session**
(top right) clears the current session: your next message starts a fresh one, so a new problem is never
added to an old session. Tabs: FSM & labels, Evidence, PR diff / PRD, Approvals, Audit log.
Replay mode answers only the scenario messages; anything else is explained as "replay supports only the
listed scenarios". In api mode, a turn still running after the time limit is never resent: click
**Check again**. PRD Reject is shown disabled ("PRD rejection is not built yet").

| Scenario | Button | What happens |
|---|---|---|
| 1 Dashboard total | `1 Dashboard total` | SQL breakdown (1,065,050 vs 862,950; gap = REVERSED + CANCELLED), patch `status = 'SUCCESS'` + regression test, 42 tests pass, PR. Approve as ops_user -> denied; as engineer -> TICKET_OPEN |
| 2 Vague AI ask | `2 AI productivity` | Clarifier challenges "AI" and asks which agents / which metric, then baseline / impact (use the suggested-reply buttons). new_feature -> PRD v1 with "unknown - to measure" baselines. Approve as pm_stakeholder -> 3 tickets |
| 3 Calls after 7 PM | `3 Calls after 7 PM` / `(2027)` | 2026-12-13: reclassified bug -> config_or_ops, CLOSED as intended citing COMP-001. 2027-02-01: config-change proposal, admin-only approval, never applied |
| 4 Export + conflict | `4 Report export + conflict` | PRD v1 approved by pm_stakeholder; suggested message from admin ("mask phone numbers") contradicts agreed R2 -> CONFLICT_REVIEW, R2 "disputed"; resolve (keep / take new / merge) -> PRD v2, old text kept as superseded |
| 5 DIWALI50 | `5 DIWALI50` | Two patches break `test_minimum_settlement_floor` -> ESCALATED as a business rule conflict (FIN-012 vs campaign), both diffs, safe rounding fix attached |

## HTTP API (FastAPI, v2)

A thin layer over the same orchestrator, agents, RBAC and audit log (`backend/api/`). It uses
`runtime/app.db`; on startup it creates missing tables and runs safe migrations, keeping existing data.

```powershell
# live Groq (needs GROQ_API_KEY in .env):
.\.venv\Scripts\python.exe -m uvicorn backend.api.main:app --port 8000
# or the recorded demo answers, no key and no quota (shown as llm_mode "replay" everywhere):
$env:API_LLM_MODE = "replay"; .\.venv\Scripts\python.exe -m uvicorn backend.api.main:app --port 8000
```

Open **http://127.0.0.1:8000/docs** (Swagger UI). `GET /health` shows the database status and the LLM mode.
`API_LLM_MODE`: `auto` (default) = live if a Groq key is set, otherwise LLM turns get **503** (never a
silent replay); `live`; `replay`.

| Endpoint | Who |
|---|---|
| `GET /health`, `POST /auth/login` | anyone (no token) |
| `POST /sessions`, `GET /sessions`, `GET /sessions/{id}` (with messages, FSM path, label history) | any role; you see your own sessions, engineers/admins see all, PRD sessions are visible to everyone |
| `POST /sessions/{id}/messages` -> **202** + `turn_id`; `GET /sessions/{id}/turns/{turn_id}` (poll) | session owner or admin (PRD sessions: any role) |
| `GET /sessions/{id}/prd`, `POST /prd-conflicts/{id}/resolve` | view rule above; resolve: pm_stakeholder, admin |
| `GET /approvals`, `POST /approvals/{id}/decision` | PR: engineer/admin (reject -> 202 background re-investigation); config change: admin; PRD: pm_stakeholder/admin |
| `GET /sessions/{id}/evidence` | view rule above: the bug agent's tool calls, outputs, verified report and RAG docs (the same data as the Streamlit Evidence tab) |
| `GET /sessions/{id}/patches` | view rule above: every patch attempt (hypothesis, diff, test result) and the escalation report (the PR diff tab) |
| `GET /tickets?status=&session_id=` | view rule above; `status` must be `open` (the only ticket status that exists yet) |
| `GET /audit?session_id=&limit=` | engineer, admin |

Errors are always `{"error": {"code", "message"}}`: 401 login/token, 403 permission, 404 not found,
409 illegal transition / already decided / session busy, 422 invalid request, 501 PRD rejection (not
built), 503 no LLM.

**Scenario 1 from /docs** (start the API in replay mode as above):
1. `POST /auth/login` with `{"username": "ops_user", "password": "ops-demo-pass"}` -> copy `access_token`,
   click **Authorize**, paste it.
2. `POST /sessions` with `{"title": "Dashboard total", "as_of": "2026-12-13"}` -> note `id`.
3. `POST /sessions/{id}/messages` with exactly this text (replay knows only the scenario messages):
   `{"text": "The collection dashboard shows Rs 10.65 lakh collected for November 2026, but finance says Rs 8.63 lakh. The dashboard should match finance's net collected amount."}`
   -> **202** with `turn_id`.
4. `GET /sessions/{id}/turns/{turn_id}` until `status` is `done` (~5-20 s): `fsm_state` AWAITING_APPROVAL,
   `approval_id`, `llm_mode` replay.
5. `POST /approvals/{approval_id}/decision` with `{"decision": "approve"}` as ops_user -> **403**.
6. Log in as `engineer` / `eng-demo-pass`, Authorize with the new token, repeat step 5 -> **200**,
   `TICKET_OPEN`. `GET /tickets` shows the release ticket.
7. `GET /sessions/{id}/evidence`: the 4 investigation steps (SQL breakdown, code search, code read) and the
   verified report. (The turn result's `evidence` field lists only documents the classifier cited.)

Turns run as FastAPI background tasks: this is **not a durable job queue** (see LIMITATIONS.md).

## Tests and checks

```powershell
.\.venv\Scripts\python.exe -m pytest -q                          # all tests (FakeLLM, no network)
.\.venv\Scripts\python.exe -u evals\run_scenarios.py --fake      # all 5 scenarios end to end (gate)
.\.venv\Scripts\python.exe -u evals\run_scenarios.py --live --scenario 1 --model openai/gpt-oss-20b
.\.venv\Scripts\python.exe -m evals.rag_eval                     # retrieval evaluation
.\.venv\Scripts\python.exe -m evals.classification_eval          # classification eval (real LLM)
```

Earlier stage smoke checks: `scripts/smoke_stage1.py`, `scripts/stage2_smoke.py`, `scripts/stage3_smoke.py`.

## Demo users (DEMO ONLY)

The passwords are public on purpose; never reuse them anywhere real. (In direct mode the UI's user
dropdown logs in directly; in api mode the UI and the HTTP API use these passwords with `POST /auth/login`.)

| Username | Role | Password |
|---|---|---|
| `ops_user` | ops_user | `ops-demo-pass` |
| `pm_stakeholder` | pm_stakeholder | `pm-demo-pass` |
| `engineer` | engineer | `eng-demo-pass` |
| `admin` | admin | `admin-demo-pass` |

## Docs

- `CLAUDE.md`: project rules - `PROGRESS.md`: status - `DECISION_LOG.md`: why things are the way they are
- `LIMITATIONS.md`: what is not built, stated honestly - `docs/explainers/`: Stages 1-3 explainers and
  `fastapi.md` (the API layer, one request step by step, interview questions) and `ui_api.md` (the two UI
  modes, one button click to the final answer, interview questions)
