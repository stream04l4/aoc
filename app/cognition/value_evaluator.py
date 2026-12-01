"""AOC V6.0 M3: Deterministic Value Evaluator (Credit Assignment) for Derived Strategic Goals.

NEVER uses LLM self-grading or flattery metrics. Evaluates every active strategic goal
purely from real drive-metric deltas, hard task outcomes, verified Information Gain,
skill reuse, and execution efficiency; up-weights proven goals (HIGH_VALUE) and
automatically prunes non-performing goals (PRUNED) to prevent goal drift.
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.core.enums import DriveType, GoalStatus
from app.drives.interfaces import clamp01
from app.observability.logging import get_logger
from app.perception.interfaces import utcnow
from app.storage.models import DriveStateRow
from app.storage.repository import StateRepository

logger = get_logger("aoc.cognition.value_evaluator")


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _num(d: dict[str, Any], key: str) -> float | None:
    raw = d.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


class StrategicValueEvaluator:
    """Deterministic post-hoc credit assignment & pruning for derived strategic goals."""

    def __init__(
        self,
        *,
        repo: StateRepository,
        high_value_threshold: float = 0.70,
        prune_threshold: float = 0.30,
    ) -> None:
        self.repo = repo
        self.high_value_threshold = max(0.55, min(0.95, float(high_value_threshold)))
        self.prune_threshold = max(0.10, min(0.45, float(prune_threshold)))

    @staticmethod
    def compute_drive_improvement(
        parent_drive: str,
        baseline_metrics: dict[str, Any],
        current_metrics: dict[str, Any],
    ) -> float:
        """Compute normalized real improvement [0, 1] for `parent_drive` (0.5 = neutral)."""
        deltas: list[float] = []

        def _add_delta(key: str, *, higher_better: bool = True, scale: float = 2.0) -> None:
            b = _num(baseline_metrics, key)
            c = _num(current_metrics, key)
            if b is None or c is None:
                return
            diff = (c - b) if higher_better else (b - c)
            deltas.append(max(-0.5, min(0.5, diff * scale)))

        if parent_drive == DriveType.SURVIVAL.value:
            _add_delta("survival_satisfaction", higher_better=True, scale=2.0)
            _add_delta("goal_failure_rate", higher_better=False, scale=2.0)
            _add_delta("attempt_timeout_rate", higher_better=False, scale=2.5)
            _add_delta("disk_free_ratio", higher_better=True, scale=2.0)
        elif parent_drive == DriveType.REPRODUCTION.value:
            _add_delta("reproduction_satisfaction", higher_better=True, scale=2.0)
            _add_delta("skill_reuse_ratio", higher_better=True, scale=2.0)
            _add_delta("execution_reliability", higher_better=True, scale=2.0)
            _add_delta("candidate_verify_pass_rate", higher_better=True, scale=2.0)
            _add_delta("goal_failure_rate", higher_better=False, scale=1.5)
        else:  # curiosity
            _add_delta("curiosity_satisfaction", higher_better=True, scale=1.5)
            _add_delta("avg_verified_ig", higher_better=True, scale=2.5)
            _add_delta("topic_diversity", higher_better=True, scale=2.0)
            _add_delta("goal_success_rate", higher_better=True, scale=1.5)

        if not deltas:
            return 0.5
        avg_delta = sum(deltas) / float(len(deltas))
        return clamp01(0.5 + avg_delta)

    @staticmethod
    def compute_hard_output_score(goal_row: dict[str, Any], linked_goals: list[dict[str, Any]]) -> float:
        """Deterministic completion, verified IG & milestone progress score in [0, 1]."""
        terminal = [
            g for g in linked_goals if g.get("status") in {GoalStatus.ACHIEVED.value, GoalStatus.FAILED.value, GoalStatus.ABANDONED.value}
        ]
        if terminal:
            achieved = sum(1 for g in terminal if g.get("status") == GoalStatus.ACHIEVED.value)
            ach_ratio = achieved / float(len(terminal))
        else:
            t_succ = int(goal_row.get("tasks_succeeded") or 0)
            t_fail = int(goal_row.get("tasks_failed") or 0)
            ach_ratio = (t_succ / float(t_succ + t_fail)) if (t_succ + t_fail) > 0 else 0.5

        igs = [float(g["verified_ig"]) for g in linked_goals if g.get("verified_ig") is not None]
        avg_ig = clamp01(sum(igs) / float(len(igs))) if igs else None

        milestones = [m for m in (goal_row.get("milestones") or []) if isinstance(m, dict)]
        done_m = sum(1 for m in milestones if m.get("status") == "done")
        m_ratio = (done_m / float(len(milestones))) if milestones else 0.0

        if avg_ig is not None:
            return clamp01(0.55 * ach_ratio + 0.25 * avg_ig + 0.20 * m_ratio)
        return clamp01(0.75 * ach_ratio + 0.25 * m_ratio)

    @staticmethod
    def compute_efficiency_score(goal_row: dict[str, Any], linked_goals: list[dict[str, Any]]) -> float:
        """Reward genuine progress without excessive failed retries or wasted cycles."""
        t_succ = int(goal_row.get("tasks_succeeded") or 0)
        t_fail = int(goal_row.get("tasks_failed") or 0)
        cycles = max(1, int(goal_row.get("cycles_invested") or (t_succ + t_fail) or 1))
        total = t_succ + t_fail
        if total == 0:
            return 0.5
        succ_ratio = t_succ / float(total)
        yield_ratio = min(1.0, total / float(cycles))
        rejected = sum(1 for g in linked_goals if g.get("status") in {GoalStatus.REJECTED.value, GoalStatus.ABANDONED.value})
        penalty = min(0.4, 0.1 * rejected)
        return clamp01(0.7 * succ_ratio + 0.3 * yield_ratio - penalty)

    async def evaluate_goal(
        self,
        goal_key: str,
        current_metrics: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        row = await self.repo.get_strategic_goal(goal_key)
        if row is None:
            return None
        cur_now = _ensure_utc(now or utcnow())
        linked = await self.repo.list_goals_for_strategic(goal_key, limit=30)

        drive_imp = self.compute_drive_improvement(
            str(row.get("parent_drive") or ""),
            dict(row.get("baseline_metrics") or {}),
            dict(current_metrics or {}),
        )
        hard_out = self.compute_hard_output_score(row, linked)
        eff = self.compute_efficiency_score(row, linked)

        r_score = clamp01(0.45 * drive_imp + 0.30 * hard_out + 0.25 * eff)
        v_old = float(row.get("value_score", 0.5) or 0.5)
        v_new = round(clamp01(0.65 * v_old + 0.35 * r_score), 4)

        total_tasks = int(row.get("tasks_succeeded") or 0) + int(row.get("tasks_failed") or 0)
        hist = [dict(h) for h in list(row.get("evaluation_history") or []) if isinstance(h, dict)]
        hist.append(
            {
                "at": cur_now.isoformat(),
                "r_score": round(r_score, 4),
                "value_score": v_new,
                "drive_imp": round(drive_imp, 4),
                "hard_output": round(hard_out, 4),
                "efficiency": round(eff, 4),
                "total_tasks": total_tasks,
            }
        )
        hist = hist[-12:]

        new_status = str(row.get("status") or "ACTIVE")
        value_tier = str(row.get("value_tier") or "NEUTRAL")
        priority_weight = float(row.get("priority_weight") or 1.0)
        prune_reason = row.get("prune_reason")
        pruned_now = False

        low_streak = len(hist) >= 2 and hist[-1]["r_score"] < 0.35 and hist[-2]["r_score"] < 0.35
        high_streak = len(hist) >= 2 and hist[-1]["value_score"] >= self.high_value_threshold and hist[-2]["value_score"] >= self.high_value_threshold

        if new_status == "ACTIVE" and total_tasks >= 4 and (v_new < self.prune_threshold or low_streak):
            new_status = "PRUNED"
            value_tier = "LOW_VALUE"
            priority_weight = 0.5
            pruned_now = True
            prune_reason = (
                f"Auto-pruned due to low deterministic ROI (value_score={v_new:.3f}, "
                f"R={r_score:.3f}, tasks={total_tasks})"
            )
        elif total_tasks >= 3 and high_streak:
            value_tier = "HIGH_VALUE"
            priority_weight = 1.35
        elif v_new < self.prune_threshold:
            value_tier = "LOW_VALUE"
            priority_weight = 0.75
        else:
            value_tier = "NEUTRAL"
            priority_weight = 1.0

        updated = await self.repo.update_strategic_goal(
            goal_key,
            status=new_status,
            value_score=v_new,
            value_tier=value_tier,
            priority_weight=priority_weight,
            prune_reason=prune_reason,
            latest_metrics=dict(current_metrics or row.get("latest_metrics") or {}),
            evaluation_history=hist,
            last_evaluated_at=cur_now,
            updated_at=cur_now,
        )

        if pruned_now:
            await self.repo.log_event(
                "v6.strategic_goal.pruned",
                level="warning",
                message=f"Pruned low-value strategic goal {goal_key} ({row.get('title')}): {prune_reason}",
                payload={"goal_key": goal_key, "value_score": v_new, "r_score": r_score, "total_tasks": total_tasks},
            )
            digest = hashlib.sha256(f"prune:{goal_key}:{cur_now.date().isoformat()}".encode("utf-8")).hexdigest()[:32]
            await self.repo.add_memory_index(
                memory_type="episodic",
                title=f"淘汰低价值衍生目标：{row.get('title')}",
                summary=str(prune_reason or ""),
                content_hash=digest,
                source="v6_value_evaluator",
                metadata={"goal_key": goal_key, "parent_drive": row.get("parent_drive"), "value_score": v_new},
            )

        return {
            "goal_key": goal_key,
            "r_score": round(r_score, 4),
            "value_score": v_new,
            "value_tier": value_tier,
            "status": new_status,
            "pruned": pruned_now,
            "goal": updated,
        }

    async def evaluate_all_active(
        self,
        current_metrics: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        active = await self.repo.list_strategic_goals(statuses=("ACTIVE",), limit=20)
        results: list[dict[str, Any]] = []
        pruned_cnt = 0
        high_cnt = 0
        for g in active:
            res = await self.evaluate_goal(g["goal_key"], current_metrics, now=now)
            if res is None:
                continue
            results.append(res)
            if res.get("pruned"):
                pruned_cnt += 1
            if res.get("value_tier") == "HIGH_VALUE":
                high_cnt += 1
        return {
            "evaluated": len(results),
            "pruned": pruned_cnt,
            "high_value": high_cnt,
            "results": results,
        }


async def collect_v6_metrics_snapshot(
    repo: StateRepository,
    *,
    organism_id: uuid.UUID | None = None,
    drives: dict[str, Any] | None = None,
    workspace_root: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a unified, deterministic baseline/current telemetry snapshot across all L0 drives."""
    cur_now = _ensure_utc(now or utcnow())
    out: dict[str, Any] = {"captured_at": cur_now.isoformat()}

    # 1. L0 drive satisfactions
    if isinstance(drives, dict) and drives:
        for dt in (DriveType.SURVIVAL.value, DriveType.REPRODUCTION.value, DriveType.CURIOSITY.value):
            st = drives.get(dt)
            if st is not None:
                val = st.get("satisfaction") if isinstance(st, dict) else getattr(st, "satisfaction", None)
                if val is not None:
                    out[f"{dt}_satisfaction"] = round(float(val), 4)
    else:
        try:
            if organism_id is not None:
                rows = await repo.load_drive_states(organism_id)
            else:
                async with repo.db.session() as s:
                    db_rows = (await s.execute(select(DriveStateRow))).scalars().all()
                rows = [{"drive_type": r.drive_type, "satisfaction": r.satisfaction} for r in db_rows]
            for r in rows:
                dt = str(r.get("drive_type") or "").strip().lower()
                if dt in {DriveType.SURVIVAL.value, DriveType.REPRODUCTION.value, DriveType.CURIOSITY.value}:
                    out[f"{dt}_satisfaction"] = round(float(r.get("satisfaction", 0.5)), 4)
        except Exception:
            pass

    # 2. Recent goals outcomes, verified IG & topic diversity
    try:
        goals = await repo.list_goals(limit=30)
        terminal = [
            g
            for g in goals
            if g.get("status")
            in {GoalStatus.ACHIEVED.value, GoalStatus.FAILED.value, GoalStatus.ABANDONED.value, GoalStatus.REJECTED.value}
        ]
        if terminal:
            succ = sum(1 for g in terminal if g.get("status") == GoalStatus.ACHIEVED.value)
            fail = sum(1 for g in terminal if g.get("status") in {GoalStatus.FAILED.value, GoalStatus.REJECTED.value})
            out["goal_success_rate"] = round(succ / float(len(terminal)), 4)
            out["goal_failure_rate"] = round(fail / float(len(terminal)), 4)
        igs = [float(g["verified_ig"]) for g in goals if g.get("verified_ig") is not None]
        if igs:
            out["avg_verified_ig"] = round(clamp01(sum(igs) / float(len(igs))), 4)
        if goals:
            distinct_topics = {
                str(g.get("related_key") or g.get("title") or "")[:36].strip().lower()
                for g in goals
                if str(g.get("related_key") or g.get("title") or "").strip()
            }
            out["topic_diversity"] = round(clamp01(len(distinct_topics) / float(min(len(goals), 12))), 4)
    except Exception:
        pass

    # 3. Recent executions reliability & timeout ratio
    try:
        execs = await repo.list_executions(limit=30)
        term_e = [e for e in execs if e.get("status") in {"SUCCEEDED", "FAILED", "TIMEOUT", "CANCELLED"}]
        if term_e:
            ok_cnt = sum(1 for e in term_e if e.get("status") == "SUCCEEDED")
            to_cnt = sum(1 for e in term_e if e.get("status") == "TIMEOUT")
            out["execution_reliability"] = round(ok_cnt / float(len(term_e)), 4)
            out["attempt_timeout_rate"] = round(to_cnt / float(len(term_e)), 4)
    except Exception:
        pass

    # 4. Validated skill reuse ratio
    try:
        val_skills = await repo.list_skills(status="VALIDATED", limit=200)
        if val_skills:
            reused = sum(1 for sk in val_skills if int(sk.get("reuse_count") or 0) > 0)
            out["skill_reuse_ratio"] = round(reused / float(len(val_skills)), 4)
    except Exception:
        pass

    # 5. Host workspace disk free ratio
    if workspace_root:
        try:
            ws_p = Path(workspace_root)
            if ws_p.exists():
                du = shutil.disk_usage(str(ws_p))
                if du.total > 0:
                    out["disk_free_ratio"] = round(du.free / float(du.total), 4)
        except OSError:
            pass

    return out
