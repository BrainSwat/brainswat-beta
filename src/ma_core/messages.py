"""Operator-facing server text in Studio's two languages (F39).

Stdlib only: the Broker, the Worker and `ma_git` import it.

- In a request, `tr(key, **params)` renders in the requester's language. Studio sends it on every request in the
  `X-BSwat-Lang` header (`zh` or `en`); `LanguageMiddleware` puts it in a context variable. Without the header (API,
  CLI, the Brain's MCP calls) the text is English.
- Text that is stored and shown later, or produced on a Worker, carries `msg(key, **params)` next to its plain
  English text in a sibling field named `<field>_i18n`. The reader renders it in its own language with `localize()`
  or `text()`. Text without a message (old rows, old Workers, free text) is shown as it is.

Agent-facing text (compiled topology, prompts, MCP tool descriptions) never goes through this catalog.
"""

from __future__ import annotations

import contextlib
import contextvars
import string
from typing import Any, Iterator

LANG_HEADER = "X-BSwat-Lang"
LANGS = ("zh", "en")

_lang: contextvars.ContextVar[str] = contextvars.ContextVar("bswat_lang", default="en")

# key: (Chinese, English). Placeholders use str.format names and must be the same in both languages.
MESSAGES: dict[str, tuple[str, str]] = {
    # --- Landing on main (ma_git/land_main.py, ma_core/land_jobs.py) ---
    "land.marker.merge": ("合并 merge", "merge"),
    "land.marker.cherry_pick": ("拣选 cherry-pick", "cherry-pick"),
    "land.marker.revert": ("还原 revert", "revert"),
    "land.marker.rebase": ("变基 rebase", "rebase"),
    "land.marker.rebase_am": ("变基 rebase / am", "rebase / am"),
    "land.marker.bisect": ("二分 bisect", "bisect"),
    "land.git_unavailable": ("无法运行 Git：{error}", "Cannot run Git: {error}"),
    "land.source_missing": (
        "源码目录 '{path}' 不是本机上已存在的绝对路径", "Source directory '{path}' is not an existing absolute path on this machine",
    ),
    "land.source_not_repo": (
        "源码目录 '{path}' 不是带工作区的 Git 仓库", "Source directory '{path}' is not a Git repository with a working tree",
    ),
    "land.in_progress": (
        "工作区 '{worktree}' 有未完成的{operation}，请先完成或中止",
        "Worktree '{worktree}' has an unfinished {operation}; finish or abort it first",
    ),
    "land.status_unreadable": (
        "无法读取工作区 '{worktree}' 的状态：{error}", "Cannot read the status of worktree '{worktree}': {error}",
    ),
    "land.dirty": (
        "工作区 '{worktree}' 有未提交的改动，请先提交或暂存后再合入：{files}",
        "Worktree '{worktree}' has uncommitted changes; commit or stash them before landing: {files}",
    ),
    "land.no_branch": ("源码仓库没有分支 '{branch}'", "The source repository has no branch '{branch}'"),
    "land.symbolic_ref": ("'{branch}' 是符号引用，不能合入", "'{branch}' is a symbolic ref and cannot be landed on"),
    "land.worktrees_unreadable": (
        "无法列出源码仓库的工作树：{error}", "Cannot list the source repository's worktrees: {error}",
    ),
    "land.fetch_failed": (
        "无法从 Broker 取回集成分支 '{ref}'：{error}", "Cannot fetch the integration branch '{ref}' from the Broker: {error}",
    ),
    "land.up_to_date": (
        "'{branch}' 已包含集成分支的全部提交，无需合入", "'{branch}' already contains every integration commit; nothing to land",
    ),
    "land.temp_worktree_failed": ("无法创建临时工作树：{error}", "Cannot create the temporary worktree: {error}"),
    "land.conflict": (
        "合并冲突（{count} 个文件），'{branch}' 未改动。请在本地解决冲突后再合入",
        "Merge conflict ({count} files); '{branch}' is unchanged. Resolve the conflicts locally, then land again",
    ),
    "land.merge_failed": ("合并失败：{error}", "Merge failed: {error}"),
    "land.verification_failed": (
        "验收未通过（{checks}），'{branch}' 未改动", "Verification failed ({checks}); '{branch}' is unchanged",
    ),
    "land.main_moved": (
        "验收期间 '{branch}' 被移动（{old} → {new}），未快进；请重新合入",
        "'{branch}' moved during verification ({old} → {new}) and was not fast-forwarded; land again",
    ),
    "land.checkout_moved": (
        "'{checkout}' 已不在 '{branch}' 上，未快进", "'{checkout}' is no longer on '{branch}'; not fast-forwarded",
    ),
    "land.ff_failed": ("快进 '{branch}' 失败：{error}", "Fast-forwarding '{branch}' failed: {error}"),
    "land.no_origin": ("源码仓库没有 origin 远程，未推送", "The source repository has no origin remote; not pushed"),
    "land.landed": ("已合入 '{branch}'（{old} → {new}）", "Landed on '{branch}' ({old} → {new})"),
    "land.redeploy_hint": (
        "'{branch}' 已更新；如有已部署的服务，请自行重新部署（BrainSwat 不会自动重启或部署）。",
        "'{branch}' is updated. Redeploy any running service yourself (BrainSwat never restarts or deploys anything).",
    ),
    "land.job_busy": (
        "项目 '{project_id}' 已有合入作业 {job_id} 在运行", "Project '{project_id}' already has landing job {job_id} running",
    ),
    "land.already_running": ("合入 {branch} 的作业正在运行。", "Landing to {branch} is already running."),
    "land.no_verification": (
        "项目没有可用的验收命令，无法在合入 {branch} 前跑完整验收。请先在项目卡片顶部填写「合入前验收命令」或「默认验收命令」。",
        "Landing to {branch} requires verification. The project has no landing, default, or post-merge verification "
        "commands: set them at the top of the project card.",
    ),
    # --- Where a project's code lives (serve_routes/live_runs.py) ---
    "source.node_dir": (
        "项目的代码导入自节点 {node_id} 上的 {path}。{hint}",
        "The project was imported from {path} on node '{node_id}'. {hint}",
    ),
    "source.not_local": (
        "项目的代码不是从 Broker 所在机器上的目录导入的。{hint}",
        "The project's code was not imported from a directory on the Broker's machine. {hint}",
    ),
    "source.plain_files": (
        "项目的代码来自 {path} 里的普通文件（不是 git 仓库），没有分支可{action}。",
        "The project's code came from plain files in {path}, not a git repository: there is no branch to {action}.",
    ),
    "source.action.sync": ("同步", "sync from"),
    "source.action.compare": ("比较", "compare with"),
    "source.action.land": ("合入", "land on"),
    "source.hint.land": (
        "一键合入 {branch} 只支持源码目录在 Broker 所在机器上的项目。",
        "Landing to {branch} requires a source directory on the Broker's machine.",
    ),
    "source.hint.sync": (
        "一键同步只支持源码目录在 Broker 所在机器上的项目。请把 {branch}:refs/heads/ops/main-sync 推送到 Broker 的裸仓库，"
        '再以 {{"commit": "<推送的提交 SHA>"}} 调用 POST /api/live/projects/{project_id}/integration/fast-forward。',
        "One-step sync requires a source directory on the Broker's machine. Push {branch}:refs/heads/ops/main-sync to "
        "the Broker bare repository, then POST /api/live/projects/{project_id}/integration/fast-forward with "
        '{{"commit": "<pushed commit SHA>"}}.',
    ),
    "source.hint.lag": ("它的源码目录不在 Broker 所在的机器上。", "Its source directory is not on the Broker's machine."),
    "source.hint.export": (
        "一键导出只支持源码目录在 Broker 所在机器上的项目。", "One-step export requires a source directory on the Broker's machine.",
    ),
    # --- Session terminals (serve_routes/live_runs.py, ma_core/terminal_launch.py) ---
    "terminal.remote_browser": (
        "浏览器不在 Broker 所在的机器上，请复制命令到会话所在机器运行",
        "The browser is not on the Broker's machine: copy the command and run it on the session's machine",
    ),
    "terminal.other_node": (
        "会话在其他节点上，请复制命令到那台机器运行", "The session is on another node: copy the command and run it on that machine",
    ),
    "terminal.launch_failed": ("终端启动失败：{error}", "Could not start a terminal: {error}"),
    "terminal.no_wt": ("WSL 下没有找到 Windows Terminal（wt.exe）", "Windows Terminal (wt.exe) was not found from WSL"),
    "terminal.no_display": (
        "服务进程没有图形界面（DISPLAY 未设置），无法弹出终端",
        "The server process has no graphical display (DISPLAY is not set), so it cannot open a terminal",
    ),
    "terminal.none": ("没有找到可用的终端程序", "No terminal program was found"),
    "terminal.unsupported": ("{system} 上还不支持弹出终端", "Opening a terminal is not supported on {system} yet"),
    # --- Dispatch and run actions (serve_routes/live_runs.py, ma_broker/scheduling/) ---
    "dispatch.no_verification": (
        "没有验证命令，Harness 无法判定是否通过", "No verification commands: the Harness cannot decide whether the task passed",
    ),
    "dispatch.title_short": ("任务标题至少要 3 个字符", "Task title must be at least 3 characters"),
    "dispatch.no_agent": ("没有选择执行的 Agent（target_agent）", "Missing target_agent"),
    "dispatch.commands_not_list": ("verification.commands 必须是数组", "verification.commands must be an array"),
    "dispatch.no_default_verification": (
        "任务 '{task_id}' 没有验收命令，项目也没有默认验收命令。请给任务加上 verification.commands，或在项目卡片上填写"
        "「默认验收命令」，或把 verification.allow_empty 设为 true 表示不经检查即可验收。",
        "Task '{task_id}' has no verification commands and the project has no default verification commands. Add "
        "verification.commands to the task, set the project's default verification commands, or set "
        "verification.allow_empty to true to accept without checks.",
    ),
    "dispatch.self_edit_off": (
        "Brain '{brain_id}' 需要开启「允许自改」才能派活给它自己的 Agent '{agent_id}'",
        "Brain '{brain_id}' must enable \"Allow self-edit\" to dispatch to its own Agent '{agent_id}'",
    ),
    # Verification command checks (ma_core/verification_commands.py), also run by the Worker in English.
    "verify.where": ("任务 '{task_id}' 的检查 '{check}'（{field}）", "Task '{task_id}' check '{check}' ({field})"),
    "verify.where_worker": (
        "{where}，在 Worker '{node_id}' 上为 '{agent}' 运行（{host_os}，{environment}）",
        "{where} on Worker '{node_id}' for '{agent}' ({host_os}, {environment})",
    ),
    "verify.direct": ("直接执行", "direct execution"),
    "verify.missing_program": (
        "Worker 的验收 PATH 里没有程序 {program}。请改用该 Worker 上有的程序、在那里能解析的路径，或换一个执行器。",
        "Program {program} is absent from the Worker's verification PATH. Use a program available on that Worker, a "
        "path resolvable there, or another executor.",
    ),
    "verify.not_string": ("验收命令必须是字符串。", "Expected a verification command string."),
    "verify.multiline": ("每条只能写一个命令。请把多行拆成多条。", "Use one command per entry. Split lines into separate entries."),
    "verify.nul": ("验收命令不能包含 NUL 字符。", "A verification command cannot contain a NUL character."),
    "verify.empty": ("请填写可执行的命令，例如 python -m pytest。", "Enter an executable command, for example python -m pytest."),
    "verify.host_os": (
        "需要目标 host_os 为 windows、linux 或 macos。", "A target host_os of windows, linux or macos is required.",
    ),
    "verify.prose": (
        "这里要的是可执行的命令，不是说明文字，例如 python -m pytest。",
        "Expected an executable command rather than prose, for example python -m pytest.",
    ),
    "verify.shell_syntax": (
        '用到了 Shell 语法：请设置 "shell": true，或给字面参数加引号。',
        'Shell syntax requires "shell": true, or quote literal arguments.',
    ),
    "verify.unclosed_direct": (
        "直接执行的命令里有未闭合的引号或不完整的转义。", "Unclosed quote or incomplete escape in direct command.",
    ),
    "verify.unclosed_windows": (
        "直接执行的 Windows 命令里有未闭合的双引号。", "Unclosed double quote in direct Windows command.",
    ),
    "verify.no_executable": ("第一个参数必须是可执行程序。", "Enter an executable as the first argument."),
    "verify.unclosed_shell": ("有未闭合的引号或不完整的 Shell 转义。", "Unclosed quote or incomplete shell escape."),
    "verify.empty_group": ("Shell 命令组是空的，请在组内写命令。", "Empty shell group. Enter a command inside the group."),
    "verify.empty_shell": ("请填写可执行的 Shell 命令。", "Enter an executable shell command."),
    "run.already_finished": ("批次 '{run_id}' 已经是 {status}", "Run '{run_id}' is already {status}"),
    "run.archive_open": (
        "批次 '{run_id}' 当前是 {status}；只有已结束或已取消的批次可以归档",
        "Run '{run_id}' is {status}; only finished or cancelled runs can be archived",
    ),
    "task.archive_open": (
        "任务 '{task_id}' 当前是 {status}；只有已结束的任务可以归档", "Task '{task_id}' is {status}; only finished tasks can be archived",
    ),
    "project.archive_open_run": (
        "项目 '{project_id}' 还有未结束的批次 '{run_id}'，请先取消它",
        "Project '{project_id}' still has open run '{run_id}'; cancel it first",
    ),
    "project.archived": (
        "项目 '{project_id}' 已归档；开始新工作前请先取消归档",
        "Project '{project_id}' is archived; unarchive it before starting new work",
    ),
    "run.finish_needs_reason": (
        "收尾验收失败的批次要填写结束原因", "A reason is required to finish a run whose closing check failed",
    ),
    "run.finish_not_allowed": (
        "批次 '{run_id}' 只有在收尾验收失败之后、新任务开始之前才能这样结束",
        "Run '{run_id}' can be finished this way only after its closing check failed and before new tasks start",
    ),
    "closing_check.node_invalid": ("node_id 必须是字符串", "'node_id' must be a string"),
    "closing_check.node_unknown": ("Broker 中没有 Worker 节点 '{node_id}'", "Unknown Worker node '{node_id}'"),
    "closing_check.node_retired": (
        "Worker 节点 '{node_id}' 已退役，不能用于收尾检查",
        "Worker node '{node_id}' is retired and cannot run closing checks",
    ),
    "run.resume_completed": (
        "批次 '{run_id}' 已完成；要重新打开它，请重试其中一个任务",
        "Run '{run_id}' is COMPLETED; retry one of its tasks to reopen it",
    ),
    "scope.missing": (
        "Guardrail scope_required：可写任务 '{task_id}' 没有 scope.paths（0 条）。请列出它可以改的具体文件或目录，"
        "例如 'src/pkg/**' 或 'tests/test_x.py'。",
        "Guardrail scope_required: writable task '{task_id}' has no scope.paths (0 patterns). List the specific files "
        "or directories it may change, e.g. 'src/pkg/**' or 'tests/test_x.py'.",
    ),
    "scope.whole_repo": (
        "Guardrail scope_required：可写任务 '{task_id}' 的 scope.paths {paths} 覆盖了整个仓库。请换成任务真正要改的具体文件或目录。",
        "Guardrail scope_required: writable task '{task_id}' scope.paths {paths} covers the whole repository. "
        "Replace it with the specific files or directories the task needs to change.",
    ),
    "scope.protected": (
        "Guardrail protected_paths：可写任务 '{task_id}' 的范围 '{scope}' 与项目的受保护路径 '{path}' 重叠"
        "（protected_paths: {protected}）。请缩小 scope.paths 避开它、把任务改成只读，或请操作员改那个文件。",
        "Guardrail protected_paths: writable task '{task_id}' scope '{scope}' intersects the project's protected path "
        "'{path}' (protected_paths: {protected}). Narrow scope.paths to avoid it, make the task read-only, or ask the "
        "operator to change that file.",
    ),
    "scope.wildcard": (
        "任务 '{task_id}' 的 scope.paths 含 '**/*'，覆盖了整个工作区。请只列出任务要改的目录或文件。",
        "Task '{task_id}' scope.paths contains '**/*', which covers the entire worktree. List only the directories or "
        "files the task needs to change.",
    ),
    "scope.overlap_rejected": (
        "项目的 scope_overlap_policy 是 'reject'：改动范围与另一个批次未完成的工作重叠：{detail}。请缩小 scope.paths、"
        "等那个批次结束，或询问操作员。",
        "Project scope_overlap_policy is 'reject': the scope overlaps unfinished work of another run: {detail}. Narrow "
        "scope.paths, wait for that run, or ask the operator.",
    ),
    # --- F69 explorations (scheduling/explore.py) ---
    "explore.wrong_type": (
        "任务 '{task_id}' 设了 explore，但它是 {task_type}（{sandbox}）：探索只用于改代码的任务"
        "（IMPLEMENT、REFACTOR、BUGFIX、TEST，可写）",
        "Task '{task_id}' sets explore but is {task_type} ({sandbox}): explorations are for code-changing tasks "
        "(IMPLEMENT, REFACTOR, BUGFIX, TEST, workspace-write)",
    ),
    "explore.base_conflict": (
        "任务 '{task_id}' 的 base_from_task 不能与 {field} 同时设置",
        "Task '{task_id}' cannot set base_from_task together with {field}",
    ),
    "explore.base_missing": (
        "base_from_task 指向的任务 '{base}' 不在项目 '{project_id}' 中",
        "base_from_task names task '{base}', which is not in project '{project_id}'",
    ),
    "explore.base_not_explore": (
        "base_from_task 指向的任务 '{base}' 不是探索任务；只能从已接受的探索继续",
        "base_from_task names task '{base}', which is not an exploration; only an accepted exploration can be continued",
    ),
    "explore.base_not_accepted": (
        "探索任务 '{base}' 现在是 {status}；先接受它（作为探索），再从它继续",
        "Exploration '{base}' is {status}; accept it as an exploration before continuing from it",
    ),
    "explore.base_branch_deleted": (
        "探索任务 '{base}' 的分支已被删除，无法再从它继续",
        "The branch of exploration '{base}' was deleted; it can no longer be continued",
    ),
    "explore.delete_not_explore": ("任务 '{task_id}' 不是探索任务", "Task '{task_id}' is not an exploration"),
    "explore.delete_open": (
        "探索任务 '{task_id}' 现在是 {status}；它结束（接受、取消或失败）后才能删除分支",
        "Exploration '{task_id}' is {status}; its branch can be deleted once it has ended (accepted, cancelled or failed)",
    ),
    "explore.delete_in_use": (
        "任务 '{other}' 正从探索 '{task_id}' 继续，它结束前不能删除这个分支",
        "Task '{other}' continues from exploration '{task_id}'; the branch cannot be deleted until it ends",
    ),
    "run.no_title": ("缺少批次标题", "Missing run title"),
    "run.no_project": ("请为这个批次选择项目（需要 project_id）", "Select a project for this run (project_id is required)"),
    # --- Managed Brain status, stored in brains.driver_detail(_i18n) (scheduling/brain_turns.py, brain_stall.py,
    # ma_worker/brain_supervisor.py) ---
    "brain.idle": ("空闲：等待下一个需决策事件", "Idle: waiting for the next event that needs a decision"),
    "brain.holding": (
        "有任务等审查；同批还有任务在跑，等它完成后一起审（最多等 {minutes} 分钟）",
        "A task waits for review; another task of its run is still being worked on, so both are reviewed together "
        "(waiting {minutes} minutes at most)",
    ),
    "brain.waiting_first_turn": ("按事件逐轮唤醒：等待首轮", "Woken turn by turn on events: waiting for the first turn"),
    "brain.interactive": (
        "交互进程心跳有效，不发起托管轮次", "The interactive session is alive, so no managed turn is started",
    ),
    "brain.turn_events": ("{count} 个待处理事件", "{count} pending event(s)"),
    "brain.first_check": ("接手后首次检查", "First check after taking over"),
    "brain.turn_timeout": (
        "托管轮次超时未回报，租约已回收", "The managed turn timed out without a report; its lease was reclaimed",
    ),
    "brain.worker_restarted": (
        "Worker 重启，这一轮被中断，租约已释放", "The Worker restarted and interrupted this turn; its lease was released",
    ),
    "brain.turn_circuit": (
        "连续 {failures} 轮失败，已熔断，重新开启托管后恢复。最后一次：{detail}",
        "{failures} turns failed in a row and the circuit breaker is open; switch managed mode on again to resume. "
        "Last failure: {detail}",
    ),
    "brain.retry_model": ("模型已更换，再试一次", "The model was changed; trying once more"),
    "brain.turn_failed": (
        "第 {failures} 次失败（{limit} 次熔断）：{detail}", "Failure {failures} (the breaker opens at {limit}): {detail}",
    ),
    # --- The code copy of a managed Brain turn (ma_worker/diagnostics.py): a step of the turn, and why it is missing ---
    "brain.code_missing": ("⚠️ 本回合没有 {project} 的代码副本：{reason}", "⚠️ No code copy of {project} in this turn: {reason}"),
    "brain.code_timeout": ("在时限内没有准备好", "it was not ready within the time limit"),
    "brain.code_no_commit": (
        "取代码后仍没有集成提交 {commit}", "the integration commit {commit} is not there after fetching",
    ),
    "brain.code_sandbox": ("Codex 的沙箱读不到副本里的文件", "Codex's sandbox cannot read the files of the copy"),
    "brain.code_unreported": (
        "没能向 Broker 回报副本已就绪（{detail}）", "the Broker could not be told that the copy is ready ({detail})",
    ),
    "brain.code_left": (
        "旧副本删不掉，里面的内容不可用；{reason}",
        "an old copy could not be deleted, and its content must not be used; {reason}",
    ),
    # --- Phone notifications (ma_broker/scheduling/operator_notify.py) ---
    "notify.title": ("BrainSwat：{count} 条新消息", "BrainSwat: {count} new"),
    "notify.more": ("还有 {count} 条，打开 Studio 查看", "{count} more in Studio"),
    "notify.test_title": ("BrainSwat：测试消息", "BrainSwat: test message"),
    "notify.test_line": ("收到这条就说明通知已接通", "If you can read this, notifications work"),
    "notify.awaiting_approval": ("计划等你批准：{subject}", "A plan waits for your approval: {subject}"),
    "notify.plan_growth": (
        "计划变大，等你批准：{subject}（原计划 {planned} 个任务，已追加 {added} 个，这次再加 {waiting} 个）",
        "The plan grew and waits for your approval: {subject} (tasks planned: {planned}, added since: {added}, "
        "waiting now: {waiting})",
    ),
    "notify.review": ("等你验收：{subject}", "Waits for your review: {subject}"),
    "notify.needs_decision": ("等你决定：{subject}", "Needs your decision: {subject}"),
    "notify.merge_conflict": ("合并冲突：{subject}", "Merge conflict: {subject}"),
    "notify.failed_exhausted": ("任务失败，不再重试：{subject}", "Task failed, no retries left: {subject}"),
    "notify.run_paused": ("批次已暂停：{subject}", "Run paused: {subject}"),
    "notify.brain_message": ("Brain 给你发了消息：{subject}", "The Brain wrote to you: {subject}"),
    "notify.brain_stalled": ("Brain 停住了，要你唤醒：{subject}", "The Brain stopped and needs waking: {subject}"),
    "notify.executor_paused": ("执行者已暂停：{subject}", "Agent paused: {subject}"),
    "notify.pr_failed": ("PR 没有开成：{subject}", "The pull request failed: {subject}"),
    "notify.timer_rule_disabled": ("定时规则连续失败，已停用：{subject}", "Timer rule switched off after failures: {subject}"),
    "notify.timer_rule_blocked": ("定时规则没能开始工作：{subject}", "Timer rule could not start its work: {subject}"),
    "notify.run_completed": ("批次完成：{subject}", "Run finished: {subject}"),
    "notify.brain_quota": ("Brain 额度用完，恢复后自动继续：{subject}", "Brain out of quota, continues by itself: {subject}"),
    "notify.brain_stopped": ("Brain 连续失败，已停下：{subject}", "Brain stopped after repeated failures: {subject}"),
    "brain.turn_quota": (
        "额度用完了，{at}（UTC）后自动继续。CLI 的原话：{detail}",
        "Its quota is used up; it continues by itself after {at} UTC. The CLI said: {detail}",
    ),
    "brain.waking_auto": (
        "正在自动叫醒 Brain：停止后台会话，再续接同一会话",
        "Waking the Brain automatically: stopping the background session, then resuming the same session",
    ),
    "brain.waking": (
        "正在叫醒 Brain：停止后台会话，再续接同一会话",
        "Waking the Brain: stopping the background session, then resuming the same session",
    ),
    "brain.session_stopped": ("Claude 后台会话已停止", "The Claude background session is stopped"),
    "brain.session_running": ("Claude 后台会话正在运行", "The Claude background session is running"),
    "brain.session_conflict": (
        "Brain 会话被另一个终端打开，请改用 {attach}", "Another terminal has the Brain session open; use {attach} instead",
    ),
    "brain.restart_cap": (
        "Claude 后台会话每小时最多重拉 {limit} 次", "The Claude background session restarts at most {limit} times an hour",
    ),
    "brain.needs_trust": (
        "在 {workdir} 运行一次 claude 并接受信任", "Run claude once in {workdir} and accept the trust prompt",
    ),
    # --- Syncing a project from its source (serve_routes/live_sync.py) ---
    "memory.empty": ("笔记不能为空。", "A note cannot be empty."),
    "memory.too_long": ("一条笔记最多 {limit} 个字，这条有 {count} 个。", "A note has at most {limit} characters; this one has {count}."),
    "memory.not_found": ("这条笔记已经不在了。", "This note is gone."),
    "memory.full": ("这一层已经有 {limit} 条，到上限了：先删一条。", "This layer holds {limit} notes, which is its limit: delete one first."),
    "memory.duplicate": ("这一层已经有一条内容相同的笔记。", "Another note in this layer already says this."),
    "memory.same_layer": ("这条笔记已经在那一层了。", "The note is in that layer already."),
    "memory.no_suggestion": ("这条笔记没有待处理的建议。", "This note has no open suggestion."),
    "sync.no_source": ("项目没有可同步的来源。", "The project has no source to sync from."),
    "sync.no_code": ("项目 '{project_id}' 还没有代码", "Project '{project_id}' has no code yet"),
    "sync.busy": ("项目 '{project_id}' 正在同步", "Project '{project_id}' is already syncing"),
    "sync.verifying": ("上一次同步的合并还在 Worker 上验收", "The last sync's merge is still being verified on a Worker"),
    "sync.dir_gone": ("'{path}' 处已经没有目录了", "There is no directory at '{path}' any more"),
    # --- Where compiled instructions go (ma_studio/sync_engine.py) ---
    "sync.exec_file": (
        "每个任务开始时写入工作区的 {filename}（项目已提交同名文件时改经任务说明）",
        "Written to {filename} in the worktree when each task starts (via the task prompt when the project has its "
        "own file of that name)",
    ),
    "sync.exec_prompt": ("经任务说明（该 CLI 没有已知的说明文件）", "Via the task prompt (this CLI has no known instruction file)"),
    "sync.brain_session": (
        "随 Brain 的会话下发：新会话的第一条消息带上，画布改了以后下一回合再发",
        "With the Brain's session: in a new session's first message, and again with the next turn after the canvas changes",
    ),
    "upstream.busy": (
        "项目 '{project_id}' 与上游仓库之间已有一个操作在进行。",
        "Another upstream operation for project '{project_id}' is still running.",
    ),
    # --- Studio's local windows and env terminals (serve_routes/studio.py) ---
    "explorer.missing": ("目录不存在：{path}", "The directory does not exist: {path}"),
    "explorer.opened": ("已在文件资源管理器打开：{path}", "Opened in the file manager: {path}"),
    "explorer.hidden_desktop": (
        "当前 bswat serve 运行在隔离后台桌面 ({desktop})，系统窗口无法弹到前台；"
        "请在本机普通 PowerShell 终端运行 `bswat serve --no-local-worker` 即可正常弹出窗口。",
        "bswat serve runs on an isolated background desktop ({desktop}), so its windows cannot come to the front. "
        "Run `bswat serve --no-local-worker` in an ordinary PowerShell terminal on this machine instead.",
    ),
    "terminal.no_host": ("请先填写主机地址 / IP 再打开终端连接", "Fill in the host address or IP before opening a terminal"),
    "terminal.hidden_desktop": (
        "当前 bswat serve 运行在隔离后台桌面 ({desktop})，终端窗口无法弹到前台；"
        "请在本机普通 PowerShell 终端运行 bswat serve，或直接手动执行：{command}",
        "bswat serve runs on an isolated background desktop ({desktop}), so the terminal cannot come to the front. "
        "Run bswat serve in an ordinary PowerShell terminal on this machine, or run this yourself: {command}",
    ),
    "terminal.started": ("已启动终端尝试连接：{command}", "Started a terminal to connect: {command}"),
    # --- Probes: agent cards (ma_studio/prober.py) and envs from a Worker (ma_worker/env_mcp.py) ---
    "probe.unhosted": ("没有 Worker 托管环境 '{env_id}'，请把它绑定到一个 Worker", "No Worker hosts env '{env_id}'; bind it to a Worker"),
    "probe.worker_timeout": (
        "拨号超时：Worker `{node_id}` 未在 {seconds}s 内回报结果（请确认该 Worker 在线并已升级）",
        "Dial timed out: Worker `{node_id}` did not report within {seconds}s (check that it is online and up to date)",
    ),
    "probe.bad_port": ("无效端口: {port}", "Invalid port: {port}"),
    "probe.no_host": ("未配置主机地址", "No host address configured"),
    "probe.tcp_ok": ("TCP {host}:{port} 连通正常", "TCP {host}:{port} is reachable"),
    "probe.tcp_ok_banner": ("TCP {host}:{port} 连通正常 ({banner})", "TCP {host}:{port} is reachable ({banner})"),
    "probe.tcp_down": ("TCP {host}:{port} 不可达 ({error})", "TCP {host}:{port} is unreachable ({error})"),
    "probe.ago.seconds": ("{n} 秒前", "{n} s ago"),
    "probe.ago.minutes": ("{n} 分钟前", "{n} min ago"),
    "probe.ago.hours": ("{n} 小时前", "{n} h ago"),
    "probe.ago.days": ("{n} 天前", "{n} days ago"),
    "probe.nodes_unavailable": (
        "Broker 的 Worker 节点状态不可用，无法判断该 Worker 是否在线",
        "The Broker's Worker node status is unavailable, so whether this Worker is online is unknown",
    ),
    "probe.node_unknown": (
        "无法确定该执行器所在的 Worker 节点（连接端点应为 `<node_id>://<agent_id>`）",
        "Cannot tell which Worker node runs this executor (the endpoint should be `<node_id>://<agent_id>`)",
    ),
    "probe.node_missing": (
        "Broker 中没有 Worker 节点 `{node_id}`（尚未配对或已移除）",
        "The Broker has no Worker node `{node_id}` (not paired yet, or removed)",
    ),
    "probe.node_online": ("Worker `{node_id}` 在线 · 最近心跳 {ago}", "Worker `{node_id}` online · last heartbeat {ago}"),
    "probe.state.retired": ("已退役", "retired"),
    "probe.state.offline": ("离线", "offline"),
    "probe.node_never_seen": ("Worker `{node_id}` {state} · 从未收到心跳", "Worker `{node_id}` {state} · no heartbeat ever"),
    "probe.node_last_seen": (
        "Worker `{node_id}` {state} · 最后心跳 {seen}（{ago}）", "Worker `{node_id}` {state} · last heartbeat {seen} ({ago})",
    ),
    "probe.binary_found": ("本机可执行程序就绪: {path}", "Executable ready on this machine: {path}"),
    "probe.binary_missing": (
        "本机 PATH 未检测到 `{binary}`（可在右侧面板修改探活目标）",
        "`{binary}` is not on this machine's PATH (change the probe target in the side panel)",
    ),
    "probe.unknown_connector": ("未知连接器类型: {connector}", "Unknown connector type: {connector}"),
    "probe.env.local_ok": ("Worker 本机环境就绪 ({system} · {shell})", "Worker's local environment ready ({system} · {shell})"),
    "probe.env.inside_wsl": ("当前 Worker 本身运行在 WSL2 内部", "This Worker itself runs inside WSL2"),
    "probe.env.no_wsl": ("Worker 未检测到 wsl.exe", "The Worker found no wsl.exe"),
    "probe.env.wsl_ok": ("WSL `{distro}` 连通正常", "WSL `{distro}` is reachable"),
    "probe.env.wsl_failed": ("WSL 探活失败 (exit={code})", "WSL probe failed (exit={code})"),
    "probe.env.no_docker": ("Worker 未检测到 docker CLI", "The Worker found no docker CLI"),
    "probe.env.container": ("Docker 容器 `{container}` 状态: {status}", "Docker container `{container}` status: {status}"),
    "probe.env.docker_ok": ("Docker Engine {version} 就绪", "Docker Engine {version} ready"),
    "probe.env.docker_down": ("Docker Engine 不可用: {error}", "Docker Engine unavailable: {error}"),
    "probe.env.docker_error": ("Docker 探活异常: {error}", "Docker probe error: {error}"),
    "probe.env.no_host": ("未填写主机地址 / IP", "No host address or IP filled in"),
    "probe.env.ssh_ok": ("SSH 免密认证通过 ({via})", "SSH key authentication works ({via})"),
    "probe.env.ssh_denied": ("⚠️ SSH 免密未通 ({target}: {error})", "⚠️ SSH key authentication failed ({target}: {error})"),
    "probe.env.ssh_error": ("⚠️ SSH 检测异常 ({error})", "⚠️ SSH check error ({error})"),
    "probe.env.unsupported": ("暂不支持的环境类型: {env_type}", "Unsupported environment type: {env_type}"),
}


