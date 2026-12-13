"""Classifier: label + routing, low confidence, duplicates, citation verification, reclassification, feedback."""

import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest

from backend.core.rag.dense_index import Embedder
from backend.core.rbac import PermissionDenied
from backend.engine import fsm, memory
from backend.engine.classifier import classification_history
from backend.engine.feedback import record_label_correction
from backend.engine.knowledge import KnowledgeBase
from backend.engine.orchestrator import Orchestrator, TurnResult
from tests.stage3.conftest import TODAY, events, fake_llm
from tests.stage3.fakes import classifier_reply, clarifier_reply

SUFFICIENT = clarifier_reply(sufficient=True)


def one_turn(make_orchestrator: Callable[..., Orchestrator], conn: sqlite3.Connection, user: object,
             text: str, *responses: str, max_rounds: int = 3) -> tuple[Orchestrator, int, TurnResult]:
    orchestrator = make_orchestrator(fake_llm(conn, *responses), max_rounds=max_rounds)
    session_id = orchestrator.create_session(user, text[:40])
    return orchestrator, session_id, orchestrator.handle_message(session_id, user, text)


def test_dashboard_mismatch_is_bug_routed_to_bug_agent(conn, users, make_orchestrator) -> None:
    _, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"],
        "The collection dashboard total for November is higher than the finance report",
        SUFFICIENT,
        classifier_reply("bug", 0.88, "The dashboard should match finance [doc:DOC-DASHBOARD].",
                         evidence=["doc:DOC-DASHBOARD", "fact:expected_behaviour"]))
    assert (result.classification, result.fsm_state) == ("bug", "INVESTIGATING")
    assert "routed to bug agent (Stage 4)" in result.reply
    assert fsm.fsm_path(conn, session_id) == ["NEW", "CLARIFYING", "CLASSIFIED", "INVESTIGATING"]
    assert "routed" in events(conn, session_id)


def test_download_reports_is_enhancement_routed_to_pm(conn, users, make_orchestrator) -> None:
    _, _, result = one_turn(
        make_orchestrator, conn, users["ops_user"], "We need an option to download reports",
        SUFFICIENT,
        classifier_reply("enhancement", 0.8, "Reports exist; exporting them extends a current feature.",
                         alternative="new_feature"))
    assert (result.classification, result.fsm_state) == ("enhancement", "PM_DRAFTING")
    assert "routed to PM agent (Stage 5)" in result.reply


def test_vague_ai_request_becomes_new_feature_after_clarification(conn, users, make_orchestrator) -> None:
    llm = fake_llm(
        conn,
        clarifier_reply(questions=[("business_goal", "Which part of an agent's day should AI speed up?")],
                        challenges=["'Improve productivity' measured how - calls per hour, recovery rate?"]),
        clarifier_reply(sufficient=True, facts={"business_goal": "suggest the best time to call each customer"}),
        classifier_reply("new_feature", 0.82, "No existing feature predicts call times; this is new capability.",
                         evidence=["fact:business_goal"], alternative="enhancement"),
    )
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["pm_stakeholder"], "AI")
    first = orchestrator.handle_message(session_id, users["pm_stakeholder"], "We need AI to improve agent productivity")
    assert first.fsm_state == "CLARIFYING" and first.classification is None

    second = orchestrator.handle_message(session_id, users["pm_stakeholder"],
                                         "AI should suggest the best time to call each customer")
    assert (second.classification, second.fsm_state) == ("new_feature", "PM_DRAFTING")


def test_whatsapp_complaint_is_duplicate_of_open_ticket(conn, users, make_orchestrator) -> None:
    _, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"],
        "Customers say WhatsApp payment reminders stopped arriving last week",
        SUFFICIENT,
        classifier_reply("duplicate", 0.9, "Open ticket [doc:TKT-0142] reports the same WhatsApp failure.",
                         evidence=["doc:TKT-0142"], duplicate_of="TKT-0142", alternative="config_or_ops"))
    assert result.classification == "duplicate" and result.fsm_state == "CLOSED"
    assert "TKT-0142" in result.reply
    assert memory.get_facts(conn, session_id)["duplicate_of"].value == "TKT-0142"
    note = conn.execute("SELECT user_role, message FROM notifications WHERE session_id = ?", (session_id,)).fetchone()
    assert note["user_role"] == "ops_user" and "TKT-0142" in note["message"]


def test_duplicate_without_duplicate_of_uses_the_cited_open_ticket(conn, users, make_orchestrator) -> None:
    _, _, result = one_turn(
        make_orchestrator, conn, users["ops_user"], "WhatsApp reminders stopped reaching customers",
        SUFFICIENT,
        classifier_reply("duplicate", 0.9, "Same failure as open ticket [doc:TKT-0142].",
                         evidence=["doc:TKT-0142"], duplicate_of=None))
    assert (result.classification, result.fsm_state) == ("duplicate", "CLOSED")
    assert "TKT-0142" in result.reply


def test_duplicate_of_a_resolved_bug_is_rejected(conn, users, make_orchestrator) -> None:
    _, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"], "WhatsApp reminders are not delivered",
        SUFFICIENT,
        classifier_reply("duplicate", 0.95, "Same as [doc:BUG-0005].", evidence=["doc:BUG-0005"],
                         duplicate_of="BUG-0005", alternative="config_or_ops"))
    assert result.classification == "config_or_ops"     # fell back to the alternative label
    assert result.confidence == pytest.approx(0.665)     # 0.95 x 0.7 penalty
    history = classification_history(conn, session_id)[-1]
    assert history["evidence"]["flags"] == ["duplicate_rejected_no_matching_open_ticket"]


