# Artificial Organism Core (AOC) V6.0

> **当前生产基线：`v6.0.2`** ｜ **定位**：从「不可变类人基础内驱力 + 自我代码进化数字生命体」逐步演进至 **「三平面 + 双插拔总线 自驱动具身智能 Agent」**（Python 3.12+ 模块化单体内核 + React 19 Control Center）。

**AOC（Artificial Organism Core）** 以纯确定性数学计算的三大内驱力（**Survival 生存** / **Reproduction 繁衍** / **Curiosity 好奇心**）与有界五维情绪（Affect）作为不可变生命核，外部连接感知、记忆、推理与执行器官，围绕「16 阶段自主认知循环」持续感知世界、制定计划、验证成果、提炼技能与策略，并在 **V5.x 隔离自进化与白板世代交替**、**V6.0 衍生长期目标、五级优先级抢占、高自主安全自审与睡眠熵减** 的基础之上，向 V7–V9 全双工具身智能体系稳步演进。

---

## 一、总体目标架构（三平面 + 双插拔总线）

AOC 的长期顶层演进严格对照以下 **「三平面 + 双插拔总线 + 五大认知模块」** 架构蓝图实施：

![自驱动具身智能 Agent 总体架构图（三平面 + 双插拔总线）](docs/aoc_embodied_architecture.jpg)

### 1.1 架构分层解析

1. **三大水平支撑平面**
   - **全局记忆平面（Memory Plane / 共享状态总线）**
     - **短期工作记忆**：当轮观察上下文、近期事件窗口与健康基线；
     - **情景轨迹记忆**：历史目标、任务执行成败轨迹、因果反思记录（运行态仅追加，睡眠期统一整理）；
     - **长期语义与插件技能库**：提炼后的语义知识（`memory_index` + `pgvector` + Letta）、`VALIDATED` 技能包（`skill_registry`）、领域策略手册（`external_playbook`）及衍生战略目标树（`strategic_goals`）。
   - **大模型算力与推理平面（LLM Compute Plane / 模型路由网关）**
     - 目标形态规划为按延迟与复杂度自动分流的三级算力池：**轻量快思考模型**（低延迟对话秒回 / 语义过滤）、**深度慢思考推理模型**（目标拆解 / 代码自进化突变）、**多模态模型 VLM**（视觉与跨模态理解）。
     - 当前 V6.0 已将所有推理统一收口至 `LLMGateway`（信号量并发控制 + 每日/单周期 Token 与调用原子预算预占）。
   - **底层硬实时反射弧（小脑 / MCU，V9.0 物理具身阶段）**
     - **完全绕过大模型**：在毫秒级周期内处理硬件急停、电机堵转保护与 PID 运动闭环，与上层认知思考物理隔离。

2. **双可插拔输入 / 输出总线（HAL 总线）**
   - **可插拔输入总线（Input HAL）**：边缘预处理后输出统一标准事件流；支持 **数字插件**（系统监控 / 安全日志 / Telegram IM / API / RSS / Git / Web 变化）与未来 **硬件插件**（摄像头 CV / 麦克风 ASR / 电机传感器 / 电量）。
   - **可插拔输出总线（Output HAL）**：接收标准能力指令并协议驱动输出；支持 **数字插件**（Host Runner Shell / 隔离代码自改 / MCP & HTTP API / 文本回复）与未来 **硬件插件**（步进电机 / 屏幕 UI / 喇叭 TTS）。

3. **五大认知与进化核心链路**
   - **人机对话网关（全双工）** ⇄ **感知层（Perception）** → **欲望核心（Desire Core）** → **目标层（Goal Layer · 优先级仲裁）** → **执行与自我进化层（Action & Evolution）**。
   - 来自人类网关的指令按明确程度自动穿透：硬急停入 **`T-1`**、明确当下必办指令入 **`T1`**（限上限且严禁抢占 `T0` 生存危机）、随手灵感与探索想法入 **`T2` 想法池**。

---

## 二、安全宪法与高自主治理边界

### 2.1 20 个核心宪法锁定文件（绝对不可变）

自 V5.0 起，[`ConstitutionGuard`](app/evolution/constitution_guard.py) 通过 SHA-256 清单与四层检测硬锁定 **20 个不可变核心文件（`CONSTITUTIONAL_FILES`）**，任何自主自改、Skill 进化或子代繁殖尝试触碰即 Fail-Closed 拦截：

