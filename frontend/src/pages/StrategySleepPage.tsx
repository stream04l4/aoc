import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  CheckCircle2,
  Circle,
  Flame,
  Lightbulb,
  Moon,
  OctagonAlert,
  Pause,
  Play,
  Plus,
  ShieldCheck,
  Target,
  Trash2,
  TrendingUp,
} from 'lucide-react';
import {
  apiRequest,
  formatPct,
  formatTime,
  hasScope,
  PrincipalInfo,
} from '../api/client';
import {
  Button,
  Card,
  CardHeader,
  EmptyState,
  ErrorBanner,
  LoadingPanel,
  StatCard,
  StatusBadge,
} from '../components/ui';

const DRIVE_META: { key: 'survival' | 'reproduction' | 'curiosity'; label: string; hint: string }[] = [
  { key: 'survival', label: 'L0 · SURVIVAL 生存', hint: '磁盘余量 / 韧性容错 / 故障恢复' },
  { key: 'reproduction', label: 'L0 · REPRODUCTION 繁衍', hint: '技能复用复利 / 可验收信誉' },
  { key: 'curiosity', label: 'L0 · CURIOSITY 好奇', hint: '知识地图 / 跨界未知探索' },
];

const CATEGORY_LABELS: Record<string, string> = {
  self_evolution: '自我进化',
  resource_margin: '资源余量',
  capability_leverage: '能力复利',
  verifiable_reputation: '可验收信誉',
  knowledge_map: '知识地图',
  resilience: '系统韧性',
};

const IDEA_ORIGIN_FILTERS: { id: string; label: string }[] = [
  { id: 'all', label: '全部来源' },
  { id: 'self_evolution', label: '自进化' },
  { id: 'meta_reflection', label: '元反思' },
  { id: 'self_curiosity', label: '自主思考' },
  { id: 'human_chat', label: '对话提取' },
  { id: 'human_manual', label: '人工投喂' },
];

const ORIGIN_LABELS: Record<string, string> = {
  self_evolution: '自进化',
  meta_reflection: '元反思',
  self_curiosity: '自主思考',
  human_chat: '对话提取',
  human_manual: '人工投喂',
};

const TIER_DESCS: Record<string, string> = {
  'T-1': '人工硬急停',
  T0: '生存危机抢占',
  T1: '明确指令穿透',
  T2: '衍生目标与探索',
  SLEEP: '可抢占睡眠熵减',
};

