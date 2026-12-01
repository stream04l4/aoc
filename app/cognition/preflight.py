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
import os
import math
import re
from datetime import datetime
from typing import Any, Mapping, Sequence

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
from app.cognition.output_contract_precheck import (
    FAIL_CLOSED_INCONCLUSIVE,
    PRECHECK_NORMALIZED,
    PRECHECK_OK,
    REASON_TIMEOUT_DEGRADED,
    OutputContract,
    precheck_text,
)
from app.core.enums import PermissionLevel
from app.drives.arbitration import CODE_EXECUTION_MODES, derive_code_execution_timeout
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


class CodeStructureCheckResult(BaseModel):
    """Deterministic closure pre-check outcome for one JSON/code text."""

    closed: bool
    fence_delimiters: int = 0
    unclosed_fence: bool = False
    bracket_depth: int = 0
    stray_close: bool = False
    notes: list[str] = Field(default_factory=list)


def check_code_structure_closure(text: str | None) -> CodeStructureCheckResult:
    """Deterministic pre-check that JSON/code content is structurally closed.

    Zero LLM, zero network, never raises. Two complementary checks:
      - markdown code fences: an odd number of ```` ``` ````/``~~~`` delimiter
        lines means an opened code block was never closed;
      - bracket/brace/parenthesis balance: a stateful scan that skips string
        literals (with backslash escapes), ``#`` line comments and ``/* */``
        block comments. A closer on an empty stack (stray close) or a positive
        residual depth (unclosed container) marks the structure unclosed.
    """
    raw = "" if text is None else str(text)
    fence_count = 0
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence_count += 1
    unclosed_fence = fence_count % 2 == 1

    stack: list[str] = []
    stray_close = False
    in_string: str | None = None
    escape = False
    in_line_comment = False
    in_block_comment = False
    prev = ""
    for ch in raw:
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            prev = ch
            continue
        if in_block_comment:
            if prev == "*" and ch == "/":
                in_block_comment = False
            prev = ch
            continue
        if in_string is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_string:
                in_string = None
            prev = ch
            continue
        if ch == "#":
            in_line_comment = True
            prev = ch
            continue
        if ch in ("'", '"'):
            in_string = ch
            prev = ch
            continue
        if prev == "/" and ch == "*":
            in_block_comment = True
            prev = ch
            continue
        if ch in "{[(":
            stack.append(ch)
        elif ch in "}])":
            if stack:
                stack.pop()
            else:
                stray_close = True
        prev = ch

    depth = len(stack)
    notes: list[str] = []
    if unclosed_fence:
        notes.append(f"unclosed markdown code fence ({fence_count} delimiter lines)")
    if stray_close:
        notes.append("stray closing bracket/paren/brace outside any opened container")
    if depth > 0:
        notes.append(f"{depth} container(s) opened but never closed")
    return CodeStructureCheckResult(
        closed=not (unclosed_fence or stray_close or depth > 0),
        fence_delimiters=fence_count,
        unclosed_fence=unclosed_fence,
        bracket_depth=depth,
        stray_close=stray_close,
        notes=notes,
    )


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

# ---------------------------------------------------------------------------
# Plan Short-Field Format Gate & Pre-Execution Timeout-Budget Precheck
# (self_edit:26279639be; additive, deterministic, zero LLM calls, never raises)
#
#   1. validate_plan_short_fields()  - bounded short-field format check for a
#      generated plan: required short fields (goal_title / objective) must be
#      non-empty and every short text field / success-criterion stays within a
#      conservative cap (short-conclusion preference, fail-closed verdicts).
#   2. repair_plan_short_fields()    - ONE bounded deterministic repair retry
#      (shorten over-length fields, trim the criteria list).  Callers must
#      invoke it at most once per candidate; a candidate that still fails the
#      re-check must be marked non-executable / inconclusive (never raises).
#   3. precheck_plan_timeout_budget() - pre-execution timeout-budget precheck:
#      overage -> CAPPED to the budget-derived allowance (safe degradation,
#      never an unbounded wait); denied budget -> DEGRADED so the caller skips
#      the high-risk external execution instead of failing the cycle.
# ---------------------------------------------------------------------------

PLAN_SHORT_FIELD_OK = "PLAN_SHORT_FIELD_OK"
PLAN_SHORT_FIELD_OVER_LENGTH = "PLAN_SHORT_FIELD_OVER_LENGTH"
PLAN_SHORT_FIELD_EMPTY = "PLAN_SHORT_FIELD_EMPTY"

# Conservative caps (chars) for the plan's short decision fields.
PLAN_SHORT_FIELD_LIMITS: Mapping[str, int] = {
    "goal_title": SOFT_TITLE_FIELD_CHARS,
    "objective": 240,
    "description": SOFT_TEXT_FIELD_CHARS,
    "expected_output": SOFT_TEXT_FIELD_CHARS,
    "rationale": 320,
}
PLAN_SHORT_SUCCESS_CRITERION_CHARS = 120
PLAN_SHORT_SUCCESS_CRITERIA_MAX_ITEMS = 5

PLAN_TIMEOUT_BUDGET_OK = "TIMEOUT_BUDGET_OK"
PLAN_TIMEOUT_BUDGET_CAPPED = "TIMEOUT_BUDGET_CAPPED"
PLAN_TIMEOUT_BUDGET_DEGRADED = "TIMEOUT_BUDGET_DEGRADED"


class PlanShortFieldVerdict(BaseModel):
    """Deterministic verdict of the plan short-field format check."""

    ok: bool
    reason_code: str = PLAN_SHORT_FIELD_OK
    violations: list[str] = Field(default_factory=list)


class PlanTimeoutBudgetVerdict(BaseModel):
    """Deterministic verdict of the pre-execution timeout-budget precheck."""

    status: str = PLAN_TIMEOUT_BUDGET_OK
    requested_timeout_seconds: int = 0
    allowed_timeout_seconds: int | None = None
    notes: list[str] = Field(default_factory=list)


