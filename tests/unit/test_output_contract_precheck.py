"""Targeted deterministic unit tests for the shared fail-closed output-contract precheck.

Covers (per objective):
  - object-vs-list normalization (shared module AND the upgraded
    ``repository.research.standard_mapping_report`` skill contract)
  - unknown-field rejection (top-level object fields and list item fields)
  - truncated payload rejection (and bounded truncation repair)
  - empty content rejection
  - unclosed JSON rejection
  - timeout degradation (module level and preflight level)
  - preflight feature-flag wiring: default OFF keeps the original gate
    untouched; flag ON routes goal/plan structured output through the shared
    precheck (compact JSON, length cap, truncation repair, timeout degradation)
"""

from __future__ import annotations

import importlib.util
import json
from dataclasses import replace
from pathlib import Path

import pytest

import app.cognition.output_contract_precheck as ocp
from app.cognition.interfaces import GoalPlanOutputGuardConfig
from app.cognition.preflight import (
    OUTPUT_CONTRACT_PREFLIGHT_ENV,
    OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV,
    PREFLIGHT_DISABLED,
    PREFLIGHT_FALLBACK,
    PREFLIGHT_OK,
    PREFLIGHT_REPAIRED,
    STRUCTURED_OUTPUT_PREFLIGHT_ENV,
    get_output_contract_preflight_timeout,
    is_output_contract_preflight_enabled,
    minimal_fallback_structure,
    reset_goal_plan_guard_config,
    set_goal_plan_guard_config,
    structured_output_preflight,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_PATH = REPO_ROOT / "skills" / "repository" / "research" / "standard_mapping_report" / "skill.py"
SHARED_MODULE_PATH = REPO_ROOT / "app" / "cognition" / "output_contract_precheck.py"

# ---------------------------------------------------------------------------
# Shared test contract (mirrors the standard mapping report canonical object)
# ---------------------------------------------------------------------------

TEST_CONTRACT = ocp.OutputContract(
    name="test_contract",
    allowed_fields=frozenset({"report_id", "status", "source", "evidence", "mappings", "notes"}),
    required_fields=frozenset({"status", "evidence"}),
    list_wrap_field="evidence",
    list_item_fields=frozenset({"id", "source", "quote", "topic", "weight"}),
    field_defaults={"status": "mapped", "mappings": []},
    max_chars=2048,
    max_list_items=16,
)

OBJECT_PAYLOAD = {
    "status": "mapped",
    "evidence": [{"id": "e1", "source": "s1", "topic": "t1"}],
    "mappings": [],
    "notes": "n",
}

LIST_PAYLOAD = [
    {"id": "e1", "source": "s1", "topic": "t1"},
    {"id": "e2", "topic": "t2"},
]

FAIL_CLOSED = ocp.FAIL_CLOSED_INCONCLUSIVE


def _is_fail(verdict) -> bool:
    return verdict.status == FAIL_CLOSED


# ---------------------------------------------------------------------------
# Shared module: object-vs-list normalization
# ---------------------------------------------------------------------------


def test_object_shaped_payload_passes_and_stays_canonical():
    verdict = ocp.precheck_payload(OBJECT_PAYLOAD, contract=TEST_CONTRACT)
    assert verdict.status == ocp.PRECHECK_OK
    assert verdict.reason == ocp.REASON_OK
    assert verdict.payload == OBJECT_PAYLOAD
    assert verdict.repaired is False
    assert verdict.compact_json == ocp.compact_json_dumps(OBJECT_PAYLOAD)


def test_list_shaped_payload_normalizes_to_object_contract():
    verdict = ocp.precheck_payload(LIST_PAYLOAD, contract=TEST_CONTRACT)
    assert verdict.status == ocp.PRECHECK_NORMALIZED
    assert verdict.reason == ocp.REASON_NORMALIZED_FROM_LIST
    payload = verdict.payload
    assert isinstance(payload, dict)
    assert payload["evidence"] == LIST_PAYLOAD
    assert payload["status"] == "mapped"  # filled from field_defaults
    assert payload["mappings"] == []  # filled from field_defaults
    assert set(payload) <= set(TEST_CONTRACT.allowed_fields)


def test_list_shape_rejected_when_contract_declares_no_wrap():
    no_wrap = replace(TEST_CONTRACT, list_wrap_field=None)
    verdict = ocp.precheck_payload(LIST_PAYLOAD, contract=no_wrap)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_MALFORMED_STRUCTURE


def test_compact_json_is_deterministic_and_space_free():
    assert ocp.compact_json_dumps({"b": 1, "a": [2, 3]}) == '{"a":[2,3],"b":1}'
    assert ocp.compact_json_dumps(OBJECT_PAYLOAD) == ocp.compact_json_dumps(OBJECT_PAYLOAD)


# ---------------------------------------------------------------------------
# Shared module: unknown-field rejection
# ---------------------------------------------------------------------------


def test_unknown_top_level_field_rejected():
    verdict = ocp.precheck_payload({**OBJECT_PAYLOAD, "sneaky": 1}, contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_UNKNOWN_FIELD


def test_unknown_list_item_field_rejected():
    bad_items = LIST_PAYLOAD + [{"id": "e3", "evil": True}]
    verdict = ocp.precheck_payload(bad_items, contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_UNKNOWN_FIELD


def test_non_container_payload_rejected_as_malformed():
    verdict = ocp.precheck_payload(42, contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_MALFORMED_STRUCTURE


# ---------------------------------------------------------------------------
# Shared module: truncated payload rejection (and bounded repair)
# ---------------------------------------------------------------------------


def test_truncated_payload_rejected():
    raw = '{"status": "mapped", "evidence": [{"id": "e1"'
    verdict = ocp.precheck_text(raw, contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_TRUNCATED_PAYLOAD


def test_unterminated_string_without_container_rejected_as_truncated():
    verdict = ocp.precheck_text('"just a string', contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_TRUNCATED_PAYLOAD


def test_truncated_payload_repaired_when_repair_enabled():
    raw = '{"status":"mapped","evidence":[{"id":"e1"},{"id":"e2"}'
    no_repair = ocp.precheck_text(raw, contract=TEST_CONTRACT)
    assert _is_fail(no_repair) and no_repair.reason == ocp.REASON_TRUNCATED_PAYLOAD
    verdict = ocp.precheck_text(raw, contract=TEST_CONTRACT, repair_truncation=True)
    assert verdict.status == ocp.PRECHECK_OK
    assert verdict.reason == ocp.REASON_TRUNCATION_REPAIRED
    assert verdict.repaired is True
    assert verdict.payload["evidence"] == [{"id": "e1"}, {"id": "e2"}]


def test_over_length_rejected_and_repaired_within_cap():
    cap_contract = ocp.OutputContract(
        name="cap",
        allowed_fields=frozenset({"status", "evidence", "notes"}),
        required_fields=frozenset({"status", "evidence"}),
        list_wrap_field="evidence",
        max_chars=120,
        max_list_items=16,
    )
    raw = '{"status":"mapped","evidence":[{"id":"e1"}],"notes":"' + "x" * 200 + '"}'
    assert len(raw) > cap_contract.max_chars
    verdict = ocp.precheck_text(raw, contract=cap_contract)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_OVER_LENGTH
    repaired = ocp.precheck_text(raw, contract=cap_contract, repair_truncation=True)
    assert repaired.status == ocp.PRECHECK_OK
    assert repaired.reason == ocp.REASON_TRUNCATION_REPAIRED
    assert repaired.repaired is True
    assert repaired.payload["evidence"] == [{"id": "e1"}]
    assert "notes" not in repaired.payload


# ---------------------------------------------------------------------------
# Shared module: empty content
# ---------------------------------------------------------------------------


def test_empty_content_rejected():
    for raw in ("", "   \n\t"):
        verdict = ocp.precheck_text(raw, contract=TEST_CONTRACT)
        assert _is_fail(verdict) and verdict.reason == ocp.REASON_EMPTY_CONTENT
    assert ocp.precheck_payload(None, contract=TEST_CONTRACT).reason == ocp.REASON_EMPTY_CONTENT
    verdict = ocp.precheck_payload({"status": "mapped", "evidence": []}, contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_EMPTY_CONTENT


# ---------------------------------------------------------------------------
# Shared module: unclosed JSON
# ---------------------------------------------------------------------------


def test_unclosed_json_rejected():
    raw = '{"status": "mapped", "evidence": [1]]'
    verdict = ocp.precheck_text(raw, contract=TEST_CONTRACT)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_UNCLOSED_JSON
    # Repair is bounded and content-preserving: it may drop the stray closer
    # and recover the balanced prefix (no content is invented).
    repaired = ocp.precheck_text(raw, contract=TEST_CONTRACT, repair_truncation=True)
    assert repaired.status == ocp.PRECHECK_OK
    assert repaired.reason == ocp.REASON_TRUNCATION_REPAIRED
    assert repaired.payload == {"status": "mapped", "evidence": [1]}
    # Mismatched closers with no recoverable balanced structure stay fail-closed.
    hopeless = '{"status": "mapped", "evidence": [}}'
    hopeless_verdict = ocp.precheck_text(hopeless, contract=TEST_CONTRACT, repair_truncation=True)
    assert _is_fail(hopeless_verdict) and hopeless_verdict.reason == ocp.REASON_UNCLOSED_JSON


# ---------------------------------------------------------------------------
# Shared module: timeout degradation
# ---------------------------------------------------------------------------


def test_timeout_degrades_to_fail_closed_inconclusive():
    raw = json.dumps(OBJECT_PAYLOAD)
    verdict = ocp.precheck_text(raw, contract=TEST_CONTRACT, timeout_seconds=0)
    assert _is_fail(verdict) and verdict.reason == ocp.REASON_TIMEOUT_DEGRADED


def test_scan_json_state_classification():
    assert ocp.scan_json_state('{"a": [1,2]}')[0] == "balanced"
    assert ocp.scan_json_state('{"a": [1,2]')[0] == "open"
    assert ocp.scan_json_state('{"a": [1]]}')[0] == "stray_close"


# ---------------------------------------------------------------------------
# Preflight wiring: feature flag (default OFF)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_preflight_state(monkeypatch):
    reset_goal_plan_guard_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, raising=False)
    monkeypatch.delenv(OUTPUT_CONTRACT_PREFLIGHT_ENV, raising=False)
    monkeypatch.delenv(OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV, raising=False)
    yield
    reset_goal_plan_guard_config()
    monkeypatch.delenv(STRUCTURED_OUTPUT_PREFLIGHT_ENV, raising=False)
    monkeypatch.delenv(OUTPUT_CONTRACT_PREFLIGHT_ENV, raising=False)
    monkeypatch.delenv(OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV, raising=False)


def test_preflight_disabled_by_default_even_with_new_flag(monkeypatch):
    monkeypatch.setenv(OUTPUT_CONTRACT_PREFLIGHT_ENV, "1")
    assert is_output_contract_preflight_enabled() is True  # flag itself readable
    raw = '{"title":"T","description":"D","sneaky_field":1}'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_DISABLED
    assert result.enabled is False
    assert result.json_text == raw  # original path untouched


def test_contract_flag_off_keeps_original_gate():
    set_goal_plan_guard_config(GoalPlanOutputGuardConfig(structured_output_preflight=True))
    raw = '{"title":"T","description":"D","sneaky_field":1}'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_OK  # original gate tolerates unknown fields
    assert result.json_text == json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))


def test_contract_flag_on_rejects_unknown_field():
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(structured_output_preflight=True, output_contract_preflight=True)
    )
    raw = '{"title":"T","description":"D","sneaky_field":1}'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_FALLBACK
    assert any("unknown_field" in note for note in result.notes)
    assert json.loads(result.json_text) == minimal_fallback_structure("goal")


def test_contract_flag_on_valid_goal_emits_compact_sorted_json():
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(structured_output_preflight=True, output_contract_preflight=True)
    )
    raw = '{"title":"T","description":"D","should_act":false}'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_OK
    assert result.json_text == '{"description":"D","should_act":false,"title":"T"}'


def test_contract_flag_on_truncated_goal_repairs():
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(structured_output_preflight=True, output_contract_preflight=True)
    )
    raw = '{"title":"T","description":"D","rationale":"trunc'
    result = structured_output_preflight(raw, kind="goal")
    assert result.status == PREFLIGHT_REPAIRED
    assert json.loads(result.json_text)["title"] == "T"


def test_contract_flag_on_valid_plan_passes():
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(structured_output_preflight=True, output_contract_preflight=True)
    )
    raw = '{"goal_title":"T","objective":"O","should_execute":false}'
    result = structured_output_preflight(raw, kind="plan")
    assert result.status == PREFLIGHT_OK
    assert result.json_text == '{"goal_title":"T","objective":"O","should_execute":false}'


