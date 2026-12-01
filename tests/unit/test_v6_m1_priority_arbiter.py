"""V6.0 M1 tests: 5-tier priority arbitration, T-1 emergency halt, T1 directives, and T2 idea/quota."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.enums import NO_DRIVE, DriveType, LifecycleState
from app.cognition.priority_arbiter import (
    PRIORITY_SLEEP,
    PRIORITY_T0,
    PRIORITY_T1,
    PRIORITY_T2,
    PRIORITY_T_MINUS_1,
    GoalPriorityArbiter,
)
from app.drives.interfaces import DriveDecision, DriveState
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


class _StubLifecycle:
    def __init__(self) -> None:
        self.state = LifecycleState.ACTIVE
        self.is_paused = False
        self.woken = 0

    async def pause(self, reason: str = "") -> None:
        self.state = LifecycleState.PAUSED
        self.is_paused = True

    async def resume(self, reason: str = "") -> None:
        self.state = LifecycleState.ACTIVE
        self.is_paused = False

    def wake(self, reason: str = "") -> None:
        self.woken += 1


class _StubOrch:
    def __init__(self) -> None:
        self.cancelled: list[str] = []

    def list_inflight_task_ids(self) -> list[str]:
        return ["task-inflight-1"]

    async def cancel_task(self, tid: str, reason: str = "") -> None:
        self.cancelled.append(str(tid))


def _drive_states(*, surv_sat: float = 0.85, surv_crit: bool = False) -> dict[str, DriveState]:
    now = datetime.now(timezone.utc)
    return {
        DriveType.SURVIVAL.value: DriveState(
            drive_type=DriveType.SURVIVAL.value,
            satisfaction=surv_sat,
            deficit=1.0 - surv_sat,
            urgency=1.0 if surv_crit else 0.4,
            confidence=1.0,
            updated_at=now,
        ),
        DriveType.CURIOSITY.value: DriveState(
            drive_type=DriveType.CURIOSITY.value,
            satisfaction=0.35,
            deficit=0.65,
            urgency=0.65,
            confidence=1.0,
            updated_at=now,
        ),
        DriveType.REPRODUCTION.value: DriveState(
            drive_type=DriveType.REPRODUCTION.value,
            satisfaction=0.6,
            deficit=0.4,
            urgency=0.4,
            confidence=1.0,
            updated_at=now,
        ),
    }


@pytest.mark.asyncio
async def test_v6_m1_five_tier_precedence_and_t1_cannot_preempt_t0(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_m1.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        lc = _StubLifecycle()
        orch = _StubOrch()
        arb = GoalPriorityArbiter(repo=repo, lifecycle=lc, orchestrator=orch, t2_quota_ratio=0.25)

        cur_dec = DriveDecision(selected_drive=DriveType.CURIOSITY.value, priority_score=0.5, reason="curiosity")
        surv_dec = DriveDecision(
            selected_drive=DriveType.SURVIVAL.value,
            priority_score=1.0,
            constraints={"emergency_mode": True},
            reason="emergency",
        )
        idle_dec = DriveDecision(selected_drive=NO_DRIVE, priority_score=0.05, reason="idle")
        sg_list = [
            {
                "goal_key": "sg:rep_1",
                "parent_drive": DriveType.REPRODUCTION.value,
                "category": "capability_leverage",
                "title": "Improve skill reuse",
                "value_score": 0.65,
                "priority_weight": 1.2,
                "cycles_invested": 1,
            }
        ]

        # Enqueue a T1 directive + T2 idea
        dir_item = await arb.enqueue_directive("Check disk and report status")
        await arb.enqueue_idea("Explore graph retrieval later")

        # 1. T-1 overrides T0 AND cancels inflight task + pauses lifecycle
        await arb.trigger_halt(reason="manual stop", operator="joel")
        assert lc.is_paused is True
        assert orch.cancelled == ["task-inflight-1"]
        d_halt = await arb.arbitrate(drive_decision=surv_dec, drive_states=_drive_states(surv_sat=0.1, surv_crit=True))
        assert d_halt.tier == PRIORITY_T_MINUS_1
        assert d_halt.selected_drive == NO_DRIVE

        await arb.resume_from_halt(operator="joel")
        assert lc.is_paused is False and lc.woken >= 1

        # 2. T0 preempts T1 human directive (T1 NEVER preempts Survival CRITICAL!)
        d_t0 = await arb.arbitrate(
            drive_decision=surv_dec,
            drive_states=_drive_states(surv_sat=0.12, surv_crit=True),
            active_strategic_goals=sg_list,
        )
        assert d_t0.tier == PRIORITY_T0
        assert d_t0.selected_drive == DriveType.SURVIVAL.value

        # 3. Once survival recovers, T1 executes ahead of T2 / SLEEP
        d_t1 = await arb.arbitrate(
            drive_decision=cur_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            sleep_due=(True, "drives_satisfied"),
        )
        assert d_t1.tier == PRIORITY_T1
        assert d_t1.directive is not None
        assert d_t1.directive["directive_key"] == dir_item["directive_key"]

        # Complete T1 directive -> outbox receipt enqueued, and SLEEP wins when idle & sleep_due
        assert await arb.complete_directive(dir_item["directive_key"], summary="done", succeeded=True)
        outbox = await repo.list_outbox_events(status="pending", limit=20)
        assert any(
            (ev.get("payload") or {}).get("kind") == "v6_directive_completed"
            and (ev.get("payload") or {}).get("directive_key") == dir_item["directive_key"]
            for ev in outbox
        )
        d_sleep = await arb.arbitrate(
            drive_decision=idle_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            sleep_due=(True, "drives_satisfied"),
        )
        assert d_sleep.tier == PRIORITY_SLEEP

        # Strict precedence T2 > routine SLEEP when a base drive wants to act
        d_t2_over_sleep = await arb.arbitrate(
            drive_decision=cur_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            sleep_due=(True, "drives_satisfied"),
        )
        assert d_t2_over_sleep.tier == PRIORITY_T2

        # Safety-net max_awake_elapsed (>=12h awake) forces SLEEP even with active drive deficit
        d_sleep_awake = await arb.arbitrate(
            drive_decision=cur_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            sleep_due=(True, "max_awake_elapsed"),
        )
        assert d_sleep_awake.tier == PRIORITY_SLEEP

        # 4. When not sleeping, T2 strategic quota (0.10 < 0.25) prioritizes strategic goal
        d_t2_sg = await arb.arbitrate(
            drive_decision=cur_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            recent_t2_strategic_ratio=0.10,
        )
        assert d_t2_sg.tier == PRIORITY_T2
        assert d_t2_sg.t2_mode == "strategic_goal"
        assert d_t2_sg.strategic_goal["goal_key"] == "sg:rep_1"
        assert d_t2_sg.selected_drive == DriveType.REPRODUCTION.value

        # When T2 strategic quota already met, base drive runs normally
        d_t2_base = await arb.arbitrate(
            drive_decision=cur_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            recent_t2_strategic_ratio=0.40,
        )
        assert d_t2_base.tier == PRIORITY_T2
        assert d_t2_base.t2_mode == "drive_default"
        assert d_t2_base.selected_drive == DriveType.CURIOSITY.value

        # When drives are IDLE and sleep not due, active strategic goal keeps T2 productive instead of bare IDLE
        d_t2_idle_rescue = await arb.arbitrate(
            drive_decision=idle_dec,
            drive_states=_drive_states(),
            active_strategic_goals=sg_list,
            sleep_due=(False, "not_due"),
        )
        assert d_t2_idle_rescue.tier == PRIORITY_T2
        assert d_t2_idle_rescue.t2_mode == "strategic_goal"

        # 5. Directive TTL auto-expires stale T1 items
        now = datetime.now(timezone.utc)
        await arb.enqueue_directive("Stale directive", ttl_hours=1.0, now=now - timedelta(hours=3))
        assert await arb.list_open_directives(now=now) == []
    finally:
        await db.dispose()
