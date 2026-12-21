# 05. 统一执行器适配层规范（Executor Adapter Specification）

> 本规范定义本机 Windows Worker Daemon 与具体 AI 执行器（Codex / AGY 等）之间的**统一 Runner 抽象接口**。通过适配器解耦，系统上层（远端 Claude、Broker、Worktree 调度、验收 Harness）完全不感知底层究竟调用的是 CLI 还是 SDK，同时把每个执行器的真实能力画像上报给 Claude，支撑 Claude 自主做动态任务路由。


> **与当前实现的对照（2026-12-21 按代码核对）**：本文是最初的目标设计，大部分已实现。下列各点以代码为准：
> - 已实现的适配器：`codex`（`codex exec`）、`agy`（`agy` CLI 或 `google-antigravity` SDK）、`claude_code`（`claude -p`）、`custom`（命令模板接入任意 CLI）、`mock`。`CodexMcpAdapter` 未实现。
> - 返工轮（`send_followup`）续接第一轮的会话；拿不到会话 ID 时重发完整任务。
> - 执行者的拓扑说明写进各 CLI 读取的说明文件（Codex `AGENTS.md`、AGY `GEMINI.md`、Claude `CLAUDE.local.md`）；Brain 的说明随会话下发，见 [07 §5](07-visual-topology-studio.md)。
> - 另有 `acp` 适配器：经 Agent Client Protocol 接入 OpenCode 等 Agent（只用 OpenCode 的真实会话验证过；DeepSeek Harness 能被自动发现）。ACP 执行者不跑任务就能列出可选模型。接法见 [接入 ACP Agent](zh/guides/acp-agents.md)。
> - 真实执行器的适配器（Codex、AGY、Claude Code、ACP）回报用量（token、轮数，有的带费用），Studio 汇总显示；Codex 的额度不调模型就能读到。
> - 任务可以带强度：执行者卡片上的强度是上限，开关打开时 Brain 可以给简单任务降低强度，返工回到卡片的强度；模型不变。适配器按这次任务解析出的强度启动 CLI，一个适配器可以同时跑几个任务。
> - 环境工具（`ma-env`）随任务接入执行者（AGY 只能全局登记）：执行命令、传文件、取环境锁都在这个工具进程里，见 [环境](zh/guides/environments.md)。
---

## 1. 统一 Runner 抽象接口（语言无关契约）

无论用何种语言实现 Local Worker，每个具体执行器后端都必须实现以下 6 个标准方法：

```text
interface ExecutorAdapter:
    # 1. 启动与周期健康探针：检测底层 CLI/SDK/服务可用性、登录态与并发容量
    probe() -> WorkerCapabilityProfile

    # 2. 启动一次隔离任务执行（必须非阻塞返回 execution_handle，严格锁定在 worktree_path 内）
    start(invocation: ExecutionInvocation) -> ExecutionHandle

    # 3. 持续消费执行过程中的进度事件与脱敏日志流（驱动 Worker 上报心跳与看板流）
    stream_events(handle: ExecutionHandle) -> AsyncStream<ExecutionEvent>

    # 4. 注入局部修复轮次（Intra-Attempt Fast Loop：验收命令失败时回喂报错，复用同一上下文或续跑）
    send_followup(handle: ExecutionHandle, feedback_prompt: string) -> ExecutionHandle

    # 5. 强制中止：超时、任务被 Claude 取消或租约失效时，干净回收整个子进程树
    cancel(handle: ExecutionHandle, reason: string) -> CancelResult

    # 6. 采集执行器侧的结构化总结（不取代 Verification Harness 的客观测试结果）
    collect_summary(handle: ExecutionHandle) -> ExecutorOutputSummary
```

### 1.1 标准输入契约（`ExecutionInvocation`）

Worker 在调用 `adapter.start()` 前，先将 `TaskSpec` 渲染成面向执行器的标准上下文目录，再把以下字段交给 Adapter：

