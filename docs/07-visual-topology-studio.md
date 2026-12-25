# 07. 可视化拓扑 Studio 架构与 Prompt 编译规范（Visual Topology Studio）

> **这是早期的设计文档，留作背景。** 现在的结构见 [architecture.md](architecture.md)（英文）；与代码不一致的地方以代码为准。

> 本文档在前面 [01~06](01-architecture-overview.md) 编排协议的基础上，定义面向人类的**可视化多 Agent 拓扑控制面（Visual Topology Studio）**。核心理念为 **Topology-as-Prompt & Topology-as-Access**：画布上的节点与连线同时是“Prompt 可见性编译”与“底层访问权限/通信路由”的唯一事实源。

> 下文与现在的实现不同的地方：
>
> - 界面有两套，都由 `bswat serve` 提供：默认的是**工作台**（源码在 `app/`，地址 `/app/`），中间是画布，对话在侧，没有运行和搭建两种模式；本文说的 Studio 是**旧版界面**（`src/ma_studio/static/`，地址 `/index.html`），只在它那里分运行和搭建两种模式。两套用同一组接口、同一份画布和数据。
> - 名称以 [09](09-concepts.md) 为准：本文的「大任务 / Run」即**批次**，「小任务」即**任务**，「目录」即**项目**；「模拟故障」操作已不存在。§7 的画面只属于旧版界面。
> - 连线（§3）：工作台只让人建三种：规划者给 Agent 派任务、Agent 改或只看项目的代码、Agent 用环境（运行命令或只看状态）。`peer`、`review-only`、`hosted-on` 等是旧画布留下的，照常载入，规划者不能靠它们派任务。
> - 一张画布是一套完整的配置，可以复制、删除、换项目；一个项目同一时间只有一张生效的画布。保存画布即生效，没有「更新 Prompt」这一步。
> - 说明文件（§5 的表）还有：OpenCode 读 `AGENTS.md`，DeepSeek Harness 读 `AGENTS.local.md`，WorkBuddy 读 `CODEBUDDY.local.md`。
> - Agent 卡片的说明默认是空的，由编译器按角色取当前的默认文字；只有操作员改过才存下来。

---

## 1. 核心定位与分期演进

| 阶段 | 核心能力 | 与底层 Broker 的关系 |
| --- | --- | --- |
| **Phase 1（已随原型落地）** | 全局节点库 + 多画布拓扑编排、三类节点（`Agent / Directory / Env`）、边权限配置、🟢/🟡/🔴 状态探活与可视化、分层拓扑 Prompt 编译器、拓扑块写进各 Agent 的 CLI 读取的说明文件（见第 5 节） | 独立可用，既可直接驱动外部手工启动的 Claude/Codex/AGY，也为 Phase 2 输出标准 `topology.json` 与权限策略 |
| **Phase 2（Broker 深度合体）** | 画布直接下发任务 DAG、连线实时约束 Broker 的 MCP 工具暴露与目录/Env 访问策略、节点黄灯自动联动活跃租约与脉冲流向动效、点击节点直看流式日志与 Diff 审查、一键触发/解除熔断 | Studio 后端直接嵌入/代理远端 Broker，实现“画布改连线 → 权限与 Prompt 同步生效 → 调度实时反映” |

---

## 2. 信息架构：全局实体库 + 多画布视图

为避免多个项目重复维护同一批 Agent 与 Env 的连接配置，数据模型严格拆分为两层（完整契约见 [topology-studio.schema.json](../src/ma_core/schemas/topology-studio.schema.json)）：

1. **全局实体库（Global Inventory）**：
   - `agents[]`：全局维护的 Agent 实体（如 `remote-claude`、`local-codex`、`local-agy`），包含 `Provider × Connector` 配置、基础人设 Prompt（`base_prompt`）、同步目标配置（文件受控区块 / 运行时 Store）以及**全局唯一的实时三态（🟢/🟡/🔴）**。
   - `projects[]`：全局维护的项目实体（目录路径 `path`、分支策略、Worktree 模式、项目说明 Prompt）。
   - `envs[]`：全局维护的运行环境实体（Local PC、SSH 主机、Tailscale 节点、Docker、WSL、云沙箱等），包含主机地址、操作系统、工具链说明、环境 Prompt 与**凭据引用**（仅存 SSH Agent / Keychain / `${ENV_VAR}` 名称，严禁落明文密码或私钥）。
