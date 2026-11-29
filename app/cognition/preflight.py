"""Deterministic ActionPreflight & Plan Compiler Guard (V3.0 M1, P0-1).

Thin-kernel safety boundary executed BEFORE dispatching any external Agent:
  - Strictly fail-closed: any unexpected internal error rejects execution cleanly.
  - Zero LLM calls: 100% deterministic Python validation.
  - Eliminates L0 `read-only` vs file-write intent conflicts (0 agent launches, 0 wasted retries).
  - Rejects path traversal in VerificationSpec, unavailable/mismatched agents, duplicate recent plans,
    timeout/budget violations, and policy denials with structured reason codes.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Sequence

from pydantic import BaseModel, Field, ValidationError

from app.agents.registry import AgentRegistry
from app.cognition.interfaces import (
    DEFAULT_GOAL_REQUIRED_FIELDS,
    DEFAULT_PLAN_REQUIRED_FIELDS,
    MAX_GOAL_OUTPUT_CHARS,
    MAX_PLAN_OUTPUT_CHARS,
    SOFT_GOAL_OUTPUT_CHARS,
    SOFT_PLAN_OUTPUT_CHARS,
    SOFT_TEXT_FIELD_CHARS,
    SOFT_TITLE_FIELD_CHARS,
    ActionPlan,
    GoalPlanOutputGuardConfig,
    GoalProposal,
    OutputGuardReport,
)
from app.core.enums import PermissionLevel
from app.drives.arbitration import derive_code_execution_timeout
from app.governance.interfaces import BudgetStatus, PolicyVerdict
from app.orchestration.orchestrator import compute_plan_hash
from app.perception.interfaces import utcnow

COMPILER_VERSION = "v3.0-m1"

_ALLOWED_VERIFICATION_KINDS = {
    "non_empty_output",
    "file_exists",
    "min_output_chars",
    "contains_keywords",
}

# Bilingual write-to-disk intent patterns (EN + ZH)
_WRITE_INTENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(write\s+(?:it\s+|the\s+\w+\s+)?to|save\s+(?:it\s+|the\s+\w+\s+)?to|create\s+(?:a\s+|the\s+)?file|"
        r"output\s+(?:a\s+|the\s+)?file|modify\s+(?:a\s+|the\s+)?file|edit\s+(?:a\s+|the\s+)?file|"
        r"apply\s+patch|git\s+commit|mkdir\b|touch\s+\S+|tee\s+\S+|cat\s*>\s*\S+)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(result\.md|report\.md|summary\.md|output\.json|notes\.md)\b.{0,40}"
        r"\b(write|save|create|output|generate|update|append|store)\b|"
        r"\b(write|save|create|output|generate|update|append|store)\b.{0,40}"
        r"\b(result\.md|report\.md|summary\.md|output\.json|notes\.md)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(写入|写到|保存为|保存到|保存文件|创建文件|新建文件|生成文件|输出文件|修改文件|编辑文件|更新文件|落盘|写入磁盘)"
    ),
)

# Explicit read-only qualifiers that cancel false-positive matches when no file_exists spec is present
_READ_ONLY_NEGATION_RE = re.compile(
    r"(do\s+not\s+(?:write|modify|create|edit)|read[- ]only|without\s+(?:writing|modifying)|"
    r"只读|不要写入|不修改文件|仅输出到终端|仅返回文本)",
    re.IGNORECASE,
)


def detect_write_intent(plan: ActionPlan) -> list[str]:
    """Return concrete deterministic signals indicating the plan requires filesystem writes."""
    reasons: list[str] = []

    # 1. Explicit file_exists verification spec is an unambiguous filesystem write requirement
    for idx, spec in enumerate(plan.verification or []):
        if str(spec.kind or "").strip() == "file_exists":
            reasons.append(f"verification[{idx}] requires file_exists('{spec.target}')")

    # 2. Scan objective, description, expected_output, and success_criteria
    segments = [
        ("objective", plan.objective or ""),
        ("description", plan.description or ""),
        ("expected_output", plan.expected_output or ""),
        ("success_criteria", " ; ".join(plan.success_criteria or [])),
    ]
    for field_name, text in segments:
        if not text.strip():
            continue
        for pat in _WRITE_INTENT_PATTERNS:
            m = pat.search(text)
            if m:
                # Allow explicit negation ONLY in the same segment (e.g., "do not write files")
                # unless the match itself was directly demanding writing a specific file
                if _READ_ONLY_NEGATION_RE.search(text) and "result.md" not in m.group(0).lower():
                    continue
                reasons.append(f"{field_name} implies file write ('{m.group(0).strip()[:48]}')")
                break
    return reasons


def _is_brain_research_plan(plan_obj: ActionPlan) -> bool:
    """Return True when ActionPlan targets the kernel-hosted Brain-Native Research path."""
    mode = str(getattr(plan_obj, "execution_mode", "") or "").strip().lower()
    agent = str(plan_obj.assigned_agent or "").strip().lower()
    return mode == "brain_research" or agent == "brain_research"


def _is_skill_first_plan(plan_obj: ActionPlan) -> bool:
    """Return True when ActionPlan targets kernel-hosted direct SkillRuntime execution."""
    mode = str(getattr(plan_obj, "execution_mode", "") or "").strip().lower()
    inv = getattr(plan_obj, "skill_invocation", None)
    return (
        mode == "skill_first"
        and isinstance(inv, dict)
        and bool(str(inv.get("skill_key") or "").strip())
    )


class PreflightResult(BaseModel):
    decision: str  # ACCEPT | REJECT | REQUIRE_APPROVAL
    reason_codes: list[str] = Field(default_factory=list)
    plan_hash: str = ""
    effective_level: str = PermissionLevel.L0.value
    sandbox_mode: str = "read-only"
    compiler_version: str = COMPILER_VERSION
    checked_at: datetime = Field(default_factory=utcnow)
    notes: list[str] = Field(default_factory=list)


class ActionPreflight:
    """Deterministic pre-dispatch compiler & safety guard (fail-closed)."""

    def __init__(self, *, max_task_timeout_seconds: int = 600) -> None:
        self.max_task_timeout_seconds = max(30, int(max_task_timeout_seconds))

    def validate(
        self,
        *,
        plan: Any,
        verdict: PolicyVerdict | None = None,
        registry: AgentRegistry | None = None,
        budget: BudgetStatus | None = None,
        recent_plan_hashes: Sequence[str] = (),
    ) -> PreflightResult:
        """Fail-closed validation of an ActionPlan before any external Agent is spawned."""
        now = utcnow()
        try:
            return self._validate_inner(
                plan=plan,
                verdict=verdict,
                registry=registry,
                budget=budget,
                recent_plan_hashes=recent_plan_hashes,
                now=now,
            )
        except Exception as exc:  # pragma: no cover - defensive fail-closed net
            return PreflightResult(
                decision="REJECT",
                reason_codes=["PREFLIGHT_INTERNAL_ERROR"],
                checked_at=now,
                notes=[f"Fail-closed preflight exception: {exc}"],
            )

    def _validate_inner(
        self,
        *,
        plan: Any,
        verdict: PolicyVerdict | None,
        registry: AgentRegistry | None,
        budget: BudgetStatus | None,
        recent_plan_hashes: Sequence[str],
        now: datetime,
    ) -> PreflightResult:
        reason_codes: list[str] = []
        notes: list[str] = []

        # 1. Schema & Type validation
        if isinstance(plan, dict):
            try:
                plan_obj = ActionPlan.model_validate(plan)
            except Exception as exc:
                return PreflightResult(
                    decision="REJECT",
                    reason_codes=["INVALID_PLAN_SCHEMA"],
                    checked_at=now,
                    notes=[f"ActionPlan schema validation failed: {exc}"],
                )
        elif isinstance(plan, ActionPlan):
            plan_obj = plan
        else:
            return PreflightResult(
                decision="REJECT",
                reason_codes=["INVALID_PLAN_TYPE"],
                checked_at=now,
                notes=[f"Expected ActionPlan or dict, got {type(plan).__name__}"],
            )

        if not plan_obj.should_execute:
            return PreflightResult(
                decision="REJECT",
                reason_codes=["PLAN_NOT_EXECUTABLE"],
                plan_hash=compute_plan_hash(plan_obj),
                checked_at=now,
                notes=["should_execute is False"],
            )

        if not (plan_obj.objective or "").strip() or len(plan_obj.objective.strip()) < 5:
            reason_codes.append("EMPTY_OR_TRIVIAL_OBJECTIVE")
            notes.append("Plan objective must be a concrete instruction (>= 5 chars)")

        # Check VerificationSpec sanity & prevent path traversal
        for idx, spec in enumerate(plan_obj.verification or []):
            kind = str(spec.kind or "").strip()
            if kind not in _ALLOWED_VERIFICATION_KINDS:
                reason_codes.append("INVALID_VERIFICATION_SPEC")
                notes.append(f"Unknown verification[{idx}].kind '{kind}'")
            if kind == "file_exists":
                tgt = str(spec.target or "").strip()
                if not tgt or ".." in tgt.split("/") or tgt.startswith("/"):
                    reason_codes.append("UNSAFE_VERIFICATION_TARGET")
                    notes.append(f"verification[{idx}].target '{tgt}' must be a safe workspace-relative path")

        plan_hash = compute_plan_hash(plan_obj)
        is_brain_research = _is_brain_research_plan(plan_obj)
        is_skill_first = _is_skill_first_plan(plan_obj)
        is_kernel_hosted = is_brain_research or is_skill_first
        eff_level = (
            verdict.effective_level if verdict is not None else str(plan_obj.permission_level or PermissionLevel.L0.value)
        )
        sandbox_mode = (
            verdict.sandbox_mode
            if verdict is not None
            else ("read-only" if eff_level == PermissionLevel.L0.value else "workspace-write")
        )

        # 2. Hard L0 read-only vs filesystem write-intent mismatch check
        # (Kernel-hosted brain_research & skill_first run without dispatching an external shell CLI agent)
        if not is_kernel_hosted and (eff_level == PermissionLevel.L0.value or sandbox_mode == "read-only"):
            write_signals = detect_write_intent(plan_obj)
            if write_signals:
                reason_codes.append("PERMISSION_MISMATCH")
                notes.extend(write_signals)

        # 3. Disallowed sandbox invariant
        if sandbox_mode not in {"read-only", "workspace-write"}:
            reason_codes.append("UNSAFE_SANDBOX_MODE")
            notes.append(f"Disallowed sandbox_mode '{sandbox_mode}'")

        # 4. Duplicate recent plan hash suppression
        if recent_plan_hashes and plan_hash in set(recent_plan_hashes):
            reason_codes.append("DUPLICATE_PLAN")
            notes.append(f"Identical plan_hash {plan_hash[:12]} already seen in recent window")

        # 5. External Agent availability & capability check (skipped for kernel-hosted brain_research / skill_first)
        if registry is not None and not is_kernel_hosted:
            healthy = registry.list_healthy()
            if not healthy:
                reason_codes.append("AGENT_UNAVAILABLE")
                notes.append("No healthy external AgentProvider is currently available")
            else:
                req_agent = (plan_obj.assigned_agent or "").strip()
                req_cap = (plan_obj.required_capability or "").strip()
                healthy_ids = {c.agent_id for c in healthy}
                if req_agent and req_agent not in healthy_ids:
                    # Only fail if no other healthy agent satisfies required_capability
                    cap_matched = [c for c in healthy if not req_cap or req_cap in (c.capabilities or [])]
                    if not cap_matched:
                        reason_codes.append("AGENT_UNAVAILABLE")
                        notes.append(
                            f"Assigned agent '{req_agent}' is unavailable and no healthy fallback supports '{req_cap}'"
                        )

        # 6. Budget & Concurrency check
        if budget is not None:
            if not budget.allowed:
                code = "CONCURRENCY_LIMIT" if "concurrent" in (budget.reason or "").lower() else "BUDGET_EXCEEDED"
                reason_codes.append(code)
                notes.append(f"Budget/concurrency rejected: {budget.reason}")
            effective_max_timeout = self.max_task_timeout_seconds
            if budget.allowed:
                # Budget-derived code-execution timeout: as the daily task/token budget
                # drains, the maximum acceptable plan timeout shrinks toward a minimum
                # window (fail-closed: too-long tasks are rejected, not shrunk, here).
                effective_max_timeout = derive_code_execution_timeout(
                    budget,
                    base_timeout_seconds=self.max_task_timeout_seconds,
                    min_timeout_seconds=30,
                    max_timeout_seconds=self.max_task_timeout_seconds,
                )
            if plan_obj.timeout_seconds > effective_max_timeout and verdict is None:
                reason_codes.append("TIMEOUT_EXCEEDS_BUDGET")
                notes.append(
                    f"Requested timeout {plan_obj.timeout_seconds}s exceeds budget-derived max "
                    f"{effective_max_timeout}s (hard limit {self.max_task_timeout_seconds}s)"
                )

        # 7. Governance Policy alignment (preflight NEVER weakens governance)
        if verdict is not None:
            if verdict.denied:
                reason_codes.append("POLICY_DENIED")
                notes.append(verdict.reason or "Denied by Governance")
            elif verdict.requires_approval and not reason_codes:
                return PreflightResult(
                    decision="REQUIRE_APPROVAL",
                    reason_codes=["REQUIRES_HUMAN_APPROVAL"],
                    plan_hash=plan_hash,
                    effective_level=eff_level,
                    sandbox_mode=sandbox_mode,
                    checked_at=now,
                    notes=[verdict.reason or "Requires human approval"],
                )

        # Deduplicate reason codes preserving order
        dedup_codes = list(dict.fromkeys(reason_codes))
        decision = "REJECT" if dedup_codes else "ACCEPT"
        return PreflightResult(
            decision=decision,
            reason_codes=dedup_codes,
            plan_hash=plan_hash,
            effective_level=eff_level,
            sandbox_mode=sandbox_mode,
            checked_at=now,
            notes=notes,
        )


# ---------------------------------------------------------------------------
# Goal/Plan Bounded-Output Protection (additive; disable-able via config.enabled)
#
# Deterministic guard executed BEFORE a goal/plan candidate is accepted by the
# kernel (zero LLM calls, zero network, fail-safe):
#   - hard max-length cap on the serialized candidate (OVER_LENGTH)
#   - candidate must parse to a top-level JSON object (MALFORMED_JSON)
#   - truncation heuristics: unbalanced containers / unterminated string /
#     dangling tail token (TRUNCATED)
#   - required fields present & non-empty (MISSING_REQUIRED_FIELD)
#   - short-conclusion preference: passing candidates have long text fields
#     shortened to a soft cap (SHORTENED)
#   - on any failure: returns a conservative short goal/plan; NEVER raises.
# ---------------------------------------------------------------------------

GOAL_OUTPUT_GUARD_VERSION = "v1"

GUARD_OK = "OK"
GUARD_DISABLED = "GUARD_DISABLED"
GUARD_EMPTY = "EMPTY_OUTPUT"
GUARD_OVER_LENGTH = "OVER_LENGTH"
GUARD_MALFORMED_JSON = "MALFORMED_JSON"
GUARD_TRUNCATED = "TRUNCATED"
GUARD_MISSING_FIELD = "MISSING_REQUIRED_FIELD"
GUARD_SHORTENED = "SHORTENED"
GUARD_REPAIRED = "REPAIRED"

CONSERVATIVE_GOAL_TITLE = "保守短目标：只读观察"
CONSERVATIVE_GOAL_DESCRIPTION = (
    "输出保护回退：候选目标输出异常，回退为最小保守目标——仅执行只读观察，"
    "输出简短结论（不超过 200 字），不写入文件、不升级权限、不触发外部 Agent。"
)
CONSERVATIVE_PLAN_OBJECTIVE = "保守短计划：只读状态观察并输出简短结论"
CONSERVATIVE_PLAN_DESCRIPTION = (
    "输出保护回退计划：L0 只读、内核内执行、无外部 Agent、无文件写入，"
    "输出简短只读观察结论，保持最小动作面。"
)


class OutputGuardVerdict(BaseModel):
    """Deterministic verdict for one candidate goal/plan output."""

    ok: bool
    reason_code: str = GUARD_OK
    candidate_len: int = 0
    limit: int = 0
    notes: list[str] = Field(default_factory=list)


_goal_plan_guard_config = GoalPlanOutputGuardConfig()


def get_goal_plan_guard_config() -> GoalPlanOutputGuardConfig:
    return _goal_plan_guard_config


def set_goal_plan_guard_config(config: GoalPlanOutputGuardConfig) -> None:
    """Replace the process-level guard config (kernel switch / unit tests)."""
    global _goal_plan_guard_config
    _goal_plan_guard_config = config


def reset_goal_plan_guard_config() -> None:
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig())


def detect_json_truncation(text: str) -> bool:
    """Deterministic truncation heuristic for a JSON candidate text.

    True when container depth is unbalanced, a string literal stays
    unterminated, a stray closing bracket appears, or a dangling `:`/`,`
    tail indicates the stream was cut mid-structure.
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    depth = 0
    in_string = False
    escape = False
    last_sig = ""
    for ch in stripped:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                last_sig = '"'
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "{[":
            depth += 1
            last_sig = ch
            continue
        if ch in "}]":
            if last_sig in (",", ":"):
                return True
            depth -= 1
            if depth < 0:
                return True
            last_sig = ch
            continue
        if not ch.isspace():
            last_sig = ch
    if in_string or depth > 0:
        return True
    return last_sig in (",", ":")