def test_low_confidence_goes_back_to_clarifying_with_separating_question(conn, users, make_orchestrator) -> None:
    _, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"], "Agents can't call some customers in the evening",
        SUFFICIENT,
        classifier_reply("bug", 0.45, "Could be a dialer fault or the calling-hours policy.",
                         alternative="config_or_ops",
                         question="Is the dialer blocking calls before or after 7 PM?"))
    assert result.fsm_state == "CLARIFYING"
    assert result.questions == [{"fact_key": "label_disambiguation",
                                 "question": "Is the dialer blocking calls before or after 7 PM?"}]
    assert "classification_low_confidence" in events(conn, session_id)


def test_low_confidence_after_max_rounds_escalates(conn, users, make_orchestrator) -> None:
    _, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"], "Something is off with calls", SUFFICIENT,
        classifier_reply("bug", 0.3, "Too little information.", alternative="config_or_ops"),
        max_rounds=0)
    assert result.fsm_state == "ESCALATED"
    assert fsm.fsm_path(conn, session_id)[-2:] == ["CLASSIFIED", "ESCALATED"]


def test_bad_citation_is_repaired_once(conn, users, make_orchestrator) -> None:
    orchestrator, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"],
        "The collection dashboard total for November is higher than the finance report",
        SUFFICIENT,
        classifier_reply("bug", 0.9, "Known issue [doc:FAKE-999].", evidence=["doc:FAKE-999"]),
        classifier_reply("bug", 0.9, "Dashboard should match finance [doc:DOC-DASHBOARD].",
                         evidence=["doc:DOC-DASHBOARD"]))
    assert result.confidence == 0.9 and "could not be verified" not in result.reply
    assert "classification_unverified" in events(conn, session_id)
    repair_prompt = orchestrator.llm.calls[-1][-1]["content"]
    assert "FAKE-999" in repair_prompt and "Cite only these keys" in repair_prompt


def test_bad_citation_twice_lowers_confidence_and_flags(conn, users, make_orchestrator) -> None:
    _, session_id, result = one_turn(
        make_orchestrator, conn, users["ops_user"],
        "The collection dashboard total for November is higher than the finance report",
        SUFFICIENT,
        classifier_reply("bug", 0.9, "Known issue [doc:FAKE-999].", evidence=["doc:FAKE-999"]),
        classifier_reply("bug", 0.9, "Still [doc:FAKE-999].", evidence=["doc:FAKE-999"]))
    assert result.confidence == pytest.approx(0.63)
    assert "could not be verified" in result.reply
    assert classification_history(conn, session_id)[-1]["evidence"]["flags"] == ["unverified_rationale"]
    assert "classification_flagged" in events(conn, session_id)


def test_reclassify_bug_to_config_appends_history_and_reroutes(conn, users, make_orchestrator) -> None:
    llm = fake_llm(
        conn, SUFFICIENT,
        classifier_reply("bug", 0.7, "The dialer refuses calls after 7 PM [doc:DOC-DIALER].",
                         evidence=["doc:DOC-DIALER"]),
        classifier_reply("config_or_ops", 0.9,
                         "The 19:00 cut-off is required by the calling-hours policy [doc:COMP-001].",
                         evidence=["doc:COMP-001", "fact:new_evidence"]),
    )
    orchestrator = make_orchestrator(llm)
    session_id = orchestrator.create_session(users["ops_user"], "7 PM")
    first = orchestrator.handle_message(session_id, users["ops_user"], "Agents cannot call customers after 7 PM")
    assert (first.classification, first.fsm_state) == ("bug", "INVESTIGATING")

    new = orchestrator.reclassify(session_id, "config.json has calling_window_end = 19:00, as COMP-001 v1 requires",
                                  actor="engineer", reason="investigation found the cut-off is policy")

    assert new.label == "config_or_ops"
    history = classification_history(conn, session_id)
    assert [h["label"] for h in history] == ["bug", "config_or_ops"]
    assert history[1]["evidence"]["previous_label"] == "bug"
    assert "calling_window_end" in history[1]["evidence"]["new_evidence"]
    assert fsm.fsm_path(conn, session_id)[-3:] == ["INVESTIGATING", "CLASSIFIED", "INVESTIGATING"]
    assert "reclassified" in events(conn, session_id)
    assert "NEW EVIDENCE FROM INVESTIGATION" in llm.calls[-1][-1]["content"]


def test_human_correction_is_stored_and_retrievable_as_precedent(
        conn, users, embedder: Embedder, tmp_path: Path) -> None:
    knowledge = KnowledgeBase(conn, embedder, tmp_path / "index")    # own index: this test adds a document
    orchestrator = Orchestrator(conn, fake_llm(conn, SUFFICIENT, classifier_reply("bug", 0.8, "Dialer fault.")),
                                knowledge, today=lambda: TODAY)
    session_id = orchestrator.create_session(users["ops_user"], "7 PM")
    orchestrator.handle_message(session_id, users["ops_user"], "Agents cannot call customers after 7 PM")

    with pytest.raises(PermissionDenied):
        record_label_correction(conn, knowledge, session_id, users["ops_user"], "config_or_ops", "policy")
    doc = record_label_correction(conn, knowledge, session_id, users["engineer"], "config_or_ops",
                                  "the 7 PM cut-off is the COMP-001 calling-hours policy, not a bug")

    row = conn.execute("SELECT ai_output, human_correction FROM feedback").fetchone()
    assert row["ai_output"] == "bug" and row["human_correction"].startswith("config_or_ops")
    precedents = knowledge.retrieve("dialer won't let agents call after 7 in the evening",
                                    as_of=date(2026, 12, 13)).groups["feedback"]
    assert [r.doc.id for r in precedents] == [doc.id]
    assert "label_corrected" in events(conn, session_id)
