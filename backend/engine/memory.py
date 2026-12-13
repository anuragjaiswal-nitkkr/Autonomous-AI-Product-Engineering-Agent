"""Session memory: structured facts + conversation history.

Facts (session_facts) are WHAT IS KNOWN: affected_feature, expected_behaviour, date_range, ...
The clarifier reads them to avoid asking again; the classifier reads them as evidence.

History keeps token cost bounded: the LLM sees the last N messages in full, plus a short
running summary of everything older (one truncated line per older message, built without an
LLM call, so it costs no tokens and is deterministic).
"""

import sqlite3
from dataclasses import dataclass

FACT_SOURCES: tuple[str, ...] = ("user", "tool", "rag", "assumption", "human")

# Canonical fact keys. The prompts ask the LLM to reuse these names so the "already known"
# check can compare keys exactly. Other keys are allowed when nothing here fits.
CANONICAL_FACT_KEYS: dict[str, str] = {
    "affected_feature": "which part of the product (dashboard, dialer, settlements, reports, WhatsApp...)",
    "expected_behaviour": "what the user expected to happen / which source they compare against",
    "actual_behaviour": "what actually happens",
    "date_range": "when it happens / which period is affected",
    "scope_impact": "how widespread or costly the problem is",
    "affected_users": "who is affected (agents, team leads, borrowers, finance...)",
    "business_goal": "for requests: the outcome the business wants",
    "reproduction_steps": "how to make it happen again",
    "environment": "where (production, which team, which campaign/config)",
    "frequency": "always, sometimes, since when",
}


@dataclass(frozen=True)
class Fact:
    key: str
    value: str
    source: str
    turn: int


def normalise_key(key: str) -> str:
    """'Date Range' / 'date-range' -> 'date_range' so keys compare reliably."""
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in key.strip().lower())
    return "_".join(part for part in cleaned.split("_") if part)


def upsert_fact(conn: sqlite3.Connection, session_id: int, key: str, value: str, source: str, turn: int) -> None:
    if source not in FACT_SOURCES:
        raise ValueError(f"unknown fact source '{source}'")
    conn.execute(
        """
        INSERT INTO session_facts (session_id, key, value, source, turn) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (session_id, key) DO UPDATE SET value = excluded.value, source = excluded.source,
                                                     turn = excluded.turn
        """,
        (session_id, normalise_key(key), str(value), source, turn),
    )


def get_facts(conn: sqlite3.Connection, session_id: int) -> dict[str, Fact]:
    rows = conn.execute(
        "SELECT key, value, source, turn FROM session_facts WHERE session_id = ? ORDER BY id", (session_id,)
    ).fetchall()
    return {row["key"]: Fact(row["key"], row["value"], row["source"], row["turn"]) for row in rows}


def facts_as_text(facts: dict[str, Fact]) -> str:
    if not facts:
        return "(none yet)"
    return "\n".join(f"- {fact.key} = {fact.value}  [source: {fact.source}]" for fact in facts.values())


def add_message(conn: sqlite3.Connection, session_id: int, role: str, content: str) -> int:
    cursor = conn.execute(
        "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)", (session_id, role, content)
    )
    return int(cursor.lastrowid)


def get_messages(conn: sqlite3.Connection, session_id: int) -> list[dict[str, str]]:
    rows = conn.execute(
        "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id", (session_id,)
    ).fetchall()
    return [{"role": row["role"], "content": row["content"]} for row in rows]


def record_questions(conn: sqlite3.Connection, session_id: int, round_number: int,
                     questions: list[tuple[str, str]]) -> None:
    """Remember which questions (fact_key, text) were shown to the user in this clarification round."""
    conn.executemany(
        "INSERT INTO clarification_questions (session_id, round, fact_key, question) VALUES (?, ?, ?, ?)",
        [(session_id, round_number, normalise_key(key), text) for key, text in questions],
    )


def asked_keys(conn: sqlite3.Connection, session_id: int) -> set[str]:
    rows = conn.execute("SELECT DISTINCT fact_key FROM clarification_questions WHERE session_id = ?", (session_id,))
    return {row["fact_key"] for row in rows}


def user_turn_count(conn: sqlite3.Connection, session_id: int) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user'", (session_id,)
    ).fetchone()[0])


def conversation_context(
    conn: sqlite3.Connection, session_id: int, last_n: int = 6, summary_chars: int = 120
) -> tuple[str, str]:
    """(running summary of older messages, transcript of the last N messages)."""
    messages = get_messages(conn, session_id)
    older, recent = messages[:-last_n] if len(messages) > last_n else [], messages[-last_n:]
    summary = "\n".join(
        f"- {m['role']}: {m['content'][:summary_chars]}{'...' if len(m['content']) > summary_chars else ''}"
        for m in older
    ) or "(nothing earlier)"
    transcript = "\n".join(f"{m['role'].upper()}: {m['content']}" for m in recent) or "(empty)"
    return summary, transcript