| 字段 | 说明 |
| --- | --- |
| `task_id` / `attempt_no` / `lease_id` | 全局追踪与幂等标识 |
| `worktree_path` | 独占工作目录（如 `C:\ma\wt\p1-t001-a1`），**Adapter 必须把子进程 `cwd` 与文件沙箱绑定在此目录** |
| `prompt_file` | 渲染好的完整任务指令文件（含角色规范 + Context Pack + 验收标准），避免 Windows 命令行参数长度超限 |
| `output_summary_path` | 约定执行器把结构化自述摘要写入的 JSON 文件路径（位于 `C:\ma\artifacts\<project>\<task>\executor-summary.json`，**在 Worktree 之外**） |
| `allowed_paths` / `forbidden_paths` | 路径写边界提示（同时由 Worker 提交前硬校验兜底） |
| `timeout_sec` | 单次调用硬超时（Windows 上需使用 Job Object 确保超时后杀掉完整子进程树） |
| `sandbox_mode` | `workspace-write`（常规编码任务）/ `read-only`（纯调研、审查、验证任务） |

---

## 2. 能力画像模型（支撑 Claude 动态路由）

由于“具体任务派给 Codex 还是 AGY”**完全由远端 Claude 自主决策**，本机 Worker 启动时调用各 Adapter 的 `probe()`，向远端 Broker 注册标准化的 [worker-profile.schema.json](../src/ma_core/schemas/worker-profile.schema.json)。

建议默认暴露给 Claude 的能力维度：

| 维度字段 | Codex 示例画像 | AGY 示例画像 | Claude 路由参考用途 |
| --- | --- | --- | --- |
| `agent_id` | `local-codex-1` | `local-agy-1` | Claude 在 `TaskSpec.target_agent` 中显式指定 |
| `executor_type` | `codex` | `agy` | 标识执行器家族 |
| `adapter_mode` | `cli_exec` / `mcp_server` | `cli_exec` / `python_sdk` | 让 Claude 了解当前接入形态与延迟特性 |
| `capabilities[]` | `["code_edit", "refactor", "unit_test", "static_review", "shell_exec"]` | `["code_edit", "frontend_ui", "browser_e2e", "multimodal_inspect", "mcp_tools", "research"]` | 供 Claude 按任务需求匹配硬能力（例如需要浏览器截图验收时必选含 `browser_e2e` 的执行器） |
| `strengths_hint` | 擅长后端逻辑、深度重构、算法实现、严格单测与静态代码审查 | 擅长全栈/UI 实现、浏览器端到端交互验证、多步骤工具集成与图文 Artifact 报告 | 作为自然语言建议供 Claude 综合权衡，不构成硬性路由约束 |
| `max_concurrency` | `1` 或 `2` | `1` 或 `2` | 避免同执行器过度争抢本机 CPU/内存与 API 限流 |
| `current_load` | `0 / 1`（动态上报） | `1 / 1`（动态上报） | Claude 可结合队列繁忙度灵活并行拆单 |
| `health` | `READY` / `DEGRADED` / `OFFLINE` | `READY` / `DEGRADED` / `OFFLINE` | 某一方掉线或限流时，Claude 可自动把兼容任务改派给另一方 |

---

## 3. 各执行器适配器接入规格

```mermaid
flowchart LR
    Worker["Local Worker Daemon"] --> Interface["ExecutorAdapter 统一接口"]

    Interface --> A1["CodexCliAdapter\n(推荐主路径: codex exec --json)"]
    Interface --> A2["CodexMcpAdapter\n(备选: codex mcp-server)"]
    Interface --> A3["AgyCliOrSdkAdapter\n(推荐主路径: agy CLI / google-antigravity SDK)"]
    Interface --> A5["MockAdapter\n(零成本联调与状态机压测)"]
```

### 3.1 Codex 适配器

