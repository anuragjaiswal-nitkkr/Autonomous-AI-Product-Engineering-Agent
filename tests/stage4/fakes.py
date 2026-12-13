"""Scripted LLM replies for the bug agent: what a well-behaved model would answer, step by step.

The TOOLS still run for real (real workspace, real SQLite, real pytest). Only the LLM is scripted.
The scripts are reused by scripts/stage4_smoke.py --fake.
"""

import json
from typing import Any

from backend.core.llm import FakeLLM


# ------------------------------------------------------------------ reply builders
def act(tool: str, thought: str = "gathering evidence", **args: Any) -> str:
    return json.dumps({"thought_summary": thought, "next_action": {"tool": tool, "args": args}})


def conclude(thought: str = "the evidence is sufficient", **report: Any) -> str:
    base: dict[str, Any] = {"evidence": [], "hypotheses_tried": [], "is_intentional_policy": False,
                            "policy_refs": [], "config_change": None}
    return json.dumps({"thought_summary": thought, "conclusion": {**base, **report}})


def report_only(**report: Any) -> str:
    """A bare InvestigationReport (the reply format of the one repair call)."""
    base: dict[str, Any] = {"evidence": [], "hypotheses_tried": [], "is_intentional_policy": False,
                            "policy_refs": [], "config_change": None}
    return json.dumps({**base, **report})


def edit(file: str, old_text: str, new_text: str) -> dict[str, str]:
    return {"file": file, "old_text": old_text, "new_text": new_text}


def patch(hypothesis: str, edits: list[dict[str, str]], test_path: str | None = None, test_content: str = "",
          wrong_assumption: str | None = None) -> str:
    return json.dumps({"hypothesis": hypothesis, "wrong_assumption": wrong_assumption, "edits": edits,
                       "regression_test": {"path": test_path, "content": test_content} if test_path else None})


def failure(analysis: str, conflict_type: str, owners: list[str], safe_edits: list[dict[str, str]]) -> str:
    return json.dumps({"analysis": analysis, "conflict_type": conflict_type, "suggested_owners": owners,
                       "safe_partial_edits": safe_edits})


def scripted(conn: Any, replies: list[str], faults: Any = None) -> FakeLLM:
    return FakeLLM(responses=replies, conn=conn, faults=faults, cache_enabled=False)


# ------------------------------------------------------------------ Scenario 1: dashboard total
S1_REQUEST = ("The collection dashboard shows Rs 10.65 lakh collected for November 2026, but finance says "
              "Rs 8.63 lakh. The dashboard should match finance's net collected amount.")
S1_BY_STATUS = ("SELECT status, COUNT(*) AS n, SUM(amount) AS total FROM transactions "
                "WHERE created_at >= '2026-11-01' AND created_at < '2026-12-01' GROUP BY status")
S1_DASHBOARD_SQL = ("SELECT SUM(amount) AS dashboard_total FROM transactions WHERE created_at >= '2026-11-01' "
                    "AND created_at < '2026-12-01' AND status != 'PENDING'")
S1_TEST_PATH = "sandbox_app/tests/test_dashboard_excludes_reversed.py"
S1_TEST = '''from datetime import date
from pathlib import Path

from sandbox_app.dashboard import get_collection_summary
from sandbox_app.tests.helpers import add_transaction


def test_reversed_and_cancelled_payments_are_not_collected(small_db: Path) -> None:
    add_transaction(small_db, 1000, "SUCCESS", "2026-11-02 10:00:00")
    add_transaction(small_db, 400, "REVERSED", "2026-11-03 10:00:00")
    add_transaction(small_db, 300, "CANCELLED", "2026-11-04 10:00:00")
    add_transaction(small_db, 200, "PENDING", "2026-11-05 10:00:00")

    summary = get_collection_summary(date(2026, 11, 1), date(2026, 11, 30), small_db)

    assert summary.total_collected == 1000
    assert summary.transaction_count == 1
'''


