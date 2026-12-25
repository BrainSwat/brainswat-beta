# 04. 状态机、自动验收合并与无人值守熔断规范

> **这是早期的设计文档，留作背景。** 现在的结构见 [architecture.md](architecture.md)（英文）；与代码不一致的地方以代码为准。

> 本文档定义多项目编排引擎的核心状态机、DAG 调度与冲突自愈流程、两级硬验收门禁、防失控安全护栏，以及审计事件与可插拔 Webhook 告警规范。

> 下文与现在的实现不同的地方：
>
> - 任务实际的状态是：`AWAITING_APPROVAL`（等操作员批准）、`BLOCKED_DEPS`、`QUEUED`、`LEASED`、`RUNNING`、`IN_REVIEW`、`MERGE_VERIFYING`、`MERGE_CONFLICT`、`NEEDS_DECISION`，以及四个终态 `ACCEPTED`、`CANCELLED`、`DROPPED`（废弃，不合入、不解锁下游）、`FAILED_EXHAUSTED`。§1 图里的其余状态没有单独实现；执行中到了哪一步记在租约的 `stage` 上。
> - 批次的状态：进行中有 `PLANNING`、`ACTIVE`、`VERIFYING`（收尾检查）、`PAUSED_CIRCUIT_OPEN`、`PAUSED_ENVIRONMENT`（节点连续环境失败时暂停）；结束有 `COMPLETED`、`ABORTED`。`DRAINING` 未实现。
> - 自主档位（建议 / 半自动 / 全自动）决定派发与验收是否需要人，见 [Brain 和自主档位](zh/guides/brain-and-autonomy.md)。
> - 探索任务验收通过后是 `ACCEPTED` 但不合入：判断「已合入」要看有没有合并提交，不能只看状态。
> - 任务要的权限超过上限时留在队列里等操作员允许，不算失败，也不算卡住；等环境锁也不算卡住。
> - 托管 Brain 的一轮因为额度用完而结束不算失败，等到重置时间再试，次数有上限。
> - 只读类任务验收失败直接结束，不原样重试。

---

## 1. 任务状态机（Task State Machine）

每个 `project_id` 下的每个 `task_id` 遵循严格的有限状态机流转，所有状态迁移必须记录审计事件并写入事务日志：

```mermaid
stateDiagram-v2
    [*] --> DRAFT: Claude 规划入库
    DRAFT --> BLOCKED_DEPS: 存在未完成 depends_on
    DRAFT --> QUEUED: 无前置依赖

    BLOCKED_DEPS --> QUEUED: 所有前置依赖均 ACCEPTED
    BLOCKED_DEPS --> CANCELLED: 上游永久失败或 Run 取消

    QUEUED --> LEASED: 本机 Worker 认领成功
    LEASED --> RUNNING: Worker 创建 Worktree 并启动执行器
    LEASED --> QUEUED: 租约超时未启动 (attempt+1 <= max_retries)

    RUNNING --> VERIFYING: 执行器退出，Harness 接管验收命令
    RUNNING --> FAILED_RETRYABLE: 超时/进程崩溃/租约过期
    RUNNING --> CANCELLED: 收到取消指令

    VERIFYING --> SUBMITTED: 分支已推至内网 Git 且 Report 已提交
    VERIFYING --> FAILED_RETRYABLE: 本机推送或环境异常

    SUBMITTED --> IN_REVIEW: 唤醒 Claude 审查 Diff 与客观报告
    IN_REVIEW --> MERGING: Claude 批准合并入 agent/integration
    IN_REVIEW --> REJECTED: Claude 审查不通过（附意见/可改派）
    IN_REVIEW --> ACCEPTED: 纯调研/只读任务无需合并，直接验收通过

    MERGING --> ACCEPTED: 无冲突合并完成（项目未开合并后验收）
    MERGING --> MERGE_CONFLICT: Git 合并出现冲突
    MERGING --> MERGE_VERIFYING: 项目开了合并后验收：合并结果推到候选分支，交 Worker 验收
    MERGE_VERIFYING --> ACCEPTED: 验收通过，集成分支按比较并交换推进
    MERGE_VERIFYING --> MERGE_CONFLICT: 合并结果验收失败（语义冲突）
    MERGE_VERIFYING --> NEEDS_DECISION: 验收无法运行或超时（环境故障，不扣重试）

    MERGE_CONFLICT --> QUEUED: 派发定向 Rebase/冲突修复子任务

    REJECTED --> QUEUED: attempt < max_retries (可保留或切换执行器)
    REJECTED --> FAILED_EXHAUSTED: 达到 max_retries 上限

    FAILED_RETRYABLE --> QUEUED: attempt < max_retries (指数退避)
    FAILED_RETRYABLE --> FAILED_EXHAUSTED: 达到 max_retries 上限

    FAILED_EXHAUSTED --> [*]: 触发 Claude 降级重规划或打开熔断器
    ACCEPTED --> [*]
    CANCELLED --> [*]
```

