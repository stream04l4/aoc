"""Focused unit tests (V5.5.2): bounded output repair, minimal-legal degradation, timeout reroute.

Covers the three required paths with mock LLM responses (no network, no real LLM):

A. Bounded repair (at most 2 repair prompts, then degrade — never hard-fail)
   1. goal repair success after empty/truncated content
   2. plan repair success after truncated content
   3. goal repair exhausted -> minimal legal degraded proposal with reason
   4. plan repair exhausted -> minimal legal degraded plan with reason
   5. repair budget never exceeds 2 repair prompts (hard cap)

B. Generation timeout -> bounded backoff retry / lighter compact path / no-op degradation
   6. goal timeout recovers on first bounded backoff retry
   7. goal timeout exhausted -> minimal legal no-op proposal (should_act=False + reason)
   8. plan timeout exhausted -> minimal legal no-op plan (should_execute=False + reason)
   9. research synthesis timeout exhausted -> deterministic degraded memo (never raises)
   10. llm adapter classifies timeouts (BrainTimeoutError, cause-chain aware)
   11. gateway records bounded timeout telemetry and propagates BrainTimeoutError

C. Executor timeout -> reroute to lighter/faster path or bounded reduced-timeout retry
   12. code-exec timeout + research task -> brain_research L0 reroute (lighter path)
   13. code-exec timeout + small task -> bounded degraded retry with reduced timeout
   14. loop scheduling layer records the timeout reroute decision (mock execution)
   15. loop scheduling layer records no reroute decision for non-timeout outcomes
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

import app.cognition.brain as brain_module
from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGateway, LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainResearchOutput,
    BrainSchemaError,
    CognitiveContext,
    GoalProposal,
    ResearchSynthesisContext,
)
from app.cognition.llm_adapter import BrainTimeoutError, OpenAICompatibleLLMAdapter, _is_timeout_error
from app.cognition.preflight import (
    GoalPlanOutputGuardConfig,
    reset_goal_plan_guard_config,
    set_goal_plan_guard_config,
)
from app.drives.arbitration import (
    REROUTE_MODE_DEGRADED_RETRY,
    REROUTE_MODE_NONE,
    REROUTE_MODE_RESEARCH,
    compute_timeout_reroute,
    reset_timeout_reroute_config,
)
from app.drives.interfaces import DriveDecision
from app.core.config import LLMSettings
from app.perception.interfaces import Observation

_DEGRADED_MARKER = "The previous response was empty or truncated"
_TIMEOUT_MARKER = "The previous response timed out"


@pytest.fixture(autouse=True)
def _reset_configs():
    reset_goal_plan_guard_config()
    reset_timeout_reroute_config()
    yield
    reset_goal_plan_guard_config()
    reset_timeout_reroute_config()


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic mock LLM gateway: returns scripted responses and records prompts."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.prompts: list[str] = []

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
        self.prompts.append(system_prompt)
        if not self.script:
            raise AssertionError(f"unexpected extra LLM call on '{operation}' (repair budget exceeded)")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def health_check(self) -> dict[str, Any]:
        return {"available": True, "latency_ms": 0.0, "status_code": 200}

    async def record_external_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


def _valid_goal() -> GoalProposal:
    return GoalProposal(title="研究认知架构", description="只读阅读代码并输出简短笔记", drive_type="curiosity")


def _valid_plan() -> ActionPlan:
    return ActionPlan(
        goal_title="研究认知架构",
        objective="只读阅读相关模块并输出简短笔记",
        execution_mode="brain_research",
        assigned_agent="brain_research",
        permission_level="L0",
        timeout_seconds=120,
        success_criteria=["产出简短只读结论"],
    )


def _cog_context(goal: GoalProposal | None = None) -> CognitiveContext:
    return CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="curiosity", priority_score=1.0, reason="test"),
        goal=goal or _valid_goal(),
    )


# ---------------------------------------------------------------------------
# A. Bounded repair: at most 2 repair prompts, then minimal-legal degradation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_repair_success_after_empty_content():
    gateway = _ScriptedGateway([BrainSchemaError("empty content"), _valid_goal()])
    out = await CognitionBrain(gateway).generate_goal(_cog_context())
    assert len(gateway.prompts) == 2
    assert _DEGRADED_MARKER in gateway.prompts[1]  # bounded compact-output repair prompt
    assert out.title == "研究认知架构"
    assert out.output_guard_report.degraded_retry_count == 1
    assert out.output_guard_report.verdict == "OK"


@pytest.mark.asyncio
async def test_plan_repair_success_after_truncated_content():
    gateway = _ScriptedGateway([BrainSchemaError("unterminated json (truncated)"), _valid_plan()])
    out = await CognitionBrain(gateway).plan(_cog_context())
    assert len(gateway.prompts) == 2
    assert _DEGRADED_MARKER in gateway.prompts[1]
    assert out.execution_mode == "brain_research"
    assert out.output_guard_report.degraded_retry_count == 1


@pytest.mark.asyncio
async def test_goal_repair_exhausted_degrades_to_minimal_legal():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=2))
    gateway = _ScriptedGateway([BrainSchemaError("e1"), BrainSchemaError("e2"), BrainSchemaError("e3")])
    out = await CognitionBrain(gateway).generate_goal(_cog_context())  # must NOT raise
    assert len(gateway.prompts) == 3  # 1 initial + at most 2 repair prompts
    assert out.output_guard_report.degraded_retry_count == 2
    assert out.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert out.output_guard_report.verdict == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert "LLM_SCHEMA_RETRY_EXHAUSTED" in out.rationale  # degraded proposal carries a reason
    assert isinstance(out.success_criteria, list)


@pytest.mark.asyncio
async def test_plan_repair_exhausted_degrades_to_minimal_legal():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=2))
    gateway = _ScriptedGateway([BrainSchemaError("e1"), BrainSchemaError("e2"), BrainSchemaError("e3")])
    out = await CognitionBrain(gateway).plan(_cog_context())  # must NOT raise
    assert len(gateway.prompts) == 3
    assert out.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert "LLM_SCHEMA_RETRY_EXHAUSTED" in out.rationale
    assert out.execution_mode == "brain_research"  # minimal legal fallback stays on the light path
    assert out.permission_level == "L0"


@pytest.mark.asyncio
async def test_repair_budget_never_exceeds_two_prompts():
    # Hard cap: even a hostile config cannot push repairs past 2 prompts
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=99))
    gateway = _ScriptedGateway([BrainSchemaError()] * 10)
    out = await CognitionBrain(gateway).generate_goal(_cog_context())
    assert len(gateway.prompts) == 3  # 1 initial + 2 bounded repairs
    assert out.output_guard_report.degraded_retry_count == 2
    assert out.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"


# ---------------------------------------------------------------------------
# B. Generation timeout: bounded backoff retry / lighter path / no-op degradation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_timeout_recovers_via_bounded_backoff_retry(monkeypatch):
    backoff_calls: list[int] = []

    async def fake_backoff(retry_index: int) -> None:
        backoff_calls.append(int(retry_index))

    monkeypatch.setattr(brain_module, "_timeout_backoff_sleep", fake_backoff)
    gateway = _ScriptedGateway([BrainTimeoutError("LLM request timed out (mock)"), _valid_goal()])
    out = await CognitionBrain(gateway).generate_goal(_cog_context())  # must NOT raise
    assert len(gateway.prompts) == 2
    assert _TIMEOUT_MARKER in gateway.prompts[1]  # rerouted to a lighter compact-output path
    assert backoff_calls == [0]  # bounded backoff applied before the retry
    assert out.title == "研究认知架构"
    assert out.output_guard_report.degraded_retry_count == 1


@pytest.mark.asyncio
async def test_goal_timeout_exhausted_degrades_to_noop_proposal(monkeypatch):
    async def fake_backoff(retry_index: int) -> None:
        return None

    monkeypatch.setattr(brain_module, "_timeout_backoff_sleep", fake_backoff)
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=2))
    gateway = _ScriptedGateway([BrainTimeoutError("t1"), BrainTimeoutError("t2"), BrainTimeoutError("t3")])
    out = await CognitionBrain(gateway).generate_goal(_cog_context())  # must NOT raise
    assert len(gateway.prompts) == 3
    assert out.should_act is False  # minimal legal no-op proposal
    assert out.output_guard == "LLM_TIMEOUT_DEGRADED"
    assert out.output_guard_report.verdict == "LLM_TIMEOUT_DEGRADED"
    assert "LLM_TIMEOUT_DEGRADED" in out.rationale  # degraded proposal carries a reason


@pytest.mark.asyncio
async def test_plan_timeout_exhausted_degrades_to_noop_plan(monkeypatch):
    async def fake_backoff(retry_index: int) -> None:
        return None

    monkeypatch.setattr(brain_module, "_timeout_backoff_sleep", fake_backoff)
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=2))
    gateway = _ScriptedGateway([BrainTimeoutError("t1"), BrainTimeoutError("t2"), BrainTimeoutError("t3")])
    out = await CognitionBrain(gateway).plan(_cog_context())  # must NOT raise
    assert len(gateway.prompts) == 3
    assert out.should_execute is False  # minimal legal no-op plan
    assert out.output_guard == "LLM_TIMEOUT_DEGRADED"
    assert "LLM_TIMEOUT_DEGRADED" in out.rationale
    assert out.permission_level == "L0"


@pytest.mark.asyncio
async def test_research_synthesis_timeout_exhausted_degrades_to_memo(monkeypatch):
    async def fake_backoff(retry_index: int) -> None:
        return None

    monkeypatch.setattr(brain_module, "_timeout_backoff_sleep", fake_backoff)
    gateway = _ScriptedGateway([BrainTimeoutError("t1"), BrainTimeoutError("t2")])
    out = await CognitionBrain(gateway).synthesize_research(ResearchSynthesisContext(goal_title="LLM 网关调研"))
    assert len(gateway.prompts) == 2
    assert out.synthesis_guard == "DEGRADED"  # deterministic minimal memo, never raises
    assert out.key_findings, "degraded memo must carry a bounded key finding"
    assert "timeout" in " ".join(out.synthesis_guard_report.repair_notes)


def test_llm_adapter_classifies_timeout_errors():
    # direct + cause-chain classification
    assert _is_timeout_error(httpx.ReadTimeout("read timed out")) is True
    assert _is_timeout_error(httpx.ConnectTimeout("connect timed out")) is True
    assert _is_timeout_error(RuntimeError("boom")) is False
    wrapped: RuntimeError
    try:
        try:
            raise httpx.ConnectTimeout("connect timed out")
        except httpx.ConnectTimeout as inner:
            raise RuntimeError("wrapped http error") from inner
    except RuntimeError as exc:
        wrapped = exc
    assert _is_timeout_error(wrapped) is True


@pytest.mark.asyncio
async def test_llm_adapter_propagates_brain_timeout_error():
    adapter = OpenAICompatibleLLMAdapter(LLMSettings())

    async def raising_http_call_fn(operation: str, messages: list[dict[str, str]], attempt: int):
        raise BrainTimeoutError("mock read timeout")

    with pytest.raises(BrainTimeoutError):
        await adapter.complete_structured(
            operation="generate_goal",
            system_prompt="s",
            user_payload={"x": 1},
            schema_cls=GoalProposal,
            http_call_fn=raising_http_call_fn,
        )


class _TimeoutHttpAdapter:
    """Mock adapter that honors the gateway's guarded http_call_fn injection."""

    def __init__(self) -> None:
        self.settings = LLMSettings()

    async def complete_structured(
        self,
        operation: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_cls: type,
        *,
        http_call_fn: Any = None,
    ) -> Any:
        assert http_call_fn is not None, "gateway must inject the guarded http call"
        await http_call_fn(operation, [{"role": "user", "content": "{}"}], 1)

    async def call_chat_completions(self, operation: str, messages: list[dict[str, str]]):
        raise BrainTimeoutError("LLM request timed out (mock)")


