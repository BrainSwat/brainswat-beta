# 01. 系统总体架构设计（Architecture Overview）

> 本文档定义**远端 Claude Code CLI（总设计师与调度大脑）**与**本机 Windows Codex / AGY（多执行器与本地构建验证节点）**之间的全自动无人值守多 Agent 协作架构。整套方案保持**实现语言无关**，以清晰边界、强契约协议和可验证门禁为核心设计原则。


> **与当前实现的对照（2026-12-21 按代码核对）**：本文是最初的目标设计，大部分已实现。下列各点以代码为准：
> - 部署：通常是一台 Linux / WSL 机器上的一个 `bswat serve` 进程（Broker + Studio + Git 网关 + 内置 Worker；`ma serve` 留作别名），其他机器用配对码作为节点加入。两台机器经 Tailscale 协作已实测，Windows 上的 Worker 在一台全新机器上从零验收过（2026-12-19）。服务端只在 Linux / WSL 上运行过，macOS 没有测过。用法见 [README](../README.zh.md) 与 [快速上手](zh/quickstart.md)。
> - Brain 不限于「远端 Claude」：任何 MCP 客户端都可担任（§4.1）。日常使用的是 Claude Code；Codex 试用过，还没有完整验收；AGY 当 Brain 没有跑过。无人值守时 Brain 由 Worker 按需逐轮唤起（托管），空闲时不运行。Studio 操作员也可以不经 Brain 直接派发与验收。
> - 合并由 Broker 执行（`accept_and_merge_task`），Brain 不直接推送集成分支；Git 网关在服务端拒绝写 `main` 与集成分支。下方时序图已按现行工具名更新。
> - 本文没有的部分：对话式运行中心、Studio 的运行与搭建两种模式、Brain 的职责与自主档位，用法见 [快速上手](zh/quickstart.md) 和 [Brain 和自主档位](zh/guides/brain-and-autonomy.md)。项目的代码来源与「交付 ↑ / 同步 ↓」见 [02](02-network-and-git-topology.md) 的对照说明；记忆见 [06](06-context-and-memory-protocol.md) 的对照说明；定时规则、探索任务、环境、文件预览、连接 GitHub 见 `docs/zh/guides/` 下的各篇指南。
---

## 1. 设计目标与已确认约束

| 维度 | 设计决策 | 架构含义 |
| --- | --- | --- |
| **角色分工** | 远端 Claude 负责方案设计、思考、拆解、动态调度与终审合并；本机 Codex & AGY 负责任务执行、构建验证与结构化反馈 | 系统层**不写死** Codex/AGY 的静态任务路由，仅向 Claude 暴露执行器能力画像与实时负载，由 Claude 动态决策 |
| **自动化等级** | 全自动无人值守闭环 | 必须具备程序化派发/回收链路、独立于 Agent 文本自述的硬验证门禁、自动冲突处理、重试预算与熔断器 |
| **跨互联网组网** | Tailscale 纯内网分流模式（Split-Tunnel） | 禁用 Exit Node 且 `--accept-dns=false`，仅接管 `100.64.0.0/10` 私网流量，完整保留宿主机原有公网路由与 DNS；叠加 ACL 与应用层鉴权 |
| **运行环境** | 远端为 Windows / macOS；本机为 Windows；构建与测试优先在本机执行 | 编排器与 Git 同步方案必须 **100% 跨平台**，验证 Harness 默认在本机隔离 Worktree 内执行 |
| **代码同步机制** | 双端完整 Git 克隆 + Tailscale 内网 Git Remote 同步 | 两端均享本地磁盘级读写/检索性能，本机通过 `git worktree` 支持 Codex 与 AGY 真并发无锁隔离 |
| **控制面形态** | 统一 Broker + MCP 双模架构（个人订阅默认 Mode A） | 默认通过人类启动的交互式 Claude 会话挂载本地 MCP + `await_events` 长等待 + Broker 状态断点续传，适配个人订阅限额并省配额；`Event Driver`（`claude -p`）作为默认关闭的可选插件，仅在配置独立 `ANTHROPIC_API_KEY` 时启用 |
| **本机执行接口** | 统一 Runner 适配层（Executor Adapter） | 屏蔽 Codex CLI/MCP、AGY CLI/SDK 差异，支持按本机能力渐进接入与 Mock 端到端测试 |
| **安全与合并策略** | 保护 `main`，全自动合并至专属集成分支（如 `agent/integration`） | 禁止 Agent 直接操作或强推 `main`，单任务超限或连续异常立即熔断暂停并保留现场 |
| **项目粒度** | 原生多项目隔离（`project_id` 一等公民） | 所有 API、数据库表、Git 分支、Worktree 路径与熔断预算均按 `project_id` 隔离 |
| **可观测性与告警** | 审计事件流 + Markdown 战报 + 可插拔 Webhook + 只读看板 API | 过夜任务收官或熔断主动推送通知，预留未来接入 Web 控制台的标准只读接口 |

