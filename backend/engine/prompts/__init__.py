"""Prompt instructions live in .md files next to this module so they can be read and edited easily."""

from pathlib import Path
from string import Template

PROMPTS_DIR = Path(__file__).resolve().parent


def load_prompt(name: str, **values: str) -> str:
    """Read prompts/<name>.md and fill $placeholders (Template, so JSON braces need no escaping)."""
    return Template((PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")).safe_substitute(**values)
