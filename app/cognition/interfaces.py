"""Cognition / Brain interfaces (task book section 6).

The Brain is strictly advisory: it receives immutable snapshots and returns
Pydantic-validated proposals. It NEVER holds DB sessions, policy mutators,
or agent execution handles.
"""

from __future__ import annotations

import json
import os
import re
from abc import ABC, abstractmethod
from typing import Any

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


class OutputGuardReport(BaseModel):
    """Bounded-output guard telemetry for one goal/plan generation (V5.5.1).

    Emitted on every guarded generation via ``GoalProposal.output_guard_report`` /
    ``ActionPlan.output_guard_report``:
      - retry_count:          total extra brain-level LLM calls for this generation
      - repair_count:         safe structural repairs applied to the candidate text
      - degraded_retry_count: bounded degraded (compact-prompt) retries performed for
                              empty or truncated content (<= config.max_degraded_retries)
      - verdict:              final guard verdict code (mirrors the ``output_guard`` field)
    """

    retry_count: int = 0
    repair_count: int = 0
    degraded_retry_count: int = 0
    verdict: str = ""
    # V5.5.x: consecutive guarded-fallback count for this operation's generation
    # (failure counter: 0 = clean pass, resets on any non-fallback generation)
    consecutive_failures: int = 0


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
    # V5.5: bounded-output guard verdict code (empty = candidate passed as-is)
    output_guard: str = ""
    # V5.5: bounded-output guard telemetry (retry_count / repair_count / degraded_retry_count)
    output_guard_report: OutputGuardReport = Field(default_factory=OutputGuardReport)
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
    # V5.5: bounded-output guard verdict code (empty = candidate passed as-is)
    output_guard: str = ""
    # V5.5: bounded-output guard telemetry (retry_count / repair_count / degraded_retry_count)
    output_guard_report: OutputGuardReport = Field(default_factory=OutputGuardReport)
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


# ---------------------------------------------------------------------------
# V5.5: Switchable bounded output-protection path for goal/plan generation.
#
# CognitionBrain enforces this guard (deterministic implementation in
# app.cognition.preflight) on every goal/plan candidate: a configurable
# maximum output length (hard cap), short-conclusion preference when a
# candidate is long (truncation risk), and a minimal structured conservative
# fallback when the candidate is empty, truncated, or malformed. The switch
# defaults to the safe behavior (enabled=True); enabled=False here, or
# CognitionBrain(..., output_guard_enabled=False), restores the original
# unguarded generation path.
# ---------------------------------------------------------------------------

MAX_GOAL_OUTPUT_CHARS = 4000
MAX_PLAN_OUTPUT_CHARS = 6000
SOFT_GOAL_OUTPUT_CHARS = 1600
SOFT_PLAN_OUTPUT_CHARS = 2400
SOFT_TEXT_FIELD_CHARS = 480
SOFT_TITLE_FIELD_CHARS = 120

DEFAULT_GOAL_REQUIRED_FIELDS: tuple[str, ...] = ("title", "description")
DEFAULT_PLAN_REQUIRED_FIELDS: tuple[str, ...] = ("goal_title", "objective")
# V5.5.x: fail-closed escalation verdict — emitted when repeated consecutive
# guarded fallbacks force generation to skip the LLM entirely.
GUARD_FAIL_CLOSED = "FAIL_CLOSED_REPEATED_FAILURE"


class GoalPlanOutputGuardConfig(BaseModel):
    """Tunable knobs for the goal/plan bounded-output guard (enabled=False disables it)."""

    enabled: bool = True
    # V5.5.x: structured-output preflight feature flag (text-level empty /
    # truncated-JSON detection + bounded repair + minimal fallback for
    # plan/goal generation). Default OFF: the original LLM call path stays
    # completely unchanged.
    structured_output_preflight: bool = False
    # V5.7: shared output-contract precheck feature flag (unknown-field
    # rejection / list-normalization / compact JSON / length cap / truncation
    # repair / timeout degradation for goal & plan structured output).
    # Default OFF: the original preflight gate stays completely unchanged.
    output_contract_preflight: bool = False
    max_goal_chars: int = MAX_GOAL_OUTPUT_CHARS
    max_plan_chars: int = MAX_PLAN_OUTPUT_CHARS
    soft_goal_chars: int = SOFT_GOAL_OUTPUT_CHARS
    soft_plan_chars: int = SOFT_PLAN_OUTPUT_CHARS
    soft_text_field_chars: int = SOFT_TEXT_FIELD_CHARS
    soft_title_field_chars: int = SOFT_TITLE_FIELD_CHARS
    goal_required_fields: tuple[str, ...] = DEFAULT_GOAL_REQUIRED_FIELDS
    plan_required_fields: tuple[str, ...] = DEFAULT_PLAN_REQUIRED_FIELDS
    # V5.5: bounded degraded (compact-prompt) retries for empty/truncated content (0 disables)
    max_degraded_retries: int = 1
    # V5.5.x: fail-closed escalation — after this many consecutive guarded fallbacks,
    # the next generation skips the LLM entirely and returns the conservative default
    # (self-clearing circuit: the counter resets on the skipped generation)
    max_consecutive_failures: int = Field(default=3, ge=1, le=10)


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


