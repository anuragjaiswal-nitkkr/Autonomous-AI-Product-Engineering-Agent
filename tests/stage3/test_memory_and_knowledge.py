import sqlite3
from datetime import date
from pathlib import Path

import pytest

from backend.core import db
from backend.engine import memory
from backend.engine.knowledge import KnowledgeBase


@pytest.fixture
def session_id(conn: sqlite3.Connection, users: dict) -> int:
    return int(conn.execute("INSERT INTO sessions (user_id, title) VALUES (?, 't')",
                            (users["ops_user"].id,)).lastrowid)


def test_upsert_and_get_facts(conn: sqlite3.Connection, session_id: int) -> None:
    memory.upsert_fact(conn, session_id, "Date Range", "November 2026", "user", 1)
    memory.upsert_fact(conn, session_id, "date-range", "1-30 Nov 2026", "user", 2)  # same key, normalised
    facts = memory.get_facts(conn, session_id)
    assert list(facts) == ["date_range"]
    assert facts["date_range"].value == "1-30 Nov 2026" and facts["date_range"].turn == 2


def test_unknown_fact_source_rejected(conn: sqlite3.Connection, session_id: int) -> None:
    with pytest.raises(ValueError):
        memory.upsert_fact(conn, session_id, "k", "v", "guess", 1)


def test_conversation_context_keeps_last_n_and_summarises_older(conn: sqlite3.Connection, session_id: int) -> None:
    for i in range(8):
        memory.add_message(conn, session_id, "user" if i % 2 == 0 else "assistant", f"message {i} " + "x" * 200)
    summary, transcript = memory.conversation_context(conn, session_id, last_n=4, summary_chars=20)
    assert summary.count("\n") == 3 and "message 0" in summary and summary.endswith("...")
    assert "message 7" in transcript and "message 3" not in transcript


def test_migration_adds_missing_column(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, role TEXT, password_hash TEXT)")
    conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT, "
                 "fsm_state TEXT, classification TEXT, confidence REAL, created_at TEXT, updated_at TEXT)")
    db.init_db(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
    assert "clarification_rounds" in columns
    conn.close()


# ---------------------------------------------------------------- category-aware retrieval (RAG fix)
def test_policy_group_ranks_effective_version_first(knowledge: KnowledgeBase) -> None:
    query = "agents cannot call customers after 7 PM"
    after = knowledge.retrieve(query, as_of=date(2027, 2, 1)).groups["policies"]
    before = knowledge.retrieve(query, as_of=date(2026, 12, 13)).groups["policies"]
    assert after[0].doc.id == "COMP-001@v2"
    assert before[0].doc.id == "COMP-001@v1"


def test_groups_contain_only_their_type(knowledge: KnowledgeBase) -> None:
    context = knowledge.retrieve("WhatsApp reminders not delivered", as_of=date(2026, 12, 13))
    assert all(r.doc.doc_type == "policy" for r in context.groups["policies"])
    assert [r.doc.doc_key for r in context.groups["open_tickets"]] == ["TKT-0142"]
    assert "BUG-0005" in [r.doc.doc_key for r in context.groups["past_bugs"]]
    assert context.groups["feedback"] == []


def test_conflict_flag_survives_type_filter(knowledge: KnowledgeBase) -> None:
    policies = knowledge.retrieve("DIWALI50 50% off", as_of=date(2026, 12, 13)).groups["policies"]
    fin = next(r for r in policies if r.doc.doc_key == "FIN-012")
    assert fin.conflict and fin.conflicts_with == ["CAMP-DIWALI50@v1"]


def test_prompt_text_shows_citation_keys_and_metadata(knowledge: KnowledgeBase) -> None:
    text = knowledge.retrieve("calls after 7 PM", as_of=date(2026, 12, 13)).as_prompt_text()
    assert "### POLICIES" in text and "[doc:COMP-001]" in text and "effective from 2022-10-01" in text
