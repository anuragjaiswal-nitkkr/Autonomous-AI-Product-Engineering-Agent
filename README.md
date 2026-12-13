# Autonomous AI Product & Engineering Agent

An AI agent that triages user complaints and feature requests, investigates a real sandbox codebase, proposes patches or PRDs, and escalates when business policy conflicts.

**Status:** Work in progress (Stage 4 of 6 done: sandbox app, core infrastructure,
orchestration (FSM + clarifier + classifier), bug agent (investigate, patch, test, escalate)).

## Quick start (Windows, PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env          # then put your Groq key in .env (optional; tests don't need it)
.\.venv\Scripts\python.exe -m pytest -q              # all tests, no network/LLM needed
.\.venv\Scripts\python.exe scripts\smoke_stage1.py   # sandbox app smoke check
.\.venv\Scripts\python.exe scripts\stage2_smoke.py   # core infra smoke check
.\.venv\Scripts\python.exe scripts\stage3_smoke.py   # conversations end to end (add --fake for no LLM)
.\.venv\Scripts\python.exe -u evals\run_scenarios.py --fake   # bug agent: scenarios 1, 3 (2 dates), 5
.\.venv\Scripts\python.exe -u evals\run_scenarios.py --live --scenario 1 --model openai/gpt-oss-20b
.\.venv\Scripts\python.exe -m evals.rag_eval         # retrieval evaluation
.\.venv\Scripts\python.exe -m evals.classification_eval   # classification eval (real LLM, test split)
```

The first RAG run downloads two small models from Hugging Face (~90 MB each).

## Demo users (DEMO ONLY)

These accounts are created by the seed for demonstration. The passwords are public on purpose;
never reuse them anywhere real.

| Username | Role | Password |
|---|---|---|
| `ops_user` | ops_user | `ops-demo-pass` |
| `pm_stakeholder` | pm_stakeholder | `pm-demo-pass` |
| `engineer` | engineer | `eng-demo-pass` |
| `admin` | admin | `admin-demo-pass` |

## Docs

- `CLAUDE.md`: project rules
- `PROGRESS.md`: status
- `DECISION_LOG.md`: why things are the way they are
- `LIMITATIONS.md`: known limitations, stated honestly
- `docs/explainers/`: plain-English explainer per stage
