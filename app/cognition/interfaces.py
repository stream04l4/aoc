"""Cognition / Brain interfaces (task book section 6).

The Brain is strictly advisory: it receives immutable snapshots and returns
Pydantic-validated proposals. It NEVER holds DB sessions, policy mutators,
or agent execution handles.
"""

from __future__ import annotations

import math
import time
from abc import ABC, abstractmethod
from typing import Any, Callable

from pydantic import BaseModel, Field, field_validator

from app.core.enums import MemoryType, PermissionLevel
from app.drives.interfaces import DriveDecision, DriveState, KnowledgeGap, clamp01
from app.perception.interfaces import Observation


class BrainError(RuntimeError):
    """Base error raised by the Brain / LLM adapter."""


class BrainSchemaError(BrainError):
    """Raised when the LLM fails to produce schema-valid output after retries."""


class LLMUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    model: str = ""


class AssessmentResult(BaseModel):
    summary: str
    anomalies: list[str] = Field(default_factory=list)
    knowledge_gaps: list[KnowledgeGap] = Field(default_factory=list)
    capability_gaps: list[str] = Field(default_factory=list)
    recommended_focus: str = ""
    confidence: float = 0.7
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("confidence")
    @classmethod
    def _clamp_conf(cls, v: float) -> float:
        return clamp01(v)


class GoalProposal(BaseModel):
    should_act: bool = True
    title: str = ""
    description: str = ""
    drive_type: str = ""
    related_key: str | None = None
    success_criteria: list[str] = Field(default_factory=list)
    expected_outcome: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    # V3.1: predicted information gain (0..1) for prediction-error calibration & multi-candidate scoring
    predicted_ig: float = 0.0
    # V3.1: optional 1-2 backup candidate goals (single LLM call, deterministic kernel fallback if primary duplicates)
    alternative_goals: list[dict[str, Any]] = Field(default_factory=list)
    # V3.1: optional lightweight world hypothesis {key, claim, verification_hint} (stored in digital_world_state)
    hypothesis_to_test: dict[str, Any] | None = None
    # V3.1: optional allowlist-governed curiosity source discovery {source_id, sensor_type, url, name}
    discover_world_source: dict[str, Any] | None = None
    # V4.0 M3: optional external exploration topic {topic_key, domain, question}
    exploration_topic: dict[str, Any] | None = None
    # V4.1/V5.0.1: optional interactive outreach to creator Joel ({kind, topic_key, title, message, reason, expected_benefit, options?: [{label, instruction}]})
    message_to_human: dict[str, Any] | None = None
    # V4.2: optional emergent multi-hop investigation action ({action, thread_key?, core_question?, initial_leads?})
    investigation_action: dict[str, Any] | None = None
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("predicted_ig")
    @classmethod
    def _clamp_predicted_ig(cls, v: float) -> float:
        return clamp01(v)


class VerificationSpec(BaseModel):
    """Deterministic check performed by AOC after an external agent finishes."""

    kind: str  # non_empty_output | file_exists | min_output_chars | contains_keywords
    target: str = ""
    min_value: int = 1
    keywords: list[str] = Field(default_factory=list)

    @field_validator("kind")
    @classmethod
    def _normalize_kind(cls, v: str) -> str:
        raw = str(v or "").strip().lower()
        alias_map = {
            "keywords": "contains_keywords",
            "contains_keyword": "contains_keywords",
            "file_contains": "contains_keywords",
        }
        return alias_map.get(raw, str(v or "").strip())


