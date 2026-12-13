# Stage 3 explained: orchestration (FSM + clarifier + classifier)

Stage 3 turns the Stage 2 building blocks into a **conversation engine**. A user writes a complaint or a
request; the engine asks only the questions that matter, classifies the request, proves its reasoning
with retrieved documents, and moves the session through a state machine to the right next owner
(bug agent in Stage 4, PM agent in Stage 5, or a linked duplicate ticket).

One sentence to remember:

> **The FSM decides what is ALLOWED. The LLM decides what to DO among the allowed options.**

---

## 1. What each module does

| File | What it does | Key idea |
|---|---|---|
| `backend/engine/fsm.py` | States, transitions, tools per state, routes | Three tables at the top; `transition()` validates, persists, audits |
| `backend/engine/memory.py` | Facts, messages, asked questions, history | `session_facts` table = structured memory; deterministic summary |
| `backend/engine/knowledge.py` | Category-aware retrieval for the engine | One search per document type; grouped prompt text with `[doc:KEY]` |
| `backend/engine/clarifier.py` | Decides which questions to ask | LLM proposes, **pure-Python guards** decide |
| `backend/engine/classifier.py` | Label + confidence + rationale + evidence | Verifier, duplicate guard, confidence penalty, history |
| `backend/engine/handlers.py` | What happens after classification | Route via FSM; Stage 4/5 stubs; duplicate linking + notification |
| `backend/engine/feedback.py` | Human label corrections | Stored in `feedback` AND indexed as a knowledge document |
| `backend/engine/orchestrator.py` | `handle_message`, `create_session`, `reclassify` | Fixed safety order; every step audited; survives LLM outages |
| `backend/engine/prompts/*.md` | Clarifier and classifier instructions | Plain Markdown, loaded with `string.Template` |
| `backend/core/rag/retriever.py` | + `retrieve_by_type()` | The Stage 2 RAG fix (section 7) |
| `evals/classification_eval.py` | Real-LLM classification eval | dev/test split, simulated user, confusion matrix |
| `scripts/stage3_smoke.py` | End-to-end demo | Real LLM if a key is set, else scripted FakeLLM (`--fake`); `--model`, `--fresh`, cache reused |

New tables: `session_facts`, `clarification_questions`; new column `sessions.clarification_rounds`
(added by a small migration in `db.py`, so an old `runtime/app.db` still works).

---

## 2. The FSM: three tables

### Table 1: transitions (`TRANSITIONS`)

| From | Allowed next states |
|---|---|
| NEW | CLARIFYING, ESCALATED, CLOSED |
| CLARIFYING | CLASSIFIED, ESCALATED, CLOSED |
| CLASSIFIED | INVESTIGATING, PM_DRAFTING, CLARIFYING, ESCALATED, CLOSED |
| INVESTIGATING | PATCH_TESTING, TICKET_OPEN, CLASSIFIED, ESCALATED, CLOSED |
| PATCH_TESTING | AWAITING_APPROVAL, INVESTIGATING, ESCALATED |
| AWAITING_APPROVAL | TICKET_OPEN, INVESTIGATING, PM_DRAFTING, ESCALATED, CLOSED |
| PM_DRAFTING | CONFLICT_REVIEW, AWAITING_APPROVAL, CLASSIFIED, ESCALATED |
| CONFLICT_REVIEW | PM_DRAFTING, ESCALATED |
| TICKET_OPEN | VALIDATING, ESCALATED |
| VALIDATING | CLOSED, REOPENED |
| REOPENED | CLARIFYING, INVESTIGATING, PM_DRAFTING, ESCALATED |
| ESCALATED | CLOSED, REOPENED |
| CLOSED | REOPENED |

`INVESTIGATING → CLASSIFIED` exists on purpose: investigation can find evidence that changes the label
(`reclassify()`), and the session then re-routes through CLASSIFIED.

### Table 2: tools per state (`STATE_TOOLS`)

