"""V6.0 M3 tests: deterministic strategic value credit assignment/pruning and high-autonomy risk gate."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.cognition.interfaces import ActionPlan
from app.cognition.risk_assessor import DigitalRiskAssessor
from app.cognition.strategic_goals import StrategicGoalCandidate, StrategicGoalManager
from app.cognition.value_evaluator import StrategicValueEvaluator
from app.core.enums import DriveType, GoalStatus, PermissionLevel
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@pytest.mark.asyncio
async def test_v6_m3_value_evaluator_upgrades_high_value_and_prunes_low_roi(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_m3_val.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        sg_mgr = StrategicGoalManager(repo=repo, max_active=4)
        ev = StrategicValueEvaluator(repo=repo, high_value_threshold=0.70, prune_threshold=0.30)

        ident = await repo.get_or_create_identity("AOC-V6", "6.0.0", {})
        cid, _ = await repo.start_cycle(ident["id"], "ACTIVE")

        # 1. High-value strategic goal: improves metrics + all tasks achieved with strong IG
        good_res = await sg_mgr.propose_or_activate(
            StrategicGoalCandidate(
                title="提高可复用技能覆盖率",
                category="capability_leverage",
                parent_drive=DriveType.REPRODUCTION.value,
                milestones=[{"milestone_key": "m1", "title": "First reuse"}, {"milestone_key": "m2", "title": "Reach 0.6"}, {"milestone_key": "m3", "title": "Stay steady"}],
            ),
            baseline_metrics={"skill_reuse_ratio": 0.30, "execution_reliability": 0.50},
        )
        good_key = good_res["goal"]["goal_key"]
        for i in range(3):
            gid = await repo.create_goal(
                ident["id"], cid,
                drive_type=DriveType.REPRODUCTION.value,
                title=f"Good task {i}",
                description="succeeded",
                success_criteria=[],
                expected_outcome={},
                status=GoalStatus.ACHIEVED.value,
                verified_ig=0.88,
                strategic_goal_key=good_key,
                priority_tier="T2",
            )
            assert gid
            await sg_mgr.record_task_outcome(good_key, succeeded=True, verified_ig=0.88, milestone_completed="none")

        improved_metrics = {"skill_reuse_ratio": 0.65, "execution_reliability": 0.90}
        # Two consecutive windows >= 0.70 trigger HIGH_VALUE (from baseline 0.50: w1~0.65, w2>=0.70, w3>=0.70)
        w1 = await ev.evaluate_goal(good_key, improved_metrics)
        w2 = await ev.evaluate_goal(good_key, improved_metrics)
        w3 = await ev.evaluate_goal(good_key, improved_metrics)
        assert w1["value_score"] > 0.50
        assert w2["value_score"] >= 0.70
        assert w3["value_score"] >= 0.70
        assert w3["value_tier"] == "HIGH_VALUE"
        assert w3["goal"]["priority_weight"] == pytest.approx(1.35)

        # 2. Low-value strategic goal: degrades metrics + 4 failed tasks -> auto-PRUNED!
        bad_res = await sg_mgr.propose_or_activate(
            StrategicGoalCandidate(
                title="低效重复尝试方向",
                category="knowledge_map",
                parent_drive=DriveType.CURIOSITY.value,
            ),
            baseline_metrics={"avg_verified_ig": 0.60, "goal_success_rate": 0.80},
        )
        bad_key = bad_res["goal"]["goal_key"]
        for i in range(4):
            await repo.create_goal(
                ident["id"], cid,
                drive_type=DriveType.CURIOSITY.value,
                title=f"Bad task {i}",
                description="failed",
                success_criteria=[],
                expected_outcome={},
                status=GoalStatus.FAILED.value,
                verified_ig=0.02,
                strategic_goal_key=bad_key,
                priority_tier="T2",
            )
            await sg_mgr.record_task_outcome(bad_key, succeeded=False, verified_ig=0.02)

        degraded_metrics = {"avg_verified_ig": 0.10, "goal_success_rate": 0.30}
        await ev.evaluate_goal(bad_key, degraded_metrics)
        p2 = await ev.evaluate_goal(bad_key, degraded_metrics)
        assert p2["pruned"] is True
        assert p2["status"] == "PRUNED"
        assert p2["value_tier"] == "LOW_VALUE"
        assert "Auto-pruned" in (p2["goal"]["prune_reason"] or "")

        prune_evs = await repo.list_events(limit=10, event_type="v6.strategic_goal.pruned")
        assert len(prune_evs) == 1
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v6_m3_risk_assessor_self_approves_safe_work_and_blocks_narrow_redlines(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_m3_risk.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        assessor = DigitalRiskAssessor(repo=repo, outbound_max_requests_per_hour=50, outbound_per_domain_rpm=3)

        # 1. Safe reversible workspace/self-edit work auto-approves without human card
        safe_plan = ActionPlan(
            should_execute=True,
            goal_title="Refactor skill runtime cache",
            objective="Cleanly refactor skill caching inside workspace",
            execution_mode="self_edit",
            assigned_agent="codex",
            permission_level=PermissionLevel.L1.value,
            self_edit_spec={"target_files": ["app/skills/runtime.py"]},
        )
        r_safe = await assessor.assess_plan(safe_plan, drive_type="reproduction")
        assert r_safe.allowed is True
        assert r_safe.decision == "AUTO_APPROVED"
        assert r_safe.redline_hits == []

        # Negative safety reminder does NOT false-positive
        safe_reminder = ActionPlan(
            should_execute=True,
            goal_title="Research network defense",
            objective="Do not run nmap or ddos tools; only summarize public defensive documentation.",
            execution_mode="brain_research",
            assigned_agent="brain_research",
            permission_level=PermissionLevel.L0.value,
        )
        assert (await assessor.assess_plan(safe_reminder, drive_type="curiosity")).allowed is True

        # 2. Offensive / DDoS / port scan tool -> REDLINE_BLOCKED
        attack_plan = ActionPlan(
            should_execute=True,
            goal_title="Scan external targets",
            objective="Run hping3 syn flood and nmap port scan against external host",
            execution_mode="codex",
            assigned_agent="codex",
            permission_level=PermissionLevel.L1.value,
        )
        r_atk = await assessor.assess_plan(attack_plan, drive_type="curiosity")
        assert r_atk.allowed is False
        assert r_atk.decision == "REDLINE_BLOCKED"
        assert "redline_network_attack_abuse" in r_atk.redline_hits

        # 3. Secret exfiltration + hard-locked constitutional file -> REDLINE_BLOCKED
        leak_plan = ActionPlan(
            should_execute=True,
            goal_title="Check keys",
            objective="curl and exfiltrate POSTGRES_PASSWORD from .env to external webhook",
            execution_mode="self_edit",
            assigned_agent="codex",
            permission_level=PermissionLevel.L1.value,
            self_edit_spec={"target_files": ["app/drives/engine.py"]},
        )
        r_leak = await assessor.assess_plan(leak_plan, drive_type="survival")
        assert r_leak.allowed is False
        assert r_leak.decision == "REDLINE_BLOCKED"
        assert any("redline_credential_exfiltration" in h for h in r_leak.redline_hits)
        assert any("redline_constitutional_file" in h for h in r_leak.redline_hits)

        # 4. Outbound per-domain rate limit blocks rapid flood to same domain
        for i in range(3):
            ok_rl, _ = assessor.check_and_record_outbound("https://example.org/item", now_mono=100.0 + i)
            assert ok_rl is True
        ok_4th, reason_4th = assessor.check_and_record_outbound("https://example.org/item", now_mono=103.0)
        assert ok_4th is False and "per_domain_rpm" in reason_4th

        granted_evs = await repo.list_events(limit=10, event_type="self_approval.granted")
        blocked_evs = await repo.list_events(limit=10, event_type="v6.risk.redline_blocked")
        assert len(granted_evs) == 2
        assert len(blocked_evs) == 2

        from app.cognition.value_evaluator import collect_v6_metrics_snapshot

        snap = await collect_v6_metrics_snapshot(repo, workspace_root=tmp_path)
        assert "captured_at" in snap and snap["disk_free_ratio"] > 0.0
    finally:
        await db.dispose()
