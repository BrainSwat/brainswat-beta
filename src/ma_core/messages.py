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
    # --- Automatic team (ma_core/serve_routes/live_team.py) ---
    "team.no_node": ("本机的 Worker 还没有就绪，请稍后再试", "This machine's Worker is not ready yet; try again shortly"),
    "team.no_agents": (
        "这台电脑上没有可用的 Agent。请先安装并登录至少一个：Claude Code、Codex、AGY 或 DeepSeek Harness",
        "This computer has no usable Agent. Install and sign in to at least one: Claude Code, Codex, AGY or DeepSeek Harness",
    ),
    "team.busy": ("正在为这个项目组队", "A team is already being set up for this project"),
    "team.agents_offline": (
        "等不到这些 Agent 上线：{agents}", "These Agents did not come online: {agents}",
    ),
    "team.planner_failed": ("规划者 {agent} 没有接通：{reason}", "The orchestrator {agent} could not be connected: {reason}"),
    "team.last_planner": ("它是唯一的规划者。先让另一个 Agent 来规划", "It is the only orchestrator. Let another Agent plan first"),
    "team.planner_has_runs": (
        "{agent} 还有没做完的批次。等它做完或停止后再改", "{agent} still has unfinished work. Wait for it, or stop it, first",
    ),
    "team.planner_elsewhere": (
        "它所在的电脑是用连接命令接入的，不能在这里让它规划。让那台电脑加入这台电脑，它就可以",
        "Its computer was connected with a command, so it cannot be made the orchestrator here. It can once that computer "
        "joins this one",
    ),
    "team.planner_offline": (
        "它所在的电脑现在没有连接。等那台电脑连上再试", "Its computer is not connected now. Try again once it is",
    ),
    "team.planner_signed_out": (
        "它还没有登录。先在它所在的电脑上登录", "It is not signed in. Sign in on its own computer first",
    ),
    "team.cannot_plan": (
        "它不能规划。能规划的有 Claude Code、Codex、AGY 和 DeepSeek Harness",
        "It cannot plan. Claude Code, Codex, AGY and DeepSeek Harness can",
    ),
    "team.cannot_plan_elsewhere": (
        "它在另一台电脑上，不能为这台电脑规划。那台电脑上能规划的有 Claude Code、Codex 和 DeepSeek Harness",
        "It is on another computer and cannot plan for this one. Claude Code, Codex and DeepSeek Harness on that computer can",
    ),
    "team.timeout": ("等待超时", "timed out"),
    "team.copy_same": ("不能照搬自己的团队", "A project cannot take over its own team"),
    "team.copy_missing": ("找不到要照搬的项目", "The project to copy from was not found"),
    "team.copy_no_team": (
        "「{project}」没有可以照搬的团队：它还没有团队，或者里面的 Agent 都不在了",
        "“{project}” has no team to take over: it has none yet, or none of its agents exists any more",
    ),
    "team.copy_has_team": (
        "这个项目已经有团队了，没有改动它", "This project already has a team; nothing was changed",
    ),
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
        "项目还没有验收命令，合入 {branch} 前没有东西能检查它。先在项目的设置里填「验收命令」。",
        "The project has no check command, so nothing would test the result before it goes into {branch}. "
        "Name one in the project's settings first.",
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
    "import.no_commits": (
        "这个 Git 仓库还没有提交，先提交一次。",
        "This Git repository has no commits yet. Commit once first.",
    ),
    "import.detached": (
        "这个 Git 仓库现在不在任何分支上，先切到一个分支。",
        "This Git repository is not on a branch. Check out a branch first.",
    ),
    "import.timeout": (
        "读取代码用了超过 {minutes} 分钟，已停止。如果文件夹在网络盘上，先复制到本机再打开。",
        "Reading the code took more than {minutes} minutes and was stopped. If the folder is on a network drive, copy "
        "it to this computer first.",
    ),
    "import.no_folder": (
        "这台电脑上没有这个文件夹：{path}",
        "This computer has no such folder: {path}",
    ),
    "import.too_wide": (
        "这是主目录或者整个磁盘，不能当成一个项目。选里面放代码的那个文件夹。",
        "This is a home folder or a whole drive, not one project. Choose the folder inside it that holds the code.",
    ),
    "import.keys": (
        "这个文件夹里有密钥文件：{names}",
        "This folder holds key files: {names}",
    ),
    "import.several": (
        "这个文件夹里有 {count} 个 Git 仓库。",
        "This folder holds {count} Git repositories.",
    ),
    "import.folder_slow": (
        "这个位置没有回应，可能是断开的网络盘。",
        "This place does not answer. It may be a disconnected network drive.",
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
    "terminal.no_resume": (
        "这种 Agent（{type}）的会话不能在终端里接着用", "A session of this kind of agent ({type}) cannot be continued in a terminal",
    ),
    "terminal.none": ("没有找到可用的终端程序", "No terminal program was found"),
    "terminal.unsupported": ("{system} 上还不支持弹出终端", "Opening a terminal is not supported on {system} yet"),
    # --- Dispatch and run actions (serve_routes/live_runs.py, ma_broker/scheduling/) ---
    "dispatch.no_verification": (
        "没有验证命令，Harness 无法判定是否通过", "No verification commands: the Harness cannot decide whether the task passed",
    ),
    "task_note.empty": ("请写下要对它说的话", "Write what you want to say to it"),
    "task_note.too_long": ("太长了，最多 {limit} 个字符", "Too long: at most {limit} characters"),
    "task_note.no_room": (
        "这个任务的说明已经写满了。等它做完再说，或者开一个新任务。",
        "This task's request is full. Say it when the agent has finished, or start a new task.",
    ),
    "task_note.not_working": (
        "它刚做完这一轮，这句话还没有发出。看一眼结果，再发一次。",
        "It has just finished, so this was not sent. Look at the result, then send it again.",
    ),
    "task_note.passed_on": ("这句话已经发给它了，不能撤回", "It has already been passed on, so it cannot be taken back"),
    "dispatch.direct_empty": ("请写下要它做什么", "Say what it should do"),
    "dispatch.direct_too_long": ("太长了，最多 {limit} 个字符", "Too long: at most {limit} characters"),
    "dispatch.direct_no_checks": (
        "这个项目没有验收命令，做完后没有检查。请先设置验收命令，或确认不经检查也可以。",
        "This project has no check commands, so nothing would test the work. Set them first, or confirm that it may go "
        "without checks.",
    ),
    "dispatch.agent_not_chosen": (
        "这个对话的设置里没有选 {agent}", "The settings of this conversation leave {agent} out",
    ),
    "dispatch.agent_not_on_canvas": (
        "{agent} 不在这个项目当前的画布上，或者没有连线让它修改这个项目",
        "{agent} is not on this project's current canvas, or no line there lets it change the project",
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
    # --- F85: undoing an accepted task (scheduling/task_undo.py). The first ones are whole answers to "why not?" ---
    "undo.archived": ("项目已归档。", "The project is archived."),
    "undo.running": ("正在处理，稍等一下。", "It is under way already."),
    "undo.other_open": ("另一个任务正在撤销，等它结束再来。", "Another task is being undone. Try again when that has ended."),
    "undo.not_undone": ("它没有被撤销，或者已经重新做了。", "It is not undone, or it is being done again already."),
    "undo.by_agent": ("它是由 Agent 去掉的，不能直接放回来。可以再做一次。", "An agent took it out, so it cannot simply be put back. You can have it done again."),
    "undo.merged_nothing": ("它没有改动项目，没什么可撤销的。", "It changed nothing in the project, so there is nothing to undo."),
    "undo.not_accepted": ("它还没有合入，或者已经撤销了。", "It is not merged, or it is undone already."),
    "undo.brought_yours": ("它带进来的是你自己的新改动，不能撤销。", "It brought your own new changes in, so it cannot be undone."),
    "undo.took_out": ("它是替你去掉另一个任务的改动的，不能撤销。", "It took another task's change out for you, so it cannot be undone."),
    "undo.with_agent": ("已经交给 Agent 去掉了，等它做完。", "An agent is taking it out already."),
    "undo.not_there": ("现在的代码里没有它的改动了。", "Its change is not in the present code."),
    "undo.delivering": ("正在交付，等它结束再撤销。", "A delivery is under way. Undo it when that has ended."),
    "undo.in_pull_request": (
        "它的改动已经随 Pull Request 发出去了，这里撤不回来。要去掉它，就派一个新任务。",
        "Its change went out with a pull request, so it cannot be undone here. To take it out, hand over a new task.",
    ),
    "undo.in_folder": (
        "它的改动已经写回你的文件夹，这里撤不回来。要去掉它，就派一个新任务。",
        "Its change is in your folder already, so it cannot be undone here. To take it out, hand over a new task.",
    ),
    "undo.in_branch": (
        "它的改动已经在你的分支 {branch} 上，这里撤不回来。要去掉它，就派一个新任务。",
        "Its change is on your branch {branch} already, so it cannot be undone here. To take it out, hand over a new task.",
    ),
    "undo.on_node": (
        "它的改动已经送回项目所在的电脑，这里撤不回来。要去掉它，就派一个新任务。",
        "Its change went back to the project's computer, so it cannot be undone here. To take it out, hand over a new task.",
    ),
    "undo.in_place": (
        "它的改动已经交付到「{folder}」，这里撤不回来。要去掉它，就派一个新任务。",
        "Its change was delivered to “{folder}”, so it cannot be undone here. To take it out, hand over a new task.",
    ),
    "undo.cannot_tell": (
        "看不出它的改动是不是已经在你的仓库里，所以先不撤销。", "It is not clear whether your repository has its change already, so it is not undone.",
    ),
    "undo.delivery_waits": ("正在撤销一个任务，等它结束再交付。", "A task is being undone. Deliver when that has ended."),
    "undo.stale_branch": (
        "它接着的是已经撤销的改动，合入会少一部分。请让它从头再做一次。",
        "It goes on from a change that was undone, so a part would be missing. Have it done again from scratch.",
    ),
    "undo.redo_from_base": (
        "这次的改动已经撤销，不能接着它的代码做，只能从现在的代码重新开始。",
        "This attempt's change was undone, so nothing can go on from its code. Start from the present code instead.",
    ),
    "undo.operator_only": (
        "任务 '{task_id}' 是操作员撤销的；只有操作员能让它再做一次",
        "The operator undid task '{task_id}'; only the operator has it done again",
    ),
    "undo.git_failed": ("没能去掉它的改动，什么都没变。", "Its change could not be taken out. Nothing was changed."),
    "undo.no_worker": ("没有在线的电脑能跑检查，什么都没变。", "No computer is online to run the checks. Nothing was changed."),
    "undo.check_did_not_run": ("检查没能跑完，什么都没变。", "The checks could not be run to the end. Nothing was changed."),
    "undo.check_failed": ("去掉它以后检查没通过，所以什么都没变。", "Without it the checks fail, so nothing was changed."),
    "undo.kept_moving": ("一直有新的改动合入，这次没撤成。请再试一次。", "New changes kept coming in, so nothing was undone. Try again."),
    "undo.nothing_to_hand_over": ("没有要交给 Agent 的撤销。", "There is no undo to hand to an agent."),
    "undo.agent_may_not": ("'{agent}' 不能改这个项目的代码。", "'{agent}' may not change this project's code."),
    "undo.helper_title": ("去掉「{title}」的改动", "Take out the change of “{title}”"),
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
    "files.gone": ("这个文件已经不在了", "This file is no longer there"),
    "files.too_large": ("文件超过 {limit} MB，发不了", "The file is larger than {limit} MB and cannot be sent"),
    "files.empty": ("这个文件是空的", "This file is empty"),
    "files.sent": ("这个文件已经发出去了，拿不回来", "This file was sent already and cannot be taken back"),
    "files.too_many": ("一条消息最多带 {limit} 个文件", "A message takes at most {limit} files"),
    "files.not_there": (
        "有个文件已经不在或已经发过了，去掉它再发一次", "One of the files is gone or was sent already; take it out and send again",
    ),
    "files.too_old": (
        "规划者那台电脑上的 BrainSwat 太旧，收不了文件，先更新它",
        "BrainSwat on the orchestrator's computer is too old to get files; update it first",
    ),
    "files.own_session": (
        "规划者是你自己开的会话，文件送不过去；直接放进那个窗口",
        "The orchestrator is a session that you opened yourself, and files do not get there; put them into that window",
    ),
    "brain.turn_stopped": ("你让它停下了", "You stopped it"),
    "brain.file_missing": (
        "⚠️ 文件 {name} 没能送到规划者那里：{reason}", "⚠️ The file {name} did not reach the orchestrator: {reason}",
    ),
    "brain.new_session": (
        "它原来的会话接不上了，这一轮用一个新会话", "Its session cannot be continued; this turn runs in a new one",
    ),
    "brain.turn_left": (
        "⚠️ 停止时有进程没能确认已结束，可能还在运行", "⚠️ Not every process could be confirmed to have ended; one may still run",
    ),
    "brain.stood_down": ("已不再规划", "It no longer orchestrates"),
    "brain.token_ended": (
        "它已不再规划。在它的卡片上重新打开「也当规划者」", "It no longer orchestrates. Switch “Orchestrates too” on again on its card",
    ),
    "brain.handed_over": ("它离线时，对话交给了别的规划者", "Its conversation went to another orchestrator while it was offline"),
    "brain.worker_restarted": (
        "Worker 重启，这一轮被中断，租约已释放", "The Worker restarted and interrupted this turn; its lease was released",
    ),
    "brain.turn_circuit": (
        "连续 {failures} 轮失败，已熔断，重新开启托管后恢复。最后一次：{detail}",
        "{failures} turns failed in a row and the circuit breaker is open; switch managed mode on again to resume. "
        "Last failure: {detail}",
    ),
    "brain.turn_sign_in": (
        "登录或 API Key 没有被接受，已停下。重新登录后再继续：{detail}",
        "Its sign-in or API key was not accepted, so it stopped. Sign in again, then let it go on: {detail}",
    ),
    "brain.retry_operator": ("已叫醒，再试一次", "Woken; trying once more"),
    "brain.retry_model": ("模型已更换，再试一次", "The model was changed; trying once more"),
    "brain.retry_balance": ("账户又有余额了，再试一次", "The account has a balance again; trying once more"),
    "brain.retry_quota": ("额度恢复了，继续", "Its quota is back; going on"),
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
    # --- Tasks of a project with several code sources (scheduling/task_scope.py, review.py) ---
    "scope.no_source": (
        "任务 '{task_id}' 的范围（{paths}）不在任何一个代码来源里。这个项目的文件夹有：{folders}。请让路径以其中一个开头，例如 '{example}'",
        "The scope of task '{task_id}' ({paths}) lies in none of the project's code sources. Its folders are: {folders}. "
        "Start the paths with one of them, for example '{example}'",
    ),
    "scope.source_removed": (
        "任务 '{task_id}' 的范围（{paths}）属于已经移出这个项目的代码来源：{removed}。现在的文件夹有：{folders}。"
        "请把那个来源加回来，或者另发一个新任务",
        "The scope of task '{task_id}' ({paths}) belongs to a code source that was removed from this project: {removed}. "
        "Its folders now are: {folders}. Add that source again, or start a new task",
    ),
    "review.outside_sources": (
        "不能验收任务 '{task_id}'：它改了 {count} 个不在任何代码来源里的文件（{files}），这些文件没有地方可以交付。"
        "请打回，让它把改动放进这些文件夹之一，或删掉这些文件：{folders}",
        "Task '{task_id}' cannot be accepted: files it changed outside every code source: {count} ({files}). They could be "
        "delivered nowhere. Reject it and ask for the changes inside one of these folders, or for those files to be removed: "
        "{folders}",
    ),
    "review.sources_unreadable": (
        "不能验收任务 '{task_id}'：读不到它的分支 {branch}，无法确认改动都在代码来源里。请重试这个任务",
        "Task '{task_id}' cannot be accepted: its branch {branch} could not be read, so nothing shows that its changes lie "
        "inside the code sources. Retry the task",
    ),
    # --- Notifications on the phone and in Windows (ma_broker/scheduling/operator_notify.py) ---
    "notify.title": ("BrainSwat：{count} 条新消息", "BrainSwat: {count} new"),
    "notify.more": ("还有 {count} 条，打开 Studio 查看", "{count} more in Studio"),
    "notify.desktop_title": ("{count} 条新消息", "{count} updates"),
    "notify.desktop_title_in": ("{project}：{count} 条新消息", "{project}: {count} updates"),
    "notify.desktop_more": ("还有 {count} 条", "{count} more"),
    "notify.test_title": ("BrainSwat：测试消息", "BrainSwat: test message"),
    "notify.test_line": ("收到这条就说明通知已接通", "If you can read this, notifications work"),
    "notify.awaiting_approval": ("计划等你批准：{subject}", "A plan waits for your approval: {subject}"),
    "notify.plan_growth": (
        "计划变大，等你批准：{subject}（原计划 {planned} 个任务，已追加 {added} 个，这次再加 {waiting} 个）",
        "The plan grew and waits for your approval: {subject} (tasks planned: {planned}, added since: {added}, "
        "waiting now: {waiting})",
    ),
    "notify.review": ("等你验收：{subject}", "Waits for your review: {subject}"),
    "notify.permission": ("等你同意权限：{subject}", "Waits for your permission: {subject}"),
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
    "memory.no_undo": ("撤销不了了：这条笔记后来又变过，或者已经过了几分钟。", "This can no longer be undone: the note has changed since, or a few minutes have passed."),
    "memory.no_suggestion": ("这条笔记没有待处理的建议。", "This note has no open suggestion."),
    # --- Skills (ma_core/skills.py, scheduling/skills.py) ---
    "skills.none": ("里面没有技能：找不到 SKILL.md。", "There is no skill in it: no SKILL.md was found."),
    "skills.no_folder": ("找不到这个文件夹：{path}", "The folder is not there: {path}"),
    "skills.unreadable": ("读不了：{error}", "It cannot be read: {error}"),
    "skills.too_big": (
        "{where} 太大了。一个技能最多 {files} 个文件，共 {megabytes} MB。",
        "{where} is too large. A skill has at most {files} files and {megabytes} MB.",
    ),
    "skills.too_many": ("里面的技能超过 {count} 个。请选小一点的范围。", "There are more than {count} skills in it. Choose a smaller part."),
    "skills.too_wide": ("这个文件夹太大了。请直接选技能所在的文件夹。", "This folder is too large. Choose the folder of the skill itself."),
    "skills.link": (
        "里面有链接，不能添加：{path}。链接可能指向文件夹外面。",
        "It holds a link, so it cannot be added: {path}. A link may lead out of the folder.",
    ),
    "skills.bad_path": ("有个文件名在别的电脑上用不了：{path}", "One file name cannot be used on every computer: {path}"),
    "skills.not_text": ("{where} 里的 SKILL.md 不是 UTF-8 文字。", "The SKILL.md in {where} is not UTF-8 text."),
    "skills.no_name": ("{where} 没有能用的名字：要有英文字母或数字。", "{where} has no usable name: it needs letters a to z or digits."),
    "skills.no_description": (
        "{where} 没有写说明（description）。Agent 靠它决定什么时候用。",
        "{where} has no description. Agents go by it to decide when to use the skill.",
    ),
    "skills.look_again": ("内容已经不在手边了，请再读取一次。", "The content is no longer at hand. Read it once more."),
    "skills.name_taken": ("这个项目里已经有叫 {name} 的技能了。先移除那一个。", "This project already has a skill called {name}. Remove that one first."),
    "skills.full": ("一个项目最多 {count} 个技能。", "A project can have at most {count} skills."),
    "skills.gone": ("这个技能已经不在了。", "This skill is gone."),
    "skills.moved": ("原来的地方已经没有这个技能了。现在用的这一份不受影响。", "The skill is no longer where it came from. The copy in use is not affected."),
    "skills.not_here": (
        "这一轮没有带上勾选的技能：规划者在你自己的文件夹里工作，Codex 只能从那里读，BrainSwat 不往里面放东西。",
        "The ticked skills were left out of this turn: the planner works in a folder of yours, Codex reads them only from there, and BrainSwat puts nothing into it.",
    ),
    "skills.in_project": (
        "项目代码里已经有 {path}，放不下勾选的同名技能。请给其中一个改名。",
        "The project's code already holds {path}, so the ticked skill of that name has no place. Rename one of them.",
    ),
    "skills.not_fetched": ("没有拿到勾选的技能：{error}", "The ticked skills could not be fetched: {error}"),
    "skills.not_for": ("{agent} 用不了添加的技能。", "{agent} cannot use skills that you add."),
    "batch.no_base": (
        "没有记下这个项目的代码是从哪个版本来的，所以列不出这一批的改动。",
        "The version this project's code came from is not recorded, so the changes of this batch cannot be listed.",
    ),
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
    # --- A project's folder in the file manager (serve_routes/live_folder.py) ---
    "sign_in.elsewhere": (
        "只能在运行 BrainSwat 的那台电脑上，用它的浏览器登录", "Signing in works only in a browser on the computer that runs BrainSwat",
    ),
    "sign_in.hidden_desktop": (
        "BrainSwat 运行在看不到的后台桌面上，打不开登录页。请在终端里登录",
        "BrainSwat runs on a hidden background desktop, so it cannot open the sign-in page. Sign in from a terminal",
    ),
    "sign_in.no_browser": ("这台电脑上没有能打开的浏览器", "No browser can be opened on this computer"),
    "folder.none": ("这个项目没有对应的本机文件夹", "This project has no folder on this computer"),
    "folder.other_computer": ("文件夹在另一台电脑上", "The folder is on another computer"),
    "folder.remote_browser": (
        "只能在运行 BrainSwat 的那台电脑上打开文件夹", "The folder can be opened only on the computer that runs BrainSwat",
    ),
    "folder.missing": ("找不到这个文件夹：{path}", "The folder is not there: {path}"),
    "folder.no_file_manager": ("这台电脑上没有能打开的文件管理器", "No file manager can be opened on this computer"),
    "folder.notepad": ("记事本", "Notepad"),
    "folder.no_editor": ("这台电脑上没有找到 VS Code 或 Cursor", "Neither VS Code nor Cursor was found on this computer"),
    "folder.no_file": (
        "你的文件夹里没有 {path}。Agent 新写的文件，交付以后才会在那里。",
        "{path} is not in your folder. A file an agent added gets there when it is delivered.",
    ),
    "folder.editor_failed": ("没能打开 {editor}：{error}", "Could not open {editor}: {error}"),
    "folder.failed": ("没能打开文件管理器：{error}", "Could not open the file manager: {error}"),
    # --- Choosing a folder in the system's own dialog (serve_routes/live_open_folder.py) ---
    "folder_dialog.title": ("选择项目文件夹", "Choose the project's folder"),
    "folder_dialog.choose": ("选这个文件夹", "Choose this folder"),
    "folder_dialog.remote": (
        "只能在运行 BrainSwat 的那台电脑上打开选文件夹的窗口",
        "The window for choosing a folder opens only on the computer that runs BrainSwat",
    ),
    "folder_dialog.none": ("这台电脑没有能用的选文件夹窗口", "This computer has no window for choosing a folder"),
    "folder_dialog.open": ("选文件夹的窗口已经打开了，在别的窗口后面找一下", "The window for choosing a folder is open already. Look behind the other windows"),
    "folder_dialog.failed": ("没能打开选文件夹的窗口：{error}", "The window for choosing a folder did not open: {error}"),
    # --- Probes: agent cards (ma_studio/prober.py) and envs from a Worker (ma_worker/env_mcp.py) ---
    "probe.unhosted": ("没有 Worker 托管环境 '{env_id}'，请把它绑定到一个 Worker", "No Worker hosts env '{env_id}'; bind it to a Worker"),
    "probe.worker_timeout": (
        "现在没法检查：Worker `{node_id}` 在 {seconds} 秒内没有回答，请看看那台电脑是否在线",
        "It could not be checked now: Worker `{node_id}` did not answer within {seconds} s. See whether its computer is online",
    ),
    "probe.worker_failed": (
        "现在没法检查：Worker `{node_id}` 没能完成这次检查（{reason}）",
        "It could not be checked now: Worker `{node_id}` could not carry out the check ({reason})",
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
    "probe.env.no_ssh": ("这台电脑上没有 ssh 程序", "This computer has no ssh program"),
    "probe.env.login.denied": (
        "能连上 {target}，但登录被拒绝：它不认这台电脑的密钥",
        "{target} answers but refuses the login: it accepts none of this computer's keys",
    ),
    "probe.env.login.too_many_keys": (
        "能连上 {target}，但登录被拒绝：试过的密钥太多，请在 ~/.ssh/config 里指定用哪一把",
        "{target} answers but refuses the login after too many keys: name the one to use in ~/.ssh/config",
    ),
    "probe.env.login.key_permissions": (
        "登录 {target} 失败：别的用户也能读私钥文件，所以 ssh 不用它",
        "The login to {target} failed: other users can read the private key file, so ssh does not use it",
    ),
    "probe.env.login.host_key": (
        "登录 {target} 失败：它的主机密钥和这台电脑在 ~/.ssh/known_hosts 里记下的不一样",
        "The login to {target} failed: its host key is not the one this computer has noted in ~/.ssh/known_hosts",
    ),
    "probe.env.login.jump_denied": (
        "连不上 {target}：中间那台服务器拒绝了登录", "{target} cannot be reached: the server in between refuses the login",
    ),
    "probe.env.login.unknown_name": ("连不上 {target}：找不到这个名字的地址", "{target} cannot be reached: the name has no address"),
    "probe.env.login.refused": (
        "连不上 {target}：它拒绝连接，那里可能没有运行 SSH 服务",
        "{target} cannot be reached: it refuses the connection, so there may be no SSH server running",
    ),
    "probe.env.login.silent": ("连不上 {target}：它没有回答", "{target} cannot be reached: it does not answer"),
    "probe.env.login.closed": (
        "登录 {target} 失败：还没登录，连接就断了", "The login to {target} failed: the connection was closed before it",
    ),
    "probe.env.login.slow": ("登录 {target} 失败：10 秒内没有完成", "The login to {target} failed: it took longer than 10 s"),
    "probe.env.login.no_shell": (
        "能登录 {target}，但它没有执行测试命令", "{target} accepts the login but did not run the test command",
    ),
    "probe.env.login.other": ("登录 {target} 失败：{error}", "The login to {target} failed: {error}"),
    # The next two are only sent by Workers older than 0.6.0.
    "probe.env.ssh_denied": ("⚠️ SSH 免密未通 ({target}: {error})", "⚠️ SSH key authentication failed ({target}: {error})"),
    "probe.env.ssh_error": ("⚠️ SSH 检测异常 ({error})", "⚠️ SSH check error ({error})"),
    "probe.env.unsupported": ("暂不支持的环境类型: {env_type}", "Unsupported environment type: {env_type}"),
    # --- Several code sources in one project (scheduling/source_items.py, serve_routes/live_sources.py) ---
    "folder.several": (
        "这个项目的代码来自几个地方，没有单独一个文件夹", "This project's code comes from several places, not one folder",
    ),
    "project.archive_open_delivery": (
        "这个项目还有没完成的交付，请先完成或取消它", "This project has an unfinished delivery; finish or cancel it first",
    ),
    "sources.one_only": (
        "这个项目的代码来自几个地方，这个操作只适用于只有一个来源的项目",
        "This project's code comes from several places; this works only for a project with one source",
    ),
    "sources.pr_per_source": (
        "这个项目的代码来自几个地方，请分别设置每个来源的 PR",
        "This project's code comes from several places; set up pull requests for each source",
    ),
    "sources.not_found": ("没有这个代码来源", "There is no such code source"),
    "sources.folder_no_pr": (
        "普通文件夹没有 PR：交付时直接写回文件", "A plain folder has no pull requests: delivery writes the files back",
    ),
    "sources.at_least_two": ("至少要有两个来源", "At least two sources are needed"),
    "sources.last_one": ("不能移除最后一个来源", "The last source cannot be removed"),
    "sources.delivery_open": (
        "有一次交付还没完成，请先完成或取消它", "A delivery is not finished; finish or cancel it first",
    ),
    "sources.same_place": ("'{place}' 出现了两次", "'{place}' is listed twice"),
    "sources.bad_place": (
        "请填写文件夹的完整路径，或不带用户名和令牌的 Git 地址",
        "Give a folder's full path, or a Git address without a user name or token",
    ),
    "sources.bad_branch": ("分支名不可用：{branch}", "This branch name cannot be used: {branch}"),
    "sources.name_empty": ("请填写文件夹名", "Enter a folder name"),
    "sources.name_long": ("文件夹名最多 {max} 个字符", "A folder name can have at most {max} characters"),
    "sources.name_characters": (
        "文件夹名里不能有这个字符：{character}", "A folder name cannot contain this character: {character}",
    ),
    "sources.name_edge": (
        "文件夹名不能以空格或“-”开头，也不能以空格或“.”结尾",
        "A folder name cannot start with a space or '-', or end with a space or '.'",
    ),
    "sources.name_reserved": (
        "'{name}' 是系统或 Git 保留的名字，请换一个", "'{name}' is reserved by the system or by Git; choose another name",
    ),
    "sources.name_taken": (
        "已经有叫 '{name}' 的文件夹（不分大小写）", "There is already a folder called '{name}' (upper and lower case count as the same)",
    ),
    "sources.why.nowhere": (
        "代码是推送进来的，没有可以交付的地方", "The code was pushed here, so there is nowhere to deliver it to",
    ),
    "sources.why.no_record": ("还没有记录代码来自哪里", "Where the code came from is not recorded"),
    "sources.why.land": ("检查通过后合入 {branch}", "Merged into {branch} once the checks pass"),
    "sources.why.node_export": ("送回它所在的那台电脑", "Taken back to the computer it came from"),
    "sources.why.write_back": ("普通文件夹：改动直接写回文件", "A plain folder: the changes are written back to its files"),
    "sources.why.missing": ("找不到这个文件夹：{path}", "The folder is not there: {path}"),
    "sources.why.now_git": (
        "打开时是普通文件夹，现在是 Git 仓库了：{path}", "It was opened as a plain folder and is a Git repository now: {path}",
    ),
    "sources.why.pull_request": ("向 {repository} 提一个 PR", "Opens a pull request in {repository}"),
    "sources.why.pr_off": ("这个来源关掉了 PR，改为写到新分支", "Pull requests are off for this source, so it gets a new branch"),
    "sources.why.not_github": ("它不在 GitHub 上，所以写到新分支", "It is not on GitHub, so it gets a new branch"),
    "sources.why.not_connected": ("还没有连接 GitHub，所以写到新分支", "GitHub is not connected, so it gets a new branch"),
    "sources.why.no_credential": ("还没有 {host} 的登录或令牌", "There is no login or token for {host} yet"),
    "sources.why.at_delivery": (
        "交付时才能确定：如果 {repository} 已有本地分支的提交，就提 PR，否则写到本地新分支",
        "Known only at delivery: a pull request if {repository} already has the local branch's commits, else a new local branch",
    ),
    # --- Permission levels (scheduling/task_permission.py) ---
    "permission.full_needs_confirm": (
        "这会让它不受限制地使用这台电脑，需要你再确认一次", "This lets the agent use this computer without limits; confirm it once more",
    ),
    "permission.which_project": (
        "请说明是哪个项目（需要 project_id）：Agent 能做到哪一步，每个项目分别设置",
        "Say which project (project_id is required): how much an agent may do is set for each project",
    ),
    "permission.unknown_project": ("没有项目 '{project_id}'", "There is no project '{project_id}'"),
    "permission.not_waiting": ("这个任务已经不在等你同意了", "This task is not waiting for your permission any more"),
    "permission.at_ceiling": (
        "它要的没有超过这个 Agent 的上限，不需要调低", "The task asks for no more than this agent may do, so there is nothing to lower",
    ),
    "permission.stays_read_only": (
        "这个任务只看不改，中途不能放宽。要改代码，请另派一个任务",
        "This task only looks and changes nothing, and that cannot change midway. For work that changes files, start another task",
    ),
    "permission.stays_writable": (
        "这个任务要改代码，中途不能变成只看不改", "This task changes files; it cannot become one that only looks midway",
    ),
    # --- Reading the places code comes from (scheduling/source_places.py, serve_routes/live_source_imports.py) ---
    "places.of_folder": ("{folder}：{reason}", "{folder}: {reason}"),
    "places.not_synced": ("什么都没有改。{reasons}", "Nothing was changed. {reasons}"),
    "places.not_opened": ("项目没有打开，什么都没有留下。{reason}", "The project was not opened, and nothing of it was kept. {reason}"),
    "places.stopped": ("BrainSwat 中途停了，请再打开一次。", "BrainSwat stopped in the middle. Open the project again."),
    "places.too_slow": ("用了太久，已停止。", "It took too long and was stopped."),
    "places.internal": ("出了意外的错误（{error}）。", "Something unexpected went wrong ({error})."),
    "places.kept_moving": (
        "同步时项目一直在变，什么都没有改。请再试一次。", "The project kept changing during the sync. Nothing was changed; try again.",
    ),
    "places.up_to_date": ("每个来源的最新代码都已经在项目里了。", "The project has the newest code of every source."),
    "places.ask_host": ("同步时才会去看远端有没有新代码。", "The remote repository is asked for new code only when you sync."),
    "places.name_needed": ("请给项目起个名字（最多 120 个字符）。", "Give the project a name (at most 120 characters)."),
    "places.list_needed": ("请列出要打开的地方。", "List the places to open."),
    "places.too_many": ("一个项目最多 {max} 个来源。", "A project can have at most {max} sources."),
    "places.key_needed": ("缺少 idempotency_key。", "An idempotency_key is needed."),
    "places.key_used": (
        "这个 idempotency_key 已经用来打开过别的来源，请换一个。", "This idempotency_key was used to open other sources; take a new one.",
    ),
    "places.no_job": ("没有这个打开任务，或者它的记录已经清掉了。", "There is no such job, or its record is gone."),
    "places.other_computer": (
        "现在只能把 BrainSwat 所在这台电脑上的文件夹和 Git 地址放在一起打开，别的电脑上的还不行。",
        "Only folders on the computer that runs BrainSwat and Git addresses can be opened together, not ones on another computer yet.",
    ),
    "places.unreadable": ("读不了这个地方：{error}", "This place cannot be read: {error}"),
    "places.git_failed": ("Git 没有成功：{detail}", "Git failed: {detail}"),
    "places.not_git": ("打开时是 Git 仓库，现在不是了：{path}", "It was opened as a Git repository and is none now: {path}"),
    "places.no_branch": ("没有这个分支：{branch}", "There is no branch called {branch}"),
    "places.empty": ("里面没有可以打开的文件。", "There are no files in it to open."),
    "places.shallow": (
        "这个仓库只有一部分历史（浅克隆）。先在里面运行 git fetch --unshallow。",
        "This repository holds only a part of its history (a shallow clone). Run git fetch --unshallow in it first.",
    ),
    "places.partial": (
        "这个仓库缺一部分内容（部分克隆），请换一份完整的克隆。",
        "This repository does not hold all of its files (a partial clone). Use a full clone.",
    ),
    "places.sha256": ("这个仓库用的是 SHA-256 格式，暂时不支持。", "This repository uses the SHA-256 format, which is not supported yet."),
    "places.replaced": (
        "这个仓库用 git replace 或 grafts 改动过历史，和别处的副本对不上。请换一份正常的克隆。",
        "This repository's history was altered with git replace or grafts, so it differs from other copies. Use an ordinary clone.",
    ),
    "places.own_data": (
        "这个文件夹和 BrainSwat 自己的数据放在一起，不能打开。", "This folder overlaps BrainSwat's own data and cannot be opened.",
    ),
    "places.too_big": (
        "文件太多或太大：{files} 个文件、{megabytes} MB，上限是 {max_files} 个、{max_megabytes} MB。把依赖和构建产物写进 .gitignore 再试。",
        "Too many or too large files: {files} files, {megabytes} MB; the limit is {max_files} files and {max_megabytes} MB. "
        "Add dependencies and build output to .gitignore and try again.",
    ),
    "places.rewritten": (
        "它的 {branch} 分支的历史被改写了（强制推送），以前拿过的提交已经不在里面。把分支恢复，或者重新打开一个项目。",
        "The history of its branch {branch} was rewritten (a forced push): commits taken before are gone from it. Restore the "
        "branch, or open a new project.",
    ),
    "places.amended": (
        "{branch} 分支改写过以前的提交：文件按现在的来，旧提交仍留在项目的历史里。",
        "Earlier commits of {branch} were rewritten: its files are taken as they are now, and the old commits stay in the project's history.",
    ),
    "places.went_back": (
        "{branch} 分支退回到了更早的提交，项目里保留较新的代码。", "{branch} went back to an earlier commit; the project keeps the newer code.",
    ),
    "places.uncommitted": (
        "有 {count} 处改动还没提交，不会带进来。", "Changes that are not committed will not come along ({count}).",
    ),
    "places.submodules": (
        "里面有 {count} 个子模块（{names}），它们的文件不会带进来。", "It has submodules ({count}: {names}); their files will not come along.",
    ),
    "places.lfs": (
        "用了 Git LFS：大文件的内容不会带进来，只有指向它们的小文件。",
        "It uses Git LFS: the large files themselves will not come along, only the small files that point to them.",
    ),
    "places.macros": (
        "最外层的 .gitattributes 里定义了 [attr] 宏，放进子文件夹后不起作用。",
        "Its top .gitattributes defines [attr] macros, which do not work once it lies in a folder.",
    ),
    "places.nested": (
        "里面有 {count} 个 Git 仓库（{names}）。它们的文件会一起带进来，但没有历史；想保留历史，就把每个仓库单独加进来。",
        "It holds Git repositories ({count}: {names}). Their files come along without history; to keep it, add each repository as a place of its own.",
    ),
    "places.keys": (
        "里面有密钥文件（{names}）。它们会留在原处，不带进项目。",
        "It holds key files ({names}). They stay where they are and out of the project.",
    ),
    "places.invalid_address": (
        "请填写 https:// 开头的 Git 地址，或这台电脑上文件夹的完整路径。不支持 SSH 地址。",
        "Give a Git address that starts with https://, or a folder's full path on this computer. SSH addresses are not supported.",
    ),
    "places.credential_in_address": (
        "地址里不要带用户名和令牌，请另外连接账号或保存令牌。", "Leave the user name and token out of the address; connect an account or save a token instead.",
    ),
    "places.auth_required": (
        "{host} 不让未登录的人看这个仓库：它是私有的（先连接账号或保存令牌），或者地址写错了。",
        "{host} does not show this repository without a login: it is private (connect an account or save a token first), or the address is wrong.",
    ),
    "places.auth_failed": (
        "{host} 拒绝了保存的令牌：它不对、过期了，或者没有这个仓库的权限。",
        "{host} refused the saved token: it is wrong, expired, or has no access to this repository.",
    ),
    "places.login_no_access": (
        "你在 {host} 的登录看不到这个仓库。把它加进允许访问的仓库，或者检查地址。",
        "Your login at {host} cannot reach this repository. Add it to the repositories it may reach, or check the address.",
    ),
    "places.login_reconnect": ("你在 {host} 的登录过期了，请重新连接。", "Your login at {host} has expired. Connect it again."),
    "places.not_found": ("这个地址没有仓库，或者你没有权限。", "There is no repository at this address, or you have no access to it."),
    "places.this_address": ("这个地址", "This address"),
    "places.unreachable": ("连不上 {host}。", "{host} could not be reached."),
    "places.timeout": ("{host} 太久没有回应，已停止。", "{host} took too long to answer and was stopped."),
    "places.empty_repository": ("这个仓库还没有任何提交。", "This repository has no commits yet."),
    "places.branch_required": ("这个仓库没有默认分支，请写明用哪个分支。", "This repository names no default branch; say which branch to use."),
    "places.protocol_rewritten": (
        "这台电脑的 Git 设置（url.<地址>.insteadOf）把 {host} 改成了别的协议。请去掉那条设置。",
        "This computer's Git settings (url.<base>.insteadOf) send {host} to another protocol. Remove that setting.",
    ),
    # --- The Node.js of the agents that come from npm (ma_worker/discovery.py, private_node.py) ---
    "node.old": (
        "{agent} 需要 Node.js {wanted}，这台电脑上的是 {found}。点它的「安装」，BrainSwat 会给它配一份自己的 Node.js",
        "{agent} needs Node.js {wanted}; this computer has {found}. Press Install beside it: BrainSwat gets it a Node.js "
        "of its own.",
    ),
    "node.missing": (
        "{agent} 需要 Node.js {wanted}，这台电脑上没有。点它的「安装」，BrainSwat 会给它配一份自己的 Node.js",
        "{agent} needs Node.js {wanted}, and this computer has none. Press Install beside it: BrainSwat gets it a Node.js "
        "of its own.",
    ),
    "node.old_by_hand": (
        "{agent} 需要 Node.js {wanted}，这台电脑上的是 {found}。请从 https://nodejs.org 更新 Node.js，再重启 BrainSwat",
        "{agent} needs Node.js {wanted}; this computer has {found}. Update Node.js from https://nodejs.org, then "
        "restart BrainSwat.",
    ),
    "node.missing_by_hand": (
        "{agent} 需要 Node.js {wanted}，这台电脑上没有。请从 https://nodejs.org 安装，再重启 BrainSwat",
        "{agent} needs Node.js {wanted}, and this computer has none. Install it from https://nodejs.org, then "
        "restart BrainSwat.",
    ),
    "node.comes_along": (
        "没有安装。安装时 BrainSwat 会给它配一份自己的 Node.js",
        "Not installed. Installing it also gets it a Node.js of its own.",
    ),
    # --- DeepSeek Harness (ma_worker/adapters/dsh_adapter.py) ---
    "dsh.login": (
        "DeepSeek Harness 没有登录。请在运行它的电脑上执行 dsh web，在打开的网页里登录 DeepSeek 或保存 API Key",
        "DeepSeek Harness is not signed in. On its computer, run `dsh web` and sign in to DeepSeek or save an API key on "
        "the page it opens.",
    ),
    "dsh.login_refused": (
        "DeepSeek 不接受现在的登录或 API Key。请在运行它的电脑上执行 dsh web，在打开的网页里重新登录或换一个 Key",
        "DeepSeek refused the sign-in or API key. On its computer, run `dsh web` and sign in again or save a valid key on "
        "the page it opens.",
    ),
    "dsh.balance": (
        "DeepSeek 账户没有余额了。请到 https://platform.deepseek.com/top_up 充值，几分钟内会自己接着做；没有的话点「继续」",
        "The DeepSeek account has no balance left. Top it up at https://platform.deepseek.com/top_up: work goes on by "
        "itself within a few minutes. If it does not, press Resume.",
    ),
    "dsh.outdated": (
        "DeepSeek 要求更新版本的 DeepSeek Harness。请在运行它的电脑上更新",
        "DeepSeek asks for a newer DeepSeek Harness. Update it on its computer.",
    ),
    "dsh.sandbox": (
        "DeepSeek Harness 在这台电脑上没有可用的沙箱，所以不执行任何命令。Linux 上请安装 bubblewrap，或者把它的权限设为「完全放开」",
        "DeepSeek Harness has no working sandbox on this computer, so it runs no command at all. On Linux, install "
        "bubblewrap; or set its permission to “No limits”.",
    ),
    "dsh.sandbox_planner": (
        "DeepSeek Harness 在这台电脑上没有可用的沙箱，不能执行只读命令，所以不能规划。Linux 上请安装 bubblewrap，或者换一个 Agent 规划",
        "DeepSeek Harness has no working sandbox on this computer, so it cannot run read-only commands and cannot plan. On "
        "Linux, install bubblewrap; or let another agent plan.",
    ),
    "dsh.model": (
        "DeepSeek Harness 不接受给它设的模型或思考强度：{reason}",
        "DeepSeek Harness rejects the model or effort set for it: {reason}",
    ),
    "dsh.provider": ("DeepSeek 没有正常回应：{reason}", "DeepSeek did not answer properly: {reason}"),
    "dsh.stopped": ("DeepSeek Harness 停下了：{reason}", "DeepSeek Harness stopped: {reason}"),
    "dsh.no_result": (
        "DeepSeek Harness 没有给出结果就结束了（退出码 {code}）", "DeepSeek Harness ended without a result (exit code {code}).",
    ),
    "dsh.env_file": (
        "DeepSeek Harness 不在这个目录里启动：目录里的 .env 设了 {name}，它只接受启动它的环境来设这个变量",
        "DeepSeek Harness does not start here: the .env file in this directory sets {name}, which it accepts only from "
        "the environment it is started in.",
    ),
    "dsh.no_broker": (
        "它的 BrainSwat 工具（ma-broker）没有启动，所以这一轮没有运行。请重新把它设为规划者",
        "It could not start its BrainSwat tools (ma-broker), so the turn was not run. Activate it as the orchestrator again.",
    ),
    "dsh.not_activated": (
        "它在这台电脑上还不是规划者，请先把它设为规划者", "It is not activated as an orchestrator on this computer yet: activate it first.",
    ),
    "dsh.tools_down": (
        "{server} 的工具没有启动，这一次用不了", "The tools of {server} did not start; this run goes without them.",
    ),
    # --- WorkBuddy (ma_worker/workbuddy.py) ---
    "workbuddy.login": (
        "WorkBuddy 没有登录，或者登录已经失效。请在运行它的电脑上打开终端，执行 codebuddy，选择站点，再在打开的网页里登录",
        "WorkBuddy is not signed in, or its sign-in no longer works. On its computer, run `codebuddy` in a terminal, choose "
        "a site and sign in on the page it opens.",
    ),
    "workbuddy.credit": (
        "WorkBuddy 账户的 credits 用完了。请在 WorkBuddy 的网站上查看或补充，再继续",
        "The WorkBuddy account has no credits left. Check or add credits on WorkBuddy's website, then go on.",
    ),
    "workbuddy.desktop_only": (
        "这台电脑上有 WorkBuddy 桌面应用，但它自带的命令行不能接任务。请再安装 WorkBuddy 的命令行",
        "The WorkBuddy desktop app is on this computer, but the command line inside it cannot take tasks. Install "
        "WorkBuddy's own command line too.",
    ),
    # --- Pairing over Tailscale (serve_routes/live_tailnet.py) ---
    "tailnet.off": ("请先启用 Tailscale 配对", "Switch on pairing over Tailscale first"),
    "tailnet.userspace": (
        "这台电脑上的 Tailscale 用的是 userspace 网络，分不清连接来自哪台电脑，所以不能启用",
        "Tailscale on this computer uses userspace networking, which hides which computer a connection comes from, so "
        "this cannot be switched on",
    ),
    "tailnet.request_over": (
        "这个请求已经结束或已经处理过了。需要的话，在那台电脑上再点一次「加入」",
        "This request has ended or was already answered. If needed, press Join on that computer again",
    ),
    "tailnet.not_joined": ("这台电脑没有加入它", "This computer has not joined it"),
    "tailnet.join.gone": ("在你的 Tailscale 网络里找不到这台电脑了", "That computer is no longer in your Tailscale network"),
    "tailnet.join.asking": ("正在请求加入一台电脑，请先等它结束或取消", "A request to join is already open; wait for it or cancel it first"),
    "tailnet.join.already_joined": ("已经加入这台电脑了", "This computer has already joined it"),
    "tailnet.join.other_user": ("只能加入用同一个 Tailscale 账号的电脑", "Only computers with the same Tailscale account can be joined"),
    "tailnet.join.offline": ("那台电脑现在不在线", "That computer is offline now"),
    "tailnet.update_there": (
        "请在那台电脑上更新 BrainSwat", "Update BrainSwat on that computer",
    ),
    # --- The workbench on a phone (ma_core/phone_gate.py, serve_routes/live_phones.py) ---
    "phone.on_the_computer": ("手机上做不了这一步，请在电脑上做", "This cannot be done from a phone; do it on the computer"),
    "phone.not_the_delivery": (
        "现在不能这样交付。请刷新，或在电脑上看看交付的设置", "It cannot be delivered this way now. Refresh, or look at the delivery on the computer",
    ),
    "phone.removed": ("这部手机没有登录，或已经被移除。请在电脑上重新添加", "This phone is not signed in, or was removed. Add it again on the computer"),
    "phone.wrong_code": ("这个码已经过期或用过了，请在电脑上重新生成", "This code has expired or was already used; make a new one on the computer"),
    "phone.pause": ("试错的次数太多了，请等一分钟再试", "Too many wrong codes; try again in a minute"),
    "phone.not_sure": ("现在无法确认这是你的手机，请稍后再试", "BrainSwat cannot tell right now whether this phone is yours; try again shortly"),
    "phone.other_user": (
        "这台设备登录的是另一个 Tailscale 账号，请换成和电脑上相同的账号",
        "This device uses another Tailscale account; sign in to the one your computer uses",
    ),
    "phone.off": ("请先打开「用手机打开」", "Switch on \"Open on your phone\" first"),
    "phone.no_address": ("入口还没有打开，请稍等，或看看上面的提示", "It cannot be reached yet; wait a moment, or see the note above"),
    "phone.gone": ("这部手机已经不在列表里了", "That phone is no longer in the list"),
    # --- Delivering to several code sources (scheduling/deliveries.py, serve_routes/live_deliveries.py) ---
    "sources.why.not_there": (
        "{repository} 的 {branch} 分支还没有本地的全部提交，所以写到本地新分支",
        "{repository} does not have all commits of the local branch {branch} yet, so the work goes to a new local branch",
    ),
    "sources.why.no_access": (
        "当前的 GitHub 登录访问不到 {repository}，所以写到本地新分支",
        "The GitHub login cannot reach {repository}, so the work goes to a new local branch",
    ),
    "delivery.unchanged": ("没有改动", "Nothing changed"),
    "delivery.not_several": (
        "这个操作只适用于代码来自几个地方的项目", "This works only for a project whose code comes from several places",
    ),
    "delivery.not_found": ("没有这次交付", "There is no such delivery"),
    "delivery.bad_key": ("请求里缺少有效的 idempotency_key", "The request needs a valid idempotency_key"),
    "delivery.no_code": ("项目还没有代码", "The project has no code yet"),
    "delivery.archived": ("项目已归档，请先恢复它", "The project is archived; restore it first"),
    "delivery.work_open": (
        "“{title}”还没做完，请等它完成或先取消它", "“{title}” is not finished; wait for it or cancel it first",
    ),
    "delivery.sync_open": (
        "正在同步，请等它完成再交付", "A sync is running; deliver once it is done",
    ),
    "conversation.planner_in_batch": (
        "这一批还没做完。做完或停止后，才能换规划者", "Its batch is not finished. Another orchestrator can take over once it is done or stopped",
    ),
    "conversation.planner_answering": (
        "规划者正在回答，等它答完再换", "Its orchestrator is answering right now; change it afterwards",
    ),
    "delivery.sync_conflict": (
        "最新代码和 Agent 的改动有冲突，先处理冲突", "The newest code conflicts with the agents' changes; settle that first",
    ),
    "delivery.no_checks": (
        "没有设置检查命令，不能交付。请先在项目设置里填写",
        "No check commands are set, so nothing can be delivered. Add them in the project's settings first",
    ),
    "delivery.missing_folder": (
        "这些来源的文件在项目里已经全部没有了，不能交付：{folders}。请先恢复其中的文件",
        "These sources have no files left in the project, so nothing can be delivered: {folders}. Restore their files first",
    ),
    "delivery.stray": (
        "这些文件不属于任何一个来源，没有地方可以交付：{paths}。请把它们移进某个来源的文件夹，或删掉",
        "These files belong to none of the sources, so there is nowhere to deliver them: {paths}. Move them into a source's folder or delete them",
    ),
    "delivery.same_repository": (
        "“{one}”和“{other}”是同一个仓库：{repository}。一个仓库只能交付一次；可以关掉其中一个本地来源的 PR",
        "“{one}” and “{other}” lead to the same repository: {repository}. One repository can be delivered to only once; "
        "you can turn pull requests off for the local one",
    ),
    "delivery.nothing": ("没有需要交付的改动", "There is nothing to deliver"),
    "delivery.source": ("{folder}：{reason}", "{folder}: {reason}"),
    "delivery.stopping": (
        "上一次交付还在收尾，请稍后再试", "The last delivery is still stopping; try again in a moment",
    ),
    "delivery.moved": (
        "准备交付时项目又有了新的改动，请重新交付", "The project changed while the delivery was being prepared; deliver again",
    ),
    "delivery.unreadable": ("读取项目代码时出错", "The project's code could not be read"),
    "delivery.warn_names": (
        "每个 PR 里都会写出这次交付的其他仓库的名字和链接。如果其中有私有仓库，它的名字可能会出现在公开的 PR 里",
        "Each pull request names and links the other repositories of this delivery. If one of them is private, its name "
        "may show in a public pull request",
    ),
    "delivery.warn_mixed": (
        "公开仓库的 PR 里会出现私有仓库的名字：{private}", "The pull requests in public repositories name these private ones: {private}",
    ),
    "delivery.warn_rewritten": (
        "“{folder}”的历史被改写过，交付里仍会带着改写前的旧提交（文件内容是对的）",
        "The history of “{folder}” was rewritten; the delivery still carries the old commits (the files are right)",
    ),
    "delivery.preparing": ("正在准备：查看每个来源", "Getting ready: looking at every source"),
    "delivery.checking": ("正在运行检查", "Running the checks"),
    "delivery.publishing": ("检查已通过，正在交付", "The checks passed; delivering"),
    "delivery.delivered": ("已全部交付", "Everything is delivered"),
    "delivery.partial": (
        "已送出：{done}。还没有送完：{left}。可以重试剩下的部分", "Sent: {done}. Not finished: {left}. You can retry the rest",
    ),
    "delivery.partial_unknown": (
        "不能确定是否已送到：{left}。请重试", "It is not certain whether this arrived: {left}. Try again",
    ),
    "delivery.cancelled": ("已取消，没有交付任何内容", "Cancelled; nothing was delivered"),
    "delivery.cancelled_some": (
        "已取消。已经送出的保持原样：{done}", "Cancelled. What was already sent stays as it is: {done}",
    ),
    "delivery.cancelled_unknown": (
        "取消时正在送出，可能已经送到：{names}", "Being sent when it was cancelled, so it may have arrived: {names}",
    ),
    "delivery.nothing_sent": ("没有交付任何内容", "Nothing was delivered"),
    "delivery.not_partial": ("这次交付没有可以重试的部分", "This delivery has nothing left to retry"),
    "delivery.ended": ("这次交付已经结束", "This delivery has already ended"),
    "delivery.look_failed": ("没能查看 {folder}：{reason}", "Could not look at {folder}: {reason}"),
    "delivery.sources_moved": (
        "这些地方有新的改动，还没拿进来：{folders}。请先拿最新代码，再交付",
        "There are changes that have not been fetched yet: {folders}. Get the newest code first, then deliver",
    ),
    "delivery.source_moved": ("有新的改动，还没拿进来", "It has changes that have not been fetched yet"),
    "delivery.no_computer": (
        "没有在线的电脑可以运行检查", "No computer is online to run the checks",
    ),
    "delivery.check_failed": ("检查没有通过：{names}", "The checks did not pass: {names}"),
    "delivery.check_empty": ("没有任何检查真正运行过", "None of the checks actually ran"),
    "delivery.check_not_run": ("检查没能运行：{detail}", "The checks could not run: {detail}"),
    "delivery.check_timeout": (
        "{node} 没有在规定时间内给出检查结果", "{node} gave no check result in time",
    ),
    "delivery.timeout": ("用时太长，已停下", "It took too long and was stopped"),
    "delivery.unexpected": ("出现了意外错误", "Something unexpected went wrong"),
    "delivery.some_not_ready": ("这些来源还不能交付：{folders}", "These sources cannot be delivered to yet: {folders}"),
    "delivery.no_login": (
        "{host} 的登录或令牌不可用，请重新连接或换一个令牌", "The login or token for {host} does not work; connect again or set another token",
    ),
    "delivery.no_access": (
        "{host} 的登录访问不到 {repository}，或没有写入权限", "The login for {host} cannot reach {repository} or may not write to it",
    ),
    "delivery.unreachable": ("连不上 {host}", "Could not reach {host}"),
    "delivery.base_gone": ("{repository} 里已经没有分支 {branch}", "{repository} no longer has the branch {branch}"),
    "delivery.git_failed": ("Git 出错：{detail}", "Git failed: {detail}"),
    "delivery.github_failed": ("GitHub 没有接受：{detail}", "GitHub did not accept it: {detail}"),
    "delivery.protected": (
        "{branch} 是受保护的、正在跟随的或默认的分支，不会往里写", "{branch} is a protected, followed or default branch and is never written",
    ),
    "delivery.push_refused": ("对方拒绝了推送：{detail}", "The push was refused: {detail}"),
    "delivery.foreign_commits": (
        "分支 {branch} 上有别人加的提交，不会覆盖它们。请先把它们合入 {base} 再同步，或删掉这个分支",
        "The branch {branch} has commits somebody else added, and they are never overwritten. Merge them into {base} and "
        "sync, or delete that branch",
    ),
    "delivery.checked_out": (
        "本地仓库正停在分支 {branch} 上，请先切换到别的分支", "The local repository has the branch {branch} checked out; switch to another branch first",
    ),
    "delivery.linked_branch": (
        "本地仓库的分支 {branch} 指向另一个分支，不会往里写", "The local branch {branch} points at another branch and is never written",
    ),
    "delivery.folder_changed": (
        "这些文件在上次同步之后被改过，不会覆盖它们：{paths}。请先拿最新代码，再交付",
        "These files were changed since the last sync and are never overwritten: {paths}. Get the newest code first, then deliver",
    ),
    "delivery.folder_blocked": (
        "这些不是项目的文件，却占着项目文件的位置：{paths}。请先移开",
        "These are not the project's, but are in the way of its files: {paths}. Move them first",
    ),
    "delivery.write_failed": ("写回文件时出错", "Writing the files back failed"),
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
