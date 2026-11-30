"""Focused unit tests: bounded structured-output gateway for plan/goal generation.

Covers the gateway contract in app.cognition.preflight and the plan/goal
generation wiring in app.cognition.brain:
  - switch OFF (default): original generation path stays unchanged
    (no prompt trimming, no gateway timeout budget, no gateway regeneration)
  - switch ON, valid output           -> single LLM call, content untouched
  - switch ON, empty content          -> one bounded regeneration, else deterministic fail-closed fallback
  - switch ON, invalid JSON           -> one bounded regeneration, else deterministic fail-closed fallback
  - switch ON, timeout budget         -> bounded waits, at most 2 LLM calls, deterministic timeout fallback
  - switch ON, long system prompt     -> deterministic prompt-length trimming
  - explicit brain override False     -> rollback to the original guarded path even when the switch is on
"""

from __future__ import annotations

import asyncio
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
    GUARD_EMPTY,
    GUARD_MALFORMED_JSON,
    GUARD_MISSING_FIELD,
    GUARD_TRUNCATED,
    GATEWAY_PROMPT_TRIM_MARKER,
    STRUCTURED_OUTPUT_GATEWAY_ENV,
    StructuredOutputGatewayConfig,
    gateway_validate_candidate,
    is_structured_output_gateway_enabled,
    reset_goal_plan_guard_config,
    reset_structured_output_gateway_config,
    set_structured_output_gateway_config,
    trim_prompt_for_gateway,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation

TIMEOUT_REASON_CODE = "LLM_TIMEOUT_DEGRADED"


@pytest.fixture(autouse=True)
def _reset_gateway_state(monkeypatch):
    reset_goal_plan_guard_config()
    reset_structured_output_gateway_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_GATEWAY_ENV, raising=False)
    yield
    reset_goal_plan_guard_config()
    reset_structured_output_gateway_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_GATEWAY_ENV, raising=False)