# ---------------------------------------------------------------------------
# V5.5.x: Bounded research-synthesis output guard (additive; reversible via
# ResearchSynthesisGuardConfig.enabled=False or
# CognitionBrain(..., research_guard_enabled=False)).
#
# Deterministic protection for CognitionBrain.synthesize_research() (zero LLM
# calls in the guard itself):
#   - short-format validation: synthesis_markdown / key_findings / human_brief
#     are bounded to a soft preference limit and a hard safety limit
#   - truncated output repair: over-limit text is cut at the last paragraph
#     boundary and unterminated ``` code fences are closed (never invents text)
#   - incomplete-output degradation: an empty / near-empty synthesis that
#     survives a bounded degraded retry is replaced by a deterministic minimal
#     memo so downstream consumers always get a bounded, well-formed object
# ---------------------------------------------------------------------------

RESEARCH_SYNTHESIS_MAX_CHARS = 6000
RESEARCH_SYNTHESIS_SOFT_CHARS = 2400
RESEARCH_FINDING_MAX_CHARS = 240
RESEARCH_BRIEF_MAX_CHARS = 240
RESEARCH_MIN_SYNTHESIS_CHARS = 80

SYNTH_GUARD_OK = "OK"
SYNTH_GUARD_DISABLED = "GUARD_DISABLED"
SYNTH_GUARD_SHORTENED = "SHORTENED"
SYNTH_GUARD_TRUNCATED = "TRUNCATED_REPAIRED"
SYNTH_GUARD_DEGRADED = "DEGRADED"


class ResearchSynthesisReport(BaseModel):
    """Bounded-synthesis guard telemetry for one research-synthesis generation."""

    verdict: str = ""
    degraded_retry_count: int = 0
    repair_notes: list[str] = Field(default_factory=list)


class ResearchSynthesisGuardConfig(BaseModel):
    """Tunable knobs for the brain-research bounded-output guard (enabled=False disables it)."""

    enabled: bool = True
    max_synthesis_chars: int = RESEARCH_SYNTHESIS_MAX_CHARS
    soft_synthesis_chars: int = RESEARCH_SYNTHESIS_SOFT_CHARS
    max_finding_chars: int = RESEARCH_FINDING_MAX_CHARS
    max_brief_chars: int = RESEARCH_BRIEF_MAX_CHARS
    min_synthesis_chars: int = RESEARCH_MIN_SYNTHESIS_CHARS
    # bounded degraded (compact-prompt) retries for empty/incomplete content (0 disables)
    max_degraded_retries: int = 1


_research_guard_config = ResearchSynthesisGuardConfig()


def get_research_guard_config() -> ResearchSynthesisGuardConfig:
    return _research_guard_config


def set_research_guard_config(config: ResearchSynthesisGuardConfig) -> None:
    """Replace the process-level research-synthesis guard config (kernel switch / unit tests)."""
    global _research_guard_config
    _research_guard_config = config


def reset_research_guard_config() -> None:
    set_research_guard_config(ResearchSynthesisGuardConfig())


def _cut_bounded_text(value: str, limit: int) -> str:
    """Cut long text at the last paragraph / line boundary before ``limit`` (hard cut fallback)."""
    if limit <= 0 or len(value) <= limit:
        return value
    cut = value[:limit]
    boundary = cut.rfind("\n\n")
    if boundary >= limit // 2:
        cut = cut[:boundary]
    else:
        line_break = cut.rfind("\n")
        if line_break >= limit // 2:
            cut = cut[:line_break]
    return cut.rstrip()


def detect_research_truncation(text: str) -> bool:
    """True when a markdown synthesis appears cut mid-stream (unbalanced ``` fences)."""
    return (text or "").count("```") % 2 == 1


