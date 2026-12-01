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
_WOMB_SCHEMA_RE = re.compile(r"^aoc_womb_[0-9a-f]{8}$")
_WOMB_CONTAINER_RE = re.compile(r"^aoc-womb-[0-9a-f]{8}$")
_EMBRYO_KEY_RE = re.compile(r"^womb-gen[0-9]{1,4}-[0-9a-f]{6,10}$")
_WOMB_ROLLBACK_TAG_RE = re.compile(r"^womb-rollback-gen[0-9]{1,4}-[0-9a-zA-Z_-]{4,36}$")
_WOMB_GIT_REF_RE = re.compile(r"^(?:main|[0-9a-fA-F]{7,40}|evo/[a-zA-Z0-9._/-]{1,64})$")


def is_valid_verify_schema(schema_name: str) -> bool:
    """Return True strictly for ephemeral verifier schemas (`aoc_inst_vfy_<8hex>`)."""
    return bool(_DROPPABLE_VERIFY_SCHEMA_RE.fullmatch((schema_name or "").strip()))


def is_valid_verify_container(container_name: str) -> bool:
    """Return True strictly for ephemeral verifier containers (`aoc-cand-vfy_<8hex>`)."""
    return bool(_VERIFY_CONTAINER_RE.fullmatch((container_name or "").strip()))


def is_valid_womb_schema(schema_name: str) -> bool:
    """Return True strictly for ephemeral womb schemas (`aoc_womb_<8hex>`)."""
    return bool(_WOMB_SCHEMA_RE.fullmatch((schema_name or "").strip()))


def is_valid_womb_container(container_name: str) -> bool:
    """Return True strictly for ephemeral womb containers (`aoc-womb-<8hex>`)."""
    return bool(_WOMB_CONTAINER_RE.fullmatch((container_name or "").strip()))


def is_valid_embryo_key(embryo_key: str) -> bool:
    """Return True strictly for validated womb embryo keys."""
    return bool(_EMBRYO_KEY_RE.fullmatch((embryo_key or "").strip()))


def is_valid_rollback_tag(tag_name: str) -> bool:
    """Return True strictly for host-issued womb rollback tags."""
    return bool(_WOMB_ROLLBACK_TAG_RE.fullmatch((tag_name or "").strip()))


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


class WombStartRequest(BaseModel):
    embryo_key: str
    proposal_key: str = "womb-manual"
    source_idea_key: str | None = None
    git_ref: str = "evo/auto"
    generation: int = Field(default=1, ge=0, le=9999)
    is_baseline: bool = False
    timeout_seconds: int = Field(default=180, ge=30, le=600)

    @field_validator("embryo_key")
    @classmethod
    def _val_embryo_key(cls, v: str) -> str:
        val = (v or "").strip()
        if not is_valid_embryo_key(val):
            raise ValueError(f"Invalid embryo_key '{v}'")
        return val

    @field_validator("proposal_key")
    @classmethod
    def _val_proposal_key(cls, v: str) -> str:
        val = (v or "").strip()
        if not _PROPOSAL_KEY_RE.fullmatch(val) or ".." in val or val.startswith("-"):
            raise ValueError(f"Invalid proposal_key '{v}'")
        return val

    @field_validator("git_ref")
    @classmethod
    def _val_git_ref(cls, v: str) -> str:
        val = (v or "").strip()
        if (
            not _WOMB_GIT_REF_RE.fullmatch(val)
            or val.startswith("-")
            or ".." in val
            or "//" in val
            or val.endswith("/")
        ):
            raise ValueError(f"Invalid git_ref '{v}'")
        return val


class WombStartResponse(BaseModel):
    ok: bool = True
    passed: bool = False
    embryo_key: str = ""
    stage: str = "FERTILIZED"
    parent_commit: str = ""
    resolved_commit: str = ""
    container_name: str = ""
    db_schema: str = ""
    api_port: int | None = None
    worktree_path: str = ""
    workspace_path: str = ""
    hard_lock_passed: bool = False
    hard_lock_violations: list[str] = Field(default_factory=list)
    blank_slate_passed: bool = False
    blank_slate_report: dict[str, Any] = Field(default_factory=dict)
    zero_residual: bool = True
    error: str | None = None


class WombStatusResponse(BaseModel):
    ok: bool = True
    found: bool = True
    embryo_key: str = ""
    stage: str = ""
    container_name: str = ""
    container_running: bool = False
    rss_mb: float | None = None
    api_port: int | None = None
    db_schema: str = ""
    logs_tail: list[str] = Field(default_factory=list)
    watchdog_active: bool = False
    watchdog_report: dict[str, Any] = Field(default_factory=dict)
    failure_reason: str | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class WombRunTrialRequest(BaseModel):
    run_cycles: int = Field(default=2, ge=1, le=5)
    timeout_seconds: int = Field(default=360, ge=60, le=900)
    salt: str | None = None
    parent_baseline_report: dict[str, Any] | None = None
    min_fitness_delta: float = Field(default=3.0, ge=0.0, le=50.0)
    teardown_after: bool = True


class WombTrialResponse(BaseModel):
    ok: bool = True
    passed: bool = False
    embryo_key: str = ""
    stage: str = "EVALUATING"
    salt: str = ""
    trial_report: dict[str, Any] = Field(default_factory=dict)
    fitness_score: dict[str, Any] = Field(default_factory=dict)
    fitness_comparison: dict[str, Any] = Field(default_factory=dict)
    promotion_eligible: bool = False
    constitutional_violation: bool = False
    zero_residual: bool = False
    error: str | None = None


class WombPromoteRequest(BaseModel):
    parent_commit: str = ""
    watchdog_seconds: int = Field(default=300, ge=15, le=900)
    auto_push: bool = False
    force_when_busy: bool = False
    source_idea_key: str | None = None


class WombPromoteResponse(BaseModel):
    ok: bool = True
    accepted: bool = False
    embryo_key: str = ""
    stage: str = "BIRTHING"
    rollback_tag: str = ""
    rollback_image_tag: str = ""
    watchdog_seconds: int = 300
    error: str | None = None


class WombRollbackRequest(BaseModel):
    rollback_tag: str = ""
    reason: str = "operator_rollback"

    @field_validator("rollback_tag")
    @classmethod
    def _val_rollback_tag(cls, v: str) -> str:
        val = (v or "").strip()
        if val and not is_valid_rollback_tag(val):
            raise ValueError(f"Invalid rollback_tag '{v}'")
        return val


class WombRollbackResponse(BaseModel):
    ok: bool = True
    rolled_back: bool = False
    rollback_tag: str = ""
    rollback_image_tag: str = ""
    restored_commit: str = ""
    health_ok: bool = False
    error: str | None = None


class WombAbortResponse(BaseModel):
    ok: bool = True
    embryo_key: str = ""
    stage: str = "ABORTED"
    zero_residual: bool = True
    cleanup_errors: list[str] = Field(default_factory=list)
