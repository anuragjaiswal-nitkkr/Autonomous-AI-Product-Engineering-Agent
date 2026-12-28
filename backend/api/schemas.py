"""Pydantic models for every request body and every response of the HTTP API.

Requests are validated by FastAPI before a route runs (bad input -> 422). Responses are validated on the
way out, so the API can never return a shape that is not documented in /docs.
"""

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

# ------------------------------------------------------------------ health + auth
class HealthOut(BaseModel):
    status: Literal["ok"]
    database: Literal["ok", "error"]
    llm_mode: str = Field(description="live = real Groq; replay = recorded demo answers; unavailable = no LLM")
    model: str | None = Field(None, description="Groq model name in live mode (never a key)")


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in_minutes: int
    username: str
    role: str


# ------------------------------------------------------------------ sessions + messages
class SessionCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    as_of: date | None = Field(None, description="judge this session as if today were this date (policy versions)")


class SessionOut(BaseModel):
    id: int
    title: str
    owner: str
    fsm_state: str
    classification: str | None
    confidence: float | None
    as_of: str | None
    created_at: str
    updated_at: str


class MessageOut(BaseModel):
    role: str
    content: str


class LabelOut(BaseModel):
    """One classification of the session, oldest first (a reclassification adds a row)."""
    label: str
    confidence: float
    rationale: str | None
    previous_label: str | None = None


class SessionDetail(SessionOut):
    messages: list[MessageOut]
    fsm_path: list[str]
    labels: list[LabelOut] = Field(description="classification history: label, confidence, rationale")
    active_turn_id: int | None


class MessageIn(BaseModel):
    text: str = Field(description="checked by the input guardrail before any LLM call")


# ------------------------------------------------------------------ turns
class TurnOutcome(BaseModel):
    """What one turn produced. Saved as JSON on the turn row."""
    reply: str
    fsm_state: str
    llm_mode: str
    classification: str | None = None
    confidence: float | None = None
    questions: list[dict[str, str]] = []
    challenges: list[str] = []
    evidence: list[str] = Field([], description=(
        "documents the CLASSIFIER cited for its label (often empty). The bug agent's tool calls, outputs "
        "and verified evidence quotes are at GET /sessions/{id}/evidence"))
    blocked: bool = False
    approval_id: int | None = None
    error_code: str | None = None


class TurnAccepted(BaseModel):
    turn_id: int
    session_id: int
    status: Literal["queued"]
    llm_mode: str
    poll: str = Field(description="GET this URL until status is done or failed")


class TurnOut(BaseModel):
    id: int
    session_id: int
    kind: str
    status: Literal["queued", "running", "done", "failed"]
    llm_mode: str
    result: TurnOutcome | None
    error: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None


# ------------------------------------------------------------------ evidence (same data as the Evidence tab)
class EvidenceStep(BaseModel):
    round: int = Field(description="0 = first investigation, 1 = after a rejected PR")
    step: int
    thought: str
    tool: str
    args: dict[str, Any]
    ok: bool
    output: str


class EvidenceOut(BaseModel):
    session_id: int
    steps: list[EvidenceStep]
    report: dict[str, Any] | None = Field(description="latest verified investigation report (evidence quotes)")
    rag_docs: list[str] = Field(description="knowledge documents retrieved for the last user turn")


class PatchAttemptOut(BaseModel):
    attempt: int
    hypothesis: str
    wrong_assumption: str | None
    diff: str
    tests_passed: bool
    test_summary: str


class PatchesOut(BaseModel):
    session_id: int
    attempts: list[PatchAttemptOut] = Field(description="every patch the bug agent tried, all rounds")
    escalation: dict[str, Any] | None = Field(description="latest escalation report (conflict, owners, partial fix)")


# ------------------------------------------------------------------ approvals, PRD, tickets, audit
# Allowed values for list filters, so a wrong value is a 422 instead of a silent empty list.
ApprovalStatus = Literal["pending", "approved", "rejected", "superseded"]   # = the CHECK rule on approvals.status
TicketStatus = Literal["open"]   # the only status the code writes; no status change is built yet (LIMITATIONS)


class ApprovalOut(BaseModel):
    id: int
    session_id: int
    kind: str
    status: str
    requested_by: str
    decided_by: str | None
    decided_at: str | None
    comment: str | None
    payload: dict[str, Any]
    blocked_reason: str | None = None   # PRD, not decided yet: why it cannot be approved now (the 409 text)


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str = Field("", max_length=2000, description="required to reject")


class DecisionOut(BaseModel):
    fsm_state: str
    message: str
    ticket_id: int | None = None
    approval_id: int | None = None
    turn: TurnAccepted | None = Field(None, description="set when the decision started a background turn (202)")


class ResolveIn(BaseModel):
    choice: Literal["keep_existing", "take_new", "merge"]
    merged_text: str = Field("", max_length=2000, description="required for merge")


class PrdVersionOut(BaseModel):
    version: int
    created_by: str
    created_at: str
    content: dict[str, Any]


class PrdItemOut(BaseModel):
    id: int
    item_key: str
    text: str
    status: str
    source_user: str
    version_added: int


class PrdConflictOut(BaseModel):
    id: int
    item_key: str
    existing_text: str
    existing_source: str
    existing_status: str   # proposed or agreed, before the conflict
    new_text: str
    new_source: str
    status: str
    resolution: str | None
    resolved_by: str | None


class PrdOut(BaseModel):
    session_id: int
    versions: list[PrdVersionOut]
    items: list[PrdItemOut]
    conflicts: list[PrdConflictOut]


class TicketOut(BaseModel):
    id: int
    session_id: int | None
    type: str
    title: str
    status: str
    assignee_role: str | None
    blocker: str | None
    created_at: str
    updated_at: str


class AuditOut(BaseModel):
    id: int
    session_id: int | None
    actor: str
    event_type: str
    fsm_from: str | None
    fsm_to: str | None
    tool_name: str | None
    model: str | None
    tokens_in: int | None
    tokens_out: int | None
    latency_ms: float | None
    est_cost_usd: float | None
    payload: dict[str, Any] | None
    created_at: str
