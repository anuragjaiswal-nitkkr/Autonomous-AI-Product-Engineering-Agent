"""The PM agent: turns a clarified feature/enhancement request into a versioned PRD, and protects agreed
requirements from being silently overwritten.

  PM_DRAFTING --draft PRD v1 (LLM, Pydantic)--> AWAITING_APPROVAL (kind 'prd')
  approve (pm_stakeholder/admin) -> items 'agreed' -> 1-3 feature tickets -> TICKET_OPEN
  new requirement from anyone:
     no conflict      -> new PRD version, item 'proposed' -> AWAITING_APPROVAL
     contradicts an AGREED item -> prd_conflicts row (both positions), item 'disputed', CONFLICT_REVIEW
  resolve (pm_stakeholder/admin): keep_existing / take_new / merge -> new PRD version, the losing text
     is kept as 'superseded' (history is never deleted) -> AWAITING_APPROVAL
The LLM writes text; the code decides states, statuses, versions and who may approve.
"""

import json
import sqlite3
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.agents.bug_agent import AgentResult, notify, open_ticket, requester_role
from backend.core import audit
from backend.core.auth import User
from backend.core.llm import LLMClient, LLMError
from backend.core.rbac import require_permission
from backend.engine import fsm, memory

ACTOR = "pm_agent"


class KPI(BaseModel):
    name: str
    baseline: str = Field(description="current value, or 'unknown - to measure' if nobody gave it")
    target: str


class Requirement(BaseModel):
    key: str = Field(description="short stable id, e.g. R1")
    text: str


class PRD(BaseModel):
    title: str
    problem: str
    affected_users: list[str]
    goals: list[str]
    kpis: list[KPI]
    proposed_solution: str
    alternatives: list[str] = Field(min_length=1, max_length=2)
    requirements: list[Requirement] = Field(min_length=1, max_length=8)
    edge_cases: list[str]
    open_questions: list[str]
    acceptance_criteria: list[str]


class ConflictCheck(BaseModel):
    new_requirement: Requirement
    conflicts_with: str | None = Field(None, description="key of the existing requirement it contradicts, or null")
    explanation: str


DRAFT_PROMPT = """You are a senior product manager for a debt-collection "Collections & Dialer" app.
Write a PRD from the request and the facts the requester confirmed. Rules:
- Never invent facts. If a baseline, metric or user group was not given, write "unknown - to measure"
  and add an open question. Unanswered clarifying questions MUST appear in open_questions.
- KPIs need a baseline and a target. Give 1-2 real alternatives to the proposed solution.
- Requirements are short, testable statements with keys R1, R2, ...
- Respect company policies in the context (compliance, PII, calling hours).
Reply with ONE JSON object: title, problem, affected_users, goals, kpis [{name, baseline, target}],
proposed_solution, alternatives, requirements [{key, text}], edge_cases, open_questions, acceptance_criteria."""

CONFLICT_PROMPT = """You check a new stakeholder requirement against the requirements already in a PRD.
conflicts_with = the key of an existing requirement that the new one CONTRADICTS (both cannot be true at
once), else null. Adding detail or a new topic is not a conflict. Give the new requirement the next free key.
Reply with ONE JSON object: {"new_requirement": {"key": "...", "text": "..."}, "conflicts_with": null or
"<key>", "explanation": "..."}"""


# ------------------------------------------------------------------ DB helpers
def latest_prd(conn: sqlite3.Connection, session_id: int) -> tuple[int, dict[str, Any]] | None:
    row = conn.execute("SELECT version, content_json FROM prd_versions WHERE session_id = ? ORDER BY version DESC "
                       "LIMIT 1", (session_id,)).fetchone()
    return (row["version"], json.loads(row["content_json"])) if row else None


