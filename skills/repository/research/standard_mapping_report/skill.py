"""repository.research.standard_mapping_report — deterministic mapping report skill.

Bounded L1 skill artifact (stdlib only, no network, no L2/L3 actions).

Contract (upgraded to the shared fail-closed output-contract precheck):
  - Accepts BOTH canonical object-shaped and list-shaped evidence/report
    payloads (dict, list, or raw JSON text).
  - Object-shaped payloads are validated in canonical form; list-shaped
    payloads (a bare list of evidence items) are normalized into the
    canonical object contract (status/mappings defaults filled in).
  - Rejects unknown fields, truncated payloads, empty content, unclosed
    JSON, over-length payloads, and malformed structures as
    ``fail_closed_inconclusive`` (deterministic reason codes, report=None).

The skill reuses the shared module ``app/cognition/output_contract_precheck``
(resolved via the importable ``app`` package, a repo-relative path next to
this artifact, or an explicit ``AOC_OUTPUT_CONTRACT_PRECHECK_MODULE`` path).
When the shared precheck is unavailable the skill FAILS CLOSED instead of
fabricating a report.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

SKILL_KEY = "repository_research_standard_mapping_report"
CANONICAL_NAME = "repository.research.standard_mapping_report"
VERSION = "2.0.0"

FAIL_CLOSED_STATUS = "fail_closed_inconclusive"

# Canonical object contract for the standard mapping report.
REPORT_FIELDS = frozenset({"report_id", "status", "source", "evidence", "mappings", "notes"})
REQUIRED_FIELDS = frozenset({"status", "evidence"})
EVIDENCE_ITEM_FIELDS = frozenset({"id", "source", "quote", "topic", "weight"})
FIELD_DEFAULTS = {"status": "mapped", "mappings": []}
MAX_REPORT_CHARS = 256 * 1024
MAX_EVIDENCE_ITEMS = 256


def _load_shared_precheck():
    """Resolve the shared output-contract precheck module (tiered, stdlib only).

    Tiers:
      1. ``AOC_OUTPUT_CONTRACT_PRECHECK_MODULE`` env path (explicit override);
      2. ``app.cognition.output_contract_precheck`` when the repo root is
         importable;
      3. the repo-relative path three levels above this artifact.
    Returns the module, or None when unresolvable (caller fails closed).
    """
    env_path = os.environ.get("AOC_OUTPUT_CONTRACT_PRECHECK_MODULE", "").strip()
    if env_path:
        path = Path(env_path)
        if path.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_aoc_output_contract_precheck", str(path))
                if spec is not None and spec.loader is not None:
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[spec.name] = module  # required for dataclass annotation resolution
                    spec.loader.exec_module(module)
                    return module
            except Exception:
                pass
    try:
        from app.cognition import output_contract_precheck as shared  # type: ignore

        return shared
    except Exception:
        pass
    try:
        repo_relative = Path(__file__).resolve().parents[4] / "app" / "cognition" / "output_contract_precheck.py"
        if repo_relative.is_file():
            spec = importlib.util.spec_from_file_location("_aoc_output_contract_precheck", str(repo_relative))
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = module  # required for dataclass annotation resolution
                spec.loader.exec_module(module)
                return module
    except Exception:
        pass
    return None


_SHARED = _load_shared_precheck()


def _fail(reason, notes=()):
    return {
        "status": FAIL_CLOSED_STATUS,
        "reason": reason,
        "reasons": [str(n) for n in notes],
        "report": None,
    }


def _contract(shared):
    return shared.OutputContract(
        name=CANONICAL_NAME,
        allowed_fields=REPORT_FIELDS,
        required_fields=REQUIRED_FIELDS,
        list_wrap_field="evidence",
        list_item_fields=EVIDENCE_ITEM_FIELDS,
        field_defaults=dict(FIELD_DEFAULTS),
        max_chars=MAX_REPORT_CHARS,
        max_list_items=MAX_EVIDENCE_ITEMS,
    )


def _build_report(shared, payload, verdict):
    """Deterministically derive the mapping report from a normalized payload."""
    evidence = list(payload.get("evidence") or [])
    mappings = []
    for idx, item in enumerate(evidence):
        if not isinstance(item, dict):
            item = {"id": str(item)}
        mappings.append(
            {
                "evidence_index": idx,
                "source": str(item.get("source") or item.get("id") or f"evidence[{idx}]"),
                "topic": str(item.get("topic") or "unspecified"),
                "mapped_to": CANONICAL_NAME,
                "weight": item.get("weight", 1.0),
            }
        )
    digest = hashlib.sha256(shared.compact_json_dumps(evidence).encode("utf-8")).hexdigest()[:12]
    report_id = str(payload.get("report_id") or f"map-{digest}")
    return {
        "report_id": report_id,
        "status": "mapped",
        "source": CANONICAL_NAME,
        "evidence": evidence,
        "mappings": list(payload.get("mappings") or mappings),
        "notes": str(payload.get("notes") or ("normalized_from_list" if verdict.status == shared.PRECHECK_NORMALIZED else "")),
    }


def execute(data):
    """Run the standard mapping report over one evidence/report payload.

    ``data`` may be an object-shaped dict, a list-shaped list of evidence
    items, or raw JSON text of either. Returns the mapping report on success,
    or a ``fail_closed_inconclusive`` envelope with a deterministic reason.
    Never raises.
    """
    shared = _SHARED
    if shared is None:
        return _fail(
            "precheck_module_unavailable",
            ("shared output-contract precheck module not resolvable; failing closed",),
        )
    try:
        contract = _contract(shared)
        if isinstance(data, str):
            # Raw text: reject truncated/unclosed/malformed payloads (no repair —
            # the skill must not guess at lost content).
            verdict = shared.precheck_text(data, contract=contract, repair_truncation=False)
        elif isinstance(data, (dict, list)):
            verdict = shared.precheck_payload(data, contract=contract)
        elif data is None:
            return _fail("empty_content", ("payload is empty",))
        else:
            return _fail("malformed_structure", (f"unsupported payload type {type(data).__name__}",))
        if verdict.ok:
            return _build_report(shared, verdict.payload, verdict)
        return _fail(verdict.reason, verdict.notes)
    except Exception as exc:  # pragma: no cover - defensive net: skill must never raise
        return _fail("malformed_structure", (f"internal skill error: {exc}",))


run = execute
main = execute


if __name__ == "__main__":  # manual smoke: python skill.py '<json payload>'
    raw = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        payload = raw
    print(json.dumps(execute(payload), ensure_ascii=False, sort_keys=True))
