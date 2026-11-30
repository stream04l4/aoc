"""Unit tests: deterministic validation metadata for L1 skill artifacts.

Covers: deterministic bytes (sorted keys, indent=2, exactly one trailing
newline), sidecar/metadata checksum match, version and test_spec fields,
idempotent reruns, and fail-closed handling of missing/malformed inputs
(missing dir, bad manifest, unknown/missing fields, unreadable file,
malformed test_spec, CLI exit codes).

Only stdlib + pytest; no network, no external commands.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from app.skills.skill_artifact_validation import (
    MANIFEST_FILENAME,
    METADATA_FILENAME,
    SCHEMA_VERSION,
    SIDECAR_FILENAME,
    ArtifactValidationReport,
    compute_content_sha256,
    generate_artifact_validation,
    main,
    render_metadata_bytes,
)

SKILL_KEY = "demo_skill"
SKILL_VERSION = "1.0.0"
MANIFEST = {"skill_key": SKILL_KEY, "skill_version": SKILL_VERSION}
TEST_SPEC = {"kind": "python_assertions", "passed": True, "exit_code": 0}

ARTIFACT_FILES = {
    "skill.py": b"def execute(value):\n    return value * 2\n",
    "notes/README.md": b"# demo skill\n",
}


def manifest_bytes():
    return (
        json.dumps(MANIFEST, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def build_artifact_dir(root):
    directory = root / "artifact"
    (directory / "notes").mkdir(parents=True)
    (directory / MANIFEST_FILENAME).write_bytes(manifest_bytes())
    for relative, data in ARTIFACT_FILES.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return directory


def expected_records(directory):
    records = []
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        if relative in (METADATA_FILENAME, SIDECAR_FILENAME):
            continue
        records.append(
            {
                "path": relative,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size": path.stat().st_size,
            }
        )
    records.sort(key=lambda item: item["path"])
    return records


def expected_content_sha256(directory):
    return compute_content_sha256(expected_records(directory))


@pytest.fixture
def artifact_dir(tmp_path):
    return build_artifact_dir(tmp_path)


def assert_fail_closed(report, artifact_dir):
    assert isinstance(report, ArtifactValidationReport)
    assert report.ok is False
    assert report.fail_closed is True
    assert report.reasons, "fail-closed report must carry reasons"
    assert not (artifact_dir / METADATA_FILENAME).exists()
    assert not (artifact_dir / SIDECAR_FILENAME).exists()
    return report


# ── Success path ───────────────────────────────────────────────────────────


def test_generates_metadata_and_sidecar(artifact_dir):
    report = generate_artifact_validation(artifact_dir, TEST_SPEC)
    assert report.ok is True
    assert report.reasons == []
    assert report.skill_key == SKILL_KEY

    metadata_path = artifact_dir / METADATA_FILENAME
    sidecar_path = artifact_dir / SIDECAR_FILENAME
    assert metadata_path.is_file()
    assert sidecar_path.is_file()

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert set(metadata) == {
        "schema_version",
        "skill_key",
        "skill_version",
        "content_sha256",
        "test_spec_result",
        "artifact_files",
        "file_count",
    }
    assert metadata["schema_version"] == SCHEMA_VERSION
    assert metadata["skill_key"] == SKILL_KEY
    assert metadata["skill_version"] == SKILL_VERSION
    assert metadata["test_spec_result"] == TEST_SPEC
    assert metadata["artifact_files"] == expected_records(artifact_dir)
    assert metadata["content_sha256"] == expected_content_sha256(artifact_dir)
    assert metadata["file_count"] == len(expected_records(artifact_dir))
    assert report.content_sha256 == metadata["content_sha256"]


def test_metadata_bytes_are_deterministic(artifact_dir, tmp_path):
    first = generate_artifact_validation(artifact_dir, TEST_SPEC)
    other_dir = build_artifact_dir(tmp_path / "other")
    second = generate_artifact_validation(other_dir, TEST_SPEC)

    first_bytes = (artifact_dir / METADATA_FILENAME).read_bytes()
    second_bytes = (other_dir / METADATA_FILENAME).read_bytes()
    assert first_bytes == second_bytes

    # Exactly one trailing newline.
    assert first_bytes.endswith(b"\n")
    assert not first_bytes.endswith(b"\n\n")

    # Canonical form: sorted keys, indent=2, ensure_ascii=False.
    parsed = json.loads(first_bytes.decode("utf-8"))
    assert first_bytes == (
        json.dumps(parsed, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    # No run-dependent field: re-dumping the parsed document reproduces
    # the exact bytes (would not be true for wall-clock noise).
    assert first.metadata == second.metadata
    assert first.content_sha256 == second.content_sha256


def test_rerun_is_idempotent_and_excludes_own_outputs(artifact_dir):
    first = generate_artifact_validation(artifact_dir, TEST_SPEC)
    first_bytes = (artifact_dir / METADATA_FILENAME).read_bytes()
    second = generate_artifact_validation(artifact_dir, TEST_SPEC)
    second_bytes = (artifact_dir / METADATA_FILENAME).read_bytes()
    assert first_bytes == second_bytes
    assert (artifact_dir / SIDECAR_FILENAME).read_bytes() == (
        hashlib.sha256(second_bytes).hexdigest() + "  " + METADATA_FILENAME + "\n"
    ).encode("ascii")

    listed = {item["path"] for item in second.metadata["artifact_files"]}
    assert METADATA_FILENAME not in listed
    assert SIDECAR_FILENAME not in listed
    assert listed == {"skill.json", "skill.py", "notes/README.md"}


def test_sidecar_matches_metadata_bytes(artifact_dir):
    generate_artifact_validation(artifact_dir, TEST_SPEC)
    metadata_bytes = (artifact_dir / METADATA_FILENAME).read_bytes()
    sidecar_text = (artifact_dir / SIDECAR_FILENAME).read_text(encoding="ascii")

    lines = sidecar_text.splitlines()
    assert len(lines) == 1
    digest, separator, filename = lines[0].partition("  ")
    assert filename == METADATA_FILENAME
    assert digest == digest.lower()  # lowercase hex
    assert len(digest) == 64
    assert digest == hashlib.sha256(metadata_bytes).hexdigest()


def test_test_spec_is_optional_and_recorded_as_null(artifact_dir):
    report = generate_artifact_validation(artifact_dir)
    assert report.ok is True
    metadata = json.loads((artifact_dir / METADATA_FILENAME).read_text(encoding="utf-8"))
    assert metadata["test_spec_result"] is None


def test_skill_version_comes_from_manifest(tmp_path):
    directory = build_artifact_dir(tmp_path)
    manifest = dict(MANIFEST, skill_version="2.1.3")
    (directory / MANIFEST_FILENAME).write_bytes(
        (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
    )
    report = generate_artifact_validation(directory, TEST_SPEC)
    assert report.ok is True
    assert report.metadata["skill_version"] == "2.1.3"


def test_render_metadata_bytes_canonical():
    data = render_metadata_bytes({"b": 1, "a": [2, 3], "c": "x"})
    assert data == b'{\n  "a": [\n    2,\n    3\n  ],\n  "b": 1,\n  "c": "x"\n}\n'


# ── Fail-closed paths ──────────────────────────────────────────────────────


def test_missing_directory_fails_closed(tmp_path):
    report = assert_fail_closed(
        generate_artifact_validation(tmp_path / "ghost"), tmp_path / "ghost"
    )
    assert report.reasons == ["artifact_dir_missing"]


def test_path_is_a_file_fails_closed(tmp_path):
    target = tmp_path / "plain.txt"
    target.write_text("not a directory", encoding="utf-8")
    report = assert_fail_closed(generate_artifact_validation(target), target.parent)
    assert report.reasons == ["artifact_dir_not_a_directory"]


def test_missing_manifest_fails_closed(tmp_path):
    directory = tmp_path / "artifact"
    directory.mkdir()
    (directory / "skill.py").write_bytes(b"pass\n")
    report = assert_fail_closed(generate_artifact_validation(directory), directory)
    assert report.reasons == ["manifest_missing"]


@pytest.mark.parametrize(
    "manifest_text",
    [
        "{not json",            # malformed JSON
        "[1, 2, 3]",            # not an object
        '{"skill_key": "x"}',   # missing required skill_version
        '{"skill_key": "", "skill_version": "1.0.0"}',  # empty skill_key
        '{"skill_key": 7, "skill_version": "1.0.0"}',   # wrong type
        # unknown field alongside the required ones
        '{"skill_key": "x", "skill_version": "1.0.0", "description": "extra"}',
    ],
)
def test_malformed_manifest_fails_closed(tmp_path, manifest_text):
    directory = tmp_path / "artifact"
    directory.mkdir()
    (directory / MANIFEST_FILENAME).write_text(manifest_text, encoding="utf-8")
    report = assert_fail_closed(generate_artifact_validation(directory), directory)
    assert any(reason.startswith(("manifest_not_object", "manifest_unreadable", "manifest_field_invalid", "manifest_unknown_fields")) for reason in report.reasons)


def test_unknown_manifest_field_reason(tmp_path):
    directory = tmp_path / "artifact"
    directory.mkdir()
    manifest = dict(MANIFEST, description="extra")
    (directory / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    report = generate_artifact_validation(directory)
    assert not report.ok
    assert report.reasons == ["manifest_unknown_fields:description"]


def test_unreadable_file_fails_closed(artifact_dir, monkeypatch):
    import app.skills.skill_artifact_validation as module

    def broken_hash(path):
        raise PermissionError("permission denied")

    monkeypatch.setattr(module, "_hash_file", broken_hash)
    report = assert_fail_closed(generate_artifact_validation(artifact_dir), artifact_dir)
    assert any(reason.startswith("unreadable_file:") for reason in report.reasons)


@pytest.mark.parametrize(
    "bad_spec",
    [
        "passed",                          # not an object
        [1, 2, 3],                         # not an object
        {"kind": "python_assertions"},     # missing passed
        {"passed": True},                  # missing kind
        {"kind": "", "passed": True},      # empty kind
        {"kind": "python_assertions", "passed": "yes"},   # passed not bool
        {"kind": "python_assertions", "passed": 1},       # int is not bool
        {"kind": "python_assertions", "passed": True, "exit_code": "0"},
        {"kind": "python_assertions", "passed": True, "exit_code": True},
        {"kind": "python_assertions", "passed": True, "surprise": 1},
    ],
)
def test_malformed_test_spec_fails_closed(artifact_dir, bad_spec):
    report = assert_fail_closed(
        generate_artifact_validation(artifact_dir, bad_spec), artifact_dir
    )
    assert any(reason.startswith("test_spec_") for reason in report.reasons)


def test_non_path_input_does_not_raise(tmp_path):
    report = generate_artifact_validation(12345, TEST_SPEC)
    assert isinstance(report, ArtifactValidationReport)
    assert report.ok is False
    assert report.reasons and report.reasons[0].startswith("unexpected_error:")


# ── CLI ────────────────────────────────────────────────────────────────────


def test_cli_success(artifact_dir, capsys):
    exit_code = main([str(artifact_dir), json.dumps(TEST_SPEC)])
    assert exit_code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["content_sha256"] == expected_content_sha256(artifact_dir)


def test_cli_success_without_test_spec(artifact_dir, capsys):
    exit_code = main([str(artifact_dir)])
    assert exit_code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["metadata"]["test_spec_result"] is None


def test_cli_usage_errors(tmp_path, capsys):
    assert main([]) == 2
    assert main(["a", "b", "c"]) == 2
    assert main(["only-one-extra", "x", "y"]) == 2


def test_cli_missing_dir_fails_closed(tmp_path, capsys):
    exit_code = main([str(tmp_path / "ghost")])
    assert exit_code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["reasons"] == ["artifact_dir_missing"]


def test_cli_unparseable_test_spec_fails_closed(artifact_dir, capsys):
    exit_code = main([str(artifact_dir), "{not-json"])
    assert exit_code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["reasons"][0].startswith("test_spec_unparseable:")
    assert not (artifact_dir / METADATA_FILENAME).exists()
