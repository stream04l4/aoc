"""V5.4 self-edit (evo-g1-9f46b381): bounded, rollback-able LLM output protection.

Focused unit tests for the unified output guard covering the three protected
structured LLM calls (goal generation, planning, brain-native research).

Fixtures cover the three required sample classes:
  - EMPTY content    -> auto prompt shortening + bounded retries (<= 2)
  - TRUNCATED text   -> detection, breaker after consecutive failures, fallback template,
                        retry count drops to zero once the breaker is open
  - NORMAL text      -> output parses, no extra retries (no degradation)
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    ActionPlan,
    BrainResearchOutput,
    BrainSchemaError,
    CognitiveContext,
    GoalProposal,
    LLMUsage,
    OutputProtectionConfig,
    OutputProtector,
    ResearchSynthesisContext,
    classify_llm_output_defect,
    detect_raw_text_defect,
    enforce_output_length,
    shorten_payload,
    shorten_prompt,
)
from app.cognition.llm_adapter import OpenAICompatibleLLMAdapter
from app.cognition.preflight import protected_output_preflight, sanitize_output_protection_config
from app.core.config import LLMSettings
from app.drives.interfaces import DriveDecision, DriveState
from app.perception.interfaces import Observation

# ---------------------------------------------------------------------------
# Sample fixtures: empty / truncated / normal
# ---------------------------------------------------------------------------

EMPTY_RAW = ""
EMPTY_ERROR_MSG = "Expecting value: line 1 column 1 (char 0)"
TRUNCATED_RAW = '{"synthesis_markdown": "only half of the memo'
TRUNC_ERROR_MSG = "Unterminated string starting at: line 1 column 22 (char 21)"

RESEARCH_NORMAL = {
    "key_findings": ["Vector search tradeoff A", "Vector search tradeoff B"],
    "synthesis_markdown": "# Memo\nContext -> Findings -> Takeaways",
    "open_questions": ["follow-up question"],
    "recommended_actions": ["done"],
    "cited_sources": ["https://example.com/a"],
    "confidence": 0.8,
}

GOAL_NORMAL = {
    "should_act": True,
    "title": "Study vector search tradeoffs",
    "description": "Read three sources and synthesize notes",
    "drive_type": "curiosity",
    "predicted_ig": 0.4,
    "rationale": "knowledge gap",
}

PLAN_NORMAL = {
    "should_execute": True,
    "goal_title": "Study vector search tradeoffs",
    "objective": "Research vector search tradeoffs and write structured notes",
    "execution_mode": "codex",
    "assigned_agent": "codex",
    "permission_level": "L1",
}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class ScriptedGateway(LLMGatewayInterface):
    """Fake LLM gateway: returns scripted parsed models or raises scripted BrainSchemaError."""

    def __init__(self, script: list[tuple[str, Any]]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def complete_structured(
        self,
        operation: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_cls: type[Any],
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {
                "operation": operation,
                "system_prompt": system_prompt,
                "user_payload": dict(user_payload),
            }
        )
        kind, value = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if kind == "error":
            raise BrainSchemaError(
                f"Operation '{operation}' failed schema validation after 1 attempt(s): {value}"
            )
        return schema_cls.model_validate(value)

    async def health_check(self) -> dict[str, Any]:
        return {"available": True}

    async def record_external_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


def _mock_client(state: dict[str, Any], responses: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        body = json.loads(request.content.decode())
        state["prompts"].append(next(m["content"] for m in body["messages"] if m["role"] == "system"))
        content = responses[min(state["n"] - 1, len(responses) - 1)]
        return httpx.Response(
            200,
            json={
                "model": "m",
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
            },
            request=request,
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _research_context() -> ResearchSynthesisContext:
    return ResearchSynthesisContext(
        goal_title="Study vector search tradeoffs",
        objective="produce a grounded memo",
        prefetched_evidence=[{"tool_name": "web_search", "excerpt": "evidence excerpt"}],
    )


def _cognitive_context() -> CognitiveContext:
    obs = Observation()
    drives = [DriveState(drive_type="curiosity", satisfaction=0.3, urgency=0.7, confidence=0.9)]
    return CognitiveContext(
        observation=obs,
        drives=drives,
        decision=DriveDecision(selected_drive="curiosity", priority_score=0.5, reason="gap"),
    )


# ---------------------------------------------------------------------------
# Pure helper checks (empty / truncated / normal samples)
# ---------------------------------------------------------------------------


def test_detect_raw_text_defect_covers_three_samples():
    assert detect_raw_text_defect(EMPTY_RAW) == "empty"
    assert detect_raw_text_defect("   \n") == "empty"
    assert detect_raw_text_defect(TRUNCATED_RAW) == "truncated"
    assert detect_raw_text_defect('{"a": {"b": 1}') == "truncated"
    assert detect_raw_text_defect(json.dumps(RESEARCH_NORMAL)) is None
    assert detect_raw_text_defect("plain prose without json") == "empty"


def test_classify_llm_output_defect_from_error_messages():
    assert classify_llm_output_defect(f"Operation 'x' failed after 3 attempt(s): {EMPTY_ERROR_MSG}") == "empty_content"
    assert classify_llm_output_defect(f"Operation 'x' failed after 3 attempt(s): {TRUNC_ERROR_MSG}") == "truncated"
    assert (
        classify_llm_output_defect("1 validation error for GoalProposal\ntitle\n  Field required")
        == "schema_mismatch"
    )


def test_shorten_prompt_and_payload_bounded():
    long_prompt = "RULE: " + "detail " * 400
    shortened = shorten_prompt(long_prompt, 0.7)
    assert len(shortened) < len(long_prompt)
    assert "[prompt shortened by output protection]" in shortened
    assert shorten_prompt("short prompt") == "short prompt"
    # repeated shortening keeps shrinking
    assert len(shorten_prompt(shortened, 0.7)) < len(shortened)

    payload = {
        "long_list": [f"item-{i}" for i in range(10)],
        "long_text": "x" * 5000,
        "nested": {"kept": True, "tail": "y" * 4000},
    }
    shrunken = shorten_payload(payload, 0.7, max_field_chars=1024)
    assert len(shrunken["long_list"]) == 7  # ceil(10 * 0.7)
    assert len(shrunken["long_text"]) <= 1024
    assert shrunken["nested"]["kept"] is True
    assert len(shrunken["nested"]["tail"]) <= 1024
    assert shorten_payload([], 0.7) == []


# ---------------------------------------------------------------------------
# EMPTY content: auto prompt shortening + bounded retry, then recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_content_triggers_shortened_retry_and_recovers():
    state: dict[str, Any] = {"n": 0, "prompts": []}
    # first call returns EMPTY content, second returns the normal JSON sample
    async with _mock_client(state, [EMPTY_RAW, json.dumps(RESEARCH_NORMAL)]) as client:
        adapter = OpenAICompatibleLLMAdapter(
            LLMSettings(base_url="http://mock/v1", model="m", max_schema_retries=0),
            http_client=client,
        )
        brain = CognitionBrain(adapter)
        result = await brain.synthesize_research(_research_context())

    assert isinstance(result, BrainResearchOutput)
    assert result.synthesis_markdown == RESEARCH_NORMAL["synthesis_markdown"]
    assert result.confidence == 0.8
    # exactly one bounded shortened retry: initial empty call + 1 retry
    assert state["n"] == 2
    assert len(state["prompts"][1]) < len(state["prompts"][0])
    protector = brain._output_protector
    assert protector.retries_used.get("brain_research") == 1
    assert protector.defect_counts.get("brain_research", {}).get("empty_content") == 1
    # success resets consecutive failures (breaker stays closed)
    assert protector.snapshot()["consecutive_failures"].get("brain_research", 0) == 0
    assert not protector.is_broken("brain_research")


# ---------------------------------------------------------------------------
# TRUNCATED text: detection -> bounded retries -> breaker -> fallback, retry drop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_truncated_text_breaker_fallback_and_retry_drop():
    gw = ScriptedGateway([("error", TRUNC_ERROR_MSG)])
    brain = CognitionBrain(gw)
    ctx = _research_context()

    # Calls 1-2: each fails after 1 initial + 2 shortened retries (3 gateway calls each)
    for expected_calls in (3, 6):
        with pytest.raises(BrainSchemaError):
            await brain.synthesize_research(ctx)
        assert len(gw.calls) == expected_calls

    # Breaker trips on the third consecutive failure -> deterministic fallback template
    fallback = await brain.synthesize_research(ctx)
    assert len(gw.calls) == 9  # breaker short-circuited: NO new LLM calls on call #3
    assert isinstance(fallback, BrainResearchOutput)
    assert fallback.confidence == 0.0
    assert fallback.human_brief  # explicit degradation marker
    assert protector_snapshot(brain)["breaker_open"]["brain_research"] is True

    # Retry count DROPS: next call short-circuits with zero gateway calls
    again = await brain.synthesize_research(ctx)
    assert len(gw.calls) == 9
    assert isinstance(again, BrainResearchOutput) and again.confidence == 0.0

    # Prompt shortening actually happened across the bounded retries of call #1
    first_three = [c["system_prompt"] for c in gw.calls[:3]]
    assert len(first_three[0]) > len(first_three[1]) > len(first_three[2])
    assert "[prompt shortened by output protection]" in first_three[1]

    # Retries were bounded: 3 failing calls x 2 shortened retries each
    assert brain._output_protector.retries_used["brain_research"] == 6
    assert brain._output_protector.defect_counts["brain_research"] == {"truncated": 9}


def protector_snapshot(brain: CognitionBrain) -> dict[str, Any]:
    return brain._output_protector.snapshot()


# ---------------------------------------------------------------------------
# NORMAL text: parseable output, zero extra retries (no degradation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normal_outputs_parse_without_regression():
    gw = ScriptedGateway([("ok", GOAL_NORMAL), ("ok", PLAN_NORMAL), ("ok", RESEARCH_NORMAL)])
    brain = CognitionBrain(gw)
    ctx = _cognitive_context()

    goal = await brain.generate_goal(ctx)
    assert isinstance(goal, GoalProposal)
    assert goal.title == GOAL_NORMAL["title"]

    plan = await brain.plan(ctx.model_copy(update={"goal": goal}))
    assert isinstance(plan, ActionPlan)
    assert plan.objective == PLAN_NORMAL["objective"]
    assert plan.permission_level == "L1"

    research = await brain.synthesize_research(_research_context())
    assert isinstance(research, BrainResearchOutput)
    assert research.key_findings == RESEARCH_NORMAL["key_findings"]

    # One gateway call per operation: no retries, no degradation
    assert len(gw.calls) == 3
    assert brain._output_protector.retries_used == {}
    assert brain._output_protector.defect_counts == {}
    assert all(v is False for v in brain._output_protector.snapshot()["breaker_open"].values())

    # Structured JSON output path is preserved: the length/completeness rule is
    # appended by the protection layer (the adapter adds the JSON Schema itself)
    for call in gw.calls:
        assert "OUTPUT PROTECTION RULE" in call["system_prompt"]
    assert [c["operation"] for c in gw.calls] == ["generate_goal", "plan", "brain_research"]


# ---------------------------------------------------------------------------
# Empty required field (valid JSON, empty content) -> bounded shortened retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_required_field_triggers_shortened_retry():
    empty_title_goal = dict(GOAL_NORMAL, title="")
    gw = ScriptedGateway([("ok", empty_title_goal), ("ok", GOAL_NORMAL)])
    brain = CognitionBrain(gw)

    goal = await brain.generate_goal(_cognitive_context())
    assert goal.title == GOAL_NORMAL["title"]
    assert len(gw.calls) == 2
    assert len(gw.calls[1]["system_prompt"]) < len(gw.calls[0]["system_prompt"])
    assert brain._output_protector.defect_counts["generate_goal"] == {"output_defect": 1}
    # legitimate no-op goal (should_act=false, empty title) must NOT be flagged
    verdict = protected_output_preflight(
        "generate_goal", GoalProposal(should_act=False, title=""), OutputProtectionConfig()
    )
    assert verdict.decision == "ACCEPT"


# ---------------------------------------------------------------------------
# Output length cap: over-length text fields are truncated, output stays parseable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlength_output_is_bounded():
    long_research = dict(RESEARCH_NORMAL, synthesis_markdown="x" * 20000)
    gw = ScriptedGateway([("ok", long_research)])
    brain = CognitionBrain(gw)

    result = await brain.synthesize_research(_research_context())
    assert len(gw.calls) == 1  # bounded in place, no retry storm
    assert len(result.synthesis_markdown) <= 8000
    assert result.synthesis_markdown.endswith("...[truncated]")
    assert brain._output_protector.snapshot()["consecutive_failures"].get("brain_research", 0) == 0

    direct = enforce_output_length(
        BrainResearchOutput(synthesis_markdown="y" * 9000), "brain_research", 8000
    )
    assert len(direct.synthesis_markdown) <= 8000


# ---------------------------------------------------------------------------
# Rollback switch: enabled=False restores the original unprotected call path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protection_disabled_restores_original_path():
    gw = ScriptedGateway([("error", EMPTY_ERROR_MSG), ("ok", GOAL_NORMAL)])
    brain = CognitionBrain(gw, output_protection={"enabled": False})
    assert brain._output_protector.enabled is False

    with pytest.raises(BrainSchemaError):
        await brain.generate_goal(_cognitive_context())
    # Original semantics: a single raw call, no shortening retry, no fallback
    assert len(gw.calls) == 1
    assert "OUTPUT PROTECTION RULE" not in gw.calls[0]["system_prompt"]
    assert brain._output_protector.retries_used == {}

    # Rollback via config object too
    brain2 = CognitionBrain(gw, output_protection=OutputProtectionConfig(enabled=False))
    assert brain2._output_protector.enabled is False


# ---------------------------------------------------------------------------
# Preflight deterministic gates & fail-closed config sanitizer
# ---------------------------------------------------------------------------


def test_preflight_output_gate_verdicts():
    assert (
        protected_output_preflight("generate_goal", GoalProposal(should_act=True, title=""), OutputProtectionConfig()).decision
        == "DEGRADED"
    )
    assert (
        protected_output_preflight("generate_goal", GoalProposal(**GOAL_NORMAL), OutputProtectionConfig()).decision
        == "ACCEPT"
    )
    degraded_plan = protected_output_preflight(
        "plan", ActionPlan(should_execute=True, objective="  "), OutputProtectionConfig()
    )
    assert degraded_plan.decision == "DEGRADED"
    assert "PROTECTED_OUTPUT_EMPTY:objective" in degraded_plan.reason_codes
    assert (
        protected_output_preflight("plan", ActionPlan(**PLAN_NORMAL), OutputProtectionConfig()).decision == "ACCEPT"
    )
    overlong = protected_output_preflight(
        "brain_research", BrainResearchOutput(synthesis_markdown="z" * 10000), OutputProtectionConfig()
    )
    assert overlong.decision == "DEGRADED"
    assert "PROTECTED_OUTPUT_OVERLENGTH" in overlong.reason_codes
    # Non-protected operation passes through
    assert protected_output_preflight("assess", "anything", None).decision == "ACCEPT"


def test_sanitize_output_protection_config_is_fail_closed():
    cfg = sanitize_output_protection_config(
        {"max_shorten_retries": 99, "shorten_ratio": 5.0, "failure_breaker_threshold": 0, "enabled": 1}
    )
    assert cfg.max_shorten_retries == 2  # hard-capped
    assert cfg.shorten_ratio == 1.0
    assert cfg.failure_breaker_threshold == 1
    assert cfg.enabled is True

    default = sanitize_output_protection_config(None)
    assert default.enabled is True and default.max_shorten_retries == 2

    rollback = sanitize_output_protection_config({"enabled": False})
    assert rollback.enabled is False

    garbage = sanitize_output_protection_config("not-a-config")
    assert isinstance(garbage, OutputProtectionConfig) and garbage.enabled is True


def test_output_protector_success_resets_breaker():
    protector = OutputProtector(OutputProtectionConfig(failure_breaker_threshold=2, breaker_reset_seconds=0))
    assert protector.on_failure("plan") is False
    assert protector.on_failure("plan") is True
    assert protector.is_broken("plan") is True
    protector.on_success("plan")
    assert protector.is_broken("plan") is False