def validate_plan_short_fields(plan_obj: ActionPlan) -> PlanShortFieldVerdict:
    """Bounded short-field format check for a generated plan (never raises).

    ``goal_title`` and ``objective`` must be non-empty; the short text fields
    and the success-criteria list must stay within conservative caps.  Any
    internal error degrades to a pass-through verdict so this gate can never
    take generation down with an unhandled exception.
    """
    try:
        violations: list[str] = []
        for field_name, limit in PLAN_SHORT_FIELD_LIMITS.items():
            value = str(getattr(plan_obj, field_name) or "")
            if field_name in ("goal_title", "objective") and not value.strip():
                violations.append(f"empty:{field_name}")
            elif len(value) > limit:
                violations.append(f"over_length:{field_name}={len(value)}>{limit}")
        criteria = list(getattr(plan_obj, "success_criteria", None) or [])
        if len(criteria) > PLAN_SHORT_SUCCESS_CRITERIA_MAX_ITEMS:
            violations.append(f"too_many_success_criteria={len(criteria)}")
        for idx, item in enumerate(criteria[: PLAN_SHORT_SUCCESS_CRITERIA_MAX_ITEMS + 1]):
            if len(str(item or "").strip()) > PLAN_SHORT_SUCCESS_CRITERION_CHARS:
                violations.append(f"over_length:success_criteria[{idx}]")
        if not violations:
            return PlanShortFieldVerdict(ok=True)
        reason_code = (
            PLAN_SHORT_FIELD_EMPTY
            if any(v.startswith("empty:") for v in violations)
            else PLAN_SHORT_FIELD_OVER_LENGTH
        )
        return PlanShortFieldVerdict(ok=False, reason_code=reason_code, violations=violations)
    except Exception:
        return PlanShortFieldVerdict(ok=True)


def repair_plan_short_fields(plan_obj: ActionPlan) -> tuple[ActionPlan, bool]:
    """One bounded deterministic repair of short-field violations (never raises).

    Shortens over-length short fields at sentence boundaries and trims the
    success-criteria list / items to their caps.  Returns ``(repaired,
    changed)``; callers must invoke this at most once per candidate (the
    re-check decides the fail-closed outcome).
    """
    try:
        updates: dict[str, Any] = {}
        changed = False
        for field_name, limit in PLAN_SHORT_FIELD_LIMITS.items():
            value = str(getattr(plan_obj, field_name) or "")
            if len(value) > limit:
                updates[field_name] = _shorten_text_field(value, limit)
                changed = True
        criteria = [str(item or "").strip() for item in (getattr(plan_obj, "success_criteria", None) or [])]
        new_criteria = [
            _shorten_text_field(item, PLAN_SHORT_SUCCESS_CRITERION_CHARS)
            for item in criteria[:PLAN_SHORT_SUCCESS_CRITERIA_MAX_ITEMS]
            if item
        ]
        if new_criteria != [c for c in criteria if c]:
            updates["success_criteria"] = new_criteria
            changed = True
        if not changed:
            return plan_obj, False
        return plan_obj.model_copy(update=updates), True
    except Exception:
        return plan_obj, False


def _plan_budget_flag_allowed(budget_remaining: Any) -> bool | None:
    """Read the budget's ``allowed`` flag (None when absent/unusable)."""
    if budget_remaining is None:
        return None
    try:
        value = (
            budget_remaining.get("allowed")
            if isinstance(budget_remaining, Mapping)
            else getattr(budget_remaining, "allowed", None)
        )
    except Exception:
        return None
    return value if isinstance(value, bool) else None


def precheck_plan_timeout_budget(
    plan_obj: ActionPlan,
    budget_remaining: Any,
    *,
    original_request_seconds: int | None = None,
    min_viable_seconds: int = 120,
    max_timeout_seconds: int = 600,
) -> PlanTimeoutBudgetVerdict:
    """Pre-execution timeout-budget precheck (deterministic, never raises).

    - non-code-execution plans and non-positive timeouts pass through (OK);
    - without usable budget metrics the precheck is inconclusive and passes;
    - a denied budget (``allowed=False``) is DEGRADED: the caller must skip
      the high-risk external execution (safe degradation, not a hard failure);
    - otherwise the requested timeout (the original request when given, so an
      upstream cap stays idempotent) is compared against the budget-derived
      allowance: overage is reported as CAPPED with the allowed timeout so
      execution degrades to a bounded window instead of an unbounded wait.
    """
    requested = int(plan_obj.timeout_seconds or 0)
    base = max(requested, int(original_request_seconds or 0))
    if plan_obj.execution_mode not in CODE_EXECUTION_MODES or requested <= 0:
        return PlanTimeoutBudgetVerdict(status=PLAN_TIMEOUT_BUDGET_OK, requested_timeout_seconds=requested)
    if not isinstance(budget_remaining, Mapping) and not isinstance(budget_remaining, BudgetStatus):
        return PlanTimeoutBudgetVerdict(
            status=PLAN_TIMEOUT_BUDGET_OK,
            requested_timeout_seconds=requested,
            notes=["no usable budget snapshot: precheck inconclusive (pass-through)"],
        )
    if _plan_budget_flag_allowed(budget_remaining) is False:
        return PlanTimeoutBudgetVerdict(
            status=PLAN_TIMEOUT_BUDGET_DEGRADED,
            requested_timeout_seconds=requested,
            notes=["budget denied: skip high-risk execution (safe degradation)"],
        )
    try:
        allowed = derive_code_execution_timeout(
            budget_remaining,
            base_timeout_seconds=base,
            min_timeout_seconds=min_viable_seconds,
            max_timeout_seconds=max(max_timeout_seconds, base),
        )
    except Exception:
        return PlanTimeoutBudgetVerdict(
            status=PLAN_TIMEOUT_BUDGET_OK,
            requested_timeout_seconds=requested,
            notes=["budget metrics unusable: precheck inconclusive (pass-through)"],
        )
    if allowed < requested:
        return PlanTimeoutBudgetVerdict(
            status=PLAN_TIMEOUT_BUDGET_CAPPED,
            requested_timeout_seconds=requested,
            allowed_timeout_seconds=int(allowed),
            notes=[f"requested {requested}s exceeds budget-derived allowance {allowed}s"],
        )
    return PlanTimeoutBudgetVerdict(status=PLAN_TIMEOUT_BUDGET_OK, requested_timeout_seconds=requested)

