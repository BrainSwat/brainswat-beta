# 09 概念与术语

> 2026-12-04 与操作员定稿。新写的代码、界面与文档一律使用本文的名称；旧名称的迁移见 [ROADMAP](ROADMAP.md) T4。代码名与界面名不同的，表里两个都写。系统怎么工作见 [architecture.md](architecture.md)（英文）。

## 1. 核心约定

- **Agent 是实体，Brain 与执行者是角色。** 一个 Agent 就是一个可驱动的 CLI 实例（Codex、AGY、Claude、自定义 CLI）。同一个 Agent 可以既当 Brain 又当执行者（例如 `local-claude-1`）。见 [01 §4.1](01-architecture-overview.md)：Brain 是角色而非位置。
- **节点是机器。** 「Worker」只指节点上运行的守护进程，不再用来称呼 Agent。
- **项目是代码单元。** 「目录」只指项目源码所在的路径，不再作为项目的别名。
- **画布上的元素叫卡片**，不叫节点。

## 2. 术语表

「代码名」列出当前代码中的名称。存储、输出和所有入站接口只使用 `agent_id`、`target_agent`、`next_target_agent`、`recommended_agent_id` 等正式名称；旧字段名（`worker_id`、`target_worker` 等）已于 v0.3.0 前移除（ROADMAP T4），接口和 Schema 不再接受。

### 2.1 角色与实体

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 操作员 | Operator | `operator` | 人。经界面与操作员令牌拥有全部权限；界面上直接称「你」 |
| Agent | Agent | `agent_id` | 可驱动的 CLI 实例，挂在某个节点上，ID 如 `local-codex-1` |
| Brain（大脑）；0.6.0 起界面上叫「规划者」 | Brain；0.6.0 起界面上叫 Orchestrator | `brains`、`owner_brain_id` | 角色：负责批次，规划与派发；持 Brain 令牌，经 MCP 操作，只能改自己名下的批次 |
| 交互态 / 托管态 | Interactive / Hosted | `brains.managed`、`turn_executor`、`driver_state` | Brain 的两种运行状态：用户自己开着会话当 Brain，或由 Worker 按事件逐轮唤起（托管，工作台里的都是这种）。空闲时不运行 |
| 会话租约 | Brain session lease | `brains.lease_holder` | 托管的一轮从开始到交回结果都持有它，保证同一时刻只有一个进程驱动 Brain 会话；过期收回，算这一轮失败 |
| 自主档位 | Autonomy level | `runs.autonomy`（`suggest` / `semi` / `full`） | 批次级：建议（工作台写作「先问我」）/ 半自动（默认）/ 全自动，决定 Brain 派发与验收时是否需要人；工作台上叫「自主程度」 |
| 执行者 | Executor | `ExecutorAdapter` | 角色：领取任务，在工作区中改代码。适配器把 Agent 接成执行者 |
| Broker | Broker | `ma_broker` | 中枢：调度、存储（SQLite，运行时唯一权威）、Git 网关、界面的后端 |
| 工作台 | Workbench | `app/` | 默认的界面（`/app/`）：画布在中间，对话在侧，文件、改动和交付开成标签 |
| 旧版界面 | Classic view | `src/ma_studio/static/`；代码和旧文档里叫 Studio | 原来的界面（`/index.html`），与工作台用同一份数据；少数功能只在这里有 |
| Worker 守护进程 | Worker daemon | `ma_worker` | 运行在节点上：领取、管理工作区、跑验收、推送任务分支 |

### 2.2 部署

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 节点 | Node | `worker_nodes`、`node_id` | 一台运行 Worker 守护进程的机器，下挂多个 Agent；工作台上叫「电脑」。`bswat serve` 的内置 Worker 也是一个节点 |
| 环境 | Env | `envs`、`worker_node_id` | 逻辑执行环境（本机、SSH、容器等），绑定到一个节点，环境命令由该节点执行 |
| 配对 / 节点凭据 | Pairing / Node credential | `pairing_tokens`、`node_credentials` | 节点用一次性的配对码加入 Broker，换到只属于它的凭据 |
| Tailscale 配对 | Pairing over Tailscale | `tailnet_nodes`、`JoinedWorker` | 两台都装了 BrainSwat、登录同一个 Tailscale 账号的电脑互相帮忙：来帮忙的一方点「加入」，派活的一方核对数字后点「同意」。一次配对只有一个方向 |
| 诊断 | Diagnostic | `node_diagnostics` | Broker 交给节点执行的环境命令或探测 |