| 保护域 | 锁定文件清单（共 20 个，V6.0 实现全程零修改） |
|---|---|
| **安全治理与鉴权** | `config/policy.yaml`、`app/governance/policy.py`、`app/governance/approval.py`、`app/governance/interfaces.py`、`app/governance/semantic_policy.py`、`app/perception/world/security.py`、`app/api/auth.py` |
| **内驱力核心公式** | `app/drives/interfaces.py`、`app/drives/engine.py`、`app/drives/instinct_guard.py`（三大欲望纯确定性计算，严禁接入 LLM 打分） |
| **核心生命周期与枚举** | `app/core/enums.py`、`app/core/lifecycle.py` |
| **V5 演化与宪法守卫自身** | `app/evolution/constitution_guard.py`、`app/evolution/spawner.py`、`app/evolution/gc.py`、`app/evolution/blank_slate.py`、`app/evolution/benchmarks.py`、`app/evolution/scoring.py`、`app/evolution/arena.py`、`app/evolution/succession.py` |

### 2.2 高自主安全治理三层模型（V6.0 实装）

在数字世界阶段避免繁琐弹窗打扰人类操作员，同时严格守住安全底线：

1. **第一层：`T-1` 人工硬急停（Kill-Switch）**：高于 `T0` 生存危机的最高开关；支持 API 与 Telegram `/halt` 一键触发、取消在途任务并将生命周期锁入 `PAUSED`（0 LLM Token 消耗），直至 `/resume` 恢复。
2. **第二层：极窄确定性红线（Fail-Closed 无打扰直接拦截）** — [`DigitalRiskAssessor`](app/cognition/risk_assessor.py)：
   - **对外网络攻击与滥用**：拦截扫描/攻击关键字（`hping3`/`masscan`/`nmap`/`hydra`/`sqlmap`/DDoS 等），强制 **全局 `120 req/h` + 单域名 `12 rpm`** 出站速率滑窗上限；
   - **敏感凭据外泄**：拦截外发 `.env`、API Key、SSH 私钥、数据库密码、`ADMIN_KEY` 等特征；
   - **宿主机提权与核心破坏**：拦截 `/var/run/docker.sock`、`chmod +s`、`nsenter`、`--privileged` 及 20 个宪法锁定文件。
3. **第三层：高自主数字风险自审 + 静默日报**：
   - 未触及红线的可逆 L0–L2 任务（研究、Skill 执行、工作区编程、隔离 `evo/auto` 代码演进等）由 `DigitalRiskAssessor` 自动放行并记 `self_approval.granted` 审计日志，**不生成日常审批弹窗**；
   - [`HumanBridge`](app/notifications/human_bridge.py) 启用 `quiet_daily_digest_enabled`，将非紧急 `milestone_report` 按 **24h 折叠汇总**，仅在真正缺少外部资源（`ask_human`）、`T0` 危急告警或重要升级时即时触达操作员。

---

## 三、当前进展（`v6.0.2` 生产基线）

### 3.1 总体架构逐模块就绪度矩阵

