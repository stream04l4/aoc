"""Local JSON-file-backed skill registry (stdlib-only).

The registry is a single human-readable JSON document at
``<root>/registry.json`` mapping skill keys to metadata entries. Each entry
carries the four metadata fields consumed by
:mod:`app.skills.fail_closed_validation`:

    validation_status   -- "VALIDATED" only when verified (else DRAFT/DEPRECATED)
    content_checksum    -- "sha256:<hex>" of the artifact content
    test_spec           -- recorded test result (``passed`` must be True)
    provenance          -- origin metadata (task / execution / author / created_at)

Artifacts are addressed by path RELATIVE to the registry root and must never
escape it. This module only reads/writes the registry file and reads artifact
bytes for checksum pinning: no network, no subprocesses, no third-party deps.
"""

import hashlib
import json
import pathlib

__all__ = ["REGISTRY_FILENAME", "SkillRegistry", "SkillRegistryError", "create_entry"]

REGISTRY_FILENAME = "registry.json"


class SkillRegistryError(ValueError):
    """Raised when the registry file is unreadable, malformed, or unsafe."""


class SkillRegistry:
    """JSON-file-backed skill registry confined to a local root directory."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self._path = self.root / REGISTRY_FILENAME

    @property
    def path(self):
        return self._path

    @property
    def exists(self):
        return self._path.is_file()

    def load(self):
        """Return ``{skill_key: entry}``; empty dict when the file is absent."""
        if not self.exists:
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SkillRegistryError(
                "unreadable registry at %s: %s" % (self._path, exc)
            ) from exc
        if isinstance(raw, dict) and isinstance(raw.get("skills"), dict):
            skills = raw["skills"]
        elif isinstance(raw, dict):
            skills = raw
        elif isinstance(raw, list):
            skills = {
                item["skill_key"]: item
                for item in raw
                if isinstance(item, dict) and isinstance(item.get("skill_key"), str)
            }
        else:
            raise SkillRegistryError("registry.json must be an object or a list of entries")
        loaded = {}
        for key, entry in skills.items():
            if not isinstance(entry, dict):
                raise SkillRegistryError("registry entry %r must be an object" % (key,))
            entry = dict(entry)
            entry.setdefault("skill_key", key)
            loaded[str(key)] = entry
        return loaded

    def get(self, skill_key):
        """Return the entry for ``skill_key`` or None (never raises on miss)."""
        return self.load().get(skill_key)

    def keys(self):
        return list(self.load().keys())

    def save(self, skills):
        """Write ``{"skills": {...}}`` back to ``registry.json`` (local only)."""
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"skills": skills}
        self._path.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def create_entry(skill_key, artifact, root, *, version="1.0.0", validation_status="DRAFT",
                 test_spec=None, provenance=None, description=""):
    """Build a registry entry, pinning the artifact's SHA-256 checksum.

    ``artifact`` is a path RELATIVE to ``root``; it must exist so the content
    checksum is computed at registration time. New entries default to
    ``validation_status="DRAFT"`` and therefore fail closed until explicitly
    validated by the operator/evolution pipeline.
    """
    relative = pathlib.PurePosixPath(artifact.replace("\\", "/"))
    if str(artifact).startswith(("/", "\\")) or ".." in relative.parts:
        raise SkillRegistryError(
            "artifact must be a relative path without parent traversal: %s" % artifact
        )
    artifact_path = pathlib.Path(root) / artifact
    if not artifact_path.is_file():
        raise SkillRegistryError("artifact not found: %s" % artifact)
    checksum = "sha256:" + hashlib.sha256(artifact_path.read_bytes()).hexdigest()
    return {
        "skill_key": skill_key,
        "version": version,
        "description": description,
        "validation_status": validation_status,
        "artifact": artifact,
        "content_checksum": checksum,
        "test_spec": dict(test_spec) if test_spec else {},
        "provenance": dict(provenance) if provenance else {},
    }
