"""Unit tests: fail-closed validation for the local skill registry.

Covers: full pass, missing fields, checksum mismatch, test_spec failure,
incomplete provenance, unverified status, unknown skill, unreadable registry,
artifact path traversal, determinism, and CLI exit codes.

Only stdlib + pytest; no network, no external commands.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from app.skills.fail_closed_validation import (
    DECISION_ALLOW,
    DECISION_DENY,
    ValidationReport,
    main,
    validate_registry_entry,
    validate_skill_metadata,
)
from app.skills.registry import SkillRegistry, SkillRegistryError, create_entry

ARTIFACT_CONTENT = b"def execute(value):\n    return value * 2\n"
ARTIFACT_REL = "artifacts/demo_skill.py"
ARTIFACT_SHA = hashlib.sha256(ARTIFACT_CONTENT).hexdigest()
PROVENANCE_COMPLETE = {
    "source_task_id": "task-0001",
    "source_execution_id": "exec-0001",
    "author": "aoc-rsi",
    "created_at": "2026-11-28T00:00:00Z",
}


def make_valid_entry():
    return {
        "skill_key": "demo_skill",
        "version": "1.0.0",
        "validation_status": "VALIDATED",
        "content_checksum": "sha256:" + ARTIFACT_SHA,
        "artifact": ARTIFACT_REL,
        "test_spec": {"kind": "python_assertions", "passed": True, "exit_code": 0},
        "provenance": dict(PROVENANCE_COMPLETE),
    }


def build_registry(root, entry):
    entry = dict(entry)
    artifact_path = root / ARTIFACT_REL
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(ARTIFACT_CONTENT)
    SkillRegistry(root).save({"demo_skill": entry})
    return root


@pytest.fixture
def registry_root(tmp_path):
    return build_registry(tmp_path / "registry", make_valid_entry())


# ── Full pass ──────────────────────────────────────────────────────────────


def test_valid_entry_is_allowed(registry_root):
    report = validate_registry_entry(registry_root, "demo_skill")
    assert isinstance(report, ValidationReport)
    assert report.allowed is True
    assert report.decision == DECISION_ALLOW
    assert report.reasons == []
    assert [check["name"] for check in report.checks] == [
        "validation_status",
        "content_checksum",
        "test_spec",
        "provenance",
    ]
    assert all(check["passed"] for check in report.checks)


def test_bare_hex_checksum_is_accepted(tmp_path):
    entry = make_valid_entry()
    entry["content_checksum"] = ARTIFACT_SHA  # no "sha256:" prefix
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is True


def test_registry_load_get_and_roundtrip(tmp_path):
    root = build_registry(tmp_path / "reg", make_valid_entry())
    registry = SkillRegistry(root)
    assert registry.exists is True
    assert registry.keys() == ["demo_skill"]
    entry = registry.get("demo_skill")
    assert entry["content_checksum"] == "sha256:" + ARTIFACT_SHA
    assert entry["skill_key"] == "demo_skill"
    assert registry.get("missing") is None
    assert SkillRegistry(tmp_path / "absent").load() == {}


def test_create_entry_pins_checksum_and_validates(tmp_path):
    artifact = tmp_path / "demo.py"
    artifact.write_bytes(ARTIFACT_CONTENT)
    entry = create_entry(
        "demo_skill",
        "demo.py",
        tmp_path,
        validation_status="VALIDATED",
        test_spec={"kind": "python_assertions", "passed": True},
        provenance=dict(PROVENANCE_COMPLETE),
    )
    assert entry["content_checksum"] == "sha256:" + ARTIFACT_SHA
    SkillRegistry(tmp_path).save({"demo_skill": entry})
    report = validate_registry_entry(tmp_path, "demo_skill")
    assert report.allowed is True


def test_create_entry_defaults_to_draft_and_fails_closed(tmp_path):
    artifact = tmp_path / "demo.py"
    artifact.write_bytes(ARTIFACT_CONTENT)
    entry = create_entry(
        "demo_skill",
        "demo.py",
        tmp_path,
        test_spec={"passed": True},
        provenance=dict(PROVENANCE_COMPLETE),
    )
    assert entry["validation_status"] == "DRAFT"
    SkillRegistry(tmp_path).save({"demo_skill": entry})
    report = validate_registry_entry(tmp_path, "demo_skill")
    assert report.allowed is False
    assert "validation_status_not_validated" in report.reasons


def test_create_entry_rejects_unsafe_or_missing_artifact(tmp_path):
    with pytest.raises(SkillRegistryError):
        create_entry("demo_skill", "../demo.py", tmp_path)
    with pytest.raises(SkillRegistryError):
        create_entry("demo_skill", "/etc/demo.py", tmp_path)
    with pytest.raises(SkillRegistryError):
        create_entry("demo_skill", "missing.py", tmp_path)


# ── Missing fields → fail closed ───────────────────────────────────────────


@pytest.mark.parametrize(
    "mutate,expected_reason",
    [
        (lambda entry: entry.pop("validation_status"), "validation_status_missing"),
        (lambda entry: entry.pop("content_checksum"), "content_checksum_missing_or_invalid"),
        (lambda entry: entry.pop("artifact"), "artifact_path_missing"),
        (lambda entry: entry.pop("test_spec"), "test_spec_missing"),
        (lambda entry: entry.pop("provenance"), "provenance_missing"),
    ],
)
def test_missing_field_fails_closed(tmp_path, mutate, expected_reason):
    entry = make_valid_entry()
    mutate(entry)
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert report.decision == DECISION_DENY
    assert expected_reason in report.reasons


def test_non_dict_metadata_fails_closed(tmp_path):
    report = validate_skill_metadata("not-a-dict", tmp_path)
    assert report.allowed is False
    assert report.decision == DECISION_DENY
    assert "metadata_invalid" in report.reasons


# ── Checksum mismatch → fail closed ────────────────────────────────────────


def test_tampered_artifact_checksum_mismatch(tmp_path):
    root = build_registry(tmp_path / "reg", make_valid_entry())
    (root / ARTIFACT_REL).write_bytes(ARTIFACT_CONTENT + b"# tampered\n")
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "content_checksum_mismatch" in report.reasons


def test_malformed_checksum_fails_closed(tmp_path):
    entry = make_valid_entry()
    entry["content_checksum"] = "not-a-sha"
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "content_checksum_missing_or_invalid" in report.reasons


def test_artifact_file_missing_fails_closed(tmp_path):
    root = build_registry(tmp_path / "reg", make_valid_entry())
    (root / ARTIFACT_REL).unlink()
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "artifact_file_missing" in report.reasons


def test_artifact_path_traversal_fails_closed(tmp_path):
    root = build_registry(tmp_path / "reg", make_valid_entry())
    secret = tmp_path / "secret.py"
    secret.write_bytes(b"secret")
    entry = SkillRegistry(root).get("demo_skill")
    entry["artifact"] = "../secret.py"
    entry["content_checksum"] = "sha256:" + hashlib.sha256(b"secret").hexdigest()
    SkillRegistry(root).save({"demo_skill": entry})
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "artifact_path_unsafe" in report.reasons


# ── test_spec failure → fail closed ────────────────────────────────────────


@pytest.mark.parametrize("passed_value", [False, None, "true", "pass", 1])
def test_test_spec_not_passed_fails_closed(tmp_path, passed_value):
    entry = make_valid_entry()
    entry["test_spec"] = {"kind": "python_assertions", "passed": passed_value}
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "test_spec_not_passed" in report.reasons


def test_test_spec_non_dict_fails_closed(tmp_path):
    entry = make_valid_entry()
    entry["test_spec"] = "passed"
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "test_spec_missing" in report.reasons


# ── Provenance incomplete → fail closed ────────────────────────────────────


@pytest.mark.parametrize(
    "field",
    ["source_task_id", "source_execution_id", "author", "created_at"],
)
def test_provenance_incomplete_fails_closed(tmp_path, field):
    entry = make_valid_entry()
    entry["provenance"].pop(field)
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "provenance_incomplete:%s" % field in report.reasons


def test_provenance_blank_field_fails_closed(tmp_path):
    entry = make_valid_entry()
    entry["provenance"]["author"] = "   "
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "provenance_incomplete:author" in report.reasons


# ── Unverified status → fail closed ────────────────────────────────────────


@pytest.mark.parametrize(
    "status,expected_reason",
    [
        ("DRAFT", "validation_status_not_validated"),
        ("DEPRECATED", "validation_status_not_validated"),
        ("verified", "validation_status_not_validated"),
        ("", "validation_status_missing"),
        (None, "validation_status_missing"),
    ],
)
def test_unverified_status_fails_closed(tmp_path, status, expected_reason):
    entry = make_valid_entry()
    entry["validation_status"] = status
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert expected_reason in report.reasons


# ── Registry-level failures → fail closed ──────────────────────────────────


def test_unknown_skill_fails_closed(registry_root):
    report = validate_registry_entry(registry_root, "ghost_skill")
    assert report.allowed is False
    assert "skill_not_found" in report.reasons


def test_missing_registry_fails_closed(tmp_path):
    report = validate_registry_entry(tmp_path / "nope", "demo_skill")
    assert report.allowed is False
    assert "registry_missing" in report.reasons


def test_unreadable_registry_fails_closed(tmp_path):
    root = tmp_path / "reg"
    root.mkdir()
    (root / "registry.json").write_text("{not valid json", encoding="utf-8")
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "registry_unreadable" in report.reasons


# ── Determinism & report shape ─────────────────────────────────────────────


def test_validation_is_deterministic(registry_root):
    first = validate_registry_entry(registry_root, "demo_skill")
    second = validate_registry_entry(registry_root, "demo_skill")
    assert first.to_dict() == second.to_dict()
    assert json.loads(first.to_json()) == first.to_dict()


def test_report_shape_lists_all_failed_reasons(tmp_path):
    entry = make_valid_entry()
    entry.pop("test_spec")
    entry["provenance"].pop("author")
    root = build_registry(tmp_path / "reg", entry)
    report = validate_registry_entry(root, "demo_skill")
    assert report.allowed is False
    assert "test_spec_missing" in report.reasons
    assert "provenance_incomplete:author" in report.reasons
    failed = [check["name"] for check in report.checks if not check["passed"]]
    assert failed == ["test_spec", "provenance"]


# ── CLI ─────────────────────────────────────────────────────────────────────


def test_cli_allow_exit_0(registry_root, capsys):
    exit_code = main([str(registry_root), "demo_skill"])
    out = capsys.readouterr().out
    assert exit_code == 0
    payload = json.loads(out)
    assert payload["allowed"] is True
    assert payload["decision"] == DECISION_ALLOW
    assert payload["fail_closed"] is False


def test_cli_deny_exit_1(tmp_path, capsys):
    entry = make_valid_entry()
    entry["provenance"].pop("author")
    root = build_registry(tmp_path / "reg", entry)
    exit_code = main([str(root), "demo_skill"])
    out = capsys.readouterr().out
    assert exit_code == 1
    payload = json.loads(out)
    assert payload["allowed"] is False
    assert payload["decision"] == DECISION_DENY
    assert payload["fail_closed"] is True
    assert "provenance_incomplete:author" in payload["reasons"]


def test_cli_usage_exit_2(capsys):
    assert main([]) == 2
    assert main(["only-root"]) == 2