def test_contract_flag_on_timeout_degrades_to_fallback(monkeypatch):
    set_goal_plan_guard_config(
        GoalPlanOutputGuardConfig(structured_output_preflight=True, output_contract_preflight=True)
    )
    monkeypatch.setenv(OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV, "0")
    assert get_output_contract_preflight_timeout() == 0.0
    result = structured_output_preflight('{"title":"T","description":"D"}', kind="goal")
    assert result.status == PREFLIGHT_FALLBACK
    assert any("timeout_degraded" in note for note in result.notes)
    fallback = json.loads(result.json_text)
    assert fallback == minimal_fallback_structure("goal")
    assert fallback["should_act"] is False


def test_timeout_env_falls_back_to_default_for_bad_values(monkeypatch):
    for bad in ("", "abc", "-3", "nan", "inf"):
        monkeypatch.setenv(OUTPUT_CONTRACT_PREFLIGHT_TIMEOUT_ENV, bad)
        assert get_output_contract_preflight_timeout() > 0


# ---------------------------------------------------------------------------
# Skill: repository.research.standard_mapping_report reuses the shared precheck
# ---------------------------------------------------------------------------


def _load_skill(monkeypatch):
    monkeypatch.setenv("AOC_OUTPUT_CONTRACT_PRECHECK_MODULE", str(SHARED_MODULE_PATH))
    spec = importlib.util.spec_from_file_location("_aoc_smr_skill_under_test", str(SKILL_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_skill_object_payload_builds_report(monkeypatch):
    skill = _load_skill(monkeypatch)
    report = skill.execute(
        {"status": "mapped", "evidence": [{"id": "e1", "source": "s1", "topic": "t1"}], "notes": "n"}
    )
    assert report["status"] == "mapped"
    assert report["source"] == "repository.research.standard_mapping_report"
    assert report["evidence"][0]["id"] == "e1"
    assert report["mappings"][0]["source"] == "s1"
    assert report["mappings"][0]["topic"] == "t1"
    assert report["report_id"]


def test_skill_list_payload_normalizes(monkeypatch):
    skill = _load_skill(monkeypatch)
    report = skill.execute([{"id": "e1", "topic": "t1"}])
    assert report["status"] == "mapped"
    assert report["evidence"][0]["id"] == "e1"
    assert report["notes"] == "normalized_from_list"
    assert report["report_id"].startswith("map-")


def test_skill_report_id_deterministic(monkeypatch):
    skill = _load_skill(monkeypatch)
    first = skill.execute([{"id": "e1"}])
    second = skill.execute([{"id": "e1"}])
    assert first["report_id"] == second["report_id"]


def test_skill_fail_closed_rejections(monkeypatch):
    skill = _load_skill(monkeypatch)
    cases = [
        ({**{"status": "mapped", "evidence": [{"id": "e1"}]}, "sneaky": 1}, "unknown_field"),
        ({"status": "mapped", "evidence": []}, "empty_content"),
        ('{"status": "mapped", "evidence": [{"id": "e1"', "truncated_payload"),
        ('{"status": "mapped", "evidence": [1]]', "unclosed_json"),
        ("   ", "empty_content"),
        (None, "empty_content"),
        (42, "malformed_structure"),
    ]
    for payload, expected_reason in cases:
        result = skill.execute(payload)
        assert result["status"] == "fail_closed_inconclusive", (payload, result)
        assert result["reason"] == expected_reason, (payload, result)
        assert result["report"] is None
        assert result["reasons"]
