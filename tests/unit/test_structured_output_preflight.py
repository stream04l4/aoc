"""Focused unit tests: feature-flagged structured-output preflight (default OFF).

Covers the text-level preflight contract in app.cognition.preflight and the
plan/goal generation wiring in app.cognition.brain:
  - flag OFF (default): preflight reports PREFLIGHT_DISABLED, is never invoked
    by the brain, and the original generation path stays completely unchanged
  - flag ON, empty content        -> minimal valid fallback structure (no raise)
  - flag ON, truncated structure  -> bounded deterministic repair (valid JSON)
  - flag ON, unrepairable garbage -> minimal valid fallback structure (valid JSON)
  - flag ON, normal structure     -> PREFLIGHT_OK with content preserved
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import app.cognition.brain as brain_module
from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainSchemaError,
    CognitiveContext,
    GoalPlanOutputGuardConfig,
    GoalProposal,
)
import app.cognition.preflight as preflight_module
from app.cognition.preflight import (
    PREFLIGHT_DISABLED,
    PREFLIGHT_FALLBACK,
    PREFLIGHT_OK,
    PREFLIGHT_REPAIRED,
    STRUCTURED_OUTPUT_PREFLIGHT_ENV,
    is_structured_output_preflight_enabled,
    minimal_fallback_structure,
    reset_goal_plan_guard_config,
    set_goal_plan_guard_config,
    structured_output_preflight,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation

FALLBACK_GOAL_TITLE = "Minimal fallback goal (structured-output preflight)"
FALLBACK_PLAN_OBJECTIVE = (
    "Minimal fallback plan: raw LLM output was empty or unrecoverable; no external action executed."
)


@pytest.fixture(autouse=True)
def _reset_preflight_state(monkeypatch):
    reset_goal_plan_guard_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, raising=False)
    yield
    reset_goal_plan_guard_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, raising=False)


def _enable(monkeypatch) -> None:
    monkeypatch.setenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, "1")
    assert is_structured_output_preflight_enabled()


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
        if self.behavior == "empty_goal" and schema_cls is GoalProposal:
            return GoalProposal(title="", description="")
        if self.behavior == "empty_plan":
            return ActionPlan(goal_title="", objective="")
        if self.behavior == "valid_goal" and schema_cls is GoalProposal:
            return GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity")
        if self.behavior == "valid_plan":
            return ActionPlan(goal_title="正常目标", objective="正常计划目标", description="只读计划")
        raise AssertionError(f"unexpected behavior: {self.behavior}")

    async def health_check(self) -> dict[str, Any]:
        return {"available": True, "latency_ms": 0.0, "status_code": 200}

    async def record_external_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


def _make_context() -> CognitiveContext:
    return CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="curiosity", priority_score=1.0, reason="test"),
        goal=GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity"),
    )


# --- flag semantics -----------------------------------------------------------

def test_flag_defaults_to_off_and_passthrough():
    assert not is_structured_output_preflight_enabled()
    raw = '{"title": "t", "description": "d"}'
    result = structured_output_preflight(raw, kind="goal")
    assert result.enabled is False
    assert result.status == PREFLIGHT_DISABLED
    assert result.json_text == raw  # untouched passthrough


def test_flag_can_be_enabled_via_env(monkeypatch):
    _enable(monkeypatch)
    assert is_structured_output_preflight_enabled()


def test_flag_can_be_enabled_via_config():
    assert not is_structured_output_preflight_enabled()
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(structured_output_preflight=True))
    assert is_structured_output_preflight_enabled()


def test_flag_config_defaults_off():
    assert GoalPlanOutputGuardConfig().structured_output_preflight is False


# --- flag ON: normal structure -------------------------------------------------

def test_normal_goal_structure_passes_ok(monkeypatch):
    _enable(monkeypatch)
    raw = '{"title": "研究 AOC 认知架构", "description": "深入分析 goal/plan 生成链路", "predicted_ig": 0.3}'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_OK
    data = json.loads(result.json_text)
    assert data["title"] == "研究 AOC 认知架构"
    assert data["description"] == "深入分析 goal/plan 生成链路"


def test_normal_fenced_plan_structure_passes_ok(monkeypatch):
    _enable(monkeypatch)
    raw = '```json\n{"goal_title": "t", "objective": "只读观察", "timeout_seconds": 120}\n```'
    result = structured_output_preflight(raw, kind="plan")
    assert result.status == PREFLIGHT_OK
    data = json.loads(result.json_text)
    assert data["objective"] == "只读观察"
    assert data["timeout_seconds"] == 120


# --- flag ON: empty content ------------------------------------------------------

@pytest.mark.parametrize("raw", ["", "   ", None])
def test_empty_content_falls_back_without_raising(monkeypatch, raw):
    _enable(monkeypatch)
    for kind in ("goal", "plan"):
        result = structured_output_preflight(raw, kind=kind)
        assert result.status == PREFLIGHT_FALLBACK
        data = json.loads(result.json_text)  # always valid JSON
        assert isinstance(data, dict) and data
        assert result.notes


def test_parseable_but_empty_fields_is_empty_content(monkeypatch):
    _enable(monkeypatch)
    result = structured_output_preflight('{"title": "", "description": "  "}', kind="goal")
    assert result.status == PREFLIGHT_FALLBACK
    data = json.loads(result.json_text)
    assert data["title"] and data["description"]
    assert data["should_act"] is False


def test_minimal_fallback_structure_is_model_valid(monkeypatch):
    _enable(monkeypatch)
    goal = minimal_fallback_structure("goal")
    plan = minimal_fallback_structure("plan")
    assert GoalProposal.model_validate(goal).title == FALLBACK_GOAL_TITLE
    assert ActionPlan.model_validate(plan).objective == FALLBACK_PLAN_OBJECTIVE


# --- flag ON: truncated / malformed structure -----------------------------------

def test_truncated_goal_string_repaired(monkeypatch):
    _enable(monkeypatch)
    raw = '{"title": "研究 AOC 认知架构", "description": "深入分析 goal/plan 生成链路的确定性'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_REPAIRED
    data = json.loads(result.json_text)
    assert data["title"] == "研究 AOC 认知架构"
    assert data["description"] == "深入分析 goal/plan 生成链路的确定性"


def test_truncated_plan_trimmed_to_last_balanced_member(monkeypatch):
    _enable(monkeypatch)
    raw = '{"goal_title": "t", "objective": "只读观察", "verification": [{"kind": "non_empty_out'
    result = structured_output_preflight(raw, kind="plan")
    assert result.status == PREFLIGHT_REPAIRED
    data = json.loads(result.json_text)
    assert data["goal_title"] == "t"
    assert data["objective"] == "只读观察"
    assert "verification" not in data  # dangling truncated member dropped


def test_truncated_fenced_json_repaired(monkeypatch):
    _enable(monkeypatch)
    raw = '```json\n{"goal_title": "t", "objective": "只读观察", "expected_output": "结'
    result = structured_output_preflight(raw, kind="plan")
    assert result.status == PREFLIGHT_REPAIRED
    data = json.loads(result.json_text)
    assert data["objective"] == "只读观察"


@pytest.mark.parametrize("raw", ["no json here", "}{}}}", '{"a":', "hello {world"])
def test_unrepairable_garbage_falls_back_to_valid_json(monkeypatch, raw):
    _enable(monkeypatch)
    for kind in ("goal", "plan"):
        result = structured_output_preflight(raw, kind=kind)
        assert result.status == PREFLIGHT_FALLBACK
        data = json.loads(result.json_text)
        assert isinstance(data, dict) and data
        if kind == "goal":
            assert data["title"] == FALLBACK_GOAL_TITLE
        else:
            assert data["objective"] == FALLBACK_PLAN_OBJECTIVE


# --- brain wiring -----------------------------------------------------------------

async def test_brain_flag_off_keeps_original_path_and_skips_preflight(monkeypatch):
    calls: list[Any] = []
    real = preflight_module.structured_output_preflight

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(brain_module, "structured_output_preflight", spy)

    brain = CognitionBrain(_StubGateway("valid_goal"))
    goal = await brain.generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert goal.output_guard == ""
    assert not calls

    brain = CognitionBrain(_StubGateway("valid_plan"))
    plan = await brain.plan(_make_context())
    assert plan.goal_title == "正常目标"
    assert plan.output_guard == ""
    assert not calls


async def test_brain_flag_on_empty_goal_content_replaced_by_minimal_fallback(monkeypatch):
    _enable(monkeypatch)
    brain = CognitionBrain(_StubGateway("empty_goal"))
    goal = await brain.generate_goal(_make_context())
    assert goal.title == FALLBACK_GOAL_TITLE
    assert goal.should_act is False
    assert goal.output_guard == PREFLIGHT_FALLBACK


async def test_brain_flag_on_exhausted_retries_plan_falls_back(monkeypatch):
    _enable(monkeypatch)
    brain = CognitionBrain(_StubGateway("schema_error"))
    plan = await brain.plan(_make_context())
    assert plan.objective == FALLBACK_PLAN_OBJECTIVE
    assert plan.should_execute is False
    assert plan.output_guard == PREFLIGHT_FALLBACK


async def test_brain_flag_on_valid_output_unchanged(monkeypatch):
    _enable(monkeypatch)
    brain = CognitionBrain(_StubGateway("valid_goal"))
    goal = await brain.generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert goal.should_act is True
    assert goal.output_guard == ""

    brain = CognitionBrain(_StubGateway("valid_plan"))
    plan = await brain.plan(_make_context())
    assert plan.objective == "正常计划目标"
    assert plan.should_execute is True
    assert plan.output_guard == ""
