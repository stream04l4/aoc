"""V5.5 tests (Scheme A): Controlled Host Candidate Verifier, SelfEdit gate, API, and Telegram."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.app import create_app
from app.cognition.interfaces import (
    ActionPlan,
    AssessmentResult,
    BrainInterface,
    EvaluationResult,
    GoalProposal,
    SelfEditReviewContext,
    SelfEditReviewDecision,
)
from app.core.config import (
    ApiSettings,
    DatabaseSettings,
    EmbeddingSettings,
    EvolutionSettings,
    GovernanceSettings,
    KernelV3Settings,
    MemorySettings,
    PerceptionSettings,
    RunnerSettings,
    Settings,
    SocialSettings,
    TelegramSettings,
    VerifierSettings,
)
from app.evolution.constitution_guard import CONSTITUTIONAL_FILES, ConstitutionGuard
from app.evolution.proposal_manager import ProposalManager
from app.evolution.repository import EvolutionRepository
from app.evolution.self_edit import SelfEditManager
from app.governance.approval import ApprovalService
from app.governance.policy import GovernanceManager
from app.notifications.telegram import (
    TelegramNotifier,
    TelegramPoller,
    TelegramWebhookHandler,
    _format_self_edit_status_text,
    format_notification_message,
)
from app.orchestration.orchestrator import AgentOrchestrator
from app.agents.registry import AgentRegistry
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository
from app.verifier.protocol import (
    VerifyCandidateRequest,
    VerifyCandidateResponse,
    VerifierHealthResponse,
    is_valid_verify_container,
    is_valid_verify_schema,
)
from app.verifier.service import CandidateVerifierManager, create_verifier_app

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


def _create_repo_with_evo_branch(repo_dir: Path) -> tuple[str, str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test")
    _git(repo_dir, "config", "user.email", "test@aoc.local")

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", ".venv", ".pytest_cache")
    shutil.copytree(PROJECT_ROOT / "app", repo_dir / "app", ignore=ignore)
    shutil.copytree(PROJECT_ROOT / "config", repo_dir / "config", ignore=ignore)
    for const_rel in CONSTITUTIONAL_FILES:
        assert (repo_dir / const_rel).is_file(), const_rel

    (repo_dir / "app" / "math_helper.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests" / "unit" / "test_math.py").write_text(
        "from app.math_helper import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "init main")
    main_sha = _git(repo_dir, "rev-parse", "HEAD").stdout.strip()

    # Good evolution commit on evo/auto
    _git(repo_dir, "checkout", "-b", "evo/auto")
    (repo_dir / "app" / "math_helper.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "evo good change")
    good_evo_sha = _git(repo_dir, "rev-parse", "HEAD").stdout.strip()

    # Hard-locked tampering commit on another evo branch
    _git(repo_dir, "checkout", "-b", "evo/bad_lock", main_sha)
    (repo_dir / "app" / "api" / "auth.py").write_text("# tampered\n", encoding="utf-8")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "bad lock tamper")
    bad_lock_sha = _git(repo_dir, "rev-parse", "HEAD").stdout.strip()

    _git(repo_dir, "checkout", "main")
    return main_sha, good_evo_sha, bad_lock_sha


def _make_fake_http_factory(
    *,
    cycle_outcome: str = "SUCCEEDED",
    health_ok: bool = True,
) -> tuple[Any, list[str]]:
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/health":
            if not health_ok:
                return httpx.Response(503, json={"status": "degraded"})
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "database": "ok",
                    "lifecycle": "ACTIVE",
                    "scheduler_running": False,
                },
            )
        if request.url.path == "/drives":
            return httpx.Response(
                200,
                json=[{"drive_type": "survival", "satisfaction": 0.81, "urgency": 0.43, "notes": []}],
            )
        if request.url.path == "/v2/control-center/config":
            return httpx.Response(200, json={"domains": [{"id": f"d{i}"} for i in range(12)]})
        if request.url.path == "/v5/observability/self-evolution":
            return httpx.Response(200, json={"read_only": True})
        if request.url.path == "/world" and request.method == "POST":
            return httpx.Response(200, json={"kind": "knowledge_topic"})
        if request.url.path == "/control/cycle" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "outcome": cycle_outcome,
                    "decision": {"selected_drive": "curiosity"},
                    "seconds": 0.42,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    transport = httpx.MockTransport(_handler)

    def _factory(timeout: float = 15.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport, timeout=timeout)

    return _factory, calls


@pytest.mark.asyncio
async def test_v5_5_protocol_security_and_uds_auth(tmp_path: Path):
    """Protocol rejects unsafe git refs/keys, validates strict vfy_* names, and enforces UDS auth token."""
    for bad_ref in ("main", "feature/foo", "../escape", "-bad", "evo//dup", "evo/", "evo/a b"):
        with pytest.raises(ValueError):
            VerifyCandidateRequest(git_ref=bad_ref)
    for bad_key in ("../oops", "-flag", "x", "bad key"):
        with pytest.raises(ValueError):
            VerifyCandidateRequest(proposal_key=bad_key, git_ref="evo/auto")

    ok_req = VerifyCandidateRequest(proposal_key="evo-g1-1234", git_ref="evo/auto", run_cycles=1)
    assert ok_req.git_ref == "evo/auto"
    assert is_valid_verify_schema("aoc_inst_vfy_0123abcd") is True
    assert is_valid_verify_schema("public") is False
    assert is_valid_verify_container("aoc-cand-vfy_0123abcd") is True
    assert is_valid_verify_container("aoc-core") is False

    mgr = CandidateVerifierManager(
        repo_root=PROJECT_ROOT,
        instances_root=tmp_path / "inst",
        auth_token="secret-vfy-token",
        disk_free_ratio_fn=lambda _: 0.5,
        docker_fn=lambda args: (0, "27.0.0", ""),
    )
    app = create_verifier_app(mgr)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://verifier") as client:
        h = await client.get("/v1/health")
        assert h.status_code == 200
        assert h.json()["docker_available"] is True

        unauth = await client.post("/v1/verify-candidate", json={"proposal_key": "evo-1", "git_ref": "evo/auto"})
        assert unauth.status_code == 401


@pytest.mark.asyncio
async def test_v5_5_verifier_manager_pass_fail_hard_lock_and_zero_residual(tmp_path: Path):
    """Verifier checks RO mounts, no docker.sock, cycle/log assertions, hard locks, and zero-residual cleanup."""
    repo_dir = tmp_path / "repo"
    _, good_sha, _ = _create_repo_with_evo_branch(repo_dir)
    inst_root = tmp_path / "instances"
    inst_root.mkdir(parents=True)

    docker_calls: list[list[str]] = []
    dropped_schemas: list[str] = []
    captured_staging_cfg: list[dict[str, Any]] = []
    http_factory, http_calls = _make_fake_http_factory(cycle_outcome="SUCCEEDED")

    def _fake_docker_ok(args: list[str]) -> tuple[int, str, str]:
        docker_calls.append(list(args))
        if args and args[0] == "run":
            for i, tok in enumerate(args):
                if tok == "-v" and i + 1 < len(args) and args[i + 1].endswith(":/app/config/agents.yaml:ro"):
                    host_path = Path(args[i + 1].split(":", 1)[0])
                    if host_path.is_file():
                        captured_staging_cfg.append(yaml.safe_load(host_path.read_text(encoding="utf-8")) or {})
        if args[:2] == ["logs", "--tail"]:
            return 0, "INFO: Uvicorn running\ncycle.finished SUCCEEDED\n", ""
        return 0, "container-id", ""

    mgr = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=inst_root,
        auth_token="tok",
        admin_key="adm",
        disk_free_ratio_fn=lambda _: 0.45,
        docker_fn=_fake_docker_ok,
        http_client_factory=http_factory,
        schema_drop_fn=lambda s: dropped_schemas.append(s) or True,
        schema_exists_fn=lambda _: False,
        port_allocator_fn=lambda s, e: 9215,
    )
    res = await mgr.verify_candidate(VerifyCandidateRequest(proposal_key="evo-good", git_ref="evo/auto", run_cycles=1))
    assert res.passed is True, res.error
    assert res.resolved_commit == good_sha
    assert res.startup_ok is True
    assert res.api_smoke_ok is True
    assert res.constitution_ok is True
    assert res.cycles_succeeded == 1
    assert res.logs_clean is True
    assert res.zero_residual is True
    assert len(dropped_schemas) == 1 and is_valid_verify_schema(dropped_schemas[0])
    assert list(inst_root.iterdir()) == []  # zero verify-* directory residue

    run_args = next(c for c in docker_calls if c and c[0] == "run")
    run_joined = " ".join(run_args)
    assert "docker.sock" not in run_joined
    assert "/run/aoc-runner" not in run_joined
    assert "AOC_TELEGRAM__ENABLED=false" in run_args
    assert "AOC_RUNNER__ENABLED=false" in run_args
    assert "AOC_ENABLE_SCHEDULER=false" in run_args
    assert "127.0.0.1:9215:9200" in run_args
    assert ":/app/app:ro" in run_joined
    assert "POST /control/cycle" in http_calls
    assert any(c[:2] == ["rm", "-f"] for c in docker_calls)

    assert len(captured_staging_cfg) == 1
    staging_agents = captured_staging_cfg[0].get("agents") or []
    assert staging_agents and all(a.get("enabled") is False for a in staging_agents)
    enabled_mcp = [s.get("server_name") for s in (captured_staging_cfg[0].get("mcp_servers") or []) if s.get("enabled")]
    assert "aoc-mcp-search" in enabled_mcp and "aoc-mcp-web" in enabled_mcp
    cfg_idx = next(i for i, tok in enumerate(run_args) if tok.endswith(":/app/config:ro"))
    staging_idx = next(i for i, tok in enumerate(run_args) if tok.endswith("agents.staging.yaml:/app/config/agents.yaml:ro"))
    assert cfg_idx < staging_idx
    orig_agents_cfg = yaml.safe_load((repo_dir / "config" / "agents.yaml").read_text(encoding="utf-8"))
    assert next(a for a in orig_agents_cfg["agents"] if a["agent_id"] == "codex")["enabled"] is True
    assert http_calls.count("POST /world") == 3

    # Traceback in container logs fails verification while preserving zero-residual cleanup
    def _fake_docker_tb(args: list[str]) -> tuple[int, str, str]:
        if args[:2] == ["logs", "--tail"]:
            return 0, "Traceback (most recent call last):\n  File 'x.py', line 1\nRuntimeError: boom\n", ""
        return 0, "cid", ""

    mgr_tb = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=inst_root,
        disk_free_ratio_fn=lambda _: 0.45,
        docker_fn=_fake_docker_tb,
        http_client_factory=http_factory,
        schema_drop_fn=lambda _: True,
        schema_exists_fn=lambda _: False,
        port_allocator_fn=lambda s, e: 9216,
    )
    res_tb = await mgr_tb.verify_candidate(VerifyCandidateRequest(proposal_key="evo-tb", git_ref="evo/auto", run_cycles=1))
    assert res_tb.passed is False
    assert res_tb.logs_clean is False
    assert res_tb.zero_residual is True
    assert list(inst_root.iterdir()) == []

    # Cycle ReadTimeout("") records explicit ReadTimeout error and STILL inspects container logs before teardown
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/control/cycle":
            raise httpx.ReadTimeout("")
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "database": "ok", "lifecycle": "ACTIVE", "scheduler_running": False})
        if request.url.path == "/drives":
            return httpx.Response(200, json=[])
        if request.url.path == "/v2/control-center/config":
            return httpx.Response(200, json={"domains": [{"id": f"d{i}"} for i in range(12)]})
        if request.url.path == "/v5/observability/self-evolution":
            return httpx.Response(200, json={"read_only": True})
        if request.url.path == "/world":
            return httpx.Response(200, json={"kind": "knowledge_topic"})
        return httpx.Response(404)

    mgr_to = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=inst_root,
        disk_free_ratio_fn=lambda _: 0.45,
        docker_fn=_fake_docker_ok,
        http_client_factory=lambda timeout=15.0: httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler), timeout=timeout),
        schema_drop_fn=lambda _: True,
        schema_exists_fn=lambda _: False,
        port_allocator_fn=lambda s, e: 9217,
    )
    res_to = await mgr_to.verify_candidate(VerifyCandidateRequest(proposal_key="evo-to", git_ref="evo/auto", run_cycles=1))
    assert res_to.passed is False
    assert "ReadTimeout" in (res_to.error or "")
    assert res_to.logs_clean is True
    assert res_to.zero_residual is True
    assert list(inst_root.iterdir()) == []

    # Hard-locked modification rejected before launching any container
    docker_blocked_calls: list[list[str]] = []
    mgr_lock = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=inst_root,
        disk_free_ratio_fn=lambda _: 0.45,
        docker_fn=lambda a: docker_blocked_calls.append(a) or (0, "", ""),
        schema_drop_fn=lambda _: True,
        schema_exists_fn=lambda _: False,
    )
    res_lock = await mgr_lock.verify_candidate(VerifyCandidateRequest(proposal_key="evo-bad", git_ref="evo/bad_lock", run_cycles=1))
    assert res_lock.passed is False
    assert "hard-locked" in (res_lock.error or "").lower()
    assert not any(c and c[0] == "run" for c in docker_blocked_calls)

    # Low disk floor blocks verification safely
    mgr_disk = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=inst_root,
        min_free_disk_ratio=0.20,
        disk_free_ratio_fn=lambda _: 0.12,
        docker_fn=lambda a: (0, "", ""),
        schema_drop_fn=lambda _: True,
        schema_exists_fn=lambda _: False,
    )
    res_disk = await mgr_disk.verify_candidate(VerifyCandidateRequest(proposal_key="evo-disk", git_ref="evo/auto"))
    assert res_disk.passed is False
    assert "disk headroom" in (res_disk.error or "").lower()

    # cleanup_orphans cleans leftover verify-* directory + leftover container
    orphan_dir = inst_root / "verify-deadbeef"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "junk.txt").write_text("leftover", encoding="utf-8")
    orphan_docker_calls: list[list[str]] = []

    def _fake_docker_orphan(args: list[str]) -> tuple[int, str, str]:
        orphan_docker_calls.append(args)
        if args[:2] == ["ps", "-a"]:
            return 0, "aoc-cand-vfy_deadbeef\n", ""
        return 0, "", ""

    mgr_clean = CandidateVerifierManager(
        repo_root=repo_dir,
        instances_root=inst_root,
        docker_fn=_fake_docker_orphan,
        schema_list_fn=lambda: ["aoc_inst_vfy_deadbeef"],
        schema_drop_fn=lambda _: True,
        schema_exists_fn=lambda _: False,
    )
    c_rep = await mgr_clean.cleanup_orphans()
    assert c_rep.ok is True, c_rep.errors
    assert "verify-deadbeef" in c_rep.dirs_removed
    assert "aoc-cand-vfy_deadbeef" in c_rep.containers_removed
    assert "aoc_inst_vfy_deadbeef" in c_rep.schemas_dropped
    assert not orphan_dir.exists()


@pytest.mark.asyncio
async def test_v5_5_self_edit_deploy_gate_blocks_on_failure_and_advances_on_pass(tmp_path: Path):
    """SelfEditManager blocks evo/auto advancement when required deploy verification fails, and reports when passed."""
    repo_dir = tmp_path / "repo"
    main_sha, _, _ = _create_repo_with_evo_branch(repo_dir)
    _git(repo_dir, "branch", "-f", "evo/auto", main_sha)

    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'se_v55.db'}")
    await _init_db(db)

    class _StubBrain(BrainInterface):
        async def assess(self, observation, memories, drives):
            return AssessmentResult(summary="ok")

        async def generate_goal(self, context):
            return GoalProposal(should_act=False)

        async def plan(self, context):
            return ActionPlan(should_execute=False)

        async def evaluate(self, context):
            return EvaluationResult(goal_achieved=True, summary="ok")

        async def review_self_edit(self, context: SelfEditReviewContext) -> SelfEditReviewDecision:
            return SelfEditReviewDecision(approved=True, risk_level="low", summary_zh="通过", restart_required=True)

    class _StubVerifier:
        def __init__(self, passed: bool) -> None:
            self.passed = passed
            self.calls: list[VerifyCandidateRequest] = []

        async def verify_candidate(self, req: VerifyCandidateRequest) -> VerifyCandidateResponse:
            self.calls.append(req)
            return VerifyCandidateResponse(
                ok=True,
                passed=self.passed,
                verify_id="vfy_12345678",
                proposal_key=req.proposal_key,
                git_ref=req.git_ref,
                resolved_commit=req.git_ref,
                startup_ok=True,
                api_smoke_ok=True,
                constitution_ok=True,
                cycles_attempted=1,
                cycles_succeeded=1 if self.passed else 0,
                logs_clean=self.passed,
                zero_residual=True,
                duration_seconds=12.3,
                summary="✅ passed" if self.passed else "❌ cycle failed",
                error=None if self.passed else "simulated cycle error",
            )

    try:
        state_repo = StateRepository(db)
        evo_repo = EvolutionRepository(db)
        guard = ConstitutionGuard(repo_root=repo_dir, policy_mode="wide_open")
        pm = ProposalManager(evo_repo=evo_repo, state_repo=state_repo, constitution_guard=guard)

        # 1. Fail verification -> blocks evo/auto at main_sha
        fail_v = _StubVerifier(passed=False)
        mgr_fail = SelfEditManager(
            evo_repo=evo_repo,
            state_repo=state_repo,
            proposal_manager=pm,
            constitution_guard=guard,
            brain=_StubBrain(),
            repo_root=repo_dir,
            workspace_root=tmp_path / "ws",
            enabled=True,
            auto_approve_enabled=True,
            policy_mode="wide_open",
            target_branch="evo/auto",
            cooldown_minutes=0,
            pytest_runner_fn=lambda _: (True, "2 passed"),
            candidate_verifier=fail_v,
            deploy_verify_enabled=True,
            deploy_verify_required=True,
        )
        m1 = await mgr_fail.prepare_codex_worktree(
            title="新增除法",
            hypothesis="Add div",
            target_files=["app/math_helper.py"],
        )
        wt1 = Path(m1["worktree_path"])
        (wt1 / "app" / "math_helper.py").write_text("def add(a, b): return a + b\ndef div(a, b): return a / b\n", encoding="utf-8")
        res1 = await mgr_fail.review_and_finalize_worktree(self_edit_meta=m1, execution_succeeded=True)
        assert res1["ok"] is False
        assert res1["committed"] is False
        assert res1["stage"] == "DEPLOY_VERIFY_FAILED"
        assert _git(repo_dir, "rev-parse", "refs/heads/evo/auto").stdout.strip() == main_sha
        assert len(fail_v.calls) == 1

        # 2. Pass verification -> advances evo/auto & populates report payload + telegram button
        pass_v = _StubVerifier(passed=True)
        mgr_pass = SelfEditManager(
            evo_repo=evo_repo,
            state_repo=state_repo,
            proposal_manager=pm,
            constitution_guard=guard,
            brain=_StubBrain(),
            repo_root=repo_dir,
            workspace_root=tmp_path / "ws",
            enabled=True,
            auto_approve_enabled=True,
            policy_mode="wide_open",
            target_branch="evo/auto",
            cooldown_minutes=0,
            pytest_runner_fn=lambda _: (True, "2 passed"),
            candidate_verifier=pass_v,
            deploy_verify_enabled=True,
            deploy_verify_required=True,
        )
        m2 = await mgr_pass.prepare_codex_worktree(
            title="新增减法",
            hypothesis="Add sub",
            target_files=["app/math_helper.py"],
        )
        wt2 = Path(m2["worktree_path"])
        (wt2 / "app" / "math_helper.py").write_text("def add(a, b): return a + b\ndef sub(a, b): return a - b\n", encoding="utf-8")
        res2 = await mgr_pass.review_and_finalize_worktree(self_edit_meta=m2, execution_succeeded=True)
        assert res2["ok"] is True
        assert res2["committed"] is True
        assert res2["deploy_verification"]["passed"] is True
        assert _git(repo_dir, "rev-parse", "refs/heads/evo/auto").stdout.strip() == res2["commit_sha"]

        msg_txt, markup = format_notification_message(
            {
                "kind": "self_edit_report",
                "proposal_key": m2["proposal_key"],
                "title": "新增减法",
                "branch": "evo/auto",
                "commit_sha": res2["commit_sha"][:12],
                "restart_required": True,
                "changed_files": ["app/math_helper.py"],
                "changed_lines": 1,
                "pytest_summary": "2 passed",
                "rollback_tag": res2["rollback_tag"],
                "deploy_verification": res2["deploy_verification"],
            }
        )
        assert "隔离部署实盘验证：✅" in msg_txt
        cb_data = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
        assert f"self_edit_verify:{m2['proposal_key']}" in cb_data
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v5_5_api_endpoints_control_center_and_telegram_verify_controls(tmp_path: Path):
    """API endpoints, 12-domain Config Center, observability, and Telegram verify controls integrate cleanly."""
    from app.core.runtime import OrganismRuntime

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'v55_api.db'}"
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    settings = Settings(
        api=ApiSettings(auth_enabled=True, admin_key=SecretStr("v55-adm")),
        database=DatabaseSettings(url=db_url),
        governance=GovernanceSettings(workspace_root=str(ws_root)),
        memory=MemorySettings(provider="none"),
        embedding=EmbeddingSettings(provider="hash_fallback"),
        perception=PerceptionSettings(llm_probe=False),
        runner=RunnerSettings(enabled=False),
        verifier=VerifierSettings(enabled=True),
        evolution=EvolutionSettings(instances_root=str(tmp_path / "inst"), repo_root=str(PROJECT_ROOT)),
        kernel_v3=KernelV3Settings(
            self_edit_enabled=True,
            self_edit_auto_approve_enabled=True,
            self_edit_policy_mode="wide_open",
            self_edit_branch="evo/auto",
            self_edit_deploy_verify_enabled=True,
            self_edit_deploy_verify_required=True,
        ),
        telegram=TelegramSettings(
            enabled=True,
            bot_token=SecretStr("123:ABC"),
            webhook_secret=SecretStr("sec"),
            allowed_chat_ids=["42"],
        ),
        social=SocialSettings(enabled=False),
    )

    class _MinBrain(BrainInterface):
        async def assess(self, observation, memories, drives):
            return AssessmentResult(summary="ok")

        async def generate_goal(self, context):
            return GoalProposal(should_act=False)

        async def plan(self, context):
            return ActionPlan(should_execute=False)

        async def evaluate(self, context):
            return EvaluationResult(goal_achieved=True, summary="ok")

    async def _probe():
        return {"available": True, "latency_ms": 1.0, "model": "stub"}

    class _MockVerifierClient:
        async def health(self) -> VerifierHealthResponse:
            return VerifierHealthResponse(status="ok", docker_available=True)

        async def verify_candidate(self, req: VerifyCandidateRequest) -> VerifyCandidateResponse:
            return VerifyCandidateResponse(
                ok=True,
                passed=True,
                verify_id="vfy_aaaa1111",
                proposal_key=req.proposal_key,
                git_ref=req.git_ref,
                resolved_commit="abc123456789",
                startup_ok=True,
                api_smoke_ok=True,
                constitution_ok=True,
                cycles_attempted=req.run_cycles,
                cycles_succeeded=req.run_cycles,
                logs_clean=True,
                zero_residual=True,
                duration_seconds=3.4,
                summary="✅ mock verified",
            )

    db_obj = Database(db_url)
    await _init_db(db_obj)
    rt = OrganismRuntime(settings=settings, db=db_obj, brain=_MinBrain(), auto_load_agents=False, llm_probe_fn=_probe)
    app = create_app(settings=settings, db=db_obj, runtime=rt, start_scheduler=False)
    try:
        async with app.router.lifespan_context(app):
            rt.candidate_verifier = _MockVerifierClient()
            rt.self_edit_manager.candidate_verifier = rt.candidate_verifier
            hdrs = {"Authorization": "Bearer v55-adm"}
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                vh = await client.get("/v5/self-edit/verifier/health", headers=hdrs)
                assert vh.status_code == 200
                assert vh.json()["enabled"] is True and vh.json()["docker_available"] is True

                vr = await client.post(
                    "/v5/self-edit/verify-candidate",
                    headers=hdrs,
                    json={"proposal_key": "evo-test-1", "git_ref": "evo/auto", "run_cycles": 1},
                )
                assert vr.status_code == 200
                assert vr.json()["passed"] is True

                cfg_r = await client.get("/v2/control-center/config", headers=hdrs)
                assert cfg_r.status_code == 200
                domains = cfg_r.json()["domains"]
                assert len(domains) == 12
                all_keys = {it["key"]: it["effective_value"] for d in domains for it in d["items"]}
                assert all_keys["kernel_v3.self_edit_deploy_verify_enabled"] is True
                assert all_keys["verifier.enabled"] is True

                se_r = await client.get("/v5/observability/self-evolution?hours=24", headers=hdrs)
                assert se_r.status_code == 200
                se_json = se_r.json()
                assert se_json["self_edit"]["deploy_verify_enabled"] is True
                assert se_json["self_edit"]["last_verification"]["passed"] is True

            # Verify Telegram /evo_verify & callback self_edit_verify:<pkey> + status formatter
            posted: list[tuple[str, dict[str, Any]]] = []

            class _StubNotifier(TelegramNotifier):
                async def _post(self, method: str, payload: dict[str, Any], *, timeout_seconds: float | None = None):
                    posted.append((method, payload))
                    return {"ok": True, "result": {"message_id": len(posted)}}

            notifier = _StubNotifier(settings.telegram)
            orch = AgentOrchestrator(registry=AgentRegistry(), governance=GovernanceManager(settings.governance, rt.repo), repo=rt.repo)
            wh = TelegramWebhookHandler(
                settings.telegram,
                ApprovalService(rt.repo, orch),
                rt.repo,
                notifier=notifier,
                self_edit_manager=rt.self_edit_manager,
            )
            cb_res = await wh.handle_update(
                {
                    "callback_query": {
                        "id": "cb99",
                        "from": {"id": 9, "username": "joel"},
                        "message": {"chat": {"id": 42}, "message_id": 11},
                        "data": "self_edit_verify:evo-test-1",
                    }
                },
                secret_header="sec",
            )
            assert cb_res["ok"] is True and cb_res["result"]["passed"] is True

            poller = TelegramPoller(
                settings=settings.telegram,
                notifier=notifier,
                webhook_handler=wh,
                human_bridge=rt.human_bridge,
                repo=rt.repo,
                self_edit_manager=rt.self_edit_manager,
            )
            pol_res = await poller.handle_polled_update(
                {"message": {"from": {"id": 9, "username": "joel"}, "chat": {"id": 42}, "text": "/evo_verify evo/auto"}}
            )
            assert pol_res["ok"] is True and pol_res["result"]["passed"] is True

            st = await rt.self_edit_manager.get_state()
            st_txt = _format_self_edit_status_text(st, [])
            assert "最近隔离实盘验证" in st_txt
    finally:
        await db_obj.dispose()