def repair_research_markdown(text: str, limit: int) -> tuple[str, bool]:
    """Deterministic, safe repair of truncated/over-limit synthesis markdown.

    Cuts over-limit text at the last paragraph boundary (hard cut fallback) and
    closes an unterminated ``` code fence. NEVER invents content.
    Returns ``(repaired_text, changed)``.
    """
    value = str(text or "")
    changed = False
    if limit > 0 and len(value) > limit:
        value = _cut_bounded_text(value, limit)
        changed = True
    if value.count("```") % 2 == 1:
        value = value.rstrip() + "\n```"
        changed = True
    return value, changed


def shorten_research_for_output(
    out: BrainResearchOutput,
    config: ResearchSynthesisGuardConfig | None = None,
) -> tuple[BrainResearchOutput, bool]:
    """Short-format validation: bound long synthesis text fields (soft preference / hard safety).

    ``synthesis_markdown`` is cut to the soft limit (hard limit when already
    over the hard cap); every ``key_finding`` and ``human_brief`` is cut to its
    per-field limit. Returns ``(updated_model, changed)``.
    """
    cfg = config or _research_guard_config
    updates: dict[str, Any] = {}
    changed = False

    synthesis = str(out.synthesis_markdown or "")
    if len(synthesis) > cfg.soft_synthesis_chars:
        limit = cfg.max_synthesis_chars if len(synthesis) > cfg.max_synthesis_chars else cfg.soft_synthesis_chars
        updated = repair_research_markdown(synthesis, limit)[0]
        if updated != synthesis:
            updates["synthesis_markdown"] = updated
            changed = True

    findings = [str(f) for f in (out.key_findings or [])]
    trimmed_findings = [_cut_bounded_text(f, cfg.max_finding_chars) for f in findings]
    if trimmed_findings != findings:
        updates["key_findings"] = trimmed_findings
        changed = True

    brief = out.human_brief
    if brief is not None and len(str(brief)) > cfg.max_brief_chars:
        updates["human_brief"] = _cut_bounded_text(str(brief), cfg.max_brief_chars)
        changed = True

    if not changed:
        return out, False
    return out.model_copy(update=updates), True


def degraded_research_output(
    goal_title: str,
    *,
    verdict: str = SYNTH_GUARD_DEGRADED,
    usage: LLMUsage | None = None,
    report: ResearchSynthesisReport | None = None,
) -> BrainResearchOutput:
    """Deterministic minimal memo used when synthesis is empty/truncated beyond repair.

    Incomplete-output degradation: downstream consumers always receive a
    bounded, well-formed BrainResearchOutput that explicitly declares itself a
    guard fallback (never presents fabricated findings as facts).
    """
    title = str(goal_title or "").strip()[:120] or "研究综合"
    note = f"综合输出保护回退（{verdict}）：研究综合结果为空或截断，降级重试后仍不完整。"
    memo = (
        f"# {title}\n\n## 状态\n\n研究综合生成失败（输出为空或截断），本条为内核生成的最小占位简报，"
        "不代表任何事实性结论。\n\n## 建议\n\n- 拆分为更小的只读研究任务后重试\n- 保留失败记录用于后续元反思"
    )
    rep = report.model_copy(update={"verdict": verdict}) if report is not None else ResearchSynthesisReport(verdict=verdict)
    return BrainResearchOutput(
        key_findings=[note],
        synthesis_markdown=memo,
        open_questions=[f"{title}：原始研究问题仍需后续跟进"],
        recommended_actions=["缩小研究范围后重试", "保留失败记录用于后续元反思"],
        cited_sources=[],
        confidence=0.1,
        human_brief=f"关于「{title}」的研究综合没有生成出有效内容，已记录失败，建议拆小后重试。",
        synthesis_guard=verdict,
        synthesis_guard_report=rep,
        usage=usage if usage is not None else LLMUsage(),
    )


class BrainResearchOutput(BaseModel):
    """Structured synthesis returned directly by CognitionBrain without dispatching Codex (V5.2 M1)."""

    key_findings: list[str] = Field(default_factory=list)
    synthesis_markdown: str = ""
    open_questions: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    cited_sources: list[str] = Field(default_factory=list)
    confidence: float = 0.7
    human_brief: str | None = None
    # V5.5.x: bounded-synthesis guard verdict code (empty = unguarded path / passed as-is)
    synthesis_guard: str = ""
    # V5.5.x: bounded-synthesis guard telemetry (verdict / degraded_retry_count / repair_notes)
    synthesis_guard_report: ResearchSynthesisReport = Field(default_factory=ResearchSynthesisReport)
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
# V5.6 M1: Feature-flagged LLM output format guard for goal/plan generation.
#
# CognitionBrain enforces this guard on goal/plan generation when
# ``LLMFormatGuardConfig.enabled`` is True or ``AOC_LLM_FORMAT_GUARD`` is
# truthy. Default OFF: the original parsing path stays completely unchanged.
#
# When enabled the guard applies a fixed format contract to the prompt
# (single closed JSON object, no markdown fences / prose, hard character
# cap), detects empty or whitespace-only output (stable diagnostic failure,
# no retry), detects overlong / unclosed-JSON / unclosed-Markdown / malformed
# output (at most ONE bounded retry after shortening background context), and
# converts every failure into a stable diagnostic state instead of an
# unhandled exception.
# ---------------------------------------------------------------------------