| State | Tools allowed |
|---|---|
| NEW | none |
| CLARIFYING | search_knowledge, read_session_facts |
| CLASSIFIED | search_knowledge |
| INVESTIGATING | search_knowledge, read_logs, read_code, read_config, query_sandbox_db, run_sandbox_cli |
| PATCH_TESTING | copy_sandbox, read_code, apply_patch_to_copy, run_tests |
| AWAITING_APPROVAL | create_approval_request |
| PM_DRAFTING | search_knowledge, draft_prd, detect_conflicts |
| CONFLICT_REVIEW | detect_conflicts, notify_stakeholders |
| TICKET_OPEN | create_ticket, notify_stakeholders |
| VALIDATING | run_tests, run_sandbox_cli |
| REOPENED | search_knowledge, read_session_facts |
| ESCALATED | notify_stakeholders |
| CLOSED | none |

No state has a deploy tool, and no tool edits `sandbox_app/` in place (`apply_patch_to_copy` only).
`is_tool_allowed(state, tool)` is what Stage 4/5 agents must call before using a tool.

### Table 3: routes after classification (`ROUTES`)

| Label | Next state | Handler |
|---|---|---|
| bug | INVESTIGATING | bug_agent (Stage 4; stub now) |
| config_or_ops | INVESTIGATING | bug_agent (investigates, then ops ticket) |
| new_feature | PM_DRAFTING | pm_agent (Stage 5; stub now) |
| enhancement | PM_DRAFTING | pm_agent |
| duplicate | CLOSED | link_duplicate (link to open ticket, notify requester) |

### State diagram

```mermaid
stateDiagram-v2
    [*] --> NEW
    NEW --> CLARIFYING
    CLARIFYING --> CLASSIFIED
    CLASSIFIED --> CLARIFYING: low confidence
    CLASSIFIED --> INVESTIGATING: bug / config_or_ops
    CLASSIFIED --> PM_DRAFTING: new_feature / enhancement
    CLASSIFIED --> CLOSED: duplicate (linked)
    INVESTIGATING --> CLASSIFIED: reclassify
    INVESTIGATING --> PATCH_TESTING
    INVESTIGATING --> TICKET_OPEN: ops issue
    PATCH_TESTING --> AWAITING_APPROVAL
    PATCH_TESTING --> INVESTIGATING: tests fail
    PM_DRAFTING --> CONFLICT_REVIEW
    CONFLICT_REVIEW --> PM_DRAFTING
    PM_DRAFTING --> AWAITING_APPROVAL
    AWAITING_APPROVAL --> TICKET_OPEN
    TICKET_OPEN --> VALIDATING
    VALIDATING --> CLOSED
    VALIDATING --> REOPENED
    CLOSED --> REOPENED
    REOPENED --> CLARIFYING
    ESCALATED --> CLOSED
    note right of ESCALATED: reachable from almost every state
```

### `transition()` in four lines of logic

1. Read the current state from `sessions`.
2. If `to_state` is not in `TRANSITIONS[current]`: write an `fsm_illegal_transition` audit row and raise
   `IllegalTransition`. The state does not change.
3. Otherwise `UPDATE sessions SET fsm_state = ...`.
4. Write an `fsm_transition` audit row with `fsm_from`, `fsm_to` and the reason.

`fsm_path(conn, session_id)` rebuilds the path from the audit log, e.g.
`NEW → CLARIFYING → CLASSIFIED → INVESTIGATING → CLASSIFIED → INVESTIGATING` after a reclassification.

### Why "FSM decides allowed, LLM decides action"

The LLM is good at reading messy text and judging; it is bad at staying inside rules every time.
So the LLM never moves a session, never picks a tool outside the state's list, and never deploys.
It only fills in structured outputs (questions, a label) that Python code checks and then acts on.
If the LLM produces nonsense, the worst outcome is a wrong label or a question, never a forbidden action.

---

## 3. One user turn (`Orchestrator.handle_message`)

