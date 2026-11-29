"""Unit tests: bounded output repair (generation layer) + timeout reroute (orchestration layer).

Deterministic coverage (stub gateway / pure functions, no network, no LLM):

Generation layer (CognitionBrain.synthesize_research, V5.5.x bounded-synthesis guard):
  1. empty format         -> bounded degraded retry recovers / degrades to minimal memo
  2. truncated format     -> markdown fence repair (TRUNCATED_REPAIRED)
  3. short-format         -> long synthesis/findings bounded (SHORTENED)
  4. incomplete output    -> degraded retry then deterministic DEGRADED memo
  5. normal generation    -> pass-through regression, all counters stay zero
  6. guard switch off     -> original unguarded path restored (reversible)
  7. goal generation      -> normal pass-through regression under the existing guard

Orchestration layer (app.drives.arbitration timeout reroute):
  8. code-exec timeout + research phrasing   -> brain_research L0 reroute
  9. code-exec timeout + engineering task    -> smaller split subtasks
 10. code-exec timeout + small task          -> bounded degraded retry (reduced timeout)
 11. non-timeout / non-code-exec / disabled  -> no reroute (behavior preserved)
"""

from __future__ import annotations

from typing import Any

import pytest

from app.cognition.brain import CognitionBrain
from app.cognition.gateway import LLMGatewayInterface
from app.cognition.interfaces import (
    BrainResearchOutput,
    BrainSchemaError,
    CognitiveContext,
    GoalProposal,
    ResearchSynthesisContext,
    get_research_guard_config,
    reset_research_guard_config,
)
from app.cognition.preflight import reset_goal_plan_guard_config
from app.drives.arbitration import (
    REROUTE_MODE_DEGRADED_RETRY,
    REROUTE_MODE_NONE,
    REROUTE_MODE_RESEARCH,
    REROUTE_MODE_SPLIT,
    TIMEOUT_NO_REROUTE,
    TIMEOUT_REROUTE_DISABLED,
    TIMEOUT_REROUTE_DEGRADED_RETRY,
    TIMEOUT_REROUTE_RESEARCH,
    TIMEOUT_REROUTE_SPLIT,
    TimeoutRerouteConfig,
    compute_timeout_reroute,
    reset_timeout_reroute_config,
)
from app.drives.interfaces import DriveDecision
from app.perception.interfaces import Observation

_DEGRADED_MARKER = "The previous research synthesis was empty or incomplete"
VALID_FINDING = "证据显示 A 网关延迟更低"
VALID_MARKDOWN = "## 结论\n\n综合两条证据，A 网关在延迟上占优。"


@pytest.fixture(autouse=True)
def _reset_guard_configs():
    reset_goal_plan_guard_config()
    reset_research_guard_config()
    reset_timeout_reroute_config()
    yield
    reset_goal_plan_guard_config()
    reset_research_guard_config()
    reset_timeout_reroute_config()


