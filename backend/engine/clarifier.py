"""Dynamic clarifier: the LLM proposes what to ask; deterministic Python guards decide what is asked.

LLM (flexible)                         Python guards (safe, tested)
- extracts facts from the message      a) drop questions about facts already known
- judges whether info is sufficient    b) drop questions about fact keys already asked in an earlier round
- proposes questions + challenges      c) drop questions the system can look up itself
- says what it could look up           d) max 2 questions per turn
                                       e) max 3 rounds; then proceed with recorded assumptions
                                       f) sufficient -> ask nothing
"""

import sqlite3
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from backend.engine import memory
from backend.engine.knowledge import TypedContext
from backend.engine.prompts import load_prompt
from backend.core.llm import LLMClient, LLMResult

MAX_QUESTIONS_PER_TURN = 2
MAX_ROUNDS = 3


class ClarifyingQuestion(BaseModel):
    fact_key: str
    question: str


class ClarifierOutput(BaseModel):
    extracted_facts: dict[str, str] = Field(default_factory=dict)
    sufficient: bool = False
    missing: list[str] = Field(default_factory=list)
    questions: list[ClarifyingQuestion] = Field(default_factory=list)
    challenges: list[str] = Field(default_factory=list)
    can_lookup: list[str] = Field(default_factory=list)
    assumptions_if_unanswered: dict[str, str] = Field(default_factory=dict)


@dataclass
class ClarifierDecision:
    ask: bool
    questions: list[ClarifyingQuestion] = field(default_factory=list)
    challenges: list[str] = field(default_factory=list)
    dropped: list[tuple[str, str]] = field(default_factory=list)   # (fact_key, reason)
    assumptions: dict[str, str] = field(default_factory=dict)
    new_facts: dict[str, str] = field(default_factory=dict)


def _same_text(a: str, b: str) -> bool:
    """Same question under two different keys? Compare letters and digits only, ignoring case."""
    def simplify(text: str) -> str:
        return "".join(ch for ch in text.lower() if ch.isalnum())
    return simplify(a) == simplify(b)


def apply_guards(
    output: ClarifierOutput, known_keys: set[str], rounds_so_far: int, max_rounds: int = MAX_ROUNDS,
    asked_keys: set[str] | None = None,
) -> ClarifierDecision:
    """Pure function: turn the LLM's proposal into what we actually ask. No LLM, no database."""
    new_facts = {memory.normalise_key(k): v for k, v in output.extracted_facts.items() if str(v).strip()}
    known = set(known_keys) | set(new_facts)
    asked = set(asked_keys or ())
    lookup = {memory.normalise_key(k) for k in output.can_lookup}

    kept: list[ClarifyingQuestion] = []
    dropped: list[tuple[str, str]] = []
    for question in output.questions:
        key = memory.normalise_key(question.fact_key)
        if key in known:
            dropped.append((key, "already_known"))
        elif key in asked:
            dropped.append((key, "already_asked"))
        elif key in lookup:
            dropped.append((key, "system_can_look_up"))
        elif any(q.fact_key == key or _same_text(q.question, question.question) for q in kept):
            dropped.append((key, "duplicate_question"))
        else:
            kept.append(ClarifyingQuestion(fact_key=key, question=question.question))

    if output.sufficient:
        dropped += [(q.fact_key, "sufficient") for q in kept]
        return ClarifierDecision(ask=False, dropped=dropped, new_facts=new_facts)

    dropped += [(q.fact_key, "max_questions_per_turn") for q in kept[MAX_QUESTIONS_PER_TURN:]]
    kept = kept[:MAX_QUESTIONS_PER_TURN]

    if kept and rounds_so_far >= max_rounds:
        assumptions = {}
        missing = [memory.normalise_key(k) for k in output.missing] + [q.fact_key for q in kept]
        for key in dict.fromkeys(missing):  # keeps order, removes repeats
            if key not in known and key not in lookup:
                assumptions[key] = output.assumptions_if_unanswered.get(
                    key, "not provided by the user; proceeding without it")
        dropped += [(q.fact_key, "max_rounds_reached") for q in kept]
        return ClarifierDecision(ask=False, dropped=dropped, assumptions=assumptions, new_facts=new_facts)

    return ClarifierDecision(ask=bool(kept), questions=kept, challenges=output.challenges if kept else [],
                             dropped=dropped, new_facts=new_facts)


def build_user_prompt(
    request_text: str, facts: dict[str, memory.Fact], summary: str, transcript: str,
    context: TypedContext, rounds_so_far: int, asked: set[str],
) -> str:
    return (
        f"ORIGINAL REQUEST:\n{request_text}\n\n"
        f"KNOWN FACTS (never ask about these):\n{memory.facts_as_text(facts)}\n\n"
        f"ALREADY ASKED (never ask these fact keys again): {', '.join(sorted(asked)) or '(none)'}\n\n"
        f"EARLIER CONVERSATION (summary):\n{summary}\n\n"
        f"RECENT CONVERSATION:\n{transcript}\n\n"
        f"CLARIFICATION ROUNDS SO FAR: {rounds_so_far} of {MAX_ROUNDS}\n\n"
        f"RELATED KNOWLEDGE (titles only; the system can read these itself):\n"
        + "\n".join(f"- [{g}] {r.doc.doc_key}: {r.doc.title}"
                    for g, results in context.groups.items() for r in results)
    )


def run_clarifier(
    llm: LLMClient,
    conn: sqlite3.Connection,
    session_id: int,
    request_text: str,
    context: TypedContext,
    turn: int,
    rounds_so_far: int,
    max_rounds: int = MAX_ROUNDS,
) -> tuple[ClarifierDecision, LLMResult]:
    """Ask the LLM, store the facts it extracted, apply the guards, record assumptions."""
    facts = memory.get_facts(conn, session_id)
    asked = memory.asked_keys(conn, session_id)
    summary, transcript = memory.conversation_context(conn, session_id)
    system = load_prompt("clarifier", canonical_keys="\n".join(
        f"   - {key}: {meaning}" for key, meaning in memory.CANONICAL_FACT_KEYS.items()))
    user = build_user_prompt(request_text, facts, summary, transcript, context, rounds_so_far, asked)

    result = llm.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                      schema=ClarifierOutput, session_id=session_id)
    decision = apply_guards(result.parsed, set(facts), rounds_so_far, max_rounds, asked)

    for key, value in decision.new_facts.items():
        memory.upsert_fact(conn, session_id, key, value, "user", turn)
    for key, value in decision.assumptions.items():
        memory.upsert_fact(conn, session_id, key, value, "assumption", turn)
    return decision, result
