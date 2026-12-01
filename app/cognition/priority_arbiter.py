"""AOC V6.0 M1: Five-Tier Deterministic Priority Arbiter & T-1 Emergency Halt.

Strict precedence hierarchy:
    T-1 (Emergency Halt / Kill-Switch)
  > T0  (Survival Preemption — never preempted by T1 or T2)
  > T1  (Explicit Human Directive — capped at T1, bounded streak so background can breathe)
  > T2  (Derived Strategic Goals + Base Drive Exploration + Idea Pool)
  > SLEEP (Bounded, preemptible sleep consolidation cycle when drives satisfied or max-awake reached)
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, Field

from app.core.enums import NO_DRIVE, DriveType
from app.drives.interfaces import DriveDecision, DriveState
from app.observability.logging import get_logger
from app.perception.interfaces import utcnow
from app.storage.outbox import OutboxEventType
from app.storage.repository import StateRepository

logger = get_logger("aoc.cognition.priority_arbiter")

PRIORITY_T_MINUS_1 = "T-1"
PRIORITY_T0 = "T0"
PRIORITY_T1 = "T1"
PRIORITY_T2 = "T2"
PRIORITY_SLEEP = "SLEEP"

VALID_PRIORITY_TIERS: frozenset[str] = frozenset(
    {PRIORITY_T_MINUS_1, PRIORITY_T0, PRIORITY_T1, PRIORITY_T2, PRIORITY_SLEEP}
)


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return _ensure_utc(raw)
    if not raw or not isinstance(raw, str):
        return None
    try:
        return _ensure_utc(datetime.fromisoformat(raw.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


class PriorityDecision(BaseModel):
    """Deterministic five-tier scheduling decision."""

    tier: str
    selected_drive: str
    reason: str = ""
    halt_state: dict[str, Any] | None = None
    directive: dict[str, Any] | None = None
    strategic_goal: dict[str, Any] | None = None
    sleep_trigger_reason: str | None = None
    t2_mode: str = "drive_default"  # strategic_goal | drive_default | idea_pool
    metadata: dict[str, Any] = Field(default_factory=dict)


class GoalPriorityArbiter:
    """Deterministic 5-tier priority arbiter + T-1 kill-switch + T1/T2 human queues."""

    def __init__(
        self,
        *,
        repo: StateRepository,
        lifecycle: Any = None,
        orchestrator: Any = None,
        directive_ttl_hours: float = 24.0,
        t2_quota_ratio: float = 0.25,
        survival_critical_threshold: float = 0.30,
        max_consecutive_t1: int = 3,
    ) -> None:
        self.repo = repo
        self.lifecycle = lifecycle
        self.orchestrator = orchestrator
        self.directive_ttl_hours = max(1.0, float(directive_ttl_hours))
        self.t2_quota_ratio = max(0.0, min(0.80, float(t2_quota_ratio)))
        self.survival_critical_threshold = max(0.05, min(0.80, float(survival_critical_threshold)))
        self.max_consecutive_t1 = max(1, int(max_consecutive_t1))
        self._consecutive_t1 = 0

    # ── T-1 Emergency Halt (Kill-Switch) ────────────────────────────────────
    async def is_halted(self) -> tuple[bool, dict[str, Any]]:
        rows = await self.repo.list_world_items(kind="emergency_halt", status="active")
        row = next((r for r in rows if r.get("key") == "primary"), None)
        if row is None:
            return False, {}
        val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
        return True, val

    async def trigger_halt(
        self,
        *,
        reason: str = "operator_halt",
        operator: str = "joel",
        cancel_inflight: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cur_now = _ensure_utc(now or utcnow())
        clean_reason = str(reason or "operator_halt").strip()[:300]
        clean_op = str(operator or "joel").strip()[:64]
        cancelled_tasks: list[str] = []

        if cancel_inflight and self.orchestrator is not None and hasattr(self.orchestrator, "list_inflight_task_ids"):
            for tid in list(self.orchestrator.list_inflight_task_ids()):
                try:
                    await self.orchestrator.cancel_task(tid, reason=f"T-1 emergency halt ({clean_reason})")
                    cancelled_tasks.append(str(tid))
                except Exception as exc:
                    logger.warning("v6.halt.cancel_task_failed", task_id=str(tid), error=str(exc))

        halt_payload = {
            "halted": True,
            "reason": clean_reason,
            "operator": clean_op,
            "cancelled_tasks": cancelled_tasks,
            "triggered_at": cur_now.isoformat(),
        }
        await self.repo.upsert_world_item(
            kind="emergency_halt",
            key="primary",
            value=halt_payload,
            status="active",
            source=f"halt:{clean_op}",
        )
        if self.lifecycle is not None and hasattr(self.lifecycle, "pause"):
            try:
                if not getattr(self.lifecycle, "is_paused", False):
                    await self.lifecycle.pause(reason=f"T-1 halt by {clean_op}: {clean_reason}")
            except Exception as exc:
                logger.warning("v6.halt.lifecycle_pause_failed", error=str(exc))

        await self.repo.log_event(
            "v6.emergency_halt.triggered",
            level="warning",
            message=f"T-1 emergency halt activated by {clean_op}: {clean_reason}",
            payload=halt_payload,
        )
        return halt_payload

    async def resume_from_halt(
        self,
        *,
        operator: str = "joel",
        reason: str = "operator_resume",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cur_now = _ensure_utc(now or utcnow())
        clean_reason = str(reason or "operator_resume").strip()[:300]
        clean_op = str(operator or "joel").strip()[:64]
        _, prev = await self.is_halted()
        payload = {
            **prev,
            "halted": False,
            "resumed_by": clean_op,
            "resume_reason": clean_reason,
            "resumed_at": cur_now.isoformat(),
        }
        await self.repo.upsert_world_item(
            kind="emergency_halt",
            key="primary",
            value=payload,
            status="resolved",
            source=f"resume:{clean_op}",
        )
        if self.lifecycle is not None:
            try:
                if getattr(self.lifecycle, "is_paused", False) and hasattr(self.lifecycle, "resume"):
                    await self.lifecycle.resume(reason=f"T-1 resumed by {clean_op}: {clean_reason}")
                if hasattr(self.lifecycle, "wake"):
                    self.lifecycle.wake(reason=f"T-1 resumed by {clean_op}")
            except Exception as exc:
                logger.warning("v6.halt.lifecycle_resume_failed", error=str(exc))

        await self.repo.log_event(
            "v6.emergency_halt.resumed",
            message=f"T-1 emergency halt cleared by {clean_op}: {clean_reason}",
            payload=payload,
        )
        return payload

    # ── T1 Human Directive Queue ────────────────────────────────────────────
    async def enqueue_directive(
        self,
        text: str,
        *,
        sender: str = "joel",
        source: str = "telegram",
        chat_id: str | None = None,
        ttl_hours: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()[:1200]
        if not clean_text:
            raise ValueError("Directive text cannot be empty")
        cur_now = _ensure_utc(now or utcnow())
        eff_ttl = max(1.0, float(ttl_hours if ttl_hours is not None else self.directive_ttl_hours))
        key = f"dir:{uuid.uuid4().hex[:10]}"
        payload = {
            "directive_key": key,
            "text": clean_text,
            "sender": str(sender or "joel")[:64],
            "source": str(source or "telegram")[:48],
            "chat_id": str(chat_id) if chat_id is not None else None,
            "priority_tier": PRIORITY_T1,
            "created_at": cur_now.isoformat(),
            "expires_at": (cur_now + timedelta(hours=eff_ttl)).isoformat(),
        }
        await self.repo.upsert_world_item(
            kind="human_directive_queue",
            key=key,
            value=payload,
            status="open",
            source=f"directive:{payload['sender']}",
        )
        await self.repo.log_event(
            "v6.directive.enqueued",
            message=f"Queued T1 directive from {payload['sender']}: {clean_text[:100]}",
            payload=payload,
        )
        return payload

    async def list_open_directives(self, *, limit: int = 10, now: datetime | None = None) -> list[dict[str, Any]]:
        cur_now = _ensure_utc(now or utcnow())
        rows = await self.repo.list_world_items(kind="human_directive_queue", status="open")
        open_items: list[dict[str, Any]] = []
        for row in rows:
            val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
            exp_dt = _parse_dt(val.get("expires_at"))
            if exp_dt is not None and exp_dt <= cur_now:
                await self.repo.upsert_world_item(
                    kind="human_directive_queue",
                    key=row["key"],
                    value={**val, "expired_at": cur_now.isoformat()},
                    status="expired",
                    source="directive_ttl",
                )
                continue
            open_items.append({"directive_key": row["key"], **val})
        open_items.sort(key=lambda x: str(x.get("created_at") or ""))
        return open_items[: max(0, int(limit))]

    async def complete_directive(
        self,
        directive_key: str,
        *,
        summary: str = "",
        succeeded: bool = True,
        goal_id: str | None = None,
        enqueue_receipt: bool = True,
        now: datetime | None = None,
    ) -> bool:
        clean_key = str(directive_key or "").strip()
        if not clean_key:
            return False
        cur_now = _ensure_utc(now or utcnow())
        rows = await self.repo.list_world_items(kind="human_directive_queue")
        row = next((r for r in rows if r.get("key") == clean_key), None)
        if row is None:
            return False
        val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
        val.update(
            {
                "completed_at": cur_now.isoformat(),
                "succeeded": bool(succeeded),
                "completion_summary": str(summary or "")[:500],
                "goal_id": str(goal_id) if goal_id else val.get("goal_id"),
            }
        )
        await self.repo.upsert_world_item(
            kind="human_directive_queue",
            key=clean_key,
            value=val,
            status="completed" if succeeded else "failed",
            source="directive_done",
        )
        await self.repo.log_event(
            "v6.directive.completed",
            message=f"T1 directive {clean_key} {'succeeded' if succeeded else 'failed'}",
            payload=val,
        )
        if enqueue_receipt:
            await self.repo.enqueue_outbox_event(
                event_type=OutboxEventType.NOTIFICATION_DISPATCH,
                idempotency_key=f"notify:v6_directive_done:{clean_key}",
                payload={
                    "kind": "v6_directive_completed",
                    "directive_key": clean_key,
                    "text": str(val.get("text") or "")[:200],
                    "succeeded": bool(succeeded),
                    "summary": str(summary or "")[:400],
                    "chat_id": val.get("chat_id"),
                    "goal_id": val.get("goal_id"),
                },
            )
        return True

    # ── T2 Idea Pool ────────────────────────────────────────────────────────
    async def enqueue_idea(
        self,
        text: str,
        *,
        sender: str = "joel",
        source: str = "telegram",
        domain: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()[:1000]
        if not clean_text:
            raise ValueError("Idea text cannot be empty")
        cur_now = _ensure_utc(now or utcnow())
        key = f"idea:{uuid.uuid4().hex[:10]}"
        payload = {
            "idea_key": key,
            "text": clean_text,
            "sender": str(sender or "joel")[:64],
            "source": str(source or "telegram")[:48],
            "domain": str(domain or "")[:64],
            "priority_tier": PRIORITY_T2,
            "created_at": cur_now.isoformat(),
        }
        await self.repo.upsert_world_item(
            kind="idea_pool",
            key=key,
            value=payload,
            status="open",
            source=f"idea:{payload['sender']}",
        )
        return payload

    async def list_open_ideas(self, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = await self.repo.list_world_items(kind="idea_pool", status="open")
        items = [
            {"idea_key": r["key"], **(r.get("value") if isinstance(r.get("value"), dict) else {})}
            for r in rows
        ]
        items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return items[: max(0, int(limit))]

    async def consume_idea(
        self,
        idea_key: str,
        *,
        status: str = "adopted",
        strategic_goal_key: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        clean_key = str(idea_key or "").strip()
        if not clean_key:
            return False
        cur_now = _ensure_utc(now or utcnow())
        rows = await self.repo.list_world_items(kind="idea_pool")
        row = next((r for r in rows if r.get("key") == clean_key), None)
        if row is None:
            return False
        val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
        val["updated_at"] = cur_now.isoformat()
        if strategic_goal_key:
            val["strategic_goal_key"] = strategic_goal_key
        await self.repo.upsert_world_item(
            kind="idea_pool",
            key=clean_key,
            value=val,
            status=status,
            source="idea_pool",
        )
        return True

    # ── Five-Tier Deterministic Arbitration ─────────────────────────────────
    @staticmethod
    def _pick_best_strategic_goal(
        goals: list[dict[str, Any]],
        preferred_drive: str | None = None,
    ) -> dict[str, Any] | None:
        if not goals:
            return None

        def _score(g: dict[str, Any]) -> tuple[float, int, str]:
            val = float(g.get("value_score", 0.5) or 0.5)
            wt = float(g.get("priority_weight", 1.0) or 1.0)
            drive_bonus = 0.05 if preferred_drive and g.get("parent_drive") == preferred_drive else 0.0
            # Negative cycles breaks ties toward least recently served
            return (round(val * wt + drive_bonus, 6), -int(g.get("cycles_invested") or 0), str(g.get("goal_key") or ""))

        return max(goals, key=_score)

    async def arbitrate(
        self,
        *,
        drive_decision: DriveDecision,
        drive_states: dict[str, DriveState],
        active_strategic_goals: list[dict[str, Any]] | None = None,
        has_inflight_tasks: bool = False,
        sleep_due: tuple[bool, str] = (False, "not_due"),
        recent_t2_strategic_ratio: float = 0.0,
        now: datetime | None = None,
    ) -> PriorityDecision:
        cur_now = _ensure_utc(now or utcnow())

        # 1. T-1: Human Kill-Switch strictly overrides everything (including T0)
        halted, halt_state = await self.is_halted()
        if halted:
            self._consecutive_t1 = 0
            return PriorityDecision(
                tier=PRIORITY_T_MINUS_1,
                selected_drive=NO_DRIVE,
                reason=f"T-1 emergency halt active ({halt_state.get('reason', 'operator_halt')})",
                halt_state=halt_state,
            )

        # 2. T0: Survival preemption (explicitly forbids T1 / T2 preemption)
        surv = drive_states.get(DriveType.SURVIVAL.value)
        is_t0 = bool(drive_decision.constraints.get("emergency_mode")) or (
            surv is not None
            and (
                bool(getattr(surv, "critical", False))
                or surv.satisfaction < self.survival_critical_threshold
                or surv.urgency >= 0.99
            )
        )
        if is_t0:
            self._consecutive_t1 = 0
            return PriorityDecision(
                tier=PRIORITY_T0,
                selected_drive=DriveType.SURVIVAL.value,
                reason="T0 survival preemption active (human T1/T2 directives deferred until survival recovers)",
                metadata={"survival_satisfaction": getattr(surv, "satisfaction", None)},
            )

        # 3. T1: Explicit Human Directive (capped at T1, bounded streak so background can breathe)
        open_directives = await self.list_open_directives(limit=5, now=cur_now)
        if open_directives and self._consecutive_t1 < self.max_consecutive_t1:
            directive = open_directives[0]
            self._consecutive_t1 += 1
            eff_drive = (
                drive_decision.selected_drive
                if drive_decision.selected_drive != NO_DRIVE
                else DriveType.CURIOSITY.value
            )
            return PriorityDecision(
                tier=PRIORITY_T1,
                selected_drive=eff_drive,
                reason=f"T1 human directive {directive['directive_key']}: {str(directive.get('text') or '')[:80]}",
                directive=directive,
                metadata={"consecutive_t1": self._consecutive_t1, "queue_depth": len(open_directives)},
            )

        self._consecutive_t1 = 0

        # 4. T2 vs SLEEP (strict precedence: T-1 > T0 > T1 > T2 > SLEEP).
        # Routine SLEEP enters when drives are already satisfied (NO_DRIVE), OR as a
        # 12h max-awake safety net (`max_awake_elapsed`) when no in-flight task runs.
        if (
            not has_inflight_tasks
            and sleep_due[0]
            and (drive_decision.selected_drive == NO_DRIVE or str(sleep_due[1] or "") == "max_awake_elapsed")
        ):
            return PriorityDecision(
                tier=PRIORITY_SLEEP,
                selected_drive=NO_DRIVE,
                reason=f"SLEEP consolidation triggered ({sleep_due[1]})",
                sleep_trigger_reason=sleep_due[1],
            )

        # 5. T2: Derived Strategic Goals vs. Base Drive Default (with guaranteed quota)
        goals_list = list(active_strategic_goals or [])
        if drive_decision.selected_drive == NO_DRIVE:
            chosen = self._pick_best_strategic_goal(goals_list)
            if chosen is not None:
                return PriorityDecision(
                    tier=PRIORITY_T2,
                    selected_drive=str(chosen.get("parent_drive") or DriveType.CURIOSITY.value),
                    reason=f"T2 strategic goal advances during otherwise-idle window ({chosen.get('goal_key')})",
                    strategic_goal=chosen,
                    t2_mode="strategic_goal",
                )
            return PriorityDecision(
                tier=PRIORITY_T2,
                selected_drive=NO_DRIVE,
                reason=drive_decision.reason or "T2 idle (all drives satisfied and no active strategic goals)",
                t2_mode="drive_default",
            )

        if goals_list and recent_t2_strategic_ratio < self.t2_quota_ratio:
            chosen = self._pick_best_strategic_goal(goals_list, preferred_drive=drive_decision.selected_drive)
            if chosen is not None:
                return PriorityDecision(
                    tier=PRIORITY_T2,
                    selected_drive=str(chosen.get("parent_drive") or drive_decision.selected_drive),
                    reason=(
                        f"T2 strategic quota ({recent_t2_strategic_ratio:.0%} < {self.t2_quota_ratio:.0%}): "
                        f"prioritizing {chosen.get('goal_key')}"
                    ),
                    strategic_goal=chosen,
                    t2_mode="strategic_goal",
                )

        advisory_sg = self._pick_best_strategic_goal(goals_list, preferred_drive=drive_decision.selected_drive)
        return PriorityDecision(
            tier=PRIORITY_T2,
            selected_drive=drive_decision.selected_drive,
            reason=f"T2 base drive '{drive_decision.selected_drive}' selected",
            strategic_goal=advisory_sg,
            t2_mode="drive_default",
        )
