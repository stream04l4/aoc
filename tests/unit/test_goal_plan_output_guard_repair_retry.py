"""Unit tests: safe structural repair + bounded degraded retry for goal/plan generation.

Deterministic coverage (stub gateway, no network) for the four sample classes:
  1. empty content         -> bounded degraded retry, then conservative fallback
  2. unclosed structure    -> safe structural repair (REPAIRED) or conservative fallback
  3. overlong output       -> OVER_LENGTH fallback, NO degraded retry
  4. normal structure      -> pass-through, all report counters stay zero
Plus: report field completeness (retry_count / repair_count / degraded_retry_count),
degraded-retry budget bounds, and switch-disabled reversibility (original path kept).
"""

from __future__ import annotations

import json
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
    OutputGuardReport,
)
from app.cognition.preflight import (
    CONSERVATIVE_GOAL_TITLE,
    CONSERVATIVE_PLAN_OBJECTIVE,
    protect_goal_output,
    protect_plan_output,
    repair_candidate_json,
    reset_goal_plan_guard_config,
    set_goal_plan_guard_config,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation

_DEGRADED_MARKER = "DEGRADED OUTPUT MODE"

VALID_GOAL = GoalProposal(title="研究认知架构", description="只读阅读代码并输出简短笔记", drive_type="curiosity")
VALID_PLAN = ActionPlan(goal_title="研究认知架构", objective="只读阅读代码并输出简短结论", description="L0 只读")
OVERLONG_GOAL = GoalProposal(title="超长目标", description="读" * 5000, drive_type="curiosity")
UNCLOSED_GOAL_JSON = '{"title": "研究认知架构", "description": "只读阅读代码'
UNCLOSED_PLAN_JSON = (
    '{"goal_title": "研究认知架构", "objective": "只读观察", '
    '"verification": [{"kind": "non_empty_output"'
)


@pytest.fixture(autouse=True)
def _reset_guard_config():
    reset_goal_plan_guard_config()
    yield
    reset_goal_plan_guard_config()


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic gateway returning scripted responses and recording calls."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, bool, type]] = []  # (operation, degraded, schema_cls)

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
        self.calls.append((operation, _DEGRADED_MARKER in system_prompt, schema_cls))
        if not self.script:
            raise AssertionError(f"unexpected extra LLM call on '{operation}'")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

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
        goal=VALID_GOAL,
    )


def _assert_report_complete(report: OutputGuardReport) -> None:
    assert isinstance(report.retry_count, int) and report.retry_count >= 0
    assert isinstance(report.repair_count, int) and report.repair_count >= 0
    assert isinstance(report.degraded_retry_count, int) and report.degraded_retry_count >= 0
    assert isinstance(report.verdict, str)


# --- 1. empty content ---------------------------------------------------------

async def test_empty_content_triggers_bounded_degraded_retry_and_recovers():
    gateway = _ScriptedGateway([BrainSchemaError("simulated: empty stream"), VALID_GOAL])
    brain = CognitionBrain(gateway)
    result = await brain.generate_goal(_make_context())
    assert result.title == "研究认知架构"  # recovered on the degraded retry
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.degraded_retry_count == 1
    assert report.retry_count == 1
    assert report.repair_count == 0
    assert len(gateway.calls) == 2
    assert gateway.calls[0][1] is False  # first call: normal prompt
    assert gateway.calls[1][1] is True  # retry: degraded compact-output prompt


async def test_empty_content_exhausts_bounded_degraded_retry_then_falls_back():
    gateway = _ScriptedGateway(
        [BrainSchemaError("simulated: empty stream"), BrainSchemaError("simulated: empty stream")]
    )
    brain = CognitionBrain(gateway)
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert "LLM_SCHEMA_RETRY_EXHAUSTED" in result.rationale
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.degraded_retry_count == 1  # bounded: exactly one degraded retry
    assert report.retry_count == 1
    assert report.repair_count == 0
    assert len(gateway.calls) == 2  # 1 initial + 1 bounded degraded retry


async def test_empty_content_plan_degraded_retry_exhausted_falls_back():
    gateway = _ScriptedGateway(
        [BrainSchemaError("simulated: empty stream"), BrainSchemaError("simulated: empty stream")]
    )
    brain = CognitionBrain(gateway)
    result = await brain.plan(_make_context())
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.goal_title == "研究认知架构"
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.degraded_retry_count == 1
    assert report.retry_count == 1


