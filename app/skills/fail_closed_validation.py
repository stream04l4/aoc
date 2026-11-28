"""Fail-closed validation for AOC skill registry entries.

Deterministic guard that decides whether a registered skill may be used.
Uses ONLY the Python standard library modules ``json``, ``hashlib``,
``pathlib`` and ``sys``: no network, no subprocesses, no writes outside the
read path, no third-party imports.

A skill is allowed ONLY when ALL four metadata checks pass:

  1. ``validation_status`` is a verified status (``VALIDATED``).
  2. ``content_checksum`` matches the recomputed SHA-256 of the referenced
     artifact content (tamper / drift detection).
  3. ``test_spec`` records a passing result (``passed`` is exactly ``True``).
  4. ``provenance`` is present and complete (every required field is a
     non-empty string).

Anything missing, malformed, inconsistent or unreadable yields a fail-closed
``DENY`` report. Missing information is never treated as success, and the
validator never raises on malformed metadata: it reports instead.

CLI:
    python -m app.skills.fail_closed_validation <registry_root> <skill_key>
Prints the JSON report to stdout and exits 0 (ALLOW) or 1 (DENY), 2 (usage).
"""

import hashlib
import json
import pathlib
import sys

__all__ = [
    "DECISION_ALLOW",
    "DECISION_DENY",
    "PROVENANCE_REQUIRED_FIELDS",
    "VALIDATION_CHECKS",
    "VALIDATED_STATUSES",
    "ValidationReport",
    "main",
    "normalize_checksum",
    "sha256_of_file",
    "validate_registry_entry",
    "validate_skill_metadata",
]

#: Only this status counts as verified. DRAFT / DEPRECATED / typos / missing
#: all fail closed.
VALIDATED_STATUSES = frozenset({"VALIDATED"})

#: Every field that must be a non-empty string for provenance to be complete.
PROVENANCE_REQUIRED_FIELDS = (
    "source_task_id",
    "source_execution_id",
    "author",
    "created_at",
)

VALIDATION_CHECKS = ("validation_status", "content_checksum", "test_spec", "provenance")

DECISION_ALLOW = "ALLOW"
DECISION_DENY = "DENY"

_REGISTRY_FILENAME = "registry.json"


class ValidationReport:
    """Plain-stdlib result object; ``allowed`` is False on ANY failed check."""

    __slots__ = ("skill_key", "allowed", "decision", "checks", "reasons")

    def __init__(self, skill_key, allowed, decision, checks, reasons):
        self.skill_key = skill_key
        self.allowed = bool(allowed)
        self.decision = decision
        self.checks = list(checks)
        self.reasons = list(reasons)

    def to_dict(self):
        return {
            "skill_key": self.skill_key,
            "allowed": self.allowed,
            "decision": self.decision,
            "fail_closed": not self.allowed,
            "checks": self.checks,
            "reasons": self.reasons,
        }

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)

    def __repr__(self):
        return (
            "ValidationReport(skill_key=%r, allowed=%r, decision=%r, reasons=%r)"
            % (self.skill_key, self.allowed, self.decision, self.reasons)
        )


def normalize_checksum(value):
    """Normalize a recorded checksum to lowercase bare hex.

    Accepts ``sha256:<hex>`` or bare 64-char hex. Returns ``None`` when the
    value is not a well-formed SHA-256 digest (fail-closed callers treat that
    as a validation failure).
    """
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    if len(text) != 64:
        return None
    try:
        int(text, 16)
    except ValueError:
        return None
    return text


def sha256_of_file(path, chunk_size=65536):
    """Stream a local file read-only and return its SHA-256 hex digest."""
    digest = hashlib.sha256()
    with pathlib.Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _check_validation_status(metadata, checks, reasons):
    status = metadata.get("validation_status")
    if not isinstance(status, str) or not status.strip():
        checks.append({
            "name": "validation_status",
            "passed": False,
            "detail": "missing or empty validation_status",
        })
        reasons.append("validation_status_missing")
        return
    normalized = status.strip().upper()
    if normalized not in VALIDATED_STATUSES:
        checks.append({
            "name": "validation_status",
            "passed": False,
            "detail": "status '%s' is not a verified status" % status,
        })
        reasons.append("validation_status_not_validated")
        return
    checks.append({
        "name": "validation_status",
        "passed": True,
        "detail": "status '%s' is verified" % normalized,
    })


def _resolve_artifact(metadata, root, checks, reasons):
    """Return the artifact path when safe and present, else None (deny)."""
    artifact = metadata.get("artifact")
    if not isinstance(artifact, str) or not artifact.strip():
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "missing or empty artifact reference",
        })
        reasons.append("artifact_path_missing")
        return None
    if artifact.startswith(("/", "\\")):
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "unsafe artifact path (absolute): %s" % artifact,
        })
        reasons.append("artifact_path_unsafe")
        return None
    parts = pathlib.PurePosixPath(artifact.replace("\\", "/")).parts
    if ".." in parts:
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "unsafe artifact path (parent traversal): %s" % artifact,
        })
        reasons.append("artifact_path_unsafe")
        return None
    candidate = pathlib.Path(root) / artifact
    if not candidate.is_file():
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "artifact file not found: %s" % artifact,
        })
        reasons.append("artifact_file_missing")
        return None
    return candidate


