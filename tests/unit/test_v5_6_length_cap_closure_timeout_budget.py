"""Focused unit tests: bounded length caps, structure-closure pre-checks, and bounded
timeout budgets with graceful degradation (no infinite retries).

Covers the self_edit contract in:
  - app.cognition.preflight: configurable length caps on LLM output (guard /
    preflight / stabilization), deterministic JSON+code closure pre-check
    (fences, brackets, strings, comments), fail-closed degradation notes
  - app.cognition.brain: auxiliary structured LLM calls (self-edit review /
    meta-reflection) under a bounded aux timeout budget -> deterministic
    degraded result (fail-closed, no retry loop)
  - app.drives.arbitration: bounded per-task execution timeout budget
    (total seconds + attempt count) -> TIMEOUT_BUDGET_EXHAUSTED with a
    ready-to-record degraded execution result instead of another retry

Three fixture families: EMPTY content, UNCLOSED structure, TIMEOUT.
Deterministic only: no network, no LLM, no sleeps beyond a bounded 0.05s.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.cognition.brain import (
    _AUX_TIMEOUT_REASON_CODE,
    CognitionBrain,
    _degraded_meta_reflection_output,
    _degraded_self_edit_review_decision,
)
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    GoalPlanOutputGuardConfig,
    GoalProposal,
    SelfEditReviewContext,
    SelfEditReviewDecision,
)
from app.cognition.preflight import (
    GUARD_EMPTY,
    GUARD_MALFORMED_JSON,
    GUARD_OVER_LENGTH,
    PREFLIGHT_FALLBACK,
    PREFLIGHT_REPAIRED,
    STAB_EMPTY,
    STAB_OK,
    STAB_REPAIRED,
    STAB_UNRECOVERABLE,
    STRUCTURED_OUTPUT_PREFLIGHT_ENV,
    StructuredOutputGatewayConfig,
    check_code_structure_closure,
    guard_candidate_output,
    reset_goal_plan_guard_config,
    reset_structured_output_gateway_config,
    set_goal_plan_guard_config,
    set_structured_output_gateway_config,
    stabilize_model_content,
    structured_output_preflight,
)
from app.drives.arbitration import (
    DEGRADED_EXECUTION_STATUS,
    REROUTE_MODE_NONE,
    TIMEOUT_BUDGET_EXHAUSTED,
    TIMEOUT_BUDGET_OK,
    ExecutionTimeoutBudget,
    ExecutionTimeoutBudgetConfig,
    TimeoutRerouter,
    TimeoutRerouteConfig,
    degraded_timeout_execution_result,
    reset_execution_timeout_budget_config,
    reset_timeout_reroute_config,
)

# --- fixtures ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_configs(monkeypatch):
    reset_goal_plan_guard_config()
    reset_structured_output_gateway_config()
    reset_timeout_reroute_config()
    reset_execution_timeout_budget_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, raising=False)
    yield
    reset_goal_plan_guard_config()
    reset_structured_output_gateway_config()
    reset_timeout_reroute_config()
    reset_execution_timeout_budget_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, raising=False)


def _enable_preflight() -> None:
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(**{"structured_output_preflight": True})
    )


def _short_cap_config(max_plan: int = 200, max_goal: int = 160) -> None:
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(
            max_plan_chars=max_plan,
            max_goal_chars=max_goal,
            structured_output_preflight=True,
        )
    )


def _valid_plan_json() -> str:
    return '{"goal_title": "调研网关", "objective": "阅读文档并输出结论", "description": "只读调研"}'


def _timeout_execution_row(timeout_seconds: int = 300) -> dict:
    return {
        "status": "TIMEOUT",
        "timed_out": True,
        "agent_id": "codex",
        "execution_mode": "codex",
        "timeout_seconds": timeout_seconds,
        "elapsed_seconds": timeout_seconds,
        "error": f"execution timed out after {timeout_seconds}s",
    }


def _engineering_plan() -> dict:
    return {
        "goal_title": "重构网关模块",
        "objective": "实现限流并编写回归测试",
        "execution_mode": "codex",
        "assigned_agent": "codex",
        "permission_level": "L1",
        "timeout_seconds": 300,
        "success_criteria": ["限流实现", "回归测试通过"],
    }


class _SleepyGateway(LLMGatewayInterface):
    """Deterministic gateway that always sleeps past the bounded aux budget."""

    def __init__(self, delay: float = 1.0) -> None:
        self.delay = delay
        self.calls = 0

    async def complete_structured(
        self, operation: str, system_prompt: str, user_payload: dict[str, Any], schema_cls: type, **kwargs: Any
    ):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return None

    async def health_check(self) -> dict[str, Any]:
        return {"available": True, "latency_ms": 0.0, "status_code": 200}

    async def record_external_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


# --- 1. EMPTY content fixtures ---------------------------------------------------


def test_empty_content_guard_stabilize_and_preflight_all_fail_closed():
    # guard: empty candidate -> GUARD_EMPTY
    verdict = guard_candidate_output("   ", kind="plan")
    assert verdict.ok is False
    assert verdict.reason_code == GUARD_EMPTY

    # stabilization: empty content -> STAB_EMPTY (caller may do one compact retry)
    stab = stabilize_model_content("", kind="plan")
    assert stab.status == STAB_EMPTY

    # preflight (flag ON): empty content -> minimal fallback (degrade, never raise)
    _enable_preflight()
    result = structured_output_preflight("   ", kind="plan")
    assert result.status == PREFLIGHT_FALLBACK
    assert any("empty" in n for n in result.notes)

    # closure check on empty text is vacuously closed (nothing was left open)
    check = check_code_structure_closure("")
    assert check.closed is True


def test_empty_candidate_json_object_reported_as_empty():
    # parseable but content-less JSON object -> STAB_EMPTY, not STAB_OK
    stab = stabilize_model_content('{"goal_title": "", "objective": ""}', kind="plan")
    assert stab.status == STAB_EMPTY


# --- 2. UNCLOSED structure fixtures ----------------------------------------------


def test_closure_check_detects_unclosed_fences_and_brackets():
    # unclosed markdown code fence
    fence_open = check_code_structure_closure("```python\nprint('hi')\n")
    assert fence_open.closed is False
    assert fence_open.unclosed_fence is True
    assert fence_open.fence_delimiters == 1

    # unclosed bracket container
    brackets = check_code_structure_closure('{"a": [1, 2')
    assert brackets.closed is False
    assert brackets.bracket_depth >= 1
    assert brackets.notes

    # balanced JSON with strings/comments is closed (brackets inside strings skipped)
    closed = check_code_structure_closure('{"note": "a } (b", "code": "x = 1 # not comment ("}')
    assert closed.closed is True

    # fully closed fenced code block is closed
    fence_closed = check_code_structure_closure("```python\ndef f():\n    return {1: 2}\n```")
    assert fence_closed.closed is True


def test_unclosed_json_structure_degrades_through_stabilization():
    # unrepairable unclosed structure (key without value, no complete member)
    # -> STAB_UNRECOVERABLE with the closure pre-check detail
    stab = stabilize_model_content('{"goal_title": ' + "x" * 60, kind="plan")
    assert stab.status == STAB_UNRECOVERABLE
    assert any("beyond safe bounded repair" in n for n in stab.notes)
    assert any("never closed" in n or "unclosed" in n.lower() for n in stab.notes)

    # repairable truncated JSON (unterminated string after complete members) -> STAB_REPAIRED
    stab2 = stabilize_model_content('{"goal_title": "调研", "objective": "永远写不完', kind="plan")
    assert stab2.status == STAB_REPAIRED


def test_unclosed_structure_preflight_falls_back_with_closure_reason():
    _short_cap_config(max_plan=4000, max_goal=4000)
    result = structured_output_preflight('{"goal_title": ' + "x" * 60, kind="plan")
    assert result.status == PREFLIGHT_FALLBACK
    assert any("unclosed structure" in n for n in result.notes)


def test_unclosed_brain_gateway_output_degrades_with_bounded_retry():
    # gateway path: unclosed JSON candidate -> at most ONE compact retry -> fail-closed plan
    from app.cognition.brain import CognitionBrain as _Brain
    from app.cognition.interfaces import ActionPlan, CognitiveContext, BrainSchemaError

    class _UnclosedGateway(LLMGatewayInterface):
        def __init__(self) -> None:
            self.calls = 0

        async def complete_structured(
            self, operation: str, system_prompt: str, user_payload: dict[str, Any], schema_cls: type, **kwargs: Any
        ):
            self.calls += 1
            raise BrainSchemaError("truncated json")

        async def health_check(self) -> dict[str, Any]:
            return {"available": True, "latency_ms": 0.0, "status_code": 200}

        async def record_external_usage(self, *args: Any, **kwargs: Any) -> None:
            return None

    gateway = _UnclosedGateway()
    brain = _Brain(gateway, structured_output_gateway_enabled=True)
    set_structured_output_gateway_config(StructuredOutputGatewayConfig(enabled=True, timeout_seconds=5.0))
    from app.drives.interfaces import DriveState
    from app.cognition.interfaces import AssessmentResult
    from app.perception.interfaces import Observation
    from app.drives.interfaces import DriveDecision

    context = CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="curiosity", priority_score=1.0, reason="test"),
        goal=GoalProposal(title="目标", description="描述", drive_type="curiosity"),
    )
    plan = asyncio.run(brain.plan(context))
    assert isinstance(plan, ActionPlan)
    # degraded to the kernel-hosted conservative path with the gateway reason code;
    # bounded: exactly initial call + at most one compact regeneration
    assert plan.execution_mode == "brain_research"
    assert plan.output_guard == GUARD_MALFORMED_JSON
    assert gateway.calls == 2


# --- 3. TIMEOUT fixtures -----------------------------------------------------------


def test_execution_timeout_budget_exhausts_by_seconds_and_degrades():
    budget = ExecutionTimeoutBudget(ExecutionTimeoutBudgetConfig(max_total_timeout_seconds=700, max_timeout_attempts=10))
    out1 = budget.consume("task-a", 300)
    assert out1.allowed is True
    assert out1.reason_code == TIMEOUT_BUDGET_OK
    assert out1.remaining_timeout_seconds == 400
    out2 = budget.consume("task-a", 400)
    assert out2.allowed is False
    assert out2.reason_code == TIMEOUT_BUDGET_EXHAUSTED
    assert any("degrade" in n for n in out2.notes)


def test_execution_timeout_budget_exhausts_by_attempts():
    budget = ExecutionTimeoutBudget(ExecutionTimeoutBudgetConfig(max_total_timeout_seconds=10_000, max_timeout_attempts=2))
    assert budget.consume("t", 10).allowed is True
    assert budget.consume("t", 10).allowed is False
    assert budget.snapshot("t").timeout_attempts == 2
    budget.reset("t")
    assert budget.consume("t", 10).allowed is True


def test_degraded_timeout_execution_result_is_explicit_and_non_retryable():
    result = degraded_timeout_execution_result(
        TIMEOUT_BUDGET_EXHAUSTED, task_key="t", accumulated_timeout_seconds=1200, notes=["budget note"]
    )
    assert result["status"] == DEGRADED_EXECUTION_STATUS
    assert result["retryable"] is False
    assert result["timed_out"] is True
    assert "TIMEOUT_BUDGET_EXHAUSTED" in result["degrade_reason"]


def test_rerouter_budget_exhaustion_degrades_instead_of_retry_loop():
    rerouter = TimeoutRerouter(
        TimeoutRerouteConfig(max_reroutes=5),
        timeout_budget=ExecutionTimeoutBudget(
            ExecutionTimeoutBudgetConfig(max_total_timeout_seconds=650, max_timeout_attempts=10)
        ),
    )
    decisions = [
        rerouter.decide(_timeout_execution_row(300), _engineering_plan(), key="task-1") for _ in range(4)
    ]
    # first 2 timeouts are bounded reroutes; then the TIME budget (650s < 900s) fails closed
    assert decisions[0].reroute is True
    assert decisions[1].reroute is True
    exhausted = decisions[2]
    assert exhausted.reroute is False
    assert exhausted.mode == REROUTE_MODE_NONE
    assert exhausted.reason_code == TIMEOUT_BUDGET_EXHAUSTED
    assert exhausted.degraded_result is not None
    assert exhausted.degraded_result["status"] == DEGRADED_EXECUTION_STATUS
    assert exhausted.degraded_result["retryable"] is False
    assert any("budget" in n.lower() for n in exhausted.notes)
    # the 4th timeout stays degraded as well (no infinite retry)
    assert decisions[3].reason_code == TIMEOUT_BUDGET_EXHAUSTED
    assert decisions[3].degraded_result is not None
    # finite total reroutes
    assert sum(1 for d in decisions if d.reroute) == 2


def test_rerouter_without_budget_key_stays_stateless():
    rerouter = TimeoutRerouter(
        TimeoutRerouteConfig(max_reroutes=5),
        timeout_budget=ExecutionTimeoutBudget(
            ExecutionTimeoutBudgetConfig(max_total_timeout_seconds=60, max_timeout_attempts=1)
        ),
    )
    for _ in range(3):
        decision = rerouter.decide(_timeout_execution_row(300), _engineering_plan())  # no key
    assert decision.reroute is True  # stateless: budget not applied


def test_review_self_edit_timeout_degrades_fail_closed_single_call():
    gateway = _SleepyGateway(delay=0.5)
    brain = CognitionBrain(gateway)
    set_structured_output_gateway_config(StructuredOutputGatewayConfig(aux_timeout_seconds=0.05))
    decision = asyncio.run(
        brain.review_self_edit(SelfEditReviewContext(proposal_key="p1", title="t", hypothesis="h"))
    )
    assert isinstance(decision, SelfEditReviewDecision)
    assert decision.approved is False, "timed-out review must fail closed (never auto-approve)"
    assert _AUX_TIMEOUT_REASON_CODE in decision.summary_zh
    assert gateway.calls == 1, "timeout must degrade, not enter a retry loop"


def test_aux_timeout_degraded_factories_carry_reason():
    meta = _degraded_meta_reflection_output(_AUX_TIMEOUT_REASON_CODE)
    assert meta.playbook_revision is None and meta.l2_upgrade_proposal is None
    assert _AUX_TIMEOUT_REASON_CODE in meta.diagnosis_summary
    review = _degraded_self_edit_review_decision(_AUX_TIMEOUT_REASON_CODE)
    assert review.approved is False
    assert review.concerns


# --- 4. configurable LENGTH CAP fixtures -------------------------------------------


def test_length_cap_rejects_oversized_guard_candidate():
    _short_cap_config(max_plan=120)
    raw = '{"goal_title": "t", "objective": "' + "x" * 200 + '"}'
    verdict = guard_candidate_output(raw, kind="plan")
    assert verdict.ok is False
    assert verdict.reason_code == GUARD_OVER_LENGTH


def test_length_cap_stabilization_fails_closed_on_oversized_content():
    _short_cap_config(max_plan=120)
    raw = '{"goal_title": "t", "objective": "' + "x" * 200 + '"}'
    stab = stabilize_model_content(raw, kind="plan")
    assert stab.status == STAB_UNRECOVERABLE
    assert any("exceeds max" in n for n in stab.notes)
    # within the cap: valid closed JSON passes
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_plan_chars=4000))
    stab_ok = stabilize_model_content(_valid_plan_json(), kind="plan")
    assert stab_ok.status == STAB_OK


def test_length_cap_preflight_truncates_or_degrades():
    _short_cap_config(max_plan=400)
    # over-length truncated JSON -> bounded truncation to the closed prefix within the cap
    long_json = '{"goal_title": "调研网关", "objective": "阅读文档", "pad": ["' + ("y" * 500) + 'x'
    assert len(long_json) > 400
    result = structured_output_preflight(long_json, kind="plan")
    assert result.status == PREFLIGHT_REPAIRED
    assert len(result.json_text) <= 400
    assert any("over-length" in n for n in result.notes)
    # over-length prose (no recoverable closed JSON) -> fail-closed fallback
    result2 = structured_output_preflight("z" * 500, kind="plan")
    assert result2.status == PREFLIGHT_FALLBACK
    assert any("exceeds max" in n for n in result2.notes)