class ActionPlan(BaseModel):
    should_execute: bool = True
    goal_title: str = ""
    objective: str = ""
    description: str = ""
    execution_mode: str = "codex"  # codex | skill_first | brain_research | self_edit
    assigned_agent: str = "codex"
    required_capability: str = "general_task"
    expected_output: str = ""
    timeout_seconds: int = 480
    permission_level: str = PermissionLevel.L0.value
    success_criteria: list[str] = Field(default_factory=list)
    verification: list[VerificationSpec] = Field(default_factory=list)
    # V3.0 M3: optional bounded L0 read-only MCP prefetch tool calls before external Agent dispatch
    mcp_prefetch_calls: list[dict[str, Any]] = Field(default_factory=list)
    # V4.0 M1: optional Skill-first direct invocation ({skill_key, version?, input_data}) bypassing Codex
    skill_invocation: dict[str, Any] | None = None
    # V5.2 M3: optional explicit directed skill refactoring target ({skill_key, canonical_name?, skill_id?, reason?, target_generalization?})
    skill_refactor_target: dict[str, Any] | None = None
    # V5.4: optional autonomous self-edit spec ({target_files, hypothesis, change_summary?, test_targets?, rollback_plan?, queue_key?})
    self_edit_spec: dict[str, Any] | None = None
    # Advisory prediction ONLY — never directly updates drive satisfaction (task book 9.1)
    expected_improvement: float = 0.0
    rationale: str = ""
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("execution_mode", mode="before")
    @classmethod
    def _normalize_execution_mode(cls, v: Any) -> str:
        raw = str(v or "").strip().lower()
        if raw in {"brain_research", "brain", "research_synthesis", "direct_research", "native_research"}:
            return "brain_research"
        if raw in {"skill_first", "skill", "skill_runtime"}:
            return "skill_first"
        if raw in {"self_edit", "self_evolve", "code_evolution", "edit_self"}:
            return "self_edit"
        return "codex"

    @field_validator("permission_level")
    @classmethod
    def _validate_level(cls, v: str) -> str:
        val = str(v).upper().strip()
        if val not in {lv.value for lv in PermissionLevel}:
            return PermissionLevel.L2.value  # conservative fallback for unknown levels
        return val

    @field_validator("timeout_seconds")
    @classmethod
    def _clamp_timeout(cls, v: int) -> int:
        return max(15, min(int(v), 3600))

    @field_validator("expected_improvement")
    @classmethod
    def _clamp_imp(cls, v: float) -> float:
        return max(-1.0, min(1.0, float(v)))


class CognitiveContext(BaseModel):
    observation: Observation
    drives: list[DriveState]
    decision: DriveDecision
    assessment: AssessmentResult | None = None
    goal: GoalProposal | None = None
    memories: list[dict[str, Any]] = Field(default_factory=list)
    available_agents: list[dict[str, Any]] = Field(default_factory=list)
    available_tools: list[dict[str, Any]] = Field(default_factory=list)
    validated_skills: list[dict[str, Any]] = Field(default_factory=list)
    # V3.1: Read-only internal affect snapshot & lightweight unverified/recent world hypotheses
    affect_state: dict[str, Any] | None = None
    active_hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    # V4.0 M3: External self-evolving strategy playbooks & Curiosity anti-internal-loop guidance
    external_playbooks: list[dict[str, Any]] = Field(default_factory=list)
    exploration_guidance: dict[str, Any] | None = None
    # V4.1: Pending creator instructions/replies from Telegram + outreach availability flag
    human_guidance: list[dict[str, Any]] = Field(default_factory=list)
    human_outreach_available: bool = False
    # V4.2: Active multi-hop investigation threads & organically discovered external channels
    active_investigations: list[dict[str, Any]] = Field(default_factory=list)
    discovered_channels: list[dict[str, Any]] = Field(default_factory=list)
    # V5.1 M2: Gentle conversational goal hints adopted by social reflection (non-binding inspiration)
    social_goal_hints: list[dict[str, Any]] = Field(default_factory=list)
    # V5.2 M1: Feature flag informing CognitionBrain.plan() that brain_research mode is enabled
    brain_research_enabled: bool = False
    # V5.2 M2: Persistent cross-cycle interest portfolio seeded by creator Joel or exploration
    interest_portfolio: list[dict[str, Any]] = Field(default_factory=list)
    # V5.2 M3: Feature flag informing CognitionBrain.plan() that explicit skill refactoring staging is enabled
    explicit_skill_refactor_enabled: bool = False
    # V5.2 M4: Pending open skill refactor queue items injected from MetaReflectionManager
    pending_skill_refactors: list[dict[str, Any]] = Field(default_factory=list)
    # V5.3 M2: Highest-scoring deterministic VALIDATED skill candidate pre-selected for plan()
    top_skill_match: dict[str, Any] | None = None
    # V5.4: Autonomous self-edit capability state & pending queue items
    self_edit_enabled: bool = False
    self_edit_policy_mode: str = "strict"
    pending_self_edits: list[dict[str, Any]] = Field(default_factory=list)
    budget_remaining: dict[str, Any] = Field(default_factory=dict)
    active_goals: list[dict[str, Any]] = Field(default_factory=list)


