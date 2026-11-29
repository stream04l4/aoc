"""Unit tests: bounded output protection for goal/plan candidates (goal-plan-output-guard).

Covers: empty content, truncation, over-length, malformed JSON, missing required
fields, valid pass-through, short-conclusion shortening, the disable switch, and
CognitionBrain integration on BrainSchemaError (deterministic stub gateway, no network).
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
    GUARD_FAIL_CLOSED,
    GoalProposal,
)
from app.cognition.preflight import (
    CONSERVATIVE_GOAL_TITLE,
    CONSERVATIVE_PLAN_OBJECTIVE,
    GUARD_DISABLED,
    GoalPlanOutputGuardConfig,
    detect_json_truncation,
    extract_candidate_json,
    guard_candidate_output,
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


VALID_GOAL_JSON = (
    '{"title": "研究认知架构", "description": "阅读 cognition 模块并输出简短笔记。", "drive_type": "curiosity"}'
)
VALID_PLAN_JSON = (
    '{"goal_title": "研究认知架构", "objective": "只读阅读 cognition 模块并输出简短结论", '
    '"description": "L0 只读", "execution_mode": "brain_research"}'
)


# --- empty content -----------------------------------------------------------

def test_empty_goal_content_falls_back_to_conservative_short_goal():
    for raw in ("", "   "):
        result = protect_goal_output(raw, drive_type="curiosity")
        assert result.title == CONSERVATIVE_GOAL_TITLE
        assert result.should_act is True
        assert result.drive_type == "curiosity"
        assert result.output_guard == "EMPTY_OUTPUT"


def test_none_goal_content_falls_back_without_raising():
    result = protect_goal_output(None, drive_type="reproduction")  # type: ignore[arg-type]
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.drive_type == "reproduction"


def test_empty_plan_content_falls_back_to_conservative_short_plan():
    result = protect_plan_output("")
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.permission_level == PermissionLevel.L0.value
    assert result.execution_mode == "brain_research"
    assert result.assigned_agent == "brain_research"
    assert result.output_guard == "EMPTY_OUTPUT"
    assert result.timeout_seconds <= 240


# --- truncation ---------------------------------------------------------------

def test_truncated_goal_json_repaired_safely():
    truncated = '{"title": "研究 AOC 认知架构", "description": "深入分析 goal/plan 生成链路的确定性'
    assert guard_candidate_output(truncated, kind="goal").reason_code == "TRUNCATED"
    result = protect_goal_output(truncated, drive_type="reproduction")
    # Safe structural repair: unterminated candidate is closed and original content preserved
    assert result.title == "研究 AOC 认知架构"
    assert result.description == "深入分析 goal/plan 生成链路的确定性"
    assert result.output_guard == "REPAIRED"
    assert result.drive_type == "reproduction"


def test_unrepairable_truncated_goal_json_falls_back():
    truncated = '{"title": '  # no complete top-level member: cannot be safely repaired
    assert guard_candidate_output(truncated, kind="goal").reason_code == "TRUNCATED"
    result = protect_goal_output(truncated, drive_type="reproduction")
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "TRUNCATED"
    assert result.drive_type == "reproduction"


def test_truncated_plan_json_falls_back():
    truncated = '{"goal_title": "t", "objective": "只读观察", "verification": [{"kind": "non_empty_out'
    assert guard_candidate_output(truncated, kind="plan").reason_code == "TRUNCATED"
    result = protect_plan_output(truncated)
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.execution_mode == "brain_research"


def test_detect_json_truncation_heuristics():
    assert detect_json_truncation('{"a": 1}') is False
    assert detect_json_truncation('{"a": [1, 2]}') is False
    assert detect_json_truncation('{"a": 1') is True
    assert detect_json_truncation('{"a": "unterminated') is True
    assert detect_json_truncation('{"a": 1,}') is True
    assert detect_json_truncation('{"a": 1}}') is True


# --- over-length ---------------------------------------------------------------

def test_over_length_goal_falls_back():
    raw = '{"title": "超长目标", "description": "' + "读" * 5000 + '"}'
    assert guard_candidate_output(raw, kind="goal").reason_code == "OVER_LENGTH"
    result = protect_goal_output(raw)
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"


def test_over_length_goal_model_falls_back():
    goal = GoalProposal(title="超长目标", description="读" * 5000, drive_type="curiosity")
    result = protect_goal_output(goal)
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"


# --- malformed JSON -------------------------------------------------------------

def test_malformed_json_goal_falls_back():
    for raw in ('{"title": "x" "description": "y"}', "this is not json at all"):
        verdict = guard_candidate_output(raw, kind="goal")
        assert verdict.ok is False
        assert verdict.reason_code in {"MALFORMED_JSON", "TRUNCATED"}
        result = protect_goal_output(raw)
        assert result.title == CONSERVATIVE_GOAL_TITLE


def test_missing_required_field_falls_back():
    raw = '{"title": "只有标题", "drive_type": "curiosity"}'
    verdict = guard_candidate_output(raw, kind="goal")
    assert verdict.reason_code == "MISSING_REQUIRED_FIELD"
    assert any("description" in note for note in verdict.notes)
    result = protect_goal_output(raw)
    assert result.title == CONSERVATIVE_GOAL_TITLE


def test_missing_plan_required_field_falls_back():
    raw = '{"goal_title": "只有标题"}'
    verdict = guard_candidate_output(raw, kind="plan")
    assert verdict.reason_code == "MISSING_REQUIRED_FIELD"
    result = protect_plan_output(raw)
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE


# --- valid samples pass through -------------------------------------------------

def test_valid_goal_json_passes_through():
    result = protect_goal_output(VALID_GOAL_JSON, drive_type="curiosity")
    assert isinstance(result, GoalProposal)
    assert result.title == "研究认知架构"
    assert result.description == "阅读 cognition 模块并输出简短笔记。"
    assert result.drive_type == "curiosity"
    assert result.output_guard == ""


def test_valid_goal_dict_passes_through():
    result = protect_goal_output({"title": "目标甲", "description": "描述甲"}, drive_type="curiosity")
    assert isinstance(result, GoalProposal)
    assert result.title == "目标甲"


def test_valid_plan_json_passes_through():
    result = protect_plan_output(VALID_PLAN_JSON, goal_title="研究认知架构")
    assert isinstance(result, ActionPlan)
    assert result.objective == "只读阅读 cognition 模块并输出简短结论"
    assert result.execution_mode == "brain_research"
    assert result.output_guard == ""


def test_fenced_json_candidate_is_extracted():
    raw = '```json\n{"title": "围栏目标", "description": "带 markdown 围栏的候选。"}\n```'
    result = protect_goal_output(raw, drive_type="curiosity")
    assert result.title == "围栏目标"
    assert extract_candidate_json(raw) is not None


# --- short-conclusion preference --------------------------------------------------

def test_long_description_is_shortened_for_short_conclusion():
    long_desc = "这是一个" * 150  # 600 chars > 480 soft cap
    goal = GoalProposal(title="简短标题", description=long_desc, drive_type="curiosity")
    result = protect_goal_output(goal)
    assert len(result.description) <= 480
    assert result.description.startswith("这是一个")
    assert result.output_guard == "SHORTENED"
    assert result.title == "简短标题"


def test_long_title_is_shortened():
    goal = GoalProposal(title="长" * 200, description="正常描述", drive_type="curiosity")
    result = protect_goal_output(goal)
    assert len(result.title) <= 120
    assert result.output_guard == "SHORTENED"


def test_long_plan_objective_is_shortened():
    plan = ActionPlan(
        goal_title="计划",
        objective="目标" * 150,  # 300 chars > 120 soft cap
        description="描述",
    )
    result = protect_plan_output(plan)
    assert len(result.objective) <= 120
    assert result.output_guard == "SHORTENED"


# --- disable switch -----------------------------------------------------------------

def test_guard_disabled_switch_bypasses_protection():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(enabled=False))
    huge = GoalProposal(title="超长目标", description="读" * 5000, drive_type="curiosity")
    result = protect_goal_output(huge)
    assert result.title == "超长目标"
    assert result.description == huge.description  # passes through unbounded

    plan_result = protect_plan_output("not json at all")
    assert plan_result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert plan_result.output_guard == GUARD_DISABLED


# --- CognitionBrain integration (stub gateway, no network) ----------------------------

class _StubGateway(LLMGatewayInterface):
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
            return GoalProposal(title="超长", description="读" * 5000, drive_type="curiosity")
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


async def test_brain_generate_goal_falls_back_on_schema_error():
    brain = CognitionBrain(_StubGateway("schema_error"))
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.drive_type == "curiosity"
    assert "LLM_SCHEMA_RETRY_EXHAUSTED" in result.rationale


async def test_brain_generate_goal_falls_back_on_oversized_output():
    brain = CognitionBrain(_StubGateway("oversized_goal"))
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"


async def test_brain_generate_goal_passes_valid_output():
    brain = CognitionBrain(_StubGateway("valid_goal"))
    result = await brain.generate_goal(_make_context())
    assert result.title == "正常目标"
    assert result.output_guard == ""


async def test_brain_plan_falls_back_on_schema_error():
    brain = CognitionBrain(_StubGateway("schema_error"))
    result = await brain.plan(_make_context())
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.goal_title == "正常目标"  # carried over from context.goal
    assert result.execution_mode == "brain_research"
    assert result.permission_level == PermissionLevel.L0.value


# --- d1a982e099: explicit empty / truncated JSON rejection (fail-closed dispatch) ---

def test_empty_json_rejected_never_dispatched():
    for raw in ("", "   ", "{}"):
        goal_result = protect_goal_output(raw, drive_type="curiosity")
        assert goal_result.output_guard in {"EMPTY_OUTPUT", "MISSING_REQUIRED_FIELD"}
        assert goal_result.title == CONSERVATIVE_GOAL_TITLE

        plan_result = protect_plan_output(raw)
        assert plan_result.output_guard in {"EMPTY_OUTPUT", "MISSING_REQUIRED_FIELD"}
        assert plan_result.objective == CONSERVATIVE_PLAN_OBJECTIVE
        assert plan_result.execution_mode == "brain_research"
        assert plan_result.assigned_agent == "brain_research"
        assert plan_result.permission_level == PermissionLevel.L0.value
        assert plan_result.timeout_seconds <= 240


def test_truncated_json_rejected_never_dispatched():
    truncated_goal = '{"title": '  # no complete member: cannot be safely repaired
    goal_result = protect_goal_output(truncated_goal, drive_type="reproduction")
    assert goal_result.output_guard == "TRUNCATED"
    assert goal_result.title == CONSERVATIVE_GOAL_TITLE

    truncated_plan = (
        '{"goal_title": "t", "objective": "只读观察", "verification": [{"kind": "non_empty_out'
    )
    plan_result = protect_plan_output(truncated_plan, goal_title="t")
    assert plan_result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert plan_result.execution_mode == "brain_research"
    assert plan_result.permission_level == PermissionLevel.L0.value


class _PersistentFailGateway(_StubGateway):
    """Always raises BrainSchemaError; counts gateway calls to prove fail-closed skips the LLM."""

    def __init__(self) -> None:
        super().__init__("schema_error")
        self.calls = 0

    async def complete_structured(
        self,
        operation: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_cls: type,
        **kwargs: Any,
    ):
        self.calls += 1
        raise BrainSchemaError("simulated persistent schema failure")


class _FlakyGateway(LLMGatewayInterface):
    """Fails the first two structured calls, then returns a valid goal (counter reset)."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete_structured(
        self,
        operation: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_cls: type,
        **kwargs: Any,
    ):
        self.calls += 1
        if self.calls <= 2:
            raise BrainSchemaError("simulated transient schema failure")
        return GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity")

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


