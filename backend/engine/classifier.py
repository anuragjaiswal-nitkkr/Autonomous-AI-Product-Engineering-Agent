"""Adaptive classifier: label + confidence + rationale grounded in retrieved documents and known facts.

Deterministic checks on top of the LLM:
  1. Citations/numbers in the rationale must pass the Stage 2 output verifier.
     Fail -> ONE repair retry -> still failing: confidence x 0.7 and flag "unverified_rationale".
  2. "duplicate" is accepted only if duplicate_of is one of the retrieved OPEN tickets (if duplicate_of is
     empty, the single open ticket cited in evidence is used). Otherwise the label falls back to
     alternative_label (or bug) and is flagged.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from backend.core import audit
from backend.core.guardrails import Evidence, VerificationResult, verify_answer
from backend.core.llm import LLMClient
from backend.engine import memory
from backend.engine.knowledge import TypedContext
from backend.engine.prompts import load_prompt

LABELS: tuple[str, ...] = ("bug", "new_feature", "enhancement", "config_or_ops", "duplicate")
Label = Literal["bug", "new_feature", "enhancement", "config_or_ops", "duplicate"]
CONFIDENCE_THRESHOLD = 0.6
PENALTY = 0.7  # confidence multiplier when a deterministic check fails


class ClassifierOutput(BaseModel):
    label: Label
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    evidence: list[str] = Field(default_factory=list)
    duplicate_of: str | None = None
    alternative_label: Label | None = None
    separating_question: str | None = None


@dataclass
class Classification:
    label: str
    confidence: float
    rationale: str
    evidence: list[str]
    duplicate_of: str | None
    alternative_label: str | None
    separating_question: str | None
    flags: list[str] = field(default_factory=list)
    verification: VerificationResult | None = None
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def is_confident(self) -> bool:
        return self.confidence >= CONFIDENCE_THRESHOLD


def build_user_prompt(
    request_text: str, facts: dict[str, memory.Fact], transcript: str, context: TypedContext,
    new_evidence: str | None,
) -> str:
    prompt = (
        f"REQUEST:\n{request_text}\n\n"
        f"KNOWN FACTS:\n{memory.facts_as_text(facts)}\n\n"
        f"RECENT CONVERSATION:\n{transcript}\n\n"
    )
    if new_evidence:
        prompt += f"NEW EVIDENCE FROM INVESTIGATION:\n{new_evidence}\n\n"
    return prompt + f"RETRIEVED CONTEXT (grouped by type):\n{context.as_prompt_text()}"


def _check_text(output: ClassifierOutput) -> str:
    """The rationale plus every 'doc:' evidence item written as a citation, so one verifier call checks all."""
    doc_items = [item for item in output.evidence if item.startswith("doc:")]
    return output.rationale + " " + " ".join(f"[{item}]" for item in doc_items)


def _evidence(request_text: str, facts: dict[str, memory.Fact], transcript: str,
              context: TypedContext, new_evidence: str | None) -> Evidence:
    outputs: list[object] = [request_text, transcript, {k: f.value for k, f in facts.items()},
                             *context.evidence_texts()]
    if new_evidence:
        outputs.append(new_evidence)
    return Evidence(tool_outputs=outputs, retrieved_doc_ids=context.doc_ids())


def _ticket_key(reference: str | None) -> str | None:
    """'doc:TKT-0142@v1' -> 'TKT-0142'."""
    if not reference:
        return None
    return reference.removeprefix("doc:").strip("[] ").split("@")[0]


def _duplicate_target(output: ClassifierOutput, open_tickets: set[str]) -> str | None:
    """duplicate_of as given; if the LLM left it empty, the open ticket it cited as evidence (if exactly one)."""
    if output.duplicate_of:
        return _ticket_key(output.duplicate_of)
    cited = {_ticket_key(item) for item in output.evidence if item.startswith("doc:")} & open_tickets
    return cited.pop() if len(cited) == 1 else None


def classify(
    llm: LLMClient,
    conn: sqlite3.Connection,
    session_id: int,
    request_text: str,
    context: TypedContext,
    new_evidence: str | None = None,
) -> Classification:
    facts = memory.get_facts(conn, session_id)
    _, transcript = memory.conversation_context(conn, session_id)
    messages = [
        {"role": "system", "content": load_prompt("classifier")},
        {"role": "user", "content": build_user_prompt(request_text, facts, transcript, context, new_evidence)},
    ]
    evidence = _evidence(request_text, facts, transcript, context, new_evidence)

    result = llm.chat(messages, schema=ClassifierOutput, session_id=session_id)
    tokens_in, tokens_out = result.tokens_in, result.tokens_out
    output: ClassifierOutput = result.parsed
    verification = verify_answer(_check_text(output), evidence)
    flags: list[str] = []

    if not verification.passed:
        audit.log_event(conn, "classification_unverified", actor="classifier", session_id=session_id,
                        payload={"attempt": 1, "bad_citations": verification.bad_citations,
                                 "unsupported_numbers": verification.unsupported_numbers})
        repair = messages + [
            {"role": "assistant", "content": result.text},
            {"role": "user", "content": (
                "Your rationale is not grounded. Citations to documents that were not in the context: "
                f"{verification.bad_citations}. Numbers not found in the evidence: "
                f"{verification.unsupported_numbers}. Cite only these keys: "
                f"{sorted(set(context.doc_ids()))}. Return the corrected JSON.")},
        ]
        retry = llm.chat(repair, schema=ClassifierOutput, session_id=session_id)
        tokens_in, tokens_out = tokens_in + retry.tokens_in, tokens_out + retry.tokens_out
        output = retry.parsed
        verification = verify_answer(_check_text(output), evidence)
        if not verification.passed:
            flags.append("unverified_rationale")

    label, confidence = output.label, output.confidence
    duplicate_of = _duplicate_target(output, context.open_ticket_keys()) if label == "duplicate" else None
    if label == "duplicate" and duplicate_of not in context.open_ticket_keys():
        flags.append("duplicate_rejected_no_matching_open_ticket")
        label = output.alternative_label if output.alternative_label not in (None, "duplicate") else "bug"
        duplicate_of = None

    if flags:
        confidence = round(confidence * PENALTY, 3)
        audit.log_event(conn, "classification_flagged", actor="classifier", session_id=session_id,
                        payload={"flags": flags, "llm_label": output.label, "final_label": label})

    return Classification(
        label=label, confidence=confidence, rationale=output.rationale, evidence=output.evidence,
        duplicate_of=duplicate_of, alternative_label=output.alternative_label,
        separating_question=output.separating_question, flags=flags, verification=verification,
        tokens_in=tokens_in, tokens_out=tokens_out,
    )


def save_classification(
    conn: sqlite3.Connection, session_id: int, classification: Classification, actor: str,
    reason: str, previous_label: str | None = None, new_evidence: str | None = None,
) -> None:
    """Append to classification_history, update the session, audit."""
    details = {
        "evidence": classification.evidence,
        "flags": classification.flags,
        "duplicate_of": classification.duplicate_of,
        "alternative_label": classification.alternative_label,
        "previous_label": previous_label,
        "reason": reason,
        "new_evidence": new_evidence,
    }
    conn.execute(
        "INSERT INTO classification_history (session_id, label, confidence, rationale, evidence_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (session_id, classification.label, classification.confidence, classification.rationale,
         json.dumps(details)),
    )
    conn.execute(
        "UPDATE sessions SET classification = ?, confidence = ?, "
        "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
        (classification.label, classification.confidence, session_id),
    )
    audit.log_event(conn, "reclassified" if previous_label else "classified", actor=actor,
                    session_id=session_id, payload={"label": classification.label,
                                                    "confidence": classification.confidence,
                                                    "previous_label": previous_label, "reason": reason})


def classification_history(conn: sqlite3.Connection, session_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT label, confidence, rationale, evidence_json FROM classification_history "
        "WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
    return [{**dict(row), "evidence": json.loads(row["evidence_json"])} for row in rows]