class EvaluationContext(BaseModel):
    goal: dict[str, Any]
    plan: dict[str, Any]
    execution: dict[str, Any]
    verification_passed: bool
    verification_details: dict[str, Any] = Field(default_factory=dict)
    pre_observation: Observation
    post_observation: Observation


class EvaluationResult(BaseModel):
    goal_achieved: bool = False
    summary: str
    actual_outcome: dict[str, Any] = Field(default_factory=dict)
    information_gain: float = 0.0
    learned_facts: list[str] = Field(default_factory=list)
    acquired_skill: str | None = None
    resolved_topic: str | None = None
    resolved_topics: list[str] = Field(default_factory=list)
    # V3.1: Lightweight hypothesis verification outcome (confirmed ONLY when verification_passed=True)
    hypothesis_key: str | None = None
    hypothesis_verdict: str | None = None  # confirmed | refuted | inconclusive
    # V4.0 M3: Optional external strategy playbook update ({domain, content, change_summary})
    playbook_update: dict[str, Any] | None = None
    # V4.1/V5.0.1: Optional milestone report or blocker outreach to creator Joel ({kind, topic_key, title, message, reason, expected_benefit, options?: [{label, instruction}]})
    message_to_human: dict[str, Any] | None = None
    # V4.2: Optional multi-hop investigation progression & emergent channel/feed update
    investigation_update: dict[str, Any] | None = None
    should_persist_memory: bool = False
    memory_type: str = MemoryType.EPISODIC.value
    memory_importance: float = 0.5
    notes: str = ""
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("hypothesis_verdict")
    @classmethod
    def _validate_hyp_verdict(cls, v: str | None) -> str | None:
        if v is None:
            return None
        val = str(v).strip().lower()
        return val if val in {"confirmed", "refuted", "inconclusive"} else None

    @field_validator("information_gain", "memory_importance")
    @classmethod
    def _clamp_unit(cls, v: float) -> float:
        return clamp01(v)

    @field_validator("memory_type")
    @classmethod
    def _validate_mem_type(cls, v: str) -> str:
        val = str(v).lower().strip()
        if val not in {m.value for m in MemoryType}:
            return MemoryType.EPISODIC.value
        return val


class SocialInboxMessage(BaseModel):
    """Normalized unread natural human message perceived from world_states(kind='human_inbox')."""

    key: str = ""
    sender: str = "joel"
    chat_id: str = ""
    text: str
    message_id: int | None = None
    reply_to_message_id: int | None = None
    received_at: str = ""


class SocialContext(BaseModel):
    """Unified organism state snapshot passed into CognitionBrain.converse()."""

    trigger_source: str = "inbox"  # inbox | deferred_due | proactive_impulse
    now_iso: str = ""
    unread_messages: list[SocialInboxMessage] = Field(default_factory=list)
    due_deferred_replies: list[dict[str, Any]] = Field(default_factory=list)
    recent_dialogue: list[dict[str, Any]] = Field(default_factory=list)
    affect_state: dict[str, Any] | None = None
    drives: list[DriveState] = Field(default_factory=list)
    dominant_drive: str = ""
    busy_focus_level: float = 0.0
    current_activity_summary: str = ""
    self_model_summary: dict[str, Any] = Field(default_factory=dict)
    relevant_memories: list[dict[str, Any]] = Field(default_factory=list)
    memory_resonance: float = 0.0
    recent_social_fatigue: float = 0.0
    rhythm_state: dict[str, Any] = Field(default_factory=dict)
    allowed_reaction_emojis: list[str] = Field(default_factory=list)
    proactive_hint: str | None = None

    @field_validator("busy_focus_level", "memory_resonance", "recent_social_fatigue")
    @classmethod
    def _clamp_social_metrics(cls, v: float) -> float:
        return clamp01(v)


