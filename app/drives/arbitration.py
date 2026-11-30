"""Hybrid Drive Arbitration (task book 4.5).

Base score:
    base = deficit * urgency * confidence * drive_weight

Full priority score:
    priority = base * (1 + persistence_gain * persistence) * inhibition(t)
               - cost_penalty * estimated_cost
               - risk_penalty * estimated_risk

Plus:
  - Survival emergency protection when survival satisfaction < survival_critical_threshold
  - Confidence gate (drives below min_confidence cannot win)
  - IDLE selection ("none") when all eligible drives fall below idle_threshold
  - Full audit reason explaining both the selected drive and every rejected alternative.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.core.enums import NO_DRIVE, DriveType
from app.drives.interfaces import DriveDecision, DriveState
from app.perception.interfaces import utcnow


class DriveArbitrator:
    def __init__(self, arb_cfg: dict[str, Any], drives_cfg: dict[str, Any]) -> None:
        self.arb = arb_cfg
        self.drives_cfg = drives_cfg

    def arbitrate(
        self,
        states: dict[str, DriveState],
        now: datetime | None = None,
        constraints: dict[str, Any] | None = None,
        affect_modulation: dict[str, Any] | None = None,
    ) -> DriveDecision:
        now = now or utcnow()
        out_constraints = dict(constraints or {})

        idle_threshold = float(self.arb.get("idle_threshold", 0.12))
        persistence_gain = float(self.arb.get("persistence_gain", 0.6))
        inhib_strength = float(self.arb.get("inhibition_strength", 0.6))
        inhib_tau = max(1.0, float(self.arb.get("inhibition_tau_seconds", 1800)))
        cost_penalty = float(self.arb.get("cost_penalty", 0.10))
        risk_penalty = float(self.arb.get("risk_penalty", 0.15))
        surv_crit = float(self.arb.get("survival_critical_threshold", 0.30))
        min_conf = float(self.arb.get("min_confidence", 0.20))

        # Optional bounded Affect modulation (P1-9, disabled by default; NEVER touches Survival CRITICAL or safety)
        affect_active = bool(isinstance(affect_modulation, dict) and affect_modulation.get("enabled") is True)
        affect_cap = (
            max(0.0, min(0.15, float(affect_modulation.get("maximum_influence", 0.15))))
            if affect_active
            else 0.0
        )
        if affect_active:
            out_constraints["affect_modulation"] = {
                "enabled": True,
                "maximum_influence": affect_cap,
                "curiosity_priority_delta": max(-affect_cap, min(affect_cap, float(affect_modulation.get("curiosity_priority_delta", 0.0)))),
                "reproduction_priority_delta": max(-affect_cap, min(affect_cap, float(affect_modulation.get("reproduction_priority_delta", 0.0)))),
                "retry_backoff_multiplier": max(1.0, min(1.0 + affect_cap, float(affect_modulation.get("retry_backoff_multiplier", 1.0)))),
                "reflection_interval_factor": max(
                    1.0 - affect_cap,
                    min(1.0 + affect_cap, float(affect_modulation.get("reflection_interval_factor", 1.0))),
                ),
                "reason": str(affect_modulation.get("reason", "")),
            }

        scores: dict[str, dict[str, Any]] = {}
        for dtype, st in states.items():
            d_weight = float(self.drives_cfg.get(dtype, {}).get("weight", 1.0))
            base = st.deficit * st.urgency * st.confidence * d_weight
            p_factor = 1.0 + persistence_gain * st.persistence

            inhib_factor = 1.0
            if st.last_satisfied_at is not None:
                dt = max(0.0, (now - st.last_satisfied_at).total_seconds())
                inhib_factor = 1.0 - inhib_strength * math.exp(-dt / inhib_tau)

            # Survival emergency bypasses inhibition so acute threats are never suppressed
            is_surv_emergency = (
                dtype == DriveType.SURVIVAL.value
                and st.satisfaction < surv_crit
                and st.confidence >= min_conf
            )
            eff_inhib = 1.0 if is_surv_emergency else inhib_factor

            affect_delta = 0.0
            if affect_active and dtype == DriveType.CURIOSITY.value:
                affect_delta = out_constraints["affect_modulation"]["curiosity_priority_delta"]
            elif affect_active and dtype == DriveType.REPRODUCTION.value:
                affect_delta = out_constraints["affect_modulation"]["reproduction_priority_delta"]

            raw = (
                base * p_factor * eff_inhib
                - cost_penalty * st.estimated_cost
                - risk_penalty * st.estimated_risk
                + affect_delta
            )
            priority = max(0.0, raw)
            eligible = st.confidence >= min_conf

            scores[dtype] = {
                "priority": round(priority, 6),
                "base": round(base, 6),
                "drive_weight": d_weight,
                "persistence_factor": round(p_factor, 4),
                "inhibition_factor": round(eff_inhib, 4),
                "affect_delta": round(affect_delta, 4),
                "cost_penalty": round(cost_penalty * st.estimated_cost, 4),
                "risk_penalty": round(risk_penalty * st.estimated_risk, 4),
                "satisfaction": round(st.satisfaction, 4),
                "deficit": round(st.deficit, 4),
                "urgency": round(st.urgency, 4),
                "confidence": round(st.confidence, 4),
                "eligible": eligible,
                "emergency": is_surv_emergency,
            }

        # 1. Survival emergency protection
        surv_state = states.get(DriveType.SURVIVAL.value)
        if (
            surv_state is not None
            and surv_state.satisfaction < surv_crit
            and surv_state.confidence >= min_conf
        ):
            alternatives = [d for d in states if d != DriveType.SURVIVAL.value]
            surv_prio = max(scores[DriveType.SURVIVAL.value]["priority"], 1.0)
            scores[DriveType.SURVIVAL.value]["priority"] = round(surv_prio, 6)
            out_constraints.update(
                {
                    "emergency_mode": True,
                    "allow_only_survival": True,
                    "survival_threshold": surv_crit,
                }
            )
            alt_desc = "; ".join(
                f"{d} deferred (priority={scores[d]['priority']:.3f}, overridden by survival emergency)"
                for d in alternatives
            )
            reason = (
                f"EMERGENCY survival protection triggered: survival satisfaction="
                f"{surv_state.satisfaction:.3f} < threshold {surv_crit:.2f} "
                f"(confidence={surv_state.confidence:.2f}). "
                f"Alternatives: {alt_desc or 'none'}."
            )
            return DriveDecision(
                selected_drive=DriveType.SURVIVAL.value,
                priority_score=surv_prio,
                alternative_drives=alternatives,
                reason=reason,
                constraints=out_constraints,
                timestamp=now,
                scores=scores,
            )

        # 2. Rank eligible drives (tie-break deterministically: survival > curiosity > reproduction)
        tie_order = {
            DriveType.SURVIVAL.value: 0,
            DriveType.CURIOSITY.value: 1,
            DriveType.REPRODUCTION.value: 2,
        }
        eligible_drives = [d for d, info in scores.items() if info["eligible"]]
        ranked = sorted(
            eligible_drives,
            key=lambda d: (-scores[d]["priority"], tie_order.get(d, 99), d),
        )

        # 3. Check IDLE condition (no drive eligible or top priority below threshold)
        if not ranked or scores[ranked[0]]["priority"] < idle_threshold:
            all_drives = list(states.keys())
            details = "; ".join(
                f"{d}: priority={scores[d]['priority']:.3f}"
                + (
                    f" (ineligible: confidence={scores[d]['confidence']:.2f} < {min_conf:.2f})"
                    if not scores[d]["eligible"]
                    else f" (< idle_threshold {idle_threshold:.2f}, sat={scores[d]['satisfaction']:.2f})"
                )
                for d in all_drives
            )
            out_constraints["idle_reason"] = "below_threshold_or_low_confidence"
            return DriveDecision(
                selected_drive=NO_DRIVE,
                priority_score=scores[ranked[0]]["priority"] if ranked else 0.0,
                alternative_drives=all_drives,
                reason=f"No drive selected (IDLE): {details}.",
                constraints=out_constraints,
                timestamp=now,
                scores=scores,
            )

        # 4. Normal winner selection
        winner = ranked[0]
        win_info = scores[winner]
        alternatives = [d for d in states if d != winner]
        alt_reasons = []
        for d in alternatives:
            info = scores[d]
            if not info["eligible"]:
                alt_reasons.append(
                    f"{d} rejected (confidence={info['confidence']:.2f} < min_confidence {min_conf:.2f})"
                )
            else:
                alt_reasons.append(
                    f"{d} not selected (priority={info['priority']:.3f} < {win_info['priority']:.3f}, "
                    f"sat={info['satisfaction']:.2f}, inhib={info['inhibition_factor']:.2f})"
                )

        reason = (
            f"Selected '{winner}' with priority={win_info['priority']:.3f} "
            f"(deficit={win_info['deficit']:.2f}, urgency={win_info['urgency']:.2f}, "
            f"conf={win_info['confidence']:.2f}, weight={win_info['drive_weight']:.2f}, "
            f"persist_x={win_info['persistence_factor']:.2f}, inhib_x={win_info['inhibition_factor']:.2f}). "
            f"Rejected alternatives: {'; '.join(alt_reasons) or 'none'}."
        )
        return DriveDecision(
            selected_drive=winner,
            priority_score=win_info["priority"],
            alternative_drives=alternatives,
            reason=reason,
            constraints=out_constraints,
            timestamp=now,
            scores=scores,
        )


# ---------------------------------------------------------------------------
# Timeout reroute (additive, deterministic; zero LLM calls, zero network).
#
# Orchestration-layer protection: converts a long-running code-execution
# TIMEOUT into a bounded reroute decision BEFORE any further external agent
# dispatch (consulted by the orchestrator / kernel retry path):
#   1. research       -> research-flavored phrasing with no code-write intent
#                        is rerouted to brain-native research mode (L0, in-kernel)
#   2. split          -> engineering tasks are split into smaller bounded
#                        subtasks with reduced per-subtask timeouts
#   3. degraded_retry -> anything else becomes one bounded degraded retry with
#                        a reduced timeout and a minimal-scope expectation
#   Finite retry cap: each task key may be rerouted at most
#     TimeoutRerouteConfig.max_reroutes times (bounded ledger in TimeoutRerouter).
#     Once exhausted the decision is mode="none" with reason_code
#     TIMEOUT_REROUTE_RETRY_EXHAUSTED (explicit, never silent, never unbounded).
#
# Reversible: TimeoutRerouteConfig(enabled=False) (or config.enabled=False at
# the process level) restores the pre-reroute behavior (decision.mode == "none").
# ---------------------------------------------------------------------------

CODE_EXECUTION_MODES = frozenset({"codex", "self_edit", "skill_first"})
_AGENT_MODE_FALLBACK = {"codex": "codex", "self_edit": "self_edit", "skill_runtime": "skill_first"}

RESEARCH_HINTS: tuple[str, ...] = (
    "research", "调研", "研究", "阅读", "read", "learn", "学习", "对比", "compare",
    "综述", "synthesis", "survey", "analysis", "分析", "了解", "understand",
    "investigate", "调查", "总结", "总结",
)
CODE_WRITE_HINTS: tuple[str, ...] = (
    "implement", "实现", "refactor", "重构", "编写", "write", "fix", "修复",
    "patch", "代码", "code", "skill.py", "test_", "函数", "function",
    "部署", "deploy",
)

TIMEOUT_REROUTE_RESEARCH = "TIMEOUT_REROUTE_RESEARCH"
TIMEOUT_REROUTE_SPLIT = "TIMEOUT_REROUTE_SPLIT"
TIMEOUT_REROUTE_DEGRADED_RETRY = "TIMEOUT_REROUTE_DEGRADED_RETRY"
TIMEOUT_NO_REROUTE = "TIMEOUT_NO_REROUTE"
TIMEOUT_REROUTE_DISABLED = "TIMEOUT_REROUTE_DISABLED"
TIMEOUT_REROUTE_RETRY_EXHAUSTED = "TIMEOUT_REROUTE_RETRY_EXHAUSTED"

REROUTE_MODE_NONE = "none"
REROUTE_MODE_RESEARCH = "research"
REROUTE_MODE_SPLIT = "split"
REROUTE_MODE_DEGRADED_RETRY = "degraded_retry"


class TimeoutRerouteConfig(BaseModel):
    """Tunable knobs for the deterministic timeout reroute (enabled=False disables it)."""

    enabled: bool = True
    min_timeout_seconds: int = 120
    max_timeout_seconds: int = 600
    # brain_research reroutes run in-kernel with a short, bounded timeout
    research_timeout_seconds: int = 300
    # distinct research-hint hits required (and zero code-write hits) to prefer research reroute
    research_hint_threshold: int = 1
    split_max_parts: int = 3
    split_timeout_ratio: float = Field(default=0.5, ge=0.25, le=0.9)
    degraded_timeout_ratio: float = Field(default=0.75, ge=0.25, le=0.95)
    # long-text split fallback threshold when no success_criteria/steps exist
    split_min_text_chars: int = 160
    # finite reroute budget per task: at most this many bounded reroutes per task key
    # before the rerouter fails closed with TIMEOUT_REROUTE_RETRY_EXHAUSTED
    max_reroutes: int = Field(default=2, ge=1, le=5)


_timeout_reroute_config = TimeoutRerouteConfig()


def get_timeout_reroute_config() -> TimeoutRerouteConfig:
    return _timeout_reroute_config


def set_timeout_reroute_config(config: TimeoutRerouteConfig) -> None:
    """Replace the process-level timeout reroute config (kernel switch / unit tests)."""
    global _timeout_reroute_config
    _timeout_reroute_config = config


def reset_timeout_reroute_config() -> None:
    set_timeout_reroute_config(TimeoutRerouteConfig())


class TimeoutSplitTask(BaseModel):
    """One smaller bounded subtask produced by the timeout split reroute."""

    title: str = ""
    objective: str = ""
    success_criteria: list[str] = Field(default_factory=list)
    execution_mode: str = "codex"
    assigned_agent: str = "codex"
    permission_level: str = "L1"
    timeout_seconds: int = 300
    expected_output: str = "非空的部分成果输出（完成本分片即可）"


class TimeoutRerouteDecision(BaseModel):
    """Deterministic reroute decision for one timed-out code-execution attempt."""

    reroute: bool = False
    mode: str = REROUTE_MODE_NONE  # none | research | split | degraded_retry
    reason_code: str = ""
    research_hint_score: int = 0
    code_write_score: int = 0
    original_execution_mode: str = ""
    original_assigned_agent: str = ""
    original_timeout_seconds: int = 0
    new_execution_mode: str = ""
    new_assigned_agent: str = ""
    new_permission_level: str = ""
    new_timeout_seconds: int = 0
    split_tasks: list[TimeoutSplitTask] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    # finite retry cap telemetry: prior reroutes already granted for this task key,
    # and the cap that bound them (0 when no ledger/limit was applied)
    prior_reroutes: int = 0
    reroute_cap: int = 0
    # budget-derived code-execution timeout cap applied to this decision (0 = no budget cap)
    budget_timeout_seconds: int = 0
    # ready-to-record degraded execution result payload when the bounded
    # execution timeout budget is exhausted (None otherwise)
    degraded_result: dict[str, Any] | None = None


def _clamp_reroute_timeout(value: float | int, cfg: TimeoutRerouteConfig) -> int:
    return max(int(cfg.min_timeout_seconds), min(int(cfg.max_timeout_seconds), int(value)))


# ---------------------------------------------------------------------------
# Budget-derived code-execution timeout (deterministic, additive, never raises).
#
# The task's *remaining* governance budget shrinks the code-execution timeout:
# a fully fresh budget keeps the base window, a draining budget shrinks it
# linearly down to a minimum viable floor, and an already-denied budget fails
# closed to the minimum. Used by the timeout reroute (cap on rerouted
# attempts), by ActionPreflight (budget-derived max acceptable timeout), and
# by CognitionBrain.plan() (cap on code-execution plans).
# ---------------------------------------------------------------------------

_BUDGET_MIN_REMAINING_FLOOR = 0.25


def _budget_metric(task_budget: Mapping[str, Any] | object | None, name: str) -> float | None:
    """Read one non-negative numeric budget metric (None when absent/unusable)."""
    if task_budget is None:
        return None
    try:
        value = task_budget.get(name) if isinstance(task_budget, Mapping) else getattr(task_budget, name, None)
    except Exception:
        return None
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def _budget_allowed(task_budget: Mapping[str, Any] | object | None) -> bool | None:
    """Read the budget's ``allowed`` flag (None when absent/unusable)."""
    if task_budget is None:
        return None
    try:
        value = task_budget.get("allowed") if isinstance(task_budget, Mapping) else getattr(task_budget, "allowed", None)
    except Exception:
        return None
    return value if isinstance(value, bool) else None