### 2.3 拓扑（画布）

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 画布 | Canvas | `canvases` | 一张拓扑图，也是一套完整的配置：项目、团队、环境和它们之间的连线；可以复制（顺手把项目卡片换成另一个项目）和删除 |
| 生效画布 | Governing canvas | `project_canvas`（项目 ID → 画布 ID） | 一个项目同一时刻只由一张画布管：权限、Brain 的项目范围和说明都只按这张画布编译，其他画布上对该项目的连线不产生权限。项目只在一张画布上时就是它；复制画布后原来那张继续生效；生效画布被删除或不再包含该项目时，只剩一张就自动改为它，否则撤销权限，等操作员选择。工作台只显示生效画布；一个项目的几张画布在旧版界面里管理，那里正在显示哪一张（`active_canvas_id`）与哪张生效无关。对话和批次记录创建时的画布，对话所在画布不是生效画布时只读 |
| 卡片 | Card | `cards`、`entity_id` | 画布上的元素，分 Agent 卡片、项目卡片、环境卡片；每张卡片对应 Broker 中真实存在的实体 |
| 连线 | Line（代码里 edge） | `edges`、`permission` | 谁可以对谁做什么：规划者给 Agent 派任务（`delegate`），Agent 改或只看项目的代码（`worktree-rw`、`read-only`），Agent 用环境（`exec` 运行命令，`inspect-only` 只看状态）。`peer`、`review-only`、`hosted-on` 是旧画布留下的，不能靠它们派任务。项目卡片和环境卡片之间不连线 |
| 权限档位 | Permission level | `permission_level` | 一个任务能做到哪一步：只读（`read`）、改代码（`edit`）、改代码并联网（`edit_net`，默认）、完全放开（`full`） |
| 权限上限 | Ceiling | `agent_project_permissions` | 一个 Agent 在一个项目里最高的档位，只有操作员能改；任务要得更多时先问操作员，允许只对那一个任务有效 |
| 权限缺口 | Permission gap | `permission_gaps`、`agent_permissions` | 某台电脑上的 Agent 守不住的限制，由 Worker 上报；操作员同意一次后，对该 Agent 在所有项目里有效 |
| 拓扑策略 | Topology policy | `topology_policies` | 画布编译后下发给 Broker 的策略，派发与领取时都检查 |
| 拓扑块 | Compiled topology block | `src/ma_studio/compiler.py` | 交给 Agent 的静态拓扑说明（写进它的 CLI 读取的说明文件，或放进提示词），不含实时状态 |

### 2.4 代码

| 中文 | 英文 | 代码名 | 定义 |
| --- | --- | --- | --- |
| 项目 | Project | `projects`、`project_id`；画布上的项目卡片使用 `kind: "project"` | 一个仓库及其上限配置 |
| 目录 | Directory | 项目卡片的 `path` | 只用来显示。项目的代码从哪来、交付到哪去，以「来源」为准 |
| 来源 | Source | `project_sources` | 导入时记下的代码出处：一个 git 地址、一个目录（git 仓库或普通文件夹，在 Broker 的机器或某个节点上），或者几个地方 |
| 地方 | Place | `project_source_items` | 几个地方合成一个项目时的其中一个，在项目里是一个顶层文件夹；拿新代码要么全部拿到、要么都不动；交付前先把各地方都检查一遍，有一个不通过就都不送 |
| 拿最新代码 | Get the newest code | `sync`（旧版界面叫「同步」） | 把来源的新提交带进集成分支 |
| 交付 | Delivery | `delivery`、`project_deliveries` | 操作员点一次，把集成分支送回来源：合入本地分支、开 PR、推新分支或写回文件夹。只有它会改到操作员自己的代码 |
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
| 对话 | Conversation | `conversations` | 操作员和规划者说话的地方，一件事一个对话；批次从对话里开始，进度和结果也显示在这里 |
| 批次 | Batch（代码里 run） | `runs`、`run_id` | 一次有边界的工作：属于一个项目，有负责人（Brain 或操作员）、目标（`goal`）、预算与熔断 |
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
| 收件箱；工作台上是「等你」 | Inbox / Waiting for you | `inbox.py` | 需要操作员处理的事：批准、允许权限、作决定、恢复批次，以及规划者发来的消息 |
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
    subgraph STUDIO["画布：定义"]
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