| 架构模块 | 当前状态 | 对应源码与当前实装能力 | 距最终形态差距（留待 V7–V9） |
|---|---|---|---|
| **记忆平面（Memory Plane）** | ✅ 已主力落地 | `ExperienceManager` + `pgvector` 512 维 + 五维混合检索 + Letta + `sleep_consolidation.py` 记忆表去重与低 IG 碎片压缩 | V7 拆分短期工作 / 情景轨迹 / 长期语义三库物理读写隔离策略 |
| **感知层（Perception）** | ✅ 已主力落地 | 系统/环境/Agent 传感器、`WorldEventPipeline`（RSS / Web / Git）、`ExplorationManager`、多跳 `InvestigationManager`、SSRF 与 Prompt Injection 围栏 | V8 抽离统一 Input HAL 插件规范；V9 接入 CV/ASR 等物理传感 |
| **欲望核心（Desire Core）** | ✅ **完整定型** | 纯确定性 `Survival`（已与经济配额解耦）/ `Reproduction`（质量评分）/ `Curiosity`（四因子 IG）+ `AffectModulator` | 已成熟并纳入宪法级稳定约束 |
| **目标层 & 优先级仲裁（Goal Layer）** | ✅ **V6.0.2 已落地** | `GoalPriorityArbiter`（`T-1 > T0 > T1 > T2 > SLEEP`）、`StrategicGoalManager`（L0→L1→L2→L3 三层防套娃）、`StrategicValueEvaluator`（确定性 ROI 核算与自动剪枝）、`ActionPreflight`、`GoalDedupEngine` | 持续运行观察 24–72h 衍生目标收敛与长期价值曲线表现 |
| **执行与自我进化（Action & Evolution）** | ✅ 已主力落地 | 16 态状态机 + 纯 DB 幂等 `TaskFinalizer` + Host `systemd` Runner + `SkillRuntime` + Playbook 迭代 + `evo/auto` 自主代码自改 + V5 沙箱竞技繁殖 + **V5.5 宿主机隔离候选实盘验证器** | V8 加入物理动作空间安全围栏（力矩/速度/碰撞限制）与仿真回归 |
| **睡眠熵减（Sleep Consolidation）** | ✅ **V6.0.2 已落地** | `SleepConsolidationEngine`（`4h` 冷却 / `12h` 强触发 / `120s` 上限 / `T-1`/`T1` 实时抢占：记忆索引压缩、VALIDATED 合并 GC + 草稿过期 + 废弃规则清理、目标重估、无主空间回收） | 已覆盖主要数字期脏数据形态，后续扩展跨代知识蒸馏 |
| **人机对话网关（全双工）** | 🟡 **部分就绪** | Telegram 长轮询 & Webhook + Social Unified Ear (`human_inbox`) + `HumanBridge` 决策卡片 + `T-1/T1/T2` 命令分流 + 实体状态树查询 | 尚无基于快思考模型的并发秒回通道与自然语言旁路意图自动分流（V7.0 核心） |
| **大模型推理平面（LLM Compute Plane）** | 🟡 **单源稳态** | `LLMGateway` 统一管理 AOC 专属本地 `Qwen/Qwen3.8-27B-FP8`（`http://80.158.109.51:9999/v1`）并带结构化重试与预算账本 | 尚未拆分 `fast / deep / vlm` 多模型路由网关（V7.0 / V9.0） |
| **Input/Output HAL 硬件插件 & 小脑** | ⬜ **规划中** | 数字域工具/Runner 已通过 `MCPClientManager` + `RunnerClient` 跑通 | 物理 HAL 插件总线标准（V8.0）、硬件外设与 MCU 毫秒级反射弧（V9.0） |

---

### 3.2 V6.0 – V6.0.2 核心能力详览（认知与动机跃迁）

```mermaid
flowchart TD
  D["L0 基础欲望（纯确定性评估：survival · reproduction · curiosity）"] -->|"元反思 / 手动 / 周期"| SG["L1 衍生战略目标 StrategicGoal（活跃上限 4 · 5 大类别）"]
  SG -->|"拆解收敛（<=5）"| MS["L2 阶段里程碑 milestones"]
  HB["人工输入（/halt /do /idea 或 Web 控制台）"] -->|"T-1 急停 / T1 指令 / T2 想法池"| PA["五级优先级仲裁 T-1 > T0 > T1 > T2 > SLEEP"]
  D --> PA
  MS -->|"T2 至少 25% 保底配额"| PA
  PA -->|"唤醒（非 T-1 / SLEEP）"| G["L3 单轮目标 ActiveGoal（关联 strategic_goal_key / directive_key）"]
  G --> RA["DigitalRiskAssessor（窄红线硬拦 + 可逆 L0-L2 高自主放行）"]
  RA --> EX["执行与验证（SkillRuntime / brain_research / Codex Runner）"]
  EX -->|"统一遥测快照 + 确定性 ROI 公式"| VE["StrategicValueEvaluator（EMA 升权 HIGH_VALUE / 自动 PRUNED）"]
  VE --> SG
  PA -->|"三欲满足（4h冷却）或连续清醒 >=12h"| SL["SleepConsolidationEngine（<=120s · 可被 T-1/T1 抢占）"]
  SL -->|"压缩记忆 · 清理技能/废弃规则 · 核算目标 · 释放空间"| D
```

1. **M1 显式五级优先级状态机（[`app/cognition/priority_arbiter.py`](app/cognition/priority_arbiter.py)）**
   - 严格优先级：**`T-1`（人工硬急停） > `T0`（生存危机抢占） > `T1`（明确人工指令，不抢占 `T0`、连贯执行上限 `max_consecutive_t1=3` 防饥饿） > `T2`（衍生战略目标至少 `25%` 确定性保底配额 + 基础探索 + 想法池） > `SLEEP`（三欲满足或连续清醒满 `12h` 安全网时进入）**；
   - `T1` 指令执行终态后自动写入 Outbox 回发 Telegram `v6_directive_completed` 中文交付回执；超期未执行指令按 TTL（`24h`）自动归档过期。