TaskSpec 可选填 `scope` 声明预计修改的范围。`paths` 最多包含 50 个用 `/` 分隔的仓库相对 glob，支持 `**` 匹配零级或多级目录。DAG 和单任务派发会逐条写明哪个任务会等哪个任务、因为哪些路径。只读任务（只读沙箱，或类型为 REVIEW / VERIFY / RESEARCH）不参与范围排队：既不等待范围重叠的任务，也不挡住它们（待审查时也一样），项目设为拒绝重叠时也不因只读任务拒绝派发。会写文件的任务之间默认独占（`exclusive: true`），领取时如有更早派发的会写文件的在途任务与之重叠，当前任务继续排队且不消耗尝试次数。设置 `exclusive: false` 可让会写文件的任务跳过领取等待，适合合并冲突会很小的情况（如更新日志、文档、索引、或修改同一文件的不同位置）；要重写同一段逻辑的任务应保持默认排先后；需要用到前一个任务结果或读取其合入后代码的（包括只读任务）应写 `depends_on`。任务报告最多列出 20 个超出声明范围的变更路径，供审查参考，不影响验收。

### 1.1 项目运行态（Run State Machine）

在任务之上，每个项目的单次无人值守执行周期（`run_id`）维护独立的顶层状态：

| Run 状态 | 含义 | 允许动作 |
| --- | --- | --- |
| `PLANNING` | Claude 正在调研代码、编写设计文档与拆解 DAG | 仅远端 Claude 写入设计提交与任务 DAG |
| `ACTIVE` | DAG 正常流转，本机 Worker 持续认领与执行 | 全自动调度、验收与合并 |
| `DRAINING` | 收到软暂停/收尾请求，不再派发新任务，等待运行中任务结束 | 允许现有任务提交报告并收口 |
| `VERIFYING` | 收尾验收（B100 ②）：任务都已结束且合入过改动，项目设了「合入前验收命令」时，Broker 让一个 Worker 在集成分支的当前提交上跑这组命令 | 通过才进入 `COMPLETED`；没通过回到 `ACTIVE` 并发 `run.verification_failed`，在同一批里追加修复任务，或由负责人写明原因「接受并结束」；同一提交没通过后不再重复验收，等修复任务或「接受并结束」；跑不成（没有在线 Worker、超时）照常结束并标警告，但若是集成分支已被别的批次推进，就在新提交上重验；自上次恢复起 3 次没通过即熔断，恢复后重新计数并在有新合入时再验；新任务进来、重试任务、取消批次或熔断时作废正在跑的收尾验收；批次时长看门狗不管 `VERIFYING`，由收尾验收自己的期限兜底；暂停中的批次任务都结束时不验收也不结束，恢复后再验（项目熔断随之保持打开，直到恢复或结束）；同一提交上已「接受并结束」的结论在批次重新打开后沿用 |
| `PAUSED_CIRCUIT_OPEN` | 熔断器触发！所有新派发立即冻结，保留 Worktree 与全部现场 | 发送紧急 Webhook；**必须经人工显式指令（`resume` / `abort`）才可解除** |
| `COMPLETED` | 所有必选任务达到 `ACCEPTED` 且最终集成分支回归验证通过（收尾验收；没设命令时不跑） | 自动生成最终里程碑 Markdown 战报并推送 Webhook |
| `ABORTED` | 人工终止或不可恢复错误终止 | 归档现场与报告，清理临时租约 |