def current_items(conn: sqlite3.Connection, session_id: int) -> list[dict[str, Any]]:
    """The live requirement per key (newest non-superseded row)."""
    rows = conn.execute("SELECT * FROM prd_items WHERE session_id = ? AND status != 'superseded' ORDER BY id",
                        (session_id,)).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        latest[row["item_key"]] = dict(row)
    return list(latest.values())


def _save_version(conn: sqlite3.Connection, session_id: int, content: dict[str, Any], author: str,
                  change: str) -> int:
    previous = latest_prd(conn, session_id)
    version = previous[0] + 1 if previous else 1
    content = {**content, "change_log": [*content.get("change_log", []), f"v{version}: {change}"]}
    conn.execute("INSERT INTO prd_versions (session_id, version, content_json, created_by) VALUES (?, ?, ?, ?)",
                 (session_id, version, json.dumps(content), author))
    audit.log_event(conn, "prd_version_saved", actor=author, session_id=session_id,
                    payload={"version": version, "change": change})
    return version


def _content_with_items(conn: sqlite3.Connection, session_id: int, base: dict[str, Any]) -> dict[str, Any]:
    items = current_items(conn, session_id)
    return {**base, "requirements": [{"key": i["item_key"], "text": i["text"], "status": i["status"],
                                      "source": i["source_user"]} for i in items]}


def _request_approval(conn: sqlite3.Connection, session_id: int, version: int, author: str) -> int:
    cursor = conn.execute("INSERT INTO approvals (session_id, kind, payload_json, requested_by) VALUES (?, 'prd', ?, ?)",
                          (session_id, json.dumps({"version": version}), author))
    notify(conn, session_id, ["pm_stakeholder"], f"PRD v{version} is ready for your approval.")
    return int(cursor.lastrowid)


