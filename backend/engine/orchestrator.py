"""Orchestrator: runs one user turn through every safety layer, in a fixed order.

handle_message(session_id, user, text):
  1. input guardrail   blocked -> polite refusal, audited, NO LLM call
  2. RBAC              create_request (first message) / answer_clarification (later), own session only
  3. load              state, facts, rounds; save the user message
  4. retrieve          category-aware RAG (policies, open tickets, past bugs, PRDs, docs, feedback)
  5. state handler     NEW/CLARIFYING -> clarify -> classify -> route (bug/config_or_ops: the bug agent
                       runs right away if one is attached); INVESTIGATING/PATCH_TESTING -> resume the bug
                       agent; other later states -> stub reply
  6. verify            the factual part of the reply (classification rationale) must be grounded
  7. persist + audit   assistant message saved; one audit row per step with latency and tokens
LLM failures (any LLMError: unavailable, invalid output, API error) keep the session state, tell the user, and are audited.
Everything lives in SQLite, so a new Orchestrator over the same database resumes any session.
"""

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

from backend.core import audit
from backend.core.auth import User
from backend.core.guardrails import check_input
from backend.core.llm import LLMClient, LLMError
from backend.core.rbac import PermissionDenied, require_permission
from backend.engine import fsm, memory
from backend.engine.clarifier import MAX_ROUNDS, run_clarifier
from backend.engine.classifier import (
    CONFIDENCE_THRESHOLD,
    Classification,
    classify,
    save_classification,
)
from backend.engine.handlers import route
from backend.engine.knowledge import KnowledgeBase, TypedContext

if TYPE_CHECKING:   # imported only for type hints: the agent package imports the engine, not the other way
    from backend.agents.bug_agent import BugAgent
    from backend.agents.pm_agent import PMAgent

PM_STATES = ("PM_DRAFTING", "AWAITING_APPROVAL", "TICKET_OPEN")
PM_LABELS = ("new_feature", "enhancement")

REFUSAL = ("I can't help with that request. I can help with problems or feature requests about the "
           "Collections & Dialer app; please describe what you are seeing or what you need.")
LLM_DOWN = ("I couldn't reach the AI model just now, so nothing was lost: your message is saved and "
            "this request is still at the same step. Please try again in a minute.")


def post_action(state: str) -> str:
    """The RBAC action needed to post a message in this state."""
    return "create_request" if state == "NEW" else "answer_clarification"


def may_post(session: dict[str, Any], user: User) -> bool:
    """Only the session owner (or admin) may post. PRD sessions are collaborative: after classification
    any stakeholder may add requirements (that is how a second stakeholder joins)."""
    prd_collaboration = session["classification"] in PM_LABELS and session["fsm_state"] in PM_STATES
    return session["user_id"] == user.id or user.role == "admin" or prd_collaboration


def create_session(conn: sqlite3.Connection, user: User, title: str) -> int:
    require_permission(conn, user, "create_request")
    cursor = conn.execute("INSERT INTO sessions (user_id, title) VALUES (?, ?)", (user.id, title))
    session_id = int(cursor.lastrowid)
    audit.log_event(conn, "session_created", actor=user.username, session_id=session_id, payload={"title": title})
    return session_id


@dataclass
class TurnResult:
    reply: str
    fsm_state: str
    classification: str | None = None
    confidence: float | None = None
    questions: list[dict[str, str]] = field(default_factory=list)   # [{"fact_key", "question"}]
    challenges: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    blocked: bool = False
    error: str | None = None


class _Trace:
    """Collects per-step timings/tokens for the TurnResult and writes one audit row per step."""

    def __init__(self, conn: sqlite3.Connection, session_id: int, actor: str) -> None:
        self.conn, self.session_id, self.actor = conn, session_id, actor
        self.steps: list[dict[str, Any]] = []
        self._started = time.perf_counter()

    def step(self, name: str, tokens_in: int = 0, tokens_out: int = 0, **details: Any) -> None:
        now = time.perf_counter()
        latency_ms = round((now - self._started) * 1000, 2)
        self._started = now
        entry = {"step": name, "latency_ms": latency_ms, "tokens_in": tokens_in, "tokens_out": tokens_out, **details}
        self.steps.append(entry)
        audit.log_event(self.conn, "turn_step", actor=self.actor, session_id=self.session_id,
                        latency_ms=latency_ms, tokens_in=tokens_in, tokens_out=tokens_out,
                        payload={"step": name, **details})