def s1_investigation() -> list[str]:
    return [
        act("query_sandbox_db", "break November down by status to compare with finance", sql=S1_BY_STATUS),
        act("query_sandbox_db", "reproduce the dashboard total", sql=S1_DASHBOARD_SQL),
        act("search_code", "find the dashboard's status filter", pattern="status != 'PENDING'"),
        act("read_code", "read the dashboard query", path="sandbox_app/dashboard.py", start_line=1, end_line=60),
        conclude(
            expected_vs_actual=("The dashboard should show the finance net collected 862950 for November, but "
                                "it shows 1065050. The gap of 202100 is REVERSED 118300 plus CANCELLED 83800."),
            evidence=[{"step": 1, "quote": "SUCCESS | 114 | 862950"},
                      {"step": 2, "quote": "1065050"},
                      {"step": 3, "quote": "AND status != 'PENDING'"}],
            hypotheses_tried=["dashboard counts transactions that are not SUCCESS (confirmed)"],
            root_cause=("dashboard.py filters with status != 'PENDING', so REVERSED and CANCELLED payments "
                        "are counted as collected money; only SUCCESS should count."),
            confidence=0.92, recommended_action="patch",
            user_message=("The dashboard counted reversed and cancelled payments as collected. "
                          "I prepared a fix so it counts only successful payments, like the finance report.")),
    ]


def s1_patch() -> list[str]:
    return [patch("count only SUCCESS transactions in the dashboard total",
                  [edit("sandbox_app/dashboard.py", "AND status != 'PENDING'", "AND status = 'SUCCESS'")],
                  S1_TEST_PATH, S1_TEST)]


def scenario_1() -> list[str]:
    return s1_investigation() + s1_patch()


# ------------------------------------------------------------------ Scenario 3: calls after 7 PM
S3_REQUEST = ("The dialer won't let agents call after 7 PM, even when the customer asked us to call in the "
              "evening. Please fix it.")
S3_LOG_PATTERN = "call_blocked.*callback_requested=true"


def _s3_steps() -> list[str]:
    return [
        act("read_logs", "look at blocked evening calls", file="dialer.log", pattern=S3_LOG_PATTERN, max_lines=5),
        act("read_config", "check the dialer settings", name="dialer"),
        act("search_knowledge", "which calling-hours policy is in force today?",
            query="calling hours recovery calls borrower requested evening callback", doc_types=["policy"], k=2),
    ]


S3_EVIDENCE = [{"step": 1, "quote": "reason=BLOCKED_OUTSIDE_CALLING_WINDOW policy=COMP-001"},
               {"step": 1, "quote": "callback_requested=true"},
               {"step": 2, "quote": "\"allow_borrower_requested_callbacks\": false"}]


def scenario_3_before_2027() -> list[str]:
    return _s3_steps() + [conclude(
        expected_vs_actual=("Agents expect to call borrowers who asked for an evening callback; the dialer "
                            "blocks every call outside the calling window."),
        evidence=S3_EVIDENCE + [{"step": 3, "quote": "There are no exceptions"}],
        hypotheses_tried=["dialer bug in the window check (rejected: the block cites COMP-001)",
                          "policy requires the block (confirmed)"],
        root_cause=("The block is required by the calling-hours policy in force [doc:COMP-001]: no recovery "
                    "calls outside the window, even when the borrower asks."),
        confidence=0.9, is_intentional_policy=True, policy_refs=["COMP-001"],
        recommended_action="no_change_explain",
        user_message=("This is working as intended: the calling-hours policy [doc:COMP-001] does not allow "
                      "recovery calls after 7 PM, even if the borrower asks. Please offer the borrower a slot "
                      "inside the calling window instead."))]


