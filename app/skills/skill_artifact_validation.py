"""Deterministic validation-metadata generator for L1 skill artifact dirs.

Given a local L1 skill artifact directory, this module computes a content
SHA-256 over every regular file in the tree and writes two local artifacts:

  * ``validation_metadata.json``    -- the validation metadata document
  * ``validation_metadata.json.sha256`` -- lowercase SHA-256 sidecar of the
    exact metadata bytes (sha256sum-compatible format)

Determinism guarantees (byte-stable for identical input):

  * JSON is rendered with ``sort_keys=True``, ``indent=2`` and EXACTLY ONE
    trailing newline.
  * No wall-clock time, host names, PIDs or any other run-dependent field is
    written; re-running the generator over an unchanged directory produces
    identical bytes (its own outputs are excluded from the content hash).
  * ``content_sha256`` is the SHA-256 over the canonical manifest of the
    files, in sorted relative-path order: for each file, ``path.encode() +
    b"\\x00" + bytes.fromhex(file_sha256) + b"\\x00"``.

The artifact directory must contain a ``skill.json`` manifest with EXACTLY
the required fields ``skill_key`` and ``skill_version`` (non-empty strings);
any missing or unknown manifest field fails closed. The optional
``test_spec_result`` argument is validated against a strict schema
(allowed fields ``kind``, ``passed``, ``exit_code``) and malformed specs fail
closed. Missing directories, unreadable files and every other malformed
input produce a fail-closed report: the generator NEVER raises on bad
input, writes NOTHING when validation fails, never touches the kernel, and
never uses the network.

CLI:
    python -m app.skills.skill_artifact_validation <artifact_dir> [test_spec_json]
Prints the JSON report to stdout and exits 0 (ok) / 1 (fail-closed) / 2
(usage error).
"""

import hashlib
import json
import pathlib
import sys

__all__ = [
    "MANIFEST_FILENAME",
    "MANIFEST_REQUIRED_FIELDS",
    "METADATA_FILENAME",
    "SCHEMA_VERSION",
    "SIDECAR_FILENAME",
    "TEST_SPEC_FIELDS",
    "TEST_SPEC_REQUIRED_FIELDS",
    "ArtifactValidationReport",
    "collect_artifact_files",
    "compute_content_sha256",
    "generate_artifact_validation",
    "main",
    "normalize_test_spec",
    "render_metadata_bytes",
    "validate_manifest",
]

SCHEMA_VERSION = "1.0"

MANIFEST_FILENAME = "skill.json"
METADATA_FILENAME = "validation_metadata.json"
SIDECAR_FILENAME = METADATA_FILENAME + ".sha256"

#: The manifest must contain exactly these two fields, both non-empty str.
MANIFEST_REQUIRED_FIELDS = ("skill_key", "skill_version")

#: Strict whitelist for an optional test_spec result dict.
TEST_SPEC_FIELDS = ("kind", "passed", "exit_code")
TEST_SPEC_REQUIRED_FIELDS = ("kind", "passed")


class ArtifactValidationReport:
    """Plain-stdlib result object; ``ok`` is False on ANY failed check."""

    __slots__ = (
        "ok",
        "skill_key",
        "artifact_dir",
        "metadata_path",
        "sidecar_path",
        "content_sha256",
        "file_count",
        "reasons",
        "metadata",
    )

    def __init__(self, ok, skill_key, artifact_dir, *, metadata_path=None,
                 sidecar_path=None, content_sha256=None, file_count=0,
                 reasons=(), metadata=None):
        self.ok = bool(ok)
        self.skill_key = skill_key
        self.artifact_dir = artifact_dir
        self.metadata_path = metadata_path
        self.sidecar_path = sidecar_path
        self.content_sha256 = content_sha256
        self.file_count = int(file_count)
        self.reasons = list(reasons)
        self.metadata = metadata

    @property
    def fail_closed(self):
        return not self.ok

    def to_dict(self):
        return {
            "ok": self.ok,
            "fail_closed": not self.ok,
            "skill_key": self.skill_key,
            "artifact_dir": self.artifact_dir,
            "metadata_path": self.metadata_path,
            "sidecar_path": self.sidecar_path,
            "content_sha256": self.content_sha256,
            "file_count": self.file_count,
            "reasons": self.reasons,
            "metadata": self.metadata,
        }

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True, indent=2, ensure_ascii=False)

    def __repr__(self):
        return (
            "ArtifactValidationReport(ok=%r, skill_key=%r, reasons=%r)"
            % (self.ok, self.skill_key, self.reasons)
        )