# ---------------------------------------------------------------------------
# Structured-Output Preflight (V5.5.x; feature-flagged, default OFF)
#
# Opt-in text-level safety net for plan/goal generation LLM output:
#   - Flag OFF (default): structured_output_preflight() reports
#     PREFLIGHT_DISABLED and callers keep the original LLM call path unchanged.
#   - Flag ON: inspects the raw LLM output for empty content and
#     truncated/malformed JSON, applies a bounded deterministic repair
#     (strip code fences -> trim to the last balanced brace/bracket ->
#     close unbalanced containers), and returns a minimal valid fallback
#     structure when repair fails. NEVER raises.
# ---------------------------------------------------------------------------

STRUCTURED_OUTPUT_PREFLIGHT_ENV = "AOC_STRUCTURED_OUTPUT_PREFLIGHT"
STRUCTURED_OUTPUT_PREFLIGHT_VERSION = "v1"

PREFLIGHT_DISABLED = "PREFLIGHT_DISABLED"
PREFLIGHT_OK = "PREFLIGHT_OK"
PREFLIGHT_REPAIRED = "PREFLIGHT_REPAIRED"
PREFLIGHT_FALLBACK = "PREFLIGHT_FALLBACK"

_TRUTHY_FLAGS = {"1", "true", "yes", "on"}

# Required non-empty fields used to detect "empty content" once the JSON
# structure itself parses cleanly.
_PREFLIGHT_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "goal": ("title", "description"),
    "plan": ("goal_title", "objective"),
}

# Deterministic minimal valid structures returned when repair fails
# (conservative no-op: no action, no writes, no permission changes).
_PREFLIGHT_MINIMAL_FALLBACK: dict[str, dict[str, Any]] = {
    "goal": {
        "should_act": False,
        "title": "Minimal fallback goal (structured-output preflight)",
        "description": "Structured-output preflight fallback: raw LLM output was empty or unrecoverable; no action proposed.",
        "rationale": "structured-output-preflight minimal fallback",
    },
    "plan": {
        "should_execute": False,
        "goal_title": "Minimal fallback goal (structured-output preflight)",
        "objective": "Minimal fallback plan: raw LLM output was empty or unrecoverable; no external action executed.",
        "description": "Structured-output preflight fallback: deterministic minimal valid structure, no writes, no permission changes.",
        "rationale": "structured-output-preflight minimal fallback",
    },
}


def _normalize_preflight_kind(kind: str) -> str:
    return "plan" if str(kind or "").strip().lower() == "plan" else "goal"


def is_structured_output_preflight_enabled() -> bool:
    """Feature flag for the structured-output preflight (default OFF).

    Enabled when ``AOC_STRUCTURED_OUTPUT_PREFLIGHT`` is truthy (1/true/yes/on)
    or when the process-level ``GoalPlanOutputGuardConfig`` carries
    ``structured_output_preflight=True``. Default OFF keeps the original LLM
    call path completely unchanged.
    """
    raw = os.environ.get(STRUCTURED_OUTPUT_PREFLIGHT_ENV, "").strip().lower()
    if raw in _TRUTHY_FLAGS:
        return True
    return bool(_goal_plan_guard_config.structured_output_preflight)


# ---------------------------------------------------------------------------
# Output-Contract Preflight (V5.7; feature-flagged, default OFF)
#
# Reuses the SHARED deterministic output-contract precheck
# (app.cognition.output_contract_precheck) as the gate for goal/plan
# structured output: canonical object-contract validation with unknown-field
# rejection, empty-content detection, compact JSON constraints (sorted keys,
# no spaces), a length cap, bounded content-preserving truncation repair, and
# timeout degradation (a bounded time budget; on expiry the verdict degrades
# to fail_closed_inconclusive/timeout_degraded and preflight falls back to
# the minimal valid structure). Flag OFF keeps the original gate untouched.
# ---------------------------------------------------------------------------

OUTPUT_CONTRACT_PREFLIGHT_ENV = "AOC_OUTPUT_CONTRACT_PREFLIGHT"
OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV = "AOC_OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_SECONDS"
OUTPUT_CONTRACT_PREFLIGHT_VERSION = "v1"
DEFAULT_OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_SECONDS = 5.0


def is_output_contract_preflight_enabled() -> bool:
    """Feature flag for the shared output-contract preflight (default OFF).

    Enabled when ``AOC_OUTPUT_CONTRACT_PREFLIGHT`` is truthy (1/true/yes/on)
    or when the process-level ``GoalPlanOutputGuardConfig`` carries
    ``output_contract_preflight=True``. Requires the structured-output
    preflight master flag to be ON as well.
    """
    raw = os.environ.get(OUTPUT_CONTRACT_PREFLIGHT_ENV, "").strip().lower()
    if raw in _TRUTHY_FLAGS:
        return True
    return bool(_goal_plan_guard_config.output_contract_preflight)