def extract_candidate_json(raw: str) -> str | None:
    """Best-effort extraction of a JSON object candidate from raw LLM text.

    Handles markdown code fences and leading/trailing prose. Returns None
    when no balanced ``{...}`` object can be located (missing anchor or truncated).
    """
    text = (raw or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        return fence.group(1)
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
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
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return None


def repair_candidate_json(raw: str) -> str | None:
    """Deterministic, safe structural repair for truncated/malformed JSON candidates.

    Bounded single-pass repair that NEVER invents content:
      - closes an unterminated string literal and unbalanced ``{``/``[`` containers,
      - trims a dangling incomplete tail (bare trailing comma, dangling colon, or a
        key without value) by falling back to the last complete top-level member,
      - returns the repaired text ONLY when it parses to a top-level JSON object.
    Returns ``None`` when no safe repair exists (empty input, no object anchor, stray
    closing bracket, or unparseable after closing/trimming).
    """
    text = (raw or "").strip()
    start = text.find("{")
    if start == -1:
        return None
    segment = text[start:]

    out: list[str] = []
    stack: list[str] = []
    in_string = False
    escape = False
    last_complete = -1  # len(out) right after a complete top-level member
    for ch in segment:
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            continue
        if ch in "{[":
            stack.append(ch)
            out.append(ch)
            continue
        if ch in "}]":
            if not stack:
                return None  # stray closing bracket: malformed beyond safe repair
            stack.pop()
            out.append(ch)
            if len(stack) == 1:
                last_complete = len(out)  # top-level member (container value) closed
            continue
        if ch == "," and len(stack) == 1:
            last_complete = len(out)  # previous top-level scalar/member value complete
        out.append(ch)

    if in_string:
        out.append('"')
    out.extend("}" if ch == "{" else "]" for ch in reversed(stack))
    if not out:
        return None
    candidates = ["".join(out)]
    if last_complete > 0:
        candidates.append("".join(out[:last_complete]) + "}")
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return candidate
    return None


def _repaired_plan_is_safe(plan: ActionPlan) -> bool:
    """A repaired plan is only safe when preflight would not reject its verification kinds."""
    return all(
        str(spec.kind or "").strip() in _ALLOWED_VERIFICATION_KINDS for spec in (plan.verification or [])
    )


def guard_candidate_output(
    raw: str,
    *,
    kind: str,
    config: GoalPlanOutputGuardConfig | None = None,
) -> OutputGuardVerdict:
    """Deterministically validate one raw goal/plan candidate text (kind='goal'|'plan')."""
    cfg = config or _goal_plan_guard_config
    limit = cfg.max_goal_chars if kind == "goal" else cfg.max_plan_chars
    text = (raw or "").strip()
    if not cfg.enabled:
        return OutputGuardVerdict(ok=True, reason_code=GUARD_DISABLED, candidate_len=len(text), limit=limit)
    if not text:
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_EMPTY, limit=limit,
            notes=["candidate output is empty or whitespace-only"],
        )
    if len(text) > limit:
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_OVER_LENGTH, candidate_len=len(text), limit=limit,
            notes=[f"candidate length {len(text)} exceeds hard limit {limit}"],
        )
    candidate = extract_candidate_json(text)
    if candidate is None:
        if detect_json_truncation(text):
            return OutputGuardVerdict(
                ok=False, reason_code=GUARD_TRUNCATED, candidate_len=len(text), limit=limit,
                notes=["candidate stream appears truncated (unbalanced containers or unterminated string)"],
            )
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_MALFORMED_JSON, candidate_len=len(text), limit=limit,
            notes=["no balanced JSON object found in candidate"],
        )
    if detect_json_truncation(candidate):
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_TRUNCATED, candidate_len=len(text), limit=limit,
            notes=["candidate JSON object appears truncated"],
        )
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_MALFORMED_JSON, candidate_len=len(text), limit=limit,
            notes=["candidate JSON object failed to parse"],
        )
    if not isinstance(data, dict):
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_MALFORMED_JSON, candidate_len=len(text), limit=limit,
            notes=["top-level JSON must be an object"],
        )
    required = cfg.goal_required_fields if kind == "goal" else cfg.plan_required_fields
    missing = [field for field in required if not str(data.get(field) or "").strip()]
    if missing:
        return OutputGuardVerdict(
            ok=False, reason_code=GUARD_MISSING_FIELD, candidate_len=len(text), limit=limit,
            notes=[f"missing/empty required field: {field}" for field in missing],
        )
    return OutputGuardVerdict(ok=True, reason_code=GUARD_OK, candidate_len=len(text), limit=limit)


