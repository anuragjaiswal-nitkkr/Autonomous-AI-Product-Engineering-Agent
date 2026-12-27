"""ui/app.py really starts in api mode (Streamlit's AppTest runs the script), and api mode loads no
orchestrator, agent, API or database code. Run in a separate Python process, so modules imported by other
tests cannot hide an import made by the app.

API_BASE_URL points at a closed port on this machine (127.0.0.1:9), so the app must show the
"API is not running" message (no internet is used)."""

import json
import os
import subprocess
import sys

from backend.core.config import PROJECT_ROOT

SCRIPT = """
import json, sys
from streamlit.testing.v1 import AppTest
app = AppTest.from_file("ui/app.py", default_timeout=60).run()
loaded = sorted(m for m in sys.modules if m.startswith(
    ("backend.engine", "backend.agents", "backend.api", "backend.core.db", "backend.core.rag")))
print(json.dumps({"errors": [e.value for e in app.error], "exceptions": [str(e.value) for e in app.exception],
                  "loaded": loaded}))
"""


def test_api_mode_starts_shows_api_down_and_loads_no_backend_logic():
    env = {**os.environ, "UI_MODE": "api", "API_BASE_URL": "http://127.0.0.1:9", "PYTHONIOENCODING": "utf-8"}
    run = subprocess.run([sys.executable, "-c", SCRIPT], cwd=PROJECT_ROOT, env=env, capture_output=True,
                         text=True, encoding="utf-8", timeout=180)
    assert run.returncode == 0, run.stderr[-2000:]
    report = json.loads(run.stdout.strip().splitlines()[-1])

    assert report["exceptions"] == []
    assert len(report["errors"]) == 1 and report["errors"][0].startswith("The API is not running")
    assert "uvicorn backend.api.main:app" in report["errors"][0]
    assert report["loaded"] == []          # no orchestrator, agents, API routes, database or RAG code