async def test_goal_generation_failure_counter_fails_closed_without_llm_call():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_consecutive_failures=2))
    gateway = _PersistentFailGateway()
    brain = CognitionBrain(gateway)

    first = await brain.generate_goal(_make_context())
    assert first.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert first.output_guard_report.consecutive_failures == 1
    assert gateway.calls == 2  # initial attempt + 1 bounded degraded retry

    second = await brain.generate_goal(_make_context())
    assert second.output_guard_report.consecutive_failures == 2
    assert gateway.calls == 4

    third = await brain.generate_goal(_make_context())
    assert third.output_guard == GUARD_FAIL_CLOSED
    assert third.title == CONSERVATIVE_GOAL_TITLE
    assert third.output_guard_report.consecutive_failures == 2
    assert gateway.calls == 4, "fail-closed generation must not call the LLM at all"

    fourth = await brain.generate_goal(_make_context())
    assert gateway.calls == 6, "self-clearing circuit: bounded probing resumes after the fail-closed round"


async def test_goal_generation_failure_counter_resets_on_clean_output():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_consecutive_failures=2))
    gateway = _FlakyGateway()
    brain = CognitionBrain(gateway)

    first = await brain.generate_goal(_make_context())
    assert first.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert first.output_guard_report.consecutive_failures == 1
    assert gateway.calls == 2

    second = await brain.generate_goal(_make_context())
    assert second.title == "正常目标"
    assert second.output_guard_report.consecutive_failures == 0
    assert second.output_guard_report.verdict in ("", "OK")
