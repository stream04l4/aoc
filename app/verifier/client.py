"""Unix Domain Socket client for the Host Candidate Verifier service (V5.5)."""

from __future__ import annotations

import httpx

from app.verifier.protocol import (
    CleanupOrphansResponse,
    VerifyCandidateRequest,
    VerifyCandidateResponse,
    VerifierHealthResponse,
)


class CandidateVerifierUnavailableError(RuntimeError):
    """Raised when the host candidate verifier UDS endpoint is unreachable or errors."""


class CandidateVerifierClient:
    """Async HTTP-over-Unix-Domain-Socket client for Host Candidate Verifier."""

    def __init__(
        self,
        socket_path: str = "/run/aoc-verifier/verifier.sock",
        auth_token: str = "",
        timeout_seconds: float = 300.0,
    ) -> None:
        self.socket_path = socket_path
        self.auth_token = auth_token
        self.timeout_seconds = max(30.0, float(timeout_seconds))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.auth_token:
            headers["X-AOC-Verifier-Token"] = self.auth_token
        return headers

    def _make_client(self, timeout_seconds: float | None = None) -> httpx.AsyncClient:
        transport = httpx.AsyncHTTPTransport(uds=self.socket_path)
        return httpx.AsyncClient(
            transport=transport,
            base_url="http://aoc-verifier",
            headers=self._headers(),
            timeout=timeout_seconds or self.timeout_seconds,
        )

    async def health(self) -> VerifierHealthResponse:
        try:
            async with self._make_client(timeout_seconds=10.0) as client:
                r = await client.get("/v1/health")
                r.raise_for_status()
                return VerifierHealthResponse.model_validate(r.json())
        except Exception as exc:
            raise CandidateVerifierUnavailableError(
                f"Candidate verifier health check failed on {self.socket_path}: {exc}"
            ) from exc

    async def verify_candidate(self, req: VerifyCandidateRequest) -> VerifyCandidateResponse:
        eff_timeout = max(self.timeout_seconds, float(req.timeout_seconds) + 45.0)
        try:
            async with self._make_client(timeout_seconds=eff_timeout) as client:
                r = await client.post("/v1/verify-candidate", json=req.model_dump(mode="json"))
                r.raise_for_status()
                return VerifyCandidateResponse.model_validate(r.json())
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Candidate verifier rejected request ({exc.response.status_code}): {exc.response.text[:300]}"
            ) from exc
        except Exception as exc:
            raise CandidateVerifierUnavailableError(
                f"Candidate verifier request failed on {self.socket_path}: {exc}"
            ) from exc

    async def cleanup_orphans(self) -> CleanupOrphansResponse:
        try:
            async with self._make_client(timeout_seconds=60.0) as client:
                r = await client.post("/v1/cleanup-orphans")
                r.raise_for_status()
                return CleanupOrphansResponse.model_validate(r.json())
        except Exception as exc:
            raise CandidateVerifierUnavailableError(
                f"Candidate verifier cleanup failed on {self.socket_path}: {exc}"
            ) from exc