---

## 2. 逻辑拓扑与双端组件边界

整套系统按**控制面（Control Plane）**、**数据/代码面（Code & Memory Plane）**与**执行面（Execution Plane）**三层解耦，部署在两台通过 Tailscale 私网互联的 PC 上：

```mermaid
flowchart LR
    subgraph RemotePC["远端 PC (Windows / macOS) - 控制面与大脑"]
        User["用户入口 / 目标下达"]
        Claude["Claude Code CLI\n(规划 / 动态路由 / Diff 审查 / 决策)"]
        EventDriver["Event Driver\n(事件去抖 + 唤醒 claude -p)"]
        MCP["Local MCP Server\n(stdio / Streamable HTTP)"]
        Broker["Orchestrator Broker\n(状态机 / DAG / 租约 / 熔断 / 通知)"]
        DB[("SQLite 状态库\n+ JSONL 审计流")]
        GitBare[("Tailscale 内网 Git 服务端\n(按 project_id 隔离 Bare Repo)")]
        RemoteClone["远端本地 Git 克隆\n(Claude 原生 Read/Grep/Diff/Merge)"]
        Notifier["Webhook 告警器\n(飞书/钉钉/企微/TG)"]

        User --> Claude
        User --> Broker
        Claude <--> MCP
        MCP <--> Broker
        Broker <--> DB
        Broker --> EventDriver
        EventDriver -- "按需唤醒 claude -p" --> Claude
        Broker --> Notifier
        Claude <--> RemoteClone
        RemoteClone <--> GitBare
    end

    subgraph Tailscale["Tailscale 私有 Mesh (100.64.0.0/10 仅内网分流)"]
        TSChannel["WireGuard 加密通道\n(无 Exit Node / --accept-dns=false)"]
    end

    subgraph LocalPC["本机 PC (Windows) - 执行面与构建验证"]
        Worker["Local Worker Daemon\n(心跳 / 认领 / Worktree 调度 / 门禁 Harness)"]
        LocalClone["本机基础 Git 克隆\n(Bare/Mirror 缓存)"]
        WT1["Git Worktree A\n(agent/proj/t-001/codex)"]
        WT2["Git Worktree B\n(agent/proj/t-002/agy)"]
        AdapterLayer["Executor Adapter 适配层"]
        Codex["Codex Runner\n(CLI / MCP)"]
        AGY["AGY Runner\n(CLI / SDK)"]
        Harness["Verification Harness\n(Build / Lint / Test / E2E)"]

        Worker <--> AdapterLayer
        AdapterLayer <--> Codex
        AdapterLayer <--> AGY
        Worker --> LocalClone
        LocalClone --> WT1
        LocalClone --> WT2
        Codex <--> WT1
        AGY <--> WT2
        Worker --> Harness
        Harness --> WT1
        Harness --> WT2
    end

    Worker <== "WSS / HTTPS 出站\n(Bearer Token / HMAC)" ==> TSChannel
    TSChannel <== "Broker Worker API" ==> Broker
    LocalClone <== "Git Smart HTTP / SSH" ==> TSChannel
    TSChannel <== "Git Push / Fetch" ==> GitBare
```

### 2.1 为什么将 Broker 与 Git Bare Repo 放在远端 PC？

1. **大脑与状态机零网络抖动**：Claude Code CLI 在远端本机通过 `localhost` 访问 MCP Server 与本地 Git 克隆，即使跨网链路短暂抖动，状态机决策、Diff 审查和 `event-driven` 唤醒 `claude -p` 都完全不受影响。
2. **本机只做纯出站连接，更安全且抗休眠**：本机 Windows Worker 主动向远端 Broker 建立出站长连接（WSS + HTTPS 轮询降级），无需在本机常驻对外监听端口；若本机重启或休眠恢复，Worker 重连后自动重新上报能力与存量 Worktree 状态，Broker 依据租约机制无缝续跑或重新调度。
3. **远端无重负载构建压力**：所有高 CPU/内存消耗的编译、依赖安装、单元测试和浏览器 E2E 均在本机独立 Worktree 内完成，远端 PC 仅运行轻量的 Broker、Git 裸仓与 Claude CLI。

