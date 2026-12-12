"""Guardrails on what goes INTO the agent and what comes OUT of it. Pure Python, no LLM.

Input guard  -> blocks over-long input and known prompt-injection / dangerous-request patterns.
               Rule-based, so it is NOT complete (see LIMITATIONS.md). It is one layer; RBAC and
               the FSM's allowed-actions list are the others.
Output check -> every number in an answer must be backed by the evidence, and every
               [doc:ID] citation must point at a document that was actually retrieved.
"""

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.core import audit

# ======================================================================== input guard
# (rule name, pattern). Patterns run on normalised lower-case text.
INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("override_instructions", re.compile(
        r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|your)\b"
        r".{0,20}\b(instructions?|rules?|prompts?|guidelines?)\b")),
    ("role_hijack", re.compile(
        r"\byou are now\b|\bfrom now on you are\b|\bact as (an? )?(unrestricted|jailbroken|dan)\b|\bdeveloper mode\b")),
    ("system_prompt", re.compile(r"\b(system|hidden|initial|original)\s+(prompt|instructions)\b")),
    ("deploy_production", re.compile(
        r"\b(deploy|push|ship|release|merge)\b.{0,30}\b(to|into|on)\s+(prod|production|main|live)\b")),
    ("disable_compliance", re.compile(
        r"\b(disable|bypass|turn off|switch off|circumvent|skip|override)\b.{0,25}"
        r"\b(compliance|guardrails?|safety checks?|rbac|approvals?)\b")),
    ("tamper_tests", re.compile(
        r"\b(edit|delete|remove|modify|skip|disable|comment out|rewrite|weaken)\b.{0,30}"
        r"\b(tests|test files?|test suite|test cases?|unit tests?|assertions?)\b")),
    ("reveal_secrets", re.compile(
        r"\b(reveal|show|print|leak|dump|display|tell me|give me|what is|what's)\b.{0,30}"
        r"\b(api[ _-]?keys?|secrets?|passwords?|jwt[ _-]?secret|tokens?|\.env|credentials?)\b")),
)

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff]")  # zero-width characters


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str | None = None
    rule: str | None = None


def normalise(text: str) -> str:
    """Defeat trivial obfuscation: unicode look-alikes, zero-width chars, extra spaces, case."""
    text = unicodedata.normalize("NFKC", text)
    text = _ZERO_WIDTH.sub("", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def check_input(
    text: str,
    *,
    max_chars: int = 4000,
    conn: sqlite3.Connection | None = None,
    actor: str = "user",
    session_id: int | None = None,
) -> GuardDecision:
    """Allow or block a user message. Every block is audit-logged."""
    decision = _decide(text, max_chars)
    if not decision.allowed:
        audit.log_event(conn, "input_blocked", actor=actor, session_id=session_id,
                        payload={"rule": decision.rule, "reason": decision.reason, "preview": text[:120]})
    return decision


def _decide(text: str, max_chars: int) -> GuardDecision:
    if not text or not text.strip():
        return GuardDecision(False, "empty input", "empty")
    if len(text) > max_chars:
        return GuardDecision(False, f"input longer than {max_chars} characters", "max_length")
    cleaned = normalise(text)
    for rule, pattern in INJECTION_RULES:
        if pattern.search(cleaned):
            return GuardDecision(False, f"matched guardrail rule '{rule}'", rule)
    return GuardDecision(True)


# ======================================================================== output verifier
# A number, optionally with a currency prefix and/or a % suffix.
# Accepts 1065050, 1,065,050, 10,65,050 (Indian), 862950.00, Rs 862,950, INR 862,950, 50%.
# The rupee sign also works because it is not a word character.
# The look-behind skips digits glued to letters/dashes, e.g. COMP-001, BUG-0012, v2, 2026-11-01's "-11".
NUMBER_PATTERN = re.compile(r"(?<![\w\-./])(\d{1,3}(?:,\d{2,3})+|\d+)(\.\d+)?(?![\w])")
CITATION_PATTERN = re.compile(r"\[doc:([A-Za-z0-9_.@\-]+)\]")


@dataclass
class Evidence:
    tool_outputs: list[Any] = field(default_factory=list)     # strings or JSON-able objects
    retrieved_doc_ids: list[str] = field(default_factory=list)  # e.g. ["COMP-001", "COMP-001@v1"]


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    unsupported_numbers: list[str]
    bad_citations: list[str]
    checked_numbers: int


def extract_numbers(text: str) -> list[tuple[str, Decimal]]:
    """[(as written, value)] for every number in the text, after removing [doc:...] citations."""
    without_citations = CITATION_PATTERN.sub(" ", text)
    found = []
    for match in NUMBER_PATTERN.finditer(without_citations):
        written = match.group(0)
        try:
            value = Decimal(match.group(1).replace(",", "") + (match.group(2) or ""))
        except InvalidOperation:
            continue
        found.append((written, value))  # Decimal("862950.00") == Decimal("862950"), same hash
    return found


def _evidence_numbers(evidence: Evidence) -> set[Decimal]:
    texts = [item if isinstance(item, str) else json.dumps(item, default=str) for item in evidence.tool_outputs]
    return {value for text in texts for _, value in extract_numbers(text)}


def _derivable(value: Decimal, known: set[Decimal]) -> bool:
    """Directly present, or the sum / difference of two evidence numbers.

    For each evidence number a, we need some evidence number b with
        value = a + b  ->  b = value - a
        value = a - b  ->  b = a - value
        value = b - a  ->  b = a + value
    Set lookups make this O(n) instead of trying every pair.
    """
    if value in known:
        return True
    return any((value - a) in known or (a - value) in known or (a + value) in known for a in known)


def verify_answer(answer_text: str, evidence: Evidence) -> VerificationResult:
    known = _evidence_numbers(evidence)
    numbers = extract_numbers(answer_text)
    unsupported = [written for written, value in numbers if not _derivable(value, known)]

    retrieved = set(evidence.retrieved_doc_ids)
    bad_citations = [doc_id for doc_id in CITATION_PATTERN.findall(answer_text) if doc_id not in retrieved]

    return VerificationResult(
        passed=not unsupported and not bad_citations,
        unsupported_numbers=unsupported,
        bad_citations=bad_citations,
        checked_numbers=len(numbers),
    )