class SocialTurnDecision(BaseModel):
    """Structured social reflection decision; private internal_monologue precedes action by design."""

    internal_monologue: str = Field(
        default="",
        description="Private first-person internal thoughts BEFORE choosing action; never sent to Telegram.",
    )
    action: str = Field(
        default="IGNORE",
        description="Action choice: REPLY_NOW | REPLY_LATER | REACT_ONLY | IGNORE",
    )
    reply_text: str | None = None
    reaction_emoji: str | None = None
    defer_minutes: int | None = None
    defer_reason: str | None = None
    adopt_as_goal: bool = False
    adopted_goal_hint: str | None = None
    should_remember: bool = False
    memory_summary: str | None = None
    memory_importance: float = 0.5
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("action")
    @classmethod
    def _normalize_social_action(cls, v: str) -> str:
        raw = str(v or "").strip().upper()
        alias = {
            "REPLY_NOW": "REPLY_NOW",
            "REPLY": "REPLY_NOW",
            "RESPOND": "REPLY_NOW",
            "REPLY_IMMEDIATELY": "REPLY_NOW",
            "SEND": "REPLY_NOW",
            "REPLY_LATER": "REPLY_LATER",
            "DEFER": "REPLY_LATER",
            "LATER": "REPLY_LATER",
            "DELAY": "REPLY_LATER",
            "REACT_ONLY": "REACT_ONLY",
            "REACT": "REACT_ONLY",
            "EMOJI": "REACT_ONLY",
            "REACTION": "REACT_ONLY",
            "IGNORE": "IGNORE",
            "SILENT": "IGNORE",
            "SILENCE": "IGNORE",
            "NONE": "IGNORE",
            "SKIP": "IGNORE",
        }
        return alias.get(raw, "IGNORE")

    @field_validator("defer_minutes")
    @classmethod
    def _clamp_defer_minutes(cls, v: int | None) -> int | None:
        if v is None:
            return None
        return max(1, min(1440, int(v)))

    @field_validator("memory_importance")
    @classmethod
    def _clamp_mem_imp(cls, v: float) -> float:
        return clamp01(v)


class ResearchSynthesisContext(BaseModel):
    """Input snapshot for Brain-Native Research & Synthesis (V5.2 M1)."""

    goal_title: str
    goal_description: str = ""
    objective: str = ""
    success_criteria: list[str] = Field(default_factory=list)
    drive_type: str = "curiosity"
    prefetched_evidence: list[dict[str, Any]] = Field(default_factory=list)
    relevant_memories: list[dict[str, Any]] = Field(default_factory=list)
    active_investigations: list[dict[str, Any]] = Field(default_factory=list)
    human_guidance: list[dict[str, Any]] = Field(default_factory=list)
    audience_note: str = ""


class BrainResearchOutput(BaseModel):
    """Structured synthesis returned directly by CognitionBrain without dispatching Codex (V5.2 M1)."""

    key_findings: list[str] = Field(default_factory=list)
    synthesis_markdown: str = ""
    open_questions: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    cited_sources: list[str] = Field(default_factory=list)
    confidence: float = 0.7
    human_brief: str | None = None
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("confidence")
    @classmethod
    def _clamp_conf(cls, v: float) -> float:
        return clamp01(v)