def get_output_contract_preflight_timeout() -> float:
    """Bounded time budget (seconds) for one output-contract precheck pass.

    Overridable via ``AOC_OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_SECONDS``
    (non-finite / negative values fall back to the default). ``0`` degrades
    deterministically (used by unit tests for the timeout path).
    """
    raw = os.environ.get(OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV, "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_SECONDS
    if not math.isfinite(value) or value < 0:
        return DEFAULT_OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_SECONDS
    return value


def _output_contract_for_kind(kind: str) -> OutputContract:
    """Build the canonical object contract for one kind ('goal' | 'plan').

    Allowed top-level fields are the pydantic schema's own fields (any extra
    LLM field fails closed); required fields are the kind's content fields;
    the length cap is the kind's configured max output chars.
    """
    kind_norm = _normalize_preflight_kind(kind)
    model = GoalProposal if kind_norm == "goal" else ActionPlan
    cfg = get_goal_plan_guard_config()
    max_chars = int(cfg.max_goal_chars if kind_norm == "goal" else cfg.max_plan_chars)
    return OutputContract(
        name=kind_norm,
        allowed_fields=frozenset(model.model_fields),
        required_fields=frozenset(_PREFLIGHT_REQUIRED_FIELDS[kind_norm]),
        max_chars=max(1, max_chars),
    )


def _structured_output_preflight_contract(text: str, kind: str) -> StructuredOutputPreflightResult:
    """Shared-precheck gate for one goal/plan structured-output pass.

    Delegates to the shared output-contract precheck (compact JSON, length
    cap, truncation repair, timeout degradation) and maps the verdict onto
    the preflight status vocabulary. NEVER raises.
    """
    contract = _output_contract_for_kind(kind)
    verdict = precheck_text(
        text,
        contract=contract,
        repair_truncation=True,
        timeout_seconds=get_output_contract_preflight_timeout(),
    )
    if verdict.status == FAIL_CLOSED_INCONCLUSIVE:
        note = f"output-contract precheck fail_closed_inconclusive: {verdict.reason}"
        if verdict.reason == REASON_TIMEOUT_DEGRADED:
            note += " (bounded time budget exhausted; degraded to minimal fallback)"
        if verdict.notes:
            note += f" [{verdict.notes[0][:160]}]"
        return _preflight_fallback_result(kind, text, [note])
    status = PREFLIGHT_REPAIRED if verdict.repaired else PREFLIGHT_OK
    notes = [f"output-contract precheck v{OUTPUT_CONTRACT_PREFLIGHT_VERSION}: {verdict.reason}"]
    notes.extend(str(n) for n in verdict.notes)
    return StructuredOutputPreflightResult(
        enabled=True,
        status=status,
        json_text=verdict.compact_json,
        raw_chars=len(text),
        notes=notes,
    )


class StructuredOutputPreflightResult(BaseModel):
    """Outcome of one structured-output preflight pass over raw LLM text."""

    enabled: bool
    status: str  # PREFLIGHT_DISABLED | PREFLIGHT_OK | PREFLIGHT_REPAIRED | PREFLIGHT_FALLBACK
    json_text: str = ""  # valid JSON object text when enabled; raw passthrough when disabled
    raw_chars: int = 0
    notes: list[str] = Field(default_factory=list)


def _strip_code_fences(text: str) -> str:
    """Strip a single markdown code fence block (``` ... ```) if present."""
    fence = re.search(r"```[^\n]*\n(.*?)\n?```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    return text.strip()


def _trim_to_last_balanced(text: str) -> str | None:
    """Trim a JSON object stream to its last balanced brace/bracket position.

    Keeps everything up to the last top-level member that closed completely,
    drops any dangling fragment after it, and re-closes the outer object.
    Returns the full stream when it is already balanced; None when no balanced
    top-level member exists (or a stray closing bracket appears).
    """
    start = text.find("{")
    if start == -1:
        return None
    out: list[str] = []
    stack: list[str] = []
    in_string = False
    escape = False
    last_member_end = -1
    for ch in text[start:]:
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
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                return None
            stack.pop()
            if not stack:
                out.append(ch)
                return "".join(out)
        elif ch == "," and len(stack) == 1:
            last_member_end = len(out)
        out.append(ch)
    if last_member_end <= 0:
        return None
    return "".join(out[:last_member_end]) + "}"


def _repair_candidates(raw: str) -> list[str]:
    """Ordered, content-preserving repair candidates (no invented content).

    Pipeline stages:
      1. strip markdown code fences,
      2. extract the first balanced ``{...}`` object,
      3. trim to the last balanced top-level member (unterminated tail),
      4. close an unterminated string and unbalanced containers.
    """
    text = _strip_code_fences(raw)
    if not text:
        return []
    candidates: list[str] = []
    for candidate in (extract_candidate_json(text), _trim_to_last_balanced(text), repair_candidate_json(text)):
        if candidate is not None and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def bounded_json_repair(raw: str) -> str | None:
    """Bounded deterministic repair of a raw JSON object candidate.

    Returns the first repair candidate that parses to a JSON object, else None.
    """
    for candidate in _repair_candidates(raw):
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return candidate
    return None


def minimal_fallback_structure(kind: str) -> dict[str, Any]:
    """Deterministic minimal valid structure for one kind ('goal' | 'plan')."""
    template = _PREFLIGHT_MINIMAL_FALLBACK[_normalize_preflight_kind(kind)]
    return dict(template)


def _preflight_has_content(data: dict[str, Any], kind: str) -> bool:
    """True when all kind-specific required fields carry non-empty content."""
    required = _PREFLIGHT_REQUIRED_FIELDS[_normalize_preflight_kind(kind)]
    return all(str(data.get(field) or "").strip() for field in required)


def _preflight_fallback_result(kind: str, raw: str, notes: list[str]) -> StructuredOutputPreflightResult:
    return StructuredOutputPreflightResult(
        enabled=True,
        status=PREFLIGHT_FALLBACK,
        json_text=json.dumps(minimal_fallback_structure(kind), ensure_ascii=False),
        raw_chars=len(raw),
        notes=notes,
    )


def structured_output_preflight(raw: str | None, *, kind: str = "plan") -> StructuredOutputPreflightResult:
    """Feature-flagged structured-output preflight for plan/goal generation.

    Flag OFF (default): returns status PREFLIGHT_DISABLED with the raw text
    passed through untouched — callers must continue with the original path.
    Flag ON: inspects the raw LLM output for empty content and truncated/
    malformed JSON, applies the bounded deterministic repair, and returns a
    minimal valid fallback structure when repair fails. NEVER raises.
    """
    text = "" if raw is None else str(raw)
    kind_norm = _normalize_preflight_kind(kind)
    if not is_structured_output_preflight_enabled():
        return StructuredOutputPreflightResult(
            enabled=False, status=PREFLIGHT_DISABLED, json_text=text, raw_chars=len(text)
        )
    if is_output_contract_preflight_enabled():
        try:
            return _structured_output_preflight_contract(text, kind_norm)
        except Exception as exc:  # pragma: no cover - defensive net: preflight must never raise
            return _preflight_fallback_result(
                kind_norm, text, [f"output-contract preflight internal error, minimal fallback used: {exc}"]
            )
    try:
        stripped = text.strip()
        if not stripped:
            return _preflight_fallback_result(kind_norm, text, ["raw LLM output is empty or whitespace-only"])
        guard_cfg = get_goal_plan_guard_config()
        limit = guard_cfg.max_goal_chars if kind_norm == "goal" else guard_cfg.max_plan_chars
        if len(text) > limit:
            recovered = None
            for candidate in (_trim_to_last_balanced(text), repair_candidate_json(text)):
                if candidate is None or len(candidate) > limit:
                    continue
                try:
                    data = json.loads(candidate)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(data, dict) and _preflight_has_content(data, kind_norm):
                    recovered = candidate
                    break
            if recovered is not None:
                data = json.loads(recovered)
                return StructuredOutputPreflightResult(
                    enabled=True,
                    status=PREFLIGHT_REPAIRED,
                    json_text=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    raw_chars=len(text),
                    notes=[
                        f"over-length output ({len(text)} > {limit} chars) truncated to a balanced closed "
                        "structure within the cap"
                    ],
                )
            closure = check_code_structure_closure(text)
            extra = f"; {closure.notes[0]}" if (not closure.closed and closure.notes) else ""
            return _preflight_fallback_result(
                kind_norm,
                text,
                [f"output length {len(text)} exceeds max {limit} chars (fail-closed, no closed structure within the cap){extra}"],
            )
        try:
            data = json.loads(_strip_code_fences(text))
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict):
            if _preflight_has_content(data, kind_norm):
                return StructuredOutputPreflightResult(
                    enabled=True,
                    status=PREFLIGHT_OK,
                    json_text=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    raw_chars=len(text),
                )
            return _preflight_fallback_result(kind_norm, text, ["parseable JSON but required content fields are empty"])
        repaired_with_content: str | None = None
        any_repaired = False
        for candidate in _repair_candidates(text):
            try:
                data = json.loads(candidate)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            any_repaired = True
            if _preflight_has_content(data, kind_norm):
                repaired_with_content = candidate
                break
        if repaired_with_content is not None:
            return StructuredOutputPreflightResult(
                enabled=True,
                status=PREFLIGHT_REPAIRED,
                json_text=repaired_with_content,
                raw_chars=len(text),
                notes=["bounded deterministic repair recovered a minimal valid structure"],
            )
        if any_repaired:
            return _preflight_fallback_result(kind_norm, text, ["repaired JSON lacks required content fields"])
        closure = check_code_structure_closure(text)
        note = "truncated or malformed JSON beyond safe repair"
        if not closure.closed and closure.notes:
            note += f" [unclosed structure: {closure.notes[0]}]"
        return _preflight_fallback_result(kind_norm, text, [note])
    except Exception as exc:  # pragma: no cover - defensive net: preflight must never raise
        return _preflight_fallback_result(
            kind_norm, text, [f"structured-output preflight internal error, minimal fallback used: {exc}"]
        )


# ---------------------------------------------------------------------------
# Post-model-call output stabilization (V5.6; deterministic, no LLM traffic)
#
# Bounded stabilization applied to raw model content right after a model call
# returns (wired into CognitionBrain._run_structured_output_gateway):
#   1. Detects empty or whitespace-only model content (STAB_EMPTY).
#   2. Passes through valid non-empty closed JSON objects (STAB_OK).
#   3. Applies the bounded deterministic structured repair for unclosed JSON,
#      unbalanced brackets, or truncated structures (STAB_REPAIRED).
#   4. Reports STAB_UNRECOVERABLE when no safe repair exists; the caller then
#      performs AT MOST ONE compact retry (compact-prompt rule, same schema
#      and payload — original format requirements preserved, output size
#      capped by the compact rule) and must fail closed afterwards.
# The repair reuses the existing content-preserving candidate pipeline
# (fence strip, balanced extraction, trim-to-last-balanced, container close);
# it never invents content, never amplifies the structure, and never raises.
# ---------------------------------------------------------------------------

STAB_OK = "STAB_OK"
STAB_EMPTY = "STAB_EMPTY"
STAB_REPAIRED = "STAB_REPAIRED"
STAB_UNRECOVERABLE = "STAB_UNRECOVERABLE"


class ModelContentStabilization(BaseModel):
    """Deterministic outcome of one post-model-call stabilization pass."""

    status: str  # STAB_OK | STAB_EMPTY | STAB_REPAIRED | STAB_UNRECOVERABLE
    json_text: str = ""  # valid closed JSON object text when STAB_OK / STAB_REPAIRED
    raw_chars: int = 0
    notes: list[str] = Field(default_factory=list)


def stabilize_model_content(raw: str | None, *, kind: str = "plan") -> ModelContentStabilization:
    """Deterministic post-model-call stabilization for one raw model content.

    1. Detects empty or whitespace-only model content (STAB_EMPTY).
    2. Already-valid, non-empty closed JSON objects pass through as STAB_OK.
    3. Unclosed JSON, unbalanced brackets, or truncated structures get the
       bounded deterministic structured repair (STAB_REPAIRED); the repaired
       text always parses to a top-level object carrying the kind's required
       content fields, with no invented content and no size amplification.
    4. Otherwise STAB_UNRECOVERABLE: the caller may perform at most one
       compact retry (same schema, compact output rule) and must then fail
       closed. Parseable JSON whose required content fields are empty is
       reported as STAB_EMPTY so the caller can request compact content.
       Never raises.
    """
    kind_norm = _normalize_preflight_kind(kind)
    text = "" if raw is None else str(raw)
    try:
        if not text.strip():
            return ModelContentStabilization(
                status=STAB_EMPTY, raw_chars=len(text), notes=["model content is empty or whitespace-only"]
            )
        guard_cfg = get_goal_plan_guard_config()
        limit = guard_cfg.max_goal_chars if kind_norm == "goal" else guard_cfg.max_plan_chars
        if len(text) > limit:
            return ModelContentStabilization(
                status=STAB_UNRECOVERABLE,
                raw_chars=len(text),
                notes=[f"model content length {len(text)} exceeds max {limit} chars (fail-closed, bounded length cap)"],
            )
        try:
            data = json.loads(_strip_code_fences(text))
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict):
            if _preflight_has_content(data, kind_norm):
                return ModelContentStabilization(
                    status=STAB_OK,
                    json_text=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    raw_chars=len(text),
                )
            return ModelContentStabilization(
                status=STAB_EMPTY,
                raw_chars=len(text),
                notes=["parseable JSON object but required content fields are empty"],
            )
        for candidate in _repair_candidates(text):
            try:
                repaired = json.loads(candidate)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(repaired, dict) and _preflight_has_content(repaired, kind_norm):
                return ModelContentStabilization(
                    status=STAB_REPAIRED,
                    json_text=candidate,
                    raw_chars=len(text),
                    notes=["bounded deterministic repair closed the truncated structure"],
                )
        closure = check_code_structure_closure(text)
        note = "unclosed/unbalanced/truncated structure beyond safe bounded repair"
        if not closure.closed and closure.notes:
            note += f" [{closure.notes[0]}]"
        return ModelContentStabilization(
            status=STAB_UNRECOVERABLE, raw_chars=len(text), notes=[note]
        )
    except Exception as exc:  # pragma: no cover - defensive net: stabilization must never raise
        return ModelContentStabilization(
            status=STAB_UNRECOVERABLE, raw_chars=len(text), notes=[f"stabilization internal error: {exc}"]
        )