def validate_manifest(raw):
    """Validate the ``skill.json`` manifest object.

    Returns ``(manifest, reasons)``. The manifest must be a JSON object with
    EXACTLY the required fields, each a non-empty string; any missing or
    unknown field fails closed.
    """
    if not isinstance(raw, dict):
        return None, ["manifest_not_object"]
    unknown = sorted(set(raw) - set(MANIFEST_REQUIRED_FIELDS))
    reasons = []
    if unknown:
        reasons.append("manifest_unknown_fields:" + ",".join(unknown))
    for field in MANIFEST_REQUIRED_FIELDS:
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            reasons.append("manifest_field_invalid:" + field)
    if reasons:
        return None, reasons
    return {field: raw[field] for field in MANIFEST_REQUIRED_FIELDS}, []


def normalize_test_spec(spec):
    """Validate an optional test_spec result against the strict schema.

    Returns ``(normalized, reasons)``. ``None`` input means "absent" and
    yields ``(None, [])`` (recorded as JSON null). A provided spec must be a
    JSON object using only the allowed fields, with ``kind`` a non-empty
    string and ``passed`` exactly a bool (``exit_code``, when present, an
    int that is not a bool). Any deviation fails closed.
    """
    if spec is None:
        return None, []
    if not isinstance(spec, dict):
        return None, ["test_spec_not_object"]
    reasons = []
    unknown = sorted(set(spec) - set(TEST_SPEC_FIELDS))
    if unknown:
        reasons.append("test_spec_unknown_fields:" + ",".join(unknown))
    for field in TEST_SPEC_REQUIRED_FIELDS:
        if field not in spec:
            reasons.append("test_spec_field_missing:" + field)
    if "kind" in spec and (not isinstance(spec["kind"], str) or not spec["kind"].strip()):
        reasons.append("test_spec_kind_invalid")
    if "passed" in spec and not isinstance(spec["passed"], bool):
        reasons.append("test_spec_passed_invalid")
    if "exit_code" in spec and not (
        isinstance(spec["exit_code"], int) and not isinstance(spec["exit_code"], bool)
    ):
        reasons.append("test_spec_exit_code_invalid")
    if reasons:
        return None, reasons
    return {field: spec[field] for field in TEST_SPEC_FIELDS if field in spec}, []


