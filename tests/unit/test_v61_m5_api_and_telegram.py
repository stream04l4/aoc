"""V6.1 M5 tests: /v6/womb/* APIs, enriched /v6/ideas & /v6/observability/overview, and Telegram /womb command."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from app.api.app import create_app
from app.core.config import ApiSettings, EvolutionSettings, KernelV3Settings, Settings, TelegramSettings
from app.core.runtime import OrganismRuntime
from app.notifications.telegram import _dispatch_v6_command
from app.storage.database import Database
from app.storage.models import Base
from app.verifier.protocol import WombAbortResponse, WombRollbackResponse

PROJECT_ROOT = Path(__file__).resolve().parents[2]


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


class _StubVerifierClient:
    async def womb_abort(self, embryo_key: str) -> WombAbortResponse:
        return WombAbortResponse(ok=True, embryo_key=embryo_key, stage="ABORTED", zero_residual=True)

    async def womb_rollback(self, req: Any) -> WombRollbackResponse:
        return WombRollbackResponse(
            ok=True,
            rolled_back=True,
            rollback_tag=req.rollback_tag or "womb-rollback-gen0-1",
            restored_commit="abc1234",
            health_ok=True,
        )


class _StubNotifier:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def _post(self, method: str, payload: dict[str, Any]) -> None:
        self.sent.append({"method": method, **payload})


@pytest.mark.asyncio
async def test_v61_m5_womb_apis_enriched_ideas_and_telegram_womb(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v61_m5.db'}")
    await _init_db(db)
    ws_root = tmp_path / "ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        api=ApiSettings(host="127.0.0.1", auth_enabled=True, admin_key="v61-admin"),
        evolution=EvolutionSettings(instances_root=str(tmp_path / "inst"), repo_root=str(PROJECT_ROOT)),
        kernel_v3=KernelV3Settings(
            v6_priority_arbiter_enabled=True,
            v6_strategic_goals_enabled=True,
            v6_idea_first_enforced=True,
            v61_womb_enabled=True,
            v61_womb_auto_promote_enabled=True,
            v61_birth_inheritance_enabled=True,
        ),
        telegram=TelegramSettings(enabled=False),
    )
    settings.governance.workspace_root = str(ws_root)
    rt = OrganismRuntime(settings=settings, db=db, auto_load_agents=False, llm_probe_fn=lambda: None)
    app = create_app(settings=settings, db=db, runtime=rt, start_scheduler=False)

    try:
        async with app.router.lifespan_context(app):
            rt.candidate_verifier = _StubVerifierClient()
            await rt.repo.create_womb_incubation(
                embryo_key="womb-gen1-a1b2c3d4",
                proposal_key="evo-g1-test",
                source_idea_key="idea:self1",
                generation=1,
                stage="INCUBATING",
                fitness_comparison={"embryo_total": 89.0, "parent_total": 82.0, "total_delta": 7.0},
            )
            await rt.priority_arbiter.enqueue_idea(
                "Self-evolution idea from M5 test",
                sender="aoc:self_edit",
                source="self_edit_queue",
                origin="self_evolution",
                category="self_evolution",
            )

            transport = httpx.ASGITransport(app=app)
            hdr = {"Authorization": "Bearer v61-admin"}
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                assert (await client.get("/v6/womb/overview")).status_code in {401, 403}

                ov = await client.get("/v6/womb/overview", headers=hdr)
                assert ov.status_code == 200
                body = ov.json()
                assert body["enabled"] is True
                assert body["active_incubation"]["embryo_key"] == "womb-gen1-a1b2c3d4"

                one = await client.get("/v6/womb/incubations/womb-gen1-a1b2c3d4", headers=hdr)
                assert one.status_code == 200
                assert one.json()["source_idea_key"] == "idea:self1"

                ideas = await client.get("/v6/ideas?status=all&origin=self_evolution", headers=hdr)
                assert ideas.status_code == 200
                assert len(ideas.json()) == 1
                assert ideas.json()[0]["origin"] == "self_evolution"

                obs = await client.get("/v6/observability/overview", headers=hdr)
                assert obs.status_code == 200
                assert len(obs.json()["recent_ideas"]) >= 1
                assert obs.json()["flags"]["v61_womb_enabled"] is True

                ab = await client.post("/v6/womb/abort/womb-gen1-a1b2c3d4", headers=hdr)
                assert ab.status_code == 200 and ab.json()["stage"] == "ABORTED"

                rb = await client.post("/v6/womb/rollback", headers=hdr, json={"reason": "test_rb"})
                assert rb.status_code == 200 and rb.json()["rolled_back"] is True

            # Telegram /womb command check
            notifier = _StubNotifier()
            tg_res = await _dispatch_v6_command(
                cmd_text="/womb",
                chat_id="12345",
                username="joel",
                priority_arbiter=rt.priority_arbiter,
                womb_orchestrator=rt.womb_orchestrator,
                notifier=notifier,
                repo=rt.repo,
            )
            assert tg_res is not None and tg_res["ok"] is True
            assert "完全空白子宫孵化舱" in notifier.sent[0]["text"]
            assert "womb-gen1-a1b2c3d4" in notifier.sent[0]["text"]
    finally:
        await db.dispose()
