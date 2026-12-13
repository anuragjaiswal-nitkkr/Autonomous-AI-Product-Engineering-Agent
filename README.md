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
.\.venv\Scripts\streamlit.exe run ui\app.py
```

The first run downloads two small RAG models from Hugging Face (~90 MB each).

## Demo (Streamlit)

Sidebar: role, "Today (as_of)", **Offline demo mode (FakeLLM replay)** for when the Groq quota is used
up (the LLM answers are replayed; tools, git workspace, pytest runs and the DB are real), and the model.
The current mode is shown in the sidebar. Tabs: FSM & labels, Evidence, PR diff / PRD, Approvals, Audit log.

| Scenario | Button | What happens |
|---|---|---|
| 1 Dashboard total | `1 Dashboard total` | SQL breakdown (1,065,050 vs 862,950; gap = REVERSED + CANCELLED), patch `status = 'SUCCESS'` + regression test, 42 tests pass, PR. Approve as ops_user -> denied; as engineer -> TICKET_OPEN |
| 2 Vague AI ask | `2 AI productivity` | Clarifier challenges "AI" and asks which agents / which metric, then baseline / impact (use the suggested-reply buttons). new_feature -> PRD v1 with "unknown - to measure" baselines. Approve as pm_stakeholder -> 3 tickets |
| 3 Calls after 7 PM | `3 Calls after 7 PM` / `(2027)` | 2026-12-13: reclassified bug -> config_or_ops, CLOSED as intended citing COMP-001. 2027-02-01: config-change proposal, admin-only approval, never applied |
| 4 Export + conflict | `4 Report export + conflict` | PRD v1 approved by pm_stakeholder; suggested message from admin ("mask phone numbers") contradicts agreed R2 -> CONFLICT_REVIEW, R2 "disputed"; resolve (keep / take new / merge) -> PRD v2, old text kept as superseded |
| 5 DIWALI50 | `5 DIWALI50` | Two patches break `test_minimum_settlement_floor` -> ESCALATED as a business rule conflict (FIN-012 vs campaign), both diffs, safe rounding fix attached |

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

The passwords are public on purpose; never reuse them anywhere real. (The UI's role dropdown logs in
directly for the demo.)

| Username | Role | Password |
|---|---|---|
| `ops_user` | ops_user | `ops-demo-pass` |
| `pm_stakeholder` | pm_stakeholder | `pm-demo-pass` |
| `engineer` | engineer | `eng-demo-pass` |
| `admin` | admin | `admin-demo-pass` |

## Docs

- `CLAUDE.md`: project rules - `PROGRESS.md`: status - `DECISION_LOG.md`: why things are the way they are
- `LIMITATIONS.md`: what is not built, stated honestly - `docs/explainers/`: Stages 1-3 explainers
