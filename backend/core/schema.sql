-- Schema for the agent's own database (runtime/app.db).
-- Timestamps are UTC ISO-8601 text, filled in by SQLite itself.
-- Every statement is idempotent (IF NOT EXISTS), so init_db() can run on every start.

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    role          TEXT NOT NULL CHECK (role IN ('ops_user', 'pm_stakeholder', 'engineer', 'admin')),
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id             INTEGER PRIMARY KEY,
    user_id        INTEGER NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL,
    fsm_state      TEXT NOT NULL DEFAULT 'NEW',
    classification TEXT,
    confidence     REAL,
    clarification_rounds INTEGER NOT NULL DEFAULT 0,   -- added in Stage 3 (see db.MIGRATIONS)
    as_of          TEXT,       -- Stage 4: the "today" this session is judged on (NULL = the real today)
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    role       TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Structured memory: what is already known about a request (Stage 3).
-- One row per (session, key); a new value for the same key replaces the old one.
CREATE TABLE IF NOT EXISTS session_facts (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    source     TEXT NOT NULL CHECK (source IN ('user', 'tool', 'rag', 'assumption', 'human')),
    turn       INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (session_id, key)
);

-- Every clarifying question actually shown to the user (Stage 3). The clarifier guard reads it so the
-- same fact key is never asked twice, even when the user's answer did not settle it.
CREATE TABLE IF NOT EXISTS clarification_questions (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    round      INTEGER NOT NULL,
    fact_key   TEXT NOT NULL,
    question   TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Stage 4: the bug agent's isolated copy of sandbox_app/ for one session.
-- protected_json = sha256 of every test file that existed at creation. It is stored HERE, outside the
-- workspace, so nothing the agent edits inside the workspace can change the list.
CREATE TABLE IF NOT EXISTS workspaces (
    session_id      INTEGER PRIMARY KEY REFERENCES sessions(id),
    path            TEXT NOT NULL,
    branch          TEXT NOT NULL,
    baseline_commit TEXT NOT NULL,
    protected_json  TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Stage 4: every investigation step (one tool call chosen by the LLM). Persisted so a paused
-- investigation resumes exactly where it stopped. round = 0 first time, 1 after a rejected PR.
CREATE TABLE IF NOT EXISTS agent_steps (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    round      INTEGER NOT NULL,
    step       INTEGER NOT NULL,
    thought    TEXT NOT NULL,
    tool       TEXT NOT NULL,
    args_json  TEXT NOT NULL,
    ok         INTEGER NOT NULL CHECK (ok IN (0, 1)),
    output     TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (session_id, round, step)
);

-- Stage 4: every patch attempt with its diff and test result.
CREATE TABLE IF NOT EXISTS patch_attempts (
    id               INTEGER PRIMARY KEY,
    session_id       INTEGER NOT NULL REFERENCES sessions(id),
    round            INTEGER NOT NULL,
    attempt          INTEGER NOT NULL,
    hypothesis       TEXT NOT NULL,
    wrong_assumption TEXT,
    diff             TEXT NOT NULL,
    tests_passed     INTEGER NOT NULL CHECK (tests_passed IN (0, 1)),
    test_summary     TEXT NOT NULL,
    test_output      TEXT NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Stage 4: investigation and escalation reports (JSON), newest last.
CREATE TABLE IF NOT EXISTS agent_reports (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id),
    kind        TEXT NOT NULL CHECK (kind IN ('investigation', 'escalation')),
    report_json TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS classification_history (
    id            INTEGER PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    label         TEXT NOT NULL,
    confidence    REAL NOT NULL,
    rationale     TEXT,
    evidence_json TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS tickets (
    id            INTEGER PRIMARY KEY,
    session_id    INTEGER REFERENCES sessions(id),
    type          TEXT NOT NULL CHECK (type IN ('bug', 'feature', 'config_or_ops')),
    title         TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',
    assignee_role TEXT,
    blocker       TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS ticket_events (
    id          INTEGER PRIMARY KEY,
    ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
    from_status TEXT,
    to_status   TEXT NOT NULL,
    actor       TEXT NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS prd_versions (
    id           INTEGER PRIMARY KEY,
    session_id   INTEGER NOT NULL REFERENCES sessions(id),
    version      INTEGER NOT NULL,
    content_json TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (session_id, version)
);

CREATE TABLE IF NOT EXISTS prd_items (
    id            INTEGER PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    item_key      TEXT NOT NULL,
    text          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'agreed', 'disputed', 'superseded')),
    source_user   TEXT NOT NULL,
    version_added INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS prd_conflicts (
    id              INTEGER PRIMARY KEY,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    item_key        TEXT NOT NULL,
    existing_text   TEXT NOT NULL,
    existing_source TEXT NOT NULL,
    new_text        TEXT NOT NULL,
    new_source      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    resolution      TEXT,
    resolved_by     TEXT,
    existing_status TEXT NOT NULL DEFAULT 'agreed'   -- the item's status before the dispute (proposed or agreed)
);

CREATE TABLE IF NOT EXISTS approvals (
    id           INTEGER PRIMARY KEY,
    session_id   INTEGER NOT NULL REFERENCES sessions(id),
    kind         TEXT NOT NULL CHECK (kind IN ('pr', 'prd', 'config_change')),
    payload_json TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'superseded')),
    decided_by   TEXT,
    decided_at   TEXT,
    comment      TEXT
);

CREATE TABLE IF NOT EXISTS feedback (
    id               INTEGER PRIMARY KEY,
    session_id       INTEGER REFERENCES sessions(id),
    kind             TEXT NOT NULL,   -- e.g. wrong_classification, rejected_pr
    ai_output        TEXT,
    human_correction TEXT,
    created_by       TEXT NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY,
    user_role  TEXT NOT NULL,
    session_id INTEGER REFERENCES sessions(id),
    message    TEXT NOT NULL,
    read       INTEGER NOT NULL DEFAULT 0 CHECK (read IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- One row = one version of one knowledge document = one RAG chunk.
-- id is unique per version (e.g. 'COMP-001@v2'); doc_key is the stable name ('COMP-001').
CREATE TABLE IF NOT EXISTS knowledge_docs (
    id             TEXT PRIMARY KEY,
    doc_key        TEXT NOT NULL,
    doc_type       TEXT NOT NULL CHECK (doc_type IN ('policy', 'past_bug', 'ticket', 'prd', 'product_doc', 'feedback')),
    title          TEXT NOT NULL,
    body           TEXT NOT NULL,
    version        INTEGER NOT NULL DEFAULT 1,
    effective_date TEXT,          -- 'YYYY-MM-DD'; NULL = effective since always
    superseded_by  TEXT,          -- id of the next version, if any
    conflicts_with TEXT,          -- doc_key this document is known to contradict
    status         TEXT,          -- e.g. active / open / resolved / shipped / proposed
    source         TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id           INTEGER PRIMARY KEY,
    session_id   INTEGER,
    actor        TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    fsm_from     TEXT,
    fsm_to       TEXT,
    tool_name    TEXT,
    model        TEXT,
    tokens_in    INTEGER,
    tokens_out   INTEGER,
    latency_ms   REAL,
    est_cost_usd REAL,
    payload_json TEXT,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS llm_cache (
    key           TEXT PRIMARY KEY,   -- sha256 of (model, messages, schema)
    model         TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- v2: one agent turn started through the HTTP API and run as a FastAPI background task.
-- kind: 'message' = a user message; 'review_followup' = the re-investigation after a rejected PR.
-- The message text is NOT stored here (the orchestrator stores it, or a placeholder if it was blocked).
-- llm_mode records which LLM ran the turn ('live' Groq, or 'replay' of recorded answers), so a replayed
-- answer is never mistaken for a real one.
CREATE TABLE IF NOT EXISTS turns (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id),
    user_id     INTEGER NOT NULL REFERENCES users(id),
    kind        TEXT NOT NULL CHECK (kind IN ('message', 'review_followup')),
    status      TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    llm_mode    TEXT NOT NULL,
    result_json TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    started_at  TEXT,
    finished_at TEXT
);
-- At most ONE queued/running turn per session, enforced by the database itself (a partial unique index),
-- so two requests arriving at the same moment cannot both start a turn.
CREATE UNIQUE INDEX IF NOT EXISTS idx_turns_one_active ON turns(session_id) WHERE status IN ('queued', 'running');

CREATE INDEX IF NOT EXISTS idx_audit_session ON audit_logs(session_id);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
