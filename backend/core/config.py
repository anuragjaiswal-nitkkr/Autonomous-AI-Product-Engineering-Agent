"""Application settings, loaded from environment variables and the project's .env file.

Every field has a safe default, so the app and all tests run even when GROQ_API_KEY is missing.
Secrets are typed as SecretStr so they never appear in logs or repr() output.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]
RUNTIME_DIR: Path = PROJECT_ROOT / "runtime"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- LLM (Groq) ---
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_model: str = "openai/gpt-oss-20b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2            # retries per model, after the first attempt
    llm_backoff_base_seconds: float = 1.0
    llm_cache_enabled: bool = True

    # --- Auth ---
    jwt_secret: SecretStr = SecretStr("dev-only-insecure-secret-change-me")
    jwt_algorithm: str = "HS256"
    jwt_expiry_minutes: int = 60
    password_hash_iterations: int = 600_000  # OWASP guidance for PBKDF2-HMAC-SHA256

    # --- Storage ---
    app_db_path: Path = RUNTIME_DIR / "app.db"
    rag_index_dir: Path = RUNTIME_DIR / "rag_index"
    knowledge_dir: Path = PROJECT_ROOT / "knowledge"

    # --- RAG ---
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    reranker_model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    reranker_enabled: bool = False

    # --- Bug agent (Stage 4) ---
    workspaces_dir: Path = RUNTIME_DIR / "workspaces"
    agent_max_steps: int = 12                   # tool calls per investigation round
    agent_max_tokens_per_session: int = 150_000  # all LLM tokens (in + out) for one session
    agent_max_patch_attempts: int = 2
    agent_tool_output_chars: int = 3000         # tool output shown to the LLM is cut to this size
    sandbox_test_timeout_seconds: int = 180
    github_pr_enabled: bool = False             # real GitHub PRs via `gh`: OFF (approvals table only)

    # --- HTTP API (v2) ---
    # auto   = live Groq if GROQ_API_KEY is set; otherwise LLM turns are refused with 503 (never a silent replay)
    # live   = live Groq (503 if there is no key)
    # replay = replays the recorded demo-scenario answers (FakeLLM); shown in /health and every turn result
    api_llm_mode: Literal["auto", "live", "replay"] = "auto"

    # --- Streamlit UI (v2 Stage 2) ---
    # direct = the UI runs the agent in its own process (no API needed; runtime/demo/demo.db)
    # api    = every action goes through the FastAPI server at api_base_url (JWT login, polled turns)
    ui_mode: Literal["direct", "api"] = "direct"
    api_base_url: str = "http://127.0.0.1:8000"
    ui_turn_timeout_seconds: float = 300.0   # api mode: stop polling after this (the turn keeps running)
    # true = public website demo: recorded answers only (no live option, no key used), separate data for every
    # visitor (ui/demo.py). It always runs in the UI process, whatever ui_mode says.
    public_demo: bool = False

    # --- Guardrails / faults ---
    max_input_chars: int = 4000
    faults: str = ""  # e.g. "llm_timeout,db_error:2"  (see backend/core/faults.py)

    @property
    def has_groq_key(self) -> bool:
        return self.groq_api_key is not None and self.groq_api_key.get_secret_value().strip() != ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The process-wide settings object (tests build their own Settings instead)."""
    return Settings()