def derive_code_execution_timeout(
    task_budget: Mapping[str, Any] | object | None,
    *,
    base_timeout_seconds: int = 600,
    min_timeout_seconds: int = 120,
    max_timeout_seconds: int = 600,
) -> int:
    """Derive a bounded code-execution timeout from the task's remaining budget.

    The tightest available remaining ratio over the daily task/token budget
    pairs (``tasks_used_today``/``tasks_limit_per_day``,
    ``tokens_used_today``/``tokens_limit_per_day``) scales the base timeout
    linearly between a ``_BUDGET_MIN_REMAINING_FLOOR`` floor and full:
    ``timeout = base * (floor + (1 - floor) * remaining)``. A budget flagged
    ``allowed=False`` fails closed to ``min_timeout_seconds``; no usable budget
    metrics degrade gracefully to the clamped base timeout. Result is clamped
    to ``[min_timeout_seconds, max_timeout_seconds]``. Never raises.
    """
    lo = max(1, int(min_timeout_seconds))
    hi = max(lo, int(max_timeout_seconds))
    base = max(lo, min(hi, int(base_timeout_seconds)))
    if task_budget is None:
        return base
    if _budget_allowed(task_budget) is False:
        return lo
    ratios: list[float] = []
    for used_key, limit_key in (
        ("tasks_used_today", "tasks_limit_per_day"),
        ("tokens_used_today", "tokens_limit_per_day"),
    ):
        used = _budget_metric(task_budget, used_key)
        limit = _budget_metric(task_budget, limit_key)
        if used is None or limit is None or limit <= 0:
            continue
        ratios.append(max(0.0, min(1.0, 1.0 - used / limit)))
    if not ratios:
        return base
    remaining = min(ratios)
    derived = base * (_BUDGET_MIN_REMAINING_FLOOR + (1.0 - _BUDGET_MIN_REMAINING_FLOOR) * remaining)
    return max(lo, min(hi, int(round(derived))))


