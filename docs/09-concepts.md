# 09 概念与术语

> 2026-12-04 与操作员定稿。新写的代码、界面与文档一律使用本文的名称；旧名称的迁移见 [ROADMAP](ROADMAP.md) T4。

## 1. 核心约定

- **Agent 是实体，Brain 与执行者是角色。** 一个 Agent 就是一个可驱动的 CLI 实例（Codex、AGY、Claude、自定义 CLI）。同一个 Agent 可以既当 Brain 又当执行者（例如 `local-claude-1`）。见 [01 §4.1](01-architecture-overview.md)：Brain 是角色而非位置。
- **节点是机器。** 「Worker」只指节点上运行的守护进程，不再用来称呼 Agent。
- **项目是代码单元。** 「目录」只指项目源码在 Broker 所在机器上的路径，不再作为项目的别名。
- **画布上的元素叫卡片**，不叫节点。

## 2. 术语表

「代码名」列出当前代码中的名称。存储、输出和所有入站接口只使用 `agent_id`、`target_agent`、`next_target_agent`、`recommended_agent_id` 等正式名称；旧字段名（`worker_id`、`target_worker` 等）已于 v0.3.0 前移除（ROADMAP T4），接口和 Schema 不再接受。

### 2.1 角色与实体

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 操作员 | Operator | `operator` | 人。经 Studio 与操作员令牌拥有全部权限 |
| Agent | Agent | `agent_id` | 可驱动的 CLI 实例，挂在某个节点上，ID 如 `local-codex-1` |
| Brain（大脑） | Brain | `brains`、`owner_brain_id` | 角色：负责批次，规划与派发；持 Brain 令牌，经 MCP 操作，只能改自己名下的批次 |
| 交互态 / 托管态 | Interactive / Hosted | `brains.managed`、`driver_state`（见 docs/12） | Brain 的两种运行状态：用户接入对话，或无人值守时自动处理事件。Claude 由一个常驻后台会话（`claude --bg`）同时承担两者，用户用 `claude attach` 接入。Codex、AGY 没有后台常驻能力，托管态按事件逐轮唤醒（`brains.turn_executor`），同一时刻只有持 **Brain 租约**（`brains.lease_holder`）的一轮在驱动会话 |
| 会话租约 | Brain session lease | （设计中） | 保证同一时刻只有一个进程驱动 Brain 会话；两个进程交替驱动同一会话会分叉 |
| 自主档位 | Autonomy level | `runs.autonomy`（`suggest` / `semi` / `full`） | 批次级：建议 / 半自动（默认）/ 全自动，决定 Brain 派发与验收时是否需要人 |
| 执行者 | Executor | `ExecutorAdapter` | 角色：领取任务，在工作区中改代码。适配器把 Agent 接成执行者 |
| Broker | Broker | `ma_broker` | 中枢：调度、存储（SQLite，运行时唯一权威）、Git 网关、Studio 后端 |
| Worker 守护进程 | Worker daemon | `ma_worker` | 运行在节点上：领取、管理工作区、跑验收、推送任务分支 |

### 2.2 部署

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 节点 | Node | `worker_nodes`、`node_id` | 一台运行 Worker 守护进程的机器，下挂多个 Agent。`ma serve` 的内置 Worker 也是一个节点 |
| 环境 | Env | `envs`、`worker_node_id` | 逻辑执行环境（本机、SSH、容器等），绑定到一个节点，环境命令由该节点执行 |
| 配对 / 节点凭据 | Pairing / Node credential | `pairing_tokens`、`node_credentials` | 节点加入 Broker 的方式与它的身份 |
| 诊断 | Diagnostic | `node_diagnostics` | Broker 交给节点执行的环境命令或探测 |

### 2.3 拓扑（Studio）

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 画布 | Canvas | `canvases` | 一张拓扑图，也是一套完整的配置：项目、团队、环境和它们之间的连线；可以复制（顺手把项目卡片换成另一个项目）和删除 |
| 生效画布 | Governing canvas | `project_canvas`（项目 ID → 画布 ID） | 一个项目同一时刻只由一张画布管：权限、Brain 的项目范围和说明都只按这张画布编译，其他画布上对该项目的连线不产生权限。项目只在一张画布上时就是它；复制画布后原来那张继续生效；生效画布被删除或不再包含该项目时，只剩一张就自动改为它，否则撤销权限，等操作员选择。与 `active_canvas_id`（Studio 正在显示的画布，由顶栏的「画布」选择器决定）无关：在非生效画布上，Studio 写明项目现在由哪张画布管，并给出「改用这张画布」；对话和批次记录创建时的画布，运行模式只列出所选画布的对话，对话所在画布不是生效画布时只读 |
| 卡片 | Card | `cards`、`entity_id` | 画布上的元素，分 Agent 卡片、项目卡片、环境卡片；每张卡片对应 Broker 中真实存在的实体 |
| 连线 / 权限 | Edge / Permission | `edges`、`permission` | `delegate`、`worktree-rw`、`read-only`、`exec` 等。项目卡片和环境卡片之间不连线；`hosted-on` 只剩 Agent—环境（等同 `inspect-only`）和环境—环境两种用法 |
| 拓扑策略 | Topology policy | `topology_policies` | 画布编译后下发给 Broker 的策略，派发与领取时都检查 |
| 拓扑块 | Compiled topology block | `src/ma_studio/compiler.py` | 写进 Agent 提示词的静态拓扑说明，不含实时状态 |

