"""AOC V6.0 M1: Five-Tier Deterministic Priority Arbiter & T-1 Emergency Halt.

Strict precedence hierarchy:
    T-1 (Emergency Halt / Kill-Switch)
  > T0  (Survival Preemption — never preempted by T1 or T2)
  > T1  (Explicit Human Directive — capped at T1, bounded streak so background can breathe)
  > T2  (Derived Strategic Goals + Base Drive Exploration + Idea Pool)
  > SLEEP (Bounded, preemptible sleep consolidation cycle when drives satisfied or max-awake reached)
"""

from __future__ import annotations

import hashlib
import re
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

VALID_IDEA_ORIGINS: frozenset[str] = frozenset(
    {"self_evolution", "meta_reflection", "self_curiosity", "human_chat", "human_manual"}
)
VALID_IDEA_CATEGORIES: frozenset[str] = frozenset(
    {"self_evolution", "capability_leverage", "resource_margin", "resilience", "knowledge_map"}
)
VALID_IDEA_STATUSES: frozenset[str] = frozenset(
    {"open", "adopted", "promoted_sg", "incubating", "born", "archived"}
)
_IDEA_ASCII_RE = re.compile(r"[a-z0-9_]{2,}")
_IDEA_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _idea_tokens(text: str) -> set[str]:
    low = str(text or "").lower()
    toks = set(_IDEA_ASCII_RE.findall(low))
    for seg in _IDEA_CJK_RE.findall(low):
        for i in range(len(seg) - 1):
            toks.add(seg[i : i + 2])
    return toks


def _idea_jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return float(len(a & b)) / float(len(a | b))