2. **M2 衍生战略目标层与严格三层结构（[`app/cognition/strategic_goals.py`](app/cognition/strategic_goals.py)）**
   - 严禁衍生目标自我嵌套，严格限定为 **`L0 基础欲望 → L1 衍生战略目标（最多 4 个 ACTIVE） → L2 阶段里程碑（最多 5 个） → L3 单轮任务`**；
   - 覆盖 5 大数字期衍生类别：`resource_margin`（资源余量）、`capability_leverage`（能力复利）、`verifiable_reputation`（可验收信誉）、`knowledge_map`（知识地图）、`resilience`（系统韧性），立项前自动做标题 Jaccard 语义去重。
3. **M3 纯确定性事后价值核算 & 高自主风险自审（[`value_evaluator.py`](app/cognition/value_evaluator.py)、[`risk_assessor.py`](app/cognition/risk_assessor.py)）**
   - **杜绝大模型自吹自擂**：通过 `collect_v6_metrics_snapshot()` 统一在立项与终态/睡眠期采集跨欲望真实遥测（三欲满意度、技能复用率、执行成功率、目标失败率、超时率、实测 IG、话题多样性、磁盘余量），按固定公式核算：
     $$R(S) = 0.45 \cdot \Delta_{\text{drive}} + 0.30 \cdot \text{hard\_output} + 0.25 \cdot \text{efficiency}, \quad V_{\text{new}} = 0.65 \cdot V_{\text{old}} + 0.35 \cdot R(S)$$
   - 连续两窗 $V_{\text{new}} \ge 0.70$（且满 3 个任务）晋升为 **`HIGH_VALUE`**（调度权重升至 `×1.35`）；满 4 个任务且 $V_{\text{new}} < 0.30$ 或连续低效则自动流转为 **`PRUNED`** 并将教训写入情景记忆防重复踩坑。
4. **M4 有界可抢占睡眠熵减引擎（[`app/cognition/sleep_consolidation.py`](app/cognition/sleep_consolidation.py)）**
   - 单轮硬上限 `120s`，四阶段间隙实时检测 `T-1 / T1` 抢占信号并安全让出：
     - **Phase 1 记忆与话题压缩**：对 `memory_index` 按规范化标题/摘要前缀去重，清理超过 14 天的低重要度低 IG `episodic` 碎片（硬保护重要度 `>=0.85`、`core` 记忆及经验教训标签），归档过期 `knowledge_topic`，裁剪超 200 条 `dialogue_turn`；
     - **Phase 2 技能与废弃规则 GC**：调用 `SkillRegistryManager.audit_and_tidy_validated_skills()` 合并/归档 7d–14d 零复用已验证技能、调用 `expire_stale_draft_skills()` 清理过期 `DRAFT` 技能，并归档已回滚/废弃/长期连败的 `external_playbook` 规则、超期 `refuted`/`inconclusive` 世界假设与超 7 天未答复的外呼卡片；
     - **Phase 3 目标批量核算与想法池去重**；**Phase 4 宿主机无主过期临时工作区清理与字节释放统计**。
5. **M5 控制台 Web UI + API + Telegram 可观测性**
   - **Web 控制台新增「战略与睡眠」页**（[`frontend/src/pages/StrategySleepPage.tsx`](frontend/src/pages/StrategySleepPage.tsx)）：展示五级状态机与两步确认 `T-1` 急停/恢复、`L0 → L1 → L2` 目标树与价值分明细、手动立项与加权/暂停/淘汰、`T1/T2` 队列以及睡眠整理历史表；「配置中心」严格保留 **12 个配置域**不变。

---

### 3.3 完整版本演进总览（V1.0 → V6.0.2）