---

## 2. 两级硬验收门禁（Two-Tier Verification Gates）

由于项目构建与测试优先在**本机 Windows 执行器**完成，系统通过两级门禁杜绝“幻觉通过”和“合并破坏集成主干”：

### 2.1 一级门禁：单任务 Worktree 独立校验（本机执行）

Claude 在下发 `TaskSpec` 时，必须声明可机读的 `verification` 门禁清单（例如编译命令、类型检查、单测命令、Lint 或 E2E 校验指令）：

1. 执行器（Codex / AGY）完成编码后，**绝不由执行器自己口头宣布测试通过**。
2. **Local Worker 的 Verification Harness** 接管该 Worktree，逐条运行 `verification.commands[]`（带独立超时与环境变量隔离），捕获每条命令的：
   - 真实 `exit_code`
   - 执行耗时 `duration_ms`
   - 标准输出/错误输出的关键尾段（例如最后 80 行）及完整日志 Artifact 路径
3. **本机快速自愈闭环（Intra-Attempt Fast Loop）**：
   - 如果 `verification` 失败且仍在单次任务的局部修复预算内（默认 `local_fix_rounds <= 2`），Worker 可直接把失败输出回喂给同一个 Worktree 内的同一执行器修复并重跑验证，避免每次小语法错误都劳烦远端 Claude；
   - 若超过 `local_fix_rounds` 仍未通过，Worker 仍推送当前分支并提交带完整失败证据的 `TaskReport(status="FAILED_VERIFICATION")`，交由远端 Claude 决策（是修改方案、拆小任务，还是改派另一执行器）。

### 2.2 二级门禁：远端审查 + 集成合并 + 集成回归验证

1. **远端 Claude 审查**：Claude 在远端本地克隆 `git fetch` 任务分支，同时审阅：
   - 客观验证证据（所有必选 `required: true` 门禁是否 `exit_code == 0`）；
   - 真实代码变更（`git diff base_commit..task_branch`）是否符合任务边界、有无越界修改或删减测试。
2. **受控自动合并至 `agent/integration`**：
   - Claude 调用 MCP `accept_and_merge_task`；
   - Broker 在远端受控工作区执行合并（推荐默认 `--no-ff` 或按项目配置 `squash`，保留清晰任务边界 Commit Message：标题就是任务标题，末尾用 `BrainSwat-Task:` 和 `BrainSwat-Agent:` 两行注明任务和执行者）；
   - **合并冲突自动自愈**：若 `git merge` 冲突，Broker 自动 `git merge --abort` 保持集成主干洁净，将任务置为 `MERGE_CONFLICT` 并回传冲突文件清单；Claude 立即派发一个以最新 `agent/integration` 为基线的定向 Rebase/冲突修复任务回本机执行器解决，**禁止强行覆盖**。
3. **合并后验收（B22，项目配置 `post_merge_verification`）**：
   - 开启后，`accept_and_merge_task` 不直接推进集成分支：Broker 把合并结果推到候选分支 `agent/<project>/_verify/<check_id>`，任务进入 `MERGE_VERIFYING`，并把 `verify_merge` 诊断交给跑这次尝试的节点；
   - Worker 在临时工作区检出候选提交，用 Verification Harness 运行项目的合并后命令（默认再加上任务自己的验收命令），只认真实退出码（不变量 2）；
   - 通过：集成分支从合并时的基线按比较并交换推进到候选提交，任务 `ACCEPTED`、解锁下游；若期间集成分支被别处推进（如操作员同步 main），在新基线上重建并重新验收，最多 2 次；
   - 失败：任务转 `MERGE_CONFLICT`（事件 `task.merge_conflict`，`kind: post_merge_verification`，带失败的命令）。打回或默认重试时，Worker 在最新集成提交上合并上一轮已推送的提交，由执行器处理冲突，再执行验证。指定 `fresh: true` 或上一轮没有已推送分支时，从最新集成提交重新执行。只有通过验收才更新集成分支并解锁下游任务。
   - 同一项目同一时刻只验收一个合并，其余按接受顺序排队，各自建在前一个结果之上；每个验收有截止时间（命令超时之和加 300 秒），超时或无法运行转 `NEEDS_DECISION`，可再次接受重新验收；
   - 设置：操作员 `PUT /api/live/projects/{project_id}/post-merge-verification`。