### 2.4 代码

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 项目 | Project | `projects`、`project_id`；画布上的项目卡片使用 `kind: "project"` | 一个仓库及其上限配置 |
| 目录 | Directory | 项目卡片的 `path` | 项目源码在 Broker 所在机器上的目录，用于「取回到本地」「同步 main」「合入 main」。从其他节点的目录导入的项目不看它，来源以 Broker 记录的节点和路径为准。项目卡片和环境卡片之间不连线 |
| 裸仓库 | Bare repo | `repos/<project>.git` | Broker 托管的代码中转站：跨机器分发、服务端强制分支规则、隔离操作员的工作副本 |
| 集成分支 | Integration branch | `agent/integration` | 验收后合入此处；自动化永不写 `main` |
| 任务分支 | Task branch | `agent/*` | 每次尝试一条；任务结束后由 Broker 清理（合入的复查完就删，失败、取消的留 7 天） |
| 合入提交 | Merge commit | `tasks.merge_commit` | 任务合入在集成分支上留下的提交；任务分支清理后，看这个任务带进来的改动就读它与第一个父提交之差 |
| 工作区 | Worktree | `worktree_path` | 节点上为一次尝试建立的独立检出 |
| 合并工作区 | Merge clone | `clones/<project>` | Broker 合并用的临时检出，每次合并都会重置 |
| 产物 | Artifact | `artifacts` | 截图、日志、摘要，放在工作区之外 |

### 2.5 工作

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 批次 | Run | `runs`、`run_id` | 一次有边界的工作：属于一个项目，有负责人（Brain 或操作员）、目标（`goal`）、预算与熔断 |
| 任务 | Task | `tasks`、TaskSpec | 批次中的一个单元：类型、目标 Agent（`target_agent`）、验收命令 |
| 依赖 | Dependency | `task_deps` | 任务之间的 DAG，限于同一批次 |
| 尝试 | Attempt | `attempts`、`attempt_no` | 任务的一次执行，有自己的任务分支与工作区 |
| 租约 | Lease | `leases` | Agent 持有某次尝试的凭证，靠心跳续期，过期回收 |
| Agent 会话 | Agent session | `session_id` | Agent 所用 CLI 自己的会话，Brain 与执行者都是 Agent 会话；修复轮续接执行者的会话 |
| 修复轮 | Fix round | `send_followup` | 验收未通过时，在同一次尝试内让执行者再改一轮 |
| 验收 | Verification harness | `harness.py` | Worker 运行验收命令，只认真实退出码 |
| 报告 | Task report | TaskReport | 尝试结束后上报：摘要、SHA、产物路径 |
| 审查 / 合并 | Review / Accept & merge | `accept_and_merge_task` | Brain 或操作员接受后合入集成分支 |
| 收尾验收 | Closing check | `VERIFYING`、`run_checks` | 批次任务都结束后，在集成分支上跑一次项目的合入前验收命令；没通过就在同一批里接着修 |
| 探索任务 | Exploration | `explore`、`base_from_task` | 照常执行和验收、接受后不合入的任务，用来同时试几种做法；选定的那个由后续任务从它的提交继续，再一起合入 |

### 2.6 控制与观测

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 事件 | Event | `events` | 审计流；需要决策的事件唤醒 Brain |
| 上限 | Guardrails | `guardrails` | 重试次数、超时、连续失败、每批次总尝试数 |
| 熔断 | Circuit breaker | `PAUSED_CIRCUIT_OPEN` | 触到上限即暂停批次 |
| 幂等键 | Idempotency key | `idempotency_keys` | `task_id + attempt_no + key` |
| 里程碑报告 | Milestone report | `write_milestone_report`、`milestone_reports` | Brain 在批次结束时写的总结，存在 Broker 里，显示在对话和批次上，不写进仓库 |
| 记忆 | Memory | `memory_notes` | 跨会话保留的短笔记，分两层，Brain 每次取项目快照都读到；执行者不读 |
| 偏好 | Preference | `scope = 'service'` | 记忆的服务级一层：操作员希望 Brain 怎么干活，对所有项目生效，只有操作员能写 |
| 项目笔记 | Project note | `scope = 'project'` | 记忆的项目级一层：一个项目的规则和教训，操作员和该项目的 Brain 都能写 |
| 定时规则 | Timer rule | `timer_rules` | 操作员给项目写的一条规则：到点自动新开对话和批次，把写好的目标交给 Brain；只有操作员能建和改 |
| 环境锁 | Env lock | `env_locks` | 每个环境一把读写锁：命令默认共用，要求独占的命令等别的都结束才开始；随任务租约收回 |

