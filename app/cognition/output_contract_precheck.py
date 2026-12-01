"""Shared fail-closed output-contract precheck & normalization layer (V5.7).

Bounded, deterministic, stdlib-only (json/time/dataclasses only) so the SAME
module can be reused by:

  - ``app/cognition/preflight.py`` — feature-flagged structured-output guard
    for goal-generation / planning LLM output (compact JSON constraints,
    length cap, bounded truncation repair, timeout degradation);
  - skill artifacts (e.g. ``skills/repository/research/standard_mapping_report``)
    that must accept canonical object-shaped AND list-shaped evidence/report
    payloads and normalize them to the canonical object contract.

Behavior (fail-closed, never raises):
  - Object-shaped payload (canonical form) is validated against the contract:
    unknown top-level fields are rejected, required fields must carry
    non-empty content, list fields are bounded by ``max_list_items``.
  - List-shaped payload is accepted only when the contract declares a
    ``list_wrap_field``; it is normalized into the canonical object contract
    (defaults filled from ``field_defaults``) and reported as ``normalized``.
  - Raw text payloads are length-capped, code-fence stripped, parsed, and on
    parse failure classified deterministically:
      open container / unterminated string at EOF -> truncated_payload
      stray closing bracket                        -> unclosed_json
      otherwise                                    -> malformed_structure
    When ``repair_truncation=True`` a bounded, content-preserving repair
    (trim to last balanced top-level member / close open containers) is
    attempted before failing closed.
  - A ``timeout_seconds`` budget (checked at phase boundaries) degrades the
    verdict to ``fail_closed_inconclusive`` with reason ``timeout_degraded``
    instead of running unbounded.

Every failure maps to status ``fail_closed_inconclusive`` with one of the
deterministic reason codes below; a pass never invents or mutates content.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

__all__ = [
    "FAIL_CLOSED_INCONCLUSIVE",
    "PRECHECK_OK",
    "PRECHECK_NORMALIZED",
    "REASON_OK",
    "REASON_NORMALIZED_FROM_LIST",
    "REASON_TRUNCATION_REPAIRED",
    "REASON_UNKNOWN_FIELD",
    "REASON_TRUNCATED_PAYLOAD",
    "REASON_EMPTY_CONTENT",
    "REASON_UNCLOSED_JSON",
    "REASON_MALFORMED_STRUCTURE",
    "REASON_OVER_LENGTH",
    "REASON_TIMEOUT_DEGRADED",
    "FAILURE_REASONS",
    "OutputContract",
    "OutputContractPrecheck",
    "compact_json_dumps",
    "precheck_payload",
    "precheck_text",
    "scan_json_state",
]

# ---------------------------------------------------------------------------
# Statuses & deterministic reason codes
# ---------------------------------------------------------------------------

PRECHECK_OK = "ok"
PRECHECK_NORMALIZED = "normalized"
FAIL_CLOSED_INCONCLUSIVE = "fail_closed_inconclusive"

REASON_OK = "ok"
REASON_NORMALIZED_FROM_LIST = "normalized_from_list"
REASON_TRUNCATION_REPAIRED = "truncation_repaired"
REASON_UNKNOWN_FIELD = "unknown_field"
REASON_TRUNCATED_PAYLOAD = "truncated_payload"
REASON_EMPTY_CONTENT = "empty_content"
REASON_UNCLOSED_JSON = "unclosed_json"
REASON_MALFORMED_STRUCTURE = "malformed_structure"
REASON_OVER_LENGTH = "over_length"
REASON_TIMEOUT_DEGRADED = "timeout_degraded"

FAILURE_REASONS = frozenset(
    {
        REASON_UNKNOWN_FIELD,
        REASON_TRUNCATED_PAYLOAD,
        REASON_EMPTY_CONTENT,
        REASON_UNCLOSED_JSON,
        REASON_MALFORMED_STRUCTURE,
        REASON_OVER_LENGTH,
        REASON_TIMEOUT_DEGRADED,
    }
)


# ---------------------------------------------------------------------------
# Contract & verdict dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutputContract:
    """Canonical object contract one precheck enforces.

    - ``allowed_fields``: top-level fields of the canonical object (anything
      else is rejected as ``unknown_field``).
    - ``required_fields``: subset that must be present AND non-empty.
    - ``list_wrap_field``: when set, a top-level JSON array is accepted and
      normalized into ``{list_wrap_field: [...], **field_defaults}``; when
      None a top-level array is ``malformed_structure`` for this contract.
    - ``list_item_fields``: optional allow-list for the fields of each object
      item inside the wrapped list (None = any item fields allowed).
    - ``field_defaults``: canonical values filled into the normalized object
      (e.g. ``{"status": "mapped"}``).
    - ``max_chars`` / ``max_list_items``: bounded size caps.
    """

    name: str
    allowed_fields: frozenset[str]
    required_fields: frozenset[str] = frozenset()
    list_wrap_field: str | None = None
    list_item_fields: frozenset[str] | None = None
    field_defaults: dict[str, Any] = field(default_factory=dict)
    max_chars: int = 65536
    max_list_items: int = 512


@dataclass(frozen=True)
class OutputContractPrecheck:
    """Deterministic verdict of one precheck pass.

    ``status`` is ``ok`` / ``normalized`` on success, else
    ``fail_closed_inconclusive`` with a deterministic ``reason``.
    ``payload`` / ``compact_json`` carry the normalized canonical object only
    on success (compact, key-sorted, deterministic serialization).
    """

    status: str
    reason: str
    payload: dict[str, Any] | None = None
    compact_json: str = ""
    notes: tuple[str, ...] = ()
    repaired: bool = False

    @property
    def ok(self) -> bool:
        return self.status in (PRECHECK_OK, PRECHECK_NORMALIZED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "payload": self.payload,
            "compact_json": self.compact_json,
            "notes": list(self.notes),
            "repaired": self.repaired,
        }


def _failure(reason: str, note: str) -> OutputContractPrecheck:
    return OutputContractPrecheck(status=FAIL_CLOSED_INCONCLUSIVE, reason=reason, notes=(note,))


def compact_json_dumps(payload: Any) -> str:
    """Deterministic compact JSON serialization (sorted keys, no spaces)."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