- **V6.0 – V6.0.2（`v6.0.0` / `v6.0.1` / `v6.0.2` · 认知与动机跃迁）**：衍生战略目标树、五级优先级仲裁、确定性价值归因、`DigitalRiskAssessor` 高自主数字风控、四阶段可抢占睡眠熵减、控制台「战略与睡眠」页面、Alembic 迁移 `0012_v6_strategic_goals_sleep`（修订号严守 PG `VARCHAR(32)` 上限）。
- **V5.5 – V5.5.3（隔离实盘验证网关与工程化固化）**：新增宿主机非特权 `aoc-candidate-verifier` UDS 服务（隔离构建候选容器试跑真实周期并扫描日志零残留）、LLM 超时分诊与上下文压缩、自改队列去重。
- **V5.4 – V5.4.2（自主代码自进化与非补偿底线）**：开通 `wide_open` 模式下的工作树级自主代码修改，通过四层宪法校验 + `pytest` + Critic 审查 + 实盘验证后自动提交至独立 `evo/auto` 分支（`main` 绝不直改）并向操作员汇报确认重启；引入软最小（softmin）非补偿性零死亡底线驱动聚合。
- **V5.1 – V5.3（统一社交意识、元反思因果归因与生命周期 GC）**：Telegram 统一社交耳朵 (`human_inbox`) 与 `HumanBridge` 内联决策卡片、`brain_research` 大脑原生研究综合、动态兴趣组合 (`interest_portfolio`)、显式技能定向重构、`MetaReflectionManager` 滞后归因与坏 Playbook 自动回滚、14 天零复用技能自动归档、L2 演化受控桥接。
- **V5.0（`v5.0.0` · 物种级繁衍与白板世代交替）**：`InstanceSpawner`、`FitnessArena` 对战、`CullingGC`、`SuccessionManager` 与 `0011_v5_evolution_control_plane`（`20` 宪法文件、`<5KB` 墓碑与隔离 schema，支持一键世代回滚）。
- **V4.0 – V4.2（可控技能 RSI 与多跳深度调查）**：`SkillRuntime`（`python -I` + SHA-256 防篡改）、Skill-First 执行、Playbook、分层上下文压缩、多跳研究线程与外部渠道发现（`0010_v4_skill_rsi_evolution`）。
- **V1.0 – V3.2（确定性内核、生产高可用、只读控制台与拟人图谱）**：16 态持久化任务、Pure DB 幂等 `TaskFinalizer`、Host `systemd` cgroup v2 Runner、本地 ONNX `bge-small-zh-v1.5` 512 维混合检索、React 19 Control Center 与拟人 SVG 解剖图。

---

### 3.4 当前实测验证基线（`v6.0.2`）

| 检查项 | 执行命令 / 检查点 | 实测结果 |
|---|---|---|
| **Python 全量单元测试** | `.venv/bin/pytest tests/unit -q` | **301 passed, 0 failed**（含 M1–M5 全部 V6 用例与 `0011`/`0012` 升降级往返） |
| **前端 Vitest + 生产构建** | `cd frontend && npm test && npm run build` | **5 passed (3 test files)**，`dist/assets/index-B9GxTEs1.js` 构建通过 |
| **宪法锁定守护检查** | `CONSTITUTIONAL_FILES` & `v5_soak_check.py` | **20/20 完整无篡改**（V6.0 改动数为 0） |
| **生产容器与数据库迁移** | `docker compose` + PostgreSQL 16 + `alembic` | `aoc-core` **healthy**，`alembic_version = 0012_v6_strategic_goals_sleep` |
| **实盘端到端与稳态巡检** | `/v6/*`、`/v2/control-center/config`、`/v5/self-edit/verifier/health`、`scripts/v5_soak_check.py` | `steady_state_ok=true`、`control_center_domains=12`、`v6_cognitive_health.ok=true` |

---

## 四、后续演进规划（V7.0 → V8.0 → V9.0 路线图）

为了平滑迈向通用具身智能 Agent 而**不破坏现有稳定的核心循环与 20 个宪法边界**，后续按三个清晰大版本渐进拆解：

| 版本代号 | 阶段名称 | 核心突破目标 | 重点落地的架构图模块 | 关键解耦边界 |
|---|---|---|---|---|
| **V7.0** | **算力分级路由、全双工快通道与记忆分层隔离** | 让对话与推理按快慢分层、彻底消除长任务阻塞聊天与记忆混乱 | **LLM Compute Plane（模型路由网关）** + **全双工人机对话网关** + **Memory Plane 物理隔离** | 仍运行于纯数字宿主机，暂不定义硬件 HAL 总线 |
| **V8.0** | **双插拔 HAL 插件规范、物理安全围栏与虚拟仿真** | 把传感器与执行器统一抽象成标准化可热插拔总线，建立仿真预演安全阀 | **Input HAL / Output HAL 标准插件层** + **Action 物理围栏中间件** + **仿真环境对接** | 所有硬件协议先在虚拟仿真 / Mock 设备验证通过 |
| **V9.0** | **真实硬件具身智能、多模态 VLM 与小脑反射弧** | 接入摄像头/麦克风/机械臂或底盘，跑通真实物理世界感知-决策-运动闭环 | **硬件外设插件（CV/ASR/电机/UI/TTS）** + **VLM 跨模态理解** + **MCU 硬实时小脑** | 高频急停与 PID 运动闭环完全独立于大模型与宿主进程 |

### 各版本详细规划说明

#### 🚀 V7.0：推理平面分层路由 · 真全双工秒回对话 · 记忆平面三层解耦
1. **模型路由网关（LLM Compute Plane）**
   - 在 `LLMGateway` 下支持策略化多后端路由配置：
     - **`fast` 快思考池**：服务 Telegram 日常对话秒回、世界事件初筛与语义过滤（低延迟、高并发）；
     - **`deep` 慢思考池**：服务复杂目标拆解、多跳调查综合、元反思诊断与自主代码进化；
   - 保持全局配额预占与跨池用量单独审计。
