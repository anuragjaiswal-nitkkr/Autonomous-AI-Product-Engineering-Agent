"""One tiny REAL Groq call, to confirm the API key and model names work.

Opt-in only (it uses the network and the real key from .env):
    .\\.venv\\Scripts\\python.exe -m pytest -m live tests/live
A normal `python -m pytest` deselects it, and it skips itself if GROQ_API_KEY is missing.
"""

from pathlib import Path

import pytest

from backend.core import db
from backend.core.config import Settings
from backend.core.llm import GroqClient

pytestmark = pytest.mark.live

SETTINGS = Settings()


@pytest.mark.skipif(not SETTINGS.has_groq_key, reason="GROQ_API_KEY not set in .env")
def test_tiny_real_groq_call(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "live.db")
    db.init_db(conn)
    client = GroqClient(SETTINGS, conn=conn)

    result = client.chat([{"role": "user", "content": "Reply with exactly the word: OK"}])

    assert "OK" in result.text.upper()
    assert result.tokens_in > 0 and result.tokens_out > 0
    assert result.model in (SETTINGS.groq_model, SETTINGS.groq_fallback_model)
    conn.close()