function formatBytes(b: number): string {
  if (!b || b <= 0) return '0 B';
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

export function StrategySleepPage({
  refreshTick,
  principal,
}: {
  refreshTick: number;
  principal: PrincipalInfo;
}) {
  const [overview, setOverview] = useState<any>(null);
  const [goals, setGoals] = useState<any[]>([]);
  const [sleepRuns, setSleepRuns] = useState<any[]>([]);
  const [drivesData, setDrivesData] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [confirmHalt, setConfirmHalt] = useState(false);
  const [showArchivedGoals, setShowArchivedGoals] = useState(false);

  // Manual creation & quick queues
  const [showCreateGoal, setShowCreateGoal] = useState(false);
  const [sgTitle, setSgTitle] = useState('');
  const [sgDrive, setSgDrive] = useState<'survival' | 'reproduction' | 'curiosity'>('reproduction');
  const [sgCategory, setSgCategory] = useState('capability_leverage');
  const [sgMilestones, setSgMilestones] = useState('');
  const [dirText, setDirText] = useState('');
  const [ideaText, setIdeaText] = useState('');
  const [ideaCategory, setIdeaCategory] = useState('self_evolution');
  const [ideaOriginFilter, setIdeaOriginFilter] = useState('all');

  const canControl = hasScope(principal, 'control');

  const load = useCallback(() => {
    Promise.all([
      apiRequest('/v6/observability/overview'),
      apiRequest('/v6/strategic-goals?limit=50'),
      apiRequest('/v6/sleep/runs?limit=15'),
      apiRequest('/v2/control-center/drives?hours=24').catch(() => null),
    ])
      .then(([ov, sg, sr, dr]) => {
        setOverview(ov);
        setGoals(Array.isArray(sg) ? sg : []);
        setSleepRuns(Array.isArray(sr) ? sr : []);
        if (dr) setDrivesData(dr);
        setErr(null);
      })
      .catch((e) => setErr(e?.detail || e?.message || '加载 V6 战略目标与睡眠状态失败'))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load, refreshTick]);

  const driveSatisfactions = useMemo(() => {
    const out: Record<string, number> = {};
    for (const d of drivesData?.current || []) {
      out[String(d.drive_type).toLowerCase()] = Number(d.satisfaction ?? 0);
    }
    return out;
  }, [drivesData]);

  const activeOrPausedGoals = useMemo(
    () => goals.filter((g) => g.status === 'ACTIVE' || g.status === 'PAUSED' || g.status === 'PROPOSED'),
    [goals]
  );
  const closedGoals = useMemo(
    () => goals.filter((g) => g.status === 'PRUNED' || g.status === 'ACHIEVED'),
    [goals]
  );

  const handleHaltToggle = async () => {
    setBusyKey('halt');
    setActionMsg(null);
    try {
      if (overview?.halted) {
        await apiRequest('/v6/control/resume', {
          method: 'POST',
          body: { reason: 'Control Center resume', operator: principal.name },
        });
        setActionMsg('已解除 T-1 紧急急停，系统恢复正常调度。');
      } else {
        await apiRequest('/v6/control/halt', {
          method: 'POST',
          body: { reason: 'Control Center operator halt', operator: principal.name, cancel_inflight: true },
        });
        setActionMsg('已触发 T-1 紧急急停并中止在途任务。');
      }
      setConfirmHalt(false);
      load();
    } catch (e: any) {
      setActionMsg(`操作失败：${e?.detail || e?.message}`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleGoalAction = async (
    goalKey: string,
    action: 'boost' | 'pause' | 'resume' | 'prune',
    label: string
  ) => {
    setBusyKey(`${goalKey}:${action}`);
    setActionMsg(null);
    try {
      await apiRequest(`/v6/strategic-goals/${goalKey}/action`, {
        method: 'POST',
        body: { action, reason: `Control Center ${label} by ${principal.name}` },
      });
      setActionMsg(`已对衍生目标 ${goalKey} 执行：${label}`);
      load();
    } catch (e: any) {
      setActionMsg(`目标操作失败：${e?.detail || e?.message}`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleCreateGoal = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!sgTitle.trim()) return;
    setBusyKey('create_goal');
    setActionMsg(null);
    try {
      const ms = sgMilestones
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await apiRequest('/v6/strategic-goals', {
        method: 'POST',
        body: {
          title: sgTitle.trim(),
          parent_drive: sgDrive,
          category: sgCategory,
          milestones: ms,
        },
      });
      setSgTitle('');
      setSgMilestones('');
      setShowCreateGoal(false);
      setActionMsg(
        res.created
          ? `已创建衍生战略目标 ${res.goal?.goal_key}`
          : `立项未新建（${res.reason || '已去重/达上限'}）`
      );
      load();
    } catch (e: any) {
      setActionMsg(`创建衍生目标失败：${e?.detail || e?.message}`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleSubmitQueue = async (kind: 'directive' | 'idea', e: React.FormEvent) => {
    e.preventDefault();
    const txt = (kind === 'directive' ? dirText : ideaText).trim();
    if (!txt) return;
    setBusyKey(`queue:${kind}`);
    setActionMsg(null);
    try {
      if (kind === 'directive') {
        await apiRequest('/v6/directives', { method: 'POST', body: { text: txt, sender: principal.name } });
        setDirText('');
        setActionMsg('已写入 T1 人工明确指令并唤醒思考循环。');
      } else {
        await apiRequest('/v6/ideas', {
          method: 'POST',
          body: { text: txt, sender: principal.name, origin: 'human_manual', category: ideaCategory },
        });
        setIdeaText('');
        setActionMsg('已收录至 T2 想法池。');
      }
      load();
    } catch (e: any) {
      setActionMsg(`提交失败：${e?.detail || e?.message}`);
    } finally {
      setBusyKey(null);
    }
  };

  const handleTriggerSleep = async () => {
    setBusyKey('sleep_trigger');
    setActionMsg(null);
    try {
      const res = await apiRequest('/v6/sleep/trigger', {
        method: 'POST',
        body: { reason: `control_center:${principal.name}` },
      });
      const r = res.sleep_run || {};
      const sm = r.summary || {};
      setActionMsg(
        `睡眠整理完成（${r.status}）：压缩记忆 ${r.memories_compacted ?? 0}，清理技能 ${r.skills_tidied ?? 0}，` +
          `清理废弃规则 ${sm.rules_cleaned ?? 0}，释放 ${formatBytes(r.bytes_reclaimed ?? 0)}。`
      );
      load();
    } catch (e: any) {
      setActionMsg(`触发睡眠失败：${e?.detail || e?.message}`);
    } finally {
      setBusyKey(null);
    }
  };

  if (loading && !overview) return <LoadingPanel />;
  if (err && !overview) return <ErrorBanner error={err} onRetry={load} />;

  const precedence: string[] = overview?.priority_precedence || ['T-1', 'T0', 'T1', 'T2', 'SLEEP'];
  const latestSleep = overview?.latest_sleep_run || sleepRuns[0];
  const activeCount = overview?.strategic_goals_summary?.by_status?.ACTIVE ?? 0;
  const maxActive = overview?.flags?.v6_max_active_strategic_goals ?? 4;

  return (
    <div className="space-y-5">
      {actionMsg && (
        <div className="rounded-lg border border-cyan-500/30 bg-cyan-500/10 px-4 py-2.5 text-xs text-cyan-800 dark:text-cyan-200">
          {actionMsg}
        </div>
      )}

      {/* Priority State Machine & T-1 Kill-Switch Bar */}
      <Card>
        <CardHeader
          title="V6 五级优先级仲裁状态机 &amp; T-1 人工硬急停"
          subtitle="严格抢占序列（T-1 最高急停 > T0 生存危机 > T1 明确指令 > T2 衍生目标与探索 > SLEEP 睡眠熵减）"
          icon={<ShieldCheck className="h-4 w-4" />}
          action={
            <div className="flex items-center gap-2">
              <StatusBadge value={overview?.halted ? 'HALTED' : 'ACTIVE'} label={overview?.halted ? 'T-1 急停中' : '正常仲裁中'} />
              {canControl &&
                (overview?.halted ? (
                  <Button size="xs" variant="primary" disabled={busyKey === 'halt'} onClick={handleHaltToggle}>
                    <Play className="h-3 w-3" /> 解除 T-1 急停
                  </Button>
                ) : confirmHalt ? (
                  <div className="flex items-center gap-1.5">
                    <Button size="xs" variant="danger" disabled={busyKey === 'halt'} onClick={handleHaltToggle}>
                      确认立即急停
                    </Button>
                    <Button size="xs" variant="secondary" onClick={() => setConfirmHalt(false)}>
                      取消
                    </Button>
                  </div>
                ) : (
                  <Button size="xs" variant="danger" onClick={() => setConfirmHalt(true)}>
                    <OctagonAlert className="h-3 w-3" /> T-1 紧急急停
                  </Button>
                ))}
            </div>
          }
        />
        <div className="p-4 flex flex-wrap items-center gap-2">
          {precedence.map((tier, idx) => (
            <React.Fragment key={tier}>
              <div className="flex items-center gap-1.5 rounded-lg border border-slate-200/80 bg-slate-50/70 px-2.5 py-1.5 text-xs dark:border-slate-800 dark:bg-slate-900/60">
                <StatusBadge value={tier} />
                <span className="text-slate-600 dark:text-slate-300">{TIER_DESCS[tier] || tier}</span>
              </div>
              {idx < precedence.length - 1 && <span className="text-slate-400 text-xs font-mono">&gt;</span>}
            </React.Fragment>
          ))}
        </div>
      </Card>

      {/* Top KPI Cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard
          label="活跃衍生长期目标"
          value={`${activeCount} / ${maxActive}`}
          subtext={`已淘汰 ${overview?.strategic_goals_summary?.by_status?.PRUNED ?? 0} · 已达成 ${overview?.strategic_goals_summary?.by_status?.ACHIEVED ?? 0}`}
          tone="cyan"
          icon={<Target className="h-4 w-4" />}
        />
        <StatCard
          label="T1 人工指令队列"
          value={overview?.open_directives_count ?? 0}
          subtext="优先级仅次于 T0 生存危机，不抢占 T0"
          tone={(overview?.open_directives_count ?? 0) > 0 ? 'amber' : 'default'}
          icon={<Flame className="h-4 w-4" />}
        />
        <StatCard
          label="T2 长期想法池"
          value={overview?.open_ideas_count ?? 0}
          subtext={`T2 衍生目标保底配额 ${Math.round((overview?.flags?.v6_strategic_goal_t2_quota_ratio ?? 0.25) * 100)}%`}
          tone="emerald"
          icon={<Lightbulb className="h-4 w-4" />}
        />
        <StatCard
          label="最近睡眠熵减"
          value={latestSleep ? latestSleep.status : '暂无'}
          subtext={
            latestSleep
              ? `记忆 ${latestSleep.memories_compacted} · 技能 ${latestSleep.skills_tidied} · 规则 ${latestSleep.summary?.rules_cleaned ?? 0}`
              : '满足条件或连续清醒 12h 自动触发'
          }
          tone={latestSleep?.status === 'PREEMPTED' ? 'amber' : 'default'}
          icon={<Moon className="h-4 w-4" />}
        />
      </div>

      {/* Three-level Strategic Goal Tree */}
      <Card>
        <CardHeader
          title="L0 → L1 → L2 衍生长期目标树 &amp; 事后价值核算"
          subtitle="严格三层（基础欲望 → 衍生长期目标 → 阶段里程碑）；价值分纯粹依据基础欲望实测改善率 + Hard Output + 执行效率计算"
          icon={<TrendingUp className="h-4 w-4" />}
          action={
            <div className="flex items-center gap-2">
              {closedGoals.length > 0 && (
                <Button size="xs" variant="secondary" onClick={() => setShowArchivedGoals((v) => !v)}>
                  {showArchivedGoals ? '隐藏' : '查看'}已完结/淘汰 ({closedGoals.length})
                </Button>
              )}
              {canControl && (
                <Button size="xs" variant="primary" onClick={() => setShowCreateGoal((v) => !v)}>
                  <Plus className="h-3 w-3" /> 手动立项
                </Button>
              )}
            </div>
          }
        />

        {showCreateGoal && canControl && (
          <form
            onSubmit={handleCreateGoal}
            className="border-b border-slate-200/70 bg-slate-50/70 p-4 space-y-3 dark:border-slate-800 dark:bg-slate-900/50"
          >
            <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
              <input
                type="text"
                placeholder="衍生目标标题（例如：提升 Skill-First 跨任务复用率）"
                value={sgTitle}
                onChange={(e) => setSgTitle(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                required
              />
              <select
                value={sgDrive}
                onChange={(e) => setSgDrive(e.target.value as any)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
              >
                <option value="survival">主服务欲望：survival (生存)</option>
                <option value="reproduction">主服务欲望：reproduction (繁衍)</option>
                <option value="curiosity">主服务欲望：curiosity (好奇)</option>
              </select>
              <select
                value={sgCategory}
                onChange={(e) => setSgCategory(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
              >
                {Object.entries(CATEGORY_LABELS).map(([k, lbl]) => (
                  <option key={k} value={k}>
                    衍生类别：{lbl} ({k})
                  </option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-2 md:flex-row md:items-end">
              <textarea
                rows={2}
                placeholder="可选阶段里程碑（每行一个，最多 5 个）"
                value={sgMilestones}
                onChange={(e) => setSgMilestones(e.target.value)}
                className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
              />
              <Button type="submit" size="sm" variant="primary" disabled={busyKey === 'create_goal'}>
                提交并采集当前指标基线
              </Button>
            </div>
          </form>
        )}

        <div className="p-4 space-y-5">
          {DRIVE_META.map((drv) => {
            const drvGoals = activeOrPausedGoals.filter(
              (g) => String(g.parent_drive || '').toLowerCase() === drv.key
            );
            const sat = driveSatisfactions[drv.key];
            return (
              <div
                key={drv.key}
                className="rounded-xl border border-slate-200/80 p-4 dark:border-slate-800/80 bg-slate-50/40 dark:bg-slate-950/30"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-slate-200/60 dark:border-slate-800/70">
                  <div>
                    <div className="text-xs font-semibold text-slate-800 dark:text-slate-100">{drv.label}</div>
                    <div className="text-[11px] text-slate-500">{drv.hint}</div>
                  </div>
                  <div className="flex items-center gap-2 text-xs">
                    <span className="text-slate-500">当前满足度</span>
                    <span className="font-mono font-semibold text-cyan-600 dark:text-cyan-400">
                      {sat != null ? formatPct(sat) : '—'}
                    </span>
                    <span className="text-slate-400">·</span>
                    <span className="text-slate-500">{drvGoals.length} 个衍生目标</span>
                  </div>
                </div>

                {drvGoals.length === 0 ? (
                  <div className="py-3 text-xs text-slate-400">该基础欲望下暂无活跃衍生目标（可由元反思自动立项或手动创建）。</div>
                ) : (
                  <div className="mt-3 space-y-3">
                    {drvGoals.map((g) => {
                      const vScore = Number(g.value_score ?? 0.5);
                      const pWt = Number(g.priority_weight ?? 1.0);
                      const hist = Array.isArray(g.evaluation_history) ? g.evaluation_history : [];
                      const lastEval = hist.length > 0 ? hist[hist.length - 1] : null;
                      const ms = Array.isArray(g.milestones) ? g.milestones : [];
                      return (
                        <div
                          key={g.goal_key}
                          className="rounded-lg border border-slate-200 bg-white p-3.5 space-y-2.5 dark:border-slate-800 dark:bg-slate-900/75"
                        >
                          <div className="flex flex-wrap items-start justify-between gap-2">
                            <div className="space-y-1 min-w-0">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="font-mono text-[11px] text-slate-500">{g.goal_key}</span>
                                <StatusBadge value={g.status} />
                                <StatusBadge value={g.value_tier || 'NEUTRAL'} />
                                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                                  {CATEGORY_LABELS[g.category] || g.category}
                                </span>
                                <span className="text-[11px] font-mono text-slate-500">
                                  权重 ×{pWt.toFixed(2)} · 胜 {g.tasks_succeeded ?? 0} / 败 {g.tasks_failed ?? 0}
                                </span>
                              </div>
                              <div className="text-sm font-medium text-slate-900 dark:text-slate-100">{g.title}</div>
                            </div>

                            {canControl && (
                              <div className="flex items-center gap-1.5">
                                <Button
                                  size="xs"
                                  variant="secondary"
                                  disabled={busyKey === `${g.goal_key}:boost`}
                                  onClick={() => handleGoalAction(g.goal_key, 'boost', '加权')}
                                >
                                  加权 ×1.4
                                </Button>
                                {g.status === 'PAUSED' ? (
                                  <Button
                                    size="xs"
                                    variant="primary"
                                    disabled={busyKey === `${g.goal_key}:resume`}
                                    onClick={() => handleGoalAction(g.goal_key, 'resume', '恢复')}
                                  >
                                    <Play className="h-3 w-3" /> 恢复
                                  </Button>
                                ) : (
                                  <Button
                                    size="xs"
                                    variant="secondary"
                                    disabled={busyKey === `${g.goal_key}:pause`}
                                    onClick={() => handleGoalAction(g.goal_key, 'pause', '暂停')}
                                  >
                                    <Pause className="h-3 w-3" /> 暂停
                                  </Button>
                                )}
                                <Button
                                  size="xs"
                                  variant="danger"
                                  disabled={busyKey === `${g.goal_key}:prune`}
                                  onClick={() => handleGoalAction(g.goal_key, 'prune', '手动淘汰')}
                                >
                                  <Trash2 className="h-3 w-3" /> 淘汰
                                </Button>
                              </div>
                            )}
                          </div>

                          {/* Value Score Bar & Last Credit Assignment */}
                          <div className="flex flex-wrap items-center gap-3 text-[11px]">
                            <div className="flex items-center gap-2 min-w-[180px] flex-1">
                              <span className="text-slate-500">真实价值分</span>
                              <div className="h-2 flex-1 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
                                <div
                                  className={`h-full rounded-full ${
                                    vScore >= 0.7
                                      ? 'bg-emerald-500'
                                      : vScore < 0.3
                                      ? 'bg-rose-500'
                                      : 'bg-cyan-500'
                                  }`}
                                  style={{ width: `${Math.round(Math.max(0, Math.min(1, vScore)) * 100)}%` }}
                                />
                              </div>
                              <span className="font-mono font-semibold tabular-nums">{vScore.toFixed(3)}</span>
                            </div>
                            {lastEval && (
                              <span className="font-mono text-slate-500">
                                最近窗口 R={Number(lastEval.r_score ?? 0).toFixed(3)}（欲望改善{' '}
                                {Number(lastEval.drive_imp ?? 0.5).toFixed(2)} · 产出{' '}
                                {Number(lastEval.hard_output ?? 0.5).toFixed(2)} · 效率{' '}
                                {Number(lastEval.efficiency ?? 0.5).toFixed(2)}）
                              </span>
                            )}
                          </div>

                          {/* L2 Milestones */}
                          {ms.length > 0 && (
                            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2 pt-1">
                              {ms.map((m: any, idx: number) => {
                                const done = m?.status === 'done';
                                return (
                                  <div
                                    key={m?.milestone_key || idx}
                                    className="flex items-center gap-1.5 text-xs text-slate-600 dark:text-slate-300"
                                  >
                                    {done ? (
                                      <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
                                    ) : (
                                      <Circle className="h-3.5 w-3.5 text-slate-400 shrink-0" />
                                    )}
                                    <span className={done ? 'line-through text-slate-400' : ''}>
                                      L2 · {m?.title || m?.milestone_key}
                                    </span>
                                  </div>
                                );
                              })}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}

          {showArchivedGoals && closedGoals.length > 0 && (
            <div className="rounded-lg border border-slate-200/80 p-3 dark:border-slate-800 space-y-2">
              <div className="text-xs font-semibold text-slate-600 dark:text-slate-300">已完结 / 自动淘汰历史</div>
              {closedGoals.map((g) => (
                <div key={g.goal_key} className="flex flex-wrap items-center justify-between gap-2 text-xs border-t border-slate-100 pt-2 dark:border-slate-800/70">
                  <div className="flex items-center gap-2 min-w-0">
                    <StatusBadge value={g.status} />
                    <span className="font-mono text-slate-400">{g.goal_key}</span>
                    <span className="truncate text-slate-700 dark:text-slate-300">{g.title}</span>
                  </div>
                  <div className="text-[11px] text-slate-500">
                    价值 {Number(g.value_score ?? 0).toFixed(3)} · {g.prune_reason || '已归档'}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </Card>

      {/* T1 Directives & T2 Idea Pool */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader title="T1 人工明确指令队列" subtitle="仅低于 T-1 急停与 T0 生存危机；执行完成自动发回执" icon={<Flame className="h-4 w-4" />} />
          <div className="p-4 space-y-3">
            {canControl && (
              <form onSubmit={(e) => handleSubmitQueue('directive', e)} className="flex gap-2">
                <input
                  type="text"
                  placeholder="下发立即优先执行的 T1 明确指令..."
                  value={dirText}
                  onChange={(e) => setDirText(e.target.value)}
                  className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                />
                <Button type="submit" size="sm" variant="primary" disabled={busyKey === 'queue:directive'}>
                  下发 T1
                </Button>
              </form>
            )}
            {(overview?.open_directives || []).length === 0 ? (
              <div className="text-xs text-slate-400">当前无待处理 T1 指令。</div>
            ) : (
              <ul className="space-y-2">
                {(overview?.open_directives || []).map((d: any) => (
                  <li key={d.directive_key} className="rounded-lg border border-slate-200/80 p-2.5 text-xs dark:border-slate-800">
                    <div className="flex items-center justify-between text-[11px] text-slate-500">
                      <span className="font-mono">{d.directive_key}</span>
                      <span>{d.sender} · {formatTime(d.created_at)}</span>
                    </div>
                    <div className="mt-1 text-slate-800 dark:text-slate-200">{d.text}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </Card>

        <Card>
          <CardHeader
            title="T2 统一想法池（行动皆源于想法）"
            subtitle="汇聚自进化、元反思、大脑思考与对话灵感；默认向自我进化倾斜算力"
            icon={<Lightbulb className="h-4 w-4" />}
          />
          <div className="p-4 space-y-3">
            {canControl && (
              <form onSubmit={(e) => handleSubmitQueue('idea', e)} className="flex flex-wrap gap-2">
                <select
                  aria-label="想法分类"
                  value={ideaCategory}
                  onChange={(e) => setIdeaCategory(e.target.value)}
                  className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                >
                  <option value="self_evolution">自我进化</option>
                  <option value="capability_leverage">能力复利</option>
                  <option value="resilience">系统韧性</option>
                  <option value="knowledge_map">知识探索</option>
                </select>
                <input
                  type="text"
                  placeholder="记录一个改进或探索想法..."
                  value={ideaText}
                  onChange={(e) => setIdeaText(e.target.value)}
                  className="flex-1 min-w-[180px] rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                />
                <Button type="submit" size="sm" variant="secondary" disabled={busyKey === 'queue:idea'}>
                  投入想法池
                </Button>
              </form>
            )}
            <div className="flex flex-wrap gap-1.5">
              {IDEA_ORIGIN_FILTERS.map((f) => (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setIdeaOriginFilter(f.id)}
                  className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium transition-colors cursor-pointer ${
                    ideaOriginFilter === f.id
                      ? 'bg-cyan-500/20 text-cyan-700 dark:text-cyan-300 border border-cyan-500/40'
                      : 'bg-slate-100 text-slate-500 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-400 border border-transparent'
                  }`}
                >
                  {f.label}
                </button>
              ))}
            </div>
            {(() => {
              const allIdeas: any[] =
                Array.isArray(overview?.recent_ideas) && overview.recent_ideas.length > 0
                  ? overview.recent_ideas
                  : overview?.open_ideas || [];
              const filteredIdeas =
                ideaOriginFilter === 'all'
                  ? allIdeas
                  : allIdeas.filter((it: any) => String(it.origin || 'human_manual') === ideaOriginFilter);
              if (filteredIdeas.length === 0) {
                return <div className="text-xs text-slate-400">当前筛选下暂无想法记录。</div>;
              }
              return (
                <ul className="space-y-2 max-h-72 overflow-y-auto pr-1">
                  {filteredIdeas.map((it: any) => {
                    const originKey = String(it.origin || 'human_manual');
                    const catKey = String(it.category || '');
                    const recCount = Number(it.recurrence_count || 1);
                    return (
                      <li key={it.idea_key} className="rounded-lg border border-slate-200/80 p-2.5 text-xs dark:border-slate-800">
                        <div className="flex flex-wrap items-center justify-between gap-1.5 text-[11px] text-slate-500">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-mono">{it.idea_key}</span>
                            <span className="rounded bg-violet-500/12 px-1.5 py-0.5 text-[10px] text-violet-700 dark:text-violet-300">
                              {ORIGIN_LABELS[originKey] || originKey}
                            </span>
                            {catKey && (
                              <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] dark:bg-slate-800">
                                {CATEGORY_LABELS[catKey] || catKey}
                              </span>
                            )}
                            {recCount > 1 && (
                              <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-mono text-amber-600 dark:text-amber-300">
                                ×{recCount}
                              </span>
                            )}
                            <StatusBadge value={it.status || 'open'} />
                          </div>
                          <span>{it.sender} · {formatTime(it.created_at)}</span>
                        </div>
                        <div className="mt-1 text-slate-800 dark:text-slate-200">{it.text}</div>
                        {(it.strategic_goal_key || it.linked_proposal_key || (it.linked_goal_ids && it.linked_goal_ids.length > 0)) && (
                          <div className="mt-1 flex flex-wrap gap-2 text-[10px] font-mono text-cyan-600 dark:text-cyan-400">
                            {it.strategic_goal_key && <span>→ 战略目标:{it.strategic_goal_key}</span>}
                            {it.linked_proposal_key && <span>→ 进化提案:{it.linked_proposal_key}</span>}
                            {it.linked_goal_ids?.length > 0 && <span>→ 关联任务 {it.linked_goal_ids.length} 个</span>}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              );
            })()}
          </div>
        </Card>
      </div>

      {/* Sleep Consolidation History */}
      <Card>
        <CardHeader
          title="睡眠熵减整理报告（Sleep Consolidation）"
          subtitle="四阶段整理：记忆去重压缩 · 零复用与过期技能/废弃规则清理 · 衍生目标价值核算与想法池去重 · 工作区空间释放（受 120s 上限与 T-1/T1 抢占保护）"
          icon={<Moon className="h-4 w-4" />}
          action={
            canControl ? (
              <Button size="xs" variant="primary" disabled={busyKey === 'sleep_trigger'} onClick={handleTriggerSleep}>
                <Moon className="h-3 w-3" /> 立即执行一轮睡眠整理
              </Button>
            ) : undefined
          }
        />
        {sleepRuns.length === 0 ? (
          <EmptyState title="暂无睡眠熵减运行记录" description="三欲满足（≥4h 冷却）或连续清醒达 12h 时将自动执行。" />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200/70 text-[11px] text-slate-500 dark:border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">运行编号 / 触发</th>
                  <th className="px-4 py-2.5">状态</th>
                  <th className="px-4 py-2.5">记忆压缩</th>
                  <th className="px-4 py-2.5">技能/规则清理</th>
                  <th className="px-4 py-2.5">目标核算 (淘汰)</th>
                  <th className="px-4 py-2.5">空间释放</th>
                  <th className="px-4 py-2.5">耗时</th>
                  <th className="px-4 py-2.5">开始时间</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/60 dark:divide-slate-800/70">
                {sleepRuns.map((r) => {
                  const sm = r.summary || {};
                  return (
                    <tr key={r.id || r.run_key} className="hover:bg-slate-50/70 dark:hover:bg-slate-800/40">
                      <td className="px-4 py-2.5 font-mono">
                        <div>{r.run_key}</div>
                        <div className="text-[11px] text-slate-400">{r.trigger_reason}</div>
                      </td>
                      <td className="px-4 py-2.5">
                        <StatusBadge value={r.status} />
                        {r.preempted_by_tier && (
                          <span className="ml-1 text-[11px] font-mono text-amber-500">({r.preempted_by_tier})</span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 font-mono tabular-nums">{r.memories_compacted ?? 0}</td>
                      <td className="px-4 py-2.5 font-mono tabular-nums">
                        技能 {r.skills_tidied ?? 0} · 规则 {sm.rules_cleaned ?? 0}
                      </td>
                      <td className="px-4 py-2.5 font-mono tabular-nums">
                        {r.goals_evaluated ?? 0} ({r.goals_pruned ?? 0})
                      </td>
                      <td className="px-4 py-2.5 font-mono tabular-nums">{formatBytes(r.bytes_reclaimed ?? 0)}</td>
                      <td className="px-4 py-2.5 font-mono tabular-nums">{Number(r.duration_seconds ?? 0).toFixed(2)}s</td>
                      <td className="px-4 py-2.5 text-slate-500">{formatTime(r.started_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}
