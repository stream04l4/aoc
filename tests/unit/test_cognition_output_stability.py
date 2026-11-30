"""Focused unit tests: bounded output-format stabilization for model-call output.

Covers the post-model-call stabilization contract in app.cognition.preflight
(``stabilize_model_content``) and its wiring in app.cognition.brain
(``CognitionBrain._run_structured_output_gateway`` /
``_stabilize_gateway_candidate``):

  - empty / whitespace-only content is detected, then at most ONE compact
    retry runs (compact-prompt rule, same schema) — then recovery or a
    deterministic fail-closed fallback, never a second retry;
  - unclosed JSON / unbalanced brackets / truncated structures get the
    bounded deterministic structured repair (no invented content, no size
    amplification) and pass validation WITHOUT any retry;
  - normal non-empty closed output passes through unchanged: no repair, no
    extra retry, same single LLM call;
  - gateway switch OFF (default): the original model-call path stays
    completely unchanged (rollback path).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainSchemaError,
    CognitiveContext,
    GoalProposal,
    OutputGuardReport,
)
from app.cognition.preflight import (
    CONSERVATIVE_GOAL_TITLE,
    GUARD_EMPTY,
    GUARD_MALFORMED_JSON,
    GUARD_OK,
    STAB_EMPTY,
    STAB_OK,
    STAB_REPAIRED,
    STAB_UNRECOVERABLE,
    STRUCTURED_OUTPUT_GATEWAY_ENV,
    StructuredOutputGatewayConfig,
    is_structured_output_gateway_enabled,
    reset_goal_plan_guard_config,
    reset_structured_output_gateway_config,
    set_structured_output_gateway_config,
    stabilize_model_content,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation

COMPACT_RETRY_MARKER = "DEGRADED OUTPUT MODE"
UNCLOSED_GOAL_JSON = (
    '{"title": "探索输出稳定性", "description": "验证有界修复", '
    '"drive_type": "curiosity", "rationale": "trunc'
)
UNBALANCED_PLAN_JSON = (
    '{"goal_title": "正常目标", "objective": "验证有界修复", "description": "只读计划", '
    '"verification": [{"kind": "read_only"'
)
CLOSED_GOAL_JSON = '{"title": "正常目标", "description": "正常描述", "drive_type": "curiosity"}'
TRUNC_BEFORE_CONTENT_JSON = '{"title": "'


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


# --- pure stabilizer: empty content detection ---------------------------------


def test_stabilize_detects_empty_and_whitespace_only():
    for raw in ("", "   \t\n ", None):
        stab = stabilize_model_content(raw, kind="goal")
        assert stab.status == STAB_EMPTY
        assert stab.json_text == ""
        assert any("empty or whitespace-only" in note for note in stab.notes)


def test_stabilize_parseable_json_without_content_is_empty():
    stab = stabilize_model_content('{"title": "", "description": "  "}', kind="goal")
    assert stab.status == STAB_EMPTY
    stab_plan = stabilize_model_content('{"goal_title": "x", "objective": ""}', kind="plan")
    assert stab_plan.status == STAB_EMPTY


# --- pure stabilizer: normal closed output ------------------------------------


def test_stabilize_valid_closed_output_is_ok():
    stab = stabilize_model_content(CLOSED_GOAL_JSON, kind="goal")
    assert stab.status == STAB_OK
    data = json.loads(stab.json_text)
    assert data["title"] == "正常目标"
    assert data["description"] == "正常描述"


def test_stabilize_valid_closed_output_inside_fence_is_ok():
    stab = stabilize_model_content(f"```json\n{CLOSED_GOAL_JSON}\n```", kind="goal")
    assert stab.status == STAB_OK
    assert json.loads(stab.json_text)["title"] == "正常目标"


# --- pure stabilizer: bounded structured repair --------------------------------


def test_stabilize_unclosed_json_gets_bounded_repair():
    stab = stabilize_model_content(UNCLOSED_GOAL_JSON, kind="goal")
    assert stab.status == STAB_REPAIRED
    data = json.loads(stab.json_text)
    assert isinstance(data, dict)
    # content preserved, nothing invented
    assert data["title"] == "探索输出稳定性"
    assert data["description"] == "验证有界修复"
    assert data["drive_type"] == "curiosity"
    # bounded: repair only closes the structure, never amplifies it
    assert len(stab.json_text) <= len(UNCLOSED_GOAL_JSON) + 16


def test_stabilize_unbalanced_brackets_get_bounded_repair():
    stab = stabilize_model_content(UNBALANCED_PLAN_JSON, kind="plan")
    assert stab.status == STAB_REPAIRED
    data = json.loads(stab.json_text)
    assert data["goal_title"] == "正常目标"
    assert data["objective"] == "验证有界修复"
    assert len(stab.json_text) <= len(UNBALANCED_PLAN_JSON) + 16


def test_stabilize_truncated_before_content_is_unrecoverable():
    stab = stabilize_model_content(TRUNC_BEFORE_CONTENT_JSON, kind="goal")
    assert stab.status == STAB_UNRECOVERABLE
    stab2 = stabilize_model_content("no json at all here", kind="goal")
    assert stab2.status == STAB_UNRECOVERABLE


# --- brain wiring: empty content -> at most one compact retry ------------------


async def test_empty_raw_content_one_compact_retry_recovers():
    _enable_gateway()
    gateway = _ScriptedGateway(["", _valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert len(gateway.calls) == 2  # initial call + exactly ONE compact retry
    report = goal.output_guard_report
    assert report.retry_count == 1
    assert report.degraded_retry_count == 1
    assert report.repair_count == 0
    # compact retry keeps the original format requirements (same schema,
    # original prompt base) and appends the compact-output rule only
    first_prompt = gateway.calls[0]["system_prompt"]
    assert gateway.calls[1]["system_prompt"].startswith(first_prompt)
    assert COMPACT_RETRY_MARKER in gateway.calls[1]["system_prompt"]
    assert gateway.calls[1]["schema_cls"] is GoalProposal


async def test_empty_raw_content_retry_also_empty_fails_closed_after_single_retry():
    _enable_gateway()
    gateway = _ScriptedGateway(["", "   "])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == CONSERVATIVE_GOAL_TITLE
    assert goal.output_guard == GUARD_EMPTY
    assert len(gateway.calls) == 2  # at most ONE retry, no infinite loop
    assert goal.output_guard_report.retry_count == 1


# --- brain wiring: unclosed / truncated -> bounded repair, no retry ------------


async def test_unclosed_truncated_json_repaired_without_retry():
    _enable_gateway()
    gateway = _ScriptedGateway([UNCLOSED_GOAL_JSON])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "探索输出稳定性"
    assert goal.description == "验证有界修复"
    assert len(gateway.calls) == 1  # repair replaces the retry entirely
    assert goal.output_guard_report.retry_count == 0
    assert goal.output_guard_report.degraded_retry_count == 0
    assert goal.output_guard_report.repair_count == 1
    assert goal.output_guard_report.verdict == GUARD_OK


async def test_unbalanced_brackets_plan_repaired_without_retry():
    _enable_gateway()
    gateway = _ScriptedGateway([UNBALANCED_PLAN_JSON])
    plan = await CognitionBrain(gateway).plan(_make_context())
    assert plan.objective == "验证有界修复"
    assert len(gateway.calls) == 1
    assert plan.output_guard_report.retry_count == 0
    assert plan.output_guard_report.repair_count == 1


async def test_unrecoverable_truncation_retried_once_then_recovers():
    _enable_gateway()
    gateway = _ScriptedGateway([TRUNC_BEFORE_CONTENT_JSON, _valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert len(gateway.calls) == 2  # bounded repair failed -> exactly ONE compact retry
    assert goal.output_guard_report.retry_count == 1
    assert goal.output_guard_report.repair_count == 0
    assert COMPACT_RETRY_MARKER in gateway.calls[1]["system_prompt"]


async def test_unrecoverable_truncation_retry_fails_is_bounded():
    _enable_gateway()
    gateway = _ScriptedGateway([TRUNC_BEFORE_CONTENT_JSON, "garbage no json"])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == CONSERVATIVE_GOAL_TITLE
    assert goal.output_guard == GUARD_MALFORMED_JSON
    assert len(gateway.calls) == 2  # no third call: retries are bounded to one
    assert goal.output_guard_report.retry_count == 1


# --- brain wiring: normal closed output -> unchanged, no extra retry -----------


async def test_normal_closed_model_output_unchanged_no_retry():
    _enable_gateway()
    gateway = _ScriptedGateway([_valid_goal()])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert len(gateway.calls) == 1
    report = goal.output_guard_report
    assert report.retry_count == 0
    assert report.degraded_retry_count == 0
    assert report.repair_count == 0
    assert report.verdict == GUARD_OK
    assert goal.output_guard == ""


async def test_normal_closed_raw_json_output_unchanged_no_retry():
    _enable_gateway()
    gateway = _ScriptedGateway([CLOSED_GOAL_JSON])
    goal = await CognitionBrain(gateway).generate_goal(_make_context())
    assert goal.title == "正常目标"
    assert len(gateway.calls) == 1
    assert goal.output_guard_report.retry_count == 0
    assert goal.output_guard_report.repair_count == 0


# --- rollback semantics: switch OFF keeps the original model-call path ---------


def test_gateway_stabilization_inactive_by_default():
    assert is_structured_output_gateway_enabled() is False
    assert StructuredOutputGatewayConfig().enabled is False
    brain = CognitionBrain(_ScriptedGateway([_valid_goal()]))
    assert brain.structured_output_gateway_enabled is False


def test_stabilize_candidate_helper_never_mutates_normal_or_odd_candidates():
    brain = CognitionBrain(_ScriptedGateway([_valid_goal()]))
    report = OutputGuardReport()
    normal = _valid_goal()
    assert brain._stabilize_gateway_candidate(normal, kind="goal", report=report) is normal
    assert report.repair_count == 0 and report.retry_count == 0
    odd = 12345  # non-JSON candidate: passes through untouched, never raises
    assert brain._stabilize_gateway_candidate(odd, kind="goal", report=report) is odd
    assert report.repair_count == 0 and report.retry_count == 0
    assert brain._stabilize_gateway_candidate(None, kind="goal", report=report) is None


def test_stabilize_candidate_helper_replaces_truncated_candidate():
    brain = CognitionBrain(_ScriptedGateway([_valid_goal()]))
    report = OutputGuardReport()
    repaired = brain._stabilize_gateway_candidate(UNCLOSED_GOAL_JSON, kind="goal", report=report)
    assert isinstance(repaired, dict)
    assert repaired["title"] == "探索输出稳定性"
    assert report.repair_count == 1
    assert report.retry_count == 0
