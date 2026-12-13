"""The bug agent's tools, all behind one registry (see base.py for what every call goes through)."""

from backend.agents.tools.approvals import APPROVAL_TOOLS
from backend.agents.tools.base import SuiteRun, Tool, ToolCall, ToolContext, ToolRegistry, ToolRejected
from backend.agents.tools.investigate import INVESTIGATION_TOOLS
from backend.agents.tools.patching import PATCH_TOOLS, FileEdit

# Tools the LLM may pick during investigation (read-only). The FSM allows a little more in INVESTIGATING
# (propose_config_change), but that one is called by the agent's code after a verified conclusion.
LLM_INVESTIGATION_TOOLS: set[str] = {tool.name for tool in INVESTIGATION_TOOLS} | {"run_sandbox_tests"}


def build_registry() -> ToolRegistry:
    return ToolRegistry([*INVESTIGATION_TOOLS, *PATCH_TOOLS, *APPROVAL_TOOLS])


__all__ = ["FileEdit", "LLM_INVESTIGATION_TOOLS", "SuiteRun", "Tool", "ToolCall", "ToolContext",
           "ToolRegistry", "ToolRejected", "build_registry"]
