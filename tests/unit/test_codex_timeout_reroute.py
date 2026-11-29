"""Unit tests: codex execution timeout -> bounded reroute / task split with a finite retry cap.

Deterministic coverage (pure functions + in-memory ledger; no network, no LLM):
  1. codex timeout + engineering task    -> split into smaller bounded subtasks
  2. codex timeout + research phrasing   -> reroute to in-kernel brain_research (L0)
  3. repeated timeouts on one task key   -> exactly max_reroutes reroutes, then an
     explicit TIMEOUT_REROUTE_RETRY_EXHAUSTED (finite cap: no silent failure,
     no unbounded retry)
  4. stateless prior_reroutes cap        -> compute_timeout_reroute honors the cap
  5. ledger reset                        -> reroute budget restored after task completion
  6. non-timeout codex attempt           -> no reroute (behavior preserved)
"""

from __future__ import annotations

import pytest

from app.drives.arbitration import (
    REROUTE_MODE_NONE,
    REROUTE_MODE_RESEARCH,
    REROUTE_MODE_SPLIT,
    TIMEOUT_NO_REROUTE,
    TIMEOUT_REROUTE_RETRY_EXHAUSTED,
    TimeoutRerouter,
    TimeoutRerouteConfig,
    compute_timeout_reroute,
    reset_timeout_reroute_config,
)


@pytest.fixture(autouse=True)
def _reset_reroute_config():
    reset_timeout_reroute_config()
    yield
    reset_timeout_reroute_config()


def _timeout_execution(**overrides) -> dict:
    row = {
        "status": "TIMEOUT",
        "timed_out": True,
        "agent_id": "codex",
        "execution_mode": "codex",
        "timeout_seconds": 600,
        "elapsed_seconds": 600,
        "error": "execution timed out after 600s",
    }
    row.update(overrides)
    return row


def _engineering_plan() -> dict:
    return {
        "goal_title": "重构 AOC 网关模块",
        "objective": "实现网关限流并修复超时重试逻辑，编写回归测试",
        "execution_mode": "codex",
        "assigned_agent": "codex",
        "permission_level": "L1",
        "timeout_seconds": 600,
        "success_criteria": ["限流逻辑实现", "超时重试逻辑修复", "回归测试通过"],
    }


def _research_plan() -> dict:
    return {
        "goal_title": "调研 LLM 网关超时策略",
        "objective": "阅读并对比主流 LLM 网关的超时与重试策略，输出综述",
        "execution_mode": "codex",
        "assigned_agent": "codex",
        "permission_level": "L0",
        "timeout_seconds": 600,
    }


# --- reroute behavior -----------------------------------------------------------

def test_codex_timeout_reroutes_to_smaller_split_tasks():
    decision = compute_timeout_reroute(_timeout_execution(), _engineering_plan())
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_SPLIT
    assert decision.reason_code != TIMEOUT_REROUTE_RETRY_EXHAUSTED
    assert len(decision.split_tasks) >= 2
    for task in decision.split_tasks:
        assert task.title and task.objective
        assert 0 < task.timeout_seconds < 600
    assert decision.split_tasks[0].timeout_seconds < decision.original_timeout_seconds


def test_codex_timeout_research_phrased_reroutes_to_brain_research():
    decision = compute_timeout_reroute(_timeout_execution(), _research_plan())
    assert decision.reroute is True
    assert decision.mode == REROUTE_MODE_RESEARCH
    assert decision.new_execution_mode == "brain_research"
    assert decision.new_assigned_agent == "brain_research"
    assert decision.new_permission_level == "L0"
    assert 0 < decision.new_timeout_seconds <= 300


def test_non_timeout_codex_attempt_no_reroute():
    decision = compute_timeout_reroute(
        {
            "status": "SUCCEEDED",
            "agent_id": "codex",
            "execution_mode": "codex",
            "timeout_seconds": 600,
            "elapsed_seconds": 120,
        },
        _engineering_plan(),
    )
    assert decision.reroute is False
    assert decision.reason_code == TIMEOUT_NO_REROUTE


# --- finite retry cap (bounded reroute, no silent failure, no unbounded retry) ---

def test_timeout_reroute_bounded_retry_cap_no_unbounded_retry():
    rerouter = TimeoutRerouter(TimeoutRerouteConfig(max_reroutes=2))
    reroutes = 0
    exhausted = None
    for _ in range(10):
        decision = rerouter.decide(_timeout_execution(), _engineering_plan(), key="task-42")
        if decision.reroute:
            reroutes += 1
            continue
        if decision.reason_code == TIMEOUT_REROUTE_RETRY_EXHAUSTED:
            exhausted = decision
            break
        pytest.fail(f"unexpected non-exhausted verdict: {decision.reason_code}")
    assert reroutes == 2, "reroute budget must be exactly max_reroutes (bounded, not unbounded)"
    assert exhausted is not None, "cap exhaustion must be reported explicitly (never silent)"
    assert exhausted.reroute is False
    assert exhausted.mode == REROUTE_MODE_NONE
    assert exhausted.notes, "exhaustion must carry an explicit reason note"
    assert rerouter.reroute_count("task-42") == 2


def test_compute_timeout_reroute_prior_reroutes_honors_cap_stateless():
    decision = compute_timeout_reroute(_timeout_execution(), _engineering_plan(), prior_reroutes=2)
    assert decision.reroute is False
    assert decision.mode == REROUTE_MODE_NONE
    assert decision.reason_code == TIMEOUT_REROUTE_RETRY_EXHAUSTED
    assert decision.prior_reroutes == 2
    assert decision.reroute_cap == 2
    assert decision.notes


def test_timeout_rerouter_reset_restores_reroute_budget():
    rerouter = TimeoutRerouter(TimeoutRerouteConfig(max_reroutes=1))
    first = rerouter.decide(_timeout_execution(), _engineering_plan(), key="t")
    assert first.reroute is True
    second = rerouter.decide(_timeout_execution(), _engineering_plan(), key="t")
    assert second.reroute is False
    assert second.reason_code == TIMEOUT_REROUTE_RETRY_EXHAUSTED
    rerouter.reset("t")
    third = rerouter.decide(_timeout_execution(), _engineering_plan(), key="t")
    assert third.reroute is True
    assert rerouter.reroute_count("t") == 1
