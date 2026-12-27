"""What every route needs, provided with FastAPI's Depends():

  Services      the long-lived objects built once at startup (settings, RAG models, LLM provider, clock)
  get_conn      a NEW SQLite connection per request, closed after the response
  current_user  the user from the VERIFIED JWT (never from the request body)
  session view  who may read which session (see can_view_session)

It also builds the existing orchestrator and agents for one connection, exactly like the Streamlit UI
and the scenario runner do. The API adds no business logic of its own.
"""

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Protocol
from zoneinfo import ZoneInfo

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.agents.bug_agent import BugAgent
from backend.agents.pm_agent import PMAgent
from backend.api.errors import ApiError
from backend.core import audit, auth, db
from backend.core.auth import User
from backend.core.config import Settings
from backend.core.llm import GroqClient, LLMClient
from backend.core.rag.dense_index import Embedder
from backend.core.rag.reranker import Reranker
from backend.core.rbac import is_allowed
from backend.engine.knowledge import KnowledgeBase
from backend.engine.orchestrator import PM_LABELS, Orchestrator

BUSINESS_TZ = ZoneInfo("Asia/Kolkata")   # "today" for policy versions is the business date in India


# ------------------------------------------------------------------ LLM providers
class LLMProvider(Protocol):
    """Gives each turn its LLM client. `mode` is shown in /health and saved on every turn."""
    mode: str

    def client_for(self, conn: sqlite3.Connection, session_id: int, text: str) -> LLMClient: ...


class LiveLLM:
    mode = "live"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def client_for(self, conn: sqlite3.Connection, session_id: int, text: str) -> LLMClient:
        return GroqClient(self.settings, conn=conn)


def choose_llm(settings: Settings) -> LLMProvider | None:
    """replay only when asked for explicitly; otherwise live if there is a key; otherwise None (-> 503)."""
    if settings.api_llm_mode == "replay":
        from backend.api.replay import ReplayLLM   # imported only in replay mode (it uses the test scripts)
        return ReplayLLM()
    return LiveLLM(settings) if settings.has_groq_key else None


# ------------------------------------------------------------------ services built once at startup
@dataclass
class Services:
    settings: Settings
    embedder: Embedder
    reranker: Reranker
    llm: LLMProvider | None          # None = no LLM configured: LLM turns are refused with 503
    now: Callable[[], datetime]      # injected clock (main.py passes the real one, tests a fixed one)

    @property
    def llm_mode(self) -> str:
        return self.llm.mode if self.llm is not None else "unavailable"

    def today(self) -> date:
        return self.now().astimezone(BUSINESS_TZ).date()


def knowledge_for(conn: sqlite3.Connection, services: Services) -> KnowledgeBase:
    s = services.settings
    return KnowledgeBase(conn, services.embedder, s.rag_index_dir, services.reranker, s.reranker_enabled)


def build_orchestrator(conn: sqlite3.Connection, services: Services, llm: LLMClient) -> Orchestrator:
    """The same wiring as ui/app.py and evals/run_scenarios.py, for one connection."""
    knowledge = knowledge_for(conn, services)
    bug_agent = BugAgent(conn, llm, knowledge, services.settings, today=services.today)
    return Orchestrator(conn, llm, knowledge, today=services.today, max_input_chars=services.settings.max_input_chars,
                        bug_agent=bug_agent, pm_agent=PMAgent(conn, llm))


def require_llm(services: Services) -> LLMProvider:
    if services.llm is None:
        raise ApiError(503, "llm_unavailable",
                       "no LLM is configured: set GROQ_API_KEY for live mode, or start the API with "
                       "API_LLM_MODE=replay to use the recorded demo answers")
    return services.llm


# ------------------------------------------------------------------ per-request dependencies
def get_services(request: Request) -> Services:
    return request.app.state.services   # type: ignore[no-any-return]


def get_conn(services: Annotated[Services, Depends(get_services)]) -> Iterator[sqlite3.Connection]:
    conn = db.connect(services.settings.app_db_path, check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


bearer = HTTPBearer(auto_error=False, description="Paste the access_token from POST /auth/login")


def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    services: Annotated[Services, Depends(get_services)],
) -> User:
    """Signature + expiry are checked by the existing auth.verify_token (InvalidToken -> 401)."""
    if credentials is None:
        raise ApiError(401, "not_authenticated", "missing bearer token: log in with POST /auth/login")
    return auth.verify_token(credentials.credentials, services.settings, services.now())


Svc = Annotated[Services, Depends(get_services)]
Conn = Annotated[sqlite3.Connection, Depends(get_conn)]
CurrentUser = Annotated[User, Depends(current_user)]


# ------------------------------------------------------------------ who may view a session
SESSION_SQL = "SELECT s.*, u.username AS owner FROM sessions s JOIN users u ON u.id = s.user_id"


def load_session(conn: sqlite3.Connection, session_id: int) -> dict[str, Any]:
    session = db.fetch_one(conn, f"{SESSION_SQL} WHERE s.id = ?", (session_id,))
    if session is None:
        raise ApiError(404, "not_found", f"session {session_id} not found")
    return session


def can_view_session(user: User, session: dict[str, Any]) -> bool:
    """1. the owner; 2. reviewers (engineer, admin: RBAC 'view_any_session'); 3. anyone for PRD sessions
    (feature/enhancement), which are collaborative by design. Everything else is private."""
    return (session["user_id"] == user.id
            or is_allowed(user.role, "view_any_session")
            or session["classification"] in PM_LABELS)


def visible_session(conn: sqlite3.Connection, user: User, session_id: int) -> dict[str, Any]:
    session = load_session(conn, session_id)
    if not can_view_session(user, session):
        audit.log_event(conn, "permission_denied", actor=user.username, session_id=session_id,
                        payload={"role": user.role, "action": "view_session"})
        raise ApiError(403, "forbidden", f"session {session_id} belongs to another user")
    return session