@pytest.mark.asyncio
async def test_gateway_records_timeout_telemetry_and_propagates():
    gateway = LLMGateway(llm_settings=LLMSettings(), adapter=_TimeoutHttpAdapter())
    assert gateway.http_timeout_count == 0
    with pytest.raises(BrainTimeoutError):
        await gateway.complete_structured("generate_goal", "s", {"x": 1}, GoalProposal)
    assert gateway.http_timeout_count == 1


# ---------------------------------------------------------------------------
# C. Executor timeout: reroute to lighter path or bounded reduced-timeout retry
# ---------------------------------------------------------------------------


def _timeout_execution(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "TIMEOUT",
        "agent_id": "codex",
        "timeout_seconds": 600,
        "elapsed_seconds": 600,
    }
    base.update(overrides)
    return base


def test_executor_timeout_reroutes_to_lighter_research_path():
    decision = compute_timeout_reroute(
        _timeout_execution(),
        {
            "execution_mode": "codex",
            "assigned_agent": "codex",
            "objective": "调研并对比三种 LLM 网关架构，输出简短综述",
            "success_criteria": [],
        },
    )
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_RESEARCH
    assert decision.new_execution_mode == "brain_research"  # lighter/faster in-kernel path
    assert decision.new_permission_level == "L0"
    assert 0 < decision.new_timeout_seconds <= 600