2. **多画布视图（Topology Canvases）**：
   - 按项目或协作场景建立多张画布（如“multi-agent 主项目”、“前端原型联调”）；
   - `cards[]` 中每张卡片以 `entity_id` 引用全局实体，并保存类型 `kind`、画布坐标 `(x, y)` 和**该画布专属的 Prompt 覆写/追加片段（`canvas_prompt_override`）**。卡片间的权限连线存于 `edges[]`。项目卡片使用 `kind: "project"`。

```mermaid
flowchart LR
    subgraph Inventory["左侧：全局实体库 (单点配置 / 全局三态同步)"]
        A1["Agent: Remote Claude 🟢"]
        A2["Agent: Local Codex 🟡"]
        A3["Agent: Local AGY 🟢"]
        E1["Env: Remote PC (Tailscale)"]
        E2["Env: Local Windows PC"]
        E3["Env: Staging SSH Server"]
        D1["Project: project-alpha"]
        D2["Project: project-beta"]
    end

    subgraph Canvas1["画布 1: Project Alpha 协作拓扑"]
        C1_A1["Remote Claude"] <--> |"双向互访"| C1_A2["Local Codex"]
        C1_A1 <--> |"双向互访"| C1_A3["Local AGY"]
        C1_A2 --- |"读写 / Worktree"| C1_D1["project-alpha"]
        C1_A3 --- |"读写 / Worktree"| C1_D1
        C1_A2 --- |"执行命令"| C1_E2["Local Windows"]
        C1_A3 --- |"执行 / 浏览器"| C1_E2
    end

    Inventory -. "拖拽复用 + 画布级 Prompt 覆写" .-> Canvas1
```

---

## 3. 连线语义与权限模型（Edge Semantics）

画布连线遵循**“默认直观极简，按需精准收窄”**原则：

| 节点组合 | 默认连线语义 | 可选细化配置 | 运行时与 Prompt 含义 |
| --- | --- | --- | --- |
| `Agent — Agent` | **双向互访（`bidirectional`, `peer`）** | 可收窄为**单向派单（`directed: A → B`, `delegate`）**，或标注 `review-only` | 双向时双方互相出现在对方的“直连协作者”区；单向 `A → B` 时仅 `A` 可向 `B` 下发任务，`B` 仅向 `A` 回传结果（防循环派单） |
| `Agent — Directory` | **读写可达（`read-write`）** | 可收窄为 `read-only`（只读审查）或标记 `worktree-isolated` | 控制 Agent 是否允许修改该目录及是否在独立 Worktree 中工作 |
| `Agent — Env` | **命令可执行（`exec`）** | 可收窄为 `inspect-only`（只读诊断）或 `tunnel-only` | 控制 Agent 是否可直接在该 SSH/本地/容器环境执行 Shell 与构建测试 |
| `Directory — Env` | **不连线**（2026-12-14 决定） | 无 | 代码始终在 Broker 的裸仓库里，执行者在各自节点的隔离工作区里干活，这条连线不携带任何信息。旧画布里已有的 `hosted-on` 连线照常载入和保存，编译时忽略；代码来源以 Broker 记录的节点来源或项目卡片的本地目录为准 |
| `Env — Env` | **网络互通（`network-reachable`）** | 标注通道类型（如 `Tailscale Split-Tunnel` / `SSH Bastion`） | 为跨机联调或部署任务提供网络拓扑说明 |

---

## 4. 分层拓扑 Prompt 编译算法（Topology Prompt Compiler）

点击 **“更新 Prompt”** 时，编译器对当前画布上每个 `Agent` 节点 $u$ 执行确定性图遍历与文本拼装：

### 4.1 可见性规则（默认 `visibility_depth = 2`）

1. **自身定位区（Self Identity）**：合并全局 `base_prompt` + 当前画布 `canvas_prompt_override`。
2. **一跳直连区（Level 1: Direct Reachable — 完整详情）**：
   - 遍历所有以 $u$ 为可达起点的边（双向边或起点为 $u$ 的有向边），分类列出直连的：
     - **直连协作 Agent**：名称、ID、Provider、连接方式、权限（互访 / 可派单）、当前状态、对方节点 Prompt 及连线备注；
     - **直连项目目录（Directory）**：名称、路径、分支/Worktree 策略、读写权限、项目说明 Prompt；
     - **直连执行环境（Env）**：名称、环境类型（Local / SSH / Tailscale / Docker）、主机地址与 OS、执行权限、环境 Prompt（**绝不注入敏感凭据明文**）。
