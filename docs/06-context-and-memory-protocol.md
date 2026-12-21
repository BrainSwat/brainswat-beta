# 06. 共享上下文、仓库记忆与防上下文膨胀协议

> 在全自动无人值守的多 Agent 系统中，**上下文管理决定智能上限**。如果把冗长日志、无关代码和流水账全塞进 Claude 的会话窗口，几轮迭代后 Claude 就会遗忘架构约束或产生幻觉；反之，如果给本机 Codex / AGY 的任务上下文太薄，执行器就会各自为战、破坏全局一致性。
>
> 本文档定义**仓库内版本化共享记忆（`.collab/`）**、**Context Pack 精准投喂协议**与**紧凑结构化反馈契约**。


> **与当前实现的对照（2026-12-21 按代码核对）**：本文是最初的目标设计。下列各点以代码为准：
> - **现在的记忆功能不是本文的 `.collab/`。** 已实现的记忆（功能全书 ORC-14）存在 Broker 的数据库里，分两层：对所有项目生效的偏好（只有操作员能写，最多 10 条）和单个项目的笔记（操作员和 Brain 都能写，最多 12 条），每条最多 200 字符。Brain 每次读项目快照时拿到这两层，执行者读不到。用法见 [Brain 和自主档位](zh/guides/brain-and-autonomy.md) 的「记忆」一节。
> - `.collab/` 目录（§2）没有实现成产品功能：没有代码创建或写入它，Brain 的说明里也不提它。留下的痕迹有三处：`.collab/ARCHITECTURE.md`、`.collab/DECISIONS.md`、`.collab/reports/**` 在项目的默认禁改路径里，执行者改不了；执行者的角色模板里有一句不要改这三处；TaskSpec 的 `spec_path` 字段说明拿 `.collab/specs/` 举例。仓库里要不要放这样的文档由使用者自己定。
> - 里程碑报告（§2 的 `reports/`）存在 Broker 的数据库里，标题最多 200 字符、正文最多 4000 字符，在 Studio 的对话和批次里显示，不写进仓库。
> - Brain 的角色说明不放在仓库的 `CLAUDE.md` 里，随它的会话下发；执行者的说明写进各自 CLI 读取的说明文件，仓库里已有同名文件时改为放进任务提示。见 [07 §5](07-visual-topology-studio.md)。
> - Context Pack（§3）已实现为 TaskSpec 的字段：目标、`context_files`、`allowed_paths` / `forbidden_paths`、验收命令、`previous_attempt_feedback`。`spec_path` 是可选字段，没有代码要求它指向 `.collab/specs/`。
> - 尺寸预算（§4.1）：`summary` 上限 1500 字符与本文一致；`output_tail` 的上限是 6000 字符；只读类任务可以另交一份完整报告 `details`（最多 2 万字符），只在取任务报告和打开任务详情时返回，不进事件和摘要；给 Brain 的快照仍按约 4KB 裁（取消和废弃的任务折叠成计数），记忆的两层笔记加在这个上限之外，由各自的条数和字数上限约束。
> - §5 的只读审查、基于确定提交接力、冲突解决任务都已实现。另有探索任务（ORC-15）：验收通过后不合入，后续任务用 `base_from_task` 从它的提交继续。

---

## 1. 双轨记忆模型（Operational State vs. Knowledge Memory）

系统将“记忆”严格拆为两条正交轨道，互不混杂：

| 轨道 | 存储载体 | 存放内容 | 写入权 | 生命周期 |
| --- | --- | --- | --- | --- |
| **运行态轨道（Operational State）** | 远端 Broker 的 SQLite WAL + JSONL 审计流 | 任务状态机、DAG 依赖、租约、重试计数、心跳、熔断器、事件流 | 仅 Broker 事务写入 | 实时高频更新，不进入 Git 历史 |
| **知识与契约轨道（Knowledge Memory）** | 目标项目仓库内的 `.collab/` 目录（随 `agent/integration` 演进） | 项目架构蓝图、模块接口契约、ADR 架构决策记录、任务说明书、阶段里程碑战报 | 仅远端 Claude 提交写入（执行器只读 `.collab/docs` & `specs`，只写各自独立报告） | 永久版本化，随代码原子同步至双端 |

---

## 2. 仓库内 `.collab/` 标准目录规范

每个接入协作的目标仓库在 `agent/integration` 分支上维护统一的 `.collab/` 目录（最终合入 `main` 时可保留作为工程文档，或按团队习惯在合并前过滤）：

```text
<project-repo>/
├── CLAUDE.md                        # 远端 Claude 角色与协作 SOP（Brain 要领见 src/ma_worker/templates/BRAIN.md）
├── AGENTS.md                        # 本机 Codex 角色约束（可复用 src/ma_worker/templates/AGENTS.md）
└── .collab/
    ├── ARCHITECTURE.md              # 当前项目活架构文档（目录地图、模块边界、核心接口约定）
    ├── CONVENTIONS.md               # 编码规范、测试命令清单、依赖约束、禁止触碰区域
    ├── DECISIONS.md                 # ADR 决策日志（记录为什么选 A 不选 B，防止后续轮次反复摇摆）
    ├── specs/
    │   ├── t-001-auth-service.md    # 每个任务的详细技术说明书（由 Claude 编写，执行器必读）
    │   └── t-002-login-ui.md
    └── reports/
        ├── 2026-12-02-run-001.md    # 里程碑与过夜 Run 总结战报（面向人类审阅）
        └── latest-summary.md        # 始终指向最新一轮的精炼态势摘要
```