def test_raw_empty_content_preflight_report_complete():
    report = OutputGuardReport()
    result = protect_goal_output("   ", drive_type="curiosity", report=report)
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "EMPTY_OUTPUT"
    _assert_report_complete(report)
    assert report.verdict == "EMPTY_OUTPUT"
    assert report.retry_count == 0 and report.repair_count == 0 and report.degraded_retry_count == 0

    report_plan = OutputGuardReport()
    plan_result = protect_plan_output("", report=report_plan)
    assert plan_result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert report_plan.verdict == "EMPTY_OUTPUT"
    _assert_report_complete(report_plan)


# --- 2. unclosed structure ------------------------------------------------------

def test_unclosed_structure_goal_repaired_safely():
    report = OutputGuardReport()
    result = protect_goal_output(UNCLOSED_GOAL_JSON, drive_type="curiosity", report=report)
    assert result.title == "研究认知架构"  # original content preserved by the repair
    assert result.description == "只读阅读代码"
    assert result.output_guard == "REPAIRED"
    _assert_report_complete(report)
    assert report.repair_count == 1
    assert report.verdict == "REPAIRED"
    assert report.retry_count == 0 and report.degraded_retry_count == 0


def test_unclosed_nested_container_plan_repaired_safely():
    report = OutputGuardReport()
    result = protect_plan_output(UNCLOSED_PLAN_JSON, report=report)
    assert result.goal_title == "研究认知架构"
    assert result.objective == "只读观察"
    assert [spec.kind for spec in result.verification] == ["non_empty_output"]
    assert result.output_guard == "REPAIRED"
    assert report.repair_count == 1
    assert report.verdict == "REPAIRED"


def test_dangling_tail_comma_repaired_to_last_complete_member():
    raw = '{"title": "简短标题", "description": "简短描述", "rationale": "原因",'
    report = OutputGuardReport()
    result = protect_goal_output(raw, report=report)
    assert result.title == "简短标题"
    assert result.description == "简短描述"
    assert result.output_guard == "REPAIRED"
    assert report.repair_count == 1


def test_unrepairable_structure_falls_back_without_raising():
    report = OutputGuardReport()
    result = protect_goal_output('{"title": ', drive_type="reproduction", report=report)
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "TRUNCATED"
    assert report.repair_count == 0
    assert report.verdict == "TRUNCATED"
    _assert_report_complete(report)


def test_unclosed_plan_with_illegal_verification_kind_is_not_repaired():
    # A truncated verification kind would be rejected by fail-closed preflight,
    # so the repair is refused and the conservative fallback is returned instead.
    raw = '{"goal_title": "t", "objective": "只读观察", "verification": [{"kind": "non_empty_out'
    report = OutputGuardReport()
    result = protect_plan_output(raw, report=report)
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.output_guard == "TRUNCATED"
    assert report.repair_count == 0


def test_repair_candidate_json_deterministic_and_bounded():
    cases = [
        UNCLOSED_GOAL_JSON,
        '{"a": 1, "b":',
        '{"a": 1, "b"',
        '{"a": 1,}',
        '{"nested": {"x": [1, 2',
        "no json at all",
        '{"a":',
        "",
    ]
    for raw in cases:
        first = repair_candidate_json(raw)
        assert first == repair_candidate_json(raw)  # deterministic
        if first is not None:
            data = json.loads(first)  # always parseable top-level object
            assert isinstance(data, dict)


async def test_brain_unclosed_content_surfaces_as_schema_error_then_degraded_retry():
    # Truncated raw streams fail gateway schema validation (BrainSchemaError);
    # the brain responds with exactly one bounded degraded retry.
    gateway = _ScriptedGateway([BrainSchemaError("simulated: truncated stream"), VALID_PLAN])
    brain = CognitionBrain(gateway)
    result = await brain.plan(_make_context())
    assert result.objective == "只读阅读代码并输出简短结论"
    assert result.output_guard_report.degraded_retry_count == 1
    assert result.output_guard_report.retry_count == 1


# --- 3. overlong output ----------------------------------------------------------

async def test_overlong_output_falls_back_without_degraded_retry():
    gateway = _ScriptedGateway([OVERLONG_GOAL])
    brain = CognitionBrain(gateway)
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.degraded_retry_count == 0  # overlong is NOT retried (only empty/truncated)
    assert report.retry_count == 0
    assert report.repair_count == 0
    assert len(gateway.calls) == 1  # no extra LLM call


async def test_overlong_plan_output_falls_back_without_degraded_retry():
    gateway = _ScriptedGateway([ActionPlan(goal_title="超长", objective="目" * 7000, description="只读")])
    brain = CognitionBrain(gateway)
    result = await brain.plan(_make_context())
    assert result.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert result.output_guard == "OVER_LENGTH"
    assert result.output_guard_report.degraded_retry_count == 0
    assert len(gateway.calls) == 1