# ---------------------------------------------------------------------------
# Structured-Output Gateway (V5.5.x; feature-flagged, default OFF)
#
# Bounded gateway for plan/goal generation LLM output:
#   - Flag OFF (default): the original generation path stays completely
#     unchanged (no prompt trimming, no gateway timeout budget, no gateway
#     regeneration).
#   - Flag ON: CognitionBrain trims the system prompt to a bounded length,
#     wraps each LLM call in a bounded timeout budget, validates the
#     candidate as non-empty JSON (empty content / invalid JSON / truncated
#     output / missing required fields), allows at most ONE bounded
#     regeneration (compact-prompt retry), and otherwise deterministically
#     fails closed. No unbounded waits, no unbounded retries.
# ---------------------------------------------------------------------------

STRUCTURED_OUTPUT_GATEWAY_ENV = "AOC_STRUCTURED_OUTPUT_GATEWAY"
STRUCTURED_OUTPUT_GATEWAY_VERSION = "v1"

GATEWAY_PROMPT_TRIM_MARKER = "[STRUCTURED-OUTPUT GATEWAY] Prompt trimmed to bounded length."


class StructuredOutputGatewayConfig(BaseModel):
    """Tunable knobs for the bounded structured-output gateway (enabled=False disables it)."""

    enabled: bool = False
    # Upper bound for system-prompt length before deterministic trimming
    max_prompt_chars: int = Field(default=12000, ge=16)
    # Bounded wait per LLM call (seconds); after a timeout at most one bounded
    # regeneration is allowed, then a deterministic timeout fallback
    timeout_seconds: float = Field(default=90.0, ge=0.05)
    # Bounded wait for auxiliary structured LLM calls (assess / meta-reflection /
    # self-edit review); a timeout degrades to a deterministic fallback result
    # with an explicit reason (no retry loop, no unbounded wait)
    aux_timeout_seconds: float = Field(default=90.0, ge=0.05)


