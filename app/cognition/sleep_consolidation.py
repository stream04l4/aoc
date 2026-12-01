"""AOC V6.0 M4: Bounded, Preemptible Sleep Consolidation Engine.

Turns idle / long-awake windows into structured housekeeping without ever
blocking T-1/T0/T1 priorities or mutating validated skills/constitutional state:
  Phase 1: Memory & ephemeral WorldState hygiene (write-isolation consolidation)
  Phase 2: Validated skill lifecycle GC (via SkillRegistryManager)
  Phase 3: Derived strategic goal credit assignment & idea-pool deduplication
  Phase 4: Stale ephemeral workspace cleanup & disk accounting
"""

from __future__ import annotations

import shutil
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.core.enums import TaskStatus
from app.observability.logging import get_logger
from app.perception.interfaces import utcnow
from app.storage.repository import StateRepository

logger = get_logger("aoc.cognition.sleep_consolidation")

_PROTECTED_WORKSPACE_DIRS: frozenset[str] = frozenset(
    {"skills", "playbooks", "self-edit", "l2-worktrees", "backups", "snapshots"}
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


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


class SleepConsolidationEngine:
    """Executes bounded, preemptible entropy-reduction cycles."""

    def __init__(
        self,
        *,
        repo: StateRepository,
        workspace_root: str | Path = "/home/ubuntu/aoc-workspaces",
        skill_registry: Any = None,
        value_evaluator: Any = None,
        min_interval_hours: float = 4.0,
        max_awake_hours: float = 12.0,
        max_duration_seconds: int = 120,
        boot_at: datetime | None = None,
    ) -> None:
        self.repo = repo
        self.workspace_root = Path(workspace_root).resolve()
        self.skill_registry = skill_registry
        self.value_evaluator = value_evaluator
        self.min_interval_hours = max(0.25, float(min_interval_hours))
        self.max_awake_hours = max(self.min_interval_hours, float(max_awake_hours))
        self.max_duration_seconds = max(10, min(300, int(max_duration_seconds)))
        self._boot_at = _ensure_utc(boot_at or utcnow())

    async def should_sleep(
        self,
        *,
        drives_idle: bool,
        has_inflight: bool,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        if has_inflight:
            return False, "inflight_tasks_active"
        cur_now = _ensure_utc(now or utcnow())
        latest = await self.repo.get_latest_sleep_run()
        ref_dt = _ensure_utc(latest["started_at"]) if (latest and latest.get("started_at")) else self._boot_at
        hours_since = max(0.0, (cur_now - ref_dt).total_seconds() / 3600.0)

        if drives_idle and hours_since >= self.min_interval_hours:
            return True, "drives_satisfied"
        if hours_since >= self.max_awake_hours:
            return True, "max_awake_elapsed"
        return False, "not_due"

    async def _check_preemption(
        self,
        preempt_check_fn: Callable[[], Awaitable[str | None] | str | None] | None,
        deadline_mono: float,
    ) -> str | None:
        if time.monotonic() >= deadline_mono:
            return "TIME_CAP"
        if preempt_check_fn is None:
            return None
        res = preempt_check_fn()
        if hasattr(res, "__await__"):
            res = await res
        if res:
            return str(res)
        return None

    async def _phase1_memory_and_world_hygiene(self, cur_now: datetime) -> int:
        compacted = 0
        cutoff_7d = cur_now - timedelta(days=7)
        cutoff_14d = cur_now - timedelta(days=14)

        # 1a. MemoryIndex deduplication & stale low-IG fragment compaction
        mem_rows = await self.repo.list_memory_index(limit=300)
        seen_titles: set[tuple[str, str]] = set()
        seen_summaries: set[tuple[str, str]] = set()
        to_delete: list[uuid.UUID] = []
        pruned_low_ig = 0
        protected_tags = {"lesson", "prune", "milestone", "constitution", "critical"}
        for m in mem_rows:
            mtype = str(m.get("memory_type") or "").strip().lower()
            importance = float(m.get("importance") or 0.5)
            norm_title = " ".join(str(m.get("title") or "").strip().lower().split())
            norm_sum_head = " ".join(str(m.get("summary") or "").strip().lower().split())[:120]
            if importance >= 0.85 or mtype == "core":
                if len(norm_title) >= 4:
                    seen_titles.add((mtype, norm_title))
                if len(norm_sum_head) >= 12:
                    seen_summaries.add((mtype, norm_sum_head))
                continue

            is_dup = (len(norm_title) >= 4 and (mtype, norm_title) in seen_titles) or (
                len(norm_sum_head) >= 12 and (mtype, norm_sum_head) in seen_summaries
            )
            if is_dup and len(to_delete) < 80:
                try:
                    to_delete.append(uuid.UUID(str(m["memory_id"])))
                    continue
                except (ValueError, KeyError):
                    pass

            if len(norm_title) >= 4:
                seen_titles.add((mtype, norm_title))
            if len(norm_sum_head) >= 12:
                seen_summaries.add((mtype, norm_sum_head))

            tags_lower = {str(t).strip().lower() for t in (m.get("tags") or []) if str(t).strip()}
            ig_val = m.get("information_gain")
            created_dt = _parse_dt(m.get("created_at"))
            if (
                mtype == "episodic"
                and importance < 0.35
                and ig_val is not None
                and float(ig_val) < 0.10
                and created_dt is not None
                and created_dt < cutoff_14d
                and not (tags_lower & protected_tags)
                and pruned_low_ig < 50
                and len(to_delete) < 80
            ):
                try:
                    to_delete.append(uuid.UUID(str(m["memory_id"])))
                    pruned_low_ig += 1
                except (ValueError, KeyError):
                    pass

        if to_delete and hasattr(self.repo, "delete_memory_indices"):
            compacted += await self.repo.delete_memory_indices(to_delete)

        # 1b. Archive old closed/resolved temporary knowledge topics (never deletes skills/playbooks/halt)
        topics = await self.repo.list_world_items(kind="knowledge_topic")
        for row in topics:
            st = str(row.get("status") or "").lower()
            if st not in {"closed", "resolved", "done", "stale"}:
                continue
            upd = _parse_dt(row.get("updated_at")) or _parse_dt(row.get("created_at"))
            if upd is not None and upd < cutoff_7d:
                await self.repo.upsert_world_item(
                    kind="knowledge_topic",
                    key=row["key"],
                    value=dict(row.get("value") or {}),
                    status="archived",
                    source="sleep_consolidation",
                )
                compacted += 1

        # 1c. Trim oldest dialogue_turn buffer beyond rolling 200-item window
        turns = await self.repo.list_world_items(kind="dialogue_turn")
        if len(turns) > 200:
            excess = turns[: len(turns) - 200]
            for row in excess:
                if await self.repo.delete_world_item("dialogue_turn", row["key"]):
                    compacted += 1

        return compacted

    async def _phase2_skill_and_rule_gc(self, cur_now: datetime) -> tuple[int, int, int]:
        skills_tidied = 0
        drafts_expired = 0
        rules_cleaned = 0

        if self.skill_registry is not None:
            if hasattr(self.skill_registry, "audit_and_tidy_validated_skills"):
                rep = await self.skill_registry.audit_and_tidy_validated_skills(now=cur_now)
                if isinstance(rep, dict):
                    skills_tidied += int(rep.get("archived_count") or 0) + int(
                        rep.get("consolidated_enqueued_count") or 0
                    )
            if hasattr(self.skill_registry, "expire_stale_draft_skills"):
                exp_rep = await self.skill_registry.expire_stale_draft_skills(now=cur_now)
                if isinstance(exp_rep, dict):
                    drafts_expired = int(exp_rep.get("expired_count") or 0)
                    skills_tidied += drafts_expired

        cutoff_7d = cur_now - timedelta(days=7)
        cutoff_14d = cur_now - timedelta(days=14)
        cutoff_21d = cur_now - timedelta(days=21)

        # Archive rolled-back / deprecated / chronically failing external playbooks
        playbooks = await self.repo.list_world_items(kind="external_playbook")
        for row in playbooks:
            st = str(row.get("status") or "").lower()
            if st == "archived":
                continue
            val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
            upd = _parse_dt(val.get("updated_at")) or _parse_dt(row.get("updated_at")) or _parse_dt(row.get("created_at"))
            stale_failing = (
                upd is not None
                and upd < cutoff_21d
                and int(val.get("failure_count") or 0) >= 3
                and int(val.get("success_count") or 0) == 0
            )
            if st in {"rolled_back", "deprecated", "stale"} or val.get("active_version") == 0 or stale_failing:
                await self.repo.upsert_world_item(
                    kind="external_playbook",
                    key=row["key"],
                    value={**val, "archived_reason": "obsolete_rule_sleep_gc", "archived_at": cur_now.isoformat()},
                    status="archived",
                    source="sleep_consolidation",
                )
                rules_cleaned += 1

        # Archive stale refuted/inconclusive hypotheses (>14d)
        hyps = await self.repo.list_world_items(kind="hypothesis")
        for row in hyps:
            st = str(row.get("status") or "").lower()
            if st not in {"refuted", "inconclusive"}:
                continue
            val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
            upd = _parse_dt(val.get("updated_at")) or _parse_dt(val.get("created_at")) or _parse_dt(row.get("updated_at")) or _parse_dt(row.get("created_at"))
            if upd is not None and upd < cutoff_14d:
                await self.repo.upsert_world_item(
                    kind="hypothesis",
                    key=row["key"],
                    value={**val, "archived_reason": f"stale_{st}_sleep_gc"},
                    status="archived",
                    source="sleep_consolidation",
                )
                rules_cleaned += 1

        # Expire stale unanswered outreach cards (>7d)
        cards = await self.repo.list_world_items(kind="human_outreach_card", status="open")
        for row in cards:
            val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
            upd = _parse_dt(val.get("updated_at")) or _parse_dt(val.get("created_at")) or _parse_dt(row.get("updated_at")) or _parse_dt(row.get("created_at"))
            if upd is not None and upd < cutoff_7d:
                await self.repo.upsert_world_item(
                    kind="human_outreach_card",
                    key=row["key"],
                    value={**val, "expired_at": cur_now.isoformat()},
                    status="expired",
                    source="sleep_consolidation",
                )
                rules_cleaned += 1

        return skills_tidied, drafts_expired, rules_cleaned

    async def _phase3_goals_and_ideas(
        self, cur_now: datetime, current_metrics: dict[str, Any]
    ) -> tuple[int, int, int]:
        goals_eval = 0
        goals_pruned = 0
        ideas_tidied = 0

        if self.value_evaluator is not None:
            ev = await self.value_evaluator.evaluate_all_active(current_metrics, now=cur_now)
            goals_eval = int(ev.get("evaluated") or 0)
            goals_pruned = int(ev.get("pruned") or 0)

        cutoff_14d = cur_now - timedelta(days=14)
        ideas = await self.repo.list_world_items(kind="idea_pool", status="open")
        seen_texts: set[str] = set()
        for row in ideas:
            val = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
            norm_txt = " ".join(str(val.get("text") or "").strip().lower().split())
            cr = _parse_dt(val.get("created_at")) or _parse_dt(row.get("created_at"))
            if norm_txt and norm_txt in seen_texts:
                await self.repo.upsert_world_item(
                    kind="idea_pool",
                    key=row["key"],
                    value={**val, "archived_reason": "duplicate_during_sleep"},
                    status="archived",
                    source="sleep_consolidation",
                )
                ideas_tidied += 1
                continue
            if norm_txt:
                seen_texts.add(norm_txt)
            if cr is not None and cr < cutoff_14d:
                await self.repo.upsert_world_item(
                    kind="idea_pool",
                    key=row["key"],
                    value={**val, "archived_reason": "ttl_14d_expired"},
                    status="archived",
                    source="sleep_consolidation",
                )
                ideas_tidied += 1

        return goals_eval, goals_pruned, ideas_tidied

    async def _phase4_workspace_hygiene(self, cur_now: datetime) -> int:
        if not self.workspace_root.is_dir():
            return 0
        active_tasks = await self.repo.list_tasks(
            statuses=[
                TaskStatus.QUEUED.value,
                TaskStatus.PENDING.value,
                TaskStatus.DISPATCHING.value,
                TaskStatus.DISPATCHED.value,
                TaskStatus.RUNNING.value,
                TaskStatus.VERIFYING.value,
                TaskStatus.RETRY_WAIT.value,
            ],
            limit=100,
        )
        active_ws = {str(Path(str(t["workspace"])).resolve()) for t in active_tasks if t.get("workspace")}
        cutoff_epoch = (cur_now - timedelta(days=7)).timestamp()
        reclaimed = 0

        for child in sorted(self.workspace_root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name in _PROTECTED_WORKSPACE_DIRS:
                continue
            resolved_str = str(child.resolve())
            if resolved_str in active_ws:
                continue
            try:
                is_empty = not any(child.iterdir())
                mtime = child.stat().st_mtime
                if is_empty or mtime < cutoff_epoch:
                    sz = _dir_size_bytes(child)
                    shutil.rmtree(child, ignore_errors=True)
                    if not child.exists():
                        reclaimed += max(sz, 0)
            except OSError:
                continue
        return reclaimed

    async def run_sleep_cycle(
        self,
        *,
        trigger_reason: str = "drives_satisfied",
        current_metrics: dict[str, Any] | None = None,
        preempt_check_fn: Callable[[], Awaitable[str | None] | str | None] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cur_now = _ensure_utc(now or utcnow())
        t0 = time.monotonic()
        deadline = t0 + self.max_duration_seconds
        run_key = f"sleep:{cur_now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        run_row = await self.repo.create_sleep_run(
            run_key=run_key,
            trigger_reason=str(trigger_reason or "drives_satisfied")[:64],
            started_at=cur_now,
        )
        run_id = uuid.UUID(run_row["id"])

        memories_compacted = 0
        skills_tidied = 0
        drafts_expired = 0
        rules_cleaned = 0
        goals_evaluated = 0
        goals_pruned = 0
        ideas_tidied = 0
        bytes_reclaimed = 0
        status = "COMPLETED"
        preempted_by: str | None = None
        completed_phases: list[str] = []

        try:
            for phase_name in ("memory_hygiene", "skill_gc", "goals_and_ideas", "workspace_hygiene"):
                preempt = await self._check_preemption(preempt_check_fn, deadline)
                if preempt is not None:
                    status = "PREEMPTED"
                    preempted_by = preempt
                    break

                if phase_name == "memory_hygiene":
                    memories_compacted = await self._phase1_memory_and_world_hygiene(cur_now)
                elif phase_name == "skill_gc":
                    skills_tidied, drafts_expired, rules_cleaned = await self._phase2_skill_and_rule_gc(cur_now)
                elif phase_name == "goals_and_ideas":
                    goals_evaluated, goals_pruned, ideas_tidied = await self._phase3_goals_and_ideas(
                        cur_now, dict(current_metrics or {})
                    )
                elif phase_name == "workspace_hygiene":
                    bytes_reclaimed = await self._phase4_workspace_hygiene(cur_now)

                completed_phases.append(phase_name)
        except Exception as exc:
            status = "FAILED"
            logger.exception("v6.sleep.failed", run_key=run_key, error=str(exc))

        duration = round(max(0.0, time.monotonic() - t0), 3)
        summary = {
            "completed_phases": completed_phases,
            "ideas_tidied": ideas_tidied,
            "drafts_expired": drafts_expired,
            "rules_cleaned": rules_cleaned,
            "preempted_by_tier": preempted_by,
        }
        ended_at = _ensure_utc(now or utcnow())
        updated = await self.repo.update_sleep_run(
            run_id,
            status=status,
            preempted_by_tier=preempted_by,
            memories_compacted=memories_compacted,
            skills_tidied=skills_tidied,
            goals_evaluated=goals_evaluated,
            goals_pruned=goals_pruned,
            bytes_reclaimed=bytes_reclaimed,
            duration_seconds=duration,
            summary=summary,
            ended_at=ended_at,
        )
        await self.repo.log_event(
            "v6.sleep.completed" if status == "COMPLETED" else "v6.sleep.ended",
            message=(
                f"Sleep consolidation {run_key} ({status}): "
                f"memories={memories_compacted}, skills={skills_tidied}, rules={rules_cleaned}, "
                f"goals_eval={goals_evaluated}, pruned={goals_pruned}, reclaimed={bytes_reclaimed}B"
            ),
            payload=updated or summary,
        )
        return updated or {"id": str(run_id), "run_key": run_key, "status": status, **summary}