def _dump_candidate(candidate: Any) -> str:
    try:
        data = candidate.model_dump(mode="json") if isinstance(candidate, BaseModel) else candidate
        return json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


def _coerce_goal_model(candidate: GoalProposal | dict[str, Any] | str) -> GoalProposal | None:
    if isinstance(candidate, GoalProposal):
        return candidate
    try:
        if isinstance(candidate, dict):
            return GoalProposal.model_validate(candidate)
        raw = str(candidate or "").strip()
        if not raw:
            return None
        candidate_json = extract_candidate_json(raw)
        if candidate_json is None:
            return None
        return GoalProposal.model_validate(json.loads(candidate_json))
    except (ValidationError, json.JSONDecodeError, ValueError, TypeError):
        return None


def _coerce_plan_model(candidate: ActionPlan | dict[str, Any] | str) -> ActionPlan | None:
    if isinstance(candidate, ActionPlan):
        return candidate
    try:
        if isinstance(candidate, dict):
            return ActionPlan.model_validate(candidate)
        raw = str(candidate or "").strip()
        if not raw:
            return None
        candidate_json = extract_candidate_json(raw)
        if candidate_json is None:
            return None
        return ActionPlan.model_validate(json.loads(candidate_json))
    except (ValidationError, json.JSONDecodeError, ValueError, TypeError):
        return None


