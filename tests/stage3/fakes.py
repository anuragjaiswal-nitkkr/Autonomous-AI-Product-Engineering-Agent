"""Builders for scripted FakeLLM replies, so tests read like the conversation they script."""

import json


def clarifier_reply(
    facts: dict[str, str] | None = None,
    sufficient: bool = False,
    questions: list[tuple[str, str]] | None = None,   # [(fact_key, question)]
    challenges: list[str] | None = None,
    can_lookup: list[str] | None = None,
    missing: list[str] | None = None,
    assumptions: dict[str, str] | None = None,
) -> str:
    return json.dumps({
        "extracted_facts": facts or {},
        "sufficient": sufficient,
        "missing": missing or [key for key, _ in (questions or [])],
        "questions": [{"fact_key": key, "question": text} for key, text in (questions or [])],
        "challenges": challenges or [],
        "can_lookup": can_lookup or [],
        "assumptions_if_unanswered": assumptions or {},
    })


def classifier_reply(
    label: str,
    confidence: float = 0.85,
    rationale: str = "Classified from the facts.",
    evidence: list[str] | None = None,
    duplicate_of: str | None = None,
    alternative: str | None = None,
    question: str | None = None,
) -> str:
    return json.dumps({
        "label": label,
        "confidence": confidence,
        "rationale": rationale,
        "evidence": evidence or [],
        "duplicate_of": duplicate_of,
        "alternative_label": alternative,
        "separating_question": question,
    })
