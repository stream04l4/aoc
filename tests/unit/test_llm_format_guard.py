"""Focused unit tests: feature-flagged LLM output format guard (default OFF).

Covers the format-guard contract in app.cognition.interfaces (verdicts and
classification), app.cognition.context_compactor (retry shortening), and the
generate_goal / plan wiring in app.cognition.brain with a deterministic
scripted gateway (no network):
  - flag OFF (default): original parsing path unchanged (no rule injected,
    schema errors propagate exactly as before)
  - flag ON, normal closed output    -> OK verdict, content preserved, 1 call
  - flag ON, empty / whitespace-only -> stable diagnostic failure, no retry
  - flag ON, unclosed JSON/Markdown  -> one bounded retry, shortened context
  - flag ON, overlong output         -> one bounded retry, shortened context
  - flag ON, retry success           -> RETRY_OK verdict
  - flag ON, retry failure           -> RETRY_EXHAUSTED stable diagnostic
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.cognition.brain import CognitionBrain
from app.cognition.context_compactor import estimate_payload_chars, shorten_context_for_retry
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainSchemaError,
    CognitiveContext,
    GoalProposal,
    LLMFormatGuardConfig,
    LLM_FORMAT_GUARD_ENV,
    FORMAT_GUARD_EMPTY,
    FORMAT_GUARD_OK,
    FORMAT_GUARD_OVER_LENGTH,
    FORMAT_GUARD_PARSE_ERROR,
    FORMAT_GUARD_RETRY_EXHAUSTED,
    FORMAT_GUARD_RETRY_OK,
    FORMAT_GUARD_UNCLOSED,
    check_format_guard_output,
    get_llm_format_guard_config,
    is_llm_format_guard_enabled,
    reset_llm_format_guard_config,
    set_llm_format_guard_config,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation

EMPTY_ERR = BrainSchemaError(
    "Operation 'generate_goal' failed schema validation after 2 attempt(s): "
    "Expecting value: line 1 column 1 (char 0)"
)
UNCLOSED_ERR = BrainSchemaError(
    "Operation 'generate_goal' failed schema validation after 2 attempt(s): "
    "Unterminated string starting at: line 1 column 30 (char 29)"
)
UNCLOSED_PLAN_ERR = BrainSchemaError(
    "Operation 'plan' failed schema validation after 2 attempt(s): "
    "Expecting ',' delimiter: line 1 column 50 (char 49)"
)


@pytest.fixture(autouse=True)
def _reset_format_guard(monkeypatch):
    reset_llm_format_guard_config()
    monkeypatch.delenv(LLM_FORMAT_GUARD_ENV, raising=False)
    yield
    reset_llm_format_guard_config()
    monkeypatch.delenv(LLM_FORMAT_GUARD_ENV, raising=False)


def _enable_guard(monkeypatch) -> None:
    monkeypatch.setenv(LLM_FORMAT_GUARD_ENV, "1")
    assert is_llm_format_guard_enabled()


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic in-memory gateway: replays scripted returns/exceptions
    and records every call for assertions."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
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
        self.calls.append(
            {"operation": operation, "system_prompt": system_prompt, "user_payload": user_payload}
        )
        if not self.script:
            raise AssertionError("scripted gateway: call budget exhausted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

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
        memories=[
            {
                "memory_type": "episodic",
                "title": f"记忆{i}",
                "summary": "长文摘要内容" * 25,
                "importance": 0.8,
            }
            for i in range(6)
        ],
        active_hypotheses=[
            {"key": f"h{i}", "claim": "假设文本" * 30, "verification_hint": "验证方式"}
            for i in range(4)
        ],
    )


# --- flag semantics -------------------------------------------------------------

def test_flag_defaults_to_off_and_config_defaults():
    assert not is_llm_format_guard_enabled()
    cfg = get_llm_format_guard_config()
    assert cfg.enabled is False
    assert cfg.max_retries == 1


# --- flag OFF: original parsing path stays unchanged -----------------------------

async def test_flag_off_normal_output_passthrough():
    gw = _ScriptedGateway([GoalProposal(title="原始目标", description="原始描述", drive_type="curiosity")])
    brain = CognitionBrain(gw)
    assert brain.llm_format_guard_enabled is False
    proposal = await brain.generate_goal(_make_context())
    assert proposal.title == "原始目标"
    assert proposal.output_guard == ""
    assert len(gw.calls) == 1
    assert "OUTPUT FORMAT GUARD" not in gw.calls[0]["system_prompt"]


async def test_flag_off_schema_error_propagates_original_parsing():
    gw = _ScriptedGateway([EMPTY_ERR, UNCLOSED_PLAN_ERR])
    # Isolate the true original (pre-V5.5) raw parsing path: the unrelated
    # output-guard switch (default ON in this codebase) would otherwise
    # swallow schema errors in its own bounded retry loop.
    brain = CognitionBrain(gw, output_guard_enabled=False, structured_output_gateway_enabled=False)
    with pytest.raises(BrainSchemaError):
        await brain.generate_goal(_make_context())
    with pytest.raises(BrainSchemaError):
        await brain.plan(_make_context())


# --- flag ON: normal output -------------------------------------------------------

async def test_flag_on_normal_goal_output_ok(monkeypatch):
    _enable_guard(monkeypatch)
    gw = _ScriptedGateway([GoalProposal(title="正常目标", description="正常描述", drive_type="curiosity")])
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())
    assert proposal.title == "正常目标"
    assert proposal.output_guard == FORMAT_GUARD_OK
    report = proposal.output_guard_report
    assert report.verdict == FORMAT_GUARD_OK
    assert report.retry_count == 0
    assert report.degraded_retry_count == 0
    assert len(gw.calls) == 1
    prompt = gw.calls[0]["system_prompt"]
    assert "OUTPUT FORMAT GUARD (strict, enforced)" in prompt
    assert "closed JSON object" in prompt


async def test_flag_on_normal_plan_output_ok(monkeypatch):
    _enable_guard(monkeypatch)
    valid = ActionPlan(
        goal_title="正常目标",
        objective="正常计划目标",
        execution_mode="brain_research",
        assigned_agent="brain_research",
        permission_level="L0",
    )
    gw = _ScriptedGateway([valid])
    brain = CognitionBrain(gw)
    plan_obj = await brain.plan(_make_context())
    assert plan_obj.objective == "正常计划目标"
    assert plan_obj.output_guard == FORMAT_GUARD_OK
    assert plan_obj.output_guard_report.verdict == FORMAT_GUARD_OK
    assert plan_obj.output_guard_report.retry_count == 0
    assert len(gw.calls) == 1
    assert "OUTPUT FORMAT GUARD (strict, enforced)" in gw.calls[0]["system_prompt"]


# --- flag ON: empty output -> stable diagnostic failure, no retry -----------------

async def test_flag_on_empty_goal_output_stable_failure_no_retry(monkeypatch):
    _enable_guard(monkeypatch)
    gw = _ScriptedGateway([EMPTY_ERR])
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())  # must not raise
    assert proposal.should_act is False
    assert proposal.output_guard == FORMAT_GUARD_EMPTY
    assert proposal.drive_type == "curiosity"
    report = proposal.output_guard_report
    assert report.verdict == FORMAT_GUARD_EMPTY
    assert report.consecutive_failures == 1
    assert len(gw.calls) == 1  # empty output never retries
    assert proposal.expected_outcome["degrade_reason"] == FORMAT_GUARD_EMPTY


async def test_flag_on_empty_plan_output_stable_failure_no_retry(monkeypatch):
    _enable_guard(monkeypatch)
    empty_plan_err = BrainSchemaError(
        "Operation 'plan' failed schema validation after 2 attempt(s): "
        "Expecting value: line 1 column 1 (char 0)"
    )
    gw = _ScriptedGateway([empty_plan_err])
    brain = CognitionBrain(gw)
    plan_obj = await brain.plan(_make_context())  # must not raise
    assert plan_obj.should_execute is False
    assert plan_obj.output_guard == FORMAT_GUARD_EMPTY
    assert plan_obj.goal_title == "正常目标"
    assert len(gw.calls) == 1


# --- flag ON: unclosed JSON/Markdown -> one bounded retry --------------------------

async def test_flag_on_unclosed_json_retry_success_goal(monkeypatch):
    _enable_guard(monkeypatch)
    valid = GoalProposal(title="重试成功目标", description="重试成功描述", drive_type="curiosity")
    gw = _ScriptedGateway([UNCLOSED_ERR, valid])
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())
    assert proposal.title == "重试成功目标"
    assert proposal.output_guard == FORMAT_GUARD_RETRY_OK
    report = proposal.output_guard_report
    assert report.verdict == FORMAT_GUARD_RETRY_OK
    assert report.retry_count == 1
    assert report.degraded_retry_count == 1
    assert len(gw.calls) == 2
    first_prompt = gw.calls[0]["system_prompt"]
    second_prompt = gw.calls[1]["system_prompt"]
    assert "OUTPUT FORMAT GUARD RETRY" in second_prompt
    assert FORMAT_GUARD_UNCLOSED in second_prompt
    assert "OUTPUT FORMAT GUARD RETRY" not in first_prompt
    # background context was shortened for the retry
    assert len(gw.calls[0]["user_payload"]["active_hypotheses"]) == 4
    assert len(gw.calls[1]["user_payload"]["active_hypotheses"]) == 2
    assert estimate_payload_chars(gw.calls[1]["user_payload"]) < estimate_payload_chars(
        gw.calls[0]["user_payload"]
    )


async def test_flag_on_unclosed_json_retry_failure_goal(monkeypatch):
    _enable_guard(monkeypatch)
    gw = _ScriptedGateway([UNCLOSED_ERR, UNCLOSED_ERR])
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())  # must not raise
    assert proposal.should_act is False
    assert proposal.output_guard == FORMAT_GUARD_RETRY_EXHAUSTED
    assert proposal.output_guard_report.verdict == FORMAT_GUARD_RETRY_EXHAUSTED
    assert len(gw.calls) == 2  # bounded: initial call + at most one retry


async def test_flag_on_unclosed_json_retry_failure_plan(monkeypatch):
    _enable_guard(monkeypatch)
    gw = _ScriptedGateway([UNCLOSED_PLAN_ERR, UNCLOSED_PLAN_ERR])
    brain = CognitionBrain(gw)
    plan_obj = await brain.plan(_make_context())  # must not raise
    assert plan_obj.should_execute is False
    assert plan_obj.output_guard == FORMAT_GUARD_RETRY_EXHAUSTED
    assert plan_obj.goal_title == "正常目标"
    assert plan_obj.execution_mode == "brain_research"
    assert plan_obj.permission_level == "L0"
    assert plan_obj.output_guard_report.retry_count == 1
    # plan background (memories) shortened for the retry
    assert len(gw.calls[0]["user_payload"]["memories"]) == 5
    assert len(gw.calls[1]["user_payload"]["memories"]) == 2
    assert estimate_payload_chars(gw.calls[1]["user_payload"]) < estimate_payload_chars(
        gw.calls[0]["user_payload"]
    )


# --- flag ON: overlong output -------------------------------------------------------

async def test_flag_on_overlong_output_retries_and_recovers(monkeypatch):
    _enable_guard(monkeypatch)
    set_llm_format_guard_config(LLMFormatGuardConfig(enabled=True, max_goal_chars=1000))
    oversized = GoalProposal(title="超长目标", description="超长描述" * 500, drive_type="curiosity")
    assert len(oversized.model_dump_json()) > 1000
    valid = GoalProposal(title="简短目标", description="简短描述", drive_type="curiosity")
    gw = _ScriptedGateway([oversized, valid])
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())
    assert proposal.title == "简短目标"
    assert proposal.output_guard == FORMAT_GUARD_RETRY_OK
    assert proposal.output_guard_report.retry_count == 1
    assert len(gw.calls) == 2


async def test_flag_on_overlong_output_retry_exhausted(monkeypatch):
    _enable_guard(monkeypatch)
    set_llm_format_guard_config(LLMFormatGuardConfig(enabled=True, max_goal_chars=1000))
    oversized = GoalProposal(title="超长目标", description="超长描述" * 500, drive_type="curiosity")
    gw = _ScriptedGateway([oversized, oversized])
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())  # must not raise
    assert proposal.should_act is False
    assert proposal.output_guard == FORMAT_GUARD_RETRY_EXHAUSTED
    assert proposal.output_guard_report.retry_count == 1
    assert len(gw.calls) == 2


# --- classifier / detector unit coverage --------------------------------------------

def test_check_format_guard_output_verdicts():
    assert check_format_guard_output("", limit=1000).verdict == FORMAT_GUARD_EMPTY
    assert check_format_guard_output("   \n\t ", limit=1000).verdict == FORMAT_GUARD_EMPTY
    assert check_format_guard_output("x" * 2000, limit=1000).verdict == FORMAT_GUARD_OVER_LENGTH
    assert (
        check_format_guard_output('{"title": "t", "description": "d"', limit=1000).verdict
        == FORMAT_GUARD_UNCLOSED
    )
    # unclosed markdown code fence
    assert (
        check_format_guard_output('```json\n{"title": "t", "description": "d"}\n', limit=1000).verdict
        == FORMAT_GUARD_UNCLOSED
    )
    # unclosed inline code
    assert check_format_guard_output("use `unterminated code", limit=1000).verdict == FORMAT_GUARD_UNCLOSED
    ok = check_format_guard_output(
        '{"title": "t", "description": "d"}', limit=1000, required_fields=("title", "description")
    )
    assert ok.verdict == FORMAT_GUARD_OK and ok.ok
    fenced = check_format_guard_output(
        '```json\n{"title": "t", "description": "d"}\n```',
        limit=1000,
        required_fields=("title", "description"),
    )
    assert fenced.verdict == FORMAT_GUARD_OK
    missing = check_format_guard_output('{"title": ""}', limit=1000, required_fields=("title", "description"))
    assert missing.verdict == FORMAT_GUARD_PARSE_ERROR
    assert check_format_guard_output("hello world", limit=1000).verdict == FORMAT_GUARD_PARSE_ERROR
    assert check_format_guard_output("[1, 2, 3]", limit=1000).verdict == FORMAT_GUARD_PARSE_ERROR
    # overlong wins over structure checks (length cap is the hard bound)
    assert check_format_guard_output('{"a": "' + "x" * 5000 + '"}', limit=1000).verdict == FORMAT_GUARD_OVER_LENGTH


async def test_max_retries_zero_disables_retry(monkeypatch):
    _enable_guard(monkeypatch)
    set_llm_format_guard_config(LLMFormatGuardConfig(enabled=True, max_retries=0))
    gw = _ScriptedGateway(
        [UNCLOSED_ERR, GoalProposal(title="不应被调用", description="x", drive_type="curiosity")]
    )
    brain = CognitionBrain(gw)
    proposal = await brain.generate_goal(_make_context())
    assert proposal.output_guard == FORMAT_GUARD_UNCLOSED
    assert proposal.should_act is False
    assert len(gw.calls) == 1


# --- shorten_context_for_retry ---------------------------------------------------------

def test_shorten_context_for_retry_bounds_background():
    payload = {
        "selected_drive": "curiosity",
        "decision_reason": "a" * 500,
        "drives": [{"key": "d1", "description": "b" * 300}],
        "memories": [{"title": f"m{i}", "summary": "s" * 300} for i in range(6)],
        "budget_remaining": {"daily_tasks": 10},
    }
    snapshot = copy.deepcopy(payload)
    out = shorten_context_for_retry(payload)
    assert out is not payload
    assert payload == snapshot, "input payload must not be mutated"
    assert len(out["drives"]) == 1  # essentials keep full item count
    assert len(out["drives"][0]["description"]) <= 121
    assert len(out["memories"]) == 2  # background lists capped to keep_items
    assert len(out["memories"][0]["summary"]) <= 121
    assert out["budget_remaining"] == {"daily_tasks": 10}
    assert len(out["decision_reason"]) <= 121
    assert estimate_payload_chars(out) < estimate_payload_chars(payload)
    assert shorten_context_for_retry(None) == {}