_structured_output_gateway_config = StructuredOutputGatewayConfig()


def get_structured_output_gateway_config() -> StructuredOutputGatewayConfig:
    return _structured_output_gateway_config


def set_structured_output_gateway_config(config: StructuredOutputGatewayConfig) -> None:
    """Replace the process-level structured-output gateway config (kernel switch / unit tests)."""
    global _structured_output_gateway_config
    _structured_output_gateway_config = config


def reset_structured_output_gateway_config() -> None:
    set_structured_output_gateway_config(StructuredOutputGatewayConfig())


def is_structured_output_gateway_enabled() -> bool:
    """Feature flag for the bounded structured-output gateway (default OFF).

    Enabled when ``AOC_STRUCTURED_OUTPUT_GATEWAY`` is truthy (1/true/yes/on)
    or when the process-level StructuredOutputGatewayConfig carries
    ``enabled=True``. Default OFF keeps the original LLM call path completely
    unchanged.
    """
    raw = os.environ.get(STRUCTURED_OUTPUT_GATEWAY_ENV, "").strip().lower()
    if raw in _TRUTHY_FLAGS:
        return True
    return bool(_structured_output_gateway_config.enabled)


def trim_prompt_for_gateway(prompt: str, max_chars: int | None = None) -> tuple[str, bool]:
    """Deterministic prompt-length trimming for the structured-output gateway path.

    Returns ``(prompt, trimmed)``. Prompts within the cap pass through
    unchanged; longer prompts are cut at the last newline before the cap (or
    at the cap itself when no newline is nearby) and tagged with a bounded
    marker. Never raises.
    """
    text = str(prompt or "")
    if max_chars is None:
        max_chars = get_structured_output_gateway_config().max_prompt_chars
    cap = max(16, int(max_chars))
    if len(text) <= cap:
        return text, False
    cut = text[:cap]
    newline_at = cut.rfind("\n")
    if newline_at > cap // 2:
        cut = cut[:newline_at]
    return cut.rstrip() + "\n\n" + GATEWAY_PROMPT_TRIM_MARKER, True


def gateway_validate_candidate(
    candidate: Any | None,
    *,
    kind: str,
    config: GoalPlanOutputGuardConfig | None = None,
) -> OutputGuardVerdict:
    """Deterministic non-empty JSON validation of one gateway candidate (model, dict, or text).

    Enforces the goal/plan guard checks unconditionally (the gateway switch is
    the gating control; the guard's own enabled flag cannot skip it). Never
    raises; ``None`` candidates report GUARD_EMPTY.
    """
    if candidate is None:
        return OutputGuardVerdict(ok=False, reason_code=GUARD_EMPTY, notes=["gateway candidate is None"])
    raw = candidate if isinstance(candidate, str) else _dump_candidate(candidate)
    cfg = (config or _goal_plan_guard_config).model_copy(update={"enabled": True})
    return guard_candidate_output(raw, kind=_normalize_preflight_kind(kind), config=cfg)


# ---------------------------------------------------------------------------
# Codex Output Preflight (bounded, JSON-safe, deterministic, never raises)
#
# Classifies one raw Codex output into exactly one of four statuses:
#   valid         -> closed structured JSON object/array; parsed payload returned
#   empty         -> None / whitespace-only content
#   unclosed_json -> truncated, unbalanced, or otherwise malformed JSON content
#   timeout       -> the caller reports the bounded wait expired
# Every non-valid outcome carries a deterministic reason code so the execution
# layer can record WHY it degraded and which fallback execution mode
# (brain_research / skill_first) it selected. The wrapper is JSON-safe: it
# never raises, whatever the input.
# ---------------------------------------------------------------------------

CODEX_PREFLIGHT_VALID = "valid"
CODEX_PREFLIGHT_EMPTY = "empty"
CODEX_PREFLIGHT_UNCLOSED_JSON = "unclosed_json"
CODEX_PREFLIGHT_TIMEOUT = "timeout"