def _check_content_checksum(metadata, root, checks, reasons):
    recorded = normalize_checksum(metadata.get("content_checksum"))
    if recorded is None:
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "missing or malformed content_checksum (expected SHA-256 hex)",
        })
        reasons.append("content_checksum_missing_or_invalid")
        return
    artifact = _resolve_artifact(metadata, root, checks, reasons)
    if artifact is None:
        return
    try:
        actual = sha256_of_file(artifact)
    except OSError as exc:
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "artifact unreadable: %s" % exc,
        })
        reasons.append("artifact_unreadable")
        return
    if actual != recorded:
        checks.append({
            "name": "content_checksum",
            "passed": False,
            "detail": "checksum mismatch: expected=%s actual=%s" % (recorded, actual),
        })
        reasons.append("content_checksum_mismatch")
        return
    checks.append({
        "name": "content_checksum",
        "passed": True,
        "detail": "artifact SHA-256 matches recorded checksum",
    })


def _check_test_spec(metadata, checks, reasons):
    spec = metadata.get("test_spec")
    if not isinstance(spec, dict) or not spec:
        checks.append({
            "name": "test_spec",
            "passed": False,
            "detail": "missing or empty test_spec result",
        })
        reasons.append("test_spec_missing")
        return
    passed = spec.get("passed")
    if passed is not True:
        checks.append({
            "name": "test_spec",
            "passed": False,
            "detail": "test_spec result is %r, expected exactly True" % (passed,),
        })
        reasons.append("test_spec_not_passed")
        return
    checks.append({
        "name": "test_spec",
        "passed": True,
        "detail": "test_spec result is passing",
    })


def _check_provenance(metadata, checks, reasons):
    provenance = metadata.get("provenance")
    if not isinstance(provenance, dict):
        checks.append({
            "name": "provenance",
            "passed": False,
            "detail": "missing or malformed provenance block",
        })
        reasons.append("provenance_missing")
        return
    incomplete = []
    for field in PROVENANCE_REQUIRED_FIELDS:
        value = provenance.get(field)
        if not isinstance(value, str) or not value.strip():
            incomplete.append(field)
    if incomplete:
        checks.append({
            "name": "provenance",
            "passed": False,
            "detail": "provenance incomplete: missing/empty fields: %s" % ", ".join(incomplete),
        })
        reasons.append("provenance_incomplete:%s" % ",".join(incomplete))
        return
    checks.append({
        "name": "provenance",
        "passed": True,
        "detail": "provenance complete (%d fields)" % len(PROVENANCE_REQUIRED_FIELDS),
    })


def validate_skill_metadata(metadata, root):
    """Deterministically validate one skill metadata object (fail closed).

    ``metadata`` is a single registry entry (dict) and ``root`` the registry
    root directory the entry's ``artifact`` path is relative to. The returned
    ``ValidationReport.allowed`` is True only when ALL four checks pass; any
    missing field or inconsistency denies the skill.
    """
    if not isinstance(metadata, dict):
        return ValidationReport(
            None,
            False,
            DECISION_DENY,
            [{"name": "metadata", "passed": False, "detail": "metadata is not an object"}],
            ["metadata_invalid"],
        )
    skill_key = metadata.get("skill_key")
    if not isinstance(skill_key, str) or not skill_key.strip():
        skill_key = None
    checks = []
    reasons = []
    _check_validation_status(metadata, checks, reasons)
    _check_content_checksum(metadata, root, checks, reasons)
    _check_test_spec(metadata, checks, reasons)
    _check_provenance(metadata, checks, reasons)
    allowed = not reasons and all(check["passed"] for check in checks)
    decision = DECISION_ALLOW if allowed else DECISION_DENY
    return ValidationReport(skill_key, allowed, decision, checks, reasons)


def validate_registry_entry(root, skill_key):
    """Load one entry from ``<root>/registry.json`` and fail-closed validate it.

    A missing/unreadable registry file or an unknown skill key denies the
    skill (fail closed) instead of raising.
    """
    registry_path = pathlib.Path(root) / _REGISTRY_FILENAME
    if not registry_path.is_file():
        return ValidationReport(
            skill_key,
            False,
            DECISION_DENY,
            [{"name": "registry", "passed": False, "detail": "registry.json not found"}],
            ["registry_missing"],
        )
    try:
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ValidationReport(
            skill_key,
            False,
            DECISION_DENY,
            [{"name": "registry", "passed": False, "detail": "registry.json unreadable: %s" % exc}],
            ["registry_unreadable"],
        )
    skills = raw.get("skills") if isinstance(raw, dict) else None
    if not isinstance(skills, dict):
        skills = raw if isinstance(raw, dict) else {}
    entry = skills.get(skill_key)
    if not isinstance(entry, dict):
        return ValidationReport(
            skill_key,
            False,
            DECISION_DENY,
            [{"name": "registry", "passed": False, "detail": "skill '%s' is not registered" % skill_key}],
            ["skill_not_found"],
        )
    entry = dict(entry)
    entry.setdefault("skill_key", skill_key)
    return validate_skill_metadata(entry, pathlib.Path(root))


def main(argv=None):
    """CLI entry point: validate one skill, print JSON, exit 0/1/2."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        sys.stderr.write(
            "usage: python -m app.skills.fail_closed_validation <registry_root> <skill_key>\n"
        )
        return 2
    report = validate_registry_entry(args[0], args[1])
    sys.stdout.write(report.to_json() + "\n")
    return 0 if report.allowed else 1


if __name__ == "__main__":
    sys.exit(main())