def test_overlong_raw_preflight_report_complete():
    raw = '{"title": "超长目标", "description": "' + "读" * 5000 + '"}'
    report = OutputGuardReport()
    result = protect_goal_output(raw, report=report)
    assert result.title == CONSERVATIVE_GOAL_TITLE
    assert result.output_guard == "OVER_LENGTH"
    assert report.verdict == "OVER_LENGTH"
    assert report.repair_count == 0
    _assert_report_complete(report)


# --- 4. normal structure -----------------------------------------------------------

async def test_normal_structure_goal_passes_through_with_zero_counters():
    gateway = _ScriptedGateway([VALID_GOAL])
    brain = CognitionBrain(gateway)
    result = await brain.generate_goal(_make_context())
    assert result.title == "研究认知架构"
    assert result.output_guard == ""
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.retry_count == 0
    assert report.repair_count == 0
    assert report.degraded_retry_count == 0
    assert report.verdict == "OK"
    assert len(gateway.calls) == 1
    assert gateway.calls[0][1] is False  # no degraded call


async def test_normal_structure_plan_passes_through_with_zero_counters():
    gateway = _ScriptedGateway([VALID_PLAN])
    brain = CognitionBrain(gateway)
    result = await brain.plan(_make_context())
    assert result.objective == "只读阅读代码并输出简短结论"
    assert result.output_guard == ""
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.retry_count == 0 and report.repair_count == 0 and report.degraded_retry_count == 0
    assert len(gateway.calls) == 1


def test_normal_raw_json_is_not_repaired():
    raw = '{"title": "研究认知架构", "description": "只读阅读代码并输出简短笔记", "drive_type": "curiosity"}'
    report = OutputGuardReport()
    result = protect_goal_output(raw, report=report)
    assert result.title == "研究认知架构"
    assert result.output_guard == ""
    assert report.repair_count == 0
    assert report.verdict == "OK"


# --- degraded retry budget bounds ----------------------------------------------------

async def test_degraded_retry_budget_honors_config():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=2))
    gateway = _ScriptedGateway(
        [
            BrainSchemaError("simulated: empty stream"),
            BrainSchemaError("simulated: empty stream"),
            VALID_GOAL,
        ]
    )
    brain = CognitionBrain(gateway)
    result = await brain.generate_goal(_make_context())
    assert result.title == "研究认知架构"  # recovered on the second degraded retry
    report = result.output_guard_report
    assert report.degraded_retry_count == 2
    assert report.retry_count == 2
    assert len(gateway.calls) == 3
    assert [call[1] for call in gateway.calls] == [False, True, True]


async def test_degraded_retry_budget_zero_disables_retry():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=0))
    gateway = _ScriptedGateway([BrainSchemaError("simulated: empty stream")])
    brain = CognitionBrain(gateway)
    result = await brain.generate_goal(_make_context())
    assert result.title == CONSERVATIVE_GOAL_TITLE
    report = result.output_guard_report
    assert report.degraded_retry_count == 0
    assert report.retry_count == 0
    assert len(gateway.calls) == 1


# --- switch disabled: original behavior preserved --------------------------------------

async def test_switch_disabled_preserves_original_retry_behavior():
    # Guard off: BrainSchemaError propagates (no degraded retry, no fallback, no report mutation).
    gateway = _ScriptedGateway([BrainSchemaError("simulated: empty stream")])
    brain = CognitionBrain(gateway, output_guard_enabled=False)
    with pytest.raises(BrainSchemaError):
        await brain.generate_goal(_make_context())
    assert len(gateway.calls) == 1

    gateway_plan = _ScriptedGateway([BrainSchemaError("simulated: empty stream")])
    brain_plan = CognitionBrain(gateway_plan, output_guard_enabled=False)
    with pytest.raises(BrainSchemaError):
        await brain_plan.plan(_make_context())
    assert len(gateway_plan.calls) == 1


async def test_switch_disabled_returns_unbounded_output_without_protection():
    gateway = _ScriptedGateway([OVERLONG_GOAL])
    brain = CognitionBrain(gateway, output_guard_enabled=False)
    result = await brain.generate_goal(_make_context())
    assert result.title == "超长目标"
    assert len(result.description) == 5000  # no cap, no fallback
    assert result.output_guard == ""
    report = result.output_guard_report
    _assert_report_complete(report)
    assert report.retry_count == 0 and report.repair_count == 0 and report.degraded_retry_count == 0