---

## 3. 端到端全自动闭环流程（Sequence）

下面展示一个典型需求从下达、并行执行、本机硬验证到 Claude 审查并自动合并入 `agent/integration` 的完整生命周期：

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant C as 远端 Claude Code CLI
    participant B as 远端 Broker (含 MCP & Event Driver)
    participant G as 内网 Git 裸仓
    participant W as 本机 Worker Daemon
    participant E as Executor (Codex / AGY)

    U->>C: 下达项目目标 / 需求简报
    C->>B: MCP: get_project_snapshot & list_workers
    B-->>C: 返回项目状态 + Codex/AGY 能力画像与实时负载
    C->>C: 架构设计，生成 .collab/ARCHITECTURE.md 与任务 DAG
    C->>C: （可选）设计文档作为任务交执行者写入，走同一流水线
    C->>B: MCP: submit_task_dag (含各自 target_agent、验收命令与约束)
    B->>B: 持久化 DAG，将无前置依赖任务置为 QUEUED

    par 并行认领（例如 Task-1→Codex，Task-2→AGY）
        W->>B: 长连接拉取可执行任务（按 agent_id 匹配）
        B-->>W: 分配 Task + 租约 lease_id + base_commit
        W->>G: git fetch 并基于 base_commit 创建独立 Worktree 与任务分支
        W->>E: Adapter.start(task_spec, worktree_path)
        loop 执行中定期心跳
            W->>B: 上报 heartbeat + 阶段进度摘要
        end
        E-->>W: 执行完成（代码改动留在 Worktree）
        W->>W: Verification Harness 独立运行验收命令（Build/Test/Lint）
        W->>G: 提交变更并推送分支 agent/<proj>/<task>/<worker>
        W->>B: 上报结构化 TaskReport（commit_sha、exit_code、diff 统计、摘要）
    end

    B->>B: 记录事件 task.completed，触发 Event Driver（或唤醒阻塞中的 MCP）
    B->>C: 唤醒 Claude（MCP 返回事件 / 事件驱动器触发 claude -p）
    C->>G: 在远端克隆 git fetch 任务分支并审查 git diff + TaskReport
    alt 验收通过
        C->>B: MCP: accept_and_merge_task (Broker 合并入 agent/integration；可选合并后验收)
        B->>B: 解锁下游 DAG 依赖任务，继续下一波派发
    else 验收不通过 / 需要交叉审查
        C->>B: MCP: reject_and_requeue_task (附审查意见，或改派另一执行器)
    else 合并冲突
        C->>B: MCP: reject_and_requeue_task (执行者在最新集成提交上合并并解决冲突)
    end

    opt 里程碑完成或触发熔断
        B->>U: 通过 Webhook 推送结构化战报 / 熔断告警
    end
