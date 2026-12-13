"""Structured outputs the bug agent asks the LLM for. Pydantic validates every one of them."""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from backend.agents.tools.patching import FileEdit

Action = Literal["patch", "config_change", "no_change_explain", "escalate"]


class EvidenceItem(BaseModel):
    step: int = Field(description="the investigation step number the evidence comes from")
    quote: str = Field(description="a short EXACT quote from that step's output")


class ConfigChangeSpec(BaseModel):
    section: str
    key: str
    new_value: Any
    justification: str


class InvestigationReport(BaseModel):
    expected_vs_actual: str
    evidence: list[EvidenceItem] = Field(default_factory=list)
    hypotheses_tried: list[str] = Field(default_factory=list)
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    is_intentional_policy: bool = False
    policy_refs: list[str] = Field(default_factory=list, description="document keys, e.g. COMP-001")
    recommended_action: Action
    config_change: ConfigChangeSpec | None = None
    user_message: str = Field(description="2-4 plain sentences for the person who reported the problem")


class NextAction(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class AgentDecision(BaseModel):
    """One ReAct step: either call a tool, or conclude with a report. Never both."""

    thought_summary: str
    next_action: NextAction | None = None
    conclusion: InvestigationReport | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> "AgentDecision":
        if (self.next_action is None) == (self.conclusion is None):
            raise ValueError("give exactly one of next_action or conclusion")
        return self


class NewTestFile(BaseModel):
    path: str = Field(description="sandbox_app/tests/test_<something>.py (must be a NEW file)")
    content: str


class PatchProposal(BaseModel):
    hypothesis: str
    wrong_assumption: str | None = Field(None, description="attempt 2+: which earlier assumption was wrong")
    edits: list[FileEdit] = Field(min_length=1)
    regression_test: NewTestFile | None = None


class FailureAnalysis(BaseModel):
    analysis: str
    conflict_type: Literal["business_rule_conflict", "unknown_root_cause", "test_expectation", "other"]
    suggested_owners: list[str] = Field(default_factory=list)
    safe_partial_edits: list[FileEdit] = Field(
        default_factory=list, description="a smaller change that is safe on its own (may be empty)")
