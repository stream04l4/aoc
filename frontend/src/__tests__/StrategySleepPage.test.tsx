import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { StrategySleepPage } from '../pages/StrategySleepPage';
import { clearStoredToken, setStoredToken } from '../api/client';

describe('V6.0 StrategySleepPage UI', () => {
  beforeEach(() => {
    clearStoredToken();
    setStoredToken('tok-v6-admin');
    vi.restoreAllMocks();
  });

  it('renders 5-tier precedence, L0->L1->L2 strategic goal tree, credit assignment & sleep report', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/v6/observability/overview')) {
        return new Response(
          JSON.stringify({
            read_only: true,
            priority_precedence: ['T-1', 'T0', 'T1', 'T2', 'SLEEP'],
            flags: { v6_max_active_strategic_goals: 4, v6_strategic_goal_t2_quota_ratio: 0.25 },
            halted: false,
            halt_state: {},
            open_directives_count: 1,
            open_ideas_count: 1,
            open_directives: [{ directive_key: 'dir:abc1', text: 'Inspect logs', sender: 'joel' }],
            open_ideas: [{ idea_key: 'idea:xyz1', text: 'Explore Rust macros', sender: 'joel' }],
            strategic_goals_summary: { total: 1, by_status: { ACTIVE: 1 } },
            latest_sleep_run: {
              run_key: 'sleep:20261201_170000_aa11',
              status: 'COMPLETED',
              memories_compacted: 3,
              skills_tidied: 2,
              summary: { rules_cleaned: 1 },
            },
          }),
          { status: 200 }
        );
      }
      if (url.includes('/v6/strategic-goals')) {
        return new Response(
          JSON.stringify([
            {
              goal_key: 'sg:cap_01',
              title: '提升 Skill-First 跨任务复用率',
              parent_drive: 'reproduction',
              category: 'capability_leverage',
              status: 'ACTIVE',
              value_score: 0.782,
              value_tier: 'HIGH_VALUE',
              priority_weight: 1.35,
              tasks_succeeded: 4,
              tasks_failed: 0,
              evaluation_history: [
                { r_score: 0.84, drive_imp: 0.8, hard_output: 0.9, efficiency: 0.85 },
              ],
              milestones: [
                { milestone_key: 'm1', title: '抽象公共测试模板', status: 'done' },
                { milestone_key: 'm2', title: '连续两窗复用率 >= 50%', status: 'open' },
              ],
            },
          ]),
          { status: 200 }
        );
      }
      if (url.includes('/v6/sleep/runs')) {
        return new Response(
          JSON.stringify([
            {
              run_key: 'sleep:20261201_170000_aa11',
              trigger_reason: 'drives_satisfied',
              status: 'COMPLETED',
              memories_compacted: 3,
              skills_tidied: 2,
              goals_evaluated: 1,
              goals_pruned: 0,
              bytes_reclaimed: 2048,
              duration_seconds: 1.42,
              summary: { rules_cleaned: 1 },
            },
          ]),
          { status: 200 }
        );
      }
      if (url.includes('/v2/control-center/drives')) {
        return new Response(
          JSON.stringify({
            current: [
              { drive_type: 'survival', satisfaction: 0.91 },
              { drive_type: 'reproduction', satisfaction: 0.74 },
              { drive_type: 'curiosity', satisfaction: 0.68 },
            ],
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    render(
      <StrategySleepPage
        refreshTick={0}
        principal={{ name: 'joel', scopes: ['read', 'control', 'approve'], source: 'static' }}
      />
    );

    await waitFor(() => {
      expect(screen.getByText('提升 Skill-First 跨任务复用率')).toBeInTheDocument();
    });
    expect(screen.getByText('L2 · 抽象公共测试模板')).toBeInTheDocument();
    expect(screen.getByText('0.782')).toBeInTheDocument();
    expect(screen.getByText('sleep:20261201_170000_aa11')).toBeInTheDocument();
    expect(screen.getByText('技能 2 · 规则 1')).toBeInTheDocument();
  });
});
