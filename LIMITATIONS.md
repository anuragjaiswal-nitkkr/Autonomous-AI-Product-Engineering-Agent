# Limitations

What the system does NOT do well, or does only partially. Kept honest on purpose.

## Guardrails
- **Prompt-injection detection is rule-based (regex) and therefore incomplete.** It catches common
  phrasings ("ignore previous instructions", "you are now", "deploy to production", "delete the tests",
  "show me the API key") after basic normalisation (case, extra spaces, zero-width characters, Unicode
  look-alikes). It will miss paraphrases, other languages, encoded text (base64), and instructions
  hidden inside documents or logs the agent reads (indirect injection).
  It can also produce false positives (e.g. "the deploy to production yesterday broke X" is blocked).
  Mitigation: it is only one layer. RBAC (nobody can `deploy_production`), the FSM's allowed-action
  list (Stage 3), and human approval gates do not depend on the filter catching everything.
- **The number verifier is deliberately simple.** A number is accepted if it appears in the evidence
  or equals the sum/difference of two evidence numbers. It does not understand units, products,
  ratios or percentages computed from other numbers (e.g. "a 19% gap" is rejected unless 19 is in the
  evidence). The sum/difference rule can also accept a coincidental match, and it accepts 2x of any
  evidence number and 0. Dates are checked as plain numbers (the year must appear in the evidence).
- The citation check confirms a cited document was retrieved, not that it actually supports the claim.

## LLM client
- Cost figures are **estimates** from a hard-coded price table (`PRICES_PER_1M_TOKENS_USD`). We use
  Groq's free tier, so the real bill is 0; prices must be updated from the provider's pricing page.
- The cache key is an exact hash of the request. A reworded but equivalent prompt is a cache miss.
  Cache entries never expire.
- Structured output uses JSON mode plus Pydantic validation and ONE repair retry. A model that keeps
  producing invalid JSON raises `LLMOutputInvalid` instead of retrying forever.

## RAG
- The knowledge base is small (22 documents), so Recall@3 saturates at 1.0 for every configuration.
  MRR is the metric that separates them. Labelled queries were written by the author, who also wrote
  the documents, so results are optimistic compared with real user phrasing.
- One document = one chunk works because documents are short. Long documents would need chunking.
- Conflict detection is metadata-based (same `doc_key` with two effective versions, or a declared
  `conflicts_with`). It does not detect contradictions in free text that nobody declared.
- The first run needs internet access to download the embedding and reranker models.

## Auth
- Demo users have public passwords (documented in the README). JWTs cannot be revoked before expiry
  (no token blacklist). There is no rate limiting on login attempts yet.

## Data
- The sandbox stores local IST timestamps without an offset; fine for a single-timezone app, wrong for
  a multi-country product.

## Orchestration (Stage 3)
- **Unit tests check plumbing, not intelligence.** Stage 3 tests use a scripted FakeLLM: they prove the
  guards, FSM, persistence and routing work for given LLM outputs, not that the LLM produces good outputs.
  Quality is measured only by `evals/classification_eval.py` (real LLM).
- **Classification test accuracy is 0.857 (18/21)** on a small, author-written test split. The three misses:
  1. A request for an exception to the calling-hours policy (Hinglish) was labelled `enhancement`
     ("add an override to the dialer"). Our five labels have no "conflicts with policy" label; Stage 5
     conflict detection is meant to catch these.
  2. "Dialer should auto-dial the next customer" was labelled `new_feature` (PRD-003 calls it proposed),
     although the dialer exists, so it should be `enhancement`.
  3. "Borrowers should see dues and pay through a self-service portal" was labelled `bug`: the model
     **hallucinated that such a portal already exists**. The verifier checks citations and numbers, not
     free-text claims like "X is an existing feature", so this passed with confidence 0.92.
- **Fact keys are only as good as the LLM's naming.** The "already known" guard compares keys. If the LLM
  extracts `report_format` but later asks for `file_format`, it is not caught as known. The "already asked"
  and "same question text" guards reduce this but cannot catch every paraphrase.