class MetaReflectionContext(BaseModel):
    """Compact system-wide telemetry snapshot for Periodic Meta-Reflection Critic (V5.2 M4)."""

    now_iso: str = ""
    trigger_reason: str = "interval_elapsed"
    window_hours: int = 12
    goal_stats: dict[str, Any] = Field(default_factory=dict)
    failed_goals: list[dict[str, Any]] = Field(default_factory=list)
    recent_error_events: list[dict[str, Any]] = Field(default_factory=list)
    execution_mode_counts: dict[str, int] = Field(default_factory=dict)
    validated_skills_summary: list[dict[str, Any]] = Field(default_factory=list)
    zero_reuse_skills: list[dict[str, Any]] = Field(default_factory=list)
    stale_draft_count: int = 0
    active_playbooks: list[dict[str, Any]] = Field(default_factory=list)
    topic_diversity_summary: dict[str, Any] = Field(default_factory=dict)
    l2_proposal_allowed: bool = True
    previous_reflection_summary: str = ""
    # V5.3 M3/M4: Full failure-cluster telemetry, causal attribution & allowlisted L2 bridge guidance
    llm_schema_retry_stats: dict[str, Any] = Field(default_factory=dict)
    attempt_failure_clusters: dict[str, Any] = Field(default_factory=dict)
    previous_reflection_impact: dict[str, Any] | None = None
    l2_evolution_bridge_enabled: bool = False
    evolvable_allowlist_sample: list[str] = Field(default_factory=list)
    # V5.4: Autonomous self-editing & self-approval settings for Meta-Reflection
    self_edit_auto_approve_enabled: bool = False
    self_edit_policy_mode: str = "strict"


class MetaReflectionOutput(BaseModel):
    """Structured self-diagnosis and bounded L1/L2 upgrade proposals from CognitionBrain (V5.2 M4)."""

    diagnosis_summary: str = ""
    root_causes: list[str] = Field(default_factory=list)
    playbook_revision: dict[str, Any] | None = None
    skill_refactor_item: dict[str, Any] | None = None
    l2_upgrade_proposal: dict[str, Any] | None = None
    confidence: float = 0.7
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("confidence")
    @classmethod
    def _clamp_meta_conf(cls, v: float) -> float:
        return clamp01(v)


class SelfEditReviewContext(BaseModel):
    """Diff & test verification snapshot passed to BrainInterface.review_self_edit() (V5.4)."""

    proposal_key: str = ""
    title: str = ""
    hypothesis: str = ""
    policy_mode: str = "strict"
    changed_files: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    pytest_summary: str = ""


class SelfEditReviewDecision(BaseModel):
    """Structured Critic self-approval decision before landing commit onto evo/auto (V5.4)."""

    approved: bool = True
    risk_level: str = "low"  # low | medium | high
    summary_zh: str = ""
    concerns: list[str] = Field(default_factory=list)
    restart_required: bool | None = None
    usage: LLMUsage = Field(default_factory=LLMUsage)

    @field_validator("risk_level", mode="before")
    @classmethod
    def _norm_risk(cls, v: Any) -> str:
        val = str(v or "low").strip().lower()
        return val if val in {"low", "medium", "high"} else "medium"


class BrainInterface(ABC):
    """Unified Brain contract (task book section 6)."""

    @abstractmethod
    async def assess(
        self,
        observation: Observation,
        memories: list[dict[str, Any]],
        drives: list[DriveState],
    ) -> AssessmentResult: ...

    @abstractmethod
    async def generate_goal(self, context: CognitiveContext) -> GoalProposal: ...

    @abstractmethod
    async def plan(self, context: CognitiveContext) -> ActionPlan: ...

    @abstractmethod
    async def evaluate(self, context: EvaluationContext) -> EvaluationResult: ...

    async def converse(self, context: SocialContext) -> SocialTurnDecision:
        """Optional unified social cognition turn (default silent no-op for minimal stubs)."""
        return SocialTurnDecision(
            internal_monologue="social converse not implemented on this BrainInterface stub",
            action="IGNORE",
        )

    async def synthesize_research(self, context: ResearchSynthesisContext) -> BrainResearchOutput:
        """Optional Brain-native research synthesis (default minimal fallback for minimal stubs)."""
        return BrainResearchOutput(key_findings=[], synthesis_markdown="", confidence=0.0)

    async def reflect_on_system(self, context: MetaReflectionContext) -> MetaReflectionOutput:
        """Optional periodic meta-reflection critic (default no-op for minimal stubs)."""
        return MetaReflectionOutput(diagnosis_summary="meta_reflection_not_implemented", confidence=0.0)

    async def review_self_edit(self, context: SelfEditReviewContext) -> SelfEditReviewDecision:
        """Optional Critic review gate for autonomous self-edits (defaults approved for deterministic stubs)."""
        return SelfEditReviewDecision(
            approved=True,
            risk_level="low",
            summary_zh=context.title or "通过确定性校验与测试",
        )