3. **二跳间接可达区（Level 2: Indirectly Reachable via Neighbor Agents — 精炼能力摘要）**：
   - 仅当 `visibility_depth >= 2` 时启用；
   - 对每个直连可达的邻接 Agent $v$，收集 $v$ 所直连、且不在 $u$ 自身 1-Hop 集合内的 `Directory` 与 `Env`（及可选 2-Hop `Agent`）；
   - 将这些间接资源压缩为**一句话摘要**（仅含名称、类型、简短 `summary_hint` 与边权限），并显式声明：
     > *“你无法直接访问以下目录/环境，但可通过委托给直连 Agent `<v>` 间接使用它们。”*
   - 当 `visibility_depth == "full"` 时，对整个连通分量按 BFS 跳数分层列出；当 `visibility_depth == "1"` 时，严格隔离为纯一跳。
4. **不可见边界声明（Access Boundary Guardrail）**：
   - 明确声明“凡未列于上述拓扑清单中的外部 Agent、目录或 SSH 环境，默认不可访问且严禁猜测操作”。
5. **确定性版本指纹**：对编译产出计算 `sha256` 前 12 位作为 `prompt_hash`，用于 UI 判断节点是否处于 `STALE（待更新）` 状态。

---

## 5. 拓扑块送到 Agent 真正读取的位置（U5，2026-12-05；Brain 一侧 2026-12-21 改为随会话下发）

每个 Agent 的拓扑块由 `src/ma_studio/compiler.py` 编译，是拓扑的纯函数（不含实时状态，可留在缓存前缀里）。它写进 Agent 所用 CLI 会自动读取的说明文件，文件名由执行器适配器决定（`ma_core/instruction_files.py`）：

| CLI | 说明文件 | 备注 |
| --- | --- | --- |
| Codex | `AGENTS.md` | |
| AGY | `GEMINI.md` | 2026-12-05 实测：AGY 同时读取 `AGENTS.md` 与 `GEMINI.md`，用后者避开项目自带的 `AGENTS.md` |
| Claude | `CLAUDE.local.md` | Claude Code 自动读取，不进版本库 |
| 自定义 CLI | 执行器配置 `instruction_file`，或按可执行文件名推断 | 都不适用时经任务说明 |

```mermaid
sequenceDiagram
    participant S as Studio
    participant B as Broker
    participant W as 节点上的 Worker
    participant E as 执行者工作区
    participant D as Brain 工作目录

    S->>B: 保存画布 → 下发拓扑策略（含每个 Agent 的拓扑块）
    W->>B: 领取任务
    B-->>W: 任务 + 当前策略中该 Agent 的拓扑块（不写进任务说明，排队中的任务也拿到最新画布）
    alt 说明文件未被项目提交
        W->>E: 写入受控区块，加入 info/exclude（不进状态、卫生检查与推送的提交）
    else 项目已提交同名文件（不区分大小写）
        W->>W: 不改该文件，拓扑块放进任务提示词（紧随静态角色说明之后）
    end
    S->>B: 保存画布 → 同时下发每个 Brain 的说明（它在各张画布上的拓扑块）
    B->>W: 托管回合：会话还没读过当前版本时，说明放进这一回合的提示词
    Note over B,D: 不写 Brain 的工作目录
```

- 执行者无需手动同步：保存画布即生效，下一次领取就用新拓扑。
- Brain 的说明随会话下发，不写进它的工作目录（2026-12-21 改）。那个目录通常就是用户的项目仓库，文件写在那里，同一个 CLI 在该目录里开的每个会话都会读到并被要求当 Brain；角色换了以后旧文件也没人清。现在 Broker 存每个 Brain 的当前说明：托管回合在会话还没读过当前版本时把它放进提示词（新会话一定带；Brain 自己的会话和每个对话的会话各记各的；回合失败不算读过）；AGY 的提示词走命令行参数，改为让它调用 `get_brain_instructions` 取；自己开着的会话也用这个工具取。
- 会话被 CLI 压缩以后，开头那段说明可能已经不在上下文里（B157，2026-12-21）。Worker 在回合结果里报告压缩（Claude Code 输出流里的 `compact_boundary`，或一次请求的上下文比上一次小两成以上），Broker 另外比较这一回合开始时与该会话上一回合结束时的上下文大小；判定压缩后清掉这个会话「已读版本」的记录，下一回合重新带上说明。只比较续接的回合，新会话不算；不报告上下文大小的 CLI（AGY）不在此列，仍靠提示词里那句「不在上下文里就调用工具重新取」。
- 旧版本写下的文件，Studio 按当时记录的路径列出，操作员点一次由节点清除，只删标记之间的那一段。
- Studio 不再写自己的检出目录；旧版的同步目标、黄灯排队与回滚已删除。

