# Stage 2 explained: core infrastructure

Stage 2 builds the **building blocks** the agent will use from Stage 3 on: a database, login and
permissions, a safe LLM client, guardrails, and a search engine over company knowledge. There is no
agent, API or UI yet. Each block is small and tested on its own.

---

## 1. What each module does

| File | What it does | Key idea |
|---|---|---|
| `backend/core/config.py` | Reads settings from `.env` with safe defaults | Pydantic `BaseSettings`; secrets are `SecretStr`, never printed |
| `backend/core/schema.sql` | The 15 tables | Foreign keys, CHECK constraints for enums, SQLite default timestamps |
| `backend/core/db.py` | `connect`, `init_db`, `transaction`, `insert`, `fetch_one/all` | Plain sqlite3, autocommit, no ORM |
| `backend/core/audit.py` | `log_event(...)`, the single way to write the audit trail | Never crashes the caller; falls back to the error log |
| `backend/core/auth.py` | Password hashing, demo users, login, JWT | PBKDF2 (stdlib), JWT with an injected clock |
| `backend/core/rbac.py` | One permission table + `require_permission` | Deny by default; denials audited |
| `backend/core/llm.py` | `LLMClient`, `GroqClient`, `FakeLLM` | Retry → fallback → error; cache; JSON validation + 1 repair |
| `backend/core/faults.py` | `FaultInjector`: make things fail on purpose | Armed forever or N times |
| `backend/core/resilience.py` | `call_with_db_retry`, `run_tool` | Failures are retried or turned into clear results |
| `backend/core/guardrails.py` | Input guard + output verifier | Regex rules; numbers/citations must be grounded |
| `backend/core/rag/documents.py` | Load `knowledge/*.md`, store, decide which version is effective | One document = one chunk |
| `backend/core/rag/bm25_index.py` | Keyword search | `rank_bm25` |
| `backend/core/rag/dense_index.py` | Meaning-based search | MiniLM embeddings + FAISS, saved under `runtime/` |
| `backend/core/rag/fusion.py` | Merge the two rankings | Reciprocal Rank Fusion, k=60 |
| `backend/core/rag/reranker.py` | Optional precise re-scoring | Cross-encoder, behind `RERANKER_ENABLED` |
| `backend/core/rag/retriever.py` | `HybridRetriever.search(...)`, the one entry point | Version filter + conflict flags |
| `knowledge/` | 22 seed documents | Policies, past bugs, 1 open ticket, PRDs, product docs |
| `evals/rag_eval.py` | Measures retrieval quality and latency | Recall@3/5, MRR, ms/query |
| `scripts/stage2_smoke.py` | End-to-end demo of all of the above | Real Groq call only if a key is set |

---

## 2. The permission table (RBAC)

| Action | ops_user | pm_stakeholder | engineer | admin |
|---|:-:|:-:|:-:|:-:|
| create_request | ✅ | ✅ | ✅ | ✅ |
| answer_clarification | ✅ | ✅ | ✅ | ✅ |
| approve_pr | | | ✅ | ✅ |
| approve_prd | | ✅ | | ✅ |
| resolve_prd_conflict | | ✅ | | ✅ |
| approve_config_change | | | | ✅ |
| update_ticket_status | | | ✅ | ✅ |
| view_audit | | | ✅ | ✅ |
| deploy_production | | | | |

`deploy_production` is an empty list: **nobody**, not even admin. The system never deploys.
Any action not in the table is denied. Every denial writes a `permission_denied` audit row.
To change a rule live, edit one line of `PERMISSIONS` in `rbac.py`.

**Login flow:** username + password → `authenticate` (PBKDF2 compare, constant time) → `create_access_token`
(JWT with `sub`, `role`, `exp`) → later `verify_token` checks the signature (algorithm pinned to HS256)
and then the expiry against the injected `now`.

---

## 3. How one LLM request flows

```
chat(messages, schema)
  │
  ├─ 1. add "reply with JSON matching this schema" (only if a schema is given)
  ├─ 2. cache lookup: sha256(model + messages + schema) in llm_cache
  │       hit  -> return from_cache=True, 0 tokens, 0 cost, audit "llm_call"
  │
  ├─ 3. _complete()  (GroqClient)
  │       for model in [gpt-oss-120b, gpt-oss-20b]:          <- fallback
  │           for attempt 1..3:                                <- 1 try + 2 retries
  │               POST /chat/completions
  │               timeout / 429 / 5xx -> audit "llm_retry", sleep 1s, 2s (exponential backoff)
  │               401 / 400           -> fail fast (retrying won't fix a bad key)
  │               200                 -> success (audit "llm_recovered" if anything failed before)
  │       all failed -> audit "llm_unavailable", raise LLMUnavailable
  │
  ├─ 4. if schema: validate with Pydantic
  │       invalid -> send the validation error back, ask again ONCE
  │       still invalid -> raise LLMOutputInvalid
  │
  └─ 5. store in cache; audit ONE "llm_call" row: model, tokens in/out, latency, estimated cost
```