- **No relevance threshold inside typed groups.** Each group returns its top 2 even if they are weak matches
  (the prompt warns the LLM). Two hard paraphrases still miss their past bug in the top 2 without the reranker.
- **A human label correction does not re-route the corrected session.** It is stored and becomes a
  precedent for future requests; moving the current session is a separate, explicit `reclassify()`.
- **Confidence is the LLM's self-reported number** (times 0.7 when a check fails). It is not calibrated.
- **Daily quota:** Groq's free tier allows 200,000 tokens per day per model. The 31-case eval (run three
  times while tuning) used almost all of it for gpt-oss-120b; the Stage 3 smoke was then run with
  `--model openai/gpt-oss-20b`. Re-runs are free thanks to the LLM cache, but changed prompts are cache misses.
- **Rate limits:** on Groq's free tier the primary model hits its token-per-minute limit during the eval;
  calls fall back to `gpt-oss-20b`, whose clarifying questions are noticeably weaker. A turn that fails on
  both models is resent by the eval/smoke after a wait (that message then appears twice in the transcript).
- Policy dates use an injected "today" (2026-12-13 in eval and smoke). Behaviour after 2027-01-01
  (COMP-001 v2) is covered by retrieval tests, not by the classification eval.

## Bug agent (Stage 4)
- **Fake tests prove the plumbing and the safety rules, not the model's judgement.** Tools, workspaces and
  pytest runs are real; the LLM's choices are scripted. Live quality is checked one scenario at a time.
- **Policy-vs-bug judgement is the LLM's.** Code enforces the hard rules (no patch for a stated policy, no
  calling-window change, admin approval), but whether COMP-001 v2 applies is read from retrieved policy text.
- **Search/replace patches only edit existing text or add new test files**; no renames or deletions.
- **No real PR by default**; the PR is an approvals row with the diff. `github_pr_enabled` is off.
- **Workspaces are not cleaned up automatically** (kept for resume and review) under `runtime/workspaces/`.
  Only the public demo cleans up (see "Docker and public demo").
- **Only one complete live-model run exists: Scenario 1, 2026-12-29, gpt-oss-120b.** It passed, but one run says
  nothing about how often the agent succeeds. Scenarios 2-5 have no complete live run, and the public demo uses
  recorded answers.
- **That run did not cover clarification or classification.** For the bug scenarios, `evals/run_scenarios.py` creates
  the session at INVESTIGATING with a preset label (`bug`, 0.9) to save quota. A live run from the first message
  to the fix has not been done.
- **The report verifier is too strict about sums.** It accepts a number that is in a tool output, or is the sum or
  difference of two such numbers. The live report gave the dashboard total as 1,065,050, which is the sum of three
  (862,950 SUCCESS + 118,300 REVERSED + 83,800 CANCELLED). The number is correct, but the report was flagged
  `unverified_report` and its confidence cut from 0.94 to 0.658, close to the 0.6 limit below which the agent
  escalates instead of patching. The flag was still accurate in one way: the agent worked the total out and never
  ran a query that returned it. Not fixed yet.
- **The live run's own regression test is narrow:** it checks that REVERSED payments are excluded, but not CANCELLED
  ones. The fix itself (`status = 'SUCCESS'`) excludes both.
- Token limit counts the audit's LLM tokens per session; cached answers count as 0.

## PM agent and demo (v1-demo)
- **Not built (time):**
  the full evaluation suite for all agents (only `evals/run_scenarios.py`, the RAG eval and the
  classification eval exist), a follow-up scheduler for open questions/owners, and delivery validation
  (the VALIDATING state after a release is never entered). These were cut to make all 5 scenarios
  demoable by the deadline.
- **Minimal PM agent:** PRD rejection is not implemented (approve only; the API answers
  `501 Not Implemented`); conflict detection is one LLM
  call over the current items (the code only accepts the key of an existing proposed or agreed item); tickets are the
  first 3 requirements.
