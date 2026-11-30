"""Focused unit tests: bounded Codex output preflight + timeout fallback (default OFF).

Covers the JSON-safe classifier in ``app.cognition.preflight``, the
deterministic fallback-mode selection / reason recording in
``app.drives.arbitration``, and the plan-generation wiring in
``app.cognition.brain``:

  - valid structured output -> status ``valid``, payload preserved, brain
    behavior unchanged (output_guard stays empty)
  - empty content           -> status ``empty`` with deterministic reason, no raise
  - unclosed JSON           -> status ``unclosed_json`` with deterministic reason, no raise
  - timeout                 -> status ``timeout`` with deterministic reason, no raise
  - flag OFF (default)      -> original plan-generation degradation path unchanged
  - flag ON, invalid/timeout -> degrades to brain_research (or skill_first when the
    original agent was the skill runtime) with the deterministic reason recorded
    on the plan (output_guard + rationale) and the guard report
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
    OutputGuardReport,
)
from app.cognition.llm_adapter import BrainTimeoutError
import app.cognition.preflight as preflight_module
from app.cognition.preflight import (
    CODEX_OUTPUT_PREFLIGHT_ENV,
    CODEX_PREFLIGHT_EMPTY,
    CODEX_PREFLIGHT_REASON_EMPTY,
    CODEX_PREFLIGHT_REASON_TIMEOUT,
    CODEX_PREFLIGHT_REASON_UNCLOSED_JSON,
    CODEX_PREFLIGHT_STATUSES,
    CODEX_PREFLIGHT_TIMEOUT,
    CODEX_PREFLIGHT_UNCLOSED_JSON,
    CODEX_PREFLIGHT_VALID,
    classify_codex_output,
    reset_goal_plan_guard_config,
    set_goal_plan_guard_config,
)
from app.drives.arbitration import (
    CODEX_PREFLIGHT_FALLBACK_RESEARCH,
    CODEX_PREFLIGHT_FALLBACK_SKILL_FIRST,
    codex_preflight_degradation,
    select_codex_preflight_fallback_mode,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation


@pytest.fixture(autouse=True)
def _reset_preflight_state(monkeypatch):
    reset_goal_plan_guard_config()
    monkeypatch.delenv(CODEX_OUTPUT_PREFLIGHT_ENV, raising=False)
    yield
    reset_goal_plan_guard_config()
    monkeypatch.delenv(CODEX_OUTPUT_PREFLIGHT_ENV, raising=False)


def _enable_flag(monkeypatch) -> None:
    monkeypatch.setenv(CODEX_OUTPUT_PREFLIGHT_ENV, "1")
    assert preflight_module.is_codex_output_preflight_enabled()


# --- classifier: valid structured output ------------------------------------

def test_valid_structured_output_classified_valid():
    raw = '{"goal_title": "调研 AOC", "objective": "只读分析", "steps": ["read"]}'
    result = classify_codex_output(raw)
    assert result.status == CODEX_PREFLIGHT_VALID
    assert result.reason == ""
    assert isinstance(result.payload, dict)
    assert result.payload["goal_title"] == "调研 AOC"


def test_valid_fenced_json_classified_valid():
    raw = '```json\n{"goal_title": "t", "objective": "只读观察"}\n```'
    result = classify_codex_output(raw)
    assert result.status == CODEX_PREFLIGHT_VALID
    assert result.payload == {"goal_title": "t", "objective": "只读观察"}


def test_valid_list_json_classified_valid():
    result = classify_codex_output("[1, 2, 3]")
    assert result.status == CODEX_PREFLIGHT_VALID
    assert result.payload == [1, 2, 3]


# --- classifier: empty content -------------------------------------------------

@pytest.mark.parametrize("raw", ["", "   ", "\n\t\n", None])
def test_empty_content_classified_empty_without_raising(raw):
    result = classify_codex_output(raw)
    assert result.status == CODEX_PREFLIGHT_EMPTY
    assert result.reason == CODEX_PREFLIGHT_REASON_EMPTY
    assert result.payload is None
    assert result.notes


# --- classifier: unclosed JSON ---------------------------------------------------

@pytest.mark.parametrize(
    "raw",
    [
        '{"goal_title": "t", "steps": [',  # truncated: array never closed
        '{"goal_title": "t", "objective": "只读观察"',  # truncated: object never closed
        "no json at all",  # not JSON in the first place
        "42",  # parseable scalar: not a structured object
    ],
)
def test_unclosed_json_classified_without_raising(raw):
    result = classify_codex_output(raw)
    assert result.status == CODEX_PREFLIGHT_UNCLOSED_JSON
    assert result.reason == CODEX_PREFLIGHT_REASON_UNCLOSED_JSON
    assert result.payload is None
    assert result.notes


def test_malformed_flag_with_no_captured_text_is_unclosed_json():
    # The adapter consumed malformed output: nothing captured, but content WAS emitted.
    result = classify_codex_output(None, malformed=True)
    assert result.status == CODEX_PREFLIGHT_UNCLOSED_JSON
    assert result.reason == CODEX_PREFLIGHT_REASON_UNCLOSED_JSON


# --- classifier: timeout ------------------------------------------------------------

@pytest.mark.parametrize("raw", ["", '{"valid": true}'])
def test_timeout_classified_timeout_with_reason(raw):
    result = classify_codex_output(raw, timed_out=True, timeout_seconds=0.5)
    assert result.status == CODEX_PREFLIGHT_TIMEOUT
    assert result.reason == CODEX_PREFLIGHT_REASON_TIMEOUT
    assert "0.5s" in result.notes[0]


def test_classify_never_raises_on_hostile_input():
    for raw in ["\x00\x01{", "a" * 100_000, "{]", "{{{", "null", '{"a":', 12345]:
        result = classify_codex_output(raw)
        assert result.status in CODEX_PREFLIGHT_STATUSES


# --- arbitration: fallback mode selection + recorded reason -----------------------

def test_degradation_selects_brain_research_and_records_reason():
    degradation = codex_preflight_degradation(CODEX_PREFLIGHT_REASON_UNCLOSED_JSON)
    assert degradation.reason_code == CODEX_PREFLIGHT_REASON_UNCLOSED_JSON
    assert degradation.fallback_execution_mode == CODEX_PREFLIGHT_FALLBACK_RESEARCH
    assert degradation.fallback_assigned_agent == "brain_research"
    assert degradation.fallback_permission_level == "L0"
    assert CODEX_PREFLIGHT_REASON_UNCLOSED_JSON in degradation.recorded_reason
    assert degradation.notes


def test_degradation_skill_first_when_original_agent_was_skill_runtime():
    for agent in ("skill_runtime", "skill_first"):
        degradation = codex_preflight_degradation(CODEX_PREFLIGHT_REASON_TIMEOUT, original_assigned_agent=agent)
        assert degradation.fallback_execution_mode == CODEX_PREFLIGHT_FALLBACK_SKILL_FIRST
        assert degradation.fallback_assigned_agent == "skill_runtime"
        assert CODEX_PREFLIGHT_REASON_TIMEOUT in degradation.recorded_reason


def test_select_fallback_mode_is_deterministic_and_never_raises():
    assert select_codex_preflight_fallback_mode("") == CODEX_PREFLIGHT_FALLBACK_RESEARCH
    assert select_codex_preflight_fallback_mode("X", original_assigned_agent="codex") == CODEX_PREFLIGHT_FALLBACK_RESEARCH
    assert (
        select_codex_preflight_fallback_mode("X", original_assigned_agent="Skill_Runtime")
        == CODEX_PREFLIGHT_FALLBACK_SKILL_FIRST
    )


# --- brain wiring ---------------------------------------------------------------------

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
        if self.behavior == "timeout":
            raise BrainTimeoutError("simulated: LLM request timed out")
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


def test_flag_defaults_to_off():
    assert not preflight_module.is_codex_output_preflight_enabled()
    assert CognitionBrain(_StubGateway("valid_plan")).codex_output_preflight_enabled is False


async def test_flag_off_schema_error_keeps_original_degradation(monkeypatch):
    # Regression guard: default config keeps the pre-existing degradation output.
    assert preflight_module.is_codex_output_preflight_enabled() is False
    brain = CognitionBrain(_StubGateway("schema_error"))
    plan = await brain.plan(_make_context())
    assert plan.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert plan.execution_mode == "brain_research"


async def test_flag_on_schema_error_degrades_to_brain_research_with_reason(monkeypatch):
    _enable_flag(monkeypatch)
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=0))
    brain = CognitionBrain(_StubGateway("schema_error"))
    plan = await brain.plan(_make_context())
    assert plan.execution_mode == CODEX_PREFLIGHT_FALLBACK_RESEARCH
    assert plan.assigned_agent == "brain_research"
    assert plan.permission_level == "L0"
    assert plan.output_guard == CODEX_PREFLIGHT_REASON_UNCLOSED_JSON
    assert CODEX_PREFLIGHT_REASON_UNCLOSED_JSON in plan.rationale
    assert plan.output_guard_report.verdict == CODEX_PREFLIGHT_REASON_UNCLOSED_JSON


async def test_flag_on_timeout_degrades_to_noop_brain_research_with_reason(monkeypatch):
    _enable_flag(monkeypatch)
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(max_degraded_retries=0))
    brain = CognitionBrain(_StubGateway("timeout"))
    plan = await brain.plan(_make_context())
    assert plan.execution_mode == CODEX_PREFLIGHT_FALLBACK_RESEARCH
    assert plan.should_execute is False
    assert plan.output_guard == CODEX_PREFLIGHT_REASON_TIMEOUT
    assert plan.output_guard_report.verdict == CODEX_PREFLIGHT_REASON_TIMEOUT
    assert CODEX_PREFLIGHT_REASON_TIMEOUT in plan.rationale


async def test_flag_on_valid_plan_passes_through_unchanged(monkeypatch):
    _enable_flag(monkeypatch)
    brain = CognitionBrain(_StubGateway("valid_plan"))
    plan = await brain.plan(_make_context())
    assert plan.objective == "正常计划目标"
    assert plan.should_execute is True
    assert plan.output_guard == ""


def test_brain_preflight_records_deterministic_reason_on_report():
    brain = CognitionBrain(_StubGateway("valid_plan"))

    report = OutputGuardReport()
    result = brain.preflight_codex_output('{"ok": true}', report=report)
    assert result.status == CODEX_PREFLIGHT_VALID
    assert report.verdict == ""  # valid output records nothing

    report = OutputGuardReport()
    result = brain.preflight_codex_output("   ", report=report)
    assert result.status == CODEX_PREFLIGHT_EMPTY
    assert report.verdict == CODEX_PREFLIGHT_REASON_EMPTY

    report = OutputGuardReport()
    result = brain.preflight_codex_output(None, timed_out=True, report=report)
    assert result.status == CODEX_PREFLIGHT_TIMEOUT
    assert report.verdict == CODEX_PREFLIGHT_REASON_TIMEOUT
