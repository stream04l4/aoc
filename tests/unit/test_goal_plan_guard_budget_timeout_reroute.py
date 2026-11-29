"""Focused unit tests for pending_self_edit:dab785af7c (deterministic, no network).

Three scenario classes end to end:
  1. empty plan/goal content      -> EMPTY_OUTPUT verdict + deterministic
                                     brain_research reroute; brain-level bounded
                                     degraded retry then conservative fallback
  2. unclosed structured output   -> TRUNCATED verdict; safe structural repair
                                     (REPAIRED) or fallback, never raises; brain-level
                                     bounded degraded retry recovers or falls back
  3. code-execution timeout       -> budget-derived timeout (arbitration reroute cap,
                                     preflight budget-derived max, brain plan cap) and
                                     timeout -> research-mode reroute
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.agents.base import (
    AgentCapability,
    AgentExecution,
    AgentInterface,
    AgentProbeResult,
    AgentStatus,
    AgentTask,
)
from app.agents.registry import AgentRegistry
from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainSchemaError,
    CognitiveContext,
    GoalProposal,
    VerificationSpec,
)
from app.cognition.preflight import (
    ActionPreflight,
    GUARD_EMPTY,
    GUARD_MALFORMED_JSON,
    GUARD_MISSING_FIELD,
    GUARD_REPAIRED,
    GUARD_TRUNCATED,
    guard_candidate_output,
    protect_plan_output,
    reset_goal_plan_guard_config,
)
from app.drives.arbitration import (
    REROUTE_MODE_DEGRADED_RETRY,
    REROUTE_MODE_RESEARCH,
    TIMEOUT_REROUTE_RESEARCH,
    TimeoutRerouter,
    compute_timeout_reroute,
    derive_code_execution_timeout,
)
from app.drives.interfaces import DriveDecision
from app.governance.interfaces import BudgetStatus, PolicyVerdict
from app.perception.interfaces import Observation, utcnow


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


class _SpyAgent(AgentInterface):
    def __init__(self, agent_id: str = "codex") -> None:
        self._cap = AgentCapability(
            agent_id=agent_id,
            name=f"Spy {agent_id}",
            agent_type="cli",
            capabilities=["general_task", "coding"],
            supported_modes=["read-only", "workspace-write"],
            enabled=True,
        )

    @property
    def capability(self) -> AgentCapability:
        return self._cap

    async def probe(self) -> AgentProbeResult:
        return AgentProbeResult(ok=True, binary=self._cap.agent_id, version="spy-1.0")

    async def execute(self, task: AgentTask) -> AgentExecution:
        return AgentExecution(
            execution_id=task.execution_id or str(uuid.uuid4()),
            task_id=task.task_id,
            agent_id=self._cap.agent_id,
            status="SUCCEEDED",
            started_at=utcnow(),
            completed_at=utcnow(),
        )

    async def get_status(self, execution_id: str) -> AgentStatus:
        return AgentStatus(execution_id=execution_id, agent_id=self._cap.agent_id, status="SUCCEEDED")

    async def cancel(self, execution_id: str) -> bool:
        return False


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


UNCLOSED_PLAN_JSON = (
    '{"goal_title": "调研X", "objective": "只读观察", '
    '"verification": [{"kind": "non_empty_output"'
)


# --- 1. empty plan content ----------------------------------------------------


def test_empty_plan_content_verdict_empty():
    verdict = guard_candidate_output("   \n", kind="plan")
    assert not verdict.ok
    assert verdict.reason_code == GUARD_EMPTY


def test_empty_plan_content_deterministic_research_reroute():
    plan = protect_plan_output("")
    assert plan.execution_mode == "brain_research"
    assert plan.assigned_agent == "brain_research"
    assert plan.permission_level == "L0"
    assert plan.output_guard == GUARD_EMPTY
    assert plan.objective.strip()
    assert plan.timeout_seconds <= 600


async def test_brain_empty_plan_content_bounded_retry_then_fallback():
    gateway = _ScriptedGateway([BrainSchemaError("simulated: empty plan stream")] * 2)
    brain = CognitionBrain(gateway)
    plan = await brain.plan(_make_context())
    assert plan.execution_mode == "brain_research"
    assert plan.output_guard_report.degraded_retry_count == 1  # bounded: exactly one retry
    assert len(gateway.calls) == 2


# --- 2. unclosed / malformed structured output --------------------------------


def test_unclosed_plan_output_truncated_verdict():
    verdict = guard_candidate_output(UNCLOSED_PLAN_JSON, kind="plan")
    assert not verdict.ok
    assert verdict.reason_code == GUARD_TRUNCATED


def test_unclosed_plan_output_repaired_safely():
    plan = protect_plan_output(UNCLOSED_PLAN_JSON, goal_title="调研X")
    assert plan.output_guard == GUARD_REPAIRED
    assert plan.objective.strip()
    assert all(
        str(spec.kind) in {"non_empty_output", "file_exists", "min_output_chars", "contains_keywords"}
        for spec in (plan.verification or [])
    )


def test_unrepairable_malformed_plan_falls_back_without_raising():
    plan = protect_plan_output('{"goal_title": "坏掉的输出", "objective": ')
    assert plan.execution_mode == "brain_research"
    assert plan.output_guard in {GUARD_TRUNCATED, GUARD_MALFORMED_JSON, GUARD_MISSING_FIELD}


async def test_brain_unclosed_plan_output_degraded_retry_recovers():
    good = ActionPlan(
        goal_title="调研X",
        objective="只读观察结论",
        execution_mode="brain_research",
        assigned_agent="brain_research",
    )
    gateway = _ScriptedGateway([BrainSchemaError("simulated: unclosed stream"), good])
    brain = CognitionBrain(gateway)
    plan = await brain.plan(_make_context())
    assert plan.objective == "只读观察结论"
    assert plan.output_guard_report.degraded_retry_count == 1
    assert len(gateway.calls) == 2


# --- 3. code-execution timeout (budget-derived + research reroute) ------------


def test_derive_timeout_fresh_budget_keeps_base():
    budget = BudgetStatus(allowed=True)
    assert (
        derive_code_execution_timeout(
            budget, base_timeout_seconds=400, min_timeout_seconds=120, max_timeout_seconds=600
        )
        == 400
    )


def test_derive_timeout_drained_budget_shrinks_linearly():
    budget = BudgetStatus(
        allowed=True,
        tasks_used_today=10,
        tasks_limit_per_day=20,
        tokens_used_today=1_000_000,
        tokens_limit_per_day=2_000_000,
    )
    # remaining = min(0.5, 0.5) -> 400 * (0.25 + 0.75 * 0.5) = 250
    assert (
        derive_code_execution_timeout(
            budget, base_timeout_seconds=400, min_timeout_seconds=120, max_timeout_seconds=600
        )
        == 250
    )


def test_derive_timeout_exhausted_budget_floors_at_min():
    budget = BudgetStatus(allowed=True, tasks_used_today=20, tasks_limit_per_day=20)
    # remaining 0 -> 400 * 0.25 = 100 -> floored up to min 120
    assert (
        derive_code_execution_timeout(
            budget, base_timeout_seconds=400, min_timeout_seconds=120, max_timeout_seconds=600
        )
        == 120
    )


def test_derive_timeout_denied_budget_fails_closed_to_min():
    budget = BudgetStatus(allowed=False, reason="max concurrent tasks reached (1/1)")
    assert derive_code_execution_timeout(budget, base_timeout_seconds=600) == 120


def test_derive_timeout_without_budget_metrics_degrades_to_clamped_base():
    assert (
        derive_code_execution_timeout(None, base_timeout_seconds=999, min_timeout_seconds=120, max_timeout_seconds=600)
        == 600
    )
    assert (
        derive_code_execution_timeout(
            {"unrelated": "x"}, base_timeout_seconds=480, min_timeout_seconds=120, max_timeout_seconds=600
        )
        == 480
    )


_CODE_EXEC_TIMEOUT = {
    "execution_mode": "codex",
    "agent_id": "codex",
    "status": "TIMEOUT",
    "timeout_seconds": 400,
    "elapsed_seconds": 401,
}


def test_code_exec_timeout_reroutes_to_research_mode():
    execution = {**_CODE_EXEC_TIMEOUT, "objective": "调研 web search 与 git docs 工具的对比分析"}
    plan = {"goal_title": "调研对比分析", "assigned_agent": "codex", "permission_level": "L1"}
    decision = compute_timeout_reroute(execution, plan)
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_RESEARCH
    assert decision.reason_code == TIMEOUT_REROUTE_RESEARCH
    assert decision.new_execution_mode == "brain_research"
    assert decision.new_assigned_agent == "brain_research"
    assert decision.new_permission_level == "L0"
    assert decision.new_timeout_seconds > 0


def test_code_exec_timeout_reroute_capped_by_task_budget():
    execution = {**_CODE_EXEC_TIMEOUT, "objective": "实现一个可复用的技能脚本"}
    plan = {"goal_title": "实现技能", "assigned_agent": "codex", "permission_level": "L1"}

    no_budget = compute_timeout_reroute(execution, plan)
    assert no_budget.mode == REROUTE_MODE_DEGRADED_RETRY
    assert no_budget.new_timeout_seconds == 300  # 400 * 0.75, no cap applied
    assert no_budget.budget_timeout_seconds == 0

    fresh = compute_timeout_reroute(execution, plan, task_budget=BudgetStatus(allowed=True))
    assert fresh.new_timeout_seconds == 300  # fresh budget keeps the base window
    assert fresh.budget_timeout_seconds == 400

    drained = BudgetStatus(
        allowed=True,
        tasks_used_today=10,
        tasks_limit_per_day=20,
        tokens_used_today=1_000_000,
        tokens_limit_per_day=2_000_000,
    )
    capped = compute_timeout_reroute(execution, plan, task_budget=drained)
    assert capped.budget_timeout_seconds == 250  # 400 * (0.25 + 0.75 * 0.5)
    assert capped.new_timeout_seconds == 250  # 300 capped down to the budget window


def test_timeout_rerouter_decide_honors_task_budget_and_bounded_ledger():
    rerouter = TimeoutRerouter()
    execution = {**_CODE_EXEC_TIMEOUT, "objective": "实现一个可复用的技能脚本"}
    plan = {"goal_title": "实现技能", "assigned_agent": "codex", "permission_level": "L1"}
    drained = BudgetStatus(allowed=True, tokens_used_today=1_000_000, tokens_limit_per_day=2_000_000)
    decision = rerouter.decide(execution, plan, key="task-1", task_budget=drained)
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_DEGRADED_RETRY
    assert decision.budget_timeout_seconds == 250
    assert rerouter.reroute_count("task-1") == 1


def _pf_l1_plan(timeout_seconds: int = 480) -> ActionPlan:
    return ActionPlan(
        goal_title="编码任务",
        objective="完成指定小函数并运行测试",
        execution_mode="codex",
        assigned_agent="codex",
        permission_level="L1",
        timeout_seconds=timeout_seconds,
        success_criteria=["非空输出"],
        verification=[VerificationSpec(kind="non_empty_output")],
    )


def _pf_env():
    """Preflight env with a healthy codex agent; verdict=None so the budget timeout gate applies."""
    pf = ActionPreflight(max_task_timeout_seconds=600)
    reg = AgentRegistry()
    reg.register(_SpyAgent("codex"), probe=AgentProbeResult(ok=True, binary="codex", version="1.0"))
    return pf, reg


def test_preflight_fresh_budget_accepts_code_plan_within_timeout():
    pf, reg = _pf_env()
    result = pf.validate(
        plan=_pf_l1_plan(480), registry=reg, budget=BudgetStatus(allowed=True, reason="ok")
    )
    assert result.decision == "ACCEPT"
    assert "TIMEOUT_EXCEEDS_BUDGET" not in result.reason_codes


def test_preflight_drained_budget_rejects_long_code_plan_timeout():
    pf, reg = _pf_env()
    drained = BudgetStatus(allowed=True, reason="ok", tasks_used_today=19, tasks_limit_per_day=20)
    result = pf.validate(plan=_pf_l1_plan(480), registry=reg, budget=drained)
    assert result.decision == "REJECT"
    assert "TIMEOUT_EXCEEDS_BUDGET" in result.reason_codes
    assert any("budget-derived max" in note for note in result.notes)


async def test_brain_plan_timeout_capped_by_drained_budget():
    good = ActionPlan(
        goal_title="实现功能",
        objective="实现指定小函数并运行测试",
        execution_mode="codex",
        assigned_agent="codex",
        permission_level="L1",
        timeout_seconds=400,
        success_criteria=["非空输出"],
    )
    gateway = _ScriptedGateway([good])
    brain = CognitionBrain(gateway)
    drained = BudgetStatus(
        allowed=True,
        tasks_used_today=10,
        tasks_limit_per_day=20,
        tokens_used_today=1_000_000,
        tokens_limit_per_day=2_000_000,
    )
    plan = await brain.plan(_make_context(budget_remaining=drained.model_dump(mode="json")))
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 250  # 400 * (0.25 + 0.75 * 0.5)


async def test_brain_plan_timeout_unchanged_with_fresh_budget():
    good = ActionPlan(
        goal_title="实现功能",
        objective="实现指定小函数并运行测试",
        execution_mode="codex",
        assigned_agent="codex",
        permission_level="L1",
        timeout_seconds=400,
        success_criteria=["非空输出"],
    )
    gateway = _ScriptedGateway([good])
    brain = CognitionBrain(gateway)
    plan = await brain.plan(_make_context(budget_remaining=BudgetStatus(allowed=True).model_dump(mode="json")))
    assert plan.execution_mode == "codex"
    assert plan.timeout_seconds == 400
