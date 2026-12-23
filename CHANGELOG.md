# Changelog

What each release changes for people who use BrainSwat. Versions follow [PEP 440](https://peps.python.org/pep-0440/): `b` marks a beta.

## 0.5.0b5

Antigravity executors stay inside their sandbox, a hosted Brain plans from the current code, and tests repeat less. Upgrade every Worker together with the server.

**Changed**

- A hosted Brain plans from the current code. Before each turn, the Worker on its machine prepares a full, read-only copy of the project at the latest commit of the integration branch; the Brain used to read its working directory, which could be old. When the copy cannot be prepared, the chat says why, and the server refuses new tasks from the Brain for that project in that turn; it can still answer, review and retry tasks. [The guide](docs/en/guides/brain-and-autonomy.md#which-code-a-hosted-brain-reads) says what to do for each reason.
- Upgrade the Worker on a hosted Brain's machine together with the server: with an older Worker the Brain cannot dispatch new tasks.
- A hosted AGY Brain can now dispatch new tasks from the same kind of read-only copy as Claude Code and Codex. The Worker writes the commit list and full diff to files so AGY can review and merge changes. If the files aren't ready, the change comes to you. Hosted AGY turns have no terminal, so AGY cannot inspect earlier Git history.
- Read-only tasks (reviews, checks and research) no longer wait for overlapping edit tasks or block them, including while awaiting review.
- Tasks with small expected merge conflicts (such as changelogs, docs, indexes, or separate parts of a file) can now run in parallel instead of waiting in line. Dispatch results list which task waits on which and for which paths so the Brain can report it accurately.
- Every `ma-env` command and file transfer is now logged locally on the executor's Worker machine under `logs/env-commands/` (owner-only permissions, secrets redacted before truncation, capped at 5 MB per file and 20 MB total, with start/end records for executed commands and started file transfers; file transfers no longer append to `env-transfer-audit.jsonl`). Upgrade the Worker on machines with an executor to get this.
- Selecting "Inspect-Only" on an Agent–Environment edge in Studio now displays a note below the permission selector explaining that write blocking is best-effort rather than isolation and can be bypassed with different syntax, and advising a read-only server account for true read-only access.
- A hosted Brain in a long run now starts a fresh session mid-run once its conversation grows past 200,000 tokens, carrying over recent messages, the latest report, the run's goal, task statuses and recent review reasons.
- Executors now run only the tests relevant to their changes and quick checks during self-verification instead of repeating the full suite, leaving full-suite checks to the verification harness after they finish.
- When a run's GitHub pull request is already up to date with the run's latest result, the "Deliver" button becomes a "View PR #<number> on GitHub" link that opens the pull request directly.
- The "Reasoning Effort" menu on an Agent card now lists only the levels that CLI accepts (ACP has none). If a card already has an unsupported level, Studio notes that it does not take effect and the CLI runs with its default effort; upgrade the Worker on machines with a Claude Code executor as well.
- A project's "Coordination Rules" settings now let you set "Default task time limit (minutes)" (1 to 120 minutes, used for tasks that start after the change without their own limit) and "Protected files" (path rules that Brain-dispatched tasks may not touch; tasks you dispatch yourself are not limited).
- A project's pre-landing verification settings now let you pick which Worker machine runs the run's closing check ("Auto" by default). If the chosen machine is offline, retired, or does not support the project's prepare commands, the closing check falls back to another online Worker and records the reason in the run; post-merge verification and one-click landing are unchanged.
- Tasks the Brain dispatches now run only the tests for what they change by default; the whole suite runs once, in the run's closing check (or in a last task when the project has no pre-landing verification commands). The Brain now sees which checks the project has.
- Revoking a Brain now also removes the `ma-broker` entry that activation wrote into its CLI's configuration, together with its token file. Upgrade the Worker on the Brain's machine to get this.
- In a semi-auto run, when tasks the Brain adds after its first dispatch exceed half of the original plan and are more than 3, the new tasks now wait for your approval while tasks already dispatched keep running; Studio's inbox and chat show why, and approving resets the addition count. Runs already in progress before upgrading treat their existing tasks as the original plan.

**Fixed**

- An AGY executor's commands could leave AGY's sandbox without anyone approving it and write outside the task's workspace. They now stay in the sandbox, and a refused request no longer ends the run: AGY is told to go on without it. Commands can still reach websites and package indexes there (HTTP and HTTPS, by host name). A browser such as Chromium may not start there, so leave browser tests to the task's checks, which the Worker runs outside the sandbox. On a machine without that sandbox (Windows before 11 24H2, Linux without user namespaces) commands still run unconfined; the executor's status says so. Upgrade the Worker on machines with an AGY executor to get this.
- An AGY executor can now use `git` and the project's Python environment inside the sandbox. Both used to be hidden there. Upgrade the Worker on machines with an AGY executor to get this.
- An AGY executor could not run any command after its work was sent back or retried: AGY starts the commands of a resumed session in the directory of the earlier attempt, which is gone. Rework, retries and follow-ups by AGY now start a new session that gets the code so far, the last summary and the comments; Studio says so. Fix rounds within one attempt still continue the session.
- A hosted Codex Brain could not start when it was activated for its working directory only, as the guide recommends, or when that directory was not a Git repository, and the failure shown did not include the reason. Upgrade the Worker on the Brain's machine to get this.
- After activating a Brain, Studio still told you to click "Sync Prompts", a step that no longer exists, and named only Claude Code. It now says what to do for a hosted Brain and for one you keep open yourself.
- An Agent card whose role is "Auto" and which Studio shows as a Brain could chat but was refused when it dispatched a task.
- A Brain you had revoked could not be activated again on the same card. The card now gets a new Brain ID, and a note on it says what to review: the permission switches start off, and runs and conversations stay with the old ID. A card whose role is "Executor only" kept that role after activation, so its Brain did not work; Studio now asks first and changes the role to Brain once activation succeeds.
- After switching to a fresh session, a Brain could forget what it had promised in the second half of a long message. Messages are now carried over in full as long as they fit.
- A check or research task that must leave no changes could fail on every retry, because the retry started with the files the last attempt had left behind. It now starts from a clean copy of the task's starting commit and keeps only the session.
- An AGY turn interrupted by a permission denial used to appear successful. It now shows the denied permissions and counts as a failure. Retries are automatic and stop after three consecutive failures.
- The usage shown for an AGY executor or Brain counted the earlier rounds of a continued session again, so the numbers were too high. Each round now counts only its own tokens; numbers already recorded stay as they are. Upgrade the Worker on machines with AGY to get this.
- On a Chinese Windows, a verification command whose program does not exist is now reported as a problem with the command. It used to count as failed verification, and its message was unreadable.
- A task whose executor ran out of quota waited until the reset time even when the quota came back earlier. It now starts as soon as a new reading from that executor shows quota left. If it then hits the limit again, it waits for the new reset time in full.
- When a verification check fails with long output, the trailing lines—including the failing test names and summary—are now kept instead of truncated away, and closing-check failure details show more of the trailing output.
- A task that passed review on its last attempt could fail immediately when sent back to resolve a merge conflict. The first two such retries per task now leave its retry budget intact.
- A command an agent ran on an SSH, Docker or WSL environment could keep running there after it timed out, the task was cancelled or the agent's tool process was killed. The processes it started now end with it (TERM first, KILL 5 seconds later), and the agent is told when that cannot be guaranteed, for example on a Windows host or without `setsid`. Programs a finished command left in the background keep running. Upgrade the Worker on the machine that connects to the environment to get this.
- When a headless AGY task is auto-denied a permission, the failure summary now leads with safe guidance naming the refused permission (and path for file actions, when present) and recommending the matching fix—putting needed files in the workspace or task description for reads, writing only inside the workspace for file writes (read-only tasks cannot write), or adjusting the task when another action is not allowed—without skipping permission checks, followed by AGY's original message. Upgrade the Worker on machines with an AGY executor to get this.

## 0.5.0b4

Less quota for the same work, a memory that lasts between runs, and messages on your phone.

**New**

- The Brain can give simple tasks a lower effort and say why, once you turn on "Let the Brain lower the effort per task" on its card (off by default). The effort on the executor's card is the ceiling, and the model stays the same. You can also choose a lower effort when you dispatch a task yourself. The task's details show the effort that ran.
- Executors with the same account label count as one quota, on the cards and when tasks are dispatched.
- The Brain uses fewer and smaller turns: finished tasks of a run are reviewed together while others are still running (for at most 10 minutes), the run's report is written once, and a long conversation starts its next run in a fresh session. A run's card shows the Brain's own usage.
- Phone notifications: on the Integrations page, add a Feishu, DingTalk, WeCom or Telegram bot and get a message when something waits for you, a run finishes or a Brain stops.
- The longest time a run may take can be set per project (8 hours by default, up to 48), and a run shows until when it may go on.
- Reviews and research can hand in a full report, shown in the task's details.
- DeepSeek Harness, Cursor's Agent CLI, Grok Build and WorkBuddy are listed in the Node Hub as ACP agents when installed, off until you enable them. Cursor used to be found as a command template that did not work on Windows. A new guide shows how to connect an ACP agent, and how to switch one from a custom command template.
- Memory: preferences that hold for every project (only you write them) and notes per project (you and the Brain write them). The Brain reads both every time it looks at a project, so a rule you stated once survives a compacted session, a new session and a change of model. Manage them under "Memory" in a project's settings; a note the Brain thinks should apply everywhere arrives in your inbox as a suggestion.
- A Brain on several canvases reads its duties once instead of once per canvas (a two-canvas Brain's instructions went from about 32,000 to about 20,000 characters), reads only the snapshot of the project a turn is about, and ends a turn in one line when it has already answered you.
- The Brain sees which of its executors are free and on which environments a task's command is running, and gives a free executor independent work before it stops, instead of handling only the event in front of it.
- In a full-auto run, the Brain settles choices that can be undone and asks only before something irreversible, public, paid, needing new access or changing the goal.
- Three new guides: timer rules, explorations, and environments (commands, file transfer and running alone on a server). Explorations now have their own entry in the feature book (ORC-15). Four quick-start pictures were retaken: they still showed the prompt-sync notice that no longer exists.

**Changed**

- The Brain's instructions now come with its session instead of a file in its working directory, so other sessions you open in that directory are no longer told to act as the Brain, and there is no "Sync" step after you change the canvas. A hosted Brain gets them with its next turn; a session of your own fetches them when you tell it to work as the Brain. Files written by earlier versions can be removed from the top of Build mode (the node must run this version).

**Fixed**

- The node diagnostics ("Ping" and "Probe Env") only created a new file in the Worker's work directory, so a directory where existing files cannot be changed looked healthy until the first task failed. They now also rewrite and replace an existing file in the directory where task worktrees are placed, and name the step that failed.
- "Redo from Scratch" on a task did not redo it: like every retry it continued the code the last attempt had pushed, leftover files included. It now starts a new session from the task's starting commit and keeps the old branch; the task drawer's retry options have the same choice, and a Brain can ask for it. After a retry or a reject, Studio says where the next attempt starts. Sending a task back to its base is also final now: a later attempt no longer returns to the branch that was given up.
- A task that changed files outside its change scope and passed its checks was reported as "all gates green", and accepting it by hand in Studio gave no notice. Studio now says how many files are outside the scope and names them before you accept: in the chat, the inbox, the task timeline and the task drawer. What is intercepted has not changed.
- The time limit in the dispatch dialog had no effect; tasks ran with the project's default.
- In a long run the CLI compacts the Brain's session, which could drop its instructions. The Brain now gets them again with the turn after a compaction (Claude Code and Codex).
- A hosted Brain that runs out of quota continues by itself after the reset. It used to stop after three failures.
- A task that only checks something ends when its checks fail, instead of running the same checks again.
- Large leftovers in a task's folder are no longer pushed: too much new data, or many new files outside the task's scope, stops the push and is listed in the report.
- Looking up a project from a terminal no longer stops a hosted Brain.
- Studio says whether an upgrade waits for the machine's current task, and explains why one did not start. Pairing commands hide their one-time token on screen.
- An ACP agent found when a machine is paired (OpenCode until now) was switched on, although Studio showed it as off. It now stays off until you enable it. Machines paired earlier keep their current setting, so check "Node Hub → Agents" if you did not mean to use one.

## 0.5.0b3

Files open in Studio, and the conversation page works properly on a phone.

**New**

- Look at files in Studio: pictures, PDFs, Markdown, web pages, audio and video open from a run's card, from a task's changes and from the new project file browser. Changed pictures are shown side by side, and any file can be downloaded before and after. Web pages open in an isolated frame, without a network unless you allow it.
- Word, Excel and PowerPoint files open too, once you install the Office document preview on the Integrations page. It needs no administrator password, and files are converted on your machine.
- Task and file names in the Brain's replies and in the conversation's cards open the task or the file.
- A calmer conversation page and task panel: the changes come first, the timeline is folded away, and common actions are icons. On a phone, Back closes one screen at a time instead of leaving Studio, and the review buttons stay at the bottom. The canvas can be moved with one finger and zoomed with two, and tapping a card opens its settings, such as the model and its effort.

**Fixed**

- When the Brain has stopped (a used-up limit, for example), the conversation says so, gives the reason and has a button to start it again. It used to show the Brain as online and keep waiting. Choosing another model for a stopped Brain makes it try once more by itself.

## 0.5.0b2

The first public beta.

**New**

- One command installs or updates BrainSwat, with its own Python (`install.sh`, and `install.ps1` for a Windows Worker).
- `bswat service install` keeps the server running in the background on Linux and WSL.
- "Report a problem" in Studio and `bswat diagnostics` create a file to attach to a report. Nothing is sent by itself.
- The database and the canvas configuration are copied before a new version opens it for the first time.
- Opening Studio from another device shows a sign-in page, and `bswat login` prints the link and the token for it. If a sign-in ends while you work, Studio asks for the token without leaving the page.
- Agents' instructions have their own page, with the exact text each agent receives.
- Cards show an agent's remaining quota and model, who is using an environment, and how many commits wait to be delivered. The settings changed most often are on the panel's first screen.

**Fixed**

- The server's access log no longer records the token of a Studio sign-in link. If you shared a log from an earlier version, delete `secrets/dashboard_token` and restart.
- Pairing the Windows side of the computer that runs the server in WSL no longer replaces the server's own machine: both have the same host name, so the new one is now called `<name>-windows`.
- The buttons that install or update an agent's CLI and upgrade a Worker work in the default local mode. They asked for a token that local mode never gives you.
- `bswat service install --host <address>` no longer reports a failure after the server has started.
- On Windows, Codex can run the checks itself: the files the installer puts in `C:\bswat` are now readable by its sandbox.
- Antigravity's remaining quota is shown before you choose a model.
- A hosted Brain on another machine, or on Windows with the server in WSL, now gets the code it reviews from its Worker. If it cannot read the code (an AGY Brain cannot yet), it no longer merges the change; it comes to you.
- A hosted Claude Code Brain can search the web while planning.
- Installing Codex from Studio uses OpenAI's own installer and no longer needs Node.js. A CLI installed from Studio is found without restarting the Worker.
- Stopping or restarting the server no longer hangs while a Brain is waiting for events.

**Known limits**

- macOS has not been tested. On Windows, run the server inside WSL; only the Worker runs on Windows itself.
- On Windows, Codex and Antigravity have been tried on a fresh machine. Claude Code has not. A console window may appear while Antigravity works.
- An Antigravity Brain cannot read the code it should review yet, so it passes every change to you. Use Codex or Claude Code as the Brain.
- A worktree separates changes, it is not a sandbox. See [SECURITY.md](SECURITY.md).
- Guides for remote access, environments and scheduled runs are still to come.
