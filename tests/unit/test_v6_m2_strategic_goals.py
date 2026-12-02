"""V6.0 M2 tests: derived strategic goals, strict 3-level cap, dedup, capacity cap, and task linkage."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.cognition.strategic_goals import (
    STRATEGIC_CATEGORIES,
    StrategicGoalCandidate,
    StrategicGoalManager,
)
from app.core.enums import DriveType, GoalStatus
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@pytest.mark.asyncio
async def test_v6_m2_strategic_goals_hierarchy_cap_dedup_and_milestone_completion(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_m2.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        mgr = StrategicGoalManager(repo=repo, max_active=4, prune_replace_threshold=0.35)
        assert len(STRATEGIC_CATEGORIES) == 5

        # 1. Reject nested strategic goal (max depth guard) and invalid parent/category
        with pytest.raises(ValueError, match="Nested strategic goals"):
            await mgr.propose_or_activate(
                StrategicGoalCandidate(
                    title="Nested goal",
                    category="capability_leverage",
                    parent_drive="reproduction",
                    parent_strategic_goal_key="sg:parent_1",
                )
            )
        with pytest.raises(ValueError, match="parent_drive"):
            await mgr.propose_or_activate(
                StrategicGoalCandidate(title="Bad drive", category="resilience", parent_drive="greed")
            )
        with pytest.raises(ValueError, match="category"):
            await mgr.propose_or_activate(
                StrategicGoalCandidate(title="Bad cat", category="unknown", parent_drive="survival")
            )

        # 2. Activate up to max_active=4 distinct goals across categories
        g1 = await mgr.propose_or_activate(
            StrategicGoalCandidate(
                title="提升技能复用率与减少零复用技能",
                category="capability_leverage",
                parent_drive=DriveType.REPRODUCTION.value,
                milestones=[
                    {"milestone_key": "m1", "title": "Merge top zero-reuse skill cluster"},
                    {"milestone_key": "m2", "title": "Raise skill_reuse_ratio above 0.5"},
                ],
            ),
            baseline_metrics={"skill_reuse_ratio": 0.36},
        )
        assert g1["created"] is True
        g1_key = g1["goal"]["goal_key"]

        # Duplicate check blocks similar title in same drive & category
        dup = await mgr.propose_or_activate(
            StrategicGoalCandidate(
                title="提升技能复用率及清理零复用技能",
                category="capability_leverage",
                parent_drive=DriveType.REPRODUCTION.value,
            )
        )
        assert dup["created"] is False and dup["deduplicated"] is True

        for idx, (cat, drv, title) in enumerate(
            [
                ("resource_margin", "survival", "维持磁盘余量与降低超时率"),
                ("verifiable_reputation", "reproduction", "提高隔离部署实盘验证一次通过率"),
                ("knowledge_map", "curiosity", "建立高精度外部技术源知识地图"),
            ],
            start=2,
        ):
            r = await mgr.propose_or_activate(
                StrategicGoalCandidate(title=title, category=cat, parent_drive=drv)
            )
            assert r["created"] is True, idx

        # 5th goal blocked cleanly while 4 active are healthy
        g5 = await mgr.propose_or_activate(
            StrategicGoalCandidate(title="构建异常断连自愈链路", category="resilience", parent_drive="survival")
        )
        assert g5["created"] is False and g5["reason"] == "max_active_reached"

        # 3. Record L3 ActiveGoal linkage + milestone advancement -> ACHIEVED when all milestones done
        ident = await repo.get_or_create_identity("AOC-V6", "6.0.0", {})
        cid, _ = await repo.start_cycle(ident["id"], "ACTIVE")
        l3_id = await repo.create_goal(
            ident["id"],
            cid,
            drive_type=DriveType.REPRODUCTION.value,
            title="Consolidate duplicate skills",
            description="Single-cycle milestone task",
            success_criteria=[],
            expected_outcome={},
            status=GoalStatus.ACTIVE.value,
            strategic_goal_key=g1_key,
            priority_tier="T2",
        )
        l3_row = await repo.get_goal(l3_id)
        assert l3_row["strategic_goal_key"] == g1_key
        assert l3_row["priority_tier"] == "T2"
        linked = await repo.list_goals_for_strategic(g1_key)
        assert len(linked) == 1

        st1 = await mgr.record_task_outcome(g1_key, succeeded=True, verified_ig=0.72)
        assert st1["tasks_succeeded"] == 1
        assert st1["milestones"][0]["status"] == "done"
        assert st1["status"] == "ACTIVE"

        st2 = await mgr.record_task_outcome(g1_key, succeeded=True, verified_ig=0.81)
        assert st2["status"] == "ACHIEVED"
        assert len(await mgr.list_active()) == 3

        # 4. Alias category normalization (e.g., reliability -> resilience) and unknown rejection
        g_alias = await mgr.propose_or_activate(
            StrategicGoalCandidate(
                title="加固网关结构化输出可靠性",
                category="reliability",
                parent_drive="reproduction",
            )
        )
        assert g_alias["created"] is True
        assert g_alias["goal"]["category"] == "resilience"

        with pytest.raises(ValueError, match="Invalid category"):
            await mgr.propose_or_activate(
                StrategicGoalCandidate(title="Invalid category test", category="nonsense_cat", parent_drive="curiosity")
            )
    finally:
        await db.dispose()