`FakeLLM` replaces only step 3 (scripted answers), so steps 1, 2, 4 and 5 are tested with the same code
that runs in production. `GroqClient` takes a `transport` function. Tests pass a fake one, so the real
retry/fallback logic runs with **zero network calls**.

Real numbers from the smoke run: `gpt-oss-120b`, 82 tokens in, 91 out, ~1.0 s, est. **$0.00008**.
With `llm_rate_limit:3` injected, the primary failed 3 times, then `gpt-oss-20b` answered.

---

## 4. The output verifier, worked example

Evidence = real Stage 1 tool output: dashboard total `1065050`; finance by status
`SUCCESS 862950, REVERSED 118300, CANCELLED 83800, PENDING 97250`; retrieved docs `[DOC-DASHBOARD]`.

**Answer A (grounded):**
"Dashboard shows Rs 1,065,050 but finance shows Rs 862,950; the gap of Rs 202,100 is reversed plus
cancelled payments [doc:DOC-DASHBOARD]."

| Number in answer | Parsed | Why accepted |
|---|---|---|
| 1,065,050 | 1065050 | appears in evidence |
| 862,950 | 862950 | appears in evidence |
| 202,100 | 202100 | = 1065050 − 862950 (difference of two evidence numbers) |
| `[doc:DOC-DASHBOARD]` | | DOC-DASHBOARD was retrieved |

→ `passed=True`.

**Answer B (ungrounded):** "The dashboard is over by Rs 3,10,000 according to [doc:FIN-999]."
310000 is not in the evidence and is not a sum or difference of any two evidence numbers. FIN-999 was never
retrieved. → `passed=False, unsupported_numbers=['3,10,000'], bad_citations=['FIN-999']`.

How the "derivable" check stays fast: for each evidence number `a`, look up `value−a`, `a−value`
and `a+value` in a set. That is O(n) instead of trying every pair.

---

## 5. Hybrid RAG, step by step

1. **Version filter:** keep only documents effective on `as_of` (see section 6).
2. **BM25** ranks by exact word overlap. Great for codes like `DIWALI50` or "7 PM", blind to synonyms.
3. **FAISS** ranks by meaning. Each document becomes a 384-number vector (MiniLM), normalised, so
   inner product = cosine similarity. It finds "called again every couple of minutes" → *retry bug*
   even with few shared words.
4. **RRF** merges the two rankings: `score = Σ 1/(60 + rank)`. It uses ranks, not raw scores, because BM25
   scores (0–15) and cosine scores (−1..1) are not comparable. A document ranked well by both wins.
5. **Reranker (optional):** a cross-encoder reads (query, document) *together*, which is more accurate but
   slow, so it only re-scores the top 10.
6. **Conflicts:** if two effective documents contradict each other, both are returned and flagged.

### Measured (`evals/results/rag_eval.json`, 16 labelled queries)

| Configuration | Recall@3 | Recall@5 | MRR | ms/query |
|---|---|---|---|---|
| BM25 only | 1.000 | 1.000 | 0.927 | 0.4 |
| FAISS only | 1.000 | 1.000 | 0.854 | 15.6 |
| **Hybrid RRF** (default) | 1.000 | 1.000 | **0.969** | 16.5 |
| Hybrid RRF + reranker | 1.000 | 1.000 | 1.000 | 314.3 |

How to read it: every configuration finds the right documents in the top 3 (the corpus is small, so
recall saturates). The difference is **how high** the right document ranks (MRR). Hybrid beats either
retriever alone. The reranker makes it perfect but costs ~19x the latency. For 22 documents that is not
worth it, so the flag defaults to off.

---

## 6. Versioned policies

Each version is its own row: `COMP-001@v1` (from 2022-10-01, `superseded_by: COMP-001@v2`) and
`COMP-001@v2` (from 2027-01-01). Rule: **a version is effective on a date if it has started and its
successor has not started yet.**

| as_of | v1 | v2 |
|---|---|---|
| 2026-12-13 | effective | not yet |
| 2027-01-01 | superseded | effective |

So the same complaint ("calls blocked after 7 PM") retrieves v1 today and v2 next year. The agent can
ask for history with `include_superseded=True`; old versions then come back with `is_effective=False`.

**Conflicts:** two effective versions of the same `doc_key` (a data mistake), or a declared
`conflicts_with`. Example: the DIWALI50 marketing brief declares `conflicts_with: FIN-012`. A search for
"DIWALI50 promised 50% off" returns **both** documents with `conflict=True`. This is exactly the business
conflict behind Scenario 5.

---

## 7. Fault injection

`FAULTS=llm_rate_limit:3` (env var) or `FaultInjector(...).arm(...)` at runtime. `:N` means "only the next N
times", which lets a demo show the recovery.