2. **真全双工并发人机对话网关**
   - 将闲聊/状态问询与 `AutonomousLoop` 的重任务执行进一步异步并行解耦，利用 `fast` 模型秒级响应并维护自然对话连贯性；
   - 增加 **旁路 LLM 意图提取器（Sidecar Intent Extractor）**：对普通自然语言消息自动判别是“日常陪伴”（`CHAT`）、“下发 `T1` 指令”（自动入 `human_directive_queue`）还是“随口想法”（自动入 `idea_pool`），无需强依赖斜杠命令。
3. **全局记忆平面三层存储治理**
   - 从机制层面隔离 **工作记忆（短周期滑动缓存）**、**情景轨迹（仅追加事件账本）**、**长期语义与规则库（睡眠期去重提纯与高频向量索引写入）** 的权限与生命周期策略。

#### 🔌 V8.0：统一 Input / Output HAL 插件总线 · 物理安全围栏 · 虚拟仿真
1. **统一可插拔 HAL 总线标准**
   - 定义标准异步插件协议 `InputPlugin`（边缘去噪 + 基线对比 + 标准化 `WorldEvent` 输出）与 `OutputPlugin`（标准 `CapabilitySchema` 声明 + 幂等动作执行 + 状态遥测）；
   - 将现有 RSS / Git / Web 传感器及 Codex / MCP 工具全部收编为首批合规 HAL 插件，支持配置化热加载与独立熔断隔离。
2. **Action 物理安全围栏中间件**
   - 扩展 `DigitalRiskAssessor` 为覆盖虚拟/半实物动作的通用安全围栏：支持速率限幅、坐标/姿态电子围栏（Geofence）、动作前态校验与最大单步位移/电流/力矩硬夹紧。
3. **虚拟具身仿真与 Sim2Sim 基准**
   - 对接 MuJoCo / Isaac / Gazebo 或轻量 2D/3D 仿真后端作为 HAL Mock 设备，将现有 `FitnessArena` / 隔离验证流程扩展至具身导航与操作基准测试集。

#### 🤖 V9.0：真实硬件具身外设 · VLM 多模态 · 小脑毫秒级硬实时反射弧
1. **多模态感知与真实硬件插件**
   - **Input HAL 硬件插件**：USB/RTSP 摄像头（CV 帧抽样与目标检测事件）、麦克风阵列（VAD + 本地 ASR 语音流）、电机编码器/IMU/电池电量传感；
   - **Output HAL 硬件插件**：步进/伺服电机驱动协议（串口 / CAN / ROS2 bridge）、屏幕 UI 状态表达与 TTS 语音输出；
   - 在 Compute Plane 正式启用 **VLM 多模态模型路由**，支持直接理解图像画面与空间上下文。
2. **底层硬实时反射弧（小脑 / MCU）**
   - 部署运行在实时线程或独立嵌入式 MCU 固件上的毫秒级闭环控制层：承担 **硬件急停按键中断、过流堵转保护、跌倒/碰撞自保与 PID 运动轨迹跟踪**；
   - 大脑/目标层仅下发高层路径点或意图约束，**任何 LLM 延迟、崩溃或断网均不影响小脑毫秒级安全反射**。

---

## 五、技术栈、目录结构与运维速查

### 5.1 核心技术栈

- **内核与调度**：Python 3.12+、FastAPI、Pydantic v2、SQLAlchemy 2.x（AsyncPG / aiosqlite）、Alembic（`0001` – `0012`）、Prometheus、structlog
- **记忆与外接器官**：PostgreSQL 16（`pgvector:0.8.7` + `pg_trgm`）、Letta `0.16.4`、本地量化 ONNX `BAAI/bge-small-zh-v1.5`（512 维）、Host `systemd` Agent Runner（cgroup v2 + `codex-cli`）、Host `aoc-candidate-verifier` UDS 服务、MCP JSON-RPC 2.0、SearXNG
- **前端与可观测性**：React 19 + TypeScript + Vite + Tailwind CSS v4 + Recharts + Lucide Icons + Vitest

### 5.2 仓库结构（更新至 `v6.0.2`）

