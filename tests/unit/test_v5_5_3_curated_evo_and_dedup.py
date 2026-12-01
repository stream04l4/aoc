"""V5.5.3 unit tests: curated LLM timeout classification, retry compaction, meta degradation, and self-edit queue dedup."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.cognition.context_compactor import shorten_context_for_retry
from app.cognition.gateway import LLMGateway
from app.cognition.interfaces import (
    ActionPlan,
    AssessmentResult,
    BrainError,
    BrainInterface,
    BrainSchemaError,
    EvaluationResult,
    GoalProposal,
)
from app.cognition.llm_adapter import BrainTimeoutError, OpenAICompatibleLLMAdapter
from app.cognition.meta_reflection import MetaReflectionManager
from app.core.config import BudgetSettings, LLMSettings
from app.evolution.constitution_guard import CONSTITUTIONAL_FILES, ConstitutionGuard
from app.evolution.proposal_manager import ProposalManager
from app.evolution.repository import EvolutionRepository
from app.evolution.self_edit import SelfEditManager
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository

PROJECT_ROOT = Path(__file__).resolve().parents[2]


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test")
    _git(repo_dir, "config", "user.email", "test@aoc.local")
    for rel in CONSTITUTIONAL_FILES:
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((PROJECT_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
    (repo_dir / "app" / "cognition").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "cognition" / "brain.py").write_text("# baseline brain\n", encoding="utf-8")
    (repo_dir / "app" / "cognition" / "preflight.py").write_text("# baseline preflight\n", encoding="utf-8")
    (repo_dir / "app" / "skills").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "skills" / "runtime.py").write_text("# baseline runtime\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "baseline main")
    return _git(repo_dir, "rev-parse", "HEAD").stdout.strip()


def test_shorten_context_for_retry_preserves_essentials_and_does_not_mutate():
    original_mem = [{"title": f"M{i}", "summary": "x" * 240} for i in range(6)]
    payload = {
        "drives": [
            {"drive_type": "survival", "notes": "n" * 200},
            {"drive_type": "curiosity", "notes": "m" * 200},
            {"drive_type": "reproduction", "notes": "r" * 200},
        ],
        "decision": {"selected_drive": "curiosity", "rationale": "y" * 200},
        "memories": original_mem,
        "external_events": [{"title": f"E{i}", "summary": "z" * 200} for i in range(5)],
        "hint": "h" * 200,
    }
    compacted = shorten_context_for_retry(payload, keep_items=2, max_item_chars=50)

    # Original payload is untouched
    assert len(payload["memories"]) == 6
    assert len(payload["memories"][0]["summary"]) == 240

    # Decision essentials preserve all list elements while trimming long string fields
    assert len(compacted["drives"]) == 3
    assert len(compacted["drives"][0]["notes"]) == 50
    assert len(compacted["decision"]["rationale"]) == 50
    assert len(compacted["hint"]) == 50

    # Background lists are capped to keep_items with trimmed string fields
    assert len(compacted["memories"]) == 2
    assert len(compacted["memories"][0]["summary"]) == 50
    assert len(compacted["external_events"]) == 2


@pytest.mark.asyncio
async def test_adapter_and_gateway_classify_timeouts_and_compact_empty_retries():
    # 1. Timeout exception -> BrainTimeoutError + gateway http_timeout_count incremented
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as t_client:
        adapter = OpenAICompatibleLLMAdapter(
            LLMSettings(base_url="http://mock/v1", model="m1", max_schema_retries=1),
            http_client=t_client,
        )
        gw = LLMGateway(
            LLMSettings(base_url="http://mock/v1", model="m1", max_schema_retries=1),
            BudgetSettings(),
            adapter=adapter,
        )
        with pytest.raises(BrainTimeoutError):
            await gw.complete_structured("plan", "sys", {"k": 1}, AssessmentResult)
        assert gw.http_timeout_count == 1
        assert gw.snapshot_metrics()["http_timeout_count"] == 1

    # 2. HTTP 500 error -> generic BrainError (NOT BrainTimeoutError), counter stays 0
    def _err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "server error"}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_err_handler)) as e_client:
        adapter_e = OpenAICompatibleLLMAdapter(
            LLMSettings(base_url="http://mock/v1", model="m1", max_schema_retries=0),
            http_client=e_client,
        )
        gw_e = LLMGateway(
            LLMSettings(base_url="http://mock/v1", model="m1", max_schema_retries=0),
            BudgetSettings(),
            adapter=adapter_e,
        )
        with pytest.raises(BrainError) as exc_info:
            await gw_e.complete_structured("assess", "sys", {}, AssessmentResult)
        assert not isinstance(exc_info.value, BrainTimeoutError)
        assert gw_e.http_timeout_count == 0

    # 3. empty_content retry shortens background payload in messages[1], whereas validation_error keeps full payload
    sent_payloads: list[list[dict[str, str]]] = []
    call_idx = {"n": 0}

    def _retry_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body["messages"])
        call_idx["n"] += 1
        content = "" if call_idx["n"] == 1 else json.dumps({"summary": "ok_after_compact", "confidence": 0.9})
        return httpx.Response(
            200,
            json={
                "model": "m1",
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"total_tokens": 25},
            },
            request=request,
        )

    big_payload = {
        "drives": [{"drive_type": "curiosity", "notes": "d" * 200}],
        "memories": [{"title": f"M{i}", "summary": "mem_" + ("x" * 200)} for i in range(6)],
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(_retry_handler)) as r_client:
        adapter_r = OpenAICompatibleLLMAdapter(
            LLMSettings(base_url="http://mock/v1", model="m1", max_schema_retries=1),
            http_client=r_client,
        )
        res = await adapter_r.complete_structured("assess", "sys", big_payload, AssessmentResult)
        assert res.summary == "ok_after_compact"
        assert len(sent_payloads) == 2
        # Original caller dict unchanged; second call's base user message is strictly shorter
        assert len(big_payload["memories"]) == 6
        assert len(sent_payloads[1][1]["content"]) < len(sent_payloads[0][1]["content"])
        rebuilt_ctx = json.loads(sent_payloads[1][1]["content"])
        assert len(rebuilt_ctx["memories"]) == 2
        assert len(rebuilt_ctx["drives"]) == 1

    # validation_error (valid JSON missing required field `summary`) preserves full payload
    val_payloads: list[list[dict[str, str]]] = []
    val_idx = {"n": 0}

    def _val_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        val_payloads.append(body["messages"])
        val_idx["n"] += 1
        content = '{"confidence": "not-a-float"}' if val_idx["n"] == 1 else '{"summary": "fixed", "confidence": 0.8}'
        return httpx.Response(
            200,
            json={
                "model": "m1",
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"total_tokens": 10},
            },
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_val_handler)) as v_client:
        adapter_v = OpenAICompatibleLLMAdapter(
            LLMSettings(base_url="http://mock/v1", model="m1", max_schema_retries=1),
            http_client=v_client,
        )
        res_v = await adapter_v.complete_structured("assess", "sys", big_payload, AssessmentResult)
        assert res_v.summary == "fixed"
        assert len(json.loads(val_payloads[1][1]["content"])["memories"]) == 6


@pytest.mark.asyncio
async def test_meta_reflection_degrades_gracefully_on_brain_error(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'meta_deg.db'}")
    await _init_db(db)

    class _FailingReflectBrain(BrainInterface):
        async def assess(self, observation, memories, drives):
            return AssessmentResult(summary="ok")

        async def generate_goal(self, context):
            return GoalProposal(should_act=False)

        async def plan(self, context):
            return ActionPlan(should_execute=False)

        async def evaluate(self, context):
            return EvaluationResult(goal_achieved=True, summary="ok")

        async def reflect_on_system(self, context):
            raise BrainTimeoutError("simulated LLM read timeout")

    try:
        repo = StateRepository(db)
        mgr = MetaReflectionManager(repo=repo, brain=_FailingReflectBrain(), enabled=True)
        out = await mgr.run_if_due(force=True)
        assert out["triggered"] is True
        assert out["degraded"] is True
        assert "timeout" in out["reason"].lower()
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_self_edit_queue_deduplicates_open_queue_and_unmerged_branch_commits(tmp_path: Path):
    repo_dir = tmp_path / "repo"
    main_sha = _init_git_repo(repo_dir)
    _git(repo_dir, "checkout", "-b", "evo/auto", main_sha)
    (repo_dir / "app" / "cognition" / "brain.py").write_text("# evolved brain\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "evo brain output guard")
    evo_sha = _git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    _git(repo_dir, "checkout", "main")

    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'se_dedup.db'}")
    await _init_db(db)

    class _DummyBrain(BrainInterface):
        async def assess(self, observation, memories, drives):
            return AssessmentResult(summary="ok")

        async def generate_goal(self, context):
            return GoalProposal(should_act=False)

        async def plan(self, context):
            return ActionPlan(should_execute=False)

        async def evaluate(self, context):
            return EvaluationResult(goal_achieved=True, summary="ok")

    try:
        state_repo = StateRepository(db)
        evo_repo = EvolutionRepository(db)
        guard = ConstitutionGuard(repo_root=repo_dir, policy_mode="wide_open")
        pm = ProposalManager(evo_repo=evo_repo, state_repo=state_repo, constitution_guard=guard)
        mgr = SelfEditManager(
            evo_repo=evo_repo,
            state_repo=state_repo,
            proposal_manager=pm,
            constitution_guard=guard,
            brain=_DummyBrain(),
            repo_root=repo_dir,
            workspace_root=tmp_path / "ws",
            enabled=True,
            auto_approve_enabled=True,
            policy_mode="wide_open",
            target_branch="evo/auto",
            cooldown_minutes=0,
        )

        # 1. Seed an unmerged pending_commit on evo/auto touching app/cognition/brain.py
        await mgr._update_state(
            {
                "pending_commits": [
                    {
                        "proposal_key": "evo-g1-aaaa1111",
                        "title": "加固计划与目标生成的大模型输出保护",
                        "commit_sha": evo_sha[:12],
                        "changed_files": ["app/cognition/brain.py", "app/cognition/preflight.py"],
                        "restart_required": True,
                    }
                ]
            }
        )

        # Duplicate against unmerged commit by target_files overlap -> skipped!
        d1 = await mgr.enqueue_self_edit(
            title="全新措辞的任务标题",
            target_files=["app/cognition/brain.py", "tests/unit/test_new_thing.py"],
            desired_change="Add another output guard",
        )
        assert d1["enqueued"] is False
        assert d1["deduplicated"] is True
        assert d1["skipped_reason"] == "duplicate_pending_commit"

        # Duplicate via apply_direct_change_and_self_approve -> mode='deduplicated_skip'
        l2_dup = await mgr.apply_direct_change_and_self_approve(
            title="大模型输出保护加固计划与目标生成",
            target_files=["app/core/other_file.py"],
            reason="repeated schema retries",
        )
        assert l2_dup["ok"] is True
        assert l2_dup["mode"] == "deduplicated_skip"
        assert l2_dup["deduplicated"] is True

        # Distinct target & title enqueues cleanly
        ok_enq = await mgr.enqueue_self_edit(
            title="优化技能运行时缓存清理",
            target_files=["app/skills/runtime.py"],
            desired_change="Improve skill runtime cleanup",
        )
        assert ok_enq["enqueued"] is True

        # Duplicate against already-open queue item -> skipped!
        d2 = await mgr.enqueue_self_edit(
            title="技能运行时缓存清理加固",
            target_files=["app/skills/runtime.py", "tests/unit/test_rt.py"],
        )
        assert d2["enqueued"] is False
        assert d2["deduplicated"] is True
        assert d2["skipped_reason"] == "duplicate_open_queue"

        # allow_duplicate=True bypasses dedup
        forced = await mgr.enqueue_self_edit(
            title="技能运行时缓存清理加固",
            target_files=["app/skills/runtime.py"],
            allow_duplicate=True,
        )
        assert forced["enqueued"] is True

        # Dedup events recorded cleanly
        dedup_evs = await state_repo.list_events(limit=10, event_type="self_edit.enqueue_deduplicated")
        assert len(dedup_evs) == 3

        # 2. Reset evo/auto to main (simulating clean reset after curation) -> pending_commit no longer blocks!
        _git(repo_dir, "branch", "-f", "evo/auto", main_sha)
        after_reset = await mgr.enqueue_self_edit(
            title="全新输出修复机制",
            target_files=["app/cognition/brain.py"],
        )
        assert after_reset["enqueued"] is True
    finally:
        await db.dispose()
