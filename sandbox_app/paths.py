"""Well-known file locations, all built with pathlib so they work on Windows and Linux."""

from pathlib import Path

PACKAGE_DIR: Path = Path(__file__).resolve().parent
PROJECT_ROOT: Path = PACKAGE_DIR.parent

CONFIG_PATH: Path = PACKAGE_DIR / "config.json"
LOG_DIR: Path = PACKAGE_DIR / "logs"

# Generated, git-ignored files (database, logs written by the CLI).
RUNTIME_DIR: Path = PROJECT_ROOT / "runtime"
DEFAULT_DB_PATH: Path = RUNTIME_DIR / "sandbox.db"
RUNTIME_LOG_DIR: Path = RUNTIME_DIR / "logs"