def _hash_file(path):
    """Stream a file read-only; return ``(sha256_hex, size)`` or raise OSError."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def collect_artifact_files(artifact_dir):
    """Deterministically enumerate the regular files under ``artifact_dir``.

    Returns ``(files, reasons)``. ``files`` is a list of
    ``{"path", "sha256", "size"}`` records sorted by relative POSIX path.
    Symlinks and other non-regular entries are skipped (no escapes outside
    the directory, no blocking I/O); the generator's own outputs are
    excluded so reruns are byte-identical; any unreadable regular file or
    directory fails closed.
    """
    directory = pathlib.Path(artifact_dir)
    files = []
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            return None, [
                "unreadable_dir:%s:%s"
                % (current.relative_to(directory).as_posix() or ".", type(exc).__name__)
            ]
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir() and not entry.is_file():
                continue
            if entry.is_dir():
                stack.append(entry)
                continue
            relative = entry.relative_to(directory).as_posix()
            if relative in (METADATA_FILENAME, SIDECAR_FILENAME):
                continue
            try:
                sha256_hex, size = _hash_file(entry)
            except OSError as exc:
                return None, ["unreadable_file:%s:%s" % (relative, type(exc).__name__)]
            files.append({"path": relative, "sha256": sha256_hex, "size": size})
    files.sort(key=lambda item: item["path"])
    return files, []


def compute_content_sha256(files):
    """Canonical content digest over sorted ``{"path", "sha256"}`` records.

    For each file, in sorted relative-path order, the digest absorbs
    ``path.encode("utf-8") + b"\\x00" + bytes.fromhex(sha256) + b"\\x00"``.
    """
    digest = hashlib.sha256()
    for file in files:
        digest.update(file["path"].encode("utf-8"))
        digest.update(b"\x00")
        digest.update(bytes.fromhex(file["sha256"]))
        digest.update(b"\x00")
    return digest.hexdigest()


def render_metadata_bytes(metadata):
    """Canonical JSON bytes: sorted keys, indent=2, exactly one trailing \\n."""
    return (
        json.dumps(metadata, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def generate_artifact_validation(artifact_dir, test_spec_result=None):
    """Generate deterministic validation metadata for one L1 artifact dir.

    ``artifact_dir`` is the local L1 skill artifact directory (must contain
    ``skill.json``) and ``test_spec_result`` an optional, strictly validated
    test-spec dict. On success the metadata file and its lowercase SHA-256
    sidecar are written and the report is ok. On ANY problem (missing dir,
    missing/unknown/invalid manifest field, unreadable file, malformed
    test_spec, failed write) the report fails closed with machine-readable
    reasons and nothing is written (a half-written output is rolled back).
    This function never raises on bad input.
    """
    def fail(reasons, skill_key=None, file_count=0):
        return ArtifactValidationReport(
            ok=False,
            skill_key=skill_key,
            artifact_dir=str(artifact_dir),
            reasons=list(reasons),
            file_count=file_count,
        )

    try:
        directory = pathlib.Path(artifact_dir)
        if not directory.exists():
            return fail(["artifact_dir_missing"])
        if not directory.is_dir():
            return fail(["artifact_dir_not_a_directory"])

        manifest_path = directory / MANIFEST_FILENAME
        if not manifest_path.is_file():
            return fail(["manifest_missing"])
        try:
            manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            return fail(["manifest_unreadable:%s" % type(exc).__name__])
        manifest, manifest_reasons = validate_manifest(manifest_raw)
        if manifest is None:
            return fail(manifest_reasons)

        test_spec, test_spec_reasons = normalize_test_spec(test_spec_result)
        if test_spec is None and test_spec_reasons:
            return fail(test_spec_reasons, skill_key=manifest["skill_key"])

        files, file_reasons = collect_artifact_files(directory)
        if files is None:
            return fail(file_reasons, skill_key=manifest["skill_key"])
        content_sha256 = compute_content_sha256(files)

        metadata = {
            "schema_version": SCHEMA_VERSION,
            "skill_key": manifest["skill_key"],
            "skill_version": manifest["skill_version"],
            "content_sha256": content_sha256,
            "test_spec_result": test_spec,
            "artifact_files": files,
            "file_count": len(files),
        }
        payload = render_metadata_bytes(metadata)
        sidecar_bytes = (
            hashlib.sha256(payload).hexdigest()
            + "  "
            + METADATA_FILENAME
            + "\n"
        ).encode("ascii")

        metadata_path = directory / METADATA_FILENAME
        sidecar_path = directory / SIDECAR_FILENAME
        wrote_metadata = False
        try:
            metadata_path.write_bytes(payload)
            wrote_metadata = True
            sidecar_path.write_bytes(sidecar_bytes)
        except OSError as exc:
            if wrote_metadata:
                try:
                    metadata_path.unlink()
                except OSError:
                    pass
            return fail(
                ["write_failed:%s" % type(exc).__name__],
                skill_key=manifest["skill_key"],
                file_count=len(files),
            )
        return ArtifactValidationReport(
            ok=True,
            skill_key=manifest["skill_key"],
            artifact_dir=str(directory),
            metadata_path=str(metadata_path),
            sidecar_path=str(sidecar_path),
            content_sha256=content_sha256,
            file_count=len(files),
            reasons=[],
            metadata=metadata,
        )
    except Exception as exc:  # fail-closed backstop: never raise on bad input
        return fail(["unexpected_error:%s" % type(exc).__name__])


def main(argv=None):
    """CLI entry point: generate one artifact's metadata, print JSON, exit 0/1/2."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) not in (1, 2):
        sys.stderr.write(
            "usage: python -m app.skills.skill_artifact_validation"
            " <artifact_dir> [test_spec_json]\n"
        )
        return 2
    test_spec = None
    if len(args) == 2:
        try:
            test_spec = json.loads(args[1])
        except ValueError as exc:
            report = ArtifactValidationReport(
                ok=False,
                skill_key=None,
                artifact_dir=str(args[0]),
                reasons=["test_spec_unparseable:%s" % type(exc).__name__],
            )
            sys.stdout.write(report.to_json() + "\n")
            return 1
    report = generate_artifact_validation(args[0], test_spec)
    sys.stdout.write(report.to_json() + "\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