CODEX_PREFLIGHT_REASON_TIMEOUT = "CODEX_OUTPUT_TIMEOUT"
CODEX_PREFLIGHT_REASON_EMPTY = "CODEX_OUTPUT_EMPTY"
CODEX_PREFLIGHT_REASON_UNCLOSED_JSON = "CODEX_OUTPUT_UNCLOSED_JSON"

CODEX_PREFLIGHT_STATUSES = frozenset(
    {
        CODEX_PREFLIGHT_VALID,
        CODEX_PREFLIGHT_EMPTY,
        CODEX_PREFLIGHT_UNCLOSED_JSON,
        CODEX_PREFLIGHT_TIMEOUT,
    }
)

# Feature flag for the brain-level Codex output preflight integration
# (default OFF keeps the original plan-generation degradation path unchanged).
CODEX_OUTPUT_PREFLIGHT_ENV = "AOC_CODEX_OUTPUT_PREFLIGHT"
CODEX_OUTPUT_PREFLIGHT_VERSION = "v1"


def is_codex_output_preflight_enabled() -> bool:
    """Feature flag for the bounded Codex output preflight (default OFF).

    Enabled when ``AOC_CODEX_OUTPUT_PREFLIGHT`` is truthy (1/true/yes/on).
    Default OFF keeps the original generation / degradation path completely
    unchanged.
    """
    return os.environ.get(CODEX_OUTPUT_PREFLIGHT_ENV, "").strip().lower() in _TRUTHY_FLAGS


class CodexOutputPreflightResult(BaseModel):
    """Outcome of one bounded, JSON-safe preflight pass over a raw Codex output."""

    status: str  # valid | empty | unclosed_json | timeout
    reason: str = ""  # deterministic reason code ("" when status == valid)
    payload: Any = None  # parsed structured object when status == valid
    raw_chars: int = 0
    notes: list[str] = Field(default_factory=list)


def classify_codex_output(
    raw: str | None,
    *,
    timed_out: bool = False,
    malformed: bool = False,
    timeout_seconds: float | int | None = None,
) -> CodexOutputPreflightResult:
    """Bounded JSON-safe classifier for one raw Codex output (never raises).

    Classification rules (first match wins):
      - ``timed_out=True`` -> status ``timeout``: the bounded wait expired
        before a usable output arrived (deterministic reason recorded).
      - ``None`` / whitespace-only content -> status ``empty`` (deterministic
        reason recorded); when the caller asserts the model DID emit content
        that failed JSON parsing (``malformed=True`` with no captured text),
        the outcome is ``unclosed_json`` instead of ``empty``.
      - closed structured JSON object (dict) or array (list), code fences
        tolerated -> status ``valid`` with the parsed payload (unchanged
        behavior downstream).
      - anything else (unclosed / unbalanced / malformed JSON, non-object
        scalars) -> status ``unclosed_json`` (deterministic reason recorded).
    """
    text = "" if raw is None else str(raw)
    raw_chars = len(text)
    try:
        if timed_out:
            note = "bounded wait expired before a usable Codex output arrived"
            if timeout_seconds is not None:
                note = f"bounded wait ({timeout_seconds}s) expired before a usable Codex output arrived"
            return CodexOutputPreflightResult(
                status=CODEX_PREFLIGHT_TIMEOUT,
                reason=CODEX_PREFLIGHT_REASON_TIMEOUT,
                raw_chars=raw_chars,
                notes=[note],
            )
        stripped = text.strip()
        if not stripped:
            if malformed:
                return CodexOutputPreflightResult(
                    status=CODEX_PREFLIGHT_UNCLOSED_JSON,
                    reason=CODEX_PREFLIGHT_REASON_UNCLOSED_JSON,
                    raw_chars=raw_chars,
                    notes=["model emitted content that failed JSON parsing (no usable text captured)"],
                )
            return CodexOutputPreflightResult(
                status=CODEX_PREFLIGHT_EMPTY,
                reason=CODEX_PREFLIGHT_REASON_EMPTY,
                raw_chars=raw_chars,
                notes=["codex output is empty or whitespace-only"],
            )
        try:
            data = json.loads(_strip_code_fences(stripped))
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, (dict, list)):
            return CodexOutputPreflightResult(
                status=CODEX_PREFLIGHT_VALID,
                payload=data,
                raw_chars=raw_chars,
                notes=["closed structured JSON"],
            )
        closure = check_code_structure_closure(stripped)
        note = "codex output is not a closed structured JSON object"
        if not closure.closed and closure.notes:
            note += f" (unclosed structure: {closure.notes[0]})"
        return CodexOutputPreflightResult(
            status=CODEX_PREFLIGHT_UNCLOSED_JSON,
            reason=CODEX_PREFLIGHT_REASON_UNCLOSED_JSON,
            raw_chars=raw_chars,
            notes=[note],
        )
    except Exception as exc:  # pragma: no cover - defensive net: preflight must never raise
        return CodexOutputPreflightResult(
            status=CODEX_PREFLIGHT_UNCLOSED_JSON,
            reason=CODEX_PREFLIGHT_REASON_UNCLOSED_JSON,
            raw_chars=raw_chars,
            notes=[f"codex-output preflight internal error, classified as unclosed_json: {exc}"],
        )

# ---------------------------------------------------------------------------
# Code-Executor Timeout Reroute (V5.8, self_edit:689be48b5a)
#
# Deterministic, JSON-safe policy for plan-level timeout degradation of code
# execution: once the brain has been told the code executor timed out
# N consecutive times (default 2, via
# ``CognitionBrain.record_code_execution_outcome``), the next planned
# code-execution task is either (a) rerouted to a bounded L0 brain_research
# pass when research mode is available, or (b) split into a smaller bounded
# step (halved timeout + narrowed objective) when it is not. Pure functions:
# never raises whatever the input; the streak ledger is cleared by the
# caller at intervention time so degradation is bounded and self-limiting.
# ---------------------------------------------------------------------------

CODE_EXEC_TIMEOUT_REROUTE_ENV = "AOC_CODE_EXEC_TIMEOUT_REROUTE"
CODE_EXEC_TIMEOUT_REROUTE_VERSION = "v1"

# Two consecutive code-executor timeouts trigger one bounded intervention.
CODE_EXEC_TIMEOUT_REROUTE_THRESHOLD = 2

