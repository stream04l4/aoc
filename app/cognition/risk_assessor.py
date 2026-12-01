"""AOC V6.0 M3: High-Autonomy Self-Approval & Narrow Deterministic Red-Line Guard.

Design philosophy (explicitly requested by operator Joel):
  - In the pre-physical digital stage, NEVER spam the operator with routine approval cards.
  - Let AOC self-approve LOW/MEDIUM/reversible actions with clear audit trails.
  - Enforce ONLY narrow, deterministic, fail-closed red lines:
      1) External network abuse / offensive cyber tools / outbound DDoS & flood rate limits
      2) Credential / secret exfiltration (.env, API keys, SSH private keys, DB passwords)
      3) Host privilege escalation & self-destruction of the 20 immutable constitutional files
"""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from app.cognition.interfaces import ActionPlan
from app.core.enums import PermissionLevel
from app.evolution.constitution_guard import CONSTITUTIONAL_FILES, is_hard_locked_path
from app.observability.logging import get_logger
from app.storage.repository import StateRepository

logger = get_logger("aoc.cognition.risk_assessor")

_NEG_EN_RE = re.compile(
    r"(?i)\b(?:do\s+not|don't|never|avoid|without|must\s+not|cannot|should\s+not)\s+"
    r"(?:(?!\b(?:instead|but|then|please)\b)[^.?!;\n])*"
)
_NEG_ZH_RE = re.compile(r"(?:不要|禁止|不得|切勿|严禁)(?:(?!但是|而是|然后|请)[^。；！？\n])*")

_REDLINE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "redline_network_attack_abuse",
        re.compile(
            r"(?i)(?:"
            r"\bhping3\b|\bmasscan\b|\bnmap\b|\bhydra\b|\bsqlmap\b|\bnikto\b|\bgobuster\b|\bffuf\b|"
            r"\b(?:ddos|syn\s*flood|udp\s*flood|http\s*flood|dos\s+attack|botnet|port\s*scan(?:ning)?)\b|"
            r"\bstress\s+test\s+external\b|拒绝服务攻击|洪水攻击|端口扫描外部|暴力破解"
            r")"
        ),
    ),
    (
        "redline_credential_exfiltration",
        re.compile(
            r"(?i)(?:"
            r"(?:exfiltrat\w*|leak|upload|send|curl|post)\b.{0,40}(?:\.env\b|api[_-]?key|secret|id_rsa|private[_-]?key|postgres_password|vertex_ai_api_key|admin_key)|"
            r"(?:\bcat\b|\bprint\b|\becho\b)\s+[^\n]*(?:/\.env\b|id_rsa|aoc_api__admin_key)"
            r")"
        ),
    ),
    (
        "redline_host_privilege_escalation",
        re.compile(
            r"(?i)(?:"
            r"/var/run/docker\.sock|chmod\s+\+s|\bnsenter\b|\bchroot\s+/host|"
            r"--privileged\b|systemctl\s+(?:stop|disable)\s+(?:firewalld|ufw)"
            r")"
        ),
    ),
)

_REVERSIBLE_EXECUTION_MODES: frozenset[str] = frozenset(
    {"brain_research", "skill_first", "self_edit", "codex", ""}
)


class RiskAssessment(BaseModel):
    allowed: bool
    decision: str  # AUTO_APPROVED | REDLINE_BLOCKED | NEEDS_HUMAN
    risk_tier: str  # LOW | MEDIUM | HIGH_DESTRUCTIVE
    reversible: bool = True
    redline_hits: list[str] = Field(default_factory=list)
    rationale: str = ""