4. **里程碑集成回归验证（Post-Merge Smoke / Regression）**：
   - 当并发合并了多个分支、或关键里程碑完成时，Claude 自动向本机派发一条只读型 `INTEGRATION_VERIFY` 任务（基于最新 `agent/integration` 运行全量集成测试或 AGY 浏览器端到端冒烟）；
   - 若集成回归失败：Broker 依据策略自动在 `agent/integration` 上执行 `git revert` 回退引发破坏的最近合并 Commit，或立即生成高优先级 `HOTFIX` 任务修复，确保集成分支始终处于“可构建、可测试”的绿灯状态。

---

## 3. 防失控安全护栏与熔断机制（Guardrails & Circuit Breakers）

无人值守最大的工程风险是**死循环烧 Token、越权修改系统文件、误泄密钥或静默破坏代码库**。协议层强制实施四道护栏：

### 3.1 执行环境与文件系统护栏（Local Worker 强制执行）

1. **Worktree 越界校验**：执行器工作目录严格锁定在分配的 `C:\ma\wt\<short_key>`；提交前 Worker 扫描所有变更文件，强制校验：
   - 无软链接逃逸（Symlink Escape）；
   - 若 `TaskSpec.allowed_paths` / `forbidden_paths` 已声明，任何越界改动直接标记门禁失败（例如禁止非授权修改 `.github/`、锁文件、生产配置或 `.collab/ARCHITECTURE.md`）。
2. **危险命令黑名单与防破坏保护**：Executor Adapter 启动子进程时启用沙箱或权限拦截，禁止破坏性系统命令（如访问 Worktree 外目录写入、清空磁盘、`git push --force`、修改全局 Git/SSH/Tailscale 配置）。
3. **推送前密钥与大文件扫描（Pre-Push Hygiene Gate）**：
   - 自动扫描新增 Diff 中的高危密钥正则（API Key、Private Key、Bearer Token、`.env` 明文）；
   - 阻断超过阈值的非预期大文件（默认 > 10MB）进入内网 Git 仓库。

### 3.2 多维配额与熔断器规则（Circuit Breaker Policy）

每个 `project_id` 均配置显式熔断阈值（参见 [project.schema.json](../src/ma_core/schemas/project.schema.json)）：

| 保护维度 | 默认建议阈值 | 触发后行为 |
| --- | --- | --- |
| **单任务执行超时** (`task_timeout_sec`) | 1200s（20 分钟，可按任务覆写） | Worker 强制终止执行器进程树，归档现场日志，置为 `FAILED_RETRYABLE` |
| **单任务最大尝试次数** (`max_retries`) | 3 次（含跨执行器改派） | 超过后置为 `FAILED_EXHAUSTED`，交 Claude 决定降级拆解或终止 |
| **连续失败熔断** (`max_consecutive_failures`) | 3 次（跨任务连续失败/验收未通过） | **立即打开熔断器** → Run 切换至 `PAUSED_CIRCUIT_OPEN`，推送高优告警 |
| **单次 Run 总任务/尝试上限** (`max_total_attempts_per_run`) | 50 次 | 防止 Claude 无限裂变子任务，触顶即熔断暂停 |
| **单次 Run 墙钟上限** (`max_run_duration_sec`) | 28800s（8 小时过夜上限） | Broker 看门狗发现批次从开始（或上次恢复）起超时，即熔断暂停（`PAUSED_CIRCUIT_OPEN`，写明原因）：不再派新任务，已在跑的任务照常交付；恢复批次后重新计时（B58） |
| **Diff 异常暴涨门禁** (`max_diff_lines_per_task`) | 2000 行（可按任务豁免） | 防止执行器误删大段代码或把构建产物误提交；超限自动拦下转交审查告警 |
| **本机持续离线熔断** (`worker_offline_grace_sec`) | 600s（10 分钟所有执行器无心跳） | 暂停新派发并推送“本机节点离线”提醒，本机重连后可按配置自动恢复或待人工确认 |

