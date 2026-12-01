"""Focused unit tests for self_edit:689be48b5a (deterministic, no network).

Bounded code-executor timeout degradation (plan/goal generation side):
  1. pure policy (classify_code_exec_timeout_reroute): no reroute below the
     threshold of 2; research reroute when research mode is available;
     bounded split (halved timeout + narrowed objective) otherwise;
     non-code modes / no-op plans pass through; never raises.
  2. bounded_split_objective: step prefix + length bound.
  3. brain-level bounded streak ledger: record_code_execution_outcome
     (increment / reset / non-code modes ignored / capped).
  4. CognitionBrain.plan(): after two consecutive code-executor timeouts
     the next executable code plan is rerouted to a bounded L0
     brain_research pass (or split when research is unavailable); the
     streak self-clears; no recordings => backward-compatible pass-through;
     flag off => no reroute; no-op plans are never rerouted.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import ActionPlan, CognitiveContext, GoalProposal
from app.cognition.preflight import (
    CODE_EXEC_REROUTE_RESEARCH,
    CODE_EXEC_REROUTE_SPLIT,
    CODE_EXEC_SPLIT_MIN_TIMEOUT_SECONDS,
    bounded_split_objective,
    classify_code_exec_timeout_reroute,
    reset_goal_plan_guard_config,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation


@pytest.fixture(autouse=True)
def _reset_guard_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AOC_CODE_EXEC_TIMEOUT_REROUTE", raising=False)
    reset_goal_plan_guard_config()
    yield
    reset_goal_plan_guard_config()


def _make_context(*, brain_research_enabled: bool = True) -> CognitiveContext:
    return CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="reproduction", priority_score=1.0, reason="test"),
        goal=GoalProposal(title="实现有界数据处理脚本", description="编写并测试脚本", drive_type="reproduction"),
        brain_research_enabled=brain_research_enabled,
    )


def _codex_plan(*, timeout_seconds: int = 480, should_execute: bool = True) -> ActionPlan:
    return ActionPlan(
        should_execute=should_execute,
        goal_title="实现有界数据处理脚本",
        objective="实现一个有界的数据处理脚本并编写单元测试，输出结果到 result.md",
        execution_mode="codex",
        assigned_agent="codex",
        timeout_seconds=timeout_seconds,
        permission_level="L1",
    )


# --- 1. pure policy ----------------------------------------------------------


def test_policy_no_reroute_below_threshold():
    decision = classify_code_exec_timeout_reroute(
        1, _codex_plan().model_dump(mode="json"), research_available=True
    )
    assert not decision.rerouted
    assert decision.mode == "none"
    assert decision.new_execution_mode is None


def test_policy_reroutes_to_research_after_two_timeouts():
    decision = classify_code_exec_timeout_reroute(
        2, _codex_plan().model_dump(mode="json"), research_available=True
    )
    assert decision.rerouted
    assert decision.mode == "research"
    assert decision.reason_code == CODE_EXEC_REROUTE_RESEARCH
    assert decision.new_execution_mode == "brain_research"
    assert decision.new_assigned_agent == "brain_research"
    assert decision.new_permission_level == "L0"
    assert decision.new_timeout_seconds is not None and 0 < decision.new_timeout_seconds <= 300


def test_policy_splits_when_research_unavailable():
    decision = classify_code_exec_timeout_reroute(
        2, _codex_plan(timeout_seconds=480).model_dump(mode="json"), research_available=False
    )
    assert decision.rerouted
    assert decision.mode == "split"
    assert decision.reason_code == CODE_EXEC_REROUTE_SPLIT
    assert decision.new_execution_mode == "codex"
    assert decision.new_assigned_agent == "codex"
    assert decision.new_timeout_seconds == 240
    assert decision.new_objective is not None
    assert decision.new_objective.startswith("BOUNDED STEP 1/2:")


def test_policy_split_timeout_floored():
    decision = classify_code_exec_timeout_reroute(
        2, _codex_plan(timeout_seconds=100).model_dump(mode="json"), research_available=False
    )
    assert decision.rerouted
    assert decision.new_timeout_seconds == CODE_EXEC_SPLIT_MIN_TIMEOUT_SECONDS


def test_policy_non_code_mode_never_rerouted():
    plan = _codex_plan().model_copy(update={"execution_mode": "brain_research"})
    decision = classify_code_exec_timeout_reroute(
        5, plan.model_dump(mode="json"), research_available=True
    )
    assert not decision.rerouted


def test_policy_noop_plan_never_rerouted():
    decision = classify_code_exec_timeout_reroute(
        5, _codex_plan(should_execute=False).model_dump(mode="json"), research_available=True
    )
    assert not decision.rerouted


def test_policy_never_raises_on_garbage_input():
    for streak, plan in [(None, None), ("2", None), (2, {"timeout_seconds": "x"}), (2, ["not", "a", "map"])]:
        decision = classify_code_exec_timeout_reroute(streak, plan, research_available=True)
        assert decision.rerouted is False or isinstance(decision.new_timeout_seconds, int)


# --- 2. bounded split objective ----------------------------------------------


def test_split_objective_prefix_and_bound():
    long_objective = "实现一个 " + "数据处理脚本并编写单元测试，" * 40
    narrowed = bounded_split_objective(long_objective, max_chars=200)
    assert narrowed.startswith("BOUNDED STEP 1/2:")
    assert len(narrowed) <= 200
    assert "BOUNDED STEP 1/2: 实现一个" in narrowed


def test_split_objective_handles_empty_and_collapses_whitespace():
    assert bounded_split_objective(None) == "BOUNDED STEP 1/2: "
    narrowed = bounded_split_objective("  fix   the   parser  ")
    assert narrowed == "BOUNDED STEP 1/2: fix the parser"


# --- 3. brain-level bounded streak ledger --------------------------------------


def test_record_outcome_increments_and_resets():
    brain = CognitionBrain(_make_gateway())
    assert brain.record_code_execution_outcome("codex", timed_out=True) == 1
    assert brain.record_code_execution_outcome("codex", timed_out=True) == 2
    assert brain.record_code_execution_outcome("codex", timed_out=False) == 0
    assert brain.record_code_execution_outcome("codex", timed_out=True) == 1


def test_record_outcome_ignores_non_code_modes_and_caps():
    brain = CognitionBrain(_make_gateway())
    assert brain.record_code_execution_outcome("brain_research", timed_out=True) == 0
    assert brain.record_code_execution_outcome("", timed_out=True) == 0
    for _ in range(10):
        streak = brain.record_code_execution_outcome("self_edit", timed_out=True)
    assert streak == 8  # bounded ledger cap


# --- 4. CognitionBrain.plan() end to end ---------------------------------------


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic gateway returning scripted responses and recording calls."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, type]] = []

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
        self.calls.append((operation, schema_cls))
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


def _make_gateway() -> _ScriptedGateway:
    return _ScriptedGateway([])


async def test_plan_backward_compatible_without_timeouts():
    brain = CognitionBrain(_ScriptedGateway([_codex_plan()]))
    plan = await brain.plan(_make_context())
    assert plan.execution_mode == "codex"
    assert plan.assigned_agent == "codex"
    assert plan.timeout_seconds == 480
    assert plan.objective == _codex_plan().objective
    assert plan.output_guard != CODE_EXEC_REROUTE_RESEARCH


async def test_plan_two_consecutive_timeouts_reroute_to_research():
    brain = CognitionBrain(_ScriptedGateway([_codex_plan(), _codex_plan()]))
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=True))
    assert plan.execution_mode == "brain_research"
    assert plan.assigned_agent == "brain_research"
    assert plan.permission_level == "L0"
    assert 0 < plan.timeout_seconds <= 300
    assert plan.output_guard == CODE_EXEC_REROUTE_RESEARCH
    assert plan.skill_invocation is None
    assert plan.self_edit_spec is None
    # The streak self-clears: the very next code plan passes through again.
    follow_up = await brain.plan(_make_context(brain_research_enabled=True))
    assert follow_up.execution_mode == "codex"
    assert follow_up.timeout_seconds == 480


async def test_plan_two_consecutive_timeouts_split_when_research_unavailable():
    brain = CognitionBrain(_ScriptedGateway([_codex_plan()]))
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=False))
    assert plan.execution_mode == "codex"
    assert plan.assigned_agent == "codex"
    assert plan.timeout_seconds == 240
    assert plan.objective.startswith("BOUNDED STEP 1/2:")
    assert plan.output_guard == CODE_EXEC_REROUTE_SPLIT


async def test_plan_single_timeout_does_not_reroute():
    brain = CognitionBrain(_ScriptedGateway([_codex_plan()]))
    brain.record_code_execution_outcome("codex", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=True))
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 480


async def test_plan_success_reset_suppresses_reroute():
    brain = CognitionBrain(_ScriptedGateway([_codex_plan()]))
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=False)  # success resets
    plan = await brain.plan(_make_context(brain_research_enabled=True))
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 480


async def test_plan_noop_plan_never_rerouted():
    brain = CognitionBrain(_ScriptedGateway([_codex_plan(should_execute=False)]))
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=True))
    assert not plan.should_execute
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 480


async def test_plan_flag_env_off_disables_reroute(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AOC_CODE_EXEC_TIMEOUT_REROUTE", "0")
    brain = CognitionBrain(_ScriptedGateway([_codex_plan()]))
    assert brain.code_exec_timeout_reroute_enabled is False
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=True))
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 480


async def test_plan_constructor_override_off_disables_reroute():
    brain = CognitionBrain(
        _ScriptedGateway([_codex_plan()]), code_exec_timeout_reroute_enabled=False
    )
    brain.record_code_execution_outcome("codex", timed_out=True)
    brain.record_code_execution_outcome("codex", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=True))
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 480


async def test_plan_self_edit_mode_uses_split_not_research_when_disabled():
    plan_in = _codex_plan(timeout_seconds=600).model_copy(
        update={
            "execution_mode": "self_edit",
            "self_edit_spec": {"target_files": ["app/x.py"], "hypothesis": "h"},
        }
    )
    brain = CognitionBrain(_ScriptedGateway([plan_in]))
    brain.record_code_execution_outcome("self_edit", timed_out=True)
    brain.record_code_execution_outcome("self_edit", timed_out=True)
    plan = await brain.plan(_make_context(brain_research_enabled=False))
    assert plan.execution_mode == "self_edit"
    assert plan.timeout_seconds == 300
    assert plan.output_guard == CODE_EXEC_REROUTE_SPLIT
