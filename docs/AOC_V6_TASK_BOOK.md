# AOC V6.0 详细开发任务书（认知与动机跃迁版）

**基线版本：** `main @ 7f7e97a`（AOC `V5.5.3` 生产运行中，全量单元测试 `292 passed`）  
**目标版本：** `AOC V6.0`（V6→V9 具身智能四阶段演进的第 1 阶段：**衍生长期目标 · 优先级仲裁 · 高自主自审批 · 睡眠熵减**）  
**分支规划：** `feature/v6.0`（开发并跑通全量测试与隔离实盘验证后再合并 `main`）  
**文档状态：** 已审批通过并完成工程交付（基线发布 `v6.0.0` → 修复迁移与完备补齐 `v6.0.2`）

---

## 零、演进定位与顶层架构映射

V6.0 承接你画的 **「三平面 + 双插拔总线」总体架构**，优先补齐当前 `V5.5.3` 数字生命阶段最核心的短板：**把单轮“饿了才吃”的动物式条件反射，升级为具备衍生长期目标、事后价值核算、五级优先级抢占、高自主安全自审批和睡眠熵减整理的类人动机闭环**。

![自驱动具身智能 Agent 总体架构图](aoc_embodied_architecture.jpg)

### V6.0 核心工作闭环

```mermaid
flowchart TD
  D["L0 基础欲望（纯确定性数学引擎：生存 · 繁衍 · 好奇）"] -->|"元反思或睡眠衍生"| SG["L1 衍生长期目标（资源余量 · 能力复利 · 可验收信誉 · 知识地图 · 韧性）"]
  SG -->|"拆解收敛"| PR["L2 阶段项目（Investigation · 技能升级 · 运维建设）"]
  D -->|"每轮直接评分"| PA["T-1 / T0 / T1 / T2 / SLEEP 五级优先级仲裁器"]
  PR -->|"T2 推进"| PA
  HB["人工输入（/halt /do /idea）"] -->|"T-1 急停 / T1 穿透 / T2 想法池"| PA
  PA -->|"唤醒（非 SLEEP）"| G["L3 单轮可执行目标（ActiveGoal）"]
  G --> RA["DigitalRiskAssessor（极窄红线 + Brain 高自主自审批）"]
  RA -->|"放行低/中风险任务"| EX["执行与验证（SkillRuntime / brain_research / Codex / 隔离部署验证）"]
  EX -.->|"只写工作与情景轨迹"| WM["运行期工作与情景记忆"]
  EX -->|"确定性事后价值核算"| VE["Credit Assignment（有效加权 · 无效 PRUNED 淘汰）"]
  VE -->|"更新 value_score 与阶段推进"| SG
  PA -->|"三欲满足或低负荷触发"| SL["睡眠熵减引擎（<=120s，可抢占）"]
  WM -.->|"睡眠期巩固提纯"| LTM["长期语义与技能库（VALIDATED Skills / Playbooks）"]
  SL -.->|"压缩记忆 · 合并技能 · 核算目标 · 巡检空间"| LTM
```

---

## 一、第一性原则与高自主权安全治理哲学

V6.0 严格遵守以下 **4 条架构铁律** 与 **1 条高自主权原则**：

### 1.1 系统安全与演进铁律（零破环、可回滚）
1. **零修改 V5.0 的 20 个核心规则文件（`CONSTITUTIONAL_FILES`）**：不触碰 [engine.py](../app/drives/engine.py)、[arbitration.py](../app/drives/arbitration.py)、[lifecycle.py](../app/core/lifecycle.py)、[auth.py](../app/api/auth.py)、[policy.py](../app/governance/policy.py)、[constitution_guard.py](../app/evolution/constitution_guard.py) 及 [policy.yaml](../config/policy.yaml)。所有 V6.0 新能力通过**外围编排层 + 认知插件**增量接入 [loop.py](../app/core/loop.py)。
2. **欲望核心严禁接入 LLM 打分**：生存、繁衍、好奇的数值评估保持 100% 确定性数学计算（传感器与数据库真实事实），杜绝大模型幻觉、超时或提示词注入篡改基础欲望。
3. **Control Center 严格保留 12 个配置域**：V6.0 开关融入既有配置域（`core_lifecycle`、`drives`、`brain_llm`、`governance_approval`、`memory_embedding`、`scheduler`），不新增顶层域、不破坏既有前端与观测 API 契约。
4. **Feature Flags 全量可开关回滚**：所有新机制均受 [config.py](../app/core/config.py) 的配置开关控制，并接入 [v5_soak_check.py](../scripts/v5_soak_check.py) 与零密钥泄露检查。