def _idea_fingerprint(text: str, category: str) -> str:
    norm = " ".join(sorted(_idea_tokens(text))) or str(text or "").strip().lower()[:120]
    raw = f"{category}:{norm}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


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

    # ── T2 Unified Idea Pool (V6.1 Idea-First Funnel) ───────────────────────
    async def enqueue_idea(
        self,
        text: str,
        *,
        sender: str = "joel",
        source: str = "telegram",
        domain: str = "",
        origin: str | None = None,
        category: str = "",
        focus_weight: float | None = None,
        rationale: str = "",
        expected_gain: str = "",
        linked_proposal_key: str | None = None,
        deduplicate: bool = True,
        max_open_ideas: int = 20,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()[:1000]
        if not clean_text:
            raise ValueError("Idea text cannot be empty")
        cur_now = _ensure_utc(now or utcnow())
        eff_origin = str(origin or "").strip().lower()
        if eff_origin not in VALID_IDEA_ORIGINS:
            src_low = str(source or "").lower()
            if "self_edit" in src_low:
                eff_origin = "self_evolution"
            elif "meta_reflection" in src_low:
                eff_origin = "meta_reflection"
            elif "social" in src_low or "chat" in src_low:
                eff_origin = "human_chat"
            elif "brain" in src_low or "curiosity" in src_low:
                eff_origin = "self_curiosity"
            else:
                eff_origin = "human_manual"

        eff_category = str(category or "").strip().lower()
        if eff_category not in VALID_IDEA_CATEGORIES:
            eff_category = "self_evolution" if eff_origin in {"self_evolution", "meta_reflection"} else "knowledge_map"

        default_weight = 1.35 if (eff_origin == "self_evolution" or eff_category == "self_evolution") else (
            1.15 if eff_origin == "meta_reflection" else 1.0
        )
        eff_weight = max(0.2, min(2.0, float(focus_weight if focus_weight is not None else default_weight)))
        fp = _idea_fingerprint(clean_text, eff_category)
        new_toks = _idea_tokens(clean_text)

        open_rows = await self.repo.list_world_items(kind="idea_pool", status="open")
        if deduplicate and open_rows:
            for row in open_rows:
                val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
                ex_text = str(val.get("text") or "")
                same_fp = bool(val.get("fingerprint") and val.get("fingerprint") == fp)
                sim = _idea_jaccard(new_toks, _idea_tokens(ex_text))
                if same_fp or sim >= 0.50:
                    rec = int(val.get("recurrence_count") or 1) + 1
                    cur_w = max(eff_weight, float(val.get("focus_weight") or 1.0))
                    boosted_w = round(min(2.0, cur_w + 0.1), 3)
                    merged = {
                        **val,
                        "idea_key": row["key"],
                        "recurrence_count": rec,
                        "focus_weight": boosted_w,
                        "updated_at": cur_now.isoformat(),
                    }
                    if linked_proposal_key and not merged.get("linked_proposal_key"):
                        merged["linked_proposal_key"] = str(linked_proposal_key)[:80]
                    if rationale and not merged.get("rationale"):
                        merged["rationale"] = str(rationale).strip()[:400]
                    if expected_gain and not merged.get("expected_gain"):
                        merged["expected_gain"] = str(expected_gain).strip()[:300]
                    await self.repo.upsert_world_item(
                        kind="idea_pool",
                        key=row["key"],
                        value=merged,
                        status="open",
                        source=f"idea:{val.get('sender') or str(sender or 'joel')[:64]}",
                    )
                    return {"deduplicated": True, "status": "open", **merged}

        cap = max(5, min(100, int(max_open_ideas)))
        if len(open_rows) >= cap:
            open_parsed = [
                (r["key"], dict(r.get("value") or {}) if isinstance(r.get("value"), dict) else {})
                for r in open_rows
            ]
            evict_cnt = len(open_rows) - cap + 1
            open_parsed.sort(
                key=lambda kv: (
                    float(kv[1].get("focus_weight") or 1.0),
                    int(kv[1].get("recurrence_count") or 1),
                    str(kv[1].get("created_at") or ""),
                )
            )
            for ev_key, ev_val in open_parsed[:evict_cnt]:
                await self.repo.upsert_world_item(
                    kind="idea_pool",
                    key=ev_key,
                    value={**ev_val, "archived_reason": "pool_capacity_evicted", "updated_at": cur_now.isoformat()},
                    status="archived",
                    source="idea_pool_evict",
                )

        key = f"idea:{uuid.uuid4().hex[:10]}"
        payload = {
            "idea_key": key,
            "text": clean_text,
            "sender": str(sender or "joel")[:64],
            "source": str(source or "telegram")[:48],
            "domain": str(domain or "")[:64],
            "origin": eff_origin,
            "category": eff_category,
            "focus_weight": round(eff_weight, 3),
            "status": "open",
            "fingerprint": fp,
            "recurrence_count": 1,
            "rationale": str(rationale or "").strip()[:400],
            "expected_gain": str(expected_gain or "").strip()[:300],
            "linked_goal_ids": [],
            "linked_proposal_key": str(linked_proposal_key)[:80] if linked_proposal_key else None,
            "priority_tier": PRIORITY_T2,
            "created_at": cur_now.isoformat(),
            "updated_at": cur_now.isoformat(),
        }
        await self.repo.upsert_world_item(
            kind="idea_pool",
            key=key,
            value=payload,
            status="open",
            source=f"idea:{payload['sender']}",
        )
        return {"deduplicated": False, **payload}

    @staticmethod
    def _idea_rank_key(item: dict[str, Any]) -> tuple[float, str]:
        w = float(item.get("focus_weight") or 1.0)
        rec = max(1, int(item.get("recurrence_count") or 1))
        return (round(w * (1.0 + 0.15 * (rec - 1)), 6), str(item.get("updated_at") or item.get("created_at") or ""))

    async def list_open_ideas(self, *, limit: int = 10, origin: str | None = None) -> list[dict[str, Any]]:
        rows = await self.repo.list_world_items(kind="idea_pool", status="open")
        items = [
            {
                "idea_key": r["key"],
                "origin": "human_manual",
                "category": "knowledge_map",
                "focus_weight": 1.0,
                "recurrence_count": 1,
                "status": r.get("status") or "open",
                **(r.get("value") if isinstance(r.get("value"), dict) else {}),
            }
            for r in rows
        ]
        if origin:
            eff_o = origin.strip().lower()
            items = [it for it in items if str(it.get("origin") or "").lower() == eff_o]
        items.sort(key=self._idea_rank_key, reverse=True)
        return items[: max(0, int(limit))]

    async def list_ideas(
        self,
        *,
        statuses: tuple[str, ...] | list[str] | None = None,
        origin: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = await self.repo.list_world_items(kind="idea_pool")
        status_filter = {str(s).strip().lower() for s in statuses} if statuses else None
        origin_filter = origin.strip().lower() if origin else None
        items: list[dict[str, Any]] = []
        for r in rows:
            val = dict(r.get("value") or {}) if isinstance(r.get("value"), dict) else {}
            row_status = str(r.get("status") or val.get("status") or "open").lower()
            item = {
                "idea_key": r["key"],
                "origin": "human_manual",
                "category": "knowledge_map",
                "focus_weight": 1.0,
                "recurrence_count": 1,
                **val,
                "status": row_status,
            }
            if status_filter and row_status not in status_filter:
                continue
            if origin_filter and str(item.get("origin") or "").lower() != origin_filter:
                continue
            items.append(item)
        items.sort(
            key=lambda x: (
                0 if x.get("status") == "open" else 1,
                -self._idea_rank_key(x)[0],
                str(x.get("updated_at") or x.get("created_at") or ""),
            )
        )
        return items[: max(0, int(limit))]

    async def consume_idea(
        self,
        idea_key: str,
        *,
        status: str = "adopted",
        strategic_goal_key: str | None = None,
        linked_goal_id: str | None = None,
        linked_proposal_key: str | None = None,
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
        val["status"] = status
        val["updated_at"] = cur_now.isoformat()
        if strategic_goal_key:
            val["strategic_goal_key"] = strategic_goal_key
        if linked_goal_id:
            linked = [str(g) for g in (val.get("linked_goal_ids") or []) if g]
            if str(linked_goal_id) not in linked:
                linked.append(str(linked_goal_id))
            val["linked_goal_ids"] = linked[-20:]
        if linked_proposal_key:
            val["linked_proposal_key"] = str(linked_proposal_key)[:80]
        await self.repo.upsert_world_item(
            kind="idea_pool",
            key=clean_key,
            value=val,
            status=status,
            source="idea_pool",
        )
        return True

    async def maybe_promote_recurring_idea(
        self,
        idea: dict[str, Any],
        strategic_goal_manager: Any,
        *,
        baseline_metrics: dict[str, Any] | None = None,
        min_recurrence: int = 2,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Promote a recurring high-value idea into an L1 derived strategic goal."""
        if strategic_goal_manager is None or not isinstance(idea, dict):
            return None
        rec = int(idea.get("recurrence_count") or 1)
        if rec < max(2, int(min_recurrence)):
            return None
        cat_raw = str(idea.get("category") or "capability_leverage").strip().lower()
        sg_cat = "capability_leverage" if cat_raw == "self_evolution" else cat_raw
        if sg_cat not in {"resource_margin", "capability_leverage", "verifiable_reputation", "knowledge_map", "resilience"}:
            sg_cat = "capability_leverage"
        p_drive = "reproduction" if sg_cat in {"capability_leverage", "verifiable_reputation"} else (
            "survival" if sg_cat in {"resource_margin", "resilience"} else "curiosity"
        )
        text = str(idea.get("text") or "").strip()
        if not text:
            return None
        res = await strategic_goal_manager.propose_or_activate(
            {
                "title": text[:200],
                "category": sg_cat,
                "parent_drive": p_drive,
                "description": str(idea.get("rationale") or f"Promoted from recurring idea {idea.get('idea_key')}")[:500],
                "milestones": [
                    {"milestone_key": "m1", "title": f"完成基础调研/方案定位：{text[:90]}", "status": "open"},
                    {"milestone_key": "m2", "title": f"交付并验证核心改进：{text[:90]}", "status": "open"},
                ],
            },
            baseline_metrics=baseline_metrics,
            origin="idea_promotion",
            allow_replace_lowest=False,
            now=now,
        )
        sg_key = (res.get("goal") or {}).get("goal_key") or res.get("matched_goal_key")
        if sg_key and idea.get("idea_key"):
            await self.consume_idea(
                str(idea["idea_key"]),
                status="promoted_sg",
                strategic_goal_key=str(sg_key),
                now=now,
            )
        return res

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
        open_ideas: list[dict[str, Any]] | None = None,
        has_inflight_tasks: bool = False,
        sleep_due: tuple[bool, str] = (False, "not_due"),
        recent_t2_strategic_ratio: float = 0.0,
        recent_t2_self_evo_ratio: float = 0.0,
        self_evolution_quota_ratio: float = 0.50,
        idea_first_enforced: bool = False,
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

        # 5. T2: Derived Strategic Goals + Self-Evolution Ideas vs. Base Drive Default
        goals_list = list(active_strategic_goals or [])
        ideas_list = list(open_ideas or [])
        evo_ideas = [
            it
            for it in ideas_list
            if str(it.get("origin") or "").lower() in {"self_evolution", "meta_reflection"}
            or str(it.get("category") or "").lower() == "self_evolution"
        ]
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
            if idea_first_enforced and ideas_list:
                best_idea = evo_ideas[0] if evo_ideas else ideas_list[0]
                is_evo = best_idea in evo_ideas
                return PriorityDecision(
                    tier=PRIORITY_T2,
                    selected_drive=DriveType.REPRODUCTION.value if is_evo else DriveType.CURIOSITY.value,
                    reason=f"T2 idea-first wakes idle window for idea {best_idea.get('idea_key')}",
                    t2_mode="idea_pool",
                    metadata={"selected_idea": best_idea},
                )
            return PriorityDecision(
                tier=PRIORITY_T2,
                selected_drive=NO_DRIVE,
                reason=drive_decision.reason or "T2 idle (all drives satisfied and no active strategic goals)",
                t2_mode="drive_default",
            )

        if (
            evo_ideas
            and recent_t2_self_evo_ratio < max(0.0, min(0.90, float(self_evolution_quota_ratio)))
            and drive_decision.selected_drive != DriveType.SURVIVAL.value
        ):
            best_evo = evo_ideas[0]
            advisory_sg = self._pick_best_strategic_goal(goals_list, preferred_drive=DriveType.REPRODUCTION.value)
            return PriorityDecision(
                tier=PRIORITY_T2,
                selected_drive=DriveType.REPRODUCTION.value,
                reason=(
                    f"T2 self-evolution quota ({recent_t2_self_evo_ratio:.0%} < {self_evolution_quota_ratio:.0%}): "
                    f"focusing on idea {best_evo.get('idea_key')}"
                ),
                strategic_goal=advisory_sg,
                t2_mode="idea_pool",
                metadata={"selected_idea": best_evo},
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
