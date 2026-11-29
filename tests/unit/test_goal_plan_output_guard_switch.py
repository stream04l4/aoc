"""Focused unit tests: switchable bounded output-protection path for goal/plan generation.

Covers the four required behaviors on CognitionBrain (deterministic stub gateway,
no network) plus the guard contract in app.cognition.interfaces:
  1. empty content              -> minimal structured conservative fallback
  2. truncated structured output -> conservative fallback (TRUNCATED verdict)
  3. long output                -> hard-cap fallback / soft-cap short conclusion
  4. fallback switch off        -> original (pre-V5.5) generation path restored
"""

from __future__ import annotations

from typing import Any

import pytest

from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainSchemaError,
    CognitiveContext,
    GoalPlanOutputGuardConfig,
    GoalProposal,
)
from app.cognition.preflight import (
    CONSERVATIVE_GOAL_TITLE,
    CONSERVATIVE_PLAN_OBJECTIVE,
    GoalPlanOutputGuardConfig as PreflightGuardConfig,  # backward-compat re-export
    protect_goal_output,
    protect_plan_output,
    reset_goal_plan_guard_config,
    set_goal_plan_guard_config,
)
from app.core.enums import PermissionLevel
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation


@pytest.fixture(autouse=True)
def _reset_guard_config():
    reset_goal_plan_guard_config()
    yield
    reset_goal_plan_guard_config()


class _StubGateway(LLMGatewayInterface):
    """Deterministic in-memory gateway standing in for the LLM adapter."""

    def __init__(self, behavior: str) -> None:
        self.behavior = behavior

    async def complete_structured(
        self,
        operation: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_cls: type,
        *,
        cycle_id=None,
        task_id=None,
        emergency: bool = False,
    ):
        if self.behavior == "schema_error":
            raise BrainSchemaError("simulated: LLM output failed schema validation after retries")
        if self.behavior == "oversized_goal" and schema_cls is GoalProposal:
            return GoalProposal(title="超长目标", description="读" * 5000, drive_type="curiosity")
        if self.behavior == "soft_long_goal" and schema_cls is GoalProposal:
            return GoalProposal(title="简短标题", description="这是一个" * 150, drive_type="curiosity")
        if self.behavior == "oversized_plan":
            return ActionPlan(goal_title="超长计划", objective="目标" * 3500, description="只读计划")
        if self.behavior == "valid_goal" and schema_cls is GoalProposal:
            return GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity")
        if self.behavior == "valid_plan":
            return ActionPlan(goal_title="正常目标", objective="正常计划目标", description="只读计划")
        raise AssertionError(f"unexpected behavior: {self.behavior}")

    async def health_check(self) -> dict[str, Any]:
        return {"available": True, "latency_ms": 0.0, "status_code": 200}

    async def record_external_usage(
        self,
        source: str,
        total_tokens: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        seconds: float = 0.0,
        cycle_id=None,
        task_id=None,
        details: dict[str, Any] | None = None,
    ) -> None:
        return None


def _make_context() -> CognitiveContext:
    return CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="curiosity", priority_score=1.0, reason="test"),
        goal=GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity"),
    )


# --- 1. empty content ---------------------------------------------------------

def test_empty_raw_content_falls_back_to_minimal_structured_goal():
    for raw in ("", "   "):
        result = protect_goal_output(raw, drive_type="curiosity")
        assert result.title == CONSERVATIVE_GOAL_TITLE
        assert result.should_act is True
        assert result.drive_type == "curiosity"
        assert result.output_guard == "EMPTY_OUTPUT"


def test_empty_raw_content_falls_back_to_minimal_structured_plan():
    result = protect_plan_output("   ")
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.execution_mode == "brain_research"
    assert result.assigned_agent == "brain_research"
    assert result.permission_level == PermissionLevel.L0.value


async def test_brain_generate_goal_empty_llm_output_falls_back():
    # An empty/unparseable LLM stream surfaces as BrainSchemaError from the gateway.
    brain = CognitionBrain(_StubGateway("schema_error"))
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.drive_type == "curiosity"
    assert "LLM_SCHEMA_RETRY_EXHAUSTED" in result.rationale