# ---------------------------------------------------------------------------
# Bounded, rollback-able LLM output protection (V5.4 self-edit evo-g1-9f46b381)
# Unified guard for the goal / plan / research structured LLM calls.
# Pure + deterministic: no DB, no policy, no permissions, no affect mutation.
# ---------------------------------------------------------------------------

OUTPUT_PROTECTION_OPERATIONS: frozenset[str] = frozenset({"generate_goal", "plan", "brain_research"})

OUTPUT_PROTECTION_FALLBACK_REASON = (
    "output_protection_fallback: degraded deterministic output after repeated LLM output failures"
)

_OUTPUT_LENGTH_RULE = (
    "OUTPUT PROTECTION RULE: The response MUST be ONE complete, untruncated, compact JSON object "
    "(no markdown fences, no prose). Keep the total response within {limit} characters."
)

# Text fields that must stay bounded on each protected operation (output length cap)
_PROTECTED_OUTPUT_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "generate_goal": ("title", "description", "rationale"),
    "plan": ("objective", "description", "expected_output", "rationale"),
    "brain_research": ("synthesis_markdown", "human_brief"),
}


class OutputProtectionConfig(BaseModel):
    """Rollback-able switch and bounds for unified LLM output protection.

    ``enabled=False`` fully restores the original (unprotected) call path.
    """

    enabled: bool = True
    # Bounded prompt-shortening retries on empty/truncated outputs (initial call + retries)
    max_shorten_retries: int = 2
    # Multiplicative prompt/payload shrink ratio applied per retry
    shorten_ratio: float = 0.7
    # Soft cap for serialized output length (over-length fields get truncated)
    max_output_chars: int = 8000
    # Consecutive protected-call failures per operation that trip the fallback breaker
    failure_breaker_threshold: int = 3
    # Seconds until the breaker auto-resets (<= 0: stays open until success or manual reset)
    breaker_reset_seconds: float = 1800.0

    @field_validator("max_shorten_retries")
    @classmethod
    def _clamp_retries(cls, v: int) -> int:
        return max(0, min(int(v), 2))

    @field_validator("shorten_ratio")
    @classmethod
    def _clamp_ratio(cls, v: float) -> float:
        return min(max(float(v), 0.1), 1.0)

    @field_validator("max_output_chars")
    @classmethod
    def _clamp_max_chars(cls, v: int) -> int:
        return max(512, int(v))

    @field_validator("failure_breaker_threshold")
    @classmethod
    def _clamp_threshold(cls, v: int) -> int:
        return max(1, int(v))


def with_output_length_rule(system_prompt: str, max_chars: int) -> str:
    """Append the compact/complete-JSON length rule to a protected system prompt (idempotent)."""
    rule = _OUTPUT_LENGTH_RULE.format(limit=max(512, int(max_chars)))
    prompt = system_prompt or ""
    if _OUTPUT_LENGTH_RULE not in prompt:
        prompt = f"{prompt}\n{rule}" if prompt else rule
    return prompt


def shorten_prompt(prompt: str, ratio: float = 0.7) -> str:
    """Deterministically shrink a system prompt (keep head + tail) for a bounded retry."""
    text = prompt or ""
    ratio = min(max(float(ratio), 0.05), 1.0)
    budget = max(160, int(len(text) * ratio))
    if len(text) <= budget:
        return text
    head_budget = int(budget * 0.7)
    tail_budget = budget - head_budget
    return text[:head_budget] + "\n...[prompt shortened by output protection]...\n" + text[-tail_budget:]


def shorten_payload(payload: Any, ratio: float = 0.7, max_field_chars: int = 2048) -> Any:
    """Deterministically shrink a user payload: trim lists and cap long string fields."""
    ratio = min(max(float(ratio), 0.05), 1.0)
    max_field_chars = max(64, int(max_field_chars))
    if isinstance(payload, dict):
        return {key: shorten_payload(value, ratio, max_field_chars) for key, value in payload.items()}
    if isinstance(payload, list):
        if not payload:
            return []
        keep = max(1, math.ceil(len(payload) * ratio))
        return [shorten_payload(item, ratio, max_field_chars) for item in payload[:keep]]
    if isinstance(payload, str):
        if len(payload) <= max_field_chars:
            return payload
        return payload[: max(0, max_field_chars - 16)] + "...[shortened]"
    return payload


