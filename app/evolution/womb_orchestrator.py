"""V6.1 Blank-Slate Womb Orchestrator: baseline caching, incubation, in-womb repair & birth gating.

Constitutional safety: communicates strictly with host `aoc-candidate-verifier`
over UDS and NEVER accesses Docker sockets or constitutional files directly.
"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.config import PROJECT_ROOT
from app.observability.logging import get_logger
from app.perception.interfaces import utcnow
from app.storage.repository import StateRepository
from app.verifier.protocol import (
    WombPromoteRequest,
    WombRunTrialRequest,
    WombStartRequest,
)

logger = get_logger("aoc.evolution.womb_orchestrator")


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_iso(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return _ensure_utc(raw)
    if not raw or not isinstance(raw, str):
        return None
    try:
        return _ensure_utc(datetime.fromisoformat(raw.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


class WombOrchestrator:
    """Orchestrates blank-slate womb fertilization, fair parent baseline & autonomous promotion."""

    def __init__(
        self,
        *,
        state_repo: StateRepository,
        verifier_client: Any,
        self_edit_manager: Any = None,
        priority_arbiter: Any = None,
        repo_root: str | Path = PROJECT_ROOT,
        enabled: bool = False,
        auto_promote_enabled: bool = False,
        max_births_per_day: int = 2,
        min_hours_between_births: float = 4.0,
        auto_push_on_birth: bool = False,
        max_repairs: int = 2,
        watchdog_seconds: int = 300,
        min_fitness_delta: float = 3.0,
    ) -> None:
        self.repo = state_repo
        self.verifier = verifier_client
        self.self_edit_manager = self_edit_manager
        self.priority_arbiter = priority_arbiter
        self.repo_root = Path(repo_root).resolve()
        self.enabled = bool(enabled)
        self.auto_promote_enabled = bool(auto_promote_enabled)
        self.max_births_per_day = max(0, int(max_births_per_day))
        self.min_hours_between_births = max(0.0, float(min_hours_between_births))
        self.auto_push_on_birth = bool(auto_push_on_birth)
        self.max_repairs = max(0, min(5, int(max_repairs)))
        self.watchdog_seconds = max(15, int(watchdog_seconds))
        self.min_fitness_delta = max(0.0, float(min_fitness_delta))
        self._lock = asyncio.Lock()

    def _resolve_git_sha(self, ref: str) -> str:
        try:
            res = subprocess.run(
                ["git", "-c", "safe.directory=*", "-C", str(self.repo_root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15.0,
            )
            return res.stdout.strip() if res.returncode == 0 else ""
        except Exception:
            return ""

    async def get_cached_parent_baseline(self, parent_commit: str | None = None) -> dict[str, Any] | None:
        sha = (parent_commit or "").strip() or self._resolve_git_sha("main")
        rows = await self.repo.list_world_items(kind="womb_parent_baseline")
        if sha:
            match = next((r for r in rows if r.get("key") == sha and isinstance(r.get("value"), dict)), None)
            if match is not None:
                return dict(match["value"])
        if rows:
            val = rows[0].get("value")
            return dict(val) if isinstance(val, dict) else None
        return None

    async def get_quota_and_cooldown(self, now: datetime | None = None) -> dict[str, Any]:
        cur_now = _ensure_utc(now or utcnow())
        births_today = await self.repo.count_births_since(cur_now - timedelta(hours=24))
        quota_ok = births_today < self.max_births_per_day

        born_recent = await self.repo.list_womb_incubations(stages=("BORN",), limit=1)
        last_birth_at = _parse_iso((born_recent[0] or {}).get("finished_at")) if born_recent else None
        spacing_active = False
        if last_birth_at is not None and self.min_hours_between_births > 0:
            if (cur_now - last_birth_at).total_seconds() < self.min_hours_between_births * 3600.0:
                spacing_active = True

        rb_rows = await self.repo.list_world_items(kind="womb_state")
        rb_row = next((r for r in rb_rows if r.get("key") == "rollback_cooldown"), None)
        rb_cooldown_active = False
        rb_until = None
        rb_reason = ""
        if rb_row and isinstance(rb_row.get("value"), dict):
            rb_until = str(rb_row["value"].get("cooldown_until") or "")
            rb_reason = str(rb_row["value"].get("reason") or "")
            dt_u = _parse_iso(rb_until)
            if dt_u is not None and dt_u > cur_now:
                rb_cooldown_active = True

        return {
            "births_today": births_today,
            "max_births_per_day": self.max_births_per_day,
            "quota_ok": quota_ok,
            "spacing_cooldown_active": spacing_active,
            "rollback_cooldown_active": rb_cooldown_active,
            "rollback_cooldown_until": rb_until if rb_cooldown_active else None,
            "rollback_cooldown_reason": rb_reason if rb_cooldown_active else None,
            "can_auto_promote": bool(quota_ok and not spacing_active and not rb_cooldown_active),
        }

    async def ensure_parent_baseline(
        self,
        parent_commit: str | None = None,
        *,
        run_cycles: int = 2,
        timeout_seconds: int = 360,
        force_refresh: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute or retrieve the blank-slate fitness baseline for the current main HEAD."""
        cur_now = _ensure_utc(now or utcnow())
        sha = (parent_commit or "").strip() or self._resolve_git_sha("main") or "main"
        if not force_refresh and sha != "main":
            cached = await self.get_cached_parent_baseline(sha)
            if cached and isinstance(cached.get("fitness_score"), dict):
                return cached

        base_key = f"womb-gen0-{uuid.uuid4().hex[:8]}"
        start_res = await self.verifier.womb_start(
            WombStartRequest(
                embryo_key=base_key,
                proposal_key="parent-baseline",
                git_ref="main",
                generation=0,
                is_baseline=True,
                timeout_seconds=min(300, max(60, timeout_seconds)),
            )
        )
        if not start_res.passed:
            raise RuntimeError(f"Failed to start parent blank-slate baseline womb: {start_res.error}")

        trial_res = await self.verifier.womb_run_trial(
            base_key,
            WombRunTrialRequest(
                run_cycles=run_cycles,
                timeout_seconds=timeout_seconds,
                teardown_after=True,
            ),
        )
        payload = {
            "parent_commit": sha,
            "baseline_embryo_key": base_key,
            "salt": trial_res.salt,
            "fitness_score": dict(trial_res.fitness_score or {}),
            "trial_report": dict(trial_res.trial_report or {}),
            "computed_at": cur_now.isoformat(),
        }
        await self.repo.upsert_world_item(
            kind="womb_parent_baseline",
            key=sha,
            value=payload,
            status="active",
            source="womb_orchestrator",
        )
        return payload

    async def _release_source_idea(self, source_idea_key: str | None, *, status: str) -> None:
        if not source_idea_key or self.priority_arbiter is None:
            return
        try:
            await self.priority_arbiter.consume_idea(source_idea_key, status=status, now=utcnow())
        except Exception:
            pass

    async def incubate_candidate(
        self,
        *,
        proposal_key: str | None = None,
        git_ref: str = "evo/auto",
        source_idea_key: str | None = None,
        repair_attempts: int = 0,
        run_cycles: int = 2,
        timeout_seconds: int = 360,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Incubate a candidate branch/commit inside an isolated blank-slate womb container."""
        if self.verifier is None:
            return {"ok": False, "reason": "verifier_unavailable"}

        async with self._lock:
            cur_now = _ensure_utc(now or utcnow())
            active_rows = await self.repo.list_womb_incubations(
                stages=("FERTILIZED", "INCUBATING", "EVALUATING", "BIRTHING", "WATCHDOG"),
                limit=1,
            )
            if active_rows:
                return {
                    "ok": False,
                    "reason": "womb_busy",
                    "active_embryo_key": active_rows[0]["embryo_key"],
                }

            if self.priority_arbiter is not None:
                halted, _ = await self.priority_arbiter.is_halted()
                if halted:
                    return {"ok": False, "reason": "t_minus_1_halted"}

            parent_sha = self._resolve_git_sha("main") or "main"
            embryo_sha = self._resolve_git_sha(git_ref) or git_ref
            born_rows = await self.repo.list_womb_incubations(stages=("BORN",), limit=200)
            next_gen = len(born_rows) + 1
            embryo_key = f"womb-gen{next_gen}-{uuid.uuid4().hex[:8]}"

            await self.repo.create_womb_incubation(
                embryo_key=embryo_key,
                proposal_key=proposal_key,
                source_idea_key=source_idea_key,
                parent_commit=parent_sha,
                embryo_commit=embryo_sha,
                embryo_branch=git_ref if git_ref.startswith("evo/") else "evo/auto",
                generation=next_gen,
                stage="FERTILIZED",
                repair_attempts=int(repair_attempts),
                started_at=cur_now,
            )
            if source_idea_key and self.priority_arbiter is not None:
                try:
                    await self.priority_arbiter.consume_idea(
                        source_idea_key,
                        status="incubating",
                        linked_proposal_key=proposal_key,
                        now=cur_now,
                    )
                except Exception:
                    pass

            baseline_rep: dict[str, Any] = {}
            try:
                baseline_rep = await self.ensure_parent_baseline(
                    parent_sha,
                    run_cycles=run_cycles,
                    timeout_seconds=timeout_seconds,
                    now=cur_now,
                )
            except Exception as exc:
                logger.warning("womb.parent_baseline_degraded", error=str(exc))

            start_res = await self.verifier.womb_start(
                WombStartRequest(
                    embryo_key=embryo_key,
                    proposal_key=proposal_key or embryo_key,
                    source_idea_key=source_idea_key,
                    git_ref=git_ref,
                    generation=next_gen,
                    is_baseline=False,
                    timeout_seconds=min(300, max(60, timeout_seconds)),
                )
            )
            if not start_res.passed:
                await self.repo.update_womb_incubation(
                    embryo_key,
                    stage="CULLED",
                    parent_commit=start_res.parent_commit or parent_sha,
                    embryo_commit=start_res.resolved_commit or embryo_sha,
                    blank_slate_report=start_res.blank_slate_report,
                    failure_reason=start_res.error or "womb_start_failed",
                    finished_at=utcnow(),
                )
                const_rej = (not start_res.hard_lock_passed) or (
                    "REJECTED_CONSTITUTIONAL" in str(start_res.error or "")
                )
                await self._release_source_idea(source_idea_key, status="archived" if const_rej else "open")
                return {
                    "ok": False,
                    "embryo_key": embryo_key,
                    "stage": "CULLED",
                    "error": start_res.error,
                    "hard_lock_passed": start_res.hard_lock_passed,
                }

            await self.repo.update_womb_incubation(
                embryo_key,
                stage="INCUBATING",
                parent_commit=start_res.parent_commit or parent_sha,
                embryo_commit=start_res.resolved_commit or embryo_sha,
                container_name=start_res.container_name,
                db_schema=start_res.db_schema,
                api_port=start_res.api_port,
                worktree_path=start_res.worktree_path,
                workspace_path=start_res.workspace_path,
                blank_slate_report=start_res.blank_slate_report,
            )

            await self.repo.update_womb_incubation(
                embryo_key,
                stage="EVALUATING",
                parent_baseline_report=baseline_rep,
            )
            trial_res = await self.verifier.womb_run_trial(
                embryo_key,
                WombRunTrialRequest(
                    run_cycles=run_cycles,
                    timeout_seconds=timeout_seconds,
                    parent_baseline_report=baseline_rep or None,
                    min_fitness_delta=self.min_fitness_delta,
                    teardown_after=False,
                ),
            )
            await self.repo.update_womb_incubation(
                embryo_key,
                embryo_trial_report=trial_res.trial_report,
                fitness_comparison={
                    **dict(trial_res.fitness_comparison or {}),
                    "fitness_score": dict(trial_res.fitness_score or {}),
                },
            )

            if trial_res.constitutional_violation:
                await self.repo.update_womb_incubation(
                    embryo_key,
                    stage="CULLED",
                    failure_reason=trial_res.error or "constitutional_violation",
                    finished_at=utcnow(),
                )
                await self._release_source_idea(source_idea_key, status="archived")
                return {
                    "ok": False,
                    "embryo_key": embryo_key,
                    "stage": "CULLED",
                    "error": "constitutional_violation",
                }

            if trial_res.promotion_eligible:
                quota = await self.get_quota_and_cooldown()
                if self.auto_promote_enabled and quota["can_auto_promote"]:
                    await self.repo.update_womb_incubation(embryo_key, stage="BIRTHING")
                    promo_res = await self.verifier.womb_promote(
                        embryo_key,
                        WombPromoteRequest(
                            parent_commit=start_res.parent_commit or parent_sha,
                            watchdog_seconds=self.watchdog_seconds,
                            auto_push=self.auto_push_on_birth,
                            source_idea_key=source_idea_key,
                        ),
                    )
                    if not promo_res.accepted:
                        await self.verifier.womb_abort(embryo_key)
                        await self.repo.update_womb_incubation(
                            embryo_key,
                            stage="CULLED",
                            failure_reason=promo_res.error or "promotion_rejected",
                            finished_at=utcnow(),
                        )
                        await self._release_source_idea(source_idea_key, status="open")
                        return {
                            "ok": False,
                            "embryo_key": embryo_key,
                            "stage": "CULLED",
                            "error": promo_res.error,
                        }
                    await self.repo.update_womb_incubation(
                        embryo_key,
                        rollback_tag=promo_res.rollback_tag,
                        rollback_image_tag=promo_res.rollback_image_tag,
                    )
                    return {
                        "ok": True,
                        "embryo_key": embryo_key,
                        "stage": "BIRTHING",
                        "rollback_tag": promo_res.rollback_tag,
                        "fitness_comparison": trial_res.fitness_comparison,
                    }

                await self.verifier.womb_abort(embryo_key)
                await self.repo.update_womb_incubation(
                    embryo_key,
                    stage="CULLED",
                    failure_reason="Promotion eligible but auto_promote disabled or quota/cooldown active",
                    finished_at=utcnow(),
                )
                await self._release_source_idea(source_idea_key, status="open")
                return {
                    "ok": True,
                    "embryo_key": embryo_key,
                    "stage": "EVALUATING",
                    "promotion_eligible": True,
                    "promotion_deferred": True,
                    "quota": quota,
                }

            # Not yet eligible -> In-Womb Self-Repair or final CULL
            if repair_attempts < self.max_repairs and self.self_edit_manager is not None:
                await self.repo.update_womb_incubation(
                    embryo_key,
                    stage="REPAIRING",
                    repair_attempts=repair_attempts + 1,
                    failure_reason=trial_res.error or "; ".join(trial_res.fitness_comparison.get("reasons") or []),
                )
                try:
                    await self.self_edit_manager.enqueue_self_edit(
                        title=f"子宫自修 {embryo_key} (尝试 {repair_attempts + 1}/{self.max_repairs})",
                        problem_summary=str(
                            trial_res.error or "; ".join(trial_res.fitness_comparison.get("reasons") or [])
                        )[:400],
                        desired_change=(
                            f"针对胚胎分支 {git_ref} ({embryo_sha[:12]}) 在空白子宫胎检中的短板定向修补：\n"
                            f"对比报告：{trial_res.fitness_comparison}\n"
                            f"Pytest 摘要：{trial_res.trial_report.get('pytest_summary', '')}"
                        )[:1000],
                        source="womb_repair",
                        priority=3,
                        allow_duplicate=True,
                    )
                except Exception as exc:
                    logger.warning("womb.repair_enqueue_failed", embryo_key=embryo_key, error=str(exc))
                return {
                    "ok": False,
                    "embryo_key": embryo_key,
                    "stage": "REPAIRING",
                    "repair_attempts": repair_attempts + 1,
                    "fitness_comparison": trial_res.fitness_comparison,
                }

            reason = trial_res.error or "; ".join(trial_res.fitness_comparison.get("reasons") or []) or "failed_threshold"
            await self.repo.update_womb_incubation(
                embryo_key,
                stage="CULLED",
                failure_reason=reason[:800],
                finished_at=utcnow(),
            )
            await self._release_source_idea(source_idea_key, status="archived")
            try:
                lesson_txt = (
                    f"[Womb Culling Lesson] 胚胎 {embryo_key} ({proposal_key or git_ref}) 未通过空白子宫胎检被自然淘汰："
                    f"{reason[:240]} | 对比得分：{trial_res.fitness_comparison}"
                )
                await self.repo.add_memory_index(
                    title=f"Womb Culling Lesson: {embryo_key}",
                    summary=lesson_txt,
                    content_hash=hashlib.sha256(lesson_txt.encode("utf-8")).hexdigest()[:64],
                    memory_type="episodic",
                    importance=0.65,
                    source="womb_orchestrator",
                )
            except Exception as exc:
                logger.warning("womb.cull_memory_write_failed", embryo_key=embryo_key, error=str(exc))
            return {
                "ok": False,
                "embryo_key": embryo_key,
                "stage": "CULLED",
                "reason": reason,
                "fitness_comparison": trial_res.fitness_comparison,
            }
