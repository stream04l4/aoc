"""V6.1 M4 tests: autonomous promotion guards, watchdog auto-rollback & post-birth cultural inheritance hook."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.evolution.birth_inheritance import BirthInheritanceHook
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository
from app.verifier.protocol import WombPromoteRequest
from app.verifier.service import CandidateVerifierManager


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@pytest.mark.asyncio
async def test_v61_m4_promote_dirty_tree_guard_and_watchdog_pass_vs_rollback(tmp_path: Path):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True)
    git_calls: list[list[str]] = []
    docker_calls: list[list[str]] = []
    dirty_flag = {"dirty": True}
    health_ok_flag = {"ok": True}

    async def _fake_git(_cwd: Path, args: list[str]):
        git_calls.append(args)
        if args == ["status", "--porcelain"]:
            return (0, " M README.md\n" if dirty_flag["dirty"] else "", "")
        if args[:1] == ["rev-parse"]:
            return (0, "parentsha123456", "")
        return (0, "ok", "")

    async def _fake_docker(args: list[str]):
        docker_calls.append(args)
        if args[:2] == ["inspect", "--format"]:
            return (0, "0 false true" if health_ok_flag["ok"] else "2 false true", "")
        return (0, "", "")

    def _fake_http(**_kw):
        def _handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/health":
                if health_ok_flag["ok"]:
                    return httpx.Response(200, json={"status": "ok", "database": "ok"})
                return httpx.Response(503, json={"status": "down"})
            return httpx.Response(200, json={})

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    sim_t = [0.0]

    def _sim_clock() -> float:
        return sim_t[0]

    async def _sim_sleep(s: float):
        sim_t[0] += float(s)

    mgr = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=tmp_path / "instances",
        pg_host_db_url=f"sqlite+aiosqlite:///{tmp_path / 'unused.db'}",
        git_fn=_fake_git,
        docker_fn=_fake_docker,
        http_client_factory=_fake_http,
        sleep_fn=_sim_sleep,
        clock_fn=_sim_clock,
        schema_drop_fn=lambda _s: True,
        schema_exists_fn=lambda _s: False,
    )
    mgr._womb_records["womb-gen1-aabbccdd"] = {
        "embryo_key": "womb-gen1-aabbccdd",
        "generation": 1,
        "resolved_commit": "evocommit999",
        "changed_files": ["app/cognition/brain.py"],
        "stage": "EVALUATING",
        "fitness_comparison": {"embryo_total": 90.0, "parent_total": 82.0, "total_delta": 8.0},
    }

    # 1. Reject dirty working tree
    rej = await mgr.womb_promote("womb-gen1-aabbccdd", WombPromoteRequest(watchdog_seconds=15))
    assert rej.accepted is False
    assert "dirty_working_tree" in (rej.error or "")

    # 2. Clean tree -> Watchdog PASS -> BORN
    dirty_flag["dirty"] = False
    ok_promo = await mgr.womb_promote(
        "womb-gen1-aabbccdd", WombPromoteRequest(parent_commit="parentsha123456", watchdog_seconds=15, force_when_busy=True)
    )
    assert ok_promo.accepted is True
    wd_rep = await mgr._watchdog_tasks["womb-gen1-aabbccdd"]
    assert wd_rep["passed"] is True
    assert mgr._womb_records["womb-gen1-aabbccdd"]["stage"] == "BORN"

    # 3. Simulate unstable container during watchdog -> Automatic ROLLED_BACK
    mgr._womb_records["womb-gen2-11223344"] = {
        "embryo_key": "womb-gen2-11223344",
        "generation": 2,
        "resolved_commit": "badevocommit",
        "changed_files": ["app/cognition/brain.py"],
        "stage": "EVALUATING",
    }
    health_ok_flag["ok"] = False
    bad_promo = await mgr.womb_promote(
        "womb-gen2-11223344", WombPromoteRequest(parent_commit="parentsha123456", watchdog_seconds=15, force_when_busy=True)
    )
    assert bad_promo.accepted is True
    wd_fail = await mgr._watchdog_tasks["womb-gen2-11223344"]
    assert wd_fail["passed"] is False
    assert wd_fail["rollback"]["rolled_back"] is True
    assert mgr._womb_records["womb-gen2-11223344"]["stage"] == "ROLLED_BACK"
    assert any(args[:2] == ["reset", "--hard"] for args in git_calls)


@pytest.mark.asyncio
async def test_v61_m4_post_birth_inheritance_hook_audits_skills_and_skips_non_public(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v61_m4_inh.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        ws_root = tmp_path / "ws"
        ws_root.mkdir(parents=True)

        good_sk = ws_root / "good_skill.py"
        good_sk.write_text("def run(x):\n    return x\n", encoding="utf-8")
        bad_sk = ws_root / "bad_skill.py"
        bad_sk.write_text("def broken(:\n", encoding="utf-8")

        await repo.add_memory_index(
            title="Maternal experience",
            summary="Maternal experience #1",
            content_hash="hash_maternal_1",
            memory_type="episodic",
            importance=0.8,
            source="parent",
        )
        await repo.create_or_update_skill(
            skill_key="sk.good", version="1.0.0", capability_key="cap.good", artifact_path=str(good_sk), status="VALIDATED"
        )
        await repo.create_or_update_skill(
            skill_key="sk.bad", version="1.0.0", capability_key="cap.bad", artifact_path=str(bad_sk), status="VALIDATED"
        )

        # Non-public womb schema must NEVER run birth inheritance
        womb_hook = BirthInheritanceHook(repo=repo, workspace_root=ws_root, schema_name="aoc_womb_12345678", git_commit="sha_new_1")
        womb_res = await womb_hook.run_if_new_generation()
        assert womb_res["skipped"] is True

        # Production public schema inherits maternal memories & skills without deleting anything
        prod_hook = BirthInheritanceHook(repo=repo, workspace_root=ws_root, schema_name="public", git_commit="sha_new_1")
        res1 = await prod_hook.run_if_new_generation()
        assert res1["memories_inherited"] == 1
        assert res1["validated_skills_total"] == 2
        assert res1["compatible_skills"] == 1
        assert len(res1["needs_refactor_skills"]) == 1
        assert res1["needs_refactor_skills"][0]["skill_key"] == "sk.bad"

        # Maternal skills stay VALIDATED, while broken skill gets queued for refactor
        assert len(await repo.list_skills(status="VALIDATED")) == 2
        ref_q = await repo.list_world_items(kind="skill_refactor_queue", status="open")
        assert len(ref_q) == 1

        # Idempotent on same commit
        res2 = await prod_hook.run_if_new_generation()
        assert res2["skipped"] is True and res2["idempotent"] is True
    finally:
        await db.dispose()
