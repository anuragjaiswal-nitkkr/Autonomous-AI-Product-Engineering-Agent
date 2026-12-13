"""Bug agent prompts: plain Markdown files next to this module."""

from pathlib import Path
from string import Template

PROMPTS_DIR = Path(__file__).resolve().parent


def load_prompt(name: str, **values: str) -> str:
    return Template((PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")).safe_substitute(**values)