def _enable_gateway(**cfg_overrides: Any) -> None:
    set_structured_output_gateway_config(StructuredOutputGatewayConfig(enabled=True, **cfg_overrides))
    assert is_structured_output_gateway_enabled()


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic in-memory gateway that pops scripted outcomes one call at a time."""

    def __init__(self, outcomes: list[Any], *, delays: list[float] | None = None) -> None:
        self.outcomes = list(outcomes)
        self.delays = list(delays) if delays else []
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append({"operation": operation, "system_prompt": system_prompt, "schema_cls": schema_cls})
        if self.delays:
            await asyncio.sleep(self.delays.pop(0))
        if not self.outcomes:
            raise AssertionError("gateway called more times than scripted outcomes")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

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


def _valid_goal() -> GoalProposal:
    return GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity")


def _valid_plan() -> ActionPlan:
    return ActionPlan(goal_title="正常目标", objective="正常计划目标", description="只读计划")


# --- switch semantics -----------------------------------------------------------


def test_gateway_defaults_to_off():
    assert not is_structured_output_gateway_enabled()
    assert StructuredOutputGatewayConfig().enabled is False


def test_gateway_can_be_enabled_via_config():
    set_structured_output_gateway_config(StructuredOutputGatewayConfig(enabled=True))
    assert is_structured_output_gateway_enabled()


def test_gateway_can_be_enabled_via_env(monkeypatch):
    monkeypatch.setenv(STRUCTURED_OUTPUT_GATEWAY_ENV, "1")
    assert is_structured_output_gateway_enabled()


# --- deterministic prompt trimming ------------------------------------------------


def test_trim_prompt_within_cap_unchanged():
    prompt, trimmed = trim_prompt_for_gateway("short prompt", 12000)
    assert prompt == "short prompt"
    assert trimmed is False


def test_trim_prompt_over_cap_is_bounded_and_marked():
    long_prompt = "\n".join(f"rule {i}: keep the plan bounded and readable" for i in range(200))
    prompt, trimmed = trim_prompt_for_gateway(long_prompt, 500)
    assert trimmed is True
    assert GATEWAY_PROMPT_TRIM_MARKER in prompt
    assert len(prompt) < len(long_prompt)
    assert len(prompt) <= 500 + 120


# --- deterministic candidate validation -------------------------------------------


def test_validate_none_candidate_is_empty_content():
    verdict = gateway_validate_candidate(None, kind="goal")
    assert verdict.ok is False
    assert verdict.reason_code == GUARD_EMPTY


def test_validate_invalid_json_text():
    verdict = gateway_validate_candidate("no json here at all", kind="goal")
    assert verdict.ok is False
    assert verdict.reason_code == GUARD_MALFORMED_JSON


def test_validate_truncated_json_text():
    verdict = gateway_validate_candidate('{"title": "t", "description": "只读观', kind="goal")
    assert verdict.ok is False
    assert verdict.reason_code == GUARD_TRUNCATED


def test_validate_valid_model_passes():
    assert gateway_validate_candidate(_valid_goal(), kind="goal").ok is True
    assert gateway_validate_candidate(_valid_plan(), kind="plan").ok is True


def test_validate_empty_content_model_fails():
    verdict = gateway_validate_candidate(GoalProposal(title="", description=""), kind="goal")
    assert verdict.ok is False
    assert verdict.reason_code == GUARD_MISSING_FIELD


# --- switch OFF: original behavior (rollback) -------------------------------------


async def test_flag_off_malformed_json_keeps_original_reason_code():
    gateway = _ScriptedGateway([BrainSchemaError("simulated malformed JSON"), BrainSchemaError("simulated")])
    brain = CognitionBrain(gateway)
    assert brain.structured_output_gateway_enabled is False
    plan = await brain.plan(_make_context())
    # original V5.5 guarded path: one degraded retry, then the legacy reason code
    assert len(gateway.calls) == 2
    assert plan.output_guard == "LLM_SCHEMA_RETRY_EXHAUSTED"
    assert GATEWAY_PROMPT_TRIM_MARKER not in gateway.calls[0]["system_prompt"]


async def test_flag_off_with_guard_disabled_keeps_raw_path():
    gateway = _ScriptedGateway([_valid_goal()])
    brain = CognitionBrain(gateway, output_guard_enabled=False)
    goal = await brain.generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert goal.output_guard == ""
    assert len(gateway.calls) == 1


async def test_explicit_override_false_disables_gateway_even_when_config_on():
    _enable_gateway(max_prompt_chars=200)
    gateway = _ScriptedGateway([_valid_goal()])
    brain = CognitionBrain(gateway, structured_output_gateway_enabled=False)
    assert brain.structured_output_gateway_enabled is False
    goal = await brain.generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert GATEWAY_PROMPT_TRIM_MARKER not in gateway.calls[0]["system_prompt"]


async def test_explicit_override_true_enables_gateway_without_config():
    gateway = _ScriptedGateway([BrainSchemaError("bad"), BrainSchemaError("bad again")])
    brain = CognitionBrain(gateway, structured_output_gateway_enabled=True)
    assert brain.structured_output_gateway_enabled is True
    plan = await brain.plan(_make_context())
    assert plan.output_guard == GUARD_MALFORMED_JSON  # gateway reason code, not the legacy one
    assert len(gateway.calls) == 2


# --- switch ON: valid output path ---------------------------------------------------


async def test_gateway_valid_goal_single_call_unchanged():
    _enable_gateway()
    gateway = _ScriptedGateway([_valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert goal.output_guard == ""
    assert goal.output_guard_report.verdict == "OK"
    assert len(gateway.calls) == 1
    assert GATEWAY_PROMPT_TRIM_MARKER not in gateway.calls[0]["system_prompt"]  # within default cap


async def test_gateway_valid_plan_single_call_unchanged():
    _enable_gateway()
    gateway = _ScriptedGateway([_valid_plan()])
    plan = await CognitionBrain(gateway).plan(_make_context())
    assert plan.objective == "正常计划目标"
    assert plan.output_guard == ""
    assert len(gateway.calls) == 1


# --- switch ON: empty content -------------------------------------------------------


async def test_gateway_empty_content_regeneration_recovers():
    _enable_gateway()
    gateway = _ScriptedGateway([GoalProposal(title="", description=""), _valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert len(gateway.calls) == 2
    assert goal.output_guard_report.retry_count == 1
    assert goal.output_guard_report.degraded_retry_count == 1
    assert "DEGRADED OUTPUT MODE" in gateway.calls[1]["system_prompt"]


async def test_gateway_empty_content_fail_closed_fallback():
    _enable_gateway()
    empty = GoalProposal(title="", description="")
    gateway = _ScriptedGateway([empty, empty])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == CONSERVATIVE_GOAL_TITLE
    assert goal.output_guard == GUARD_MISSING_FIELD
    assert len(gateway.calls) == 2  # at most one bounded regeneration
    assert goal.output_guard_report.consecutive_failures == 1


async def test_gateway_empty_plan_content_fail_closed_fallback():
    _enable_gateway()
    empty = ActionPlan(goal_title="", objective="")
    gateway = _ScriptedGateway([empty, empty])
    plan = await CognitionBrain(gateway).plan(_make_context())
    assert plan.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert plan.output_guard == GUARD_MISSING_FIELD
    assert len(gateway.calls) == 2


# --- switch ON: invalid JSON ---------------------------------------------------------


async def test_gateway_malformed_json_regeneration_recovers():
    _enable_gateway()
    gateway = _ScriptedGateway([BrainSchemaError("simulated malformed JSON"), _valid_plan()])
    plan = await CognitionBrain(gateway).plan(_make_context())
    assert plan.objective == "正常计划目标"
    assert len(gateway.calls) == 2
    assert plan.output_guard_report.retry_count == 1


async def test_gateway_malformed_json_fail_closed_fallback():
    _enable_gateway()
    bad = BrainSchemaError("simulated malformed JSON")
    gateway = _ScriptedGateway([bad, BrainSchemaError("simulated truncated JSON")])
    plan = await CognitionBrain(gateway).plan(_make_context())
    assert plan.objective == CONSERVATIVE_PLAN_OBJECTIVE
    assert plan.output_guard == GUARD_MALFORMED_JSON
    assert len(gateway.calls) == 2  # at most one bounded regeneration


# --- switch ON: timeout budget ---------------------------------------------------------


async def test_gateway_timeout_budget_bounded_then_timeout_fallback():
    _enable_gateway(timeout_seconds=0.1)
    gateway = _ScriptedGateway([_valid_goal(), _valid_goal()], delays=[0.5, 0.5])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.should_act is False
    assert goal.output_guard == TIMEOUT_REASON_CODE
    assert len(gateway.calls) == 2  # bounded: no unbounded retries
    assert goal.output_guard_report.degraded_retry_count == 1


async def test_gateway_timeout_budget_regeneration_recovers():
    _enable_gateway(timeout_seconds=0.1)
    gateway = _ScriptedGateway([_valid_goal()], delays=[0.5, 0.0])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert len(gateway.calls) == 2
    assert "TIMEOUT RECOVERY MODE" in gateway.calls[1]["system_prompt"]
    assert goal.output_guard_report.degraded_retry_count == 1


# --- switch ON: prompt length trimming on the generation path ---------------------------


async def test_gateway_trims_long_system_prompt():
    _enable_gateway(max_prompt_chars=300)
    gateway = _ScriptedGateway([_valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    received = gateway.calls[0]["system_prompt"]
    assert GATEWAY_PROMPT_TRIM_MARKER in received
    assert len(received) <= 300 + 120


async def test_gateway_trimming_does_not_break_regeneration():
    _enable_gateway(max_prompt_chars=300)
    gateway = _ScriptedGateway([GoalProposal(title="", description=""), _valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert GATEWAY_PROMPT_TRIM_MARKER in gateway.calls[0]["system_prompt"]
    assert GATEWAY_PROMPT_TRIM_MARKER in gateway.calls[1]["system_prompt"]


# --- fail-closed circuit still composes with the gateway ----------------------------------


async def test_gateway_fail_closed_circuit_still_arms():
    _enable_gateway()
    empty = GoalProposal(title="", description="")
    gateway = _ScriptedGateway([empty, empty] * 3)
    brain = CognitionBrain(gateway)
    for _ in range(3):
        goal = await brain.generate_goal(_make_context())
        assert goal.output_guard == GUARD_MISSING_FIELD
    assert len(gateway.calls) == 6
    goal = await brain.generate_goal(_make_context())
    assert goal.output_guard == GUARD_FAIL_CLOSED
    assert len(gateway.calls) == 6  # LLM skipped entirely (circuit armed)