def _apply_budget_cap(value: int, budget_timeout: int, cfg: TimeoutRerouteConfig) -> int:
    """Cap one reroute timeout by the budget-derived timeout (no-op without a budget)."""
    if budget_timeout <= 0:
        return int(value)
    return max(int(cfg.min_timeout_seconds), min(int(value), int(budget_timeout)))


def _split_text_units(text: str) -> list[str]:
    parts = re.split(r"(?<=[。.;；!?！？])\s*|\n+", str(text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _chunked(units: list[str], parts: int) -> list[list[str]]:
    """Round-robin slice ``units`` into at most ``parts`` non-empty chunks."""
    parts = max(1, min(parts, len(units)))
    chunks: list[list[str]] = [[] for _ in range(parts)]
    for idx, unit in enumerate(units):
        chunks[idx % parts].append(unit)
    return [chunk for chunk in chunks if chunk]


def _is_execution_timed_out(execution: Mapping[str, Any] | None, plan: Mapping[str, Any] | None = None) -> bool:
    """Deterministic timeout detection for one finished execution row (never raises).

    True when the row is explicitly flagged, status is TIMEOUT, the error text
    mentions a timeout, or elapsed time reached the configured timeout window.
    """
    execution = dict(execution or {})
    plan = dict(plan or {})
    timeout_seconds = int(execution.get("timeout_seconds") or plan.get("timeout_seconds") or 0)
    elapsed_seconds = float(execution.get("elapsed_seconds") or 0)
    status = str(execution.get("status") or "").strip().upper()
    error = str(execution.get("error") or "").lower()
    return (
        bool(execution.get("timed_out"))
        or status == "TIMEOUT"
        or "timed out" in error
        or (timeout_seconds > 0 and elapsed_seconds >= timeout_seconds)
    )


def compute_timeout_reroute(
    execution: Mapping[str, Any] | None,
    plan: Mapping[str, Any] | None = None,
    config: TimeoutRerouteConfig | None = None,
    prior_reroutes: int = 0,
    task_budget: Mapping[str, Any] | object | None = None,
) -> TimeoutRerouteDecision:
    """Deterministically decide how to reroute one timed-out code-execution attempt.

    ``execution`` is the finished-attempt row (status / timed_out / elapsed_seconds /
    timeout_seconds / agent_id / error / optional objective). ``plan`` is the
    originating ActionPlan row (execution_mode / assigned_agent / objective /
    description / goal_title / success_criteria / steps / permission_level).
    ``prior_reroutes`` is how many bounded reroutes this task already consumed;
    at/over ``config.max_reroutes`` the decision is ``mode="none"`` with
    reason_code ``TIMEOUT_REROUTE_RETRY_EXHAUSTED`` (finite cap, explicit — never
    silent, never unbounded). Never raises; disabled or non-applicable inputs
    yield ``mode="none"``.

    ``task_budget`` (optional read-only budget snapshot — e.g. a governance
    ``BudgetStatus`` or its dict dump) derives the bounded code-execution
    timeout that caps every rerouted attempt (telemetry:
    ``budget_timeout_seconds``).
    """
    cfg = config or _timeout_reroute_config
    execution = dict(execution or {})
    plan = dict(plan or {})

    if not cfg.enabled:
        return TimeoutRerouteDecision(reroute=False, reason_code=TIMEOUT_REROUTE_DISABLED, notes=["timeout reroute disabled by config"])

    mode = str(execution.get("execution_mode") or plan.get("execution_mode") or "").strip().lower()
    agent = str(
        execution.get("agent_id") or execution.get("assigned_agent") or plan.get("assigned_agent") or ""
    ).strip().lower()
    if not mode and agent in _AGENT_MODE_FALLBACK:
        mode = _AGENT_MODE_FALLBACK[agent]
    is_code_exec = mode in CODE_EXECUTION_MODES or agent in {"codex", "self_edit", "skill_runtime"}

    timeout_seconds = int(execution.get("timeout_seconds") or plan.get("timeout_seconds") or 0)
    elapsed_seconds = float(execution.get("elapsed_seconds") or 0)
    timed_out = _is_execution_timed_out(execution, plan)
    base = TimeoutRerouteDecision(
        original_execution_mode=mode or "codex",
        original_assigned_agent=agent,
        original_timeout_seconds=timeout_seconds,
    )
    base.prior_reroutes = max(0, int(prior_reroutes))
    base.reroute_cap = max(1, int(cfg.max_reroutes))
    budget_timeout = 0
    if task_budget is not None:
        budget_timeout = derive_code_execution_timeout(
            task_budget,
            base_timeout_seconds=timeout_seconds or cfg.max_timeout_seconds,
            min_timeout_seconds=cfg.min_timeout_seconds,
            max_timeout_seconds=cfg.max_timeout_seconds,
        )
        base.budget_timeout_seconds = budget_timeout

    if not timed_out:
        return base.model_copy(update={"reason_code": TIMEOUT_NO_REROUTE, "notes": ["execution did not time out; nothing to reroute"]})
    if not is_code_exec:
        return base.model_copy(
            update={
                "reason_code": TIMEOUT_NO_REROUTE,
                "notes": [f"non code-execution mode '{mode or 'unknown'}'; research/skill modes are not rerouted again"],
            }
        )

    if base.prior_reroutes >= base.reroute_cap:
        return base.model_copy(
            update={
                "reason_code": TIMEOUT_REROUTE_RETRY_EXHAUSTED,
                "notes": [
                    f"bounded retry cap reached: {base.prior_reroutes} prior reroute(s) >= max_reroutes {base.reroute_cap}; "
                    "no further same-scope reroute — escalate for human/evaluator review instead of retrying again"
                ],
            }
        )

    goal_title = str(plan.get("goal_title") or execution.get("goal_title") or "").strip()
    objective = str(plan.get("objective") or execution.get("objective") or "").strip()
    description = str(plan.get("description") or "").strip()
    text = " ".join(part for part in (goal_title, objective, description) if part)
    lowered = text.lower()
    research_score = sum(1 for hint in RESEARCH_HINTS if hint.lower() in lowered)
    code_score = sum(1 for hint in CODE_WRITE_HINTS if hint.lower() in lowered)
    base.research_hint_score = research_score
    base.code_write_score = code_score

    inherited_agent = agent or mode or "codex"
    inherited_level = str(plan.get("permission_level") or "").upper() or "L1"

    # 1. Research reroute: research-flavored with zero code-write intent
    if research_score >= cfg.research_hint_threshold and code_score == 0:
        return TimeoutRerouteDecision(
            reroute=True,
            mode=REROUTE_MODE_RESEARCH,
            reason_code=TIMEOUT_REROUTE_RESEARCH,
            research_hint_score=research_score,
            code_write_score=code_score,
            original_execution_mode=base.original_execution_mode,
            original_assigned_agent=base.original_assigned_agent,
            original_timeout_seconds=timeout_seconds,
            new_execution_mode="brain_research",
            new_assigned_agent="brain_research",
            new_permission_level="L0",
            new_timeout_seconds=_apply_budget_cap(
                _clamp_reroute_timeout(
                    min(timeout_seconds or cfg.research_timeout_seconds, cfg.research_timeout_seconds), cfg
                ),
                budget_timeout,
                cfg,
            ),
            notes=[
                f"research phrasing detected (hints={research_score}) with no code-write intent; "
                "rerouted to in-kernel brain_research (L0) instead of re-dispatching the external agent"
            ],
        )

    # 2. Split reroute: engineering task -> smaller bounded subtasks
    criteria = [str(c).strip() for c in (plan.get("success_criteria") or []) if str(c).strip()]
    steps = [str(s).strip() for s in (plan.get("steps") or plan.get("subtasks") or []) if str(s).strip()]
    units = criteria or steps
    if not units and len(objective or description) >= cfg.split_min_text_chars:
        units = _split_text_units(objective or description)
    if len(units) >= 2:
        parts = min(cfg.split_max_parts, max(2, len(units)))
        chunks = _chunked(units, parts)
        sub_timeout = _clamp_reroute_timeout(
            (timeout_seconds or cfg.max_timeout_seconds) * cfg.split_timeout_ratio, cfg
        )
        if timeout_seconds > 0 and sub_timeout >= timeout_seconds:
            sub_timeout = max(int(cfg.min_timeout_seconds), timeout_seconds // 2)
        sub_timeout = _apply_budget_cap(sub_timeout, budget_timeout, cfg)
        title_base = goal_title or "split task"
        tasks = [
            TimeoutSplitTask(
                title=f"{title_base} 分片 {i + 1}/{len(chunks)}",
                objective="仅完成本分片（其余分片另行排队）：" + "；".join(chunk),
                success_criteria=chunk,
                execution_mode=base.original_execution_mode,
                assigned_agent=inherited_agent,
                permission_level=inherited_level,
                timeout_seconds=sub_timeout,
            )
            for i, chunk in enumerate(chunks)
        ]
        return base.model_copy(
            update={
                "reroute": True,
                "mode": REROUTE_MODE_SPLIT,
                "reason_code": TIMEOUT_REROUTE_SPLIT,
                "new_execution_mode": base.original_execution_mode,
                "new_assigned_agent": inherited_agent,
                "new_permission_level": inherited_level,
                "new_timeout_seconds": sub_timeout,
                "split_tasks": tasks,
                "notes": [
                    f"engineering task split into {len(tasks)} smaller subtasks "
                    f"(subtask timeout {sub_timeout}s < original {timeout_seconds}s)"
                ],
            }
        )

    # 3. Degraded retry: bounded retry with reduced timeout + minimal scope
    new_timeout = _clamp_reroute_timeout((timeout_seconds or cfg.max_timeout_seconds) * cfg.degraded_timeout_ratio, cfg)
    if timeout_seconds > 0 and new_timeout >= timeout_seconds:
        new_timeout = max(int(cfg.min_timeout_seconds), timeout_seconds - 60)
    new_timeout = _apply_budget_cap(new_timeout, budget_timeout, cfg)
    return base.model_copy(
        update={
            "reroute": True,
            "mode": REROUTE_MODE_DEGRADED_RETRY,
            "reason_code": TIMEOUT_REROUTE_DEGRADED_RETRY,
            "new_execution_mode": base.original_execution_mode,
            "new_assigned_agent": inherited_agent,
            "new_permission_level": inherited_level,
            "new_timeout_seconds": new_timeout,
            "notes": [
                f"bounded degraded retry: timeout reduced {timeout_seconds}s -> {new_timeout}s, "
                "expect non-empty partial output; no further same-scope retries"
            ],
        }
    )


# ---------------------------------------------------------------------------
# Bounded execution timeout budget (additive, deterministic; zero LLM, zero network).
#
# Time-based complement to the count-based reroute cap: every timed-out
# code-execution attempt consumes its timeout window from the task's finite
# budget (total seconds AND attempt count). Once either bound is exhausted,
# further timeouts yield a deterministic degraded execution result (explicit
# reason, retryable=False) instead of another reroute — no infinite retry
# loops. Reversible: ExecutionTimeoutBudgetConfig(enabled=False) restores the
# pre-budget behavior.
# ---------------------------------------------------------------------------

TIMEOUT_BUDGET_EXHAUSTED = "TIMEOUT_BUDGET_EXHAUSTED"
TIMEOUT_BUDGET_OK = "TIMEOUT_BUDGET_OK"
DEGRADED_EXECUTION_STATUS = "degraded_timeout"


class ExecutionTimeoutBudgetConfig(BaseModel):
    """Tunable knobs for the bounded per-task execution timeout budget."""

    enabled: bool = True
    # total timeout window (seconds) a task may accumulate over its lifetime
    max_total_timeout_seconds: int = Field(default=3600, ge=60)
    # max number of timed-out attempts before the budget fails closed
    max_timeout_attempts: int = Field(default=5, ge=1, le=20)


_execution_timeout_budget_config = ExecutionTimeoutBudgetConfig()


def get_execution_timeout_budget_config() -> ExecutionTimeoutBudgetConfig:
    return _execution_timeout_budget_config


def set_execution_timeout_budget_config(config: ExecutionTimeoutBudgetConfig) -> None:
    """Replace the process-level execution timeout budget config (kernel switch / unit tests)."""
    global _execution_timeout_budget_config
    _execution_timeout_budget_config = config


def reset_execution_timeout_budget_config() -> None:
    set_execution_timeout_budget_config(ExecutionTimeoutBudgetConfig())


class TimeoutBudgetOutcome(BaseModel):
    """Outcome of one timeout-budget consumption for a task key."""

    allowed: bool
    reason_code: str = ""
    accumulated_timeout_seconds: float = 0.0
    remaining_timeout_seconds: float = 0.0
    timeout_attempts: int = 0
    remaining_attempts: int = 0
    notes: list[str] = Field(default_factory=list)


class ExecutionTimeoutBudget:
    """Bounded per-task timeout budget ledger for the execution path.

    ``consume(key, timeout_seconds)`` records one timed-out attempt (its
    timeout window) and reports whether the task may receive further bounded
    reroutes. Once ``max_total_timeout_seconds`` or ``max_timeout_attempts``
    is reached the budget fails closed (allowed=False,
    reason_code=TIMEOUT_BUDGET_EXHAUSTED) — callers must then return a
    degraded result (``degraded_timeout_execution_result``) instead of
    retrying again. Never raises.
    """

    def __init__(self, config: ExecutionTimeoutBudgetConfig | None = None) -> None:
        self.config = config or get_execution_timeout_budget_config()
        self._ledger: dict[str, dict[str, float]] = {}

    def consume(self, key: str | None, timeout_seconds: float | int = 0) -> TimeoutBudgetOutcome:
        if not key or not self.config.enabled:
            return TimeoutBudgetOutcome(
                allowed=True, reason_code=TIMEOUT_BUDGET_OK, notes=["timeout budget not applied (stateless or disabled)"]
            )
        window = max(0.0, float(timeout_seconds or 0))
        state = self._ledger.setdefault(key, {"seconds": 0.0, "attempts": 0})
        state["seconds"] += window
        state["attempts"] += 1
        cfg = self.config
        accumulated = float(state["seconds"])
        attempts = int(state["attempts"])
        remaining_seconds = max(0.0, float(cfg.max_total_timeout_seconds) - accumulated)
        remaining_attempts = max(0, int(cfg.max_timeout_attempts) - attempts)
        if accumulated >= float(cfg.max_total_timeout_seconds) or attempts >= int(cfg.max_timeout_attempts):
            bounds: list[str] = []
            if accumulated >= float(cfg.max_total_timeout_seconds):
                bounds.append(
                    f"accumulated timeout {int(accumulated)}s >= max_total_timeout_seconds {cfg.max_total_timeout_seconds}s"
                )
            if attempts >= int(cfg.max_timeout_attempts):
                bounds.append(f"timeout attempts {attempts} >= max_timeout_attempts {cfg.max_timeout_attempts}")
            return TimeoutBudgetOutcome(
                allowed=False,
                reason_code=TIMEOUT_BUDGET_EXHAUSTED,
                accumulated_timeout_seconds=accumulated,
                remaining_timeout_seconds=remaining_seconds,
                timeout_attempts=attempts,
                remaining_attempts=remaining_attempts,
                notes=["bounded execution timeout budget exhausted: " + "; ".join(bounds) + " — degrade instead of retrying again"],
            )
        return TimeoutBudgetOutcome(
            allowed=True,
            reason_code=TIMEOUT_BUDGET_OK,
            accumulated_timeout_seconds=accumulated,
            remaining_timeout_seconds=remaining_seconds,
            timeout_attempts=attempts,
            remaining_attempts=remaining_attempts,
        )

    def snapshot(self, key: str | None) -> TimeoutBudgetOutcome:
        """Read-only view of one task's timeout budget (no consumption)."""
        if not key or not self.config.enabled:
            return TimeoutBudgetOutcome(allowed=True, reason_code=TIMEOUT_BUDGET_OK)
        state = self._ledger.get(key, {"seconds": 0.0, "attempts": 0})
        return TimeoutBudgetOutcome(
            allowed=True,
            reason_code=TIMEOUT_BUDGET_OK,
            accumulated_timeout_seconds=float(state["seconds"]),
            remaining_timeout_seconds=max(0.0, float(self.config.max_total_timeout_seconds) - float(state["seconds"])),
            timeout_attempts=int(state["attempts"]),
            remaining_attempts=max(0, int(self.config.max_timeout_attempts) - int(state["attempts"])),
        )

    def reset(self, key: str | None = None) -> None:
        """Restore the timeout budget for one task key (or all keys when key=None)."""
        if key is None:
            self._ledger.clear()
        else:
            self._ledger.pop(key, None)


def degraded_timeout_execution_result(
    reason_code: str,
    *,
    task_key: str = "",
    accumulated_timeout_seconds: float = 0.0,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic degraded execution result for an exhausted bounded timeout budget.

    ``status='degraded_timeout'`` + ``retryable=False`` + explicit
    ``degrade_reason``: the execution path records WHY it stopped and never
    re-enters a retry loop. Never raises.
    """
    return {
        "status": DEGRADED_EXECUTION_STATUS,
        "timed_out": True,
        "retryable": False,
        "reason_code": str(reason_code or ""),
        "task_key": str(task_key or ""),
        "accumulated_timeout_seconds": float(accumulated_timeout_seconds or 0.0),
        "degrade_reason": f"bounded timeout budget exhausted ({reason_code}); returning degraded result instead of retrying",
        "notes": [str(n) for n in (notes or [])],
    }


class TimeoutRerouter:
    """Configured rerouter instance with a bounded per-task reroute ledger.

    The orchestration layer calls ``decide(execution, plan, key=task_key)`` for
    every timed-out code-execution attempt. Each granted reroute consumes one
    unit of the task's finite budget (``config.max_reroutes``); once exhausted,
    further timeouts for the same key yield ``mode="none"`` with
    ``reason_code=TIMEOUT_REROUTE_RETRY_EXHAUSTED`` — explicit, bounded, and
    never unbounded. Call ``reset(key)`` when a task completes/cancels so the
    budget is restored; decisions without a ``key`` remain stateless.

    In addition, a bounded *time-based* execution timeout budget
    (``ExecutionTimeoutBudget``, per-instance ledger, config
    ``ExecutionTimeoutBudgetConfig``) tracks the accumulated timeout window
    per task key; once exhausted, further timeouts yield ``mode="none"`` with
    ``reason_code=TIMEOUT_BUDGET_EXHAUSTED`` and a ready-to-record degraded
    execution result (``decision.degraded_result``) — explicit, bounded, and
    never unbounded.
    """

    def __init__(
        self,
        config: TimeoutRerouteConfig | None = None,
        timeout_budget: ExecutionTimeoutBudget | None = None,
    ) -> None:
        self.config = config or get_timeout_reroute_config()
        self.timeout_budget = timeout_budget if timeout_budget is not None else ExecutionTimeoutBudget()
        self._reroute_counts: dict[str, int] = {}

    def decide(
        self,
        execution: Mapping[str, Any] | None,
        plan: Mapping[str, Any] | None = None,
        key: str | None = None,
        task_budget: Mapping[str, Any] | object | None = None,
    ) -> TimeoutRerouteDecision:
        prior = self._reroute_counts.get(key, 0) if key else 0
        decision = compute_timeout_reroute(
            execution,
            plan=plan,
            config=self.config,
            prior_reroutes=prior,
            task_budget=task_budget,
        )
        # Bounded time-based timeout budget: every timed-out attempt consumes
        # its timeout window from the task's finite budget; once exhausted the
        # decision is mode="none" + TIMEOUT_BUDGET_EXHAUSTED with a ready-to-
        # record degraded execution result (degrade, never retry again).
        budget_exhausted = False
        if key and self.timeout_budget.config.enabled and _is_execution_timed_out(execution, plan):
            execution = dict(execution or {})
            plan = dict(plan or {})
            window = int(execution.get("timeout_seconds") or plan.get("timeout_seconds") or 0)
            outcome = self.timeout_budget.consume(key, window)
            budget_exhausted = not outcome.allowed
        if key and decision.reroute:
            self._reroute_counts[key] = prior + 1
        if budget_exhausted:
            decision = decision.model_copy(
                update={
                    "reroute": False,
                    "mode": REROUTE_MODE_NONE,
                    "reason_code": TIMEOUT_BUDGET_EXHAUSTED,
                    "degraded_result": degraded_timeout_execution_result(
                        TIMEOUT_BUDGET_EXHAUSTED,
                        task_key=key,
                        accumulated_timeout_seconds=outcome.accumulated_timeout_seconds,
                        notes=outcome.notes,
                    ),
                    "notes": list(outcome.notes),
                }
            )
        return decision

    def reroute_count(self, key: str) -> int:
        """Reroutes granted so far for one task key (0 when unknown)."""
        return self._reroute_counts.get(key, 0)

    def reset(self, key: str | None = None) -> None:
        """Restore the reroute budget for one task key (or all keys when key=None)."""
        if key is None:
            self._reroute_counts.clear()
        else:
            self._reroute_counts.pop(key, None)


# ---------------------------------------------------------------------------
# Codex output preflight degradation (additive, deterministic; zero LLM, zero network).
#
# When the cognition layer's bounded Codex output preflight classifies a model
# output as invalid (empty / unclosed_json) or timed out, the execution layer
# must degrade WITHOUT raising: select a fallback execution mode
# (brain_research or skill_first) and record a deterministic reason so the
# degradation is auditable end-to-end.
# ---------------------------------------------------------------------------

CODEX_PREFLIGHT_FALLBACK_RESEARCH = "brain_research"
CODEX_PREFLIGHT_FALLBACK_SKILL_FIRST = "skill_first"
CODEX_PREFLIGHT_FALLBACK_AGENT_RESEARCH = "brain_research"
CODEX_PREFLIGHT_FALLBACK_AGENT_SKILL = "skill_runtime"
CODEX_PREFLIGHT_FALLBACK_PERMISSION = "L0"

_SKILL_AGENT_HINTS = {"skill_runtime", "skill_first"}


class CodexPreflightDegradation(BaseModel):
    """Deterministic fallback decision for one codex-output-preflight failure."""

    reason_code: str = ""
    fallback_execution_mode: str = CODEX_PREFLIGHT_FALLBACK_RESEARCH  # brain_research | skill_first
    fallback_assigned_agent: str = CODEX_PREFLIGHT_FALLBACK_AGENT_RESEARCH
    fallback_permission_level: str = CODEX_PREFLIGHT_FALLBACK_PERMISSION
    recorded_reason: str = ""
    notes: list[str] = Field(default_factory=list)


def select_codex_preflight_fallback_mode(reason_code: str, *, original_assigned_agent: str = "") -> str:
    """Deterministic fallback execution mode for one codex-output-preflight failure.

    ``skill_first`` only when the failed path already explicitly targeted the
    skill runtime; otherwise in-kernel ``brain_research`` (L0, bounded, no
    external dispatch). Never raises.
    """
    agent = str(original_assigned_agent or "").strip().lower()
    if agent in _SKILL_AGENT_HINTS:
        return CODEX_PREFLIGHT_FALLBACK_SKILL_FIRST
    return CODEX_PREFLIGHT_FALLBACK_RESEARCH


def codex_preflight_degradation(reason_code: str, *, original_assigned_agent: str = "") -> CodexPreflightDegradation:
    """Build the deterministic degradation decision for one codex-output-preflight failure.

    Records WHY the execution degraded (``reason_code`` + ``recorded_reason``)
    and selects the bounded fallback execution mode. Never raises.
    """
    code = str(reason_code or "").strip() or "CODEX_OUTPUT_INVALID"
    mode = select_codex_preflight_fallback_mode(code, original_assigned_agent=original_assigned_agent)
    agent = (
        CODEX_PREFLIGHT_FALLBACK_AGENT_SKILL
        if mode == CODEX_PREFLIGHT_FALLBACK_SKILL_FIRST
        else CODEX_PREFLIGHT_FALLBACK_AGENT_RESEARCH
    )
    recorded = (
        f"codex output preflight failed ({code}); degraded to {mode} execution "
        f"with deterministic reason {code}"
    )
    return CodexPreflightDegradation(
        reason_code=code,
        fallback_execution_mode=mode,
        fallback_assigned_agent=agent,
        fallback_permission_level=CODEX_PREFLIGHT_FALLBACK_PERMISSION,
        recorded_reason=recorded,
        notes=[recorded],
    )
