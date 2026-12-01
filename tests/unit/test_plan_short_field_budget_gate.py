"""Focused unit tests for self_edit:26279639be (deterministic, no network).

Three scenario classes for the plan-output protection added to
CognitionBrain.plan() (guarded path) and app.cognition.preflight:

  1. corrupted plan output   -> bounded generation (initial call + exactly
                                ONE repair retry) then fail-closed: the plan
                                degrades to a safe read-only fallback and is
                                never dispatched; no unhandled exception.
  2. empty plan content      -> short-field / required-field validation marks
                                the candidate as missing-content; conservative
                                L0 fallback, never an unbounded retry loop.
  3. timeout budget overage  -> pre-execution precheck degrades safely:
                                drained budget caps the timeout to the
                                budget-derived allowance (bounded wait);
                                denied budget skips the high-risk execution
                                (non-executable plan), never a hard failure.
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
    GoalProposal,
)
from app.cognition.preflight import (
    GUARD_EMPTY,
    GUARD_MISSING_FIELD,
    PLAN_SHORT_FIELD_EMPTY,
    PLAN_SHORT_FIELD_OVER_LENGTH,
    PLAN_TIMEOUT_BUDGET_CAPPED,
    PLAN_TIMEOUT_BUDGET_DEGRADED,
    PLAN_TIMEOUT_BUDGET_OK,
    precheck_plan_timeout_budget,
    protect_plan_output,
    reset_goal_plan_guard_config,
    repair_plan_short_fields,
    validate_plan_short_fields,
)
from app.drives.arbitration import derive_code_execution_timeout
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation


@pytest.fixture(autouse=True)
def _reset_guard_config():
    reset_goal_plan_guard_config()
    yield
    reset_goal_plan_guard_config()


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic gateway returning scripted responses and recording calls."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, bool, type]] = []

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
        self.calls.append((operation, "DEGRADED" in system_prompt, schema_cls))
        if not self.script:
            raise AssertionError("unexpected extra LLM call (repair budget exceeded)")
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


def _make_context(budget_remaining: dict[str, Any] | None = None) -> CognitiveContext:
    ctx = CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="curiosity", priority_score=1.0, reason="test"),
        goal=GoalProposal(title="调研认知架构", description="只读阅读代码", drive_type="curiosity"),
    )
    if budget_remaining is not None:
        ctx = ctx.model_copy(update={"budget_remaining": budget_remaining})
    return ctx


async def test_corrupted_plan_output_bounded_one_repair_retry_then_fail_closed():
    # Both LLM attempts return corrupted (truncated/malformed) plan output.
    corrupted = BrainSchemaError("simulated: corrupted truncated JSON plan output")
    gateway = _ScriptedGateway([corrupted, corrupted])
    brain = CognitionBrain(gateway, output_guard_enabled=True)
    plan = await brain.plan(_make_context())  # must NOT raise

    # Bounded: initial call + exactly ONE repair retry (no unbounded loop).
    assert len(gateway.calls) == 2
    assert plan.output_guard_report.degraded_retry_count == 1
    # Fail-closed: the corrupted plan is never dispatched — safe read-only
    # fallback marked inconclusive instead of an unhandled exception.
    assert plan.execution_mode == "brain_research"
    assert plan.permission_level == "L0"
    assert plan.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert plan.output_guard_report.verdict == "LLM_SCHEMA_RETRY_EXHAUSTED"

    # Unit level: a corrupt raw candidate degrades via protect_plan_output
    # (bounded repair attempt, then conservative fallback), never raises.
    fallback = protect_plan_output('{"goal_title": "坏掉的输出", "objective": ', goal_title="t")
    assert fallback.execution_mode == "brain_research"
    assert fallback.output_guard in {"TRUNCATED", "MALFORMED_JSON", "MISSING_REQUIRED_FIELD"}
    verdict = validate_plan_short_fields(fallback)
    assert verdict.ok  # the conservative fallback always satisfies the gate


async def test_empty_plan_content_degrades_to_conservative_fallback():
    # The LLM parses but the plan content is empty (no goal_title / objective).
    empty = ActionPlan(goal_title="", objective="")
    gateway = _ScriptedGateway([empty])
    brain = CognitionBrain(gateway, output_guard_enabled=True)
    plan = await brain.plan(_make_context())  # must NOT raise

    # No unbounded retry loop: exactly one generation call, then fail-closed.
    assert len(gateway.calls) == 1
    assert plan.execution_mode == "brain_research"
    assert plan.permission_level == "L0"
    assert plan.output_guard == GUARD_MISSING_FIELD
    assert plan.objective.strip()  # fallback carries a concrete safe objective
    assert validate_plan_short_fields(plan).ok

    # Unit level: empty raw content is detected as EMPTY, and an empty-content
    # model is rejected by the short-field gate (fail-closed verdicts).
    assert protect_plan_output("").output_guard == GUARD_EMPTY
    bad = validate_plan_short_fields(ActionPlan(goal_title="", objective=""))
    assert not bad.ok and bad.reason_code == PLAN_SHORT_FIELD_EMPTY
    # One bounded repair retry cannot invent missing content: unchanged.
    repaired, changed = repair_plan_short_fields(ActionPlan(goal_title="", objective=""))
    assert not changed and not validate_plan_short_fields(repaired).ok


async def test_timeout_budget_overage_degrades_safely():
    # (a) Drained budget: overage degrades to the budget-derived allowance
    #     (bounded execution window) instead of a hard failure / unbounded wait.
    good = ActionPlan(
        goal_title="实现功能",
        objective="实现指定小函数并运行测试",
        execution_mode="codex",
        assigned_agent="codex",
        permission_level="L1",
        timeout_seconds=400,
        success_criteria=["非空输出"],
    )
    drained = {
        "allowed": True,
        "tasks_used_today": 10,
        "tasks_limit_per_day": 20,
        "tokens_used_today": 1_000_000,
        "tokens_limit_per_day": 2_000_000,
    }
    gateway = _ScriptedGateway([good])
    brain = CognitionBrain(gateway, output_guard_enabled=True)
    plan = await brain.plan(_make_context(budget_remaining=drained))
    expected_allowance = derive_code_execution_timeout(
        drained, base_timeout_seconds=400, min_timeout_seconds=120, max_timeout_seconds=600
    )
    assert expected_allowance < 400  # the budget really is over
    assert plan.execution_mode == "codex"  # still executable (degraded, not skipped)
    assert plan.timeout_seconds == expected_allowance  # idempotent safe cap, bounded
    precheck = precheck_plan_timeout_budget(good, drained, original_request_seconds=400)
    assert precheck.status == PLAN_TIMEOUT_BUDGET_CAPPED
    assert precheck.allowed_timeout_seconds == expected_allowance

    # (b) Denied budget: the high-risk execution is skipped (non-executable
    #     conservative L0 plan) — safe degradation, never a hard failure.
    denied = {"allowed": False, "reason": "daily budget exhausted"}
    gateway2 = _ScriptedGateway([good])
    brain2 = CognitionBrain(gateway2, output_guard_enabled=True)
    skipped = await brain2.plan(_make_context(budget_remaining=denied))  # must NOT raise
    assert len(gateway2.calls) == 1
    assert skipped.should_execute is False
    assert skipped.execution_mode == "brain_research"
    assert skipped.permission_level == "L0"
    assert skipped.output_guard == PLAN_TIMEOUT_BUDGET_DEGRADED
    assert precheck_plan_timeout_budget(good, denied).status == PLAN_TIMEOUT_BUDGET_DEGRADED

    # (c) Fresh budget: the precheck passes through untouched (OK).
    fresh = {"allowed": True, "tasks_used_today": 0, "tasks_limit_per_day": 20}
    fresh_verdict = precheck_plan_timeout_budget(good, fresh, original_request_seconds=400)
    assert fresh_verdict.status == PLAN_TIMEOUT_BUDGET_OK
    assert precheck_plan_timeout_budget(good, None).status == PLAN_TIMEOUT_BUDGET_OK
