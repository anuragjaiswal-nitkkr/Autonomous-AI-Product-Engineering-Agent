"""Loads the application's JSON configuration."""

import json
from pathlib import Path
from typing import Any

from sandbox_app.paths import CONFIG_PATH


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Read config.json and return it as a plain dictionary."""
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)