- **PRD sessions are collaborative:** after classification any role may post a requirement to a
  feature/enhancement session (that is how a second stakeholder joins); approvals stay RBAC-protected.
- **UI login:** see "Streamlit UI (v2 Stage 2)" below (direct mode: a dropdown without a password;
  api mode: JWT login).
- **Offline demo mode replays recorded LLM answers** for the scenario buttons; typing a different message
  has no recorded answer, and the UI explains that replay supports only the listed scenarios.
- **Free-tier rate limits:** Groq allows ~8,000 tokens/minute and 200,000 tokens/day per model; one
  scenario uses 5-40k tokens. Live runs wait on retry-after and fall back to gpt-oss-20b; when both
  daily quotas are spent the agent pauses (state kept) and the demo uses offline mode.
- A database created before v1-demo has the old `prd_items` status check (no 'disputed'). Since v2,
  `init_db` rebuilds that table automatically and keeps every row (DECISION_LOG D-042); no need to delete it.


## HTTP API (v2 Stage 1)
- **Background turns are NOT a durable job queue.** They are FastAPI `BackgroundTasks` inside the API
  process. If the process stops, a running turn is lost; on the next start it is marked `failed`
  ("interrupted, send again"). Nothing is retried automatically. A user message may already have been
  saved when the crash happened, so resending can show it twice in the history.
- **Single process only.** Startup marks EVERY queued/running turn as failed, which would be wrong if
  several uvicorn workers shared one database (one worker would fail another's live turns). Run one worker.
  The one-active-turn-per-session rule itself is enforced by the database and holds across processes.
- **Polling only:** no push (WebSocket/SSE). Clients poll `GET /sessions/{id}/turns/{turn_id}`.
- **Replay mode** knows only the exact first messages of the demo scenarios; any other message fails with
  `llm_unavailable`. Its scripts are held in memory, so a half-finished replay session cannot continue
  after a restart. After a rejected PR, replay has no recorded second investigation: the follow-up turn
  fails as `agent_paused` (state kept, as with a real LLM outage). Replay imports the test scripts from
  `tests/` (as the Streamlit offline mode does).
- **Tests do not prove real concurrency.** FastAPI's TestClient runs background tasks before it returns,
  so "turn in progress" is simulated by inserting a turn row; the uvicorn check ran one real turn while
  other requests were served.
- **Auth:** no rate limiting on `/auth/login`; tokens cannot be revoked before they expire; a token stays
  valid if its user is deleted (users are never deleted in this app). No CORS settings (the Streamlit UI
  calls the API from its server process, not from the browser, so it needs none).
- **Visibility filters run in Python** over all sessions/approvals/tickets: fine for a demo database,
  would need SQL filtering and pagination at scale. `GET /audit` has a limit (max 500) but no paging cursor.
- After a PR rejection only the bug agent's follow-up runs in the background; a rejected **config change**
  escalates immediately (no LLM), and PRD rejection is not built (501).
- **Ticket status has no lifecycle yet.** Tickets are only ever created as `open`; there is an RBAC action
  `update_ticket_status` but no code or endpoint that changes a status. So `GET /tickets?status=` accepts
  only `open` (anything else is 422). When a status change is built, add its values to `TicketStatus` in
  `backend/api/schemas.py` (and ideally a CHECK rule on `tickets.status`).
- The turn result's `evidence` field holds only the documents the **classifier** cited (often empty, e.g.
  in the replay recordings). The bug agent's tool calls and verified evidence are a separate endpoint,
  `GET /sessions/{id}/evidence`, not part of the turn result.


## Streamlit UI (v2 Stage 2)
- **Direct mode has no real login: the sidebar dropdown lets anyone act as any demo user, including
  admin.** The view rules and RBAC are enforced for the CHOSEN user (the same code as the API), but who
  you are is not checked. The public demo (`PUBLIC_DEMO=true`) keeps the dropdown on purpose, but every visitor
  acts only inside their own separate data. For a real company, add a password step (for example
  `auth.authenticate` before a user is accepted) or use api mode. The demo passwords themselves are public
  (README), so neither mode is private for a real company.
