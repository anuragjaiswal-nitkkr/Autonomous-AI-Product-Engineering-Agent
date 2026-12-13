"""Scripted LLM replies for the PM agent scenarios (2 and 4). Reused by evals/run_scenarios.py --fake."""

import json

from tests.stage3.fakes import classifier_reply, clarifier_reply

# ------------------------------------------------------------------ Scenario 2: vague AI request
S2_REQUEST = "We need AI to improve agent productivity"
S2_ANSWER_1 = "The 40 collection agents on the dialer team. Productivity = successful contacts per agent per day."
S2_ANSWER_2 = ("We don't track the baseline yet. Impact: more promises-to-pay each month without hiring.")

S2_PRD = {
    "title": "AI-assisted next-best-call for dialer agents",
    "problem": "Dialer agents spend time on low-propensity accounts, limiting successful contacts per day.",
    "affected_users": ["40 collection agents on the dialer team", "team leads"],
    "goals": ["Increase successful contacts per agent per day", "More promises-to-pay without new hires"],
    "kpis": [{"name": "successful contacts per agent per day", "baseline": "unknown - to measure",
              "target": "+15% over the measured baseline"},
             {"name": "promises-to-pay per month", "baseline": "unknown - to measure", "target": "+10%"}],
    "proposed_solution": "Rank each agent's call queue by contact propensity, within COMP-001 calling hours.",
    "alternatives": ["Rule-based prioritisation by days-past-due and last contact", "Call scripts suggested by AI"],
    "requirements": [{"key": "R1", "text": "Rank the queue by predicted contact propensity"},
                     {"key": "R2", "text": "Never schedule calls outside the COMP-001 calling window"},
                     {"key": "R3", "text": "Show agents why an account is ranked high"}],
    "edge_cases": ["New accounts with no history", "Borrower asked not to be called"],
    "open_questions": ["What is the current baseline of successful contacts per agent per day?",
                       "Who owns the model's fairness review?"],
    "acceptance_criteria": ["Baseline measured for 2 weeks before launch", "No call outside 08:00-19:00 IST"],
}


def scenario_2() -> list[tuple[str, str, list[str]]]:
    """[(role, message, LLM replies consumed by that turn)]"""
    return [
        ("ops_user", S2_REQUEST, [clarifier_reply(
            questions=[("affected_users", "Which agents: dialer, field, or all?"),
                       ("success_metric", "How do you measure productivity today (e.g. contacts or promises-to-pay)?")],
            challenges=["'AI' is a solution, not a problem: which outcome should change, and by how much?"])]),
        ("ops_user", S2_ANSWER_1, [clarifier_reply(
            facts={"affected_users": "40 dialer agents", "success_metric": "successful contacts per agent per day"},
            questions=[("baseline", "What is the current value of that metric?"),
                       ("business_impact", "What business result should improve if it goes up?")])]),
        ("ops_user", S2_ANSWER_2, [
            clarifier_reply(facts={"baseline": "not tracked yet", "business_impact": "more promises-to-pay"},
                            sufficient=True),
            classifier_reply("new_feature", 0.86, "No AI prioritisation exists today; this is a new capability."),
            json.dumps(S2_PRD)]),
    ]


# ------------------------------------------------------------------ Scenario 4: reports + conflicting stakeholder
S4_REQUEST = ("We need an option to download the daily collections and agent performance reports as CSV, "
              "including the borrower's phone number so team leads can follow up.")
S4_CONFLICT = "Exported reports must never contain full borrower phone numbers; mask all but the last 4 digits."

S4_PRD = {
    "title": "CSV export for collection reports",
    "problem": "Reports exist only on screen; team leads copy numbers by hand.",
    "affected_users": ["team leads", "ops managers"],
    "goals": ["Download daily collections and agent performance as CSV"],
    "kpis": [{"name": "time to prepare the daily follow-up list", "baseline": "unknown - to measure",
              "target": "under 5 minutes"}],
    "proposed_solution": "An Export CSV button on each report, logged in the audit trail.",
    "alternatives": ["Scheduled email of the CSV every morning"],
    "requirements": [{"key": "R1", "text": "Export daily collections and agent performance reports as CSV"},
                     {"key": "R2", "text": "Exports include the borrower's full phone number"},
                     {"key": "R3", "text": "Every export is audit-logged with user and time"}],
    "edge_cases": ["Very large date ranges", "Report with no rows"],
    "open_questions": ["Which roles may export?"],
    "acceptance_criteria": ["CSV matches the on-screen totals", "Export appears in the audit log"],
}


def scenario_4_draft() -> list[tuple[str, str, list[str]]]:
    return [("ops_user", S4_REQUEST, [
        clarifier_reply(facts={"affected_feature": "reports", "expected_behaviour": "CSV download"}, sufficient=True),
        classifier_reply("enhancement", 0.88, "Reports exist; exporting them extends a current feature.",
                         alternative="new_feature"),
        json.dumps(S4_PRD)])]


def scenario_4_conflict_reply() -> str:
    return json.dumps({"new_requirement": {"key": "R4", "text": S4_CONFLICT}, "conflicts_with": "R2",
                       "explanation": "R2 requires full phone numbers in exports; the new requirement forbids them."})