LLM_FORMAT_GUARD_ENV = "AOC_LLM_FORMAT_GUARD"
_LLM_FORMAT_GUARD_TRUTHY = {"1", "true", "yes", "on"}

FORMAT_GUARD_OK = "FORMAT_GUARD_OK"
FORMAT_GUARD_RETRY_OK = "FORMAT_GUARD_RETRY_OK"
FORMAT_GUARD_EMPTY = "FORMAT_GUARD_EMPTY"
FORMAT_GUARD_UNCLOSED = "FORMAT_GUARD_UNCLOSED"
FORMAT_GUARD_OVER_LENGTH = "FORMAT_GUARD_OVER_LENGTH"
FORMAT_GUARD_PARSE_ERROR = "FORMAT_GUARD_PARSE_ERROR"
FORMAT_GUARD_RETRY_EXHAUSTED = "FORMAT_GUARD_RETRY_EXHAUSTED"

# Verdict codes marking one format-guarded generation as FAILED (used by the
# bounded per-operation failure counter in CognitionBrain).
FORMAT_GUARD_FAILURE_VERDICTS = frozenset({
    FORMAT_GUARD_EMPTY,
    FORMAT_GUARD_UNCLOSED,
    FORMAT_GUARD_OVER_LENGTH,
    FORMAT_GUARD_PARSE_ERROR,
    FORMAT_GUARD_RETRY_EXHAUSTED,
})


class LLMFormatGuardConfig(BaseModel):
    """Tunable knobs for the LLM output format guard (enabled=False = original path)."""

    enabled: bool = False
    max_goal_chars: int = MAX_GOAL_OUTPUT_CHARS
    max_plan_chars: int = MAX_PLAN_OUTPUT_CHARS
    # Bounded retry budget for parse failures (overlong / unclosed / malformed).
    # Hard-capped at 1 (empty output never retries); 0 disables the retry.
    max_retries: int = Field(default=1, ge=0, le=1)
    goal_required_fields: tuple[str, ...] = DEFAULT_GOAL_REQUIRED_FIELDS
    plan_required_fields: tuple[str, ...] = DEFAULT_PLAN_REQUIRED_FIELDS


class FormatGuardResult(BaseModel):
    """Stable diagnostic state for one format-guarded generation (never raises)."""

    verdict: str = ""
    ok: bool = False
    raw_chars: int = 0
    limit: int = 0
    reason: str = ""
    retried: bool = False
    attempts: int = 1


_llm_format_guard_config = LLMFormatGuardConfig()


def get_llm_format_guard_config() -> LLMFormatGuardConfig:
    return _llm_format_guard_config


def set_llm_format_guard_config(config: LLMFormatGuardConfig) -> None:
    """Replace the process-level format-guard config (kernel switch / unit tests)."""
    global _llm_format_guard_config
    _llm_format_guard_config = config


def reset_llm_format_guard_config() -> None:
    set_llm_format_guard_config(LLMFormatGuardConfig())


def is_llm_format_guard_enabled() -> bool:
    """Feature flag for the LLM output format guard (default OFF).

    An explicit ``AOC_LLM_FORMAT_GUARD`` env var wins over the config value;
    without the env var the process-level ``LLMFormatGuardConfig.enabled``
    decides. Default OFF keeps the original parsing path completely unchanged.
    """
    raw = os.environ.get(LLM_FORMAT_GUARD_ENV, "").strip().lower()
    if raw:
        return raw in _LLM_FORMAT_GUARD_TRUTHY
    return get_llm_format_guard_config().enabled


def build_format_guard_rule(limit: int) -> str:
    """Fixed format contract appended to the system prompt when the guard is ON."""
    return (
        f"\n\nOUTPUT FORMAT GUARD (strict, enforced): respond with EXACTLY ONE closed JSON object "
        f"matching the JSON schema. NO markdown code fences, NO prose before or after the JSON, "
        f"NO trailing commas. The complete response MUST stay under {limit} characters; "
        "prefer short, direct field values."
    )


