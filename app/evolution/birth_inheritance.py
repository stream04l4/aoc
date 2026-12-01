"""V6.1 Post-Birth Cultural Inheritance Hook (production-only memory & skill sync)."""

from __future__ import annotations

import ast
import hashlib
import subprocess
from pathlib import Path
from typing import Any

from app.core.config import PROJECT_ROOT
from app.core.enums import MemoryType
from app.observability.logging import get_logger
from app.perception.interfaces import utcnow
from app.storage.repository import StateRepository

logger = get_logger("aoc.evolution.birth_inheritance")


def _resolve_head_commit(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return ""


class BirthInheritanceHook:
    """Connects a newly promoted genotype (`public` schema) with all maternal memories & skills.

    NEVER executes inside an ephemeral `aoc_womb_*` blank-slate incubator container.
    """

    def __init__(
        self,
        *,
        repo: StateRepository,
        skill_registry: Any = None,
        priority_arbiter: Any = None,
        memory_manager: Any = None,
        self_model: Any = None,
        repo_root: str | Path = PROJECT_ROOT,
        workspace_root: str | Path = "/home/ubuntu/aoc-workspaces",
        schema_name: str = "public",
        git_commit: str | None = None,
    ) -> None:
        self.repo = repo
        self.skill_registry = skill_registry
        self.priority_arbiter = priority_arbiter
        self.memory_manager = memory_manager
        self.self_model = self_model
        self.repo_root = Path(repo_root).resolve()
        self.workspace_root = Path(workspace_root).resolve()
        self.schema_name = str(schema_name or "public").strip()
        self._explicit_commit = git_commit

    def _audit_skill_source(self, skill_row: dict[str, Any]) -> tuple[bool, str]:
        """Non-destructive AST syntax & entry-symbol compatibility check for maternal skill."""
        src_path = str(skill_row.get("artifact_path") or "").strip()
        if not src_path:
            return True, "metadata_only"
        cand = Path(src_path)
        if not cand.is_absolute():
            cand_ws = self.workspace_root / cand
            cand_repo = self.repo_root / cand
            cand = cand_ws if cand_ws.exists() else cand_repo
        if cand.is_dir():
            cand = cand / "skill.py"
        if not cand.is_file():
            return True, "path_not_local_skip"
        try:
            tree = ast.parse(cand.read_text(encoding="utf-8", errors="replace"), filename=str(cand))
            has_callable = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in tree.body)
            return (True, "ok") if has_callable else (False, "no_top_level_function")
        except SyntaxError as exc:
            return False, f"syntax_error:{exc.msg}"
        except Exception as exc:
            return False, f"ast_error:{exc}"

    async def run_if_new_generation(self, *, force: bool = False) -> dict[str, Any]:
        """Idempotently run cultural inheritance check once per promoted production commit."""
        if self.schema_name != "public":
            return {"skipped": True, "reason": f"non_public_schema:{self.schema_name}"}

        head_commit = (self._explicit_commit or "").strip() or _resolve_head_commit(self.repo_root)
        if not head_commit:
            return {"skipped": True, "reason": "commit_unknown"}

        state_rows = await self.repo.list_world_items(kind="birth_inheritance_state")
        prev = next(
            (dict(r.get("value") or {}) for r in state_rows if r.get("key") == "primary" and isinstance(r.get("value"), dict)),
            {},
        )
        if not force and prev.get("last_commit") == head_commit:
            return {"skipped": True, "idempotent": True, "last_commit": head_commit}

        now = utcnow()
        memories_total = 0
        for mt in MemoryType:
            memories_total += int(await self.repo.count_memories(mt.value))
        topics_open = len(await self.repo.list_world_items(kind="knowledge_topic", status="open"))
        active_sgs = len(await self.repo.list_strategic_goals(statuses=("ACTIVE",), limit=20))

        skills = await self.repo.list_skills(status="VALIDATED", limit=200)
        compatible_skills = 0
        needs_refactor: list[dict[str, Any]] = []
        for sk in skills:
            ok, reason = self._audit_skill_source(sk)
            if ok:
                compatible_skills += 1
            else:
                needs_refactor.append(
                    {
                        "skill_key": sk.get("skill_key"),
                        "canonical_name": sk.get("canonical_name"),
                        "reason": reason,
                    }
                )
                await self.repo.upsert_world_item(
                    kind="skill_refactor_queue",
                    key=f"refactor:{sk.get('canonical_name') or sk.get('skill_key')}",
                    value={
                        "skill_key": sk.get("skill_key"),
                        "canonical_name": sk.get("canonical_name"),
                        "reason": f"Post-birth compatibility check: {reason}",
                        "target_generalization": "Adapt skill compatibility to newly evolved AOC core",
                        "priority": 2,
                        "enqueued_at": now.isoformat(),
                    },
                    status="open",
                    source="birth_inheritance",
                )
                if self.priority_arbiter is not None and hasattr(self.priority_arbiter, "enqueue_idea"):
                    try:
                        await self.priority_arbiter.enqueue_idea(
                            f"出生后兼容重构技能 {sk.get('canonical_name') or sk.get('skill_key')} ({reason})",
                            sender="aoc:birth_inheritance",
                            source="birth_inheritance",
                            origin="self_evolution",
                            category="capability_leverage",
                            now=now,
                        )
                    except Exception:
                        pass

        # Record generational inheritance memory WITHOUT ever deleting maternal skills/memories
        born_rows = await self.repo.list_womb_incubations(stages=("BORN",), limit=1)
        latest_born = born_rows[0] if born_rows else None
        mem_text = (
            f"[Generation Birth Inheritance] 新一代基因 ({head_commit[:12]}) 完成上线接入母体生产大脑与记忆体："
            f"已继承长期记忆 {memories_total} 条、活跃衍生目标 {active_sgs} 个、开放知识主题 {topics_open} 个，"
            f"已验证技能 {len(skills)} 个（兼容可用 {compatible_skills} 个，待微调重构 {len(needs_refactor)} 个）。"
        )
        try:
            await self.repo.add_memory_index(
                title=f"Generation Birth Inheritance ({head_commit[:12]})",
                summary=mem_text,
                content_hash=hashlib.sha256(mem_text.encode("utf-8")).hexdigest()[:64],
                memory_type="episodic",
                importance=0.85,
                source="birth_inheritance",
            )
        except Exception as exc:
            logger.warning("birth_inheritance.memory_write_failed", error=str(exc))

        report = {
            "last_commit": head_commit,
            "previous_commit": prev.get("last_commit"),
            "inherited_at": now.isoformat(),
            "memories_inherited": memories_total,
            "validated_skills_total": len(skills),
            "compatible_skills": compatible_skills,
            "needs_refactor_skills": needs_refactor,
            "active_strategic_goals": active_sgs,
            "open_knowledge_topics": topics_open,
            "latest_born_embryo": latest_born.get("embryo_key") if latest_born else None,
        }
        await self.repo.upsert_world_item(
            kind="birth_inheritance_state",
            key="primary",
            value=report,
            status="active",
            source="birth_inheritance",
        )
        if latest_born is not None:
            await self.repo.update_womb_incubation(
                latest_born["embryo_key"],
                birth_inheritance_report=report,
            )

        await self.repo.log_event(
            "v61.birth_inheritance.completed",
            message=f"Inherited {memories_total} memories & {compatible_skills}/{len(skills)} skills for {head_commit[:12]}",
            payload=report,
        )
        return report