# ---------------------------------------------------------------------------
# Bounded structural scanning / repair helpers (string-literal aware)
# ---------------------------------------------------------------------------


def scan_json_state(text: str) -> tuple[str, list[str]]:
    """Classify bracket/structure state of a JSON-ish text.

    Returns one of:
      ``("balanced", [])``             - every opened container is closed
      ``("open", [note])``             - EOF inside an unterminated string or
                                         with containers still open (truncated)
      ``("stray_close", [note])``      - a closer appeared outside any open
                                         container (unclosed/mismatched JSON)
    Never raises.
    """
    stack: list[str] = []
    in_string = False
    escape = False
    stray_close = False
    for ch in str(text or ""):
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
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                stray_close = True
            elif (ch == "]" and stack[-1] == "{") or (ch == "}" and stack[-1] == "["):
                stray_close = True
                stack.pop()
            else:
                stack.pop()
    if stray_close:
        return "stray_close", ["stray closing bracket outside any opened container"]
    if in_string:
        return "open", ["unterminated string literal at end of input"]
    if stack:
        return "open", [f"{len(stack)} container(s) opened but never closed"]
    return "balanced", []


def _strip_code_fences(text: str) -> str:
    """Strip a single markdown code fence block (``` ... ```) if present."""
    fence = re.search(r"```[^\n]*\n(.*?)\n?```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    return text.strip()


def _root_allowed(data: Any, contract: OutputContract) -> bool:
    if isinstance(data, dict):
        return True
    return contract.list_wrap_field is not None and isinstance(data, list)


def _extract_balanced_root(text: str) -> str | None:
    """First complete top-level ``{...}``/``[...]`` segment, else None."""
    start = -1
    for idx, ch in enumerate(text):
        if ch in "{[":
            start = idx
            break
    if start == -1:
        return None
    stack: list[str] = []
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
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                return None
            stack.pop()
            if not stack:
                return text[start : idx + 1]
    return None


def _trim_to_last_balanced(text: str) -> str | None:
    """Trim a JSON object/array stream to its last balanced top-level member.

    Keeps everything up to the last complete top-level member, drops the
    dangling fragment, and re-closes the root container. Returns the full
    stream when the root is already balanced; None when no balanced top-level
    member exists or a stray closing bracket appears.
    """
    start = -1
    for idx, ch in enumerate(text):
        if ch in "{[":
            start = idx
            break
    if start == -1:
        return None
    closer = "}" if text[start] == "{" else "]"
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
    return "".join(out[:last_member_end]) + closer


def _close_containers(text: str) -> str | None:
    """Close an unterminated string and all open containers (bounded repair).

    Never invents content: only closes what the input already opened and, as
    a second candidate, trims back to the last complete top-level member.
    Returns None when no safe repair exists (no root anchor, stray closer).
    """
    start = -1
    for idx, ch in enumerate(text):
        if ch in "{[":
            start = idx
            break
    if start == -1:
        return None
    closer = "}" if text[start] == "{" else "]"
    out: list[str] = []
    stack: list[str] = []
    in_string = False
    escape = False
    last_complete = -1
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
            out.append(ch)
            continue
        if ch in "{[":
            stack.append(ch)
            out.append(ch)
            continue
        if ch in "}]":
            if not stack:
                return None
            stack.pop()
            out.append(ch)
            if len(stack) == 1:
                last_complete = len(out)
            continue
        if ch == "," and len(stack) == 1:
            last_complete = len(out)
        out.append(ch)
    if in_string:
        out.append('"')
    out.extend("}" if ch == "{" else "]" for ch in reversed(stack))
    if not out:
        return None
    candidates = ["".join(out)]
    if last_complete > 0:
        candidates.append("".join(out[:last_complete]) + closer)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if _root_allowed(data, _LAST_CONTRACT):
            return candidate
    return None


# Mutable per-call context for the repair helpers (keeps signatures stable).
_LAST_CONTRACT: OutputContract | None = None


def _repair_candidates(text: str, contract: OutputContract) -> list[str]:
    """Ordered, content-preserving repair candidates (no invented content)."""
    global _LAST_CONTRACT
    _LAST_CONTRACT = contract
    candidates: list[str] = []
    for candidate in (_extract_balanced_root(text), _trim_to_last_balanced(text), _close_containers(text)):
        if candidate is not None and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _parse_candidate(candidate: str, contract: OutputContract) -> Any | None:
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if _root_allowed(data, contract) else None


# ---------------------------------------------------------------------------
# Data-level precheck (already-parsed JSON / Python structure)
# ---------------------------------------------------------------------------


def _validate_object(obj: dict[str, Any], contract: OutputContract, base_notes: list[str]) -> OutputContractPrecheck:
    unknown = sorted(set(obj) - set(contract.allowed_fields))
    if unknown:
        return _failure(REASON_UNKNOWN_FIELD, "unknown top-level fields: " + ", ".join(unknown[:5]))
    for name, value in obj.items():
        if isinstance(value, list) and len(value) > contract.max_list_items:
            return _failure(
                REASON_MALFORMED_STRUCTURE,
                f"field '{name}' exceeds bounded list cap ({len(value)} > {contract.max_list_items})",
            )
    missing = [f for f in sorted(contract.required_fields) if f not in obj or _is_empty_value(obj.get(f))]
    if missing:
        return _failure(REASON_EMPTY_CONTENT, "required fields missing or empty: " + ", ".join(missing))
    return OutputContractPrecheck(
        status=PRECHECK_OK,
        reason=REASON_OK,
        payload=obj,
        compact_json=compact_json_dumps(obj),
        notes=tuple(base_notes),
    )


def precheck_payload(payload: Any, *, contract: OutputContract) -> OutputContractPrecheck:
    """Validate/normalize one parsed (object- or list-shaped) payload.

    Object-shaped: validated in place (canonical form). List-shaped: wrapped
    into the canonical object contract when ``contract.list_wrap_field`` is
    declared. Any unknown field, unbounded list, missing/empty required
    field, or non-object structure fails closed. Never raises.
    """
    try:
        if payload is None or (isinstance(payload, str) and not payload.strip()):
            return _failure(REASON_EMPTY_CONTENT, "payload is empty")
        if not isinstance(payload, (dict, list)):
            return _failure(
                REASON_MALFORMED_STRUCTURE,
                f"top-level root must be an object (or a list when the contract wraps lists), got {type(payload).__name__}",
            )
        if isinstance(payload, list):
            if contract.list_wrap_field is None:
                return _failure(REASON_MALFORMED_STRUCTURE, "top-level list is not canonical for this contract")
            if not payload:
                return _failure(REASON_EMPTY_CONTENT, "list payload carries no items")
            if len(payload) > contract.max_list_items:
                return _failure(
                    REASON_MALFORMED_STRUCTURE,
                    f"list payload exceeds bounded item cap ({len(payload)} > {contract.max_list_items})",
                )
            for idx, item in enumerate(payload):
                if not isinstance(item, dict):
                    return _failure(REASON_MALFORMED_STRUCTURE, f"list item [{idx}] must be an object, got {type(item).__name__}")
                if contract.list_item_fields is not None:
                    unknown = sorted(set(item) - set(contract.list_item_fields))
                    if unknown:
                        return _failure(REASON_UNKNOWN_FIELD, f"list item [{idx}] has unknown fields: " + ", ".join(unknown[:5]))
            normalized: dict[str, Any] = dict(contract.field_defaults)
            normalized[contract.list_wrap_field] = payload
            verdict = _validate_object(normalized, contract, [REASON_NORMALIZED_FROM_LIST])
            if verdict.status == PRECHECK_OK:
                return OutputContractPrecheck(
                    status=PRECHECK_NORMALIZED,
                    reason=REASON_NORMALIZED_FROM_LIST,
                    payload=verdict.payload,
                    compact_json=verdict.compact_json,
                    notes=verdict.notes,
                    repaired=verdict.repaired,
                )
            return verdict
        return _validate_object(payload, contract, [])
    except Exception as exc:  # pragma: no cover - defensive net: precheck must never raise
        return _failure(REASON_MALFORMED_STRUCTURE, f"precheck internal error: {exc}")


# ---------------------------------------------------------------------------
# Text-level precheck (raw JSON text with length cap / repair / timeout)
# ---------------------------------------------------------------------------


def precheck_text(
    raw: str | None,
    *,
    contract: OutputContract,
    repair_truncation: bool = False,
    timeout_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> OutputContractPrecheck:
    """Bounded deterministic precheck over raw JSON text.

    Pipeline (first failure wins, all fail closed):
      1. timeout budget check (``timeout_seconds``; deadline checked at phase
         boundaries; ``timeout_seconds=0`` degrades deterministically);
      2. empty / whitespace-only content;
      3. length cap ``contract.max_chars`` — with ``repair_truncation`` the
         input is trimmed to the last balanced closed structure within the
         cap before failing;
      4. code-fence strip + JSON parse;
      5. parse failure classification (truncated_payload / unclosed_json /
         malformed_structure) with optional bounded truncation repair;
      6. data-level contract validation (unknown fields / empty content).

    Returns ``ok`` / ``normalized`` with the normalized canonical object, or
    ``fail_closed_inconclusive`` with a deterministic reason. Never raises.
    """
    try:
        start = clock()
        deadline = (start + float(timeout_seconds)) if timeout_seconds is not None else None

        def expired() -> bool:
            return deadline is not None and clock() >= deadline

        if expired():
            return _failure(REASON_TIMEOUT_DEGRADED, "precheck time budget already exhausted before scanning")
        if raw is None:
            return _failure(REASON_EMPTY_CONTENT, "payload is empty")
        text = str(raw)
        stripped = text.strip()
        if not stripped:
            return _failure(REASON_EMPTY_CONTENT, "payload is empty or whitespace-only")
        if expired():
            return _failure(REASON_TIMEOUT_DEGRADED, "precheck time budget exhausted before length-cap check")
        if len(stripped) > contract.max_chars:
            if not repair_truncation:
                return _failure(
                    REASON_OVER_LENGTH,
                    f"payload length {len(stripped)} exceeds bounded cap {contract.max_chars}",
                )
            window = stripped[: contract.max_chars]
            for candidate in _repair_candidates(window, contract):
                if len(candidate) > contract.max_chars:
                    continue
                data = _parse_candidate(candidate, contract)
                if data is None:
                    continue
                verdict = precheck_payload(data, contract=contract)
                if verdict.ok:
                    return OutputContractPrecheck(
                        status=verdict.status,
                        reason=REASON_TRUNCATION_REPAIRED,
                        payload=verdict.payload,
                        compact_json=verdict.compact_json,
                        notes=(
                            f"over-length payload ({len(stripped)} > {contract.max_chars} chars) truncated to a "
                            "balanced closed structure within the cap; " + verdict.reason,
                        ),
                        repaired=True,
                    )
            return _failure(
                REASON_OVER_LENGTH,
                f"no closed structure with valid content recoverable within cap {contract.max_chars}",
            )
        if expired():
            return _failure(REASON_TIMEOUT_DEGRADED, "precheck time budget exhausted before JSON parse")
        stripped = _strip_code_fences(stripped)
        try:
            data = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            if expired():
                return _failure(REASON_TIMEOUT_DEGRADED, "precheck time budget exhausted during repair")
            state, state_notes = scan_json_state(stripped)
            base_reason = {"open": REASON_TRUNCATED_PAYLOAD, "stray_close": REASON_UNCLOSED_JSON}.get(
                state, REASON_MALFORMED_STRUCTURE
            )
            if repair_truncation and state in ("open", "stray_close"):
                first_invalid: OutputContractPrecheck | None = None
                for candidate in _repair_candidates(stripped, contract):
                    data = _parse_candidate(candidate, contract)
                    if data is None:
                        continue
                    verdict = precheck_payload(data, contract=contract)
                    if verdict.ok:
                        return OutputContractPrecheck(
                            status=verdict.status,
                            reason=REASON_TRUNCATION_REPAIRED,
                            payload=verdict.payload,
                            compact_json=verdict.compact_json,
                            notes=(f"bounded truncation repair recovered a closed structure; {verdict.reason}",),
                            repaired=True,
                        )
                    if first_invalid is None:
                        first_invalid = verdict
                if first_invalid is not None:
                    return first_invalid
            return _failure(base_reason, f"JSON parse failed ({state}: {state_notes[0] if state_notes else 'invalid'})")
        if expired():
            return _failure(REASON_TIMEOUT_DEGRADED, "precheck time budget exhausted after JSON parse")
        return precheck_payload(data, contract=contract)
    except Exception as exc:  # pragma: no cover - defensive net: precheck must never raise
        return _failure(REASON_MALFORMED_STRUCTURE, f"precheck internal error: {exc}")