def conservative_goal_proposal(drive_type: str = "", reason_code: str = GUARD_OK) -> GoalProposal:
    """Deterministic minimal read-only goal used when the guard rejects a candidate."""
    return GoalProposal(
        should_act=True,
        title=CONSERVATIVE_GOAL_TITLE,
        description=CONSERVATIVE_GOAL_DESCRIPTION,
        drive_type=str(drive_type or "").strip() or "curiosity",
        success_criteria=[
            "产出简短只读观察结论（不超过 200 字）",
            "不写入文件、不升级权限、不触发外部 Agent",
        ],
        expected_outcome={"bounded": True, "read_only": True, "guard_fallback": True},
        rationale=f"goal-plan-output-guard fallback ({reason_code})" if reason_code else "goal-plan-output-guard fallback",
        output_guard=reason_code,
    )


def conservative_action_plan(goal_title: str = "", reason_code: str = GUARD_OK) -> ActionPlan:
    """Deterministic minimal kernel-hosted L0 read-only plan (no external agent, no writes)."""
    return ActionPlan(
        should_execute=True,
        goal_title=str(goal_title or "").strip()[:SOFT_TITLE_FIELD_CHARS] or CONSERVATIVE_GOAL_TITLE,
        objective=CONSERVATIVE_PLAN_OBJECTIVE,
        description=CONSERVATIVE_PLAN_DESCRIPTION,
        execution_mode="brain_research",
        assigned_agent="brain_research",
        required_capability="general_task",
        expected_output="简短只读观察结论（不超过 200 字）",
        timeout_seconds=120,
        permission_level=PermissionLevel.L0.value,
        success_criteria=["产出简短只读观察结论", "无文件写入、无权限升级"],
        rationale=f"goal-plan-output-guard fallback ({reason_code})" if reason_code else "goal-plan-output-guard fallback",
        output_guard=reason_code,
    )