| # | Step | What happens | If it fails |
|---|---|---|---|
| 1 | input guard | regex injection / size check (Stage 2) | refusal; placeholder stored; **no LLM call** |
| 2 | RBAC | `create_request` (first message) or `answer_clarification`; owner or admin only | `PermissionDenied`, audited |
| 3 | load | state, facts, rounds; save the user message | |
| 4 | retrieve | category-aware RAG on request + latest message | |
| 5 | state handler | NEW/CLARIFYING → clarify → (classify → route); later states → stub reply | any `LLMError`: state kept, user told, `turn_failed` audited |
| 6 | verify | rationale citations/numbers checked (inside the classifier) | caveat added; confidence penalised |
| 7 | persist | assistant message saved | |

Every step writes a `turn_step` audit row with latency and tokens. All state is in SQLite, so a new
`Orchestrator` object (e.g. after a server restart) continues any session; a test proves this.

---

## 4. The clarifier: guard code path

The LLM returns:

```json
{"extracted_facts": {...}, "sufficient": false, "missing": [...],
 "questions": [{"fact_key": "date_range", "question": "..."}],
 "challenges": ["'Incorrect' compared to what?"], "can_lookup": ["dashboard_total"],
 "assumptions_if_unanswered": {"date_range": "the current month"}}
```

Then `apply_guards()` (a pure function: no LLM, no database) decides what is actually asked:

```text
for each proposed question:
    key already known (stored facts + facts extracted this turn)  -> drop "already_known"
    key asked in an earlier round (clarification_questions table) -> drop "already_asked"
    system can look it up (can_lookup)                            -> drop "system_can_look_up"
    same key or same text as a question already kept              -> drop "duplicate_question"
if sufficient                      -> ask nothing (drop "sufficient")
keep at most 2                     -> drop the rest "max_questions_per_turn"
if rounds_so_far >= 3 and questions remain:
    store assumptions as facts with source "assumption", ask nothing (drop "max_rounds_reached")
challenges are shown only if a question is asked
```

`run_clarifier()` stores the extracted facts (source `user`) and assumptions every turn, and the
orchestrator records the questions it shows in `clarification_questions`. Every dropped question and its
reason goes into the `turn_step` audit row, so "why didn't it ask X?" is answerable.

**Why guards and not just a better prompt?** The prompt already says "never ask known facts". In
testing the LLM still did (it invented synonym keys and re-asked unsettled questions). A guard makes
the rule true every time, and a unit test proves it, including when the FakeLLM is scripted to misbehave.

---

## 5. Classification, reclassification and feedback

**Inputs:** the request, known facts (with source), recent conversation, and the typed context
(POLICIES / OPEN TICKETS / PAST BUGS / PRDS / PRODUCT DOCS / FEEDBACK, each with `[doc:KEY]`, status,
effective date and conflict flags).

**Output:** `label, confidence, rationale, evidence ["doc:KEY", "fact:key"], duplicate_of,
alternative_label, separating_question`.

**Deterministic checks after the LLM answers:**

1. **Grounding.** The rationale plus every `doc:` evidence item goes through the Stage 2 verifier
   (citations must be retrieved docs; numbers must be in the evidence). Fail → one repair request that
   lists the allowed keys → still failing → flag `unverified_rationale`, confidence × 0.7, and the reply
   says part of the explanation could not be verified.
2. **Duplicate guard.** `duplicate` is accepted only if the ticket is a retrieved **open** ticket.
   `duplicate_of: BUG-0005` (a resolved bug) is rejected: the label falls back to the alternative and is
   flagged. Resolved bugs are precedents, not duplicates.