# ------------------------------------------------------------------ the agent
class PMAgent:
    def __init__(self, conn: sqlite3.Connection, llm: LLMClient) -> None:
        self.conn = conn
        self.llm = llm

    def run(self, session_id: int) -> AgentResult:
        """In PM_DRAFTING with no PRD yet: draft v1 and ask for approval."""
        state = fsm.current_state(self.conn, session_id)
        if state != "PM_DRAFTING" or latest_prd(self.conn, session_id):
            return AgentResult(state, f"Nothing for the PM agent to draft in state {state}.")
        messages = memory.get_messages(self.conn, session_id)
        transcript = "\n".join(f"{m['role']}: {m['content']}" for m in messages)
        facts = memory.facts_as_text(memory.get_facts(self.conn, session_id))
        user = f"CONVERSATION:\n{transcript}\n\nCONFIRMED FACTS:\n{facts}"
        try:
            prd: PRD = self.llm.chat([{"role": "system", "content": DRAFT_PROMPT}, {"role": "user", "content": user}],
                                     schema=PRD, session_id=session_id).parsed
        except LLMError as error:
            audit.log_event(self.conn, "agent_paused", actor=ACTOR, session_id=session_id,
                            payload={"error": str(error)[:300]})
            return AgentResult(state, "The PRD draft is paused: the AI model is unavailable. Nothing was lost.",
                               paused=True)
        owner = requester_role(self.conn, session_id)
        for item in prd.requirements:
            self.conn.execute("INSERT INTO prd_items (session_id, item_key, text, status, source_user, version_added) "
                              "VALUES (?, ?, ?, 'proposed', ?, 1)", (session_id, item.key, item.text, owner))
        version = _save_version(self.conn, session_id, prd.model_dump(), ACTOR, "first draft")
        approval_id = _request_approval(self.conn, session_id, version, ACTOR)
        fsm.transition(self.conn, session_id, "AWAITING_APPROVAL", ACTOR, f"PRD v{version} awaits pm_stakeholder")
        message = (f"I drafted **PRD v{version}: {prd.title}** with {len(prd.requirements)} requirements, "
                   f"{len(prd.kpis)} KPIs and {len(prd.open_questions)} open questions. It is waiting for a "
                   f"pm_stakeholder's approval (#{approval_id}).")
        return AgentResult("AWAITING_APPROVAL", message, prd.model_dump(), approval_id=approval_id)

    def add_requirement(self, session_id: int, user: User, text: str) -> AgentResult:
        """A stakeholder adds a requirement. A contradiction of an AGREED item is never overwritten."""
        state = fsm.current_state(self.conn, session_id)
        latest = latest_prd(self.conn, session_id)
        if latest is None or state not in ("AWAITING_APPROVAL", "TICKET_OPEN", "PM_DRAFTING"):
            return AgentResult(state, f"Requirements cannot be added in state {state}.")
        items = current_items(self.conn, session_id)
        listing = "\n".join(f"{i['item_key']} [{i['status']}]: {i['text']}" for i in items)
        check: ConflictCheck = self.llm.chat(
            [{"role": "system", "content": CONFLICT_PROMPT},
             {"role": "user", "content": f"EXISTING REQUIREMENTS:\n{listing}\n\nNEW REQUIREMENT from {user.role}: {text}"}],
            schema=ConflictCheck, session_id=session_id).parsed
        agreed = {i["item_key"]: i for i in items if i["status"] == "agreed"}
        if state != "PM_DRAFTING":
            fsm.transition(self.conn, session_id, "PM_DRAFTING", user.username, "new requirement received")

        if check.conflicts_with in agreed:      # code check: only a real, AGREED key counts as a conflict
            existing = agreed[check.conflicts_with]
            self.conn.execute("UPDATE prd_items SET status = 'disputed' WHERE id = ?", (existing["id"],))
            cursor = self.conn.execute(
                "INSERT INTO prd_conflicts (session_id, item_key, existing_text, existing_source, new_text, new_source) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, existing["item_key"], existing["text"], existing["source_user"], text, user.username))
            fsm.transition(self.conn, session_id, "CONFLICT_REVIEW", ACTOR, f"conflicts with agreed {existing['item_key']}")
            audit.log_event(self.conn, "prd_conflict_detected", actor=ACTOR, session_id=session_id,
                            payload={"item": existing["item_key"], "explanation": check.explanation})
            notify(self.conn, session_id, ["pm_stakeholder", "admin"],
                   f"PRD conflict #{cursor.lastrowid} on {existing['item_key']}: needs a decision.")
            return AgentResult("CONFLICT_REVIEW",
                               f"This contradicts agreed requirement {existing['item_key']} (\"{existing['text']}\"). "
                               f"I did not overwrite it: conflict #{cursor.lastrowid} is waiting for a pm_stakeholder "
                               f"decision. {check.explanation}")

        version = latest[0] + 1
        self.conn.execute("INSERT INTO prd_items (session_id, item_key, text, status, source_user, version_added) "
                          "VALUES (?, ?, ?, 'proposed', ?, ?)",
                          (session_id, check.new_requirement.key, text, user.username, version))
        saved = _save_version(self.conn, session_id, _content_with_items(self.conn, session_id, latest[1]),
                              user.username, f"added {check.new_requirement.key} from {user.username}")
        approval_id = _request_approval(self.conn, session_id, saved, ACTOR)
        fsm.transition(self.conn, session_id, "AWAITING_APPROVAL", ACTOR, f"PRD v{saved} awaits approval")
        return AgentResult("AWAITING_APPROVAL", f"Added {check.new_requirement.key} as PRD v{saved}; waiting for "
                                                f"approval (#{approval_id}).", approval_id=approval_id)


# ------------------------------------------------------------------ human decisions
def approve_prd(conn: sqlite3.Connection, user: User, approval_id: int) -> AgentResult:
    row = conn.execute("SELECT * FROM approvals WHERE id = ? AND kind = 'prd' AND status = 'pending'",
                       (approval_id,)).fetchone()
    if row is None:
        raise ValueError(f"approval #{approval_id} is not a pending PRD approval")
    session_id = row["session_id"]
    require_permission(conn, user, "approve_prd", session_id)
    conn.execute("UPDATE approvals SET status = 'approved', decided_by = ?, "
                 "decided_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?", (user.username, approval_id))
    conn.execute("UPDATE prd_items SET status = 'agreed' WHERE session_id = ? AND status = 'proposed'", (session_id,))
    audit.log_event(conn, "prd_approved", actor=user.username, session_id=session_id, payload={"approval_id": approval_id})
    tickets = []
    if conn.execute("SELECT COUNT(*) FROM tickets WHERE session_id = ?", (session_id,)).fetchone()[0] == 0:
        for item in current_items(conn, session_id)[:3]:
            tickets.append(open_ticket(conn, session_id, "feature", f"{item['item_key']}: {item['text']}",
                                       "engineer", user.username, "from the approved PRD"))
    fsm.transition(conn, session_id, "TICKET_OPEN", user.username, f"PRD approved (#{approval_id})")
    notify(conn, session_id, [requester_role(conn, session_id), "engineer"], f"PRD approved; tickets {tickets}")
    return AgentResult("TICKET_OPEN", f"PRD approved; requirements agreed; tickets {tickets or 'already open'}.")


def resolve_conflict(conn: sqlite3.Connection, user: User, conflict_id: int,
                     choice: Literal["keep_existing", "take_new", "merge"], merged_text: str = "") -> AgentResult:
    conflict = conn.execute("SELECT * FROM prd_conflicts WHERE id = ? AND status = 'open'", (conflict_id,)).fetchone()
    if conflict is None:
        raise ValueError(f"conflict #{conflict_id} is not open")
    session_id = conflict["session_id"]
    require_permission(conn, user, "resolve_prd_conflict", session_id)
    if choice == "merge" and not merged_text.strip():
        raise ValueError("a merge needs the merged text")
    latest = latest_prd(conn, session_id)
    assert latest is not None
    version = latest[0] + 1
    disputed = conn.execute("SELECT id FROM prd_items WHERE session_id = ? AND item_key = ? AND status = 'disputed'",
                            (session_id, conflict["item_key"])).fetchone()
    if choice == "keep_existing":
        conn.execute("UPDATE prd_items SET status = 'agreed' WHERE id = ?", (disputed["id"],))
        # the rejected position is still kept in history
        conn.execute("INSERT INTO prd_items (session_id, item_key, text, status, source_user, version_added) "
                     "VALUES (?, ?, ?, 'superseded', ?, ?)",
                     (session_id, conflict["item_key"], conflict["new_text"], conflict["new_source"], version))
    else:
        text = conflict["new_text"] if choice == "take_new" else merged_text
        conn.execute("UPDATE prd_items SET status = 'superseded' WHERE id = ?", (disputed["id"],))
        conn.execute("INSERT INTO prd_items (session_id, item_key, text, status, source_user, version_added) "
                     "VALUES (?, ?, ?, 'proposed', ?, ?)", (session_id, conflict["item_key"], text, user.username, version))
    resolution = f"{choice}" + (f": {merged_text}" if choice == "merge" else "")
    conn.execute("UPDATE prd_conflicts SET status = 'resolved', resolution = ?, resolved_by = ? WHERE id = ?",
                 (resolution, user.username, conflict_id))
    saved = _save_version(conn, session_id, _content_with_items(conn, session_id, latest[1]), user.username,
                          f"conflict #{conflict_id} on {conflict['item_key']} resolved: {choice}")
    fsm.transition(conn, session_id, "PM_DRAFTING", user.username, f"conflict #{conflict_id} resolved")
    approval_id = _request_approval(conn, session_id, saved, user.username)
    fsm.transition(conn, session_id, "AWAITING_APPROVAL", user.username, f"PRD v{saved} awaits approval")
    return AgentResult("AWAITING_APPROVAL", f"Conflict resolved ({choice}); PRD v{saved} awaits approval "
                                            f"(#{approval_id}).", approval_id=approval_id)