#### 主推方案：`CodexCliAdapter`（无头非交互模式）
- **调用机制**：以子进程运行 `codex exec`（开启结构化 JSON 事件流输出、指定工作目录 `-C <worktree_path>`、沙箱策略 `--sandbox workspace-write` 或 `read-only`、并通过 stdin 传入 `prompt_file` 内容以绕开 Windows 命令行字符上限）。
- **结构化结果采集**：解析 JSONL 事件流提取进度与 token 消耗；要求 Codex 在结束前按 [AGENTS.md](../src/ma_worker/templates/AGENTS.md) 规范写出 `output_summary_path` JSON 摘要（若未写，Adapter 从最终 Assistant 消息兜底提取）。
- **局部续跑**：利用 Codex 会话恢复参数（或带着前次 Verification 失败日志重新发起短上下文修复指令）实现 `send_followup`。
- **进程治理（Windows 关键点）**：把子进程挂载到 Windows Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`），防止取消或超时后残留子构建进程锁死 Worktree 目录。

#### 备选方案：`CodexMcpAdapter`
- 若环境更适合通过 MCP 协议驱动，可将 `codex mcp-server` 作为本地受控子进程由 Worker 通过 stdio MCP 调用，优点是工具调用语义更规整，但仍需由 Worker 外层控制 Worktree 隔离与超时终止。

---

### 3.2 AGY（Antigravity）适配器

AGY 只通过官方 **CLI (`agy`)** 或 **Python SDK (`google-antigravity`)** 的无头模式接入（**严禁模拟键鼠点击、驱动桌面应用的本地接口或复用其 CSRF 令牌**）。

#### `AgyCliOrSdkAdapter`
- **适用场景**：追求最高稳定性、可精确控制并发、流式采集思考与工具事件、不依赖桌面窗口常驻。
- **接入方式**：
  - **Antigravity Python SDK**（`google-antigravity`）：通过官方异步 `Agent(LocalAgentConfig(capabilities=...))` 直接在目标 Worktree 上下文内创建隔离 Agent 实例，原生流式订阅 `response` / `response.thoughts` / `response.tool_calls`，直接映射为 Worker 的 `ExecutionEvent` 心跳流，并且具备干净的异步取消能力。
  - **Antigravity CLI（`agy`）**：若环境安装了 `agy` 非交互模式，同样可以标准子进程 + Job Object 托管。
- **优势**：完全无头化、可精确隔离 Worktree 与权限策略、崩溃恢复极其干净。

> 曾有的 AGY Desktop 桥接（`AgyDesktopAdapter`，经桌面应用本地 `ConversationService` 与 CSRF 令牌驱动）不是官方接口，可能违反服务条款，已于 2026-12-04 删除（ROADMAP H3）。配置中残留的 `adapter_mode = "desktop_api"` 会被 Broker 与 Worker 直接拒绝。

---

### 3.3 测试与演练适配器：`MockAdapter`

在正式接入真实付费 Token 的 Codex / AGY 之前，**必须先实现 `MockAdapter`** 并跑通全链路闭环测试：
- 支持按任务标签模拟：正常改文件并过测试、首次测试失败但局部修复成功、持续失败触发熔断、人为制造合并冲突、模拟执行超时与断网重连；
- 让整套跨 Tailscale 组网、Git Worktree 隔离、Broker 状态机、MCP 调度、Event Driver 唤醒 `claude -p` 与 Webhook 告警在 **0 Token 消耗**下完成 100% 回归验证。

---

## 4. 环境落地前自检清单（Capability Discovery）

当你后续进入编码落地阶段时，先在本机 Windows 上执行以下检查以决定首选开启哪些 Adapter：

1. **Codex 检查**：验证 `codex --version` 及 `codex exec` 在本机 Windows（或 WSL）下的登录态与非交互退出码表现。
2. **AGY 检查**：验证本机已安装 `google-antigravity` SDK 或 `agy` CLI 并已登录。
3. **验证工具链检查**：确认目标项目所需的构建与测试命令（如 `pytest`、`npm test`、`cargo test` 等）均可在非交互 PowerShell 子进程中干净运行并正确返回非零失败退出码。