| Fault | Where it fires | How it is handled | Audit events |
|---|---|---|---|
| `llm_timeout` | before each Groq attempt | retry with backoff → fallback model → `LLMUnavailable` | fault_injected, llm_retry, llm_fallback, llm_recovered / llm_unavailable |
| `llm_rate_limit` | same | same | same |
| `llm_invalid_json` | after a structured answer | one repair retry with the error fed back → `LLMOutputInvalid` | fault_injected, llm_output_invalid, llm_output_repaired |
| `tool_error` | in `run_tool` | returns `ToolResult(ok=False, error=...)`, no crash | tool_error |
| `db_error` | in `call_with_db_retry` | retry with backoff → `DatabaseUnavailable` | fault_detected, fault_recovered / fault_unrecovered |

---

## 8. Likely interview questions

1. **Why no ORM?** I want the SQL visible and explainable: constraints, foreign keys, transactions. It is
   15 tables and a few queries; an ORM would add a layer I would have to defend without needing it.

2. **Why PBKDF2 and not bcrypt?** Both are slow, salted password hashes. PBKDF2 is in the standard
   library (no dependency), OWASP-approved at 600k iterations, and passlib (the usual bcrypt wrapper) is
   unmaintained. I store the iteration count in the hash, so it can be raised later.

3. **What stops a user from editing their JWT to say `role: admin`?** The signature. Changing the payload
   breaks the HMAC, and `verify_token` rejects it (there is a test for exactly this). I also pin the
   algorithm, so a token claiming `alg: none` is rejected.

4. **Why check expiry yourself instead of letting pyjwt do it?** pyjwt uses the real clock. I inject `now`
   so expiry is testable deterministically, following the project's "no `datetime.now()` in logic" rule.

5. **Cross-question: what if Groq is down for 10 minutes?** Each model gets 3 attempts with 1 s, 2 s
   backoff, then the fallback model gets 3. If both fail, `LLMUnavailable` is raised and audit-logged.
   The FSM (Stage 3) will move the session to an error state instead of crashing.

6. **Why not retry on HTTP 401?** A wrong key is not temporary. Retrying wastes time and quota, and the
   fallback model uses the same key. Fail fast with a clear message.

7. **How do you test retries without the network?** `GroqClient` gets a `transport` function. Tests
   pass a fake that returns 429, raises timeouts, then returns 200. An autouse fixture also replaces
   `httpx.post` with one that fails the test, so an accidental real call is impossible.

8. **What does the cache key contain, and when is caching wrong?** sha256 of model + full messages +
   schema. It is wrong when you want fresh answers (e.g. a "regenerate" button), which is why it can be
   disabled. Entries never expire, which is a known limitation.

9. **Your injection filter is regex. Can I bypass it?** Yes: paraphrases, other languages, base64,
   instructions hidden in a log file. I say so in LIMITATIONS.md. It is one layer. Even if it is
   bypassed, RBAC still says nobody can deploy, and the FSM only allows listed actions.

10. **What does the verifier NOT catch?** A number that is correct but irrelevant, ratios or percentages
    computed from other numbers, and a real citation that doesn't support the claim. It is a cheap first
    check, not proof of truth.

11. **Why hybrid search for only 22 documents?** Because the eval shows it ranks better (MRR 0.969 vs
    0.927 BM25 and 0.854 FAISS). And the design scales when past bugs and PRDs grow into the hundreds.

12. **Why RRF and not a weighted sum of scores?** BM25 and cosine scores live on different scales, and the
    weight would need tuning. RRF uses only ranks and has one well-known constant (k=60).

13. **The reranker scored a perfect MRR. Why is it off?** It costs ~314 ms vs ~17 ms per query (about 19x)
    for +0.031 MRR, and recall is already 1.0. I measured instead of assuming, and kept it behind a flag.

14. **Cross-question: two policies both say they're effective and contradict each other. What happens?**
    Both are returned with `conflict=True`, even if one ranked below k. The agent must not pick one
    silently; it escalates. The DIWALI50 brief vs FIN-012 is a real example in the data.

15. **How do you know the FAISS index isn't stale?** A fingerprint of (model name + every document id
    and text) is saved next to it. If anything changes, the fingerprint differs and the index is rebuilt.
    There is a test for both "reused" and "rebuilt".

**Honest weak spot:** the labelled eval queries were written by me, and I also wrote the documents, so
the scores are optimistic. Real user phrasing would be harder. The plan is to add queries from real
tickets and from the Stage 6 evaluation suite.

---

## 9. Try it yourself

```powershell
# all tests (Stage 1 + 2), no network or API key needed; expect 151 passed, 1 deselected
.\.venv\Scripts\python.exe -m pytest -q

# only Stage 2
.\.venv\Scripts\python.exe -m pytest tests/stage2 -q

# the real Groq call (needs GROQ_API_KEY in .env)
.\.venv\Scripts\python.exe -m pytest -m live tests/live -q

# smoke check: login, RBAC, RAG, verifier, faults, audit log (+ real Groq if key set)
.\.venv\Scripts\python.exe scripts\stage2_smoke.py

# retrieval evaluation -> evals/results/rag_eval.json
.\.venv\Scripts\python.exe -m evals.rag_eval

# change a rule live: give ops_user approve_pr, then rerun the RBAC tests and watch them fail
#   backend/core/rbac.py -> "approve_pr": ("engineer", "admin", "ops_user")
```