class Orchestrator:
    def __init__(
        self,
        conn: sqlite3.Connection,
        llm: LLMClient,
        knowledge: KnowledgeBase,
        today: Callable[[], date],          # injected clock: which policy versions are in force
        max_input_chars: int = 4000,
        max_rounds: int = MAX_ROUNDS,
        bug_agent: "BugAgent | None" = None,   # Stage 4; None = keep the Stage 3 routing stub
        pm_agent: "PMAgent | None" = None,     # Stage 5; None = keep the routing stub
    ) -> None:
        self.conn = conn
        self.llm = llm
        self.knowledge = knowledge
        self.today = today
        self.max_input_chars = max_input_chars
        self.max_rounds = max_rounds
        self.bug_agent = bug_agent
        self.pm_agent = pm_agent

    # ------------------------------------------------------------------ sessions
    def create_session(self, user: User, title: str) -> int:
        return create_session(self.conn, user, title)

    def _as_of(self, session_id: int) -> date:
        """The session's 'today' (sessions.as_of, set for what-if checks), else the injected clock."""
        as_of = self._session(session_id).get("as_of")
        return date.fromisoformat(as_of) if as_of else self.today()

    def _session(self, session_id: int) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise LookupError(f"session {session_id} not found")
        return dict(row)

    # ------------------------------------------------------------------ one turn
    def handle_message(self, session_id: int, user: User, text: str) -> TurnResult:
        session = self._session(session_id)
        trace = _Trace(self.conn, session_id, user.username)
        state = session["fsm_state"]

        # 1. input guardrail -- before anything is stored or sent to an LLM
        decision = check_input(text, max_chars=self.max_input_chars, conn=self.conn,
                               actor=user.username, session_id=session_id)
        if not decision.allowed:
            # store a placeholder, not the text: blocked content must never reach a later prompt
            memory.add_message(self.conn, session_id, "user", f"[message blocked by guardrail: {decision.rule}]")
            memory.add_message(self.conn, session_id, "assistant", REFUSAL)
            trace.step("input_guard", allowed=False, rule=decision.rule)
            return TurnResult(REFUSAL, state, session["classification"], session["confidence"],
                              trace=trace.steps, blocked=True)
        trace.step("input_guard", allowed=True)

        # 2. RBAC: correct action for this stage, and only the session owner (or admin) may post
        action = post_action(state)
        require_permission(self.conn, user, action, session_id)
        if not may_post(session, user):
            audit.log_event(self.conn, "permission_denied", actor=user.username, session_id=session_id,
                            payload={"action": "post_to_other_users_session"})
            raise PermissionDenied(user, "post_to_other_users_session")
        trace.step("rbac", action=action)

        # 3. load + save the user message
        memory.add_message(self.conn, session_id, "user", text)
        turn = memory.user_turn_count(self.conn, session_id)
        request_text = memory.get_messages(self.conn, session_id)[0]["content"]
        trace.step("load", state=state, turn=turn, rounds=session["clarification_rounds"])

        # 4. category-aware retrieval on the original request + latest message
        query = request_text if turn == 1 else f"{request_text}\n{text}"
        context = self.knowledge.retrieve(query, as_of=self._as_of(session_id))
        trace.step("retrieve", docs=context.doc_ids()[::2])

        # 5. state handler (LLM failures are caught here and never lose the session)
        try:
            if state in ("NEW", "CLARIFYING"):
                result = self._clarify_then_classify(session_id, user, request_text, context, turn, trace)
            else:
                result = self._later_state_reply(session_id, state, trace, user, text)
        except LLMError as error:   # LLMUnavailable, LLMOutputInvalid, or a non-retryable API error
            audit.log_event(self.conn, "turn_failed", actor=user.username, session_id=session_id,
                            payload={"error_type": type(error).__name__, "error": str(error)[:300],
                                     "state_kept": fsm.current_state(self.conn, session_id)})
            memory.add_message(self.conn, session_id, "assistant", LLM_DOWN)
            trace.step("handler", error=type(error).__name__)
            current = self._session(session_id)
            return TurnResult(LLM_DOWN, current["fsm_state"], current["classification"], current["confidence"],
                              trace=trace.steps, error=type(error).__name__)

        # 7. persist the reply
        memory.add_message(self.conn, session_id, "assistant", result.reply)
        result.fsm_state = fsm.current_state(self.conn, session_id)
        trace.step("persist", fsm_state=result.fsm_state)
        result.trace = trace.steps
        return result

    # ------------------------------------------------------------------ handlers
    def _increment_rounds(self, session_id: int) -> None:
        self.conn.execute(
            "UPDATE sessions SET clarification_rounds = clarification_rounds + 1 WHERE id = ?", (session_id,))

    def _clarify_then_classify(
        self, session_id: int, user: User, request_text: str, context: TypedContext, turn: int, trace: _Trace,
    ) -> TurnResult:
        if fsm.current_state(self.conn, session_id) == "NEW":
            fsm.transition(self.conn, session_id, "CLARIFYING", user.username, "new request received")
        rounds = self._session(session_id)["clarification_rounds"]

        decision, llm_result = run_clarifier(self.llm, self.conn, session_id, request_text, context,
                                             turn, rounds, self.max_rounds)
        trace.step("clarify", llm_result.tokens_in, llm_result.tokens_out, ask=decision.ask,
                   new_facts=sorted(decision.new_facts), dropped=decision.dropped,
                   assumptions=sorted(decision.assumptions))

        if decision.ask:
            self._increment_rounds(session_id)
            memory.record_questions(self.conn, session_id, rounds + 1,
                                    [(q.fact_key, q.question) for q in decision.questions])
            questions = [{"fact_key": q.fact_key, "question": q.question} for q in decision.questions]
            reply = self._questions_reply(questions, decision.challenges)
            return TurnResult(reply, "CLARIFYING", questions=questions, challenges=decision.challenges)

        classification = classify(self.llm, self.conn, session_id, request_text, context)
        trace.step("classify", classification.tokens_in, classification.tokens_out,
                   label=classification.label, confidence=classification.confidence, flags=classification.flags)
        save_classification(self.conn, session_id, classification, "classifier", "initial classification")
        return self._act_on_classification(session_id, user, classification, context, turn, rounds, trace)

    def _act_on_classification(
        self, session_id: int, user: User, classification: Classification, context: TypedContext,
        turn: int, rounds: int, trace: _Trace,
    ) -> TurnResult:
        evidence = classification.evidence
        if not classification.is_confident:
            if rounds < self.max_rounds:
                self._increment_rounds(session_id)
                question = classification.separating_question or (
                    f"To decide whether this is a {classification.label} or a "
                    f"{classification.alternative_label or 'different kind of request'}, "
                    "can you tell me more about what you expected to happen?")
                audit.log_event(self.conn, "classification_low_confidence", actor="classifier",
                                session_id=session_id,
                                payload={"label": classification.label, "confidence": classification.confidence,
                                         "alternative": classification.alternative_label})
                memory.record_questions(self.conn, session_id, rounds + 1, [("label_disambiguation", question)])
                questions = [{"fact_key": "label_disambiguation", "question": question}]
                reply = (f"I'm not sure yet whether this is a {classification.label} or a "
                         f"{classification.alternative_label}. {question}")
                return TurnResult(reply, "CLARIFYING", classification.label, classification.confidence,
                                  questions=questions, evidence=evidence)
            fsm.transition(self.conn, session_id, "CLASSIFIED", "classifier", "low confidence after max rounds")
            fsm.transition(self.conn, session_id, "ESCALATED", "classifier",
                           f"confidence {classification.confidence} < {CONFIDENCE_THRESHOLD} after {rounds} rounds")
            reply = (f"My best guess is '{classification.label}', but I'm not confident enough, so I've "
                     "escalated this to a human for triage.")
            return TurnResult(reply, "ESCALATED", classification.label, classification.confidence, evidence=evidence)

        next_step = route(self.conn, session_id, classification, "orchestrator", user, turn,
                          f"classified as {classification.label} ({classification.confidence:.2f})")
        trace.step("route", label=classification.label)
        agent_reply = self._run_bug_agent(session_id, trace) or self._run_pm_agent(session_id, trace)

        # 6. verify the factual part of the reply (the rationale) against the same evidence
        # (classify() already ran verify_answer with the full evidence; we surface the result here)
        verification = classification.verification
        trace.step("verify", passed=verification.passed, bad_citations=verification.bad_citations,
                   unsupported_numbers=verification.unsupported_numbers)
        caveat = "" if verification.passed else " (Note: part of this explanation could not be verified.)"
        reply = (f"I've classified this as **{classification.label}**. {classification.rationale}{caveat}\n\n"
                 f"{next_step}" + (f"\n\n{agent_reply}" if agent_reply else ""))
        return TurnResult(reply, fsm.current_state(self.conn, session_id), classification.label,
                          classification.confidence, evidence=evidence)

    def _run_bug_agent(self, session_id: int, trace: _Trace) -> str | None:
        """Run the bug agent if one is attached and the session is in one of its states."""
        state = fsm.current_state(self.conn, session_id)
        if self.bug_agent is None or state not in ("INVESTIGATING", "PATCH_TESTING"):
            return None
        result = self.bug_agent.run(session_id)
        trace.step("bug_agent", fsm_state=result.fsm_state, paused=result.paused, approval_id=result.approval_id)
        return result.message

    def _run_pm_agent(self, session_id: int, trace: _Trace) -> str | None:
        if self.pm_agent is None or fsm.current_state(self.conn, session_id) != "PM_DRAFTING":
            return None
        result = self.pm_agent.run(session_id)
        trace.step("pm_agent", fsm_state=result.fsm_state, paused=result.paused, approval_id=result.approval_id)
        return result.message

    def _later_state_reply(self, session_id: int, state: str, trace: _Trace | None = None,
                           user: User | None = None, text: str = "") -> TurnResult:
        session = self._session(session_id)
        if (self.pm_agent is not None and user is not None and session["classification"] in PM_LABELS
                and state in PM_STATES):
            if state == "PM_DRAFTING" and trace is not None:
                drafted = self._run_pm_agent(session_id, trace)
                if drafted:
                    return TurnResult(drafted, fsm.current_state(self.conn, session_id))
            result = self.pm_agent.add_requirement(session_id, user, text)
            return TurnResult(result.message, fsm.current_state(self.conn, session_id))
        if trace is not None:
            agent_reply = self._run_bug_agent(session_id, trace)
            if agent_reply:
                return TurnResult(agent_reply, fsm.current_state(self.conn, session_id))
        reply = (f"Thanks, I've added this to the request. It is currently in state {state}, which is "
                 "handled by a later stage of the agent.")
        return TurnResult(reply, state)

    @staticmethod
    def _questions_reply(questions: list[dict[str, str]], challenges: list[str]) -> str:
        lines = ["To route this correctly I need a little more information:"]
        lines += [f"{i}. {q['question']}" for i, q in enumerate(questions, start=1)]
        if challenges:
            lines.append("")
            lines += [f"Also: {challenge}" for challenge in challenges]
        return "\n".join(lines)

    # ------------------------------------------------------------------ reclassification
    def reclassify(self, session_id: int, new_evidence: str, actor: str, reason: str) -> Classification:
        """Re-run classification with new evidence (e.g. from investigation) and re-route via the FSM."""
        session = self._session(session_id)
        request_text = memory.get_messages(self.conn, session_id)[0]["content"]
        context = self.knowledge.retrieve(f"{request_text}\n{new_evidence}", as_of=self._as_of(session_id))
        classification = classify(self.llm, self.conn, session_id, request_text, context, new_evidence)
        save_classification(self.conn, session_id, classification, actor, reason,
                            previous_label=session["classification"] or "none", new_evidence=new_evidence)
        owner = self.conn.execute("SELECT id, username, role FROM users WHERE id = ?",
                                  (session["user_id"],)).fetchone()
        requester = User(id=owner["id"], username=owner["username"], role=owner["role"])
        route(self.conn, session_id, classification, actor, requester,
              memory.user_turn_count(self.conn, session_id), f"reclassified: {reason}")
        return classification