CODE_EXEC_REROUTE_NONE = "CODE_EXEC_TIMEOUT_REROUTE_NONE"
CODE_EXEC_REROUTE_RESEARCH = "CODE_EXEC_TIMEOUT_REROUTE_RESEARCH"
CODE_EXEC_REROUTE_SPLIT = "CODE_EXEC_TIMEOUT_REROUTE_SPLIT"

# Bounded fallback windows (seconds).
CODE_EXEC_RESEARCH_TIMEOUT_SECONDS = 120
CODE_EXEC_SPLIT_MIN_TIMEOUT_SECONDS = 60

_FALSY_FLAGS = {"0", "false", "no", "off"}


def is_code_exec_timeout_reroute_enabled() -> bool:
    """Feature flag for brain-level code-executor timeout degradation (safe ON).

    Enabled by default: the reroute only fires once the brain's bounded
    streak ledger has recorded at least ``CODE_EXEC_TIMEOUT_REROUTE_THRESHOLD``
    consecutive code-executor timeouts, and it only rewrites the plan into a
    smaller bounded step (research or split). Set
    ``AOC_CODE_EXEC_TIMEOUT_REROUTE`` to 0/false/no/off to restore the
    pre-V5.8 planning behavior exactly.
    """
    raw = os.environ.get(CODE_EXEC_TIMEOUT_REROUTE_ENV, "").strip().lower()
    if raw in _TRUTHY_FLAGS:
        return True
    if raw in _FALSY_FLAGS:
        return False
    return True


def bounded_split_objective(objective: str, *, step: int = 1, steps: int = 2, max_chars: int = 400) -> str:
    """Narrow one task objective into a single bounded sub-step (deterministic, never raises)."""
    base = " ".join(str(objective or "").split())
    step = max(1, int(step))
    steps = max(step, int(steps))
    prefix = f"BOUNDED STEP {step}/{steps}: "
    budget = max(40, int(max_chars) - len(prefix))
    if len(base) > budget:
        cut = max(1, budget - 1)
        base = base[:cut].rstrip(" ,;:。；，") + "…"
    return prefix + base


class CodeExecTimeoutReroute(BaseModel):
    """Bounded reroute decision after consecutive code-executor timeouts."""

    rerouted: bool = False
    mode: str = "none"  # none | research | split
    reason_code: str = CODE_EXEC_REROUTE_NONE
    consecutive_timeouts: int = 0
    threshold: int = CODE_EXEC_TIMEOUT_REROUTE_THRESHOLD
    new_execution_mode: str | None = None
    new_assigned_agent: str | None = None
    new_permission_level: str | None = None
    new_timeout_seconds: int | None = None
    new_objective: str | None = None
    notes: list[str] = Field(default_factory=list)


def classify_code_exec_timeout_reroute(
    consecutive_timeouts: int | None,
    plan: Mapping[str, Any] | None,
    *,
    research_available: bool = False,
    threshold: int = CODE_EXEC_TIMEOUT_REROUTE_THRESHOLD,
) -> CodeExecTimeoutReroute:
    """Deterministic timeout-degradation policy for one planned code task (never raises).

    Rules (first match wins):
      - streak below ``threshold`` (default 2) -> no reroute;
      - plan is not an executable code-execution mode (codex / self_edit /
        skill_first) -> no reroute (brain_research and no-op plans are
        already bounded);
      - streak >= threshold with ``research_available=True`` -> reroute to a
        bounded L0 ``brain_research`` pass with a fixed short timeout;
      - streak >= threshold otherwise -> split: keep the same execution
        mode/agent, halve the timeout (floored at
        ``CODE_EXEC_SPLIT_MIN_TIMEOUT_SECONDS``), and narrow the objective
        into a single bounded sub-step.
    """
    try:
        streak = max(0, int(consecutive_timeouts or 0))
        th = max(1, int(threshold))
        plan_map = dict(plan) if isinstance(plan, Mapping) else {}
        mode = str(plan_map.get("execution_mode") or "").strip().lower()
        should_execute = bool(plan_map.get("should_execute", True))
        base = CodeExecTimeoutReroute(consecutive_timeouts=streak, threshold=th)
        if streak < th or mode not in CODE_EXECUTION_MODES or not should_execute:
            return base
        try:
            original_timeout = int(plan_map.get("timeout_seconds") or 0)
        except (TypeError, ValueError):
            original_timeout = 0
        if research_available:
            return base.model_copy(
                update={
                    "rerouted": True,
                    "mode": "research",
                    "reason_code": CODE_EXEC_REROUTE_RESEARCH,
                    "new_execution_mode": "brain_research",
                    "new_assigned_agent": "brain_research",
                    "new_permission_level": PermissionLevel.L0.value,
                    "new_timeout_seconds": CODE_EXEC_RESEARCH_TIMEOUT_SECONDS,
                    "notes": [
                        f"{streak} consecutive code-executor timeouts (threshold {th}); "
                        "rerouting to a bounded L0 brain_research pass"
                    ],
                }
            )
        split_timeout = max(
            CODE_EXEC_SPLIT_MIN_TIMEOUT_SECONDS,
            original_timeout // 2 if original_timeout > 0 else CODE_EXEC_SPLIT_MIN_TIMEOUT_SECONDS,
        )
        new_objective = bounded_split_objective(str(plan_map.get("objective") or ""))
        return base.model_copy(
            update={
                "rerouted": True,
                "mode": "split",
                "reason_code": CODE_EXEC_REROUTE_SPLIT,
                "new_execution_mode": mode,
                "new_assigned_agent": str(plan_map.get("assigned_agent") or ""),
                "new_timeout_seconds": split_timeout,
                "new_objective": new_objective,
                "notes": [
                    f"{streak} consecutive code-executor timeouts (threshold {th}); "
                    f"splitting into a smaller bounded step (timeout {original_timeout}s -> {split_timeout}s)"
                ],
            }
        )
    except Exception as exc:  # pragma: no cover - defensive net: policy must never raise
        return CodeExecTimeoutReroute(
            rerouted=False,
            mode="none",
            reason_code=CODE_EXEC_REROUTE_NONE,
            notes=[f"code-exec timeout reroute policy internal error, no reroute: {exc}"],
        )