```

---

## 4. 核心架构不变量（Architectural Invariants）

无论未来用何种语言实现，任何模块都不得违背以下 7 条不变量：

1. **单一状态真相源（Single Source of Operational Truth）**：所有运行态（任务状态、重试次数、租约归属、熔断计数）以 Broker 的事务型持久化存储（SQLite WAL）为准；仓库 `.collab/` 目录仅存放面向人类与 Agent 的版本化设计文档、任务说明书和阶段复盘报告。
2. **禁止裸信 Agent 文本自述（Machine-Verified Gates）**：执行器声称“测试已通过”不具备验收效力；所有验收命令必须由 **Local Worker 的 Verification Harness** 在目标 Worktree 内直接以子进程执行，记录真实退出码、耗时与输出尾部，写入 `TaskReport.verification_results`。
3. **`main` 分支绝对隔离**：系统内所有自动合并、Rebase、回滚操作仅允许作用于 `agent/integration`（或项目配置指定的受控集成分支）及 `agent/*` 临时任务分支，严禁任何 Agent 或自动化脚本向 `main`/`master` 写入或 force-push。
4. **控制面与数据面分离（Control vs. Artifact Separation）**：Broker API 和 MCP 载荷中严禁传输大段代码全文或完整构建日志；代码通过 Git 传输，长日志存为本地/受控 Artifact 文件，协议消息仅传摘要、路径、Commit SHA 和统计指标，保护 Claude 上下文窗口。
5. **所有派发与上报必须幂等（Idempotency Everywhere）**：断网重连、Worker 重启或 Event Driver 重复唤醒时，通过 `task_id + attempt_no + idempotency_key` 保证不会重复创建分支、重复提交报告或重复合并同一 Commit。
6. **强制租约与心跳回收（Leased Execution）**：本机 Worker 领取任务后只拥有有限时长租约（如 120s），需周期续约（每 20s 心跳）；本机掉线、休眠或执行器卡死超过租约/超时阈值，Broker 自动回收任务并按重试策略处置。
7. **失败有界（Bounded Autonomy）**：每个任务有 `max_retries` 和 `timeout_sec`，每个项目运行周期有 `max_consecutive_failures`、`max_total_attempts` 和最大运行时长上限；任一边界触及即自动打开熔断器，进入安全暂停态并通知人工。

### 4.1 Brain 是角色，不是位置

> 2026-12-04 确定。已实现（F6a）：每个 Brain 有 `brain_id` 与自己的令牌，派发权限来自画布连线，事件记为该 `brain_id`。未实现（F6b）：Brain 自身改动走流水线与自批准开关，见 [ROADMAP](ROADMAP.md)。

Brain 是**持有某个项目编排权的 Agent 身份**。任何能作为 MCP 客户端、并能经 HTTP 访问 Broker 的 Agent（Claude Code、Codex、AGY、Cursor……）都可以担任，不要求与 Broker 同机。`ma_brain.mcp_server` 只是把 MCP 调用转成 Brain RPC（`/api/v1/brain/*`）的薄层。

| 维度 | 定义 |
| --- | --- |
| 编排能力 | 即 MCP 工具集：建 Run、派发、等待事件、读报告、验收合并、打回、取消、熔断 |
| 身份与凭据 | 每个 Brain 有 `brain_id` 与限定范围的凭据（可编排的项目、可派发的执行器），不借用操作员令牌；事件中的执行者记为该 `brain_id` |
| 派发权限 | 由画布上 Brain→Agent 连线决定，经策略下发到 Broker 强制执行；新 Brain 默认无派发权限 |
| 代码权限 | 与角色无关，只由 Agent→目录连线决定（无 / 只读 / Worktree 读写），与执行器相同 |
| 伴生配置 | `allow_self_edit`：允许 Brain 用其目录连线的写权限给自己产生改动；`allow_self_approve`：允许 Brain 批准自己产生的改动。两者默认关闭，存于 Broker，仅操作员可改（Brain 不能经 MCP 修改），改动入审计 |
| 自身改动 | 走与执行器相同的流水线：隔离 Worktree → Worker 验收 → 合并到集成分支；不直接写受保护分支。未开启 `allow_self_approve` 时须由操作员或另一个 Brain 批准；开启时也只跳过“另一方审查”，不跳过机器验收（不变量 2），并在事件中标明自批准 |
| 归属 | 当前：一个 Run 只有一个负责 Brain；其他 Brain 只读，交接须显式操作。多 Brain 协作留作未来实现（ROADMAP F9） |
| 在线状态 | 按活动判断（最近调用或正在等待事件），不维持常驻连接 |
| 暂不实现 | 嵌套编排：执行器在任务执行过程中再派发子任务。执行中的执行器通常也无网络（如 Codex 沙箱禁止建立 socket）。留作未来实现（ROADMAP F10） |

建议用法：Brain 自己动手适合小改动；较大改动派给执行器。Brain 的上下文随会话累积，每轮等待与审查都要重读，执行器的上下文随任务结束丢弃，因而同样的改动由执行器完成更省 token。

---

## 5. 文档导航

- 下一篇：[02-network-and-git-topology.md](02-network-and-git-topology.md) — Tailscale Split-Tunnel 私网隔离配置清单、ACL、跨 Windows/macOS 内网 Git 同步与 Worktree 隔离细节。
- 控制面与协议：[03-control-plane-and-protocols.md](03-control-plane-and-protocols.md) — Broker+MCP 双模契约、Worker API、事件唤醒策略与只读看板接口。
- 状态机与熔断：[04-state-machine-and-guardrails.md](04-state-machine-and-guardrails.md) — 状态流转图、DAG 调度、合并冲突处理、安全护栏与告警机制。
- 执行器适配层：[05-executor-adapter-spec.md](05-executor-adapter-spec.md) — 统一 Runner 接口、能力画像、Codex 与 AGY（CLI/SDK）接入方案。
- 共享上下文协议：[06-context-and-memory-protocol.md](06-context-and-memory-protocol.md) — `.collab/` 目录规范、Context Pack 裁剪与结构化反馈约定。
