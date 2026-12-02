"""AOC V6.0 M2: Derived Strategic Goals Layer & Strict 3-Level Hierarchy.

Enforces the bounded hierarchy:
    L0 Base Drives (survival | reproduction | curiosity)
      -> L1 Derived Strategic Goals (<= max_active, 5 categories, no self-nesting)
        -> L2 Phase Milestones (<= 5 per strategic goal, JSONB)
          -> L3 Single-Cycle ActiveGoals (`strategic_goal_key`, `priority_tier`)
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from app.core.enums import DriveType
from app.observability.logging import get_logger
from app.perception.interfaces import utcnow
from app.storage.repository import StateRepository

logger = get_logger("aoc.cognition.strategic_goals")

L0_DRIVES: frozenset[str] = frozenset(
    {DriveType.SURVIVAL.value, DriveType.REPRODUCTION.value, DriveType.CURIOSITY.value}
)
STRATEGIC_CATEGORIES: frozenset[str] = frozenset(
    {
        "resource_margin",
        "capability_leverage",
        "verifiable_reputation",
        "knowledge_map",
        "resilience",
    }
)
_CATEGORY_ALIASES: dict[str, str] = {
    "reliability": "resilience",
    "stability": "resilience",
    "robustness": "resilience",
    "fault_tolerance": "resilience",
    "efficiency": "resource_margin",
    "cost": "resource_margin",
    "performance": "resource_margin",
    "capability": "capability_leverage",
    "skills": "capability_leverage",
    "self_evolution": "capability_leverage",
    "evolution": "capability_leverage",
    "reputation": "verifiable_reputation",
    "trust": "verifiable_reputation",
    "knowledge": "knowledge_map",
    "research": "knowledge_map",
    "curiosity": "knowledge_map",
}
STRATEGIC_STATUSES: frozenset[str] = frozenset({"PROPOSED", "ACTIVE", "PAUSED", "ACHIEVED", "PRUNED"})

_ASCII_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _title_tokens(text: str) -> set[str]:
    low = str(text or "").lower()
    tokens = set(_ASCII_RE.findall(low))
    for seg in _CJK_SEQ_RE.findall(low):
        for i in range(len(seg) - 1):
            tokens.add(seg[i : i + 2])
    return tokens


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return float(len(a & b)) / float(len(a | b))


class StrategicGoalCandidate(BaseModel):
    """Structured proposal for creating one L1 derived strategic goal."""

    title: str
    category: str = "capability_leverage"
    parent_drive: str = DriveType.REPRODUCTION.value
    secondary_drive: str | None = None
    description: str = ""
    milestones: list[dict[str, Any] | str] = Field(default_factory=list)
    success_metrics: dict[str, Any] = Field(default_factory=dict)
    parent_strategic_goal_key: str | None = None  # rejected if set (enforces strict <= 3 layers)


class StrategicGoalManager:
    """Manages L1 derived strategic goals and L2 milestones backed by `strategic_goals`."""

    def __init__(
        self,
        *,
        repo: StateRepository,
        max_active: int = 4,
        prune_replace_threshold: float = 0.35,
    ) -> None:
        self.repo = repo
        self.max_active = max(1, min(8, int(max_active)))
        self.prune_replace_threshold = max(0.10, min(0.60, float(prune_replace_threshold)))

    @staticmethod
    def _normalize_milestones(raw_milestones: list[dict[str, Any]] | list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, item in enumerate((raw_milestones or [])[:5], start=1):
            if isinstance(item, dict):
                title = str(item.get("title") or item.get("name") or f"Milestone {idx}").strip()[:160]
                mkey = str(item.get("milestone_key") or item.get("key") or f"m{idx}").strip()[:48]
                hint = str(item.get("success_hint") or item.get("criteria") or "").strip()[:240]
                status = str(item.get("status") or "open").strip().lower()
                if status not in {"open", "in_progress", "done"}:
                    status = "open"
                out.append({"milestone_key": mkey, "title": title, "success_hint": hint, "status": status})
            elif isinstance(item, str) and item.strip():
                out.append(
                    {
                        "milestone_key": f"m{idx}",
                        "title": item.strip()[:160],
                        "success_hint": "",
                        "status": "open",
                    }
                )
        if not out:
            out.append(
                {
                    "milestone_key": "m1",
                    "title": "Establish baseline measurement and deliver first verified improvement",
                    "success_hint": "Measurable metric improvement verified across completed executions",
                    "status": "open",
                }
            )
        return out

    async def propose_or_activate(
        self,
        candidate: StrategicGoalCandidate | dict[str, Any],
        *,
        baseline_metrics: dict[str, Any] | None = None,
        origin: str = "meta_reflection",
        allow_replace_lowest: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cand = candidate if isinstance(candidate, StrategicGoalCandidate) else StrategicGoalCandidate.model_validate(candidate)
        cur_now = _ensure_utc(now or utcnow())

        if cand.parent_strategic_goal_key:
            raise ValueError("Nested strategic goals are forbidden (strict max depth: Drive -> StrategicGoal -> Milestone -> ActiveGoal)")

        p_drive = str(cand.parent_drive or "").strip().lower()
        if p_drive not in L0_DRIVES:
            raise ValueError(f"Invalid parent_drive '{cand.parent_drive}'; expected one of {sorted(L0_DRIVES)}")

        cat = str(cand.category or "").strip().lower()
        cat = _CATEGORY_ALIASES.get(cat, cat)
        if cat not in STRATEGIC_CATEGORIES:
            raise ValueError(f"Invalid category '{cand.category}'; expected one of {sorted(STRATEGIC_CATEGORIES)}")

        sec_drive = str(cand.secondary_drive).strip().lower() if cand.secondary_drive else None
        if sec_drive is not None and sec_drive not in L0_DRIVES:
            sec_drive = None
        if sec_drive == p_drive:
            sec_drive = None

        clean_title = str(cand.title or "").strip()[:200]
        if not clean_title:
            raise ValueError("Strategic goal title cannot be empty")

        # Semantic / category deduplication against existing ACTIVE/PROPOSED strategic goals
        existing = await self.repo.list_strategic_goals(statuses=("ACTIVE", "PROPOSED"), limit=40)
        new_toks = _title_tokens(clean_title)
        for ex in existing:
            if (
                ex.get("category") == cat
                and ex.get("parent_drive") == p_drive
                and _jaccard(new_toks, _title_tokens(str(ex.get("title") or ""))) >= 0.45
            ):
                return {
                    "created": False,
                    "deduplicated": True,
                    "reason": "duplicate_strategic_goal",
                    "matched_goal_key": ex["goal_key"],
                    "matched_title": ex["title"],
                }

        active_goals = [g for g in existing if g.get("status") == "ACTIVE"]
        if len(active_goals) >= self.max_active:
            if not allow_replace_lowest:
                return {
                    "created": False,
                    "reason": "max_active_reached",
                    "max_active": self.max_active,
                    "active_count": len(active_goals),
                }
            lowest = min(active_goals, key=lambda g: (float(g.get("value_score", 0.5)), str(g.get("created_at") or "")))
            if float(lowest.get("value_score", 0.5)) >= self.prune_replace_threshold:
                return {
                    "created": False,
                    "reason": "max_active_reached",
                    "max_active": self.max_active,
                    "lowest_value_score": float(lowest.get("value_score", 0.5)),
                }
            await self.repo.update_strategic_goal(
                lowest["goal_key"],
                status="PRUNED",
                prune_reason=f"Replaced by higher-priority strategic goal '{clean_title}'",
                updated_at=cur_now,
            )

        gkey = f"sg:{cat[:12]}_{uuid.uuid4().hex[:8]}"
        milestones = self._normalize_milestones(cand.milestones)
        base_m = dict(baseline_metrics or {})
        row = await self.repo.upsert_strategic_goal(
            gkey,
            parent_drive=p_drive,
            secondary_drive=sec_drive,
            category=cat,
            title=clean_title,
            description=str(cand.description or "").strip()[:1200],
            status="ACTIVE",
            milestones=milestones,
            success_metrics=dict(cand.success_metrics or {}),
            baseline_metrics=base_m,
            latest_metrics=dict(base_m),
            value_score=0.5,
            value_tier="NEUTRAL",
            priority_weight=1.0,
            origin=str(origin or "meta_reflection")[:48],
            created_at=cur_now,
            updated_at=cur_now,
        )
        await self.repo.log_event(
            "v6.strategic_goal.created",
            message=f"Activated strategic goal {gkey} ({p_drive}/{cat}): {clean_title}",
            payload={"goal_key": gkey, "parent_drive": p_drive, "category": cat, "origin": origin},
        )
        return {"created": True, "goal": row}

    async def list_active(self, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = await self.repo.list_strategic_goals(statuses=("ACTIVE",), limit=max(limit, 20))
        rows.sort(
            key=lambda g: (
                round(float(g.get("value_score", 0.5)) * float(g.get("priority_weight", 1.0)), 6),
                -int(g.get("cycles_invested") or 0),
                str(g.get("goal_key") or ""),
            ),
            reverse=True,
        )
        return rows[:limit]

    async def pick_next_goal_for_cycle(self, *, preferred_drive: str | None = None) -> dict[str, Any] | None:
        active = await self.list_active(limit=20)
        if not active:
            return None

        def _score(g: dict[str, Any]) -> tuple[float, int, str]:
            val = float(g.get("value_score", 0.5) or 0.5)
            wt = float(g.get("priority_weight", 1.0) or 1.0)
            bonus = 0.05 if preferred_drive and g.get("parent_drive") == preferred_drive else 0.0
            has_open_m = any(str(m.get("status", "open")) != "done" for m in (g.get("milestones") or []) if isinstance(m, dict))
            m_bonus = 0.02 if has_open_m else 0.0
            return (round(val * wt + bonus + m_bonus, 6), -int(g.get("cycles_invested") or 0), str(g.get("goal_key") or ""))

        return max(active, key=_score)

    async def record_task_outcome(
        self,
        goal_key: str,
        *,
        succeeded: bool,
        verified_ig: float | None = None,
        milestone_completed: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        row = await self.repo.get_strategic_goal(goal_key)
        if row is None:
            return None
        cur_now = _ensure_utc(now or utcnow())

        milestones = [dict(m) for m in (row.get("milestones") or []) if isinstance(m, dict)]
        if succeeded and milestones:
            if milestone_completed:
                for m in milestones:
                    if m.get("milestone_key") == milestone_completed:
                        m["status"] = "done"
                        break
            else:
                for m in milestones:
                    if str(m.get("status") or "open") != "done":
                        m["status"] = "done"
                        break

        new_status = row["status"]
        if milestones and all(str(m.get("status") or "") == "done" for m in milestones) and row["status"] == "ACTIVE":
            new_status = "ACHIEVED"

        cycles_inv = int(row.get("cycles_invested") or 0) + 1
        t_succ = int(row.get("tasks_succeeded") or 0) + (1 if succeeded else 0)
        t_fail = int(row.get("tasks_failed") or 0) + (0 if succeeded else 1)

        latest_m = dict(row.get("latest_metrics") or {})
        if verified_ig is not None:
            latest_m["last_verified_ig"] = round(float(verified_ig), 4)

        return await self.repo.update_strategic_goal(
            goal_key,
            status=new_status,
            milestones=milestones,
            cycles_invested=cycles_inv,
            tasks_succeeded=t_succ,
            tasks_failed=t_fail,
            latest_metrics=latest_m,
            last_progressed_at=cur_now,
            updated_at=cur_now,
        )

    async def set_status(
        self,
        goal_key: str,
        status: str,
        *,
        reason: str = "",
        priority_weight: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        norm_st = str(status or "").strip().upper()
        if norm_st not in STRATEGIC_STATUSES:
            raise ValueError(f"Invalid strategic goal status: {status}")
        cur_now = _ensure_utc(now or utcnow())
        updates: dict[str, Any] = {"status": norm_st, "updated_at": cur_now}
        if reason:
            updates["prune_reason"] = str(reason)[:500]
        if priority_weight is not None:
            updates["priority_weight"] = max(0.1, min(2.0, float(priority_weight)))
        return await self.repo.update_strategic_goal(goal_key, **updates)

    async def build_context_for_brain(self, *, limit: int = 4) -> list[dict[str, Any]]:
        active = await self.list_active(limit=limit)
        out: list[dict[str, Any]] = []
        for g in active:
            ms = [m for m in (g.get("milestones") or []) if isinstance(m, dict)]
            done_cnt = sum(1 for m in ms if m.get("status") == "done")
            next_m = next((m for m in ms if m.get("status") != "done"), None)
            out.append(
                {
                    "goal_key": g["goal_key"],
                    "title": g["title"],
                    "category": g["category"],
                    "parent_drive": g["parent_drive"],
                    "value_score": round(float(g.get("value_score", 0.5)), 3),
                    "value_tier": g.get("value_tier", "NEUTRAL"),
                    "progress": f"{done_cnt}/{len(ms)}",
                    "next_milestone": (
                        {"milestone_key": next_m.get("milestone_key"), "title": next_m.get("title")}
                        if next_m
                        else None
                    ),
                }
            )
        return out