> **防并发冲突铁律**：本机并行执行的 Codex 和 AGY **严禁直接修改** `.collab/ARCHITECTURE.md`、`.collab/DECISIONS.md` 或 `.collab/reports/` 等共享文件！这些共享知识文件统一由远端 Claude 在审查验收阶段更新，彻底杜绝并发任务在文档文件上产生无意义的 Git 合并冲突。

---

## 3. Context Pack 精准投喂规范（Claude → 本机执行器）

Claude 拆解并下发 `TaskSpec` 时，禁止只扔一句模糊的自然语言（如“把用户模块做好”），必须为本机执行器组装一份**自包含、边界清晰、最小完备**的 Context Pack：

### 3.1 Context Pack 必备六要素

1. **任务目标与非目标（Goal & Non-Goals）**：明确要做什么，以及**明确不要顺手改什么**（防止执行器过度发挥、破坏并行分支的模块）。
2. **必读上下文指针（`context_files[]`）**：仅列出强相关的 3~10 个文件路径（如 `.collab/ARCHITECTURE.md` 相关章节、目标接口定义文件、相邻测试用例），而非让执行器盲扫整个仓库。
3. **写边界约束（`allowed_paths[]` & `forbidden_paths[]`）**：明确本次任务允许改动哪些目录/文件，确保与同一波次并行运行的其他执行器在文件维度尽量零重叠。
4. **可执行验收门禁（`verification.commands[]`）**：给出本机 Verification Harness 可直接执行的确定性命令（如 `pytest tests/test_auth.py -q`、`npm run typecheck`），以及针对 AGY Browser E2E 的明确验收断言清单。
5. **前次失败反馈（`previous_attempt_feedback`）**：若是打回重试或跨执行器改派（如 Codex 失败后改派 AGY），必须附上上一轮失败的精炼根因摘要与 Claude 的审查修正要求，避免重蹈覆辙。
6. **交付要求**：要求执行器保持原子小提交、遵守项目代码风格、并在 Worktree 外的指定路径输出结构化自述摘要。

---

## 4. 紧凑反馈与防上下文膨胀规则（本机执行器 → Claude）

为了保证远端 Claude 在 50+ 任务的长周期无人值守中依然头脑清晰、Token 消耗线性可控，所有回传信息遵循**三层渐进披露（Progressive Disclosure）**原则：

```mermaid
flowchart LR
    L1["Level 1: 必传紧凑摘要\n(< 2KB JSON)\n状态 / Commit SHA / 门禁退出码 / 改动文件清单 / 200字结论"]
    L2["Level 2: 按需局部深读\n远端本地 git diff --stat / 指定文件 Diff / 失败测试最后 80 行"]
    L3["Level 3: 离线归档现场\n完整编译日志 / 全量测试 XML / 浏览器 E2E 截图 (存 Artifact 目录)"]

    L1 -- "Claude 首轮永远只读 L1" --> L2
    L2 -- "仅在异常排查/复杂审查时按需读取" --> L3
```

### 4.1 强制尺寸预算（Payload Budgets）

| 载荷字段 | 上限约束 | 超限处置策略 |
| --- | --- | --- |
| `TaskReport.summary` | ≤ 1500 字符 | 仅写核心实现决策、已验证项与潜在风险，禁止粘贴大段代码 |
| `VerificationResult.output_tail` | 成功命令 ≤ 20 行；失败命令 ≤ 80 行 | 完整输出写入本机 `artifacts/` 并仅传路径/引用 ID |
| `TaskReport.changed_files[]` | 仅含路径 + `+added/-deleted` 行数统计 | Claude 直接在远端本地 Git 克隆用 `git diff` 查阅具体改动，**严禁在 JSON 协议里传全量 Patch** |
| `Event Driver` 唤醒 Claude 的状态快照 | ≤ 4KB JSON | 仅包含：活跃 Run 信息、最新集成 Commit、待处理事件、进行中/待审查任务摘要、熔断计数器；历史已完成任务折叠为计数与 `.collab/reports/` 指针 |

---

## 5. 跨执行器接力与交叉验证交接规范

当 Claude 决定让一个执行器去**审查或端到端验证**另一个执行器的产出（例如：Codex 实现后端 API 后，Claude 派 AGY 联调前端并跑浏览器 E2E；或 AGY 完成页面后，Claude 派 Codex 做严格安全/性能静态审查）：

1. **接力必须基于确定 Commit**：下游任务 `TaskSpec.base_commit` 必须锚定在已经推送到内网裸仓的上游分支 Commit（或已合入的 `agent/integration` Commit），禁止引用未提交状态。
2. **审查类任务强制只读沙箱**：交叉审查（`task_type: "REVIEW"`）或纯验收测试（`task_type: "VERIFY"`）默认以 `sandbox_mode: "read-only"` 启动，不允许审查者在审查阶段静默改代码；若发现问题，必须输出结构化 `findings[]`（文件、行号、严重级别、复现证据、修改建议），由远端 Claude 决定是否打回原执行器修复或开启独立修复任务。
3. **冲突解决任务最小上下文**：当合并出现 `MERGE_CONFLICT` 时，Claude 派发的冲突解决任务（`task_type: "CONFLICT_RESOLVE"`）须同时注入：冲突文件清单、双方任务原始目标摘要（来自 `.collab/specs/`），要求执行器基于最新 `agent/integration` 执行 Rebase 并重跑全部相关验收门禁，严禁简单粗暴地 `ours`/`theirs` 丢弃另一方改动。
