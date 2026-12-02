"""V6.1 M2 tests: Alembic 0013 migration, WombIncubation CRUD, hard-locks, extended BlankSlateVerifier & Verifier womb start/abort."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.core.config import get_settings
from app.evolution.constitution_guard import CONSTITUTIONAL_FILES
from app.evolution.womb_evaluator import is_womb_hard_locked, verify_extended_blank_slate
from app.storage.database import Database, validate_db_schema_name
from app.storage.models import Base
from app.storage.repository import StateRepository
from app.verifier.protocol import WombStartRequest
from app.verifier.service import CandidateVerifierManager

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


def test_v61_m2_alembic_0013_upgrade_and_downgrade_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "alembic_0013.db"
    monkeypatch.setenv("AOC_DATABASE__URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setenv("AOC_DATABASE__SCHEMA_NAME", "public")
    get_settings.cache_clear()
    try:
        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")

        command.upgrade(cfg, "head")
        eng = create_engine(f"sqlite:///{db_file}")
        with eng.connect() as conn:
            ver = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        assert ver == "0013_v61_womb_incubations"
        assert len(ver) <= 32
        assert "womb_incubations" in set(inspect(eng).get_table_names())

        command.downgrade(cfg, "0012_v6_strategic_goals_sleep")
        assert "womb_incubations" not in set(inspect(eng).get_table_names())

        command.upgrade(cfg, "head")
        assert "womb_incubations" in set(inspect(eng).get_table_names())
        eng.dispose()
    finally:
        get_settings.cache_clear()


def test_v61_m2_womb_schema_name_validation():
    assert validate_db_schema_name("aoc_womb_12345678") == "aoc_womb_12345678"
    for bad in ("aoc_womb_UPPER", "aoc_womb_; DROP SCHEMA public--", "aoc_womb_x"):
        with pytest.raises(ValueError):
            validate_db_schema_name(bad)


def test_v61_m2_hard_lock_blocks_constitution_verifier_and_womb():
    assert is_womb_hard_locked("app/governance/policy.py")[0] is True
    assert is_womb_hard_locked("app/verifier/service.py")[0] is True
    assert is_womb_hard_locked("app/evolution/womb_evaluator.py")[0] is True
    assert is_womb_hard_locked("app/evolution/birth_inheritance.py")[0] is True
    assert is_womb_hard_locked("deploy/systemd/aoc-candidate-verifier.service")[0] is True
    assert is_womb_hard_locked(".env")[0] is True
    assert is_womb_hard_locked("app/cognition/brain.py")[0] is False
    assert is_womb_hard_locked("app/drives/reproduction.py")[0] is False


@pytest.mark.asyncio
async def test_v61_m2_extended_blank_slate_verifier_catches_contamination(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'bs.db'}")
    await _init_db(db)
    try:
        clean_rep = await verify_extended_blank_slate(db, instance_key="womb-gen1-aabb11", expected_schema="public")
        assert clean_rep.passed is True

        repo = StateRepository(db)
        await repo.upsert_world_item(kind="idea_pool", key="idea:leak", value={"text": "leaked"}, status="open", source="test")
        dirty_rep = await verify_extended_blank_slate(db, instance_key="womb-gen1-aabb11", expected_schema="public")
        assert dirty_rep.passed is False
        failed_names = {c.name for c in dirty_rep.checks if not c.passed}
        assert "idea_pool_zero" in failed_names
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v61_m2_womb_crud_and_verifier_start_abort_and_constitutional_reject(tmp_path: Path):
    # Prepare isolated git repo with evo/good and evo/locked branches
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test")
    _git(repo_dir, "config", "user.email", "test@aoc.local")
    for rel in CONSTITUTIONAL_FILES:
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("# const\n", encoding="utf-8")
    (repo_dir / "config" / "agents.yaml").write_text("agents:\n  - name: codex\n    enabled: true\n", encoding="utf-8")
    (repo_dir / "app" / "cognition").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "cognition" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (repo_dir / "app" / "verifier").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "verifier" / "service.py").write_text("# verifier\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "init main")

    _git(repo_dir, "checkout", "-b", "evo/good")
    (repo_dir / "app" / "cognition" / "helper.py").write_text("X = 2\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "valid evo")

    _git(repo_dir, "checkout", "main")
    _git(repo_dir, "checkout", "-b", "evo/locked")
    (repo_dir / "app" / "verifier" / "service.py").write_text("# tampered\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "locked change")
    _git(repo_dir, "checkout", "main")

    instances_root = tmp_path / "instances"
    docker_calls: list[list[str]] = []
    dropped_schemas: list[str] = []

    async def _fake_docker(args: list[str]):
        docker_calls.append(args)
        return 0, "ok", ""

    def _fake_http_factory(**_kw):
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok", "database": "ok", "scheduler_running": False})
            return httpx.Response(200, json={})

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    async def _fake_bs(ek: str, schema: str):
        return {"instance_key": ek, "db_schema": schema, "passed": True, "checks": [{"name": "ok", "passed": True}]}

    mgr = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=instances_root,
        pg_host_db_url=f"sqlite+aiosqlite:///{tmp_path / 'unused.db'}",
        disk_free_ratio_fn=lambda _p: 0.50,
        docker_fn=_fake_docker,
        http_client_factory=_fake_http_factory,
        schema_drop_fn=lambda s: (dropped_schemas.append(s) or True),
        schema_exists_fn=lambda _s: False,
        schema_list_fn=lambda: [],
        port_allocator_fn=lambda _a, _b: 9215,
        blank_slate_verify_fn=_fake_bs,
    )

    # 1. Hard-lock diff rejected immediately
    rej = await mgr.womb_start(
        WombStartRequest(embryo_key="womb-gen1-aaaabbbb", git_ref="evo/locked", generation=1)
    )
    assert rej.passed is False
    assert rej.hard_lock_passed is False
    assert "REJECTED_CONSTITUTIONAL" in (rej.error or "")

    # 2. Valid evo branch starts blank-slate womb and enforces single-embryo mutex + abort cleanup
    ok_res = await mgr.womb_start(
        WombStartRequest(embryo_key="womb-gen1-11223344", git_ref="evo/good", generation=1)
    )
    assert ok_res.passed is True
    assert ok_res.blank_slate_passed is True
    assert ok_res.container_name.startswith("aoc-womb-")

    busy_res = await mgr.womb_start(
        WombStartRequest(embryo_key="womb-gen1-55667788", git_ref="evo/good", generation=1)
    )
    assert busy_res.passed is False
    assert "Single-embryo womb busy" in (busy_res.error or "")

    ab_res = await mgr.womb_abort("womb-gen1-11223344")
    assert ab_res.zero_residual is True
    assert dropped_schemas == [ok_res.db_schema]
    assert not Path(ok_res.worktree_path).parent.exists()

    # 3. Repository CRUD smoke check
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'womb_crud.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        row = await repo.create_womb_incubation(embryo_key="womb-gen1-11223344", parent_commit="a", embryo_commit="b")
        assert row["stage"] == "FERTILIZED"
        upd = await repo.update_womb_incubation("womb-gen1-11223344", stage="BORN")
        assert upd["stage"] == "BORN"
        assert len(await repo.list_womb_incubations()) == 1
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v61_m2_blank_slate_memory_init_skips_bootstrap_seeding(tmp_path: Path):
    from app.memory.experience_manager import ExperienceManager

    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'bs_mem_init.db'}")
    await _init_db(db)
    try:
        repo = StateRepository(db)
        ident = await repo.get_or_create_identity("AOC-womb-gen0-deadbeef", "1.0.0")
        mgr = ExperienceManager(repo, backend=None)

        # Non-public blank-slate mode keeps memory_index strictly empty and passes BlankSlateVerifier
        res_blank = await mgr.initialize(ident["id"], "AOC-womb", "blank slate", seed_bootstrap_memory=False)
        assert res_blank["indexed_count"] == 0
        rep_blank = await verify_extended_blank_slate(
            db, instance_key="womb-gen0-deadbeef", expected_schema="aoc_womb_12345678"
        )
        assert rep_blank.passed is True

        # Default public mode still seeds bootstrap identity memory
        res_pub = await mgr.initialize(ident["id"], "AOC-001", "public identity", seed_bootstrap_memory=True)
        assert res_pub["indexed_count"] == 1
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v61_m2_baseline_teardown_releases_single_embryo_lock_and_probe_bugfix_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import json
    import os
    import sys
    from app.evolution.womb_evaluator import _build_in_womb_probe_script
    from app.verifier.protocol import WombRunTrialRequest

    # 1. Verify _build_in_womb_probe_script runs cleanly with bugfix_ok=True and errors=[]
    probe_ws = tmp_path / "probe_ws"
    probe_script = _build_in_womb_probe_script("salt_xyz_99", str(probe_ws))
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    probe_out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert probe_out["bugfix_ok"] is True
    assert probe_out["skill_reuse_ok"] is True
    assert probe_out["priority_ok"] is True
    assert probe_out["schema_coercion_ok"] is True
    assert probe_out["security_ok"] is True
    assert probe_out["errors"] == []

    # 2. Verify womb_run_trial(teardown_after=True) with promo_ok=True releases _active_womb_key
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test")
    _git(repo_dir, "config", "user.email", "test@aoc.local")
    for rel in CONSTITUTIONAL_FILES:
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("# const\n", encoding="utf-8")
    (repo_dir / "config" / "agents.yaml").write_text("agents:\n  - name: codex\n    enabled: true\n", encoding="utf-8")
    (repo_dir / "app" / "cognition").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "cognition" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "init main")

    _git(repo_dir, "checkout", "-b", "evo/good")
    (repo_dir / "app" / "cognition" / "helper.py").write_text("X = 2\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "good evo")
    _git(repo_dir, "checkout", "main")

    async def _fake_docker(_args: list[str]):
        return 0, "ok", ""

    def _fake_http_factory(**_kw):
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": "ok", "database": "ok", "scheduler_running": False})

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    async def _fake_bs(ek: str, schema: str):
        return {"instance_key": ek, "db_schema": schema, "passed": True, "checks": [{"name": "ok", "passed": True}]}

    async def _fake_trial(**_kw):
        return {
            "salt": "testsalt01",
            "blank_slate_passed": True,
            "hard_lock_passed": True,
            "security_passed": True,
            "api_smoke_passed": True,
            "logs_clean": True,
            "pytest_passed": True,
            "cycles_attempted": 1,
            "cycles_succeeded": 1,
            "avg_cycle_seconds": 10.0,
            "pytest_duration_seconds": 2.0,
            "bench_passed": 2,
            "bench_total": 2,
            "painpoint_passed": 2,
            "painpoint_total": 2,
            "rss_mb": 200.0,
        }

    monkeypatch.setattr("app.verifier.service.run_womb_salted_trial", _fake_trial)

    mgr = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=tmp_path / "instances",
        pg_host_db_url=f"sqlite+aiosqlite:///{tmp_path / 'unused.db'}",
        disk_free_ratio_fn=lambda _p: 0.50,
        docker_fn=_fake_docker,
        http_client_factory=_fake_http_factory,
        schema_drop_fn=lambda _s: True,
        schema_exists_fn=lambda _s: False,
        schema_list_fn=lambda: [],
        port_allocator_fn=lambda _a, _b: 9216,
        blank_slate_verify_fn=_fake_bs,
    )

    base_start = await mgr.womb_start(
        WombStartRequest(
            embryo_key="womb-gen0-deadbeef",
            proposal_key="parent-baseline",
            git_ref="main",
            generation=0,
            is_baseline=True,
        )
    )
    assert base_start.passed is True

    trial_res = await mgr.womb_run_trial(
        "womb-gen0-deadbeef",
        WombRunTrialRequest(run_cycles=1, teardown_after=True),
    )
    assert trial_res.passed is True
    assert trial_res.promotion_eligible is True
    assert trial_res.zero_residual is True
    assert mgr._active_womb_key is None
    assert mgr._womb_records["womb-gen0-deadbeef"]["stage"] == "BASELINE_DONE"

    # Follow-up candidate must start without Single-embryo womb busy deadlock
    cand_start = await mgr.womb_start(
        WombStartRequest(embryo_key="womb-gen1-11223344", git_ref="evo/good", generation=1)
    )
    assert cand_start.passed is True
    assert cand_start.error is None
    await mgr.womb_abort("womb-gen1-11223344")
