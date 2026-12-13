"""Clarifier: the LLM proposes, the Python guards decide. Guards are tested directly AND end to end,
including cases where the FakeLLM deliberately misbehaves (asks redundant questions)."""

import sqlite3
from collections.abc import Callable

from backend.engine import memory
from backend.engine.clarifier import ClarifierOutput, ClarifyingQuestion, apply_guards
from backend.engine.orchestrator import Orchestrator
from tests.stage3.conftest import fake_llm
from tests.stage3.fakes import classifier_reply, clarifier_reply

VAGUE = "The collection dashboard is showing incorrect numbers"


def proposal(**kwargs: object) -> ClarifierOutput:
    questions = [ClarifyingQuestion(fact_key=k, question=q) for k, q in kwargs.pop("questions", [])]
    return ClarifierOutput(questions=questions, **kwargs)


# ---------------------------------------------------------------- guard unit tests (pure)
def test_guard_drops_already_known_facts() -> None:
    decision = apply_guards(proposal(questions=[("date_range", "When?"), ("affected_users", "Who?")]),
                            known_keys={"date_range"}, rounds_so_far=1)
    assert [q.fact_key for q in decision.questions] == ["affected_users"]
    assert ("date_range", "already_known") in decision.dropped


def test_guard_drops_facts_extracted_this_turn() -> None:
    decision = apply_guards(proposal(extracted_facts={"Date Range": "Nov"}, questions=[("date_range", "When?")]),
                            known_keys=set(), rounds_so_far=0)
    assert decision.ask is False and decision.new_facts == {"date_range": "Nov"}


def test_guard_drops_keys_asked_in_an_earlier_round() -> None:
    decision = apply_guards(proposal(questions=[("scope_impact", "How many customers?"), ("date_range", "When?")]),
                            known_keys=set(), rounds_so_far=1, asked_keys={"scope_impact"})
    assert [q.fact_key for q in decision.questions] == ["date_range"]
    assert ("scope_impact", "already_asked") in decision.dropped


def test_guard_drops_same_question_under_another_key() -> None:
    decision = apply_guards(proposal(questions=[("expected_behaviour", "What is the calling-hours policy?"),
                                                ("calling_hours_policy", "What is the calling hours policy")]),
                            known_keys=set(), rounds_so_far=0)
    assert [q.fact_key for q in decision.questions] == ["expected_behaviour"]
    assert ("calling_hours_policy", "duplicate_question") in decision.dropped


def test_guard_drops_lookup_facts() -> None:
    decision = apply_guards(proposal(questions=[("dashboard_total", "What total do you see?")],
                                     can_lookup=["dashboard_total"]), known_keys=set(), rounds_so_far=0)
    assert decision.ask is False and decision.dropped == [("dashboard_total", "system_can_look_up")]


def test_guard_caps_questions_per_turn() -> None:
    decision = apply_guards(proposal(questions=[("a", "A?"), ("b", "B?"), ("c", "C?")]), set(), 0)
    assert [q.fact_key for q in decision.questions] == ["a", "b"]
    assert ("c", "max_questions_per_turn") in decision.dropped


def test_guard_sufficient_asks_nothing() -> None:
    decision = apply_guards(proposal(sufficient=True, questions=[("a", "?")]), set(), 0)
    assert decision.ask is False and decision.questions == []


def test_guard_max_rounds_turns_missing_into_assumptions() -> None:
    decision = apply_guards(
        proposal(questions=[("date_range", "When?")], missing=["date_range"],
                 assumptions_if_unanswered={"date_range": "the current month"}),
        known_keys=set(), rounds_so_far=3, max_rounds=3)
    assert decision.ask is False
    assert decision.assumptions == {"date_range": "the current month"}


# ---------------------------------------------------------------- end to end through the orchestrator
def test_vague_dashboard_complaint_gets_targeted_questions_and_challenge(
        conn: sqlite3.Connection, users: dict, make_orchestrator: Callable[..., Orchestrator]) -> None:
    llm = fake_llm(conn, clarifier_reply(
        facts={"affected_feature": "collection dashboard"},
        questions=[("expected_behaviour", "Which report or number are you comparing the dashboard with?"),
                   ("date_range", "Which date range shows the wrong numbers?")],
        challenges=["'Incorrect' compared to what source - the finance report, the bank statement?"],
        can_lookup=["dashboard_total"]))
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["ops_user"], "dashboard numbers")

    result = orchestrator.handle_message(session_id, users["ops_user"], VAGUE)

    assert result.fsm_state == "CLARIFYING"
    assert [q["fact_key"] for q in result.questions] == ["expected_behaviour", "date_range"]
    assert any("compared to" in c for c in result.challenges)
    assert memory.get_facts(conn, session_id)["affected_feature"].source == "user"