### 1.2 「高自主自审批 + 极窄硬红线 + 人工硬急停」三层治理模型
完全按你的要求设计：**在接入物理世界之前，彻底避免繁琐的“事事弹窗找人审批”**，把判断力交给大模型 + 确定性结果验收，人类只握“极窄不可逾越底线”和“急停按钮”：

| 层级 | 触发与决策机制 | 覆盖范围 | 是否打扰 Joel |
|---|---|---|---|
| **第一层：人工硬急停（`T-1` Kill-Switch）** | 确定性立即触发，**优先级高于 `T0`**；中止在途任务并锁入现有 `LifecycleState.PAUSED`，直到人工 `/resume` | 任何你想立刻叫停系统的紧急时刻 | 人工主动触发 |
| **第二层：极窄确定性硬红线（Fail-Closed，零打扰直接拦截）** | 不弹审批卡，直接在编排/网络口拦截并记日志、告知 AOC 换路径重规划 | ① **对外网络攻击与滥用**（DDoS/洪泛发包、单域突发高频限流、端口扫描/渗透工具黑名单、`security.py` SSRF 与内网段拦截）<br/>② **密钥与凭据外泄**（`.env`、API Key、SSH 私钥、DB 密码）<br/>③ **宿主机提权与自毁核心**（`root`/`sudo`/`docker.sock`、20 个核心规则文件） | **不打扰**（拦截后 AOC 自行调整） |
| **第三层：Brain 高自主自我安全审批（`DigitalRiskAssessor`）** | 除红线外，一律由 AOC 大模型自己做轻量风险自评（`LOW / MEDIUM` 且可逆，或只读/沙盒隔离任务 → **自主批准并记审计事件**） | 目标衍生、单轮执行计划、工作区文件修改、技能合并/归档、睡眠清理、`evo/auto` 隔离自进化（叠加 V5.5 隔离实盘验证） | **不打扰**（仅精简汇报结果） |

> **唯一保留会主动发交互卡片给 Joel 的 3 类情况**：  
> 1. 确实缺少外部资源（需要新账号/API Key/开通白名单/新增预算）；  
> 2. `evo/auto` 累积了通过隔离实盘验证的**主线代码升级待你确认合并重启**；  
> 3. **连续多次失败且无法自解的系统性故障**（以及低频日报）。

---

## 二、V6.0 五大里程碑详细工程规格（M1–M5）

---

### Milestone 1（M1）：五级优先级仲裁与人工硬急停（`T-1 > T0 > T1 > T2 > SLEEP`）

**现状痛点**：[loop.py](../app/core/loop.py) 目前只有 `DriveArbitrator` 的三维打分；三欲都满足时直接 `IDLE` 干等睡眠；你发来的消息只是写进 `human_guidance`，没有区分“明确要求马上做的指令”与“随口一提的长期想法”，也没有高于 `T0` 的一键硬急停。

**设计方案**：在 `app/cognition/priority_arbiter.py` 实现纯确定性五级仲裁包装器（置于 `DriveArbitrator` 之后、`AutonomousLoop` 目标生成之前，不改动受保护的 [arbitration.py](../app/drives/arbitration.py)）：

| 优先级 | 名称 | 进入条件 | 行为与约束 |
|---|---|---|---|
| **`T-1`** | **人工硬急停（EMERGENCY_HALT）** | 存在活跃 `world_states(kind='emergency_halt', status='active')` | 最高优先级；立即跳过目标生成与执行，如有在途工作区任务尝试取消，将生命周期置入 `LifecycleState.PAUSED`，拒绝一切非 `/resume` 自动运行 |
| **`T0`** | **生存抢占（SURVIVAL_PREEMPT）** | `survival.critical == True` 或 `survival.satisfaction < survival_critical_threshold` 或 `selected_drive == 'survival'` 且命中紧急模式 | **绝对抢占**：禁止被 `T1` 人工指令或 `T2` 长期目标打断；优先保活、防御、止损、清理磁盘/故障恢复 |
| **`T1`** | **人工明确指令穿透（HUMAN_DIRECTIVE）** | `T0` 未激活，且 `world_states(kind='human_directive_queue', status='open')` 存在未处理且未超时的明确指令 | 上限 `T1`、**禁抢 `T0`**；同一批最多连续执行 `3` 条或每条独占一轮优先响应，结束后发送完成回执，防止单条复杂指令无限占死后台自进化；超时（默认 `24h`）自动归档过期 |
| **`T2`** | **衍生长期目标 + 基础探索 + 想法池（STRATEGIC_AND_EXPLORATION）** | `T0` / `T1` 未抢占，且非睡眠窗口 | 通过**确定性保底配额**：在无紧急危机时，至少保留 `25%`（1/4）的非保活周期优先推进 `ACTIVE` 衍生长期目标或 `idea_pool` 想法，其余交回当前最高基础欲望（好奇 / 繁衍），确保衍生目标不会被眼前琐事永远饿死 |
| **`SLEEP`** | **睡眠熵减周期（SLEEP_CONSOLIDATION）** | 无在途异步任务、非 `T0/T1`，且满足 M4 睡眠触发门控（三欲健康或连续清醒达上限） | 暂停对外新开目标，执行最长 `≤ 120s` 的系统熵减整理；任意时刻收到 `T-1 / T0 / T1` 信号即在当前子阶段安全点中断让路 |