3. **Confidence.** Below 0.6 → back to CLARIFYING with the separating question ("is the dialer blocking
   calls before or after 7 PM?"). If the 3-round cap is already used → ESCALATED for a human.

**History.** Every classification appends a `classification_history` row (label, confidence, rationale,
evidence JSON with flags, previous label, reason, new evidence).

**`reclassify(session, new_evidence, actor, reason)`.** Investigation finds that the 7 PM block is
configured exactly as COMP-001 requires. Calling `reclassify()` with that snippet re-runs the classifier
with a "NEW EVIDENCE FROM INVESTIGATION" section, appends history (`bug → config_or_ops`), audits
`reclassified`, and re-routes: `INVESTIGATING → CLASSIFIED → INVESTIGATING`.

**Human feedback loop.** `record_label_correction()` (engineer / PM / admin only; ops_user is denied)
stores the correction in `feedback` and adds a knowledge document `FB-0001@v1` of type `feedback`.
The next similar request retrieves it in its FEEDBACK group, and the classifier prompt says to follow
such corrections. No retraining, fully audited, and removable (delete the document).

---

## 6. Tests (`tests/stage3/`, 58 tests, FakeLLM only, no network)

| File | What it proves |
|---|---|
| `test_fsm.py` | legal transition persisted + audited; **every** illegal pair (100+) rejected, state unchanged, each audited; tool permissions; no deploy tool; routes; path from audit |
| `test_memory_and_knowledge.py` | facts upsert + key normalisation; history window + summary; migration adds the new column; typed retrieval ranks COMP-001 v2 first after 2027-01-01 and v1 before; conflicts survive the type filter |
| `test_clarifier.py` | each guard as a pure function; vague dashboard → targeted questions + "compared to what?" challenge; answered fact **not re-asked even though the FakeLLM asks it**; unsettled question not asked twice; lookup facts not asked; round cap → assumptions; sufficient → no questions |
| `test_classifier.py` | dashboard → bug → INVESTIGATING; download reports → enhancement → PM_DRAFTING; AI productivity → new_feature after clarification; WhatsApp → duplicate of TKT-0142, closed, requester notified; resolved bug rejected as duplicate; low confidence → CLARIFYING; cap → ESCALATED; bad citation repaired / penalised; reclassify bug → config_or_ops; human correction stored, indexed, retrieved, RBAC enforced |
| `test_orchestrator.py` | conversation resumes in a **new** orchestrator; injection blocked with **zero** LLM calls; LLM outage keeps state; other users cannot post into a session; every step audited |

These tests check plumbing (guards, FSM, persistence), not LLM intelligence. Intelligence is measured
by the real-LLM eval below.

---

## 7. The RAG fix: category-aware retrieval

**Problem (from Stage 2):** for "agents cannot call customers after 7 PM" with as_of 2027-02-01, COMP-001
v2 ranked 2nd behind a dialer bug. In one flat list, documents of different kinds fight for the same slots.

**Fix:** `retrieve_by_type(query, doc_types, k)` searches only one type at a time. The engine runs it once
per group (top 2 each) and labels each group in the prompt. No score tweaks. The query is embedded
once and reused by all six searches (a one-entry memo in the retriever), so it costs ~17 ms like one search.

`python -m evals.rag_eval` now has a **hard** set: paraphrases without the documents' words, the same
question on both sides of the COMP-001 v2 date (expecting `COMP-001@v1` vs `COMP-001@v2`), and multi-document
answers.

| Set | Configuration | Recall@3 | Recall@5 | MRR | ms/query |
|---|---|---|---|---|---|
| core (16) | bm25_only | 1.000 | 1.000 | 0.927 | 0.6 |
| core (16) | faiss_only | 1.000 | 1.000 | 0.854 | 19.4 |
| core (16) | hybrid_rrf | 1.000 | 1.000 | 0.969 | 19.9 |
| core (16) | hybrid_rrf_reranker | 1.000 | 1.000 | 1.000 | 310.8 |
| hard (10) | bm25_only | 0.550 | 0.550 | 0.637 | 0.6 |
| hard (10) | faiss_only | 0.750 | 0.900 | 0.837 | 14.2 |
| hard (10) | hybrid_rrf | 0.750 | 0.900 | 0.647 | 14.6 |
| hard (10) | hybrid_rrf_reranker | 0.900 | 0.900 | 0.811 | 327.5 |

| Set | Category-aware (2 per group, ~9 docs in context) | Recall in context | Group MRR | ms/query |
|---|---|---|---|---|
| core | typed_hybrid (engine default) | 1.000 | 1.000 | 16.6 |
| core | typed_hybrid_reranker | 1.000 | 1.000 | 572.4 |
| hard | typed_hybrid (engine default) | 0.800 | 0.800 | 16.9 |
| hard | typed_hybrid_reranker | 0.900 | 0.850 | 588.2 |

7 PM complaint after 2027-01-01: COMP-001@v2 is **rank 2 flat, rank 1 in its policies group.**
Honest reading: on the hard set, BM25 collapses on paraphrases, and two paraphrases still miss their
past bug in the top 2 of that group without the reranker. The reranker helps but costs ~35x latency;
it stays behind the flag.

---

## 8. Classification eval (real LLM)

`python -m evals.classification_eval [--split dev|test|all] [--limit N]`.
31 cases in `evals/data/classification_cases.json`: bug 8, config_or_ops 6, duplicate 5, enhancement 6,
new_feature 6, including Hinglish, a "sounds like a bug but is policy" case, regressions of resolved bugs
(must NOT be duplicates), and duplicates phrased differently.

**Why dev / test:** prompts were tuned only by looking at dev failures. The test split was run once,
afterwards. Tuning on the numbers you report makes them optimistic, the same reason a face-morph
dataset is split by identity (no person in both train and test). Caveat: one author wrote both splits.

**Simulated user:** each clarifying question names a fact key; the simulated user answers from the
case's scripted answers for that key. That makes redundancy measurable: a question about a key that was
already answered (or already known) counts as redundant.

**Dev tuning (what changed and why):**

| Dev run | Accuracy | Avg clarification turns | Redundant questions |
|---|---|---|---|
| before tuning | 0.800 | 2.9 | 2 |
| after tuning | 1.000 | 1.0 | 0 |

Changes made from dev failures:
- the clarifier's only goal is enough to *route*;
- canonical fact keys;
- the "already asked" and "same text" guards;
- enhancement vs new_feature is judged by whether the *product area* exists;
- `duplicate_of` is required, with a fallback to the single cited open ticket.

**Test split (21 cases, run once, gpt-oss-120b with fallback gpt-oss-20b):**

| Metric | Value |
|---|---|
| Accuracy | **0.857** (18/21) |
| Avg clarification turns per case | 0.86 |
| Redundant questions asked | **0** |
| Repeat questions the guard removed (LLM tried, Python refused) | 4 |
| Escalated / errors | 0 / 0 |
| Avg LLM calls per case | 3.14 |
| Avg tokens per case (in / out) | 5,584 / 2,724 |
| Avg LLM time / wall time per case | 16.9 s / 24.1 s (includes rate-limit waits) |

| Label | Precision | Recall | Support |
|---|---|---|---|
| bug | 0.833 | 1.000 | 5 |
| new_feature | 0.750 | 0.750 | 4 |
| enhancement | 0.750 | 0.750 | 4 |
| config_or_ops | 1.000 | 0.750 | 4 |
| duplicate | 1.000 | 1.000 | 4 |

Confusion (rows = expected, columns = predicted):

| | bug | new_feature | enhancement | config_or_ops | duplicate |
|---|---|---|---|---|---|
| bug | 5 | 0 | 0 | 0 | 0 |
| new_feature | 1 | 3 | 0 | 0 | 0 |
| enhancement | 0 | 1 | 3 | 0 | 0 |
| config_or_ops | 0 | 0 | 1 | 3 | 0 |
| duplicate | 0 | 0 | 0 | 0 | 4 |

The three misses:
1. **T06** (Hinglish): a request for a policy exception was labelled enhancement. The label set has
   no "conflicts with policy" label; Stage 5 conflict detection should catch this.
2. **T17**: auto-dial was labelled new_feature (PRD-003 says it is proposed), although the dialer
   exists.
3. **T18**: the model **hallucinated that a customer portal exists** and said bug. The verifier checks
   citations and numbers, not claims like this.

All three are listed in LIMITATIONS.md.

---

## 9. How to change a workflow live (two worked examples)

The workflow is data (three tables) plus small handlers, so a change is a few lines plus a test.

### Example A: mandatory SECURITY_REVIEW before AWAITING_APPROVAL for bugs that touch payments

1. **Table 1 (transitions):** add the state and send patch testing through it.
   ```python
   "PATCH_TESTING":   {"SECURITY_REVIEW", "AWAITING_APPROVAL", "INVESTIGATING", "ESCALATED"},
   "SECURITY_REVIEW": {"AWAITING_APPROVAL", "INVESTIGATING", "ESCALATED"},
   ```
2. **Table 2 (tools):** `"SECURITY_REVIEW": {"read_code", "run_tests", "notify_stakeholders"}`.
3. **The "mandatory" part:** a table says what is *possible*; "payment patches must not skip review"
   is a rule about this session's data, so add one check inside `transition()`:
   ```python
   PAYMENT_PATHS = ("sandbox_app/pricing.py", "sandbox_app/finance_report.py")

   if from_state == "PATCH_TESTING" and to_state == "AWAITING_APPROVAL":
       facts = memory.get_facts(conn, session_id)
       touched = facts.get("patched_files")           # recorded by the Stage 4 patch tool
       if touched and any(path in touched.value for path in PAYMENT_PATHS):
           # audit + raise IllegalTransition, exactly like a table violation
   ```
   (If *every* patch should be reviewed, step 3 is unnecessary: just remove `AWAITING_APPROVAL` from
   `PATCH_TESTING`'s set. That is a one-word change.)
4. **RBAC:** `"approve_security_review": ("admin",)`, or a new `security` role.
5. **Tests:**
   - PATCH_TESTING → AWAITING_APPROVAL with `patched_files = "sandbox_app/pricing.py"` raises
     `IllegalTransition` and is audited;
   - via SECURITY_REVIEW it works;
   - non-payment patches still go straight through.

   `test_tables_are_consistent` makes sure the new state has a tools entry.

### Example B: duplicates need admin approval before closing

1. **Table 3 (routes):** `"duplicate": ("AWAITING_APPROVAL", "request_duplicate_approval")`.
2. **Table 1:** add `AWAITING_APPROVAL` to `CLASSIFIED`'s set (`AWAITING_APPROVAL → CLOSED` already
   exists for approval, and `→ INVESTIGATING` / `→ PM_DRAFTING` cover rejection).
3. **Handler** in `handlers.py`, about 10 lines:
   - insert an `approvals` row (`kind = 'duplicate_link'`, the ticket key in `payload_json`; also add
     `'duplicate_link'` to the table's `kind` CHECK list in `schema.sql`);
   - notify the admin role;
   - reply "This looks like TKT-0142; an admin will confirm."

   On approval, call the existing `link_duplicate()` and `transition(..., "CLOSED")`.
4. **RBAC:** `"approve_duplicate": ("admin",)`.
5. **Tests:**
   - `test_routing_per_label` changes from CLOSED to AWAITING_APPROVAL (an intended spec change, not a
     weakened test);
   - add a test that a non-admin cannot approve, and one that approval closes and notifies.

---

## 10. Likely interview questions

1. **Why not LangGraph or an agent framework?** The brief forbids it, and a 13-state FSM is three dicts
   and one function. Every transition is visible in one file and testable without an LLM.
2. **What does "the FSM decides what's allowed, the LLM decides what to do" mean in code?** The LLM only
   returns JSON (questions, label). Python validates it, then calls `transition()`, which refuses
   anything not in `TRANSITIONS`. Tools are checked with `is_tool_allowed(state, tool)`.
3. **How do you guarantee the bot never re-asks a question?** Not with the prompt alone.
   - `apply_guards()` drops any question whose key is in `session_facts` or in `clarification_questions`.
   - It is a pure function with unit tests, plus an end-to-end test where the FakeLLM deliberately
     re-asks.
   - The real eval measured 0 redundant questions on test.
4. **What if the LLM names the same fact differently each time?** Keys are normalised and the prompt
   gives canonical keys. Questions with identical text under different keys are dropped. Paraphrases
   with different keys can still slip through (listed in LIMITATIONS).
5. **How is a hallucinated citation handled?**
   - The verifier rejects `[doc:FAKE-999]` because it was not retrieved.
   - One repair request lists the allowed keys.
   - If it still fails: flag `unverified_rationale`, confidence × 0.7, and a caveat in the reply.
6. **Why multiply confidence by 0.7?** It is simple and explainable. A borderline answer (< 0.86) drops
   under the 0.6 threshold and goes back to clarification instead of being routed on shaky ground.
7. **How do you avoid false duplicates?** Duplicate is only accepted for a retrieved ticket with status
   open. A resolved past bug (BUG-0005) is a precedent. A recurrence of a fixed bug is a new bug
   (regression), and the eval has cases for this.
8. **What happens if Groq is down mid-conversation?**
   - Retry with backoff (honouring `retry-after`; if Groq says "try again in 12 minutes", i.e. a daily
     quota, switch to the fallback model immediately), then the fallback model, then `LLMUnavailable`.
   - The orchestrator catches any `LLMError`, keeps the state, saves the user's message, tells the
     user, and audits `turn_failed`.
   - The next message resumes.
9. **Why category-aware retrieval instead of boosting policies?** A boost fixes one query and breaks
   others, and needs a magic number. Separate searches per type guarantee each kind of evidence gets
   slots, and the LLM knows what each document is. Measured: COMP-001 v2 moved from rank 2 to rank 1
   in its group.
10. **How does a human correction change future behaviour without retraining?** It becomes a `feedback`
    document in the knowledge base. Similar future requests retrieve it in the FEEDBACK group, and the
    prompt says to follow it. It is auditable and removable.
11. **Why a dev/test split for 31 cases?** If you tune prompts on the cases you report, the number
    measures memorisation. I tuned only on dev failures and ran test once. Same principle as splitting
    by identity in face-morph detection.
12. **Your test accuracy is 0.857. What are the errors and what would you do?**
    - A policy-exception request was labelled enhancement (needs policy-conflict detection, Stage 5).
    - Auto-dial was called new_feature.
    - A hallucinated "existing portal" made a feature request look like a bug. The fix is a
      claim-level check: require a product-doc citation before saying "existing feature".
13. **How is a session resumed after a restart?** Everything is in SQLite: state, rounds, facts, asked
    questions, messages, history. A test creates a second orchestrator over the same DB and finishes
    the conversation.
14. **What stops a user from injecting instructions in a later turn?**
    - The input guard runs on every message before anything is stored or sent.
    - A blocked message is stored only as a placeholder, so it can never reach a later prompt through
      the history.
    - RBAC also stops another user posting into your session.
15. **How would you add a new state live?** Edit the tables, add a handler and a test (section 9). The
    consistency test fails if a state has no tools entry or a route points to an unreachable state.

---

## 11. Commands to verify

```powershell
.\.venv\Scripts\python.exe -m pytest -q                          # all stages (FakeLLM only, no network)
.\.venv\Scripts\python.exe -m pytest tests\stage3 -q             # Stage 3 only (58 tests)
.\.venv\Scripts\python.exe scripts\stage3_smoke.py --fake        # end-to-end with the scripted LLM
.\.venv\Scripts\python.exe -u scripts\stage3_smoke.py            # end-to-end with Groq (needs GROQ_API_KEY)
.\.venv\Scripts\python.exe -u scripts\stage3_smoke.py --model openai/gpt-oss-20b   # if 120b's daily quota is spent
.\.venv\Scripts\python.exe -m evals.rag_eval                     # retrieval tables above
.\.venv\Scripts\python.exe -m evals.classification_eval          # test split (cached re-runs are free)
```