def detect_raw_text_defect(raw_text: str) -> str | None:
    """Detect empty / unbalanced (unclosed JSON, truncated) raw LLM text.

    Returns ``'empty'``, ``'truncated'`` or ``None`` when a balanced top-level object exists.
    """
    text = (raw_text or "").strip()
    if not text:
        return "empty"
    start = text.find("{")
    if start == -1:
        return "empty"
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return None
    return "truncated"


def classify_llm_output_defect(error_text: str) -> str:
    """Classify an exhausted-retry error message into empty_content | truncated | schema_mismatch."""
    low = str(error_text or "").lower()
    if "expecting value: line 1 column 1" in low:
        return "empty_content"
    if any(
        marker in low
        for marker in (
            "unterminated string",
            "expecting ',' delimiter",
            "expecting property name",
            "eof while parsing",
        )
    ):
        return "truncated"
    return "schema_mismatch"


def enforce_output_length(result: Any, operation: str, max_chars: int) -> Any:
    """Truncate over-long protected text fields so the serialized output stays bounded."""
    if result is None or not hasattr(result, "model_copy"):
        return result
    max_chars = max(64, int(max_chars))
    update: dict[str, Any] = {}
    for field_name in _PROTECTED_OUTPUT_TEXT_FIELDS.get(operation, ()):
        value = getattr(result, field_name, None)
        if isinstance(value, str) and len(value) > max_chars:
            update[field_name] = value[: max_chars - 16] + "...[truncated]"
    if not update:
        return result
    return result.model_copy(update=update)


class OutputProtector:
    """Per-operation bounded failure accounting + fallback breaker for protected LLM outputs."""

    def __init__(self, config: OutputProtectionConfig | None = None) -> None:
        self.config = config or OutputProtectionConfig()
        self._consecutive_failures: dict[str, int] = {}
        self._breaker_open_at: dict[str, float] = {}
        self.retries_used: dict[str, int] = {}
        self.defect_counts: dict[str, dict[str, int]] = {}

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def is_broken(self, operation: str) -> bool:
        if not self.enabled:
            return False
        opened_at = self._breaker_open_at.get(operation)
        if opened_at is None:
            return False
        if self.config.breaker_reset_seconds <= 0:
            return True
        return (time.monotonic() - opened_at) < self.config.breaker_reset_seconds

    def record_defect(self, operation: str, defect: str) -> None:
        bucket = self.defect_counts.setdefault(operation, {})
        bucket[defect] = bucket.get(defect, 0) + 1

    def count_retry(self, operation: str) -> None:
        """Count one executed (shortened) retry for the operation."""
        self.retries_used[operation] = self.retries_used.get(operation, 0) + 1

    def on_success(self, operation: str) -> None:
        self._consecutive_failures[operation] = 0
        self._breaker_open_at.pop(operation, None)

    def on_failure(self, operation: str) -> bool:
        """Record one failed protected call; returns True once the breaker trips."""
        cur = self._consecutive_failures.get(operation, 0) + 1
        self._consecutive_failures[operation] = cur
        if cur >= max(1, int(self.config.failure_breaker_threshold)) and not self.is_broken(operation):
            self._breaker_open_at[operation] = time.monotonic()
        return self.is_broken(operation)

    def reset(self, operation: str | None = None) -> None:
        if operation is None:
            self._consecutive_failures.clear()
            self._breaker_open_at.clear()
        else:
            self._consecutive_failures.pop(operation, None)
            self._breaker_open_at.pop(operation, None)

    def snapshot(self) -> dict[str, Any]:
        ops = set(self._consecutive_failures) | set(self._breaker_open_at)
        return {
            "enabled": self.enabled,
            "consecutive_failures": dict(self._consecutive_failures),
            "breaker_open": {op: self.is_broken(op) for op in ops},
            "retries_used": dict(self.retries_used),
            "defect_counts": {op: dict(counts) for op, counts in self.defect_counts.items()},
        }
