"""UI_MODE=direct: the screens' AgentClient inside the Streamlit process, with no HTTP server.

It calls the API's OWN route functions (backend/api/routes/*.py) as plain Python functions, with the user
picked in the sidebar instead of a JWT. So both UI modes share, not copy:
  - the session-view rule (dependencies.can_view_session) and the one RBAC permission table,
  - the 403 / 404 / 409 / 501 / 503 checks and the error texts (errors.describe_error),
  - the response shapes (the API's Pydantic models, dumped to the same JSON as over HTTP).
The one difference: work the API runs as a background task (an agent turn) runs here right away, before
the call returns, so a turn is already finished when send() returns.
"""

import sqlite3
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from fastapi import BackgroundTasks, Response
from pydantic import BaseModel, ValidationError

from backend.api.dependencies import LiveLLM, LLMProvider, Services
from backend.api.errors import describe_error
from backend.api.main import prepare_database
from backend.api.replay import ReplayLLM
from backend.api.routes import approvals, audit, prd, sessions
from backend.api.schemas import DecisionIn, MessageIn, ResolveIn, SessionCreate
from backend.core import auth, db
from backend.core.auth import User
from backend.core.config import Settings
from backend.core.rag.dense_index import Embedder
from backend.core.rag.reranker import Reranker
from ui.client_base import JSON, Progress, error_from


class DirectBackend:
    """Built ONCE per Streamlit server: settings, RAG models, the prepared database, the demo users, and one
    ReplayLLM (it remembers each session's recorded script between Streamlit reruns)."""

    def __init__(self, settings: Settings, embedder: Embedder, reranker: Reranker,
                 now: Callable[[], datetime]) -> None:
        self.settings, self.embedder, self.reranker, self.now = settings, embedder, reranker, now
        self.replay = ReplayLLM()
        prepare_database(self.services(offline=True))   # the same startup as the API (tables, users, index)
        conn = db.connect(settings.app_db_path)
        try:
            self.users = {u.username: u for u in auth.seed_demo_users(conn, settings)}
        finally:
            conn.close()

    def services(self, offline: bool, model: str | None = None) -> Services:
        """offline = recorded answers (replay); otherwise live Groq with `model` (None = no key -> 503)."""
        llm: LLMProvider | None = self.replay
        if not offline:
            live = self.settings.model_copy(update={"groq_model": model or self.settings.groq_model})
            llm = LiveLLM(live) if live.has_groq_key else None
        return Services(settings=self.settings, embedder=self.embedder, reranker=self.reranker, llm=llm,
                        now=self.now)


def _dump(value: Any) -> Any:
    """The API's response models -> the same JSON-like dicts ApiClient gets from HTTP."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_dump(item) for item in value]
    return value


class DirectClient:
    def __init__(self, services: Services, user: User) -> None:
        self.services, self.user, self.username = services, user, user.username

    def _run(self, route_call: Callable[[sqlite3.Connection, BackgroundTasks], Any]) -> Any:
        """Call one route function, like FastAPI would: a new connection, errors -> ClientError, then the
        background tasks (FastAPI runs them after the response; here they run before we return)."""
        conn = db.connect(self.services.settings.app_db_path)
        background = BackgroundTasks()
        try:
            result = _dump(route_call(conn, background))
        except ValidationError as error:            # a request model refused the input (HTTP would say 422)
            raise error_from(422, "invalid_request", "; ".join(e["msg"] for e in error.errors())) from error
        except Exception as error:
            described = describe_error(error)       # the API's own mapping: status, code, safe message
            if described is None:
                raise
            raise error_from(*described) from error
        finally:
            conn.close()
        for task in background.tasks:               # e.g. turns.run_message_turn: opens its own connection
            task.func(*task.args, **task.kwargs)
        return result

    # ------------------------------------------------------------------ server info
    def info(self) -> JSON:
        llm = self.services.llm
        return {"ui_mode": "direct", "llm_mode": self.services.llm_mode,
                "model": llm.settings.groq_model if isinstance(llm, LiveLLM) else None}

    # ------------------------------------------------------------------ sessions + turns
    def list_sessions(self) -> list[JSON]:
        return self._run(lambda conn, _: sessions.list_sessions(conn, self.user))

    def create_session(self, title: str, as_of: date | None) -> JSON:
        return self._run(lambda conn, _: sessions.create(SessionCreate(title=title[:200], as_of=as_of),
                                                         conn, self.user))

    def session(self, session_id: int) -> JSON:
        return self._run(lambda conn, _: sessions.get_session(session_id, conn, self.user))

    def send(self, session_id: int, text: str, progress: Progress | None = None) -> JSON:
        if progress:
            progress("Agent working in this process (investigation and test runs can take ~20 s)...")
        accepted = self._run(lambda conn, background: sessions.post_message(
            session_id, MessageIn(text=text), background, conn, self.user, self.services))
        return self.turn(session_id, accepted["turn_id"])     # already finished (see _run)

    def turn(self, session_id: int, turn_id: int) -> JSON:
        return self._run(lambda conn, _: sessions.get_turn(session_id, turn_id, conn, self.user))

    # ------------------------------------------------------------------ what the tabs show
    def evidence(self, session_id: int) -> JSON:
        return self._run(lambda conn, _: sessions.get_evidence(session_id, conn, self.user))

    def patches(self, session_id: int) -> JSON:
        return self._run(lambda conn, _: sessions.get_patches(session_id, conn, self.user))

    def prd(self, session_id: int) -> JSON:
        return self._run(lambda conn, _: prd.get_prd(session_id, conn, self.user))

    def approvals(self, session_id: int) -> list[JSON]:
        return self._run(lambda conn, _: approvals.list_approvals(conn, self.user, session_id=session_id))

    def audit(self, session_id: int) -> list[JSON]:
        return self._run(lambda conn, _: audit.list_audit(conn, self.user, session_id=session_id, limit=500))

    # ------------------------------------------------------------------ human decisions
    def decide(self, approval_id: int, decision: str, comment: str = "",
               progress: Progress | None = None) -> JSON:
        if progress:
            progress("Saving the decision (a rejected PR is re-investigated now)...")
        result: JSON = self._run(lambda conn, background: approvals.decide(
            approval_id, DecisionIn(decision=decision, comment=comment), Response(), background, conn,
            self.user, self.services))
        if result.get("turn"):          # the re-investigation already ran in _run
            result["turn_result"] = self.turn(result["turn"]["session_id"], result["turn"]["turn_id"])
        return result

    def resolve(self, conflict_id: int, choice: str, merged_text: str = "") -> JSON:
        return self._run(lambda conn, _: prd.resolve(conflict_id, ResolveIn(choice=choice, merged_text=merged_text),
                                                     conn, self.user))
