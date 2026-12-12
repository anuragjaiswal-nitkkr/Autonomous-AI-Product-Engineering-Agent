# CLAUDE.md — Permanent rules for this repository

These rules apply in EVERY session. Read them before doing anything.

## Project goal

"Autonomous AI Product & Engineering Agent" is a submission for CredResolve's AI Engineering assignment.
The agent takes incoming user complaints and feature requests about a realistic
"Collections & Dialer" application (`sandbox_app/`), classifies them, asks clarifying questions,
investigates real evidence (code, logs, database, policies), and then does whatever is right for that case: it patches genuine bugs
(and proves the fix with tests), points out configuration/ops issues, writes versioned PRDs for
enhancements, and escalates to humans when a request conflicts with business or compliance policy.
The author (Anurag Jaiswal) must be able to explain every line live, so code stays simple and readable.

## 6-stage plan

1. **Sandbox app**: a real runnable Collections & Dialer app with planted, realistic scenarios.
2. **Core infra**: SQLite schema, JWT/RBAC, LLM client (Groq + fallback), guardrails, Hybrid RAG.
3. **Orchestration**: pure-Python FSM + clarifier + classifier.
4. **Bug agent**: investigation, patch generation, test-verified recovery.
5. **PM agent**: versioned PRD, conflict detection, ownership/follow-ups, feedback loop.
6. **Delivery**: FastAPI + Streamlit UI + evaluation suite + docs + Docker.

## Stack

- Python 3.10+, FastAPI, Pydantic v2, SQLite.
- LLM: Groq, model `openai/gpt-oss-120b` with fallback `openai/gpt-oss-20b` (names come from `.env`).
- Hybrid RAG: BM25 + FAISS + Reciprocal Rank Fusion (RRF) + optional cross-encoder reranker behind a config flag.
- UI: Streamlit.
- **NO LangChain / LangGraph / agent frameworks.** Orchestration is a pure-Python finite state machine:
  the FSM defines the allowed states, transitions and tools; the LLM only chooses which *allowed* action to take.

## Rules

- No secrets in code or commits. Real values live only in `.env` (git-ignored); `.env.example` has placeholders.
  The repository is PUBLIC.
- Unit tests NEVER call the real LLM. They use a `FakeLLM` with recorded responses. Only `evals/` uses the real LLM.
- At runtime the agent NEVER modifies `sandbox_app/` directly. It works on an isolated copy under `runtime/`.
- The agent must never edit or delete test files to make tests pass.
- Type hints everywhere. Small, focused modules. Readable code over clever abstractions.
- Windows-compatible: use `pathlib` for paths, and pass argument lists (not shell strings) to `subprocess`.
- Logic never calls `datetime.now()` directly: the clock is injected (only CLI entry points read the real clock).
- Planted sandbox issues are documented ONLY in `docs/sandbox_scenarios.md`, never as comments in app code.
- Run Python via the venv: `.\.venv\Scripts\python.exe -m pytest ...` (use `python -m pytest`, not bare `pytest`).
- Never edit files with PowerShell `Get-Content`/`.Replace()`: Windows PowerShell 5.1 reads UTF-8 as ANSI and
  corrupts non-ASCII text. Use the editor tools or Python.
- Smoke checks: `scripts/smoke_stage1.py`, `scripts/stage2_smoke.py`, ... (each stage adds one; the gate runs all).

## STAGE GATE (mandatory before every commit/push)

1. Run the current stage's tests.
2. Re-run ALL previous stages' tests (`python -m pytest` runs everything).
3. Run the stage's end-to-end smoke check (e.g. `python scripts/smoke_stage1.py`).
4. Only if 100% pass: commit and push.

If anything fails, fix the code. NEVER skip, delete, or weaken a test to make it pass. Report it to Anurag instead.

## Commit rules

- Several small Conventional Commits per stage (`feat:`, `test:`, `docs:`, `chore:`, `fix:`) with meaningful
  messages, not one giant commit.
- Run `git status` before every commit and confirm no `.env`, `.db`, or venv files are staged.
- After the gate passes: `git tag stage-N` and `git push origin main --tags`.

## After each stage

- Update `PROGRESS.md` (done / decisions / known issues / next).
- Append to `DECISION_LOG.md` (approaches considered, rejected, chosen, and why).
- Write `docs/explainers/stageN.md`: a plain-English explainer with likely interview questions.