```text
aoc/
├── app/
│   ├── api/            # FastAPI 鉴权(auth.py)、V1/V5/V6 接口(app.py) 与 Control Center 只读面板 API(control_center.py)
│   ├── core/           # Lifecycle、Scheduler、AutonomousLoop、OrganismRuntime 与 KernelV3 配置开关(config.py)
│   ├── drives/         # 不可变三大欲望评估器与混合仲裁 (CONSTITUTIONAL)
│   ├── affect/         # 有界五维情绪调制器
│   ├── governance/     # 不可变 L0-L3 策略引擎、双语语义风控、预算账本、强绑定审批 (CONSTITUTIONAL)
│   ├── cognition/      # LLMGateway、CognitionBrain、MetaReflectionManager、上下文压缩、ActionPreflight、GoalDedup
│   │                   # 以及 V6.0 新增：priority_arbiter.py / strategic_goals.py / value_evaluator.py / risk_assessor.py / sleep_consolidation.py
│   ├── orchestration/  # 16 态 TaskStateMachine、Pure DB 幂等 TaskFinalizer、ResultVerifier
│   ├── evolution/      # V5.x 繁衍与代码自进化：constitution_guard / spawner / arena / gc / succession / l2_bridge / self_edit
│   ├── verifier/       # V5.5 宿主机隔离候选容器实盘验证器服务端/客户端 (UDS)
│   ├── runner/         # 宿主机非特权 systemd cgroup v2 Agent Runner (UDS)
│   ├── memory/         # ExperienceManager、HybridRetrievalEngine、InformationGainEvaluator、LettaAdapter、ONNX Embedding
│   ├── perception/     # System/Agent/Environment 传感器、WorldEventPipeline、ExplorationManager、InvestigationManager
│   ├── self_model/     # Beta-Binomial SelfModelManager 与 SkillRegistryManager
│   ├── skills/         # SkillRuntime (python -I)、SkillEvolutionEngine、SkillMatcher、PlaybookManager
│   ├── tools/          # MCPClientManager + 内置只读工具 + VALIDATED Skill MCP 桥接
│   ├── notifications/  # Telegram 长轮询/Webhook 处理、双向选项卡片与 V6 极简命令、HumanBridge 静默日报
│   └── storage/        # SQLAlchemy ORM (models.py)、StateRepository、事务 Outbox/Inbox
├── config/             # 只读 YAML 基线策略配置 (settings / drives / agents / policy / sensors / affect / self_model / memory / runner)
├── docs/               # 架构蓝图图片、算法与接口说明、V1–V6 历代开发任务书与基线快照
├── frontend/           # Control Center Web UI（含 V6「战略与睡眠」StrategySleepPage.tsx）与 dist 静态构建产物
├── migrations/         # Alembic 数据库迁移 (0001_initial_schema .. 0012_v6_strategic_goals_sleep)
├── scripts/            # 稳态巡检(v5_soak_check.py)、V5 故障注入、100 周期评估、技能清理、pgvector 迁移等脚本
└── tests/              # 全量单元测试 (301 passed)、集成测试、仿真与验收测试
```

### 5.3 常用操控与 API 速查

#### Telegram Bot 常用指令（授权操作员）
| 指令 | 所属层级 | 功能说明 |
|---|---|---|
| `/halt [原因]` | **`T-1`** | 立即激活人工硬急停、取消在途任务并锁入 `PAUSED`（优先级最高，高于 `T0`） |
| `/resume [原因]` | **`T-1`** | 解除急停锁，恢复自主思考调度 |
| `/do <指令内容>` | **`T1`** | 写入人工明确指令队列并唤醒下一轮优先执行（**不抢占 `T0` 生存危机**），完成后回发交付回执 |
| `/idea <想法内容>` | **`T2`** | 收录到长期想法池，不打断当前工作节奏，由探索与睡眠周期择优采纳 |
| `/goals` | 只读树视图 | 展示 `L0 基础欲望 → L1 衍生目标（含价值分/权重/最近R/胜败）→ L2 里程碑` 与近期淘汰记录 |
| `/sleep` / `/sleep run` | 只读 / 触发 | 默认返回最近 3 次睡眠熵减报告与触发按钮；`/sleep run` 立即执行一轮有界可抢占整理 |
| `/status` | 只读汇总 | 返回生命周期、周期计数、内驱力满意度、探索主线与 V6 急停/衍生目标/睡眠概要 |
| `/evo_auto_status` · `/evo_verify` | 演化运维 | 查看 `evo/auto` 自主代码自改状态，或触发宿主机隔离候选容器实盘验证 |