def _shorten_text_field(value: str, limit: int) -> str:
    if limit <= 0 or len(value) <= limit:
        return value
    cut = value[:limit]
    for sep in ("。", ". ", "；", "; ", "，", ", ", "、", " "):
        idx = cut.rfind(sep)
        if idx >= limit // 2:
            return cut[: idx + len(sep)].rstrip()
    return cut.rstrip()


def shorten_goal_for_output(goal: GoalProposal, config: GoalPlanOutputGuardConfig | None = None) -> GoalProposal:
    """Short-conclusion preference: bound long text fields of a passing goal candidate."""
    cfg = config or _goal_plan_guard_config
    updates: dict[str, str] = {}
    for field_name in ("title", "description", "rationale"):
        limit = cfg.soft_title_field_chars if field_name == "title" else cfg.soft_text_field_chars
        current = str(getattr(goal, field_name) or "")
        if len(current) > limit:
            updates[field_name] = _shorten_text_field(current, limit)
    if not updates:
        return goal
    return goal.model_copy(update=updates)


def shorten_plan_for_output(plan: ActionPlan, config: GoalPlanOutputGuardConfig | None = None) -> ActionPlan:
    """Short-conclusion preference: bound long text fields of a passing plan candidate."""
    cfg = config or _goal_plan_guard_config
    updates: dict[str, str] = {}
    for field_name in ("goal_title", "objective", "description", "expected_output"):
        limit = cfg.soft_title_field_chars if field_name in ("goal_title", "objective") else cfg.soft_text_field_chars
        current = str(getattr(plan, field_name) or "")
        if len(current) > limit:
            updates[field_name] = _shorten_text_field(current, limit)
    if not updates:
        return plan
    return plan.model_copy(update=updates)