**人类意图入队分流契约（不改动主循环以外的 Telegram 轮询架构，轻量规则 + 现有结构化上下文）**：
- 通过 `/do <内容>` 提交或普通对话明确下达的当期动作请求 → 写入 `human_directive_queue`（**`T1`**）。
- 通过 `/idea <内容>` 提交或普通对话里“以后可以研究/尝试……”的探索型想法 → 写入 `world_states(kind='idea_pool')`（**`T2`**，供好奇心与衍生目标吸收）。

---

### Milestone 2（M2）：衍生长期目标层（Strategic Goals）与严格三层目标树

**现状痛点**：[models.py](../app/storage/models.py#L203-L223) 的 `ActiveGoal` 全是单轮一次性任务；[exploration.py](../app/perception/world/exploration.py) 里的 `interest_portfolio` 与多轮 `investigation` 虽然跨周期存在，但没有显式的“服务哪个基础欲望”“投入产出比如何”“何时淘汰”机制。

#### 2.1 严格三层层级限制（硬防套娃）
```text
L0 基础欲望：survival | reproduction | curiosity（不可修改的 3 个根节点）
 └── L1 衍生长期目标：strategic_goals（最多 4 个同时 ACTIVE；必须绑定 1 个主服务欲望 + 可选次级欲望）
      └── L2 阶段项目/里程碑（存储在 strategic_goals.milestones JSONB，上限 ≤ 5 个阶段/目标；可挂载已有 investigation / interest_portfolio_key）
           └── L3 单轮任务：active_goals（新增 strategic_goal_key + priority_tier，绑定当轮执行）
```
- **硬约束**：严格禁止 `strategic_goal → sub_strategic_goal` 递归嵌套，最多止步于 **基础欲望 → 衍生长期目标 → 阶段里程碑 → 单轮任务**。

#### 2.2 五类数字阶段衍生方向映射
| 衍生类别（`category`） | 主服务欲望 | 对应人类隐喻 | AOC V6.0 具体表现 |
|---|---|---|---|
| `resource_margin` | `survival` | 挣钱存钱、留足生活费 | 维护磁盘健康余量、清理冗余、控制长任务超时与 Token 浪费率、建立高频故障自愈技能 |
| `capability_leverage` | `reproduction` | 学手艺、提升核心竞争力 | 消除零复用僵死技能、提升 `skill_first` 命中与跨任务复用率、抽象通用技能模版 |
| `verifiable_reputation` | `reproduction` | **打扮自己 / 提升可信赖魅力** | 针对“择偶对象 = Joel + V5.5 验证器”：提升候选自进化一次性通过隔离实盘验证的成功率、输出高质量可复验交付物 |
| `knowledge_map` | `curiosity` | 建立系统化知识地图与好老师 | 沉淀高信息增益域与稳定外部渠道、减少高失败重复试错、串联多轮深度调查形成长期专题 |
| `resilience` | `survival` / 跨欲望 | 抗风险能力与备灾体系 | 降低 24h 重试率与异常率、完善回滚预案与依赖健康恢复能力 |

#### 2.3 衍生目标生命周期与生成/去重规则
- **状态机**：`PROPOSED → ACTIVE → ACHIEVED | PRUNED`（另支持短期 `PAUSED`）。
- **准入上限**：同一时刻 `ACTIVE` 状态的 `strategic_goals` **最多 4 个**（覆盖面更聚焦，避免注意力碎片化）；新衍生目标若已达上限，只有预测价值显著高于最低分或先淘汰低效旧目标后才允许激活。
- **生成时机**：
  1. 复用现有 [meta_reflection.py](../app/cognition/meta_reflection.py) 定期诊断时附带生成/调整（不额外浪费高频 LLM 调用）；
  2. 在 M4 睡眠整理周期中基于近 24h 欲望赤字、高频痛点（如当前 185 次 JSON 重试、73 次 Codex 超时、10 个零复用技能）与 Joel 的 `idea_pool` 提炼立项。
- **确定性语义去重**：立项前基于 `category + parent_drive + title_tokens` 计算相似度（复用目标指纹与词法/向量去重思路），禁止连着生成“加强输出稳定性”“强化输出保护”同义目标刷屏。
- **Planner 对接**：当 M1 仲裁选定推进某个 `strategic_goal` 时，`AutonomousLoop` 将该目标的 `strategic_goal_key`、`category`、当前待完成 `milestone` 注入 `CognitiveContext`，由 `Brain.generate_goal()` 直接生成与之对应的单轮 L3 `ActiveGoal` 并写入关联键。

---

### Milestone 3（M3）：事后价值核算闭环（Credit Assignment）与高自主自我风险评估

这是整个 V6.0 最核心的“防虚伪、防自嗨、真进化”双引擎：

#### 3.1 事后真实价值核算引擎（`app/cognition/value_evaluator.py`）
**铁律**：**衍生目标到底好不好，绝不能靠大模型自己打高分或写漂亮汇报，必须由确定性数学公式核算“它真正帮基础欲望改善了多少”。**

每当关联某个 `strategic_goal` 的 L3 单轮任务达到终态（`ACHIEVED / FAILED / ABANDONED`）或进入周期结算窗口（每完成 `3` 个关联子目标，或每日睡眠周期汇总）：
1. 读取基线指标窗口 $W_{\text{prev}}$ 与当前窗口 $W_{\text{curr}}$ 的真实运行遥测：
   - **主服务欲望改善度（$\Delta_{\text{drive}} \in [0, 1]$）**：计算目标对应的 `parent_drive` 相关硬维度变化（例如：`survival` 看失败率下降与资源稳定度；`reproduction` 看 `skill_reuse_quality`、`execution_reliability` 与候选验证通过率；`curiosity` 看平均 `verified_ig` 与话题闭环率），按阈值线性归一化映射到 `[0, 1]`（无变化 = `0.5`，明显改善 → `1.0`，恶化 → `0.0`）。
   - **硬成果交付度（$\text{hard\_output} \in [0, 1]$）**：该窗口关联任务成功率、`skill_first` 真实复验通过贡献、或实际关闭的稳定里程碑比例。
   - **效率回报（$\text{efficiency} \in [0, 1]$）**：关联任务非超时率与无冗余重试率（直接抑制“空转烧 Token”的衍生目标）。
2. 计算本次窗口确定性实证得分 $R(S) \in [0, 1]$：
   $$R(S) = 0.45 \cdot \Delta_{\text{drive}} + 0.30 \cdot \text{hard\_output} + 0.25 \cdot \text{efficiency}$$
3. **EMA 滑动更新长期价值分（初始值 `0.50`）**：
   $$V_{\text{new}} = 0.65 \cdot V_{\text{old}} + 0.35 \cdot R(S)$$
   - 若连续至少 `3` 个关联任务已完成且 $V_{\text{new}} \ge 0.70$（连续 2 窗）→ 标为 `value_tier = "HIGH_VALUE"`，权重系数从 `1.0` 提升至 `1.35`（获得更多 T2 预算，并可派生下一个阶段里程碑）。
   - 若已完成任务数 $\ge 4$ 且（$V_{\text{new}} < 0.30$ 或连续 `2` 个结算窗 $R(S) < 0.35$）→ **自动执行淘汰**：状态流转为 `PRUNED`，记录 `prune_reason` 写入 `evaluation_history` 与情景记忆（防止之后重复立同款伪目标），释放名额给新的衍生目标。

#### 3.2 高自主自我安全审批（`app/cognition/risk_assessor.py`）
将你的权限要求直接落地为明确的三步流：
1. **确定性极窄红线预检（不经 LLM，0 误放、零打扰）**：
   - **网络滥用与攻击护栏**：新增外联滑动窗口频控（例如全局每小时总请求上限、单域名每分钟并发/频次硬上限、强制拒绝无限制循环并发发包脚本）与确定性攻击特征拦截（`hping3` / `masscan` / `nmap` / `nikto` / `sqlmap` / `hydra` / raw packet flood / botnet 相关工具调用或脚本特征直接阻断）。
   - **凭据外泄与核心锁定**：复用 [policy.py](../app/governance/policy.py) 与 `is_hard_locked_path()`，严禁外发任何 `.env`/秘钥或修改 20 个宪法文件、提权命令（`sudo` / `chmod +s` / `docker.sock` 挂载）。
2. **Brain 高自主风险自评（`Brain.assess_action_risk`）**：
   - 未触及上述红线的 `L0/L1`（乃至工作区与代码隔离分支 `L2` 自编辑）任务，由大模型自己输出结构化自评：`{risk_tier: LOW|MEDIUM|HIGH_DESTRUCTIVE, reversible: bool, abuse_check_passed: bool, rationale: str}`。
   - 凡 `abuse_check_passed == True` 且 `risk_tier in {LOW, MEDIUM}` 或 `reversible == True`（如隔离 worktree、技能合并、工作记忆清理）→ **内核自动盖章放行**，写入 `event_logs(event_type='self_approval.granted')`，**不生成 Telegram 审批卡片**。
   - 只有真正存在不可逆外部破坏风险或明确需要人类外部资源/凭据时，才降级为求助或等待人工。

---

### Milestone 4（M4）：睡眠熵减引擎（Sleep Consolidation）

**现状痛点**：现在三欲满足后进入 `SLEEPING` 只是纯 `asyncio.sleep(60)` 发呆；运行期与长期记忆没有分离巩固机制；目前数据库已有 `30` 个 VALIDATED 技能和 `66` 条 playbook，但近半数从未复用，需要定期做“大脑整理”。

**设计方案**：新建 `app/cognition/sleep_consolidation.py`，把原本空等的窗口转化为轻量、有界、可抢占的后台内务整理期：

#### 4.1 触发门控与可抢占保障
- **自然触发**：`priority_arbiter` 判定 `priority_tier == 'SLEEP'`（三欲均健康无需紧急行动、无在途活跃任务），且距离上次睡眠整理 $\ge 4\text{h}$。
- **兜底强触发**：距离上次睡眠整理已持续清醒 $\ge 12\text{h}$，且当前无 `T0` / `T1` 任务在排队、无在途 `codex` 任务，优先进入一轮短时整理（`force_after_awake_hours`）。
- **硬性时间上限与随时抢占**：单次整理总耗时上限 `≤ 120s`；4 个子步骤之间强制检查是否存在新的 `T-1 / T0 / T1` 信号，一旦检测到立即保存已完成进度并优雅让出主循环。

#### 4.2 睡眠期四大熵减动作（均只做幂等安全整理，绝不删核心配置与近期高价值事实）
1. **记忆分层巩固（落实架构图记忆平面读写隔离）**：
   - 运行态只往短期工作/情景记忆追加原始记录；睡眠期扫描近 24h 新产生的零散情景与研究记忆，合并同主题碎片、归档超过保留期且低信息增益的陈旧运行态工作项（仅清理明确归类为临时草稿/过期对话轮次的内容，保留 `VALIDATED` 与关键教训）。
2. **技能库与 Playbook 去重瘦身（直击当前 36.7% 低复用痛点）**：
   - 直接联动现有 [skills.py](../app/self_model/skills.py) 的 `SkillRegistryManager.audit_and_tidy_validated_skills()`，并在睡眠窗口内把语义/结构高度重叠的零复用技能簇标记或自动入队合并重构，清理过期 `DRAFT` 技能。
3. **衍生目标周期价值结算与想法池整理**：
   - 调用 M3 `value_evaluator` 对所有活跃 `strategic_goals` 执行本周期结算、加权或 `PRUNED` 淘汰；对人类或自我放入的 `idea_pool` 做语义去重、过期归档，并将高契合想法推荐进入下一轮衍生候选。
4. **宿主机工作区临时产物与磁盘巡检**：
   - 安全清理超时遗留的无主临时工作目录与过期测试缓存，统计本轮释放字节数与整理摘要，写入 PG `sleep_consolidation_runs` 表。

---

### Milestone 5（M5）：API、Control Center 融合与 Telegram 极简操控

#### 5.1 REST API（全部挂载在现有 FastAPI 并受 Bearer Admin Key 保护，零密钥泄露）
| 接口 | 方法 | 作用 |
|---|---|---|
| `/v6/control/halt` | `POST` | 触发 `T-1` 人工硬急停（可选 `reason`），立即冻结调度并标记停机态 |
| `/v6/control/resume` | `POST` | 解除 `T-1` 硬急停，恢复 `ACTIVE` 周期运行 |
| `/v6/directives` | `POST` | 写入 `T1` 人工明确指令（含优先级/截止时间） |
| `/v6/ideas` | `POST` / `GET` | 写入/查看 `T2` 想法池 |
| `/v6/strategic-goals` | `GET` / `POST` | 查看所有衍生长期目标树、阶段里程碑、真实价值得分与淘汰原因（支持手动启/停/淘汰） |
| `/v6/sleep/runs` & `/v6/sleep/trigger` | `GET` / `POST` | 查看历史睡眠熵减记录与释放统计，或手动触发一次有界睡眠整理 |
| `/v6/observability/overview` | `GET` | V6 综合观测：当前优先级（`T-1/T0/T1/T2/SLEEP`）、4 个活跃衍生目标、近 7 天淘汰与高价值转化率、自审批放行与红线拦截统计、最近睡眠整理摘要 |
| `/v5/observability/self-evolution` | `GET`（增强，全向后兼容） | 保留全部旧字段不变，追加只读 `v6_summary` 摘要块 |

#### 5.2 Control Center 12 域融入映射（`len(domains) == 12` 保持不变）
| 既有域 `id` | 新增只读 / 生效配置项展示 |
|---|---|
| `core_lifecycle` | `emergency_halt_active`, `current_priority_tier`, `v6_strategic_goals_enabled` |
| `drives` | `strategic_goal_t2_quota_ratio`, `max_active_strategic_goals`, `strategic_prune_value_threshold` |
| `brain_llm` | `v6_value_evaluator_enabled`, `max_strategic_milestones` |
| `governance_approval` | `self_risk_approval_enabled`, `outbound_max_requests_per_hour`, `outbound_per_domain_rpm`, `redline_block_count_24h` |
| `memory_embedding` | `sleep_consolidation_enabled`, `sleep_memory_compaction_enabled` |
| `scheduler` | `sleep_min_interval_hours`, `sleep_max_awake_hours`, `sleep_max_duration_seconds`, `t1_directive_ttl_hours` |

#### 5.3 Telegram 极简指令扩展（扩展 [telegram.py](../app/notifications/telegram.py)）
- `/halt [原因]`：一键触发 `T-1` 硬急停，立即返回确认状态与当前在途任务处置结果；
- `/resume`：解除硬急停，恢复自主运行；
- `/do <指令内容>`：明确作为 **`T1` 指令**穿透进队列（禁抢 `T0`），完成后发回简洁交付结果；
- `/idea <想法内容>`：投入 **`T2` 想法池**，不打断当前节奏，由 AOC 在后续周期自行权衡吸纳或立项；
- `/goals`：查看当前 3 个基础欲望状态、活跃的衍生长期目标、各自真实价值分（`value_score`）及里程碑进度；
- `/sleep`：查看最近睡眠熵减战果（整理条目数、合并技能数、淘汰目标数、清理空间），支持内联按钮触发一轮安全整理。

---

## 三、数据模型、Alembic 迁移与文件变更地图

### 3.1 Alembic 迁移：`migrations/versions/0012_v6_strategic_goals_and_sleep.py`
严格基于当前最新迁移 `0011_v5_evolution_control_plane` 向下递增（完整支持 `upgrade()` 与 `downgrade()` 往返，并在 SQLite 单测与 PostgreSQL 生产环境均兼容）：

1. **新表 `strategic_goals`**（衍生长期目标表）：
   - `id` (UUID PK), `goal_key` (String(96), unique index), `parent_drive` (String(32), index：`survival`/`reproduction`/`curiosity`), `secondary_drive` (String(32), nullable)
   - `category` (String(48)：5 类衍生方向), `title` (String(200)), `description` (Text), `status` (String(24), index：`PROPOSED`/`ACTIVE`/`PAUSED`/`ACHIEVED`/`PRUNED`)
   - `milestones` (JsonType list), `success_metrics` (JsonType dict), `baseline_metrics` (JsonType dict), `latest_metrics` (JsonType dict)
   - `value_score` (Float, default `0.50`), `value_tier` (String(24), default `NEUTRAL`：`NEUTRAL`/`HIGH_VALUE`/`LOW_VALUE`)
   - `priority_weight` (Float, default `1.0`), `cycles_invested` (Integer, default `0`), `tasks_succeeded` (Integer, default `0`), `tasks_failed` (Integer, default `0`)
   - `evaluation_history` (JsonType list), `origin` (String(48)：`meta_reflection`/`sleep`/`human_idea`), `prune_reason` (Text, nullable)
   - `last_evaluated_at` (TS, nullable), `last_progressed_at` (TS, nullable), `created_at` (TS), `updated_at` (TS)
2. **新表 `sleep_consolidation_runs`**（睡眠熵减运行审计表）：
   - `id` (UUID PK), `run_key` (String(64), unique), `trigger_reason` (String(64)：`drives_satisfied`/`max_awake_elapsed`/`manual`)
   - `status` (String(24)：`COMPLETED`/`PREEMPTED`/`FAILED`), `preempted_by_tier` (String(16), nullable)
   - `memories_compacted` (Integer), `skills_tidied` (Integer), `goals_evaluated` (Integer), `goals_pruned` (Integer), `bytes_reclaimed` (Integer)
   - `duration_seconds` (Float), `summary` (JsonType dict), `started_at` (TS), `ended_at` (TS, nullable)
3. **增量扩充既有表 `active_goals`**（零破坏现有查询）：
   - 新增可空列 `strategic_goal_key` (`String(96)`, nullable, index)
   - 新增可空列 `priority_tier` (`String(16)`, nullable, default `"T2"`：`T0`/`T1`/`T2`)

*(注：`emergency_halt` 状态、`human_directive_queue`、`idea_pool` 均复用现有 `world_states` 表按 `kind` 隔离存储，不滥建碎片小表，并加入 [blank_slate.py](../app/evolution/blank_slate.py) 非遗传过滤名单 `_NON_INHERITABLE_WORLD_KINDS`，防止未来派生候选实例错误继承宿主急停态。)*

### 3.2 模块新增与修改文件清单

| 类型 | 文件路径 | 核心职责 | 是否宪法文件 |
|---|---|---|---|
| **新增** | `app/cognition/priority_arbiter.py` | M1：`T-1 > T0 > T1 > T2 > SLEEP` 确定性优先级仲裁与 `T-1` 急停 / `T1` 穿透队列 / `T2` 想法池管理 | **否** |
| **新增** | `app/cognition/strategic_goals.py` | M2：衍生长期目标管理器（衍生规则、4 活跃上限、三层防套娃约束、里程碑推进与去重） | **否** |
| **新增** | `app/cognition/value_evaluator.py` | M3：基于真实欲望改善度的确定性事后价值核算、EMA 加权与低价值自动淘汰 | **否** |
| **新增** | `app/cognition/risk_assessor.py` | M3：极窄网络滥用/外泄红线预检 + Brain 高自主自我风险审批器 | **否** |
| **新增** | `app/cognition/sleep_consolidation.py` | M4：有界、可抢占睡眠熵减引擎（记忆提纯、技能整理、目标核算、空间巡检） | **否** |
| **新增** | `migrations/versions/0012_v6_strategic_goals_and_sleep.py` | `strategic_goals`、`sleep_consolidation_runs` 及 `active_goals` 2 列增量迁移 | **否** |
| **修改** | [models.py](../app/storage/models.py)、[repository.py](../app/storage/repository.py) | ORM 模型映射与原子 CRUD / 窗口统计查询 | **否** |
| **修改** | [config.py](../app/core/config.py) | 新增 V6.0 Feature Flags 与可调阈值（支持 YAML + 环境变量热覆盖） | **否** |
| **修改** | [interfaces.py](../app/cognition/interfaces.py)、[brain.py](../app/cognition/brain.py)、[context_compactor.py](../app/cognition/context_compactor.py) | 新增衍生目标生成/自审批上下文契约与紧凑提示词序列化 | **否** |
| **修改** | [meta_reflection.py](../app/cognition/meta_reflection.py) | 在元反思诊断中附带产出/调整衍生目标候选，并读取红线/自审批健康统计 | **否** |
| **修改** | [loop.py](../app/core/loop.py)、[runtime.py](../app/core/runtime.py) | 接入 M1–M4 闭环、M3 出站频控统计、T-1 暂停锁定、`SLEEP` 可抢占清理 | **否** |
| **修改** | [app.py](../app/api/app.py)、[control_center.py](../app/api/control_center.py)、[telegram.py](../app/notifications/telegram.py) | `/v6/...` 接口、保持 12 域配置展示、Telegram 极简操控指令 | **否** |
| **修改** | [blank_slate.py](../app/evolution/blank_slate.py)（检查白名单，注意：**`blank_slate.py` 属于 20 个宪法文件之一！**） | **⚠️ 关键避坑**：绝不修改 `blank_slate.py`！改由 `priority_arbiter` 与候选容器环境变量在读取 `human_directive_queue` / `emergency_halt` / `strategic_goals` 时按 `AOC_ORGANISM__NAME` 作用域隔离或通过候选验证配置关闭，彻底守住 20 个宪法文件零改动红线 | **✅ 守住 0 修改** |

### 3.3 V6.0 Feature Flags 与默认建议配置
在 `KernelV3Settings`（或嵌套 `V6Settings`）中提供完整开关：
- `v6_priority_arbiter_enabled: bool = True`
- `v6_strategic_goals_enabled: bool = True`
- `v6_max_active_strategic_goals: int = 4`
- `v6_strategic_goal_t2_quota_ratio: float = 0.25`
- `v6_value_evaluator_enabled: bool = True`
- `v6_strategic_high_value_threshold: float = 0.70`
- `v6_strategic_prune_threshold: float = 0.30`
- `v6_self_risk_approval_enabled: bool = True`
- `v6_outbound_max_requests_per_hour: int = 120`
- `v6_outbound_per_domain_rpm: int = 12`
- `v6_sleep_consolidation_enabled: bool = True`
- `v6_sleep_min_interval_hours: float = 4.0`
- `v6_sleep_max_awake_hours: float = 12.0`
- `v6_sleep_max_duration_seconds: int = 120`

---

## 四、明确范围外项（留给 V7–V9 的演进边界）

为保证 V6.0 周期可控、零拆散当前稳定基线，以下能力**明确不在 V6.0 实现**，按路线图顺延：

| 版本 | 明确延后范围 |
|---|---|
| **`V7.0`** | 多模型分层路由（`fast / deep / vlm` 三模型池）、基于 `fast` 模型的 Telegram 真全双工秒回对话与旁路 LLM 意图提取器、记忆平面底层存储拆分 |
| **`V8.0`** | 统一 `Input HAL` / `Output HAL` 热插拔插件总线标准、物理安全围栏策略与虚拟具身仿真环境 |
| **`V9.0`** | 真实硬件外设插件（摄像头/麦克风/电机）、底层 MCU 毫秒级硬实时反射弧小脑、多模态 VLM 接入 |

---

## 五、测试规划与上线验收标准（DoD）

### 5.1 自动化测试矩阵
1. `tests/unit/test_v6_m1_priority_arbiter.py`：`T-1 > T0 > T1 > T2 > SLEEP` 严格顺序、`/halt` 冻结与 `/resume` 恢复、`T1` 穿透执行但不抢 `T0`、`T2` 保底 25% 配额防饥饿。
2. `tests/unit/test_v6_m2_strategic_goals.py`：衍生生成、5 类映射、最多 4 活跃上限、严禁超过 3 层嵌套、去重拦截、L3 `ActiveGoal` 正确关联 `strategic_goal_key`。
3. `tests/unit/test_v6_m3_value_and_risk.py`：确定性核算公式与 EMA 更新、高价值升权、低价值 4 轮后自动 `PRUNED`、红线精确拦截 DDoS/端口扫描/外泄/提权、低中风险无需人工弹窗直接 `self_approval.granted`。
4. `tests/unit/test_v6_m4_sleep_consolidation.py`：4h/12h 门控触发、$\le 120\text{s}$ 限制、突发 `T-1/T0/T1` 信号立即优雅抢占中断、不误删 `VALIDATED` 核心成果。
5. `tests/unit/test_v6_m5_api_and_telegram.py`：`/v6/...` 全接口鉴权与 0 密钥泄露、Control Center 严格保留 12 域、Telegram 6 个新指令联调、`0012` Alembic 迁移双向 `upgrade/downgrade` 往返验证。
6. **回归底线**：既有全部 `292` 个单元测试 100% 通过，`ConstitutionGuard(strict)` 与 `ConstitutionGuard(wide_open)` 检查 20 个核心文件零修改。

### 5.2 生产上线验收标准（24–72 小时观察指标）
- **交互与急停**：Telegram 发送 `/halt` 应在下一检查点内使生命周期进入 `PAUSED`，`/resume` 立即恢复；`/do` 指令在不发生生存危机时优先响应并在完成后回执。
- **高自主安静度**：除你主动交互、真正资源/权限缺口或 `evo/auto` 待合并主线升级外，**常规任务自审批弹窗数量 = 0**；红线阻断记录清晰可查。
- **衍生与淘汰闭环**：系统能稳定维持 `2–4` 个有明确欲望指向的活跃衍生长期目标，能观察到 `value_score` 真实随底层指标变化，并在连续 24–72h 内出现至少 1 次高价值升权或低效 `PRUNED` 淘汰事件。
- **睡眠熵减健康度**：规律执行周期性睡眠整理且每次 `< 120s`，无阻塞周期、无核心技能误删，`v5_soak_check.py` 稳态检查全绿。

---

## 六、启动开发前待你拍板的 3 个小参数

任务书按以上方案落地后，请最后确认以下 3 处默认运行参数（如无异议，我将直接按默认值建 `feature/v6.0` 分支开启开发）：

1. **活跃衍生目标名额与配额**：同时最多活跃 **`4` 个**衍生长期目标；在无生存/人工紧迫任务时，至少分配 **`25%`** 周期推进衍生目标（其余让位给即时探索或繁衍任务）—— 是否合适？
2. **睡眠熵减节律**：默认 **三欲满足且间隔 $\ge 4$ 小时**触发，或连续清醒 **满 `12` 小时**趁空档强制整理一轮（每次上限 `120` 秒，随时可被你的指令或危机抢占）—— 是否合适？
3. **日常免打扰程度**：V6.0 上线后，是否把自审批与普通进展全部转为**静默写入控制台日志 + 每天最多 1 次精简日报**，仅在你主动问、系统阻塞求助或主线有新版本待合并重启时给你发 Telegram 消息？
