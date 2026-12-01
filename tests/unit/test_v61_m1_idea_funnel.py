"""V6.1 M1 tests: Unified Idea Funnel, Jaccard dedup, recurrence promotion, T2 self-evo quota & producers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.cognition.interfaces import MetaReflectionOutput
from app.cognition.meta_reflection import MetaReflectionManager
from app.cognition.priority_arbiter import PRIORITY_T2, GoalPriorityArbiter
from app.cognition.strategic_goals import StrategicGoalManager
from app.core.enums import NO_DRIVE, DriveType
from app.drives.interfaces import DriveDecision, DriveState
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def _drive_states() -> dict[str, DriveState]:
    now = datetime.now(timezone.utc)
    return {
        DriveType.SURVIVAL.value: DriveState(
            drive_type=DriveType.SURVIVAL.value, satisfaction=0.90, deficit=0.10, urgency=0.20, confidence=1.0, updated_at=now
        ),
        DriveType.REPRODUCTION.value: DriveState(
            drive_type=DriveType.REPRODUCTION.value, satisfaction=0.70, deficit=0.30, urgency=0.30, confidence=1.0, updated_at=now
        ),
        DriveType.CURIOSITY.value: DriveState(
            drive_type=DriveType.CURIOSITY.value, satisfaction=0.55, deficit=0.45, urgency=0.55, confidence=1.0, updated_at=now
        ),
    }


@pytest.mark.asyncio
async def test_v61_m1_idea_dedup_capacity_promotion_and_self_evolution_quota(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v61_m1.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        arb = GoalPriorityArbiter(repo=repo)
        sg_mgr = StrategicGoalManager(repo=repo, max_active=4)
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

        # 1. Enqueue self_evolution vs curiosity idea -> focus_weight differentiation
        i_evo = await arb.enqueue_idea(
            "Optimize timeout degradation in agent orchestrator",
            sender="aoc:self_edit",
            source="self_edit_queue",
            origin="self_evolution",
            category="self_evolution",
            now=now,
        )
        assert i_evo["deduplicated"] is False
        assert i_evo["origin"] == "self_evolution"
        assert i_evo["focus_weight"] >= 1.35

        # Duplicate / similar idea boosts recurrence_count and weight
        i_dup = await arb.enqueue_idea(
            "Optimize timeout degradation inside agent orchestrator",
            sender="aoc:meta_reflection",
            source="meta_reflection",
            origin="meta_reflection",
            category="self_evolution",
            now=now + timedelta(minutes=5),
        )
        assert i_dup["deduplicated"] is True
        assert i_dup["idea_key"] == i_evo["idea_key"]
        assert i_dup["recurrence_count"] == 2
        assert i_dup["focus_weight"] > i_evo["focus_weight"]

        # Recurring self_evolution idea promotes cleanly to L1 StrategicGoal
        promo = await arb.maybe_promote_recurring_idea(i_dup, sg_mgr, now=now + timedelta(minutes=6))
        assert promo is not None and promo.get("created") is True
        all_ideas = await arb.list_ideas(limit=10)
        assert all_ideas[0]["status"] == "promoted_sg"
        assert all_ideas[0]["strategic_goal_key"] == promo["goal"]["goal_key"]

        # 2. Enqueue a fresh open self_evolution idea + capacity eviction
        fresh_evo = await arb.enqueue_idea(
            "Reduce structured output retry timeouts during planning",
            origin="self_evolution",
            category="self_evolution",
            now=now + timedelta(minutes=10),
        )
        distinct_topics = [
            "Distributed Raft quorum leader election",
            "SIMD vectorized matrix quantization kernels",
            "PostgreSQL autovacuum freeze XID thresholds",
            "Asyncio structured taskgroup cancellation semantics",
            "eBPF socket latency histogram tracing",
            "LZ4 block framing streaming checksums",
            "Prometheus exponential bucket histogram tuning",
        ]
        for idx, top in enumerate(distinct_topics):
            await arb.enqueue_idea(
                top,
                origin="self_curiosity",
                category="knowledge_map",
                max_open_ideas=5,
                now=now + timedelta(minutes=15 + idx),
            )
        open_now = await arb.list_open_ideas(limit=20)
        assert len(open_now) == 5
        # High-weight self_evolution idea survives eviction over lower-weight generic curiosity items
        assert any(it["idea_key"] == fresh_evo["idea_key"] for it in open_now)

        # 3. Priority arbiter selects T2 self_evolution idea when quota allows
        dec = await arb.arbitrate(
            drive_decision=DriveDecision(
                selected_drive=DriveType.CURIOSITY.value,
                priority_score=0.55,
                reason="curiosity deficit",
                scores={},
            ),
            drive_states=_drive_states(),
            open_ideas=open_now,
            recent_t2_self_evo_ratio=0.10,
            self_evolution_quota_ratio=0.50,
            idea_first_enforced=True,
            now=now + timedelta(minutes=30),
        )
        assert dec.tier == PRIORITY_T2
        assert dec.t2_mode == "idea_pool"
        assert dec.selected_drive == DriveType.REPRODUCTION.value
        assert dec.metadata["selected_idea"]["idea_key"] == fresh_evo["idea_key"]

        # 4. Idea-first wakes otherwise-idle cycle when open ideas exist
        dec_idle = await arb.arbitrate(
            drive_decision=DriveDecision(
                selected_drive=NO_DRIVE,
                priority_score=0.0,
                reason="satisfied",
                scores={},
            ),
            drive_states=_drive_states(),
            active_strategic_goals=[],
            open_ideas=open_now,
            idea_first_enforced=True,
            now=now + timedelta(minutes=35),
        )
        assert dec_idle.tier == PRIORITY_T2
        assert dec_idle.t2_mode == "idea_pool"
        assert dec_idle.selected_drive != NO_DRIVE

        # 5. Consume idea links goal_id and filters work
        await arb.consume_idea(fresh_evo["idea_key"], status="adopted", linked_goal_id="goal-123", now=now)
        adopted_list = await arb.list_ideas(statuses=("adopted",), origin="self_evolution")
        assert len(adopted_list) == 1
        assert "goal-123" in adopted_list[0]["linked_goal_ids"]
    finally:
        await db.dispose()


class _StubBrain:
    async def reflect_on_system(self, _ctx: Any) -> MetaReflectionOutput:
        return MetaReflectionOutput(
            diagnosis_summary="Frequent LLM timeout retries in planning phase",
            root_causes=["Planning prompt exceeds compact budget"],
            confidence=0.88,
            l2_upgrade_proposal={
                "title": "Compact plan prompt context below 4KB",
                "reason": "Eliminate planning timeout spikes",
            },
        )


@pytest.mark.asyncio
async def test_v61_m1_meta_reflection_automatically_populates_idea_pool(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v61_m1_meta.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        arb = GoalPriorityArbiter(repo=repo)
        mgr = MetaReflectionManager(
            repo=repo,
            brain=_StubBrain(),
            enabled=True,
            priority_arbiter=arb,
        )
        res = await mgr.run_if_due(force=True, now=datetime.now(timezone.utc))
        assert res["triggered"] is True
        assert res["ideas_emitted"] >= 1
        open_ideas = await arb.list_open_ideas(limit=10)
        assert len(open_ideas) >= 1
        assert any(it["origin"] == "meta_reflection" for it in open_ideas)
    finally:
        await db.dispose()