def normalize_lang(value: Any) -> str:
    """`zh` for any Chinese tag (`zh`, `zh-CN`), else `en`."""
    return "zh" if isinstance(value, str) and value.strip().lower().startswith("zh") else "en"


def current_lang() -> str:
    return _lang.get()


@contextlib.contextmanager
def use_lang(lang: str) -> Iterator[None]:
    """Render `tr()` in `lang` inside the block (tests, and work handed to a thread without the request's context)."""
    token = _lang.set(normalize_lang(lang))
    try:
        yield
    finally:
        _lang.reset(token)


def msg(key: str, **params: Any) -> dict[str, Any]:
    """A message to store or send: rendered later, in the reader's language."""
    if key not in MESSAGES:
        raise KeyError(f"Unknown message key: {key}")
    return {"key": key, "params": params}


def render(key: str, lang: str | None = None, **params: Any) -> str:
    template = MESSAGES[key][0 if normalize_lang(lang or current_lang()) == "zh" else 1]
    return template.format_map({name: text(value, lang) for name, value in params.items()})


def tr(key: str, **params: Any) -> str:
    """`key` in the current request's language (English outside a Studio request)."""
    return render(key, None, **params)


def text(value: Any, lang: str | None = None, fallback: str = "") -> str:
    """A stored or received message in `lang`: a `msg()` dict, a list of parts (joined with " · "), or plain text.

    A message this version cannot render (an unknown key from a newer peer, missing params) gives `fallback`."""
    if value is None:
        return fallback
    if isinstance(value, dict) and "key" in value:
        try:
            return render(str(value["key"]), lang, **dict(value.get("params") or {}))
        except (KeyError, IndexError, ValueError, TypeError):
            return fallback
    if isinstance(value, list):
        parts = [text(part, lang) for part in value]
        return fallback if any(not part for part in parts) else " · ".join(parts)
    return value if isinstance(value, str) else str(value)