class _ScriptedGateway(LLMGatewayInterface):
    """Deterministic gateway returning scripted responses and recording prompts."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.prompts: list[str] = []

    async def complete_structured(
        self,
        operation: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_cls: type,
        *,
        cycle_id=None,
        task_id=None,
        emergency: bool = False,
    ):
        self.prompts.append(system_prompt)
        if not self.script:
            raise AssertionError(f"unexpected extra LLM call on '{operation}'")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def health_check(self) -> dict[str, Any]:
        return {"available": True, "latency_ms": 0.0, "status_code": 200}

    async def record_external_usage(
        self,
        source: str,
        total_tokens: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        seconds: float = 0.0,
        cycle_id=None,
        task_id=None,
        details: dict[str, Any] | None = None,
    ) -> None:
        return None


def _research_context() -> ResearchSynthesisContext:
    return ResearchSynthesisContext(goal_title="LLM 网关调研")


def _timeout_execution(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "TIMEOUT",
        "agent_id": "codex",
        "timeout_seconds": 600,
        "elapsed_seconds": 600,
    }
    base.update(overrides)
    return base


def _engineering_plan(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "execution_mode": "codex",
        "assigned_agent": "codex",
        "permission_level": "L1",
        "goal_title": "实现技能",
        "objective": "实现并重构 skill.py，修复边界情况",
        "success_criteria": ["核心解析可用", "边界情况覆盖", "单元测试通过", "输出文档齐全"],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Generation layer: empty format (bounded degraded retry / degradation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_research_synthesis_empty_content_degraded_retry_recovers():
    gateway = _ScriptedGateway(
        [
            BrainSchemaError("empty content"),
            BrainResearchOutput(key_findings=[VALID_FINDING], synthesis_markdown=VALID_MARKDOWN, confidence=0.8),
        ]
    )
    out = await CognitionBrain(gateway).synthesize_research(_research_context())
    assert len(gateway.prompts) == 2
    assert _DEGRADED_MARKER in gateway.prompts[1]  # bounded degraded compact-output retry
    assert out.synthesis_guard_report.degraded_retry_count == 1
    assert out.synthesis_guard in {"OK", "SHORTENED"}
    assert VALID_FINDING in out.key_findings


@pytest.mark.asyncio
async def test_research_synthesis_empty_content_exhausts_to_degraded_output():
    gateway = _ScriptedGateway([BrainSchemaError("empty content"), BrainSchemaError("empty content again")])
    out = await CognitionBrain(gateway).synthesize_research(_research_context())
    # Incomplete-output degradation: deterministic bounded memo, never raises
    assert out.synthesis_guard == "DEGRADED"
    assert out.synthesis_guard_report.degraded_retry_count == 1
    assert out.synthesis_guard_report.verdict == "DEGRADED"
    assert out.key_findings, "degraded memo must carry a bounded key finding"
    assert "回退" in out.key_findings[0]
    assert "占位简报" in out.synthesis_markdown
    assert len(out.synthesis_markdown) <= get_research_guard_config().max_synthesis_chars
    assert out.human_brief and len(out.human_brief) <= get_research_guard_config().max_brief_chars


@pytest.mark.asyncio
async def test_research_synthesis_incomplete_output_degrades():
    # schema-valid but near-empty (no findings, short memo) -> degraded retry -> DEGRADED
    gateway = _ScriptedGateway(
        [
            BrainResearchOutput(key_findings=[], synthesis_markdown="short"),
            BrainResearchOutput(key_findings=[], synthesis_markdown="still short"),
        ]
    )
    out = await CognitionBrain(gateway).synthesize_research(_research_context())
    assert len(gateway.prompts) == 2
    assert _DEGRADED_MARKER in gateway.prompts[1]
    assert out.synthesis_guard == "DEGRADED"
    assert out.synthesis_guard_report.degraded_retry_count == 1


# ---------------------------------------------------------------------------
# 2. Generation layer: truncated format (markdown fence repair)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_research_synthesis_truncated_markdown_repaired():
    truncated_md = "## 发现\n\n证据摘录如下：\n```\ncode line without closing fence"
    gateway = _ScriptedGateway(
        [BrainResearchOutput(key_findings=[VALID_FINDING], synthesis_markdown=truncated_md, confidence=0.7)]
    )
    out = await CognitionBrain(gateway).synthesize_research(_research_context())
    assert out.synthesis_guard == "TRUNCATED_REPAIRED"
    assert out.synthesis_markdown.count("```") % 2 == 0  # fence closed
    assert "code line without closing fence" in out.synthesis_markdown  # content preserved
    assert VALID_FINDING in out.key_findings
    assert "repaired truncated synthesis markdown" in " ".join(out.synthesis_guard_report.repair_notes)


# ---------------------------------------------------------------------------
# 3. Generation layer: short-format validation (bounded long output)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_research_synthesis_long_output_shortened():
    cfg = get_research_guard_config()
    gateway = _ScriptedGateway(
        [
            BrainResearchOutput(
                key_findings=["长" * 500],
                synthesis_markdown=("段落内容，用于填充长度。" * 400),
                human_brief="长" * 500,
                confidence=0.9,
            )
        ]
    )
    out = await CognitionBrain(gateway).synthesize_research(_research_context())
    assert out.synthesis_guard == "SHORTENED"
    assert len(out.synthesis_markdown) <= cfg.soft_synthesis_chars
    assert all(len(f) <= cfg.max_finding_chars for f in out.key_findings)
    assert out.human_brief is not None and len(out.human_brief) <= cfg.max_brief_chars


# ---------------------------------------------------------------------------
# 4. Generation layer: normal generation regression
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_research_synthesis_normal_passthrough_regression():
    gateway = _ScriptedGateway(
        [BrainResearchOutput(key_findings=[VALID_FINDING], synthesis_markdown=VALID_MARKDOWN, confidence=0.9)]
    )
    out = await CognitionBrain(gateway).synthesize_research(_research_context())
    assert len(gateway.prompts) == 1  # no extra LLM call for a healthy candidate
    assert _DEGRADED_MARKER not in gateway.prompts[0]
    assert out.synthesis_guard == "OK"
    report = out.synthesis_guard_report
    assert report.verdict == "OK"
    assert report.degraded_retry_count == 0
    assert report.repair_notes == []
    assert out.key_findings == [VALID_FINDING]
    assert out.synthesis_markdown == VALID_MARKDOWN
    assert out.confidence == 0.9


@pytest.mark.asyncio
async def test_research_guard_disabled_restores_original_path():
    gateway = _ScriptedGateway([BrainSchemaError("empty content")])
    brain = CognitionBrain(gateway, research_guard_enabled=False)
    assert brain.research_guard_enabled is False
    with pytest.raises(BrainSchemaError):  # original unguarded behavior: error propagates
        await brain.synthesize_research(_research_context())

    healthy = BrainResearchOutput(key_findings=[VALID_FINDING], synthesis_markdown=VALID_MARKDOWN, confidence=0.5)
    gateway2 = _ScriptedGateway([healthy])
    out = await CognitionBrain(gateway2, research_guard_enabled=False).synthesize_research(_research_context())
    assert out.synthesis_guard == ""  # unguarded path leaves guard fields untouched


@pytest.mark.asyncio
async def test_goal_generation_normal_regression():
    # Pre-existing goal/plan guard path: healthy candidate passes through unchanged.
    valid_goal = GoalProposal(title="研究认知架构", description="只读阅读代码并输出简短笔记", drive_type="curiosity")
    gateway = _ScriptedGateway([valid_goal])
    context = CognitiveContext(
        observation=Observation(),
        drives=[],
        decision=DriveDecision(selected_drive="curiosity", priority_score=1.0, reason="test"),
        goal=valid_goal,
    )
    out = await CognitionBrain(gateway).generate_goal(context)
    assert len(gateway.prompts) == 1
    assert out.title == valid_goal.title
    assert out.description == valid_goal.description
    assert out.drive_type == "curiosity"
    assert out.output_guard_report.verdict == "OK"
    assert out.output_guard_report.degraded_retry_count == 0


# ---------------------------------------------------------------------------
# 5. Orchestration layer: timeout reroute
# ---------------------------------------------------------------------------


def test_timeout_reroute_research_mode():
    decision = compute_timeout_reroute(
        _timeout_execution(),
        {
            "execution_mode": "codex",
            "assigned_agent": "codex",
            "goal_title": "研究网关对比",
            "objective": "调研并对比三种 LLM 网关架构，输出简短综述",
            "success_criteria": [],
        },
    )
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_RESEARCH
    assert decision.reason_code == TIMEOUT_REROUTE_RESEARCH
    assert decision.new_execution_mode == "brain_research"
    assert decision.new_assigned_agent == "brain_research"
    assert decision.new_permission_level == "L0"
    assert 0 < decision.new_timeout_seconds <= 600
    assert decision.research_hint_score >= 1 and decision.code_write_score == 0


def test_timeout_reroute_split_smaller_tasks():
    decision = compute_timeout_reroute(_timeout_execution(), _engineering_plan())
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_SPLIT
    assert decision.reason_code == TIMEOUT_REROUTE_SPLIT
    assert 2 <= len(decision.split_tasks) <= 3
    sub_timeout = decision.new_timeout_seconds
    assert 0 < sub_timeout < 600  # strictly smaller than the original timeout
    assert decision.new_execution_mode == "codex"
    assert decision.new_permission_level == "L1"
    seen: list[str] = []
    for task in decision.split_tasks:
        assert task.timeout_seconds == sub_timeout
        assert task.success_criteria, "each subtask must carry bounded success criteria"
        assert task.execution_mode == "codex"
        seen.extend(task.success_criteria)
    assert sorted(seen) == sorted(_engineering_plan()["success_criteria"])  # disjoint full coverage


def test_timeout_reroute_degraded_retry():
    decision = compute_timeout_reroute(
        _timeout_execution(timeout_seconds=480, elapsed_seconds=480),
        _engineering_plan(objective="修复一个小函数", success_criteria=["done"]),
    )
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_DEGRADED_RETRY
    assert decision.reason_code == TIMEOUT_REROUTE_DEGRADED_RETRY
    assert decision.split_tasks == []
    assert decision.new_timeout_seconds < 480
    assert decision.new_timeout_seconds >= TimeoutRerouteConfig().min_timeout_seconds
    assert decision.new_execution_mode == "codex"


def test_timeout_reroute_timeout_clamped_to_bounds():
    cfg = TimeoutRerouteConfig()
    # tiny original timeout -> degraded retry clamped UP to the minimum bound
    decision = compute_timeout_reroute(
        _timeout_execution(timeout_seconds=100, elapsed_seconds=100),
        _engineering_plan(objective="修复一个小函数", success_criteria=["done"]),
        config=cfg,
    )
    assert decision.new_timeout_seconds == cfg.min_timeout_seconds
    # oversized original timeout -> research reroute clamped to research bound
    decision2 = compute_timeout_reroute(
        _timeout_execution(timeout_seconds=3600, elapsed_seconds=3600),
        {"execution_mode": "codex", "assigned_agent": "codex", "objective": "调研并总结外部资料"},
        config=cfg,
    )
    assert decision2.mode == REROUTE_MODE_RESEARCH
    assert decision2.new_timeout_seconds == min(cfg.research_timeout_seconds, cfg.max_timeout_seconds)


def test_timeout_reroute_not_timeout_no_action():
    decision = compute_timeout_reroute(
        {"status": "SUCCEEDED", "agent_id": "codex", "timeout_seconds": 600, "elapsed_seconds": 120},
        _engineering_plan(),
    )
    assert decision.reroute is False
    assert decision.mode == REROUTE_MODE_NONE
    assert decision.reason_code == TIMEOUT_NO_REROUTE
    assert decision.split_tasks == []


def test_timeout_reroute_elapsed_based_detection():
    # no status flag, but elapsed reached the configured timeout
    decision = compute_timeout_reroute(
        {"status": "FAILED", "agent_id": "codex", "timeout_seconds": 300, "elapsed_seconds": 300},
        _engineering_plan(objective="implement a fix", success_criteria=["a", "b", "c"]),
    )
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_SPLIT


def test_timeout_reroute_non_code_exec_no_action():
    decision = compute_timeout_reroute(
        _timeout_execution(agent_id="brain_research"),
        {"execution_mode": "brain_research", "assigned_agent": "brain_research", "objective": "research something"},
    )
    assert decision.reroute is False
    assert decision.mode == REROUTE_MODE_NONE
    assert decision.reason_code == TIMEOUT_NO_REROUTE


def test_timeout_reroute_long_objective_split_fallback():
    long_objective = (
        "第一步完整读取仓库目录结构，梳理所有入口模块与依赖关系，并输出一份结构说明。"
        "第二步实现核心解析逻辑，保持对外接口向后兼容，不改动现有公开函数签名。"
        "第三步补充单元测试，覆盖边界情况、异常输入以及历史回归场景，确保全部通过。"
        "第四步整理输出文档，验证整体构建与静态检查通过，并记录本次变更的回滚方式。"
        "第五步清理所有临时脚本与调试产物，确认工作区干净、可独立回滚且不影响主线。"
    )
    assert len(long_objective) >= 160
    decision = compute_timeout_reroute(
        _timeout_execution(),
        _engineering_plan(objective=long_objective, success_criteria=[]),
    )
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_SPLIT
    assert len(decision.split_tasks) >= 2
    assert all(task.success_criteria for task in decision.split_tasks)


def test_timeout_reroute_disabled_by_config():
    decision = compute_timeout_reroute(
        _timeout_execution(),
        _engineering_plan(objective="调研并对比三种架构"),
        config=TimeoutRerouteConfig(enabled=False),
    )
    assert decision.reroute is False
    assert decision.mode == REROUTE_MODE_NONE
    assert decision.reason_code == TIMEOUT_REROUTE_DISABLED