def protect_goal_output(
    candidate: GoalProposal | dict[str, Any] | str,
    *,
    drive_type: str = "",
    config: GoalPlanOutputGuardConfig | None = None,
    report: OutputGuardReport | None = None,
) -> GoalProposal:
    """Guard a goal candidate before acceptance; never raises.

    Passing candidates are returned (with short-conclusion shortening applied);
    truncated/malformed raw candidates are first offered a safe structural repair
    (``GUARD_REPAIRED``); empty/oversized/unrepairable/field-missing candidates are
    replaced by the conservative short fallback goal. When ``report`` is provided,
    repair/verdict telemetry is accumulated on it.
    """
    cfg = config or _goal_plan_guard_config
    model = _coerce_goal_model(candidate)
    repaired = False
    if model is None and cfg.enabled and isinstance(candidate, str):
        repaired_text = repair_candidate_json(candidate)
        if repaired_text is not None:
            try:
                data = json.loads(repaired_text)
                if isinstance(data, dict):
                    model = GoalProposal.model_validate(data)
                    repaired = True
            except (ValidationError, json.JSONDecodeError, ValueError, TypeError):
                model = None
    if model is not None and repaired and not model.drive_type and drive_type:
        model = model.model_copy(update={"drive_type": drive_type})
    if model is None:
        raw = candidate if isinstance(candidate, str) else _dump_candidate(candidate)
        verdict = guard_candidate_output(raw, kind="goal", config=cfg)
        fallback = conservative_goal_proposal(drive_type=drive_type, reason_code=verdict.reason_code)
        if report is not None:
            report.verdict = fallback.output_guard
        return fallback
    if not cfg.enabled:
        if report is not None:
            report.verdict = GUARD_DISABLED
        return model
    verdict = guard_candidate_output(_dump_candidate(model), kind="goal", config=cfg)
    if not verdict.ok:
        fallback = conservative_goal_proposal(drive_type=drive_type, reason_code=verdict.reason_code)
        if report is not None:
            report.verdict = fallback.output_guard
        return fallback
    guard_code = ""
    if repaired:
        guard_code = GUARD_REPAIRED
        if report is not None:
            report.repair_count += 1
    shortened = shorten_goal_for_output(model, cfg)
    if shortened is not model:
        model = shortened
        if not guard_code:
            guard_code = GUARD_SHORTENED
    if report is not None:
        report.verdict = guard_code or GUARD_OK
    if guard_code:
        model = model.model_copy(update={"output_guard": guard_code})
    return model


