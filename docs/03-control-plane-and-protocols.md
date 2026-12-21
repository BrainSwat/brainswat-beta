# 03. 控制面架构与全链路通信协议规范

> 本文档定义**统一 Broker + MCP 双模控制面**的详细接口契约，覆盖四条通信链路：
> 1. **Claude ↔ Broker（本地 MCP Server 协议）**
> 2. **Event Driver → Claude（过夜/长周期无人值守事件唤醒协议）**
> 3. **Local Worker ↔ Broker（跨 Tailscale 控制面通信协议）**
> 4. **Observer / 未来 Web UI ↔ Broker（预留只读看板 REST & SSE 协议）**


> **与当前实现的对照（2026-12-21 按代码核对）**：本文是最初的目标设计，大部分已实现。下列各点以代码为准：
> - Worker 连接（§4）：Worker 每 3 秒经 HTTP(S) 调用 `/claim` 拉取任务；`/api/v1/worker/stream` 是 SSE（GET），目前 Worker 不使用；没有 WebSocket。
> - MCP 工具（§2）另有 `retry_task`（重试：默认接着上一轮的代码改，`from_base` 才是从任务的起始提交重做）与 `reply_to_operator`（回复 Studio「Brain 对话」；F54 起可带 `propose_run` 在对话里提议开工，见 docs/14 §5）。任务字段名以 [09](09-concepts.md) 为准：`target_agent`（旧名 `target_worker` 已移除）。
> - Studio 与操作员使用 `/api/live/*`（`bswat serve` 提供，本机模式只接受回环地址，其他网络模式每个请求都要操作员令牌）；§5 的只读看板接口已实现，另有节点、配对与诊断接口。
> - Mode B（Event Driver）已实现但默认关闭；无人值守改由 Worker 托管的后台常驻 Brain 承担，见 docs/12。
> - MCP 工具（§2）到 2026-12-21 另有：`get_capacity`（各执行者的额度窗口与能否领任务）、`finish_run`、`remember_note` / `forget_note`（项目笔记，见 [06](06-context-and-memory-protocol.md) 的对照说明）、`get_brain_instructions`（交互式会话取自己的说明）。任务可以带 `explore: true` 与 `base_from_task`（探索任务）。工具的返回默认是精简视图。
> - 只有需要 Brain 做决定的事件才会唤醒它，其余事件在 Broker 里过滤掉；等待本身不消耗 Brain 的调用。
> - 报告（§3）：只读类任务可以另交一份完整报告 `details`（最多 2 万字符），只在取任务报告和打开任务详情时返回。这是「控制面只传摘要」的唯一例外，有上限。
> - 操作员一侧另有本文没有的接口组：对话、定时规则、记忆、文件预览、项目来源与 GitHub 登录、集成、节点升级，都在 `/api/live/*` 下，同一套鉴权。定时规则和偏好只有操作员能写，没有对应的 Brain 工具。
---

## 1. 双模控制面运作机制

Broker 作为远端 PC 的核心状态守护进程，向上同时支撑两种 Claude 驱动模式，二者共享完全一致的 SQLite 状态库与 MCP 工具集：

| 运行模式 | 适用场景 | Claude 驱动方式 | 优势与约束 |
| --- | --- | --- | --- |
| **Mode A：交互会话直连 MCP（个人订阅默认主路径）** | 日常开发、Claude Pro/Max 个人订阅、多波次异步接力 | 用户在远端手动启动 Claude Code CLI 交互会话，挂载本地 `ma-broker` MCP Server；派单后调用 `await_events(timeout_sec=120)` 挂起等待；即便会后退出或触达 5h 窗口限额，本机已认领任务仍继续跑完并持久化至 Broker `SUBMITTED` 队列，下次开会话调用 `get_project_snapshot` 断点续接 | 完全符合个人订阅正常交互形态、零后台异常并发；通过本机快修环 + 批聚合审单 + 可选低风险确定性直合大幅节省订阅配额 |
| **Mode B：Event Driver 自动唤醒（可选扩展，默认关闭）** | 仅限独立 **`ANTHROPIC_API_KEY` 按量计费** 或 Claude Agent SDK 无人值守场景 | **Event Driver** 订阅 Broker 事件流，在去抖聚合后按需拉起无头 `claude -p --allowedTools ...` 执行单轮审查/派单并退出 | **严禁用于个人订阅 OAuth 账号**；无头调用仅作用于独立 API Key 计费或兼容值守审查后端 |