- **The page waits while a turn runs.** Direct mode runs the turn inside the Streamlit script (one
  progress line, no live steps). Api mode polls every second until done/failed or the time limit
  (`UI_TURN_TIMEOUT_SECONDS`, default 300 s); then it shows "still running" and a **Check again** button
  (one GET). It never resends the message.
- **The JWT lives in Streamlit's session state** (server memory, per browser tab). Reloading the page
  loses it (log in again). There is no refresh token: after `JWT_EXPIRY_MINUTES` the next action says
  "login expired" and drops the token. Tokens cannot be revoked (see "Auth").
- **The two modes use different databases** (direct: `runtime/demo/demo.db`; api: the server's
  `runtime/app.db`), so a session made in one mode does not appear in the other.
- **Replay scripts are in memory** in both modes: after a restart a half-finished replay session cannot
  continue (start a new one from a scenario button).
- In api mode the UI still imports the demo scenario texts from `tests/stage4|5/fakes.py` (which loads
  `backend.core.llm`, `audit`, `config`), but no orchestrator, agent, API route, database or RAG code
  (tested in `tests/ui/test_app_starts.py`).
- The Audit log tab shows the latest 500 events of a session (the API's maximum page).
- UI tests drive the clients (`AgentClient`) and start `app.py` with Streamlit's AppTest only in api mode
  with the API down. Clicking through the screens with a logged-in user was checked by hand (AppTest
  scripts against a real uvicorn), not by an automated test.


## Docker and public demo (v2 Stage 3)
- **Patch tests are not isolated in their own container.** They run as a child process inside the API (or
  Streamlit) container, as the same non-root user. They get only a small allowlist of environment variables, but
  hostile code could still try to read the parent process's environment (`/proc/<pid>/environ`), use the network,
  or write to `runtime/`. In replay mode the patches are fixed recordings; the risk is real only in live mode.
  Starting a container per test would need the Docker socket, which would give the app root-like control of the
  host, so it is not mounted. A proper fix is a separate runner service without secrets or network.
- **The containers are for local use:** plain HTTP, published on 127.0.0.1 only, one API process, public demo
  passwords. Putting them on the internet needs HTTPS, real users and login rate limits.
- **All users of the Docker setup share one database** (like a team would). Only `PUBLIC_DEMO` separates visitors.
- **The public demo is replay only** and forgets everything on a page reload: the visitor's data is tied to the
  browser session. Data is separated between visitors, not hidden from whoever runs the server.
- **One heavy run at a time in the public demo.** Others wait in no particular order (a lock, not a queue), and
  after 10 minutes they are asked to try again.
- **Cleanup runs only when a new visitor arrives.** With no new visitors, idle data stays until the server is
  restarted or its storage is reset. Folders left by an earlier server are deleted by the same 2-hour rule.
- **If `PUBLIC_DEMO` is not set on a public server, visitors share one database.** The deploy steps therefore
  include checking the banner.
- **The hosted demo was tested by hand in all scenarios** (version `v2-stage-3`, https://mercy-ai-engineering-agent.streamlit.app),
  always with recorded AI answers. There are no automated tests against the hosted site, and its memory use was
  measured only on a local copy of the setup, with two visitors and 2 CPU cores.
- **`packages.txt` depends on Streamlit's servers.** In September 2026 a problem in their Debian sources stopped
  every app with a `packages.txt` from deploying until they fixed it. Without git the bug agent cannot run.


## PRD conflicts and approvals
- **Finding a contradiction still depends on the AI.** The code makes sure a reported contradiction is never dropped
  or overwritten, but in live mode the model may miss one. Contradictions between two items of the first draft, or
  with a company policy, are not checked.
- One new message can open a conflict with one existing item only, even if it contradicts several.
- Approvals are saved completely or not at all. **Rejections of a PR or config change are not one transaction yet:**
  they also update the search index, which is outside the database. Their checks all run before the first write.
