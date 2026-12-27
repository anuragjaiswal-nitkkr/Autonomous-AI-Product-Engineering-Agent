"""GET /health: is the API up, can it reach its database, which LLM mode is it in. No login, no secrets."""

import sqlite3

from fastapi import APIRouter

from backend.api.dependencies import Svc
from backend.api.schemas import HealthOut
from backend.core import db

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthOut)
def health(services: Svc) -> HealthOut:
    try:
        conn = db.connect(services.settings.app_db_path)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        database = "ok"
    except sqlite3.Error:
        database = "error"
    live = services.llm_mode == "live"
    return HealthOut(status="ok", database=database, llm_mode=services.llm_mode,
                     model=services.settings.groq_model if live else None)