```mermaid
flowchart TD
    Broker["Broker Core\n(SQLite WAL + DAG 调度器 + 租约管理)"]

    subgraph ModeA["Mode A: 常驻交互会话"]
        MCP["Local MCP Server\n(stdio / 127.0.0.1 Streamable HTTP)"]
        ClaudeLive["Claude Code CLI (交互会话)"]
        ClaudeLive <--> MCP
        MCP <--> Broker
    end

    subgraph ModeB["Mode B: 过夜无人值守事件驱动"]
        Driver["Event Driver\n(事件去抖 + 互斥锁 + 紧凑上下文拼装)"]
        ClaudeHeadless["claude -p --mcp-config ... --allowedTools ...\n(按需单轮决策 + 结构化工具调用)"]
        Broker -- "内部事件总线" --> Driver
        Driver -- "生成唤醒提示 + 状态快照" --> ClaudeHeadless
        ClaudeHeadless <--> MCP
    end
```

---

## 2. Claude ↔ Broker：本地 MCP 工具契约

MCP Server 运行于远端 PC（仅绑定 `127.0.0.1` 或由 Claude Code CLI 以 `stdio` 拉起），所有工具调用必须显式携带或默认关联 `project_id`。为防止大文本污染 Claude 上下文，**所有返回结果均严格受控（摘要优先、按需深读）**。

### 2.1 项目与执行器感知类（Read / Discovery）

| MCP Tool 名称 | 核心入参 | 返回摘要 | 职责说明 |
| --- | --- | --- | --- |
| `list_projects` | `status?` | 项目列表（`project_id`, `repo_path`, `integration_branch`, `active_run_id`, `circuit_state`） | 查看当前托管的全部项目及熔断状态 |
| `get_project_snapshot` | `project_id`, `run_id?` | 紧凑项目快照：最新集成 Commit、活跃任务 DAG 摘要、待审查任务列表、预算与熔断计数器 | **Claude 每次被唤醒时首先调用**，以最小 Token 恢复全局态势 |
| `list_workers` | `project_id?`, `include_offline?` | 本机各执行器实时画像（`agent_id`, `executor_type`, `capabilities`, `strengths`, `current_load`, `max_concurrency`, `health`, `last_heartbeat`） | **动态路由依据**：Claude 依据返回的能力与负载自主决定任务派给 `codex` 还是 `agy` |

### 2.2 规划与任务调度类（Plan & Dispatch）

| MCP Tool 名称 | 核心入参 | 返回摘要 | 职责说明 |
| --- | --- | --- | --- |
| `create_or_update_run` | `project_id`, `goal`, `base_branch`（默认 `agent/integration`）, `budget_overrides?` | `run_id`, `base_commit`, `budget_policy` | 创建一次新的无人值守项目迭代 Run |
| `submit_task_dag` | `project_id`, `run_id`, `tasks[]`（符合 [task-spec.schema.json](../src/ma_core/schemas/task-spec.schema.json)） | 已入库 `task_ids[]`、DAG 环路校验结果、立即进入 `QUEUED` 的首批任务 | 一次性批量提交带 `depends_on` 的任务 DAG，由 Claude 为每个节点指定 `target_agent` |
| `dispatch_single_task` | `project_id`, `run_id`, `task_spec` | `task_id`, `status` | 临时追加单任务（如交叉审查任务、集成冒烟测试任务、冲突解决任务） |
| `cancel_task` | `project_id`, `task_id`, `reason` | `cancelled: bool`, `previous_state` | 取消尚未完成或已卡死的任务，通知本机 Worker 终止进程并回收 Worktree |

### 2.3 事件等待与审查验收类（Review & Merge）

| MCP Tool 名称 | 核心入参 | 返回摘要 | 职责说明 |
| --- | --- | --- | --- |
| `await_events` | `project_id`, `after_event_seq`, `timeout_sec`（默认 120，上限 300）, `event_types?`（默认仅可决策事件；`["*"]` 为全部）, `verbose?` | 精简 `events[]`（提交/失败事件附带 `digest`）、`last_event_seq`（已扫描到的最大序号，含被过滤事件）、`timed_out` | 仅供 Mode A 常驻会话低开销等待回调；过滤在 Broker 端等待期间完成，记账事件（created/leased/progress）不会结束等待；超时返回空列表，不报错 |
| `get_task_report` | `project_id`, `task_id`, `attempt_no?` | 符合 [task-report.schema.json](../src/ma_core/schemas/task-report.schema.json) 的结构化报告（含客观测试退出码、变更文件表、Commit SHA、日志尾部与 Artifact 索引） | Claude 审查执行器交付结果的标准入口 |
| `accept_and_merge_task` | `project_id`, `task_id`, `attempt_no`, `review_summary`, `merge_strategy`（`squash` / `merge-no-ff`）, `trigger_post_merge_verify?` | `merged: bool`, `integration_commit`, `conflict_files?` | 由 Broker 执行受控 Git 合并至 `agent/integration`；若无冲突则推进状态为 `ACCEPTED` 并解锁下游 DAG；若冲突则返回冲突文件清单并置为 `MERGE_CONFLICT` |
| `reject_and_requeue_task` | `project_id`, `task_id`, `review_feedback`, `next_target_agent?`, `fresh?` | `new_attempt_no`, `status`（`QUEUED` 或 `FAILED_EXHAUSTED`）, `start`（重排时：下一轮从哪里开始） | 审查未通过时打回重试，支持 Claude **动态改派给另一执行器**（例如 Codex 失败后改派 AGY，或反之） |
| `write_milestone_report` | `project_id`, `run_id`, `title`, `summary_md`, `notify_webhook?` | `report_path`, `notified: bool` | 将阶段战报写入 `.collab/reports/` 并按需触发 Webhook 通知 |
| `trip_circuit_breaker` | `project_id`, `run_id`, `reason`, `severity` | `circuit_state: OPEN` | 当 Claude 主动判断需求有歧义、环境损坏或持续死循环时，主动触发安全熔断暂停并通知用户 |

