"""Controlled Host Candidate Verifier service & UDS client (V5.5 Scheme A).

Allows AOC to deploy, probe, and run end-to-end verification of `evo/auto`
candidates inside strictly isolated ephemeral Docker + PostgreSQL schema
sandboxes without exposing host root, sudo, or `/var/run/docker.sock` to AOC.
"""

from __future__ import annotations

from app.verifier.client import CandidateVerifierClient, CandidateVerifierUnavailableError
from app.verifier.protocol import (
    CleanupOrphansResponse,
    VerifyCandidateRequest,
    VerifyCandidateResponse,
    VerifyCheckItem,
    VerifierHealthResponse,
)
from app.verifier.service import CandidateVerifierManager, create_verifier_app

__all__ = [
    "CandidateVerifierClient",
    "CandidateVerifierManager",
    "CandidateVerifierUnavailableError",
    "CleanupOrphansResponse",
    "VerifyCandidateRequest",
    "VerifyCandidateResponse",
    "VerifyCheckItem",
    "VerifierHealthResponse",
    "create_verifier_app",
]