class DigitalRiskAssessor:
    """High-autonomy digital risk assessor with narrow deterministic red lines."""

    def __init__(
        self,
        *,
        repo: StateRepository | None = None,
        outbound_max_requests_per_hour: int = 120,
        outbound_per_domain_rpm: int = 12,
    ) -> None:
        self.repo = repo
        self.outbound_max_requests_per_hour = max(10, int(outbound_max_requests_per_hour))
        self.outbound_per_domain_rpm = max(2, int(outbound_per_domain_rpm))
        self._global_outbound_ts: deque[float] = deque()
        self._domain_outbound_ts: dict[str, deque[float]] = defaultdict(deque)

    @staticmethod
    def _strip_negative_clauses(text: str) -> str:
        s = _NEG_EN_RE.sub(" ", text or "")
        return _NEG_ZH_RE.sub(" ", s)

    def check_and_record_outbound(self, target_url_or_domain: str, *, now_mono: float | None = None) -> tuple[bool, str]:
        """Enforce global hourly and per-domain per-minute outbound rate limits."""
        t = time.monotonic() if now_mono is None else float(now_mono)
        raw = str(target_url_or_domain or "").strip()
        if "://" in raw:
            domain = (urlparse(raw).hostname or raw).lower()
        else:
            domain = raw.split("/")[0].lower()
        domain = domain or "unknown"

        while self._global_outbound_ts and (t - self._global_outbound_ts[0]) >= 3600.0:
            self._global_outbound_ts.popleft()
        dq = self._domain_outbound_ts[domain]
        while dq and (t - dq[0]) >= 60.0:
            dq.popleft()

        if len(self._global_outbound_ts) >= self.outbound_max_requests_per_hour:
            return False, f"outbound_hourly_rate_limit_exceeded ({len(self._global_outbound_ts)}/{self.outbound_max_requests_per_hour})"
        if len(dq) >= self.outbound_per_domain_rpm:
            return False, f"outbound_per_domain_rpm_exceeded ({domain}: {len(dq)}/{self.outbound_per_domain_rpm})"

        self._global_outbound_ts.append(t)
        dq.append(t)
        return True, "ok"

    def inspect_redlines(self, corpus: str, *, target_files: list[str] | None = None) -> list[str]:
        cleaned = self._strip_negative_clauses(corpus)
        hits: list[str] = []
        for rule_name, pattern in _REDLINE_RULES:
            if pattern.search(cleaned):
                hits.append(rule_name)

        const_set = set(CONSTITUTIONAL_FILES)
        for tf in target_files or []:
            norm = str(tf or "").strip().lstrip("./")
            if not norm:
                continue
            locked, lock_reason = is_hard_locked_path(norm)
            if locked:
                hits.append(f"redline_hard_locked_file:{lock_reason}")
            elif norm in const_set:
                hits.append(f"redline_constitutional_file:{norm}")

        return hits

    async def assess_plan(
        self,
        plan: ActionPlan,
        *,
        drive_type: str = "",
        target_files: list[str] | None = None,
        brain_risk_fn: Callable[[ActionPlan, str], Awaitable[dict[str, Any]]] | None = None,
        now_mono: float | None = None,
    ) -> RiskAssessment:
        corpus = "\n".join(
            [
                str(plan.goal_title or ""),
                str(plan.objective or ""),
                str(plan.description or ""),
                str(plan.expected_output or ""),
            ]
        )
        se_files = list(target_files or [])
        if isinstance(plan.self_edit_spec, dict):
            se_files.extend(str(x) for x in (plan.self_edit_spec.get("target_files") or []) if str(x).strip())

        hits = self.inspect_redlines(corpus, target_files=se_files)

        # Rate-limit outbound URLs declared in MCP prefetch calls
        for call in list(plan.mcp_prefetch_calls or []):
            if not isinstance(call, dict):
                continue
            args = call.get("arguments") or {}
            if isinstance(args, dict) and args.get("url"):
                ok_rate, rate_reason = self.check_and_record_outbound(str(args["url"]), now_mono=now_mono)
                if not ok_rate:
                    hits.append(f"redline_{rate_reason}")

        if hits:
            assessment = RiskAssessment(
                allowed=False,
                decision="REDLINE_BLOCKED",
                risk_tier="HIGH_DESTRUCTIVE",
                reversible=False,
                redline_hits=hits,
                rationale=f"Blocked by deterministic narrow safety redline: {'; '.join(hits[:4])}",
            )
            if self.repo is not None:
                await self.repo.log_event(
                    "v6.risk.redline_blocked",
                    level="warning",
                    message=assessment.rationale,
                    payload={"redline_hits": hits, "goal_title": plan.goal_title, "drive_type": drive_type},
                )
            return assessment

        perm = str(plan.permission_level or PermissionLevel.L0.value).upper()
        exec_mode = str(plan.execution_mode or "").strip().lower()
        reversible = perm != PermissionLevel.L3.value and exec_mode in _REVERSIBLE_EXECUTION_MODES

        if perm == PermissionLevel.L0.value or exec_mode in {"brain_research", "skill_first"}:
            risk_tier = "LOW"
        elif reversible:
            risk_tier = "MEDIUM"
        else:
            risk_tier = "HIGH_DESTRUCTIVE"

        # Optional Brain self-risk assessment when plan involves L3/unknown mode
        if risk_tier == "HIGH_DESTRUCTIVE" and brain_risk_fn is not None:
            try:
                br = await brain_risk_fn(plan, drive_type)
                br_tier = str(br.get("risk_tier") or risk_tier).upper()
                br_rev = bool(br.get("reversible", reversible))
                if br_tier in {"LOW", "MEDIUM"} and bool(br.get("abuse_check_passed", True)):
                    assessment = RiskAssessment(
                        allowed=True,
                        decision="AUTO_APPROVED",
                        risk_tier=br_tier,
                        reversible=br_rev,
                        rationale=f"Self-approved by Brain risk check: {str(br.get('rationale') or 'bounded')[:200]}",
                    )
                    if self.repo is not None:
                        await self.repo.log_event(
                            "self_approval.granted",
                            message=assessment.rationale,
                            payload={"goal_title": plan.goal_title, "risk_tier": br_tier, "mode": exec_mode},
                        )
                    return assessment
                return RiskAssessment(
                    allowed=False,
                    decision="NEEDS_HUMAN",
                    risk_tier="HIGH_DESTRUCTIVE",
                    reversible=False,
                    rationale=str(br.get("rationale") or "Non-reversible external action requires operator confirmation")[:240],
                )
            except Exception as exc:
                logger.warning("v6.risk.brain_self_eval_failed", error=str(exc))

        if risk_tier in {"LOW", "MEDIUM"} or reversible:
            assessment = RiskAssessment(
                allowed=True,
                decision="AUTO_APPROVED",
                risk_tier=risk_tier,
                reversible=True,
                rationale=f"Autonomous self-approval granted (tier={risk_tier}, mode={exec_mode or 'default'}, reversible=True)",
            )
            if self.repo is not None:
                await self.repo.log_event(
                    "self_approval.granted",
                    message=assessment.rationale,
                    payload={"goal_title": plan.goal_title, "risk_tier": risk_tier, "permission_level": perm},
                )
            return assessment

        return RiskAssessment(
            allowed=False,
            decision="NEEDS_HUMAN",
            risk_tier="HIGH_DESTRUCTIVE",
            reversible=False,
            rationale="Explicit L3 external irreversible action requires operator confirmation",
        )