def build_format_guard_retry_rule(verdict: str, limit: int) -> str:
    """Retry rule appended after a failed format check (background was shortened)."""
    return (
        f"\n\nOUTPUT FORMAT GUARD RETRY (previous response failed with {verdict}): the background "
        f"context has been shortened. Respond with EXACTLY ONE shorter, closed JSON object matching "
        f"the JSON schema, under {limit} characters, with no markdown fences and no surrounding text."
    )


def detect_unclosed_markdown(text: str) -> bool:
    """Deterministic unclosed-markdown heuristic (never raises).

    True when line-leading code fences (```) are unbalanced or the number of
    inline single-backtick code runs is odd (unterminated inline code).
    """
    if not text:
        return False
    fence_lines = sum(1 for line in text.splitlines() if line.lstrip().startswith("```"))
    if fence_lines % 2 == 1:
        return True
    inline_runs = re.findall(r"(?<!`)`+(?!`)", text)
    if sum(1 for run in inline_runs if run == "`") % 2 == 1:
        return True
    return False


def detect_unclosed_json(text: str) -> bool:
    """Deterministic unclosed-JSON heuristic: string-aware bracket balance scan (never raises)."""
    if not text:
        return False
    depth = 0
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return True
    return in_string or depth != 0


def _strip_format_guard_fences(text: str) -> str:
    """Strip one balanced surrounding markdown code fence (never raises)."""
    stripped = (text or "").strip()
    match = re.match(r"^```[a-zA-Z0-9_-]*[ \t]*\r?\n(.*?)\r?\n?```$", stripped, re.DOTALL)
    if match:
        return match.group(1).strip()
    return stripped


def check_format_guard_output(
    raw_text: str | None,
    *,
    limit: int,
    required_fields: tuple[str, ...] = (),
) -> FormatGuardResult:
    """Deterministic format-guard check over one raw LLM output (never raises).

    Verdict precedence: empty -> over_length -> unclosed (markdown/JSON) ->
    parse error (unparseable JSON, non-object top level, missing required
    format fields) -> ok.
    """
    text = "" if raw_text is None else str(raw_text)
    result = FormatGuardResult(raw_chars=len(text), limit=max(0, int(limit)))
    stripped = text.strip()
    if not stripped:
        result.verdict = FORMAT_GUARD_EMPTY
        result.reason = "empty or whitespace-only output"
        return result
    if result.limit > 0 and len(text) > result.limit:
        result.verdict = FORMAT_GUARD_OVER_LENGTH
        result.reason = f"output length {len(text)} exceeds hard cap {result.limit}"
        return result
    if detect_unclosed_markdown(stripped):
        result.verdict = FORMAT_GUARD_UNCLOSED
        result.reason = "unclosed markdown (unbalanced code fence or inline code)"
        return result
    candidate_json = _strip_format_guard_fences(stripped)
    try:
        data = json.loads(candidate_json)
    except (json.JSONDecodeError, ValueError):
        if detect_unclosed_json(candidate_json):
            result.verdict = FORMAT_GUARD_UNCLOSED
            result.reason = "unclosed JSON structure (truncated or unbalanced)"
        else:
            result.verdict = FORMAT_GUARD_PARSE_ERROR
            result.reason = "output is not a parseable JSON object"
        return result
    if not isinstance(data, dict):
        result.verdict = FORMAT_GUARD_PARSE_ERROR
        result.reason = "top-level JSON is not an object"
        return result
    missing = [field for field in required_fields if not str(data.get(field) or "").strip()]
    if missing:
        result.verdict = FORMAT_GUARD_PARSE_ERROR
        result.reason = f"missing required format fields: {', '.join(missing)}"
        return result
    result.verdict = FORMAT_GUARD_OK
    result.ok = True
    result.reason = "closed length-bounded JSON object with required fields"
    return result


def classify_format_guard_error(exc: BaseException) -> FormatGuardResult:
    """Map one structured-call exception to a stable format-guard diagnostic (never raises)."""
    result = FormatGuardResult()
    message = str(exc or "")
    lowered = message.lower()
    if "timed out" in lowered or "timeout" in lowered:
        result.verdict = FORMAT_GUARD_PARSE_ERROR
        result.reason = f"structured call timed out: {message[:200]}"
    elif not lowered or "expecting value: line 1 column 1" in lowered or "empty" in lowered:
        result.verdict = FORMAT_GUARD_EMPTY
        result.reason = "gateway reported empty model output"
    elif "unterminated" in lowered or "eof" in lowered or "expecting" in lowered:
        result.verdict = FORMAT_GUARD_UNCLOSED
        result.reason = "gateway reported truncated or unclosed JSON"
    else:
        result.verdict = FORMAT_GUARD_PARSE_ERROR
        result.reason = f"structured call failed: {message[:200]}"
    return result
