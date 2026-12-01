"""V6.0 M5 tests: Alembic 0012 roundtrip, /v6/* APIs, Control Center 12 domains, Telegram commands, digest & loop smoke."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.api.app import create_app
from app.cognition.interfaces import ActionPlan, VerificationSpec
from app.cognition.risk_assessor import DigitalRiskAssessor
from app.core.config import ApiSettings, EvolutionSettings, KernelV3Settings, Settings, TelegramSettings, get_settings
from app.core.enums import DriveType, LifecycleState, PermissionLevel
from app.core.loop import AutonomousLoop
from app.core.runtime import OrganismRuntime
from app.notifications.human_bridge import HumanBridge
from app.notifications.telegram import TelegramNotifier, TelegramPoller
from app.storage.database import Database
from app.storage.models import Base
from app.storage.repository import StateRepository
from scripts.v5_soak_check import run_v5_soak_check

PROJECT_ROOT = Path(__file__).resolve().parents[2]


async def _init_db(db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def test_v6_m5_alembic_0012_upgrade_and_downgrade_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "alembic_0012.db"
    monkeypatch.setenv("AOC_DATABASE__URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setenv("AOC_DATABASE__SCHEMA_NAME", "public")
    get_settings.cache_clear()
    try:
        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file}")

        command.upgrade(cfg, "0012_v6_strategic_goals_sleep")
        eng = create_engine(f"sqlite:///{db_file}")
        with eng.connect() as conn:
            ver = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        assert ver == "0012_v6_strategic_goals_sleep"
        assert len(ver) <= 32
        insp = inspect(eng)
        assert {"strategic_goals", "sleep_consolidation_runs"} <= set(insp.get_table_names())
        ag_cols = {c["name"] for c in insp.get_columns("active_goals")}
        assert {"strategic_goal_key", "priority_tier"} <= ag_cols

        command.downgrade(cfg, "0011_v5_evolution_control_plane")
        insp_down = inspect(eng)
        assert not ({"strategic_goals", "sleep_consolidation_runs"} & set(insp_down.get_table_names()))
        ag_cols_down = {c["name"] for c in insp_down.get_columns("active_goals")}
        assert "strategic_goal_key" not in ag_cols_down
        assert "priority_tier" not in ag_cols_down

        command.upgrade(cfg, "0012_v6_strategic_goals_sleep")
        insp_up = inspect(eng)
        assert {"strategic_goals", "sleep_consolidation_runs"} <= set(insp_up.get_table_names())
        eng.dispose()
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_v6_m5_api_control_center_and_auth(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_api.db'}")
    await _init_db(db)
    ws_root = tmp_path / "ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        api=ApiSettings(host="127.0.0.1", auth_enabled=True, admin_key="v6-m5-admin"),
        evolution=EvolutionSettings(instances_root=str(tmp_path / "inst"), repo_root=str(PROJECT_ROOT)),
        kernel_v3=KernelV3Settings(
            v6_priority_arbiter_enabled=True,
            v6_strategic_goals_enabled=True,
            v6_value_evaluator_enabled=True,
            v6_self_risk_approval_enabled=True,
            v6_sleep_consolidation_enabled=True,
            v6_quiet_daily_digest_enabled=True,
        ),
    )
    settings.governance.workspace_root = str(ws_root)
    rt = OrganismRuntime(settings=settings, db=db, auto_load_agents=False, llm_probe_fn=lambda: None)
    app = create_app(settings=settings, db=db, runtime=rt, start_scheduler=False)

    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            hdr = {"Authorization": "Bearer v6-m5-admin"}
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # Fail-closed auth check
                assert (await client.get("/v6/observability/overview")).status_code in {401, 403}
                assert (await client.post("/v6/control/halt", json={})).status_code in {401, 403}

                # T-1 Halt & Resume
                h_res = await client.post("/v6/control/halt", headers=hdr, json={"reason": "unit_halt"})
                assert h_res.status_code == 200
                assert h_res.json()["halted"] is True

                ov_halted = await client.get("/v6/observability/overview", headers=hdr)
                assert ov_halted.status_code == 200
                assert ov_halted.json()["halted"] is True
                assert ov_halted.json()["priority_precedence"] == ["T-1", "T0", "T1", "T2", "SLEEP"]

                r_res = await client.post("/v6/control/resume", headers=hdr, json={"reason": "unit_resume"})
                assert r_res.status_code == 200
                assert r_res.json()["halted"] is False

                # Directives & Ideas
                d_post = await client.post("/v6/directives", headers=hdr, json={"text": "Inspect disk health"})
                assert d_post.status_code == 200
                assert d_post.json()["directive"]["priority_tier"] == "T1"
                d_list = await client.get("/v6/directives", headers=hdr)
                assert d_list.status_code == 200
                assert len(d_list.json()) == 1

                i_post = await client.post("/v6/ideas", headers=hdr, json={"text": "Study compiler passes"})
                assert i_post.status_code == 200
                assert i_post.json()["idea"]["priority_tier"] == "T2"
                i_list = await client.get("/v6/ideas", headers=hdr)
                assert i_list.status_code == 200
                assert len(i_list.json()) == 1

                # Strategic goals POST + CRUD + actions
                sg_post = await client.post(
                    "/v6/strategic-goals",
                    headers=hdr,
                    json={
                        "title": "Harden execution latency",
                        "category": "resilience",
                        "parent_drive": "survival",
                        "milestones": ["Benchmark baseline", "Apply patch"],
                    },
                )
                assert sg_post.status_code == 200
                assert sg_post.json()["created"] is True
                gkey = sg_post.json()["goal"]["goal_key"]
                sg_list = await client.get("/v6/strategic-goals", headers=hdr)
                assert sg_list.status_code == 200
                assert any(g["goal_key"] == gkey for g in sg_list.json())

                assert (
                    await client.post(
                        f"/v6/strategic-goals/{gkey}/action",
                        headers=hdr,
                        json={"action": "boost"},
                    )
                ).json()["goal"]["priority_weight"] == pytest.approx(1.4)
                assert (
                    await client.post(
                        f"/v6/strategic-goals/{gkey}/action",
                        headers=hdr,
                        json={"action": "pause", "reason": "wait"},
                    )
                ).json()["goal"]["status"] == "PAUSED"
                assert (
                    await client.post(
                        f"/v6/strategic-goals/{gkey}/action",
                        headers=hdr,
                        json={"action": "resume"},
                    )
                ).json()["goal"]["status"] == "ACTIVE"
                assert (
                    await client.post(
                        f"/v6/strategic-goals/{gkey}/action",
                        headers=hdr,
                        json={"action": "bogus"},
                    )
                ).status_code == 422
                assert (
                    await client.post(
                        "/v6/strategic-goals/sg:missing/action",
                        headers=hdr,
                        json={"action": "pause"},
                    )
                ).status_code == 404

                # Sleep consolidation API
                s_trig = await client.post("/v6/sleep/trigger", headers=hdr, json={"reason": "api_test"})
                assert s_trig.status_code == 200
                assert s_trig.json()["sleep_run"]["status"] == "COMPLETED"
                s_runs = await client.get("/v6/sleep/runs", headers=hdr)
                assert s_runs.status_code == 200
                assert len(s_runs.json()) >= 1

                # Control Center invariants: 12 domains + V6 fields + zero raw secret leak
                cc_cfg = await client.get("/v2/control-center/config", headers=hdr)
                assert cc_cfg.status_code == 200
                cc_body = cc_cfg.json()
                assert len(cc_body["domains"]) == 12
                all_keys = {it["key"] for dom in cc_body["domains"] for it in dom["items"]}
                assert "kernel_v3.v6_priority_arbiter_enabled" in all_keys
                assert "kernel_v3.v6_self_risk_approval_enabled" in all_keys
                assert "kernel_v3.v6_sleep_consolidation_enabled" in all_keys
                assert "v6-m5-admin" not in json.dumps(cc_body)

                # V5 observability preserves old keys and appends v6_summary
                v5_obs = await client.get("/v5/observability/self-evolution", headers=hdr)
                assert v5_obs.status_code == 200
                v5_json = v5_obs.json()
                assert {"skills", "playbooks", "meta_reflection", "self_edit", "v6_summary"} <= set(v5_json.keys())
                assert v5_json["v6_summary"]["available"] is True
                assert v5_json["v6_summary"]["latest_sleep_run"]["status"] == "COMPLETED"
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_v6_m5_telegram_commands_and_quiet_daily_digest(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'v6_tg.db'}")
    await _init_db(db)
    ws_root = tmp_path / "ws_tg"
    ws_root.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        api=ApiSettings(host="127.0.0.1", auth_enabled=True, admin_key="v6-tg-admin"),
        telegram=TelegramSettings(
            enabled=True,
            bot_token="123456:fake-v6-bot",
            webhook_secret="v6-tg-sec",
            allowed_chat_ids=["777"],
            allowed_user_ids=["888"],
        ),
        kernel_v3=KernelV3Settings(
            v6_priority_arbiter_enabled=True,
            v6_strategic_goals_enabled=True,
            v6_sleep_consolidation_enabled=True,
            v6_quiet_daily_digest_enabled=True,
        ),
    )
    settings.governance.workspace_root = str(ws_root)
    rt = OrganismRuntime(settings=settings, db=db, auto_load_agents=False, llm_probe_fn=lambda: None)
    await rt.start(start_scheduler=False)

    posted: list[str] = []

    def _tg_handler(req: httpx.Request) -> httpx.Response:
        posted.append(req.read().decode())
        return httpx.Response(200, json={"ok": True, "result": {}})

    def _upd(uid: int, text: str) -> dict[str, Any]:
        return {
            "update_id": uid,
            "message": {
                "from": {"id": 888, "username": "joel"},
                "chat": {"id": 777},
                "text": text,
            },
        }

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_tg_handler)) as tg_hc:
            notifier = TelegramNotifier(settings.telegram, http_client=tg_hc)
            poller = TelegramPoller(
                settings=settings.telegram,
                notifier=notifier,
                webhook_handler=rt.telegram_webhook,
                human_bridge=rt.human_bridge,
                repo=rt.repo,
                lifecycle=rt.lifecycle,
                priority_arbiter=rt.priority_arbiter,
                strategic_goal_manager=rt.strategic_goal_manager,
                sleep_engine=rt.sleep_engine,
            )

            halt_r = await poller.handle_polled_update(_upd(1, "/halt emergency_drill"))
            assert halt_r["kind"] == "v6_halt"
            assert (await rt.priority_arbiter.is_halted())[0] is True

            res_r = await poller.handle_polled_update(_upd(2, "/resume all_clear"))
            assert res_r["kind"] == "v6_resume"
            assert (await rt.priority_arbiter.is_halted())[0] is False

            do_r = await poller.handle_polled_update(_upd(3, "/do Check nginx config"))
            assert do_r["kind"] == "v6_directive"
            assert len(await rt.priority_arbiter.list_open_directives()) == 1

            idea_r = await poller.handle_polled_update(_upd(4, "/idea Explore Rust async traits"))
            assert idea_r["kind"] == "v6_idea"
            assert len(await rt.priority_arbiter.list_open_ideas()) == 1

            await rt.strategic_goal_manager.propose_or_activate(
                {
                    "title": "Build regression armor",
                    "category": "resilience",
                    "parent_drive": "survival",
                    "milestones": ["Audit flaky specs"],
                }
            )
            goals_r = await poller.handle_polled_update(_upd(5, "/goals"))
            assert goals_r["kind"] == "v6_goals" and goals_r["count"] == 1
            assert any("衍生目标树" in p and "Audit flaky specs" in p for p in posted)

            # /sleep returns read-only report + inline trigger button; /sleep run and callback execute sleep
            sleep_rep0 = await poller.handle_polled_update(_upd(6, "/sleep"))
            assert sleep_rep0["kind"] == "v6_sleep_report" and sleep_rep0["count"] == 0

            sleep_r = await poller.handle_polled_update(_upd(7, "/sleep run"))
            assert sleep_r["kind"] == "v6_sleep"
            assert sleep_r["sleep_run"]["status"] == "COMPLETED"

            sleep_rep1 = await poller.handle_polled_update(_upd(8, "/sleep"))
            assert sleep_rep1["kind"] == "v6_sleep_report" and sleep_rep1["count"] == 1

            sleep_cb = await poller.handle_polled_update(
                {
                    "update_id": 9,
                    "callback_query": {
                        "id": "cb_sleep_1",
                        "from": {"id": 888, "username": "joel"},
                        "message": {"chat": {"id": 777}, "message_id": 100},
                        "data": "v6_sleep:run",
                    },
                }
            )
            assert sleep_cb["kind"] == "v6_sleep"
            assert sleep_cb["sleep_run"]["status"] == "COMPLETED"

            from app.notifications.telegram import format_notification_message

            rcpt_txt, _ = format_notification_message(
                {
                    "kind": "v6_directive_completed",
                    "directive_key": do_r["directive"]["directive_key"],
                    "text": "Check nginx config",
                    "succeeded": True,
                    "summary": "All vhosts valid",
                }
            )
            assert "T1 人工指令交付回执" in rcpt_txt and "All vhosts valid" in rcpt_txt

        assert len(posted) >= 9

        # HumanBridge quiet daily digest collapses duplicate milestone_report within 24h
        hb = HumanBridge(
            repo=rt.repo,
            enabled=True,
            cooldown_minutes=1,
            topic_dedup_hours=1.0,
            quiet_daily_digest_enabled=True,
        )
        first = await hb.maybe_send_outreach(
            kind="milestone_report",
            topic_key="topic-a",
            title="Milestone A",
            message="Completed A",
        )
        assert first["sent"] is True
        # Simulate 3 hours elapsed (> 1m global cooldown, still inside 24h quiet digest window)
        three_h_ago = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        await rt.repo.upsert_world_item(
            kind="human_outreach_log",
            key="topic-a",
            value={"kind": "milestone_report", "title": "Milestone A", "sent_at": three_h_ago},
            status="sent",
            source="human_bridge:milestone_report",
        )
        await rt.repo.upsert_world_item(
            kind="human_digest_state",
            key="milestone_report",
            value={"last_sent_at": three_h_ago, "pending_items": []},
            status="active",
            source="human_bridge:digest",
        )
        second = await hb.maybe_send_outreach(
            kind="milestone_report",
            topic_key="topic-b",
            title="Milestone B",
            message="Completed B",
        )
        assert second["sent"] is False
        assert second["reason"] == "quiet_daily_digest_collapsed"
        # Urgent ask_human is NEVER suppressed by quiet digest
        urgent = await hb.maybe_send_outreach(
            kind="ask_human",
            topic_key="urgent-blocker",
            title="Need Decision",
            message="Need confirmation",
        )
        assert urgent["sent"] is True
    finally:
        await rt.stop()
        await db.dispose()


@pytest.mark.asyncio
async def test_v6_m5_loop_halt_zero_llm_and_risk_and_soak(tmp_path: Path):
    db_file = tmp_path / "v6_loop.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    db = Database(db_url)
    await _init_db(db)

    class _FailIfCalledBrain:
        async def assess(self, *_args, **_kwargs):  # pragma: no cover - must never run when halted
            raise AssertionError("Brain must not be called when T-1 halt is active")

    settings = Settings(
        api=ApiSettings(host="127.0.0.1", auth_enabled=True, admin_key="v6-loop-admin"),
        kernel_v3=KernelV3Settings(
            v6_priority_arbiter_enabled=True,
            v6_strategic_goals_enabled=True,
            v6_self_risk_approval_enabled=True,
            v6_sleep_consolidation_enabled=True,
        ),
    )
    settings.governance.workspace_root = str(tmp_path / "ws_loop")
    (tmp_path / "ws_loop").mkdir(parents=True, exist_ok=True)
    rt = OrganismRuntime(
        settings=settings,
        db=db,
        brain=_FailIfCalledBrain(),
        auto_load_agents=False,
        llm_probe_fn=lambda: None,
    )
    try:
        await rt.start(start_scheduler=False)
        assert isinstance(rt.loop, AutonomousLoop)
        await rt.priority_arbiter.trigger_halt(reason="loop_smoke_halt", operator="joel")
        cyc = await rt.loop.run_cycle()
        assert cyc["outcome"] == "HALTED"
        assert rt.lifecycle.state == LifecycleState.PAUSED

        # DigitalRiskAssessor smoke
        safe_plan = ActionPlan(
            goal_title="Analyze repo",
            objective="Run unit check",
            description="Inspect pytest timing",
            assigned_agent="codex",
            permission_level=PermissionLevel.L1.value,
            execution_mode="codex",
            verification=[VerificationSpec(kind="non_empty_output")],
        )
        assert (await DigitalRiskAssessor(repo=rt.repo).assess_plan(safe_plan, drive_type=DriveType.SURVIVAL.value)).allowed is True

        soak = await run_v5_soak_check(
            repo_root=PROJECT_ROOT,
            instances_root=str(tmp_path / "inst_none"),
            min_free_disk_ratio=0.01,
            db_url=db_url,
        )
        assert soak["checks"]["v6_cognitive_health"]["ok"] is True
        assert soak["checks"]["v6_cognitive_health"]["t_minus_1_halted"] is True
    finally:
        await rt.stop()
        await db.dispose()
