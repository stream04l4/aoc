"""V6.0 M4 tests: sleep consolidation gating, preemption safety, hygiene, and zero deletion of protected assets."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.cognition.sleep_consolidation import SleepConsolidationEngine
from app.cognition.strategic_goals import StrategicGoalCandidate, StrategicGoalManager
from app.cognition.value_evaluator import StrategicValueEvaluator
from app.core.enums import DriveType, GoalStatus
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@pytest.mark.asyncio
async def test_v6_m4_sleep_gating_consolidation_and_immediate_preemption(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_m4.db'}")
    await _init_db(db)
    ws_root = tmp_path / "ws"
    (ws_root / "skills" / "keep_me").mkdir(parents=True)
    (ws_root / "skills" / "keep_me" / "skill.py").write_text("def run(): return 1\n", encoding="utf-8")
    stale_dir = ws_root / "old_task_tmp"
    stale_dir.mkdir(parents=True)
    stale_file = stale_dir / "temp.log"
    stale_file.write_text("stale log payload" * 10, encoding="utf-8")
    old_epoch = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
    os.utime(stale_dir, (old_epoch, old_epoch))

    try:
        repo = StateRepository(db)
        sg_mgr = StrategicGoalManager(repo=repo, max_active=4)
        ev = StrategicValueEvaluator(repo=repo)
        now = datetime.now(timezone.utc)
        boot = now - timedelta(hours=5)

        class _StubSkillReg:
            async def audit_and_tidy_validated_skills(self, now=None):
                return {"archived_count": 2, "consolidated_enqueued_count": 1}

            async def expire_stale_draft_skills(self, now=None):
                return {"expired_count": 2}

        engine = SleepConsolidationEngine(
            repo=repo,
            workspace_root=ws_root,
            skill_registry=_StubSkillReg(),
            value_evaluator=ev,
            min_interval_hours=4.0,
            max_awake_hours=12.0,
            max_duration_seconds=120,
            boot_at=boot,
        )

        # 1. Gating: blocked when inflight active; allows when drives idle & >=4h; forces when >=12h awake
        assert (await engine.should_sleep(drives_idle=True, has_inflight=True, now=now))[0] is False
        ok_idle, r_idle = await engine.should_sleep(drives_idle=True, has_inflight=False, now=now)
        assert ok_idle is True and r_idle == "drives_satisfied"
        assert (await engine.should_sleep(drives_idle=False, has_inflight=False, now=now))[0] is False
        ok_awake, r_awake = await engine.should_sleep(
            drives_idle=False, has_inflight=False, now=boot + timedelta(hours=13)
        )
        assert ok_awake is True and r_awake == "max_awake_elapsed"

        # Seed duplicate memories + stale low-IG fragment + high-importance core memory
        await repo.add_memory_index(
            memory_type="episodic",
            title="Repeated status trace",
            summary="Routine trace A",
            content_hash="h_dup_1",
            source="loop",
            importance=0.6,
        )
        await repo.add_memory_index(
            memory_type="episodic",
            title="repeated   status trace",
            summary="Routine trace A duplicate",
            content_hash="h_dup_2",
            source="loop",
            importance=0.4,
        )
        await repo.add_memory_index(
            memory_type="episodic",
            title="Low value noisy fragment",
            summary="Noise fragment older than 14d",
            content_hash="h_low_ig_old",
            source="loop",
            importance=0.2,
            information_gain=0.02,
            created_at=now - timedelta(days=20),
        )
        await repo.add_memory_index(
            memory_type="core",
            title="Organism Core Identity",
            summary="Must never be deleted",
            content_hash="h_core_keep",
            source="kernel",
            importance=0.95,
        )

        # Seed obsolete rules: rolled-back playbook + old refuted hypothesis + stale open outreach card
        await repo.upsert_world_item(
            "external_playbook",
            "pb:rolledback",
            {"domain": "legacy", "active_version": 0, "updated_at": (now - timedelta(days=30)).isoformat()},
            status="rolled_back",
        )
        await repo.upsert_world_item(
            "hypothesis",
            "hyp:refuted_old",
            {"claim": "Stale bad guess", "created_at": (now - timedelta(days=20)).isoformat()},
            status="refuted",
        )
        await repo.upsert_world_item(
            "human_outreach_card",
            "card:stale_7d",
            {"title": "Old outreach", "created_at": (now - timedelta(days=10)).isoformat()},
            status="open",
        )

        # Seed old closed topic + duplicate ideas + active strategic goal
        await repo.upsert_world_item("knowledge_topic", "old:topic", {"title": "Old"}, status="closed")
        await repo.upsert_world_item("idea_pool", "idea:1", {"text": "Explore causal eval", "created_at": now.isoformat()}, status="open")
        await repo.upsert_world_item("idea_pool", "idea:2", {"text": "explore   causal eval", "created_at": now.isoformat()}, status="open")
        await sg_mgr.propose_or_activate(
            StrategicGoalCandidate(title="整理长期知识结构", category="knowledge_map", parent_drive=DriveType.CURIOSITY.value)
        )

        run1 = await engine.run_sleep_cycle(trigger_reason="drives_satisfied", current_metrics={"avg_verified_ig": 0.6}, now=now)
        assert run1["status"] == "COMPLETED"
        assert run1["memories_compacted"] >= 2
        assert run1["skills_tidied"] == 5  # 3 validated GC + 2 stale drafts expired
        assert run1["summary"]["drafts_expired"] == 2
        assert run1["summary"]["rules_cleaned"] == 3
        assert await repo.find_memory_by_hash("h_core_keep") is not None
        assert await repo.find_memory_by_hash("h_low_ig_old") is None
        assert run1["goals_evaluated"] == 1
        assert run1["bytes_reclaimed"] > 0
        assert not stale_dir.exists()
        assert (ws_root / "skills" / "keep_me" / "skill.py").is_file()  # Protected!
        assert run1["summary"]["ideas_tidied"] == 1

        # 2. Preemption safety: T1 arrival stops before completing remaining phases cleanly
        checks = {"n": 0}

        async def _preempt_on_second():
            checks["n"] += 1
            return "T1" if checks["n"] >= 2 else None

        run2 = await engine.run_sleep_cycle(
            trigger_reason="max_awake_elapsed",
            preempt_check_fn=_preempt_on_second,
            now=now + timedelta(hours=5),
        )
        assert run2["status"] == "PREEMPTED"
        assert run2["preempted_by_tier"] == "T1"
        assert run2["summary"]["completed_phases"] == ["memory_hygiene"]
    finally:
        await db.dispose()
