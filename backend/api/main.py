"""FastAPI entry point: a thin HTTP layer over the existing orchestrator, agents, RBAC and audit log.

    .\\.venv\\Scripts\\python.exe -m uvicorn backend.api.main:app --port 8000
    then open http://127.0.0.1:8000/docs  (interactive Swagger UI)

Startup (lifespan): build the long-lived services once, prepare the database (create missing tables,
safe migrations, demo users, knowledge docs), mark turns interrupted by a crash as failed, and load the
RAG index + embedding model so the first turn does not pay for it.
This module is an entry point, so it is the one place that reads the real clock.
"""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from fastapi import FastAPI  # noqa: E402

from backend.api import turns  # noqa: E402
from backend.api.dependencies import Services, choose_llm, knowledge_for  # noqa: E402
from backend.api.errors import install_error_handlers  # noqa: E402
from backend.api.routes import ROUTERS  # noqa: E402
from backend.core import auth, db  # noqa: E402
from backend.core.config import Settings, get_settings  # noqa: E402
from backend.core.rag.dense_index import Embedder  # noqa: E402
from backend.core.rag.documents import seed_knowledge  # noqa: E402
from backend.core.rag.reranker import Reranker  # noqa: E402

logger = logging.getLogger("backend.api")

DESCRIPTION = """Every endpoint except /health and /auth/login needs a JWT: call POST /auth/login, then click
**Authorize** and paste the access_token. Long agent turns run in the background: POST a message (202 +
turn_id), then poll GET /sessions/{id}/turns/{turn_id}. The LLM mode (live / replay) is shown in /health
and in every turn."""


def build_services(settings: Settings) -> Services:
    return Services(settings=settings, embedder=Embedder(settings.embedding_model),
                    reranker=Reranker(settings.reranker_model), llm=choose_llm(settings),
                    now=lambda: datetime.now(timezone.utc))   # the real clock, read only here


def prepare_database(services: Services) -> list[int]:
    """Returns the ids of turns that were marked failed because the server had stopped during them."""
    settings = services.settings
    conn = db.connect(settings.app_db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")   # readers do not wait for a running turn's writes
        db.init_db(conn)                            # new tables + safe migrations; existing data is kept
        auth.seed_demo_users(conn, settings)
        if conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0] == 0:
            seed_knowledge(conn, settings.knowledge_dir)
        interrupted = turns.fail_interrupted_turns(conn)
        knowledge_for(conn, services)               # build or load the FAISS index once, before any turn
        services.embedder.encode(["warm up"])       # load the embedding model now, not in the first turn
        return interrupted
    finally:
        conn.close()


def create_app(services: Services | None = None) -> FastAPI:
    """Tests pass their own Services (temporary database, FakeLLM, fixed clock)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.services = services or build_services(get_settings())
        interrupted = prepare_database(app.state.services)
        if interrupted:
            logger.warning("marked %d interrupted turn(s) as failed: %s", len(interrupted), interrupted)
        yield

    app = FastAPI(title="Autonomous AI Product & Engineering Agent API", version="2.1.0",
                  description=DESCRIPTION, lifespan=lifespan)
    install_error_handlers(app)
    for router in ROUTERS:
        app.include_router(router)
    return app


app = create_app()