#### 核心 HTTP API（均受 Bearer Token RBAC 保护）
- **V6 优先级、衍生目标与睡眠**：`POST /v6/control/{halt,resume}`、`GET|POST /v6/directives`、`GET|POST /v6/ideas`、`GET|POST /v6/strategic-goals`、`POST /v6/strategic-goals/{goal_key}/action`（`pause|resume|prune|achieve|boost`）、`GET /v6/sleep/runs`、`POST /v6/sleep/trigger`、`GET /v6/observability/overview`
- **V5 自主进化与验证器**：`GET /v5/observability/self-evolution`（含 `v6_summary`）、`GET /v5/self-edit/verifier/health`、`POST /v5/self-edit/verify-candidate`、`GET /v2/control-center/evolution`
- **Control Center 面板**：`GET /v2/control-center/config`（严格保持 12 个配置域）、`/v2/control-center/{overview,drives,mind,tasks,memory,world,self-model,governance,logs}`

### 5.4 部署与全量验证命令

```bash
# 1. 构建/更新前端控制台静态资源
cd frontend && npm test && npm run build && cd ..

# 2. Docker Compose 重建上线（入口自动执行 alembic upgrade head 至 0012）
sudo docker compose up -d --build --no-deps aoc
curl -sf http://127.0.0.1:9200/health

# 3. 运行全量 Python 单元测试（301 passed）
.venv/bin/pytest tests/unit/ -q

# 4. 运行只读稳态巡检（磁盘、20 个宪法哈希、V5 进化与 V6 衍生/睡眠健康度）
.venv/bin/python scripts/v5_soak_check.py --api-base http://127.0.0.1:9200 --api-token "$AOC_API__ADMIN_KEY"

# 5. 运行 V5 10 场景故障注入回归套件
.venv/bin/python scripts/run_v5_fault_injection.py
```

---

## 六、文档与任务书索引

### 架构蓝图与核心设计文档
- [自驱动具身智能 Agent 总体架构图（三平面 + 双插拔总线）](docs/aoc_embodied_architecture.jpg)
- [系统架构设计 (`docs/architecture.md`)](docs/architecture.md) · [核心算法说明 (`docs/algorithms.md`)](docs/algorithms.md)
- [外接行动层指南 (`docs/agent_adapters.md`)](docs/agent_adapters.md) · [HTTP API 参考 (`docs/api.md`)](docs/api.md)
- [已知问题与历史路线图 (`docs/known_issues_and_roadmap.md`)](docs/known_issues_and_roadmap.md)

### 历代版本任务书（V1 → V6）
- [**V6.0 详细开发任务书（衍生长期目标 · 优先级仲裁 · 高自主风控 · 睡眠熵减） (`docs/AOC_V6_TASK_BOOK.md`)**](docs/AOC_V6_TASK_BOOK.md)
- [V5.3 闭环任务书 (`docs/AOC_V5_3_TASK_BOOK.md`)](docs/AOC_V5_3_TASK_BOOK.md) · [V5.2 质量与元反思 (`docs/AOC_V5_2_TASK_BOOK.md`)](docs/AOC_V5_2_TASK_BOOK.md) · [V5.1 统一社交 (`docs/AOC_V5_1_TASK_BOOK.md`)](docs/AOC_V5_1_TASK_BOOK.md)
- [V5.0 任务书 (`docs/AOC_V5_TASK_BOOK.md`)](docs/AOC_V5_TASK_BOOK.md) · [V4.0 任务书 (`docs/AOC_V4_TASK_BOOK.md`)](docs/AOC_V4_TASK_BOOK.md) · [V3.0 任务书 (`docs/AOC_V3_TASK_BOOK.md`)](docs/AOC_V3_TASK_BOOK.md) · [V2.1 任务书 (`docs/AOC_V2_TASK_BOOK_v2.1.md`)](docs/AOC_V2_TASK_BOOK_v2.1.md) · [V1.0 任务书 (`docs/AOC_V1_TASK_BOOK.md`)](docs/AOC_V1_TASK_BOOK.md)

### 历史基线快照与专项验证报告
- [V5 基线快照 (`docs/v5_baseline_snapshot_v4_2_2.json`)](docs/v5_baseline_snapshot_v4_2_2.json) · [V4 基线快照 (`docs/v4_baseline_snapshot_v3_2.json`)](docs/v4_baseline_snapshot_v3_2.json) · [V4 技能审计 (`docs/v4_skill_audit_v3_2.json`)](docs/v4_skill_audit_v3_2.json)
- [V2.1 架构变更](docs/v2_1_architecture_changes.md) · [V2.1 部署手册](docs/v2_1_deployment_runbook.md) · [pgvector 迁移方案](docs/v2_1_pgvector_migration_plan.md) · [72h 长稳报告](docs/v2_soak_report_72h.md)