def english(value: Any) -> str:
    return text(value, "en")


def localize(payload: Any, lang: str | None = None) -> Any:
    """A copy of `payload` where every `<field>_i18n` replaces `<field>` with its text in `lang`; the `_i18n` fields
    are dropped. A field whose message cannot be rendered keeps its stored text."""
    if isinstance(payload, list):
        return [localize(item, lang) for item in payload]
    if not isinstance(payload, dict):
        return payload
    out = {key: localize(value, lang) for key, value in payload.items() if not key.endswith("_i18n")}
    for key, value in payload.items():
        if key.endswith("_i18n"):
            field = key[: -len("_i18n")]
            out[field] = text(value, lang, fallback=str(out.get(field) or ""))
    return out


def columns(value: Any, limit: int = 500) -> tuple[str, str | None]:
    """A text column and its `_i18n` column: English text, and the message as JSON (None for plain text)."""
    if isinstance(value, (dict, list)):
        import json

        return english(value)[:limit], json.dumps(value, ensure_ascii=False)
    return ("" if value is None else str(value))[:limit], None


def received_json(value: Any, limit: int = 4000) -> str | None:
    """A message a peer sent (a `msg()` dict or a list of them) as JSON to store, or None when it is not one this
    version can render; the peer's plain text is then shown as it is."""
    import json

    def one(item: Any) -> bool:
        return isinstance(item, dict) and isinstance(item.get("key"), str) and isinstance(item.get("params", {}), dict)

    if not (one(value) or (isinstance(value, list) and value and all(one(item) for item in value))):
        return None
    if not text(value, "en") or not text(value, "zh"):
        return None
    encoded = json.dumps(value, ensure_ascii=False)
    return encoded if len(encoded) <= limit else None


def stored(plain: Any, i18n_json: Any, lang: str | None = None) -> Any:
    """A stored column's text in `lang`: its message (JSON) when there is one, else the plain text as stored."""
    if not i18n_json:
        return plain
    import json

    try:
        value = json.loads(i18n_json) if isinstance(i18n_json, str) else i18n_json
    except ValueError:
        return plain
    return text(value, lang, fallback=plain or "")


def placeholders(template: str) -> set[str]:
    return {field.split(".")[0].split("[")[0] for _, field, _, _ in string.Formatter().parse(template) if field}


class LanguageMiddleware:
    """Pure ASGI: the request's `X-BSwat-Lang` header becomes the language of `tr()` for that request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        lang = "en"
        for name, value in scope.get("headers") or ():
            if name == b"x-bswat-lang":
                lang = normalize_lang(value.decode("latin-1"))
        token = _lang.set(lang)
        try:
            await self.app(scope, receive, send)
        finally:
            _lang.reset(token)
