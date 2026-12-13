"""Stage 5 fixtures: reuse the Stage 3 ones (FakeLLM only, no network)."""

from tests.stage3.conftest import conn, knowledge, no_network, rag_index_dir, settings, users  # noqa: F401