### 3.3 人工接管与恢复协议

当熔断器处于 `PAUSED_CIRCUIT_OPEN` 状态时：
- 所有失败现场（SQLite 状态、任务分支、本机 Worktree、日志与截图 Artifact）完整保留，不做自动销毁（任务分支清理在暂停期间不动该批次的分支，恢复后再按规则清理）；
- 人类用户排查并介入修正（或调整策略）后，通过远端 Broker CLI/API 发送 `resume_run(project_id, reset_counters=true, note="...")`，状态机原子恢复为 `ACTIVE` 并继续推进未完成 DAG。

---

## 4. 审计事件流、Markdown 战报与可插拔 Webhook 告警

### 4.1 不可变审计事件账本（Event Ledger）

所有关键状态变更均同时写入 SQLite `events` 表与按日切分的只追加 JSONL 文件（`<broker_data>/logs/<project_id>/events-YYYY-MM-DD.jsonl`），事件格式严格遵循 [event-and-webhook.schema.json](../src/ma_core/schemas/event-and-webhook.schema.json)。

核心事件类型：
- `run.started` / `run.completed` / `run.paused_circuit_open` / `run.resumed`
- `task.created` / `task.leased` / `task.progress` / `task.submitted` / `task.accepted` / `task.rejected` / `task.merge_conflict` / `task.failed_exhausted`
- `worker.online` / `worker.offline` / `worker.lease_expired`
- `brain.wakeup_started` / `brain.wakeup_finished` / `brain.wakeup_failed`
- `brain.turn_started` / `brain.turn_failed` / `brain.turns_circuit_open`（Codex、AGY 托管 Brain 的逐轮唤醒）

### 4.2 仓库内阶段 Markdown 战报

每完成一个里程碑、整次 Run 结束或触发熔断时，远端 Claude（或 Broker 兜底模板）自动在目标仓库生成可读战报并提交至 `agent/integration`：
- 路径：`.collab/reports/<YYYY-MM-DD>-<run_id>.md`
- 固定章节：目标概览、完成任务清单（含负责执行器 Codex/AGY 与 Commit SHA）、客观测试通过率、失败/熔断原因与现场索引、推荐人工最终合入 `main` 的核查清单。

### 4.3 可插拔 Webhook 告警契约

Notifier 模块通过**统一内部告警事件 → 平台适配器模板**解耦推送渠道，默认只在四类高价值节点触发（避免消息轰炸）：

| 告警级别 | 触发事件 | 默认是否推送 |
| --- | --- | --- |
| `CRITICAL` | `run.paused_circuit_open`、`worker.offline`（超宽限期）、`brain.wakeup_failed`（超重试） | 必推（立即发送） |
| `SUCCESS` | `run.completed`、`milestone.completed` | 必推（附战报摘要与集成 Commit） |
| `WARN` | `task.failed_exhausted`、`task.merge_conflict`（连续 2 次冲突） | 可选推送 |
| `INFO` | 常规 `task.accepted` / `task.leased` | 默认关闭（仅记入事件流与看板） |

支持的开箱适配器模板（均只需在配置中填入 Webhook URL 与签名密钥）：
- **飞书（Feishu / Lark）**：Interactive Card 消息（带状态色条、项目名、Commit 与摘要）
- **钉钉（DingTalk）**：Markdown + 加签安全校验
- **企业微信（WeCom）**：Markdown 消息
- **Telegram Bot API**：MarkdownV2 消息
- **Generic JSON Webhook**：直接 POST 符合 [event-and-webhook.schema.json](../src/ma_core/schemas/event-and-webhook.schema.json) 的标准 JSON 载荷（带 HMAC 签名头），便于接入任意自建系统