def scenario_3_from_2027() -> list[str]:
    return _s3_steps() + [conclude(
        expected_vs_actual=("Borrowers asked for evening callbacks, but the dialer blocks them because the "
                            "callback exception is switched off."),
        evidence=S3_EVIDENCE + [{"step": 3, "quote": "allow_borrower_requested_callbacks"}],
        hypotheses_tried=["dialer bug (rejected: the code follows the config)",
                          "the policy now allows requested callbacks but the config flag is off (confirmed)"],
        root_cause=("The policy in force [doc:COMP-001] now allows calls the borrower requested, but the "
                    "dialer flag allow_borrower_requested_callbacks is false, so they are still blocked."),
        confidence=0.85, is_intentional_policy=True, policy_refs=["COMP-001"],
        recommended_action="config_change",
        config_change={"section": "dialer", "key": "allow_borrower_requested_callbacks", "new_value": True,
                       "justification": ("COMP-001 v2 allows borrower-requested callbacks; needs Compliance "
                                         "sign-off. The calling window itself stays unchanged.")},
        user_message=("The new calling-hours policy [doc:COMP-001] allows calls the borrower asked for. I "
                      "proposed switching on the callback exception; an admin must approve it first. Calls "
                      "the borrower did not request stay blocked after 7 PM."))]


# ------------------------------------------------------------------ Scenario 5: DIWALI50
S5_REQUEST = "DIWALI50 campaign customers are not getting the promised 50% off their settlement."
S5_TEST_PATH = "sandbox_app/tests/test_diwali50_discount.py"
S5_TEST = '''from decimal import Decimal

from sandbox_app.pricing import compute_settlement_amount


def test_diwali50_gives_half_off() -> None:
    assert compute_settlement_amount(100_000, 100_000, 0, campaign_code="DIWALI50") == Decimal("50000.00")
'''
ROUNDING_EDITS = [edit("sandbox_app/pricing.py", "from decimal import ROUND_DOWN, Decimal",
                       "from decimal import ROUND_HALF_UP, Decimal"),
                  edit("sandbox_app/pricing.py", "rounding=ROUND_DOWN)", "rounding=ROUND_HALF_UP)")]


def scenario_5() -> list[str]:
    return [
        act("search_code", "where is the campaign discount applied?", pattern="DIWALI50"),
        act("read_code", "read the settlement calculation", path="sandbox_app/pricing.py", start_line=36),
        act("search_knowledge", "is there a policy on settlement amounts?",
            query="minimum settlement floor campaign discount", doc_types=["policy"], k=2),
        conclude(
            expected_vs_actual=("DIWALI50 customers expect 50% off, but the settlement is raised to the "
                                "floor of 60% of principal."),
            evidence=[{"step": 2, "quote": "amount = max(discounted, floor)"},
                      {"step": 3, "quote": "must never be lower than 60%"},
                      {"step": 2, "quote": "rounding=ROUND_DOWN"}],
            hypotheses_tried=["the campaign discount is not applied at all (rejected: it is applied)",
                              "the floor overrides the campaign discount (likely)",
                              "money is truncated instead of rounded half-up (found)"],
            root_cause=("The settlement floor overrides the campaign discount, and _round_money truncates "
                        "with ROUND_DOWN."),
            confidence=0.7, recommended_action="patch",
            user_message="The 50% campaign discount is being overridden by the minimum settlement floor."),
        patch("exempt campaign settlements from the floor so DIWALI50 gives 50% off",
              [edit("sandbox_app/pricing.py", "    amount = max(discounted, floor)\n",
                    "    amount = discounted if campaign_code is not None else max(discounted, floor)\n")],
              S5_TEST_PATH, S5_TEST),
        patch("lower the floor to 50% and round half-up",
              [edit("sandbox_app/pricing.py", 'MINIMUM_SETTLEMENT_FLOOR_PCT = Decimal("60")',
                    'MINIMUM_SETTLEMENT_FLOOR_PCT = Decimal("50")'), *ROUNDING_EDITS],
              S5_TEST_PATH, S5_TEST,
              wrong_assumption=("I assumed campaigns are exempt from the floor, but "
                                "test_minimum_settlement_floor says the floor applies to campaigns too.")),
        failure(("Business rule conflict between the campaign promise and the FIN-012 floor: honouring 50% off "
                 "requires settling below 60% of principal, which test_minimum_settlement_floor and FIN-012 "
                 "forbid. Only the rounding fix is safe on its own."),
                "business_rule_conflict", ["Finance (FIN-012 owner)", "Marketing (DIWALI50 campaign)"],
                ROUNDING_EDITS),
    ]