---

## 3. Event Driver → Claude（可选 API Key 无人值守扩展协议）

> [!NOTE]
> 当远端使用 **Claude Pro/Max 个人订阅** 时，应保持 Event Driver **默认关闭**，完全使用 Mode A 交互式会话配合 `await_events` + 断点续传 + Webhook 通知来驱动协作；本节仅在配置了独立 `ANTHROPIC_API_KEY`（或可插拔 `BrainProvider` 值守后端）时启用。

为了防止独立 API 模式下发生会话中断或并发冲突，**Event Driver** 需实现以下机制：

1. **项目级单写者互斥锁（Per-Project Brain Lock）**：同一 `project_id` 在同一时刻最多只允许 **1 个** Claude 决策进程运行；新的完成事件在锁占用期间缓冲入队，等当前轮次结束后合并成下一批处理。
2. **事件去抖与批聚合（Debounce & Coalescing）**：例如 Codex 和 AGY 在 5 秒内先后完成两个任务时，Event Driver 等待一个短暂窗口（默认 `5s`，熔断/高优错误 `0s` 立即触发），将两个 `task.completed` 事件打包在一次 `claude -p` 调用中统一审查与调度，显著节省 Token。
3. **无状态快照优先 + 可选短周期 Resume**：
   - **默认推荐（Fresh Wake-up）**：每次唤醒均启动干净的 `claude -p` 进程，通过固定系统指令（[BRAIN.md](../src/ma_worker/templates/BRAIN.md) 与拓扑块的 Brain Duties）+ 本轮触发事件列表 + 紧凑 JSON 状态指针驱动，要求 Claude 首先调用 `get_project_snapshot` 和 `get_task_report`，读取远端本地 Git Diff 后通过 MCP 执行验收/派单动作，完成后干净退出。这样**彻底根治长对话上下文膨胀与遗忘**。
   - **短期上下文延续**：仅在连续多轮紧密设计讨论期间可选传入 `--resume <session_id>`，一旦上下文 Token 超过阈值（如 60% 窗口）强制轮转新会话，记忆沉淀至仓库 `.collab/` 文档。
4. **结构化决策退出检查**：每次 `claude -p` 退出后，Event Driver 校验其是否产生有效状态推进（调用了至少一个写状态 MCP 工具或明确返回 `NOOP_WAIT`）。若 `claude -p` 异常退出（非零退出码 / 超时 / 未做任何有效动作），按指数退避重试（最多 3 次），超限则触发熔断告警。
5. **可配置轮次预算**：每次唤醒设定 `--max-turns`（例如 25 轮）和墙钟超时（例如 10 分钟），防止单次审查死循环。
6. **合规鉴权与最小工具白名单**：
   - Mode B 后台事件驱动自动唤醒模式面向标准 **`ANTHROPIC_API_KEY`（按量计费 API）** 或 Claude Agent SDK；
   - 拉起 `claude -p` 时显式通过 `--allowedTools` 严格限定仅放行 `mcp__ma-broker__*` 调度工具及只读 Git 检索工具（`Bash(git status*)`、`Bash(git diff*)`、`Bash(git log*)`、`Read`、`Grep`、`Glob`），禁止使用全局放权参数。

---

## 4. Local Worker ↔ Broker：跨 Tailscale 控制面通信协议

本机 Windows Worker 通过 Tailscale 私网 IP（`https://100.x.y.1:8443`）**纯出站**连接远端 Broker。采用 **WebSocket 双向长连接优先 + HTTPS 轮询自动降级**，确保断网/休眠后自动无缝恢复。

### 4.1 鉴权与公共请求头