def test_answered_fact_is_never_reasked_even_if_llm_asks_again(
        conn: sqlite3.Connection, users: dict, make_orchestrator: Callable[..., Orchestrator]) -> None:
    llm = fake_llm(
        conn,
        clarifier_reply(facts={"affected_feature": "collection dashboard"},
                        questions=[("expected_behaviour", "Compared to what?"), ("date_range", "Which dates?")]),
        # Turn 2: the user answered date_range; the (misbehaving) LLM asks for it AGAIN.
        clarifier_reply(facts={"date_range": "November 2026"},
                        questions=[("date_range", "Which dates exactly?"),
                                   ("affected_users", "Who looks at this dashboard?")]),
    )
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["ops_user"], "dashboard")
    orchestrator.handle_message(session_id, users["ops_user"], VAGUE)

    result = orchestrator.handle_message(session_id, users["ops_user"], "It's wrong for November 2026")

    assert [q["fact_key"] for q in result.questions] == ["affected_users"]
    clarify_step = next(step for step in result.trace if step["step"] == "clarify")
    assert ("date_range", "already_known") in clarify_step["dropped"]


def test_unsettled_question_is_not_asked_twice(
        conn: sqlite3.Connection, users: dict, make_orchestrator: Callable[..., Orchestrator]) -> None:
    """The user's answer did not settle scope_impact (nothing extracted), and the LLM asks it again: dropped."""
    llm = fake_llm(
        conn,
        clarifier_reply(questions=[("scope_impact", "How many customers are affected?")]),
        clarifier_reply(questions=[("scope_impact", "Roughly how many customers?"),
                                   ("date_range", "Since when?")]),
    )
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["ops_user"], "reminders")
    orchestrator.handle_message(session_id, users["ops_user"], "Reminders are failing")

    result = orchestrator.handle_message(session_id, users["ops_user"], "Not sure, a lot of them")

    assert [q["fact_key"] for q in result.questions] == ["date_range"]
    assert memory.asked_keys(conn, session_id) == {"scope_impact", "date_range"}
    assert "ALREADY ASKED (never ask these fact keys again): scope_impact" in llm.calls[1][-1]["content"]


def test_lookup_facts_are_not_asked(conn: sqlite3.Connection, users: dict,
                                    make_orchestrator: Callable[..., Orchestrator]) -> None:
    llm = fake_llm(conn, clarifier_reply(
        questions=[("dashboard_total", "What total does the dashboard show?"), ("date_range", "Which dates?")],
        can_lookup=["dashboard_total"]))
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["ops_user"], "dashboard")
    result = orchestrator.handle_message(session_id, users["ops_user"], VAGUE)
    assert [q["fact_key"] for q in result.questions] == ["date_range"]


def test_round_cap_records_assumptions_and_proceeds(
        conn: sqlite3.Connection, users: dict, make_orchestrator: Callable[..., Orchestrator]) -> None:
    llm = fake_llm(
        conn,
        clarifier_reply(questions=[("date_range", "Which dates?")], missing=["date_range"],
                        assumptions={"date_range": "the current month"}),
        classifier_reply("bug", rationale="The dashboard total is described as wrong [doc:DOC-DASHBOARD].",
                         evidence=["doc:DOC-DASHBOARD"]),
    )
    orchestrator = make_orchestrator(llm, max_rounds=1)
    session_id = orchestrator.create_session(users["ops_user"], "dashboard")
    conn.execute("UPDATE sessions SET clarification_rounds = 1, fsm_state = 'CLARIFYING' WHERE id = ?", (session_id,))

    result = orchestrator.handle_message(session_id, users["ops_user"], VAGUE)

    assert result.questions == []
    fact = memory.get_facts(conn, session_id)["date_range"]
    assert (fact.value, fact.source) == ("the current month", "assumption")
    assert result.classification == "bug" and result.fsm_state == "INVESTIGATING"


def test_sufficient_information_skips_questions(
        conn: sqlite3.Connection, users: dict, make_orchestrator: Callable[..., Orchestrator]) -> None:
    llm = fake_llm(
        conn,
        clarifier_reply(sufficient=True, facts={"affected_feature": "reports", "business_goal": "share offline"},
                        questions=[("affected_users", "Who needs it?")]),
        classifier_reply("enhancement", rationale="Reports exist but cannot be exported [doc:PRD-002].",
                         evidence=["doc:PRD-002"]),
    )
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["ops_user"], "export")
    result = orchestrator.handle_message(session_id, users["ops_user"],
                                         "We need an option to download reports as Excel to share offline")
    assert result.questions == [] and result.classification == "enhancement"
