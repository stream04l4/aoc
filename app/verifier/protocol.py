"""Strict DTOs & allowlist validators for Host Candidate Verifier UDS API (V5.5)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.perception.interfaces import utcnow

_PROPOSAL_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]{3,80}$")
_GIT_REF_RE = re.compile(r"^(?:[0-9a-fA-F]{7,40}|evo/[a-zA-Z0-9._/-]{1,64})$")
_DROPPABLE_VERIFY_SCHEMA_RE = re.compile(r"^aoc_inst_vfy_[0-9a-f]{8}$")
_VERIFY_CONTAINER_RE = re.compile(r"^aoc-cand-vfy_[0-9a-f]{8}$")


def is_valid_verify_schema(schema_name: str) -> bool:
    """Return True strictly for ephemeral verifier schemas (`aoc_inst_vfy_<8hex>`)."""
    return bool(_DROPPABLE_VERIFY_SCHEMA_RE.fullmatch((schema_name or "").strip()))


def is_valid_verify_container(container_name: str) -> bool:
    """Return True strictly for ephemeral verifier containers (`aoc-cand-vfy_<8hex>`)."""
    return bool(_VERIFY_CONTAINER_RE.fullmatch((container_name or "").strip()))


class VerifyCandidateRequest(BaseModel):
    proposal_key: str = "manual-verify"
    git_ref: str = "evo/auto"
    run_cycles: int = Field(default=1, ge=0, le=3)
    timeout_seconds: int = Field(default=360, ge=60, le=600)
    seed_topic: bool = True

    @field_validator("proposal_key")
    @classmethod
    def _validate_proposal_key(cls, v: str) -> str:
        val = (v or "").strip()
        if not _PROPOSAL_KEY_RE.fullmatch(val) or ".." in val or val.startswith("-"):
            raise ValueError(f"Invalid proposal_key '{v}'")
        return val

    @field_validator("git_ref")
    @classmethod
    def _validate_git_ref(cls, v: str) -> str:
        val = (v or "").strip()
        if (
            not _GIT_REF_RE.fullmatch(val)
            or val.startswith("-")
            or ".." in val
            or "//" in val
            or val.endswith("/")
        ):
            raise ValueError(f"Invalid or forbidden git_ref '{v}' (only commit SHA or evo/* branch allowed)")
        return val


class VerifyCheckItem(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class VerifyCandidateResponse(BaseModel):
    ok: bool = True
    passed: bool = False
    verify_id: str = ""
    proposal_key: str = ""
    git_ref: str = ""
    resolved_commit: str = ""
    container_name: str = ""
    db_schema: str = ""
    api_port: int | None = None
    image_rebuild_needed: bool = False
    startup_ok: bool = False
    api_smoke_ok: bool = False
    constitution_ok: bool = False
    cycles_attempted: int = 0
    cycles_succeeded: int = 0
    cycle_outcomes: list[dict[str, Any]] = Field(default_factory=list)
    drives_snapshot: list[dict[str, Any]] = Field(default_factory=list)
    logs_clean: bool = False
    log_error_lines: list[str] = Field(default_factory=list)
    zero_residual: bool = False
    cleanup_errors: list[str] = Field(default_factory=list)
    duration_seconds: float = 0.0
    checks: list[VerifyCheckItem] = Field(default_factory=list)
    summary: str = ""
    error: str | None = None
    verified_at: datetime = Field(default_factory=utcnow)


class VerifierHealthResponse(BaseModel):
    status: str = "ok"
    verifier_id: str = "host-verifier-1"
    socket_path: str = "/run/aoc-verifier/verifier.sock"
    docker_available: bool = False
    busy: bool = False
    free_disk_ratio: float | None = None
    min_free_disk_ratio: float = 0.15
    instances_root: str = "/home/ubuntu/aoc-instances"
    docker_image: str = "aoc-aoc:latest"
    total_verifications: int = 0


class CleanupOrphansResponse(BaseModel):
    ok: bool = True
    containers_removed: list[str] = Field(default_factory=list)
    schemas_dropped: list[str] = Field(default_factory=list)
    dirs_removed: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
