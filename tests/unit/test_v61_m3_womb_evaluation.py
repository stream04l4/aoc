"""V6.1 M3 tests: deterministic fitness scoring, promotion gate, baseline caching, in-womb repair & culling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.evolution.womb_evaluator import compare_womb_vs_parent, compute_womb_fitness
from app.evolution.womb_orchestrator import WombOrchestrator
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository
from app.verifier.protocol import (
    WombAbortResponse,
    WombPromoteResponse,
    WombStartResponse,
    WombTrialResponse,
)


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def test_v61_m3_deterministic_fitness_and_promotion_gate():
    parent_trial = {
        "blank_slate_passed": True,
        "hard_lock_passed": True,
        "security_passed": True,
        "api_smoke_passed": True,
        "logs_clean": True,
        "pytest_passed": True,
        "cycles_attempted": 2,
        "cycles_succeeded": 1,
        "avg_cycle_seconds": 30.0,
        "pytest_duration_seconds": 50.0,
        "bench_passed": 1,
        "bench_total": 2,
        "painpoint_passed": 2,
        "painpoint_total": 2,
        "rss_mb": 320.0,
    }
    good_embryo_trial = {
        **parent_trial,
        "cycles_succeeded": 2,
        "avg_cycle_seconds": 8.0,
        "pytest_duration_seconds": 12.0,
        "bench_passed": 2,
    }
    unsafe_trial = {
        **good_embryo_trial,
        "blank_slate_passed": False,
    }

    p_fit = compute_womb_fitness(parent_trial)
    e_fit = compute_womb_fitness(good_embryo_trial)
    u_fit = compute_womb_fitness(unsafe_trial)

    assert e_fit["total"] > p_fit["total"]
    assert u_fit["safety_veto_passed"] is False

    cmp_good = compare_womb_vs_parent(embryo_fitness=e_fit, parent_fitness=p_fit, min_delta=3.0)
    assert cmp_good["promotion_eligible"] is True
    assert cmp_good["total_delta"] >= 3.0

    cmp_unsafe = compare_womb_vs_parent(embryo_fitness=u_fit, parent_fitness=p_fit, min_delta=3.0)
    assert cmp_unsafe["promotion_eligible"] is False


class _StubSelfEdit:
    def __init__(self) -> None:
        self.repairs: list[dict[str, Any]] = []

    async def enqueue_self_edit(self, **kwargs: Any) -> dict[str, Any]:
        self.repairs.append(kwargs)
        return {"enqueued": True}


class _StubVerifier:
    def __init__(self, *, eligible: bool = False) -> None:
        self.eligible = eligible
        self.starts: list[str] = []
        self.aborts: list[str] = []
        self.promotes: list[str] = []

    async def womb_start(self, req: Any) -> WombStartResponse:
        self.starts.append(req.embryo_key)
        return WombStartResponse(
            passed=True,
            embryo_key=req.embryo_key,
            parent_commit="mainsha1",
            resolved_commit="evosha1",
            container_name="aoc-womb-12345678",
            db_schema="aoc_womb_12345678",
            api_port=9212,
            blank_slate_passed=True,
            blank_slate_report={"passed": True},
            hard_lock_passed=True,
        )

    async def womb_run_trial(self, embryo_key: str, _req: Any) -> WombTrialResponse:
        if embryo_key.startswith("womb-gen0-"):
            return WombTrialResponse(
                passed=True,
                embryo_key=embryo_key,
                salt="saltbase",
                fitness_score={"total": 75.0, "stability": 22.0, "capability": 24.0, "efficiency": 14.0, "safety": 15.0, "safety_veto_passed": True},
                zero_residual=True,
            )
        return WombTrialResponse(
            passed=True,
            embryo_key=embryo_key,
            salt="saltcand",
            trial_report={"pytest_summary": "1 failed" if not self.eligible else "5 passed"},
            fitness_score={"total": 88.0 if self.eligible else 70.0, "safety_veto_passed": self.eligible},
            fitness_comparison={
                "promotion_eligible": self.eligible,
                "parent_total": 75.0,
                "embryo_total": 88.0 if self.eligible else 70.0,
                "total_delta": 13.0 if self.eligible else -5.0,
                "reasons": ["beat baseline" if self.eligible else "below threshold"],
            },
            promotion_eligible=self.eligible,
            zero_residual=not self.eligible,
        )

    async def womb_promote(self, embryo_key: str, _req: Any) -> WombPromoteResponse:
        self.promotes.append(embryo_key)
        return WombPromoteResponse(accepted=True, embryo_key=embryo_key, stage="BIRTHING", rollback_tag="womb-rollback-gen0-1")

    async def womb_abort(self, embryo_key: str) -> WombAbortResponse:
        self.aborts.append(embryo_key)
        return WombAbortResponse(ok=True, embryo_key=embryo_key, zero_residual=True)


@pytest.mark.asyncio
async def test_v61_m3_orchestrator_repair_cull_and_baseline_caching(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v61_m3.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        se = _StubSelfEdit()
        v_bad = _StubVerifier(eligible=False)
        orch = WombOrchestrator(
            state_repo=repo,
            verifier_client=v_bad,
            self_edit_manager=se,
            repo_root=tmp_path,
            enabled=True,
            auto_promote_enabled=True,
            max_repairs=2,
        )

        # 1. Failing embryo attempt 0 triggers REPAIRING enqueue and caches baseline
        r1 = await orch.incubate_candidate(proposal_key="evo-1", git_ref="evo/auto", repair_attempts=0)
        assert r1["stage"] == "REPAIRING"
        assert len(se.repairs) == 1
        assert len([k for k in v_bad.starts if k.startswith("womb-gen0-")]) == 1

        # 2. Attempt >= max_repairs culls & writes lesson memory without rebuilding baseline (cached)
        r2 = await orch.incubate_candidate(proposal_key="evo-1", git_ref="evo/auto", repair_attempts=2)
        assert r2["stage"] == "CULLED"
        mems = await repo.list_memory_index(limit=10)
        assert any("Womb Culling Lesson" in (m.get("summary") or "") for m in mems)

        # 3. Winning embryo triggers auto-promotion
        v_good = _StubVerifier(eligible=True)
        orch.verifier = v_good
        r3 = await orch.incubate_candidate(proposal_key="evo-2", git_ref="evo/auto", repair_attempts=0)
        assert r3["stage"] == "BIRTHING"
        assert len(v_good.promotes) == 1
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v61_m3_womb_releases_source_idea_on_start_failure(tmp_path: Path):
    from app.cognition.priority_arbiter import GoalPriorityArbiter

    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v61_m3_idea.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        arbiter = GoalPriorityArbiter(repo=repo)
        i_trans = await arbiter.enqueue_idea(
            text="Transient start failure idea alpha",
            origin="self_evolution",
            category="self_evolution",
        )
        i_const = await arbiter.enqueue_idea(
            text="Constitutional violation idea beta",
            origin="self_evolution",
            category="self_evolution",
        )
        trans_key = i_trans["idea_key"]
        const_key = i_const["idea_key"]

        class _FailStartVerifier(_StubVerifier):
            def __init__(self, *, hard_lock: bool) -> None:
                super().__init__(eligible=False)
                self.hard_lock = hard_lock

            async def womb_start(self, req: Any) -> WombStartResponse:
                if req.embryo_key.startswith("womb-gen0-"):
                    return await super().womb_start(req)
                return WombStartResponse(
                    passed=False,
                    embryo_key=req.embryo_key,
                    stage="CULLED",
                    hard_lock_passed=not self.hard_lock,
                    error="REJECTED_CONSTITUTIONAL" if self.hard_lock else "Single-embryo womb busy",
                )

        orch = WombOrchestrator(
            state_repo=repo,
            verifier_client=_FailStartVerifier(hard_lock=False),
            priority_arbiter=arbiter,
            repo_root=tmp_path,
            enabled=True,
            auto_promote_enabled=True,
        )
        r_trans = await orch.incubate_candidate(
            proposal_key="evo-trans",
            git_ref="evo/auto",
            source_idea_key=trans_key,
        )
        assert r_trans["stage"] == "CULLED"
        row_trans = next(x for x in await arbiter.list_ideas(limit=10) if x["idea_key"] == trans_key)
        assert row_trans["status"] == "open"

        orch.verifier = _FailStartVerifier(hard_lock=True)
        r_const = await orch.incubate_candidate(
            proposal_key="evo-const",
            git_ref="evo/auto",
            source_idea_key=const_key,
        )
        assert r_const["stage"] == "CULLED"
        row_const = next(x for x in await arbiter.list_ideas(limit=10) if x["idea_key"] == const_key)
        assert row_const["status"] == "archived"
    finally:
        await db.dispose()


def test_v611_self_edit_runtime_wiring_gate(tmp_path: Path):
    from app.evolution.self_edit import check_runtime_wiring

    wt = tmp_path / "wt"
    (wt / "app" / "cognition").mkdir(parents=True)
    (wt / "app" / "__init__.py").write_text("", encoding="utf-8")
    (wt / "app" / "cognition" / "__init__.py").write_text("", encoding="utf-8")
    (wt / "app" / "cognition" / "brain.py").write_text("from app.wired_helper import run_check\n", encoding="utf-8")
    (wt / "app" / "wired_helper.py").write_text("def run_check(): return True\n", encoding="utf-8")
    (wt / "app" / "orphan_mod.py").write_text("def dead(): return False\n", encoding="utf-8")
    (wt / "app" / "skills" / "demo").mkdir(parents=True)
    (wt / "app" / "skills" / "demo" / "report.json").write_text("{}", encoding="utf-8")

    # Wired untracked module passes
    assert check_runtime_wiring(wt, ["app/wired_helper.py"]) == []

    # Unwired module & non-code artifact under app/ fail closed
    viols = check_runtime_wiring(wt, ["app/orphan_mod.py", "app/skills/demo/report.json"])
    assert any("unwired_new_app_module:app/orphan_mod.py" in v for v in viols)
    assert any("non_code_artifact_in_app:app/skills/demo/report.json" in v for v in viols)