def protect_plan_output(
    candidate: ActionPlan | dict[str, Any] | str,
    *,
    goal_title: str = "",
    config: GoalPlanOutputGuardConfig | None = None,
    report: OutputGuardReport | None = None,
) -> ActionPlan:
    """Guard a plan candidate before acceptance; never raises.

    Passing candidates are returned (with short-conclusion shortening applied);
    truncated/malformed raw candidates are first offered a safe structural repair
    (``GUARD_REPAIRED``; a repaired plan must keep only preflight-legal verification
    kinds); empty/oversized/unrepairable/field-missing candidates are replaced
    by the conservative short fallback plan (kernel-hosted L0 brain_research).
    When ``report`` is provided, repair/verdict telemetry is accumulated on it.
    """
    cfg = config or _goal_plan_guard_config
    model = _coerce_plan_model(candidate)
    repaired = False
    if model is None and cfg.enabled and isinstance(candidate, str):
        repaired_text = repair_candidate_json(candidate)
        if repaired_text is not None:
            try:
                data = json.loads(repaired_text)
                if isinstance(data, dict):
                    candidate_plan = ActionPlan.model_validate(data)
                    if _repaired_plan_is_safe(candidate_plan):
                        model = candidate_plan
                        repaired = True
            except (ValidationError, json.JSONDecodeError, ValueError, TypeError):
                model = None
    if model is None:
        raw = candidate if isinstance(candidate, str) else _dump_candidate(candidate)
        verdict = guard_candidate_output(raw, kind="plan", config=cfg)
        fallback = conservative_action_plan(goal_title=goal_title, reason_code=verdict.reason_code)
        if report is not None:
            report.verdict = fallback.output_guard
        return fallback
    if not cfg.enabled:
        if report is not None:
            report.verdict = GUARD_DISABLED
        return model
    verdict = guard_candidate_output(_dump_candidate(model), kind="plan", config=cfg)
    if not verdict.ok:
        fallback = conservative_action_plan(goal_title=goal_title, reason_code=verdict.reason_code)
        if report is not None:
            report.verdict = fallback.output_guard
        return fallback
    guard_code = ""
    if repaired:
        guard_code = GUARD_REPAIRED
        if report is not None:
            report.repair_count += 1
    shortened = shorten_plan_for_output(model, cfg)
    if shortened is not model:
        model = shortened
        if not guard_code:
            guard_code = GUARD_SHORTENED
    if report is not None:
        report.verdict = guard_code or GUARD_OK
    if guard_code:
        model = model.model_copy(update={"output_guard": guard_code})
    return model