def test_executor_timeout_bounded_degraded_retry_with_reduced_timeout():
    decision = compute_timeout_reroute(
        _timeout_execution(timeout_seconds=480, elapsed_seconds=480),
        {"execution_mode": "codex", "assigned_agent": "codex", "objective": "修复一个小函数", "success_criteria": ["done"]},
    )
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_DEGRADED_RETRY  # bounded retry, not a direct failure
    assert decision.split_tasks == []
    assert decision.new_timeout_seconds < 480  # reduced timeout on the degraded retry


class _StubRepo:
    def __init__(self) -> None:
        self.decisions: list[dict[str, Any]] = []

    async def log_decision(
        self,
        decision_type: str,
        selected: str | None,
        alternatives: list,
        reason: str,
        payload: Any = None,
        cycle_id: Any = None,
    ) -> None:
        self.decisions.append(
            {"decision_type": decision_type, "selected": selected, "reason": reason, "payload": payload}
        )


def _bare_loop() -> Any:
    from app.core.loop import AutonomousLoop

    loop = object.__new__(AutonomousLoop)
    loop.repo = _StubRepo()
    return loop


@pytest.mark.asyncio
async def test_loop_records_timeout_reroute_decision_on_timeout():
    loop = _bare_loop()
    plan = ActionPlan(
        goal_title="研究网关对比",
        objective="调研并对比三种 LLM 网关架构，输出简短综述",
        execution_mode="codex",
        assigned_agent="codex",
        timeout_seconds=600,
    )
    task_state = {
        "status": "TIMEOUT",
        "outcome": {"status": "TIMEOUT", "agent_id": "codex", "timeout_seconds": 600, "elapsed_seconds": 600},
    }
    await loop._log_timeout_reroute_decision(uuid.uuid4(), task_state, plan)
    assert len(loop.repo.decisions) == 1
    entry = loop.repo.decisions[0]
    assert entry["decision_type"] == "timeout_reroute"
    assert entry["selected"] == "brain_research"  # rerouted to the lighter path
    assert entry["payload"]["mode"] == REROUTE_MODE_RESEARCH


@pytest.mark.asyncio
async def test_loop_no_reroute_decision_for_non_timeout_outcome():
    loop = _bare_loop()
    plan = ActionPlan(
        goal_title="实现技能",
        objective="实现并重构 skill.py，修复边界情况",
        execution_mode="codex",
        assigned_agent="codex",
        timeout_seconds=600,
    )
    task_state = {
        "status": "SUCCEEDED",
        "outcome": {"status": "SUCCEEDED", "agent_id": "codex", "timeout_seconds": 600, "elapsed_seconds": 120},
    }
    await loop._log_timeout_reroute_decision(uuid.uuid4(), task_state, plan)
    assert loop.repo.decisions == []