async def test_brain_plan_empty_llm_output_falls_back():
    brain = CognitionBrain(_StubGateway("schema_error"))
    result = await brain.plan(_make_context())
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.goal_title == "正常目标"
    assert result.permission_level == PermissionLevel.L0.value


# --- 2. truncated structured output --------------------------------------------

def test_truncated_structured_goal_output_repaired_safely():
    truncated = '{"title": "研究 AOC 认知架构", "description": "深入分析 goal/plan 生成链路的确定性'
    result = protect_goal_output(truncated, drive_type="reproduction")
    # Safe structural repair closes the unterminated candidate and preserves content
    assert result.title == "研究 AOC 认知架构"
    assert result.description == "深入分析 goal/plan 生成链路的确定性"
    assert result.output_guard == "REPAIRED"
    assert result.drive_type == "reproduction"


def test_truncated_structured_plan_output_falls_back():
    truncated = '{"goal_title": "t", "objective": "只读观察", "verification": [{"kind": "non_empty_out'
    result = protect_plan_output(truncated)
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.output_guard == "TRUNCATED"
    assert result.execution_mode == "brain_research"


# --- 3. long output --------------------------------------------------------------

def test_long_raw_goal_output_exceeding_hard_cap_falls_back():
    raw = '{"title": "超长目标", "description": "' + "读" * 5000 + '"}'
    result = protect_goal_output(raw)
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"


async def test_brain_generate_goal_long_output_falls_back():
    brain = CognitionBrain(_StubGateway("oversized_goal"))
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"


async def test_brain_plan_long_output_falls_back():
    brain = CognitionBrain(_StubGateway("oversized_plan"))
    result = await brain.plan(_make_context())
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.output_guard == "OVER_LENGTH"


async def test_brain_generate_goal_prefers_short_conclusion_within_hard_cap():
    brain = CognitionBrain(_StubGateway("soft_long_goal"))
    result = await brain.generate_goal(_make_context())
    assert result.title == "简短标题"  # kept: candidate valid, not replaced by fallback
    assert len(result.description) <= 480  # short-conclusion preference applied
    assert result.output_guard == "SHORTENED"


# --- 4. fallback switch disabled ---------------------------------------------------

async def test_switch_disabled_restores_original_goal_path():
    brain = CognitionBrain(_StubGateway("oversized_goal"), output_guard_enabled=False)
    result = await brain.generate_goal(_make_context())
    assert result.title == "超长目标"  # no conservative fallback
    assert len(result.description) == 5000  # no length cap, no shortening
    assert result.output_guard == ""


async def test_switch_disabled_restores_original_plan_path():
    brain = CognitionBrain(_StubGateway("oversized_plan"), output_guard_enabled=False)
    result = await brain.plan(_make_context())
    assert result.objective == "目标" * 3500  # no cap, no fallback
    assert result.output_guard == ""


async def test_switch_disabled_restores_original_schema_error_propagation():
    brain = CognitionBrain(_StubGateway("schema_error"), output_guard_enabled=False)
    with pytest.raises(BrainSchemaError):
        await brain.generate_goal(_make_context())
    with pytest.raises(BrainSchemaError):
        await brain.plan(_make_context())


async def test_global_config_disabled_also_restores_original_path():
    # Feature switch defaults (output_guard_enabled=None) to the process-level config.
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(enabled=False))
    brain = CognitionBrain(_StubGateway("oversized_goal"))
    result = await brain.generate_goal(_make_context())
    assert result.title == "超长目标"
    assert result.output_guard == ""


def test_default_switch_is_safe_enabled():
    assert GoalPlanOutputGuardConfig().enabled is True
    assert CognitionBrain(_StubGateway("valid_goal")).output_guard_enabled is True


def test_guard_config_contract_lives_in_interfaces():
    # The switchable guard config is part of the cognition interface contract;
    # preflight re-exports it for backward compatibility.
    assert PreflightGuardConfig is GoalPlanOutputGuardConfig