## 3. 层级与关联

```mermaid
flowchart TB
    subgraph STUDIO["Studio：定义"]
        OP["操作员"] -- 编辑 --> CV["画布"]
        CV -- 含 --> CARD["卡片<br/>Agent 卡片 · 项目卡片 · 环境卡片<br/>连线：delegate / worktree-rw / exec"]
        CV -- 编译 --> POL["拓扑策略（下发 Broker）<br/>拓扑块（写进提示词）"]
    end

    subgraph BROKER["Broker（SQLite，唯一权威）：事实"]
        PRJ["项目"] -- 1:1 --> BARE["裸仓库<br/>agent/integration ← 合入<br/>agent/* ← 任务分支"]
        PRJ -- 1:N --> RUN["批次（Run）<br/>负责人 · 目标 · 上限 · 熔断"]
        RUN -- 1:N --> TASK["任务"]
        TASK -. "DAG 依赖（同一批次）" .-> TASK
        TASK -- 1:N --> ATT["尝试"]
        ATT -- 1:1 --> LEASE["租约（心跳续期，过期回收）"]
        ATT -- 1:1 --> BR["任务分支 + 工作区"]
        ATT -- 0..1 --> REP["报告 → 审查 → 合入集成分支"]
    end

    subgraph NODE["节点（一台机器）：干活"]
        WD["Worker 守护进程"] -- 1:N --> AG["Agent<br/>角色：Brain 或 执行者<br/>Agent 会话"]
        WD -- 每次尝试 --> WT["工作区 + 验收"]
        ENV["环境"] -- N:1 绑定 --> WD
    end

    CARD -. 一一对应 .-> PRJ
    POL --> BROKER
    AG -- "Brain：MCP 建批次、派任务、审查" --> RUN
    AG -- "执行者：持有" --> LEASE
    WD -- "领取 / 心跳 / 推送（须持租约）/ 执行诊断" --> BROKER
```

卡片与实体：Agent 卡片对应 Agent；项目卡片对应项目（经 `project_id`）；环境卡片对应环境。

## 4. 可扩展性约束

2026-12-04 与操作员约定：暂无具体的非编程场景，因此**不提前做抽象**，但每次设计都不能把以后的扩展堵死。现在的系统可以看成三层，编程只是其中一种组合：

| 层 | 管什么 | 现状 |
| --- | --- | --- |
| 驱动（Driver） | 怎么调起一个产品：CLI、SDK、MCP、HTTP；会话续接、取消、额度 | `ExecutorAdapter`，已与产品无关 |
| 能力声明（Capabilities） | Agent 能做什么、需要什么工作空间、产出什么交付物 | 只有 Worker 画像里的 `capabilities` 列表 |
| 工作空间与交付物（Workspace / Deliverable） | 执行前准备什么、执行后收什么、怎么验收、怎么集成 | 只有 Git：工作区、卫生检查、提交推送、报告里的 `git`、合并与合并后验收 |

约束：

- **E1 用中性名称。** 新字段、新接口、新界面文案优先用 Agent、任务、交付物、工作空间、验收这类通用词；只有确实只对 Git 成立的东西才用 commit、branch、merge 这类词。
- **E2 Git 假设集中放。** 与 Git 相关的步骤集中在「Git 工作空间」这一处（Worker 的工作区准备、提交推送，Broker 的合并与合并后验收）。调度、租约、事件、上限这些通用部分不再新增对 Git 的直接依赖。
- **E3 枚举可扩展。** `task_type`、`capabilities`、适配方式这类枚举字段，新增取值时旧版本要能容忍（不认识就拒绝该任务并说明原因，而不是崩溃）。动到项目配置时，顺手显式写明工作空间类型（目前只有 `git`）。
- **E4 验收不悄悄放宽。** 能写成命令的验收一律用命令和真实退出码（不变量 2）。将来出现无法机器验收的交付物，只能改为显式的审查者签字，并在事件和 Studio 里如实标明是谁审查通过的。
- **E5 第二个场景出现时再提炼接口。** 在那之前只守住 E1–E4，不为假想场景写抽象层。
