"""UI client fixtures: the SAME scenario code runs through DirectClient and through ApiClient.

    direct  DirectClient on its own temporary database (replay answers, fixed clock)
    api     ApiClient whose HTTP client is FastAPI's TestClient: real routes, JSON and JWTs, but no network
            (and TestClient runs the background turn before it answers, so polling ends at once)
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from backend.api.replay import ReplayLLM
from tests.api.conftest import (  # noqa: F401 - fixtures re-used from the API tests
    PASSWORDS, Api, Clock, api_rag_index_dir, api_settings, no_network, start_api)
from tests.stage2.conftest import make_settings
from ui.api_client import ApiClient
from ui.client_base import AgentClient
from ui.direct_client import DirectBackend, DirectClient


@dataclass
class Mode:
    """One UI mode: `client(username)` gives a client acting as that demo user."""
    name: str
    client: Callable[[str], AgentClient]
    api: Api | None = field(default=None, repr=False)   # api mode only: the running TestClient app
    tokens: dict[str, str] = field(default_factory=dict, repr=False)   # never printed, even in test output


@pytest.fixture
def direct_mode(tmp_path: Path, embedder, reranker, api_rag_index_dir: Path) -> Mode:
    settings = make_settings(tmp_path / "direct", workspaces_dir=tmp_path / "direct" / "workspaces",
                             rag_index_dir=api_rag_index_dir)
    settings.app_db_path.parent.mkdir(parents=True, exist_ok=True)
    backend = DirectBackend(settings, embedder, reranker, now=Clock())
    services = backend.services(offline=True)     # replay: the recorded scenario answers
    return Mode("direct", lambda username: DirectClient(services, backend.users[username]))


@pytest.fixture
def api_mode(start_api: Callable[..., Api]) -> Mode:
    api = start_api(ReplayLLM())
    mode = Mode("api", lambda username: client(username), api=api)

    def client(username: str) -> ApiClient:
        if username not in mode.tokens:            # log in through /auth/login, like the sidebar form
            login = ApiClient("http://testserver", http=api.client).login(username, PASSWORDS[username])
            mode.tokens[username] = login["access_token"]
        return ApiClient("http://testserver", username=username, token=mode.tokens[username], http=api.client)

    return mode


@pytest.fixture(params=["direct", "api"])
def mode(request: pytest.FixtureRequest) -> Mode:
    """Runs a test once per UI mode."""
    return request.getfixturevalue(f"{request.param}_mode")