```http
Authorization: Bearer <worker_secret_token>
X-MA-Worker-Node: win-local-01
X-MA-Protocol-Version: 1.0
X-MA-Timestamp: 1796175000
X-MA-Signature: hmac-sha256=<hex_digest>
X-MA-Idempotency-Key: <uuid_v4>
```

### 4.2 Worker 控制面核心端点（REST + WebSocket）

| 通道/方法 | 路径 | 方向 | 说明 |
| --- | --- | --- | --- |
| `POST` | `/api/v1/worker/register` | Worker → Broker | 启动或重连时注册本机节点与下挂执行器能力画像（`codex`, `agy` 列表，符合 [worker-profile.schema.json](../src/ma_core/schemas/worker-profile.schema.json)），并上报本机尚存的未清理 Worktree 清单用于崩溃对账 |
| `WSS` | `/api/v1/worker/stream` | 双向长连接 | 实时推送任务分配通知（`task.assigned`）、取消指令（`task.cancel`）、配置刷新；Worker 上报心跳与阶段进度流（`task.progress`） |
| `POST` | `/api/v1/worker/claim` | Worker → Broker | 主动拉取匹配本机空闲执行器的 `QUEUED` 任务（支持按 `executor_ids[]` 与空闲并发槽位批量认领），返回完整 `TaskSpec` + `lease_id` + `lease_ttl_sec` + Git 拉取凭据 |
| `POST` | `/api/v1/worker/tasks/{task_id}/heartbeat` | Worker → Broker | 周期续约（建议间隔 `lease_ttl_sec / 4`，如每 20s），附带当前阶段（`PREPARING_WORKTREE` / `EXECUTING_AGENT` / `VERIFYING` / `PUSHING`）与最新一行摘要 |
| `POST` | `/api/v1/worker/tasks/{task_id}/report` | Worker → Broker | 提交符合 [task-report.schema.json](../src/ma_core/schemas/task-report.schema.json) 的最终验收报告（含 `idempotency_key` 保证幂等），Broker 校验对应分支与 Commit 已到达内网裸仓后再接受完成状态 |
| `POST` | `/api/v1/worker/tasks/{task_id}/artifacts` | Worker → Broker | 可选上传小型证据附件（如 AGY Browser E2E 关键截图、测试 JUnit XML、错误日志尾段，单文件上限如 5MB），用于审计与未来 Web 看板展示 |

### 4.3 断网、休眠与重启恢复协议（Crash Recovery）

1. **Worker 短暂断网（< `lease_ttl_sec`，默认 120s）**：本机执行器继续在 Worktree 内执行，Worker 本地队列缓存心跳/报告；网络恢复后立即重发带同一 `idempotency_key` 的续约或报告。
2. **Worker 长时间掉线或 Windows 休眠/重启（> `lease_ttl_sec`）**：
   - Broker 判定租约过期，自动将该 `attempt` 标记为 `LEASE_EXPIRED`；
   - 若该任务未达重试上限，重新入队（或通知 Claude 决定是否重派）；
   - 当本机重启恢复并重新调用 `/register` 上报残留 Worktree 列表时，Broker 对比最新租约归属：若旧租约已失效，指示 Worker **立即终止残留进程并清理失效 Worktree**，杜绝“僵尸执行器”晚点推脏分支（且服务端拒绝任何已失效 `lease_id` 对应分支的 Report 提交）。

---

## 5. 预留只读看板 API 协议（Read-Only Observability API）

为满足“当前不阻塞于前端开发，未来随时可接轻量 Web 控制台或 CLI TUI”的目标，Broker 在同一内网端口预留只读端点（使用独立的只读 Token 鉴权）：

| 方法 | 路径 | 返回内容 |
| --- | --- | --- |
| `GET` | `/api/v1/dashboard/projects` | 全部项目摘要、当前 Run 状态、熔断状态与活跃任务数 |
| `GET` | `/api/v1/dashboard/projects/{project_id}/dag` | 指定项目当前 Run 的完整 DAG 节点、依赖边、状态、耗时与负责执行器 |
| `GET` | `/api/v1/dashboard/tasks/{task_id}` | 任务说明书摘要、历次 Attempt 历史、客观验证结果与 Diff 统计 |
| `GET` | `/api/v1/dashboard/tasks/{task_id}/logs/stream` | SSE（Server-Sent Events）实时流式输出某任务执行器的脱敏进度与日志尾部 |
| `GET` | `/api/v1/dashboard/events/stream` | SSE 全局/按项目过滤的结构化审计事件流（支持 `Last-Event-ID` 断点续传） |
| `GET` | `/api/v1/dashboard/workers` | 本机各执行器健康状态、实时并发占用与近 24h 成功率统计 |