### 受控标记区块格式（Managed Marker Block）

```markdown
<!-- MA:TOPOLOGY:BEGIN -->
## Multi-Agent 拓扑上下文 ...
<!-- MA:TOPOLOGY:END -->
```

- 目标文件不存在时创建；已有内容且没有标记时追加到末尾；已有标记时只替换 `BEGIN` 与 `END` 之间的内容。

---

## 6. 正交插件模型（Provider × Connector）与三态探活

### 6.1 正交组合矩阵

| 维度 | 内置类型 | 职责 |
| --- | --- | --- |
| **Agent Provider** | `claude_code` / `codex` / `agy` / `cursor` / `aider` / `openai_api` / `generic_mcp` / `custom_cli` | 启动模板与能力标签；说明文件名由执行器适配器决定（见第 5 节） |
| **Transport Connector** | `local` / `tailscale_worker` / `ssh` / `http_mcp` | 定义连接参数（目标主机/端口/路径/凭据引用）、如何远程写入受控 Prompt 文件，以及心跳/探活协议 |

### 6.2 节点三态判定标准

| 状态指示 | 状态值 | 判定条件 | UI 交互反馈 |
| --- | --- | --- | --- |
| **🟢 绿色** | `IDLE` | 探活成功（本地 CLI 存在 / SSH 连通 / HTTP-MCP 健康 / Worker 心跳正常）且当前活跃任务数 `= 0` | 绿灯常亮，可立即派单与立即同步 Prompt |
| **🟡 黄色** | `RUNNING` | 节点在线且存在进行中的托管任务/活跃会话（显示当前任务名与已运行秒数） | 状态来自 Broker（领取中、执行中的任务） |
| **🔴 红色** | `FAULT` | 探活超时、心跳中断超租约、SSH 认证失败、CLI 缺失或进程异常退出 | 红灯告警徽标 + 悬浮/侧栏显示精确错误诊断与一键重新探活按钮 |

---

## 7. 多大任务（Multi-Run）与跨 Agent 小任务可视化规范

在「一页画布 = 一个整项目」的映射下，同一项目往往并发推进多个业务大任务（`Run` / `Macro-Task`），而每个大任务在运行时由远端 Claude 拆解为多个分布在不同 Agent 上的小任务（`Sub-Task`）。为避免动态任务把静态拓扑图弄乱，采用**“空间拓扑底图 × 时间泳道 DAG”双层联动**：

1. **顶部「大任务色标条（Macro-Task Strip）」**：
   - 每个 `Run` 分配唯一编号（`M-01`、`M-02`…）与专属主题色，展示完成进度与实时态；
   - 选「全部大任务」时全局展示各 Agent 负载与并发排队；点选任一大任务即进入**聚焦视角**。
2. **画布动态执行叠加层（Execution Overlay）**：
   - **小任务胶囊（Task Chips）**：按所属大任务左侧色条挂载在负责 Agent 节点底部，展示并发计数（如 `1跑/1排`）与实时阶段；
   - **Worktree 徽章**：在项目卡片上显示此刻活跃的隔离 Worktree 标签（如 `wt:M-01.2`、`wt:M-01.3`）；
   - **聚焦链路高亮与淡化**：聚焦某个大任务或点中单个小任务时，仅高亮其涉及的 `派单大脑 → 执行 Agent → Worktree 目录 → 验证环境` 路径并以所属大任务主题色显示连线流动标签，其余无关节点与连线自动退后淡化。
3. **底部可折叠「跨 Agent 泳道 DAG 抽屉」**：
   - **全局模式**：按大任务分行展示进度条与所有小任务药丸，选中画布某个 Agent 时同步高亮其跨大任务负责的全部小任务；
   - **单大任务聚焦模式**：纵轴按参与的 Agent 分泳道，横轴按拓扑依赖层（`depends_on`）自动排布任务卡片，并以 SVG 贝塞尔曲线连接跨泳道交接依赖；
   - **双向联动**：点击任意小任务可在右侧检查器执行验收合入（自动解锁下游 `BLOCKED_DEPS`）、打回重试、模拟故障或**动态改派执行器**（跨泳道迁移）。

