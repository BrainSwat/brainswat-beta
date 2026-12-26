# Changelog

What each release changes for people who use BrainSwat. Versions follow [PEP 440](https://peps.python.org/pep-0440/): `b` marks a beta.

## 0.6.0b2

BrainSwat on your phone, pictures for the orchestrator, undo of a task you approved, search, and pages for memory and skills. Upgrade every Worker together with the server; [the guide](docs/en/guides/upgrade-and-backup.md) says how, and how to go back.

**The workbench**

- Stopping stops the orchestrator too. "Stop batch" now ends its running turn within seconds instead of letting it think to the end at the cost of your quota. While it answers, a stop button in the place of Send ends only that answer, and the tasks go on. What it had said stays, and your next message continues in the same session. Workers on other computers have to be upgraded for it.
- Show the orchestrator what you see: paste a screenshot into the message box, choose files with the paper clip, or drop them on the page in a browser (up to 10 a message, 20 MB each). Only the orchestrator gets them, also when it runs on another computer with a current BrainSwat, and it writes what matters into the tasks. They never enter your project. If the model is not known to see pictures, the page says so before you send.
- Search with Ctrl+K, or "Search" in the sidebar: find a conversation by its title or by something said in it, also in archived ones, and a file by its name. Click a sentence and the conversation opens at it.
- Memory has a page of its own, opened from the sidebar: what the orchestrator remembers for this project beside what holds in every project. Change a note by clicking it, drag it to the other side, delete it and undo that, open the conversation it came from, and answer the orchestrator's suggestions.
- Skills have a page of their own, opened from the sidebar: add a skill from a folder or a Git address, look at its files and scripts first, and tick in one table which agents get it. It also lists the skills in the project and those already on this computer, and says who finds them. Claude Code, Codex, AGY and OpenCode can be given skills.
- Fixed: an orchestrator whose quota was used up kept waiting for the reset its tool had named, and its card kept saying "Out of quota", also after you had bought more. It goes on as soon as a newer reading shows quota, and "try now" in its details does not wait for that.
- Fixed: on a phone, a file or the changes of a task opened half hidden under the conversation.
- Fixed: a long conversation sometimes stopped far above its newest entry when it was opened. It also shows long messages whole now, instead of the first 2,000 characters.
- Fixed: on the start page, a card put down above all others jumped away and took the rest of the canvas with it.

**On your phone**

- Use BrainSwat on your phone, also with the Windows program. Switch it on under "Connections", "Open on your phone", and scan a code once. Follow the work, send messages and files, approve or send back, undo and deliver; settings stay on the computer. It goes over your own Tailscale, only phones you added get in, and you can remove each one. [How to](docs/en/guides/remote-access.md#open-it-on-your-phone). It has not been tried on a real phone yet.

**Tasks**

- Undo a task you approved, as long as it is not delivered: with the arrow on its line in the conversation, beside its name when you look at all changes before delivering, or in its details. Its change leaves BrainSwat's branch and the other tasks' changes stay; your own branches are not touched. The project's checks run first. If later work changed the same places, nothing changes and you can have an agent take it out. An undone task can be put back or done again. [How it works](docs/en/guides/verification.md#undo-a-task-you-approved).
- A task that waits for a task of an earlier batch now starts once that one is approved. It used to wait for ever.

**BrainSwat for Windows**

- The window has no title bar of its own any more. The workbench reaches the top edge, with the buttons to minimise, maximise and close in its top right corner, in the colours you chose for BrainSwat. Drag the window by any empty space at the top; double-click there to maximise it. In a browser nothing changes.
- On a small screen a new window fits between the edges; until now its right and bottom edge could lie outside.

## 0.6.0b1

BrainSwat becomes an ordinary program: on Windows you install it with a double-click, open a folder, and your coding agents start working in a new workbench. Upgrade every Worker together with the server; [the guide](docs/en/guides/upgrade-and-backup.md) says how, and how to go back.

**The workbench**

- A new start page. Open a folder or a Git address: BrainSwat finds the coding agents on this computer, makes them a team and works out the check command from the project. The classic Studio is still there: "Settings" at the bottom left, "Classic view".
- The canvas shows the work move: which task each agent has, which step it is at and what it does right now, what waits for what, and how far the batch is. What waits for you has one mark everywhere, a white person in an orange disc, with the button beside it.
- Files, changes and deliveries open in tabs beside the canvas. Click a file for a look, double-click it to keep it; drag a tab to the right half, or press Ctrl+\, to see two at once. Changes are shown in the colours of their language, in one column or side by side, and you approve them or send them back there. Pictures and web pages can be compared before and after.
- The lines between the cards are what one may do with another: click a line to change it or cut it, or pull from the dot at the edge of a card to connect it with another. Take a card off by dragging it into the bin that appears at the lower left, or with Delete; Ctrl+Z brings back what you took off or cut.
- A window for each project: in the project menu, click a name to change to it here, or the icon beside it for a window of its own. The menu says where something waits for you.
- Drag the line beside the sidebar or the chat to make it wider or narrower, or to fold it; the chat pulled well past its greatest width covers the canvas. A double click restores the width. Ctrl+B folds the sidebar, Ctrl+Alt+B the chat, and Ctrl+E expands the chat over the canvas.
- "Files" in the sidebar lists the project's files, marks what agents added or changed, and opens your own copy in VS Code, Cursor or, on Windows, Notepad. Markdown, pictures, sound and films show in the page, also in the conversation where a task made them.
- Light, dark or as the system: under Settings, or in the menu at the top right of a phone.

**BrainSwat for Windows**

- Download the installer and double-click it. It needs no terminal, Python, Git or administrator rights. Closing the last window leaves BrainSwat running, with an icon at the bottom right of the screen where you can quit, update, or switch off starting at sign-in. It has its own data and does not touch a BrainSwat installed from the command line.
- Open a project by dropping its folder on the window, or by right-clicking it in Explorer and choosing "Open with BrainSwat".
- Windows shows a notification when something waits for you or a batch is done while no BrainSwat window is in front, and a click opens that project. The switch is under "Settings" at the lower left.
- Without the program, the server now runs directly on Windows too, without WSL: `install.ps1` installs it, and `bswat service install` keeps it running in the background. `bswat service` has two new actions, `start` and `stop`.

**Conversations and tasks**

- There is one button to send with, and no "Start" beside it: ask and the orchestrator answers, say what you want done and it begins. With "Ask me first" its plan waits for you. (In English, the agent that plans, hands out and reviews the work is now called the orchestrator.)
- What you typed and did not send is kept for each project, conversation and task, also when the page is loaded again, until you send it. Without an orchestrator the message box says so at once, with a button that sets one up.
- A batch shows as a tree in the conversation, one branch for each task, with the reason when an attempt failed its checks. A long batch folds what is merged.
- Every task is a conversation of its own: what was asked, done, checked and decided, and a box to go on with it, also while the agent is still working. You can hand work straight to one agent, past the orchestrator.
- More than one agent can plan. A conversation names its orchestrator, and between batches you can give it to another one, which knows what was said before.
- A task that passed its checks without changing any file is pointed out before you approve it. When the closing check of a batch fails for a reason that does not matter, you can count the batch as finished, with a reason.
- An ended exploration has a button that deletes its branch, and a task's details open its session in a terminal, now also on Windows.

**Agents**

- Four permission levels: read only, change the code without network, with network (the default), or no limits. You set the ceiling of each agent in each project, the orchestrator chooses within it for each task, and for more you are asked, for that one task. Limits an agent cannot guarantee on its computer are named and need your consent. See [Permission levels](docs/en/guides/permissions.md).
- "Add" on the canvas lists the agents found on every connected computer. An agent that is missing has "Install" (on a computer paired over Tailscale you install it there), one that is not signed in has "Sign in", and the page shows how far it is. BrainSwat brings a Node.js of its own where an agent needs one.
- DeepSeek Harness (`dsh`) is an agent of its own, no longer through ACP: it can plan, and its card shows your balance. When the balance is empty it gets no new tasks, and goes on after a top-up. An agent you added as `dsh --profile acp` keeps working.
- WorkBuddy (Tencent's CodeBuddy Code) joins as an agent that carries out tasks. Not yet run with a real account.
- Claude Code with another provider, such as DeepSeek through CC Switch, works for tasks and for planning, and its card shows that provider's models.
- OpenCode joins the team only after you agree, because its free models send your code to their provider. Its card, like that of any ACP agent, offers the effort levels of the chosen model.
- An agent can plan and also carry out tasks. You choose who approves its own work: you (the default), the agent itself once the checks pass, or another agent's review.
- When an agent runs out of quota, BrainSwat asks you (the default), hands the task to a free agent, or waits, as you choose.
- An agent's card has all of its settings: role, permission, model (also one that is not in the list, where the tool allows it), effort, account, quota and its built-in prompt.

**Projects and delivery**

- One project can come from several places: folders on this computer and Git addresses, each in a folder of its own. It is delivered in one go; all places are checked first, and if one fails nothing is delivered. An open project cannot take another place yet. See [Projects from several places](docs/en/guides/several-places.md).
- Delivering again no longer overwrites what somebody edited in the pull request: an edited title or text stays, the rest is updated. The text of pull requests opened by an earlier version is left as it is.
- "Choose a folder" opens your system's own window (Windows and WSL; Linux with zenity or kdialog). A Git repository opens on whatever branch it is on, and the page says how many uncommitted changes stayed behind.
- Before you deliver a batch you see all of its changes, sorted by task. The end of the conversation says where the result went.
- A project opened from GitLab, Gitea or any other Git address can be delivered: the result goes to a new branch there, and the original branch stays as it is. A GitHub project leads you to connect GitHub when that is still missing.
- A project without a check command can be delivered: name the command in the window that opens, or put the result on a new branch unchecked. Where the result goes straight into your folder, the page says beside the button that nothing has tested it.
- A new project can take over the team and the way of working of one you already have.
- The project's card has every check command with its time limit, where the code comes from, what delivery does with it, and the pull-request settings.
- The commits BrainSwat makes read like any other: the task's title first, the task and the agent at the end.

**Several computers**

- "Connections" has a new part, Tailscale. On Windows it downloads Tailscale, checks its signature and installs it behind one administrator prompt; you sign in, and your computers find each other. Press "Join" on the one that is to help, compare a six-digit number and approve it on the other: its agents now take tasks from there. It works with the Windows program too, and across networks. See [Pair them over Tailscale](docs/en/guides/add-a-machine.md#pair-them-over-tailscale).
- Claude Code or Codex on a paired computer can also be the orchestrator. While its computer is offline, tasks already handed out go on and the page says what waits; choose another orchestrator below the chat and it carries on with the same batch.
- Both sides show whether the other computer is online, what it works on and whether the versions match. After sleep, a restart or a change of network they find each other again, and either side can end it.
- Pairing was tried with two servers on one computer and simulated agents. Installing Tailscale on Windows, two real computers and a real agent that plans from another computer have not been tried yet.
- What a computer does for another one and for its own projects together stays within the limit of each agent. Quitting and updating BrainSwat wait for that work too.

**Faster**

- BrainSwat starts sooner and rests better: with nothing to do the server uses about 0.85% of one processor core instead of 1.5%, and 75 MB of memory instead of 106 MB.
- Reading slows down far less as your history grows. With eighteen days of real use the workbench refreshes in about half the time; with ten times that history in a third of a second instead of half a minute.
- An open workbench hardly works while nothing happens, and needs far less while agents are busy. Dragging cards on a large canvas is smoother.
- More than six windows can be open at once (eight were tried). The seventh used to stay blank.
- From a phone or another computer the first load is a third of the size.
- A message, a new task or a finished one is picked up at once instead of at the next check, and a new conversation needs one model request less. The orchestrator's steps show as they happen.
- A Claude Code orchestrator no longer asks Claude Code's advisor, which some settings switch on and which can take half a minute. `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=0` in BrainSwat's environment keeps it.

**Security**

- A paired computer comes in by an entrance of its own that answers only to the credential it was given and never opens your pages or settings. With that credential it can fetch the code of every project here, not only of those its agents work on, so pair only computers you trust. A computer that joined can no longer report or read for another one.
- On one computer without a sign-in (local mode), another web page open in the same browser could read from BrainSwat and set things off in it. The server now refuses every request that a browser sends for a page that is not its own.
- Claude Code tasks could change files outside their working copy with the editing tools. They can no longer do that.
- Your home folder, a whole drive and the folders above your home are no longer accepted as a project. Keys and logins in a plain folder, such as `.ssh`, `.pem` files and SSH keys, are listed first and left out; projects opened earlier are read as before.

**Fixed**

- *Orchestrator.* It answered in English, and in BrainSwat's own terms, when it only reported a result; it now writes in your language. With a wrong key or an expired sign-in it kept trying for minutes while everything looked fine; it now stops at the first refusal and says so. "Wake the orchestrator" did nothing after several failures. It tried to approve its own work where that is yours to do, and reviewed results without seeing what you had asked an agent directly.
- *Stopping and going on.* Stopping a task left the command its agent was running alive on Linux and macOS, and the agent went on for up to 20 seconds; both now end within a few seconds. What you asked of a task in a later message was lost when you stopped it and then went on. A queued task moved from an agent without quota to another one kept waiting for the first agent's reset.
- *Claude Code and Codex with a provider of their own.* Claude Code with its provider in the user settings, as CC Switch does, showed as signed in while every task failed with "Not logged in". A Codex with its provider in `config.toml` showed as not signed in.
- *Codex on Windows.* A Codex that was only signed in, and never set up in its own window, silently ran every task read-only. BrainSwat now selects Codex's `unelevated` sandbox for its runs when you have chosen none; your Codex settings stay as they are. The sandbox check no longer fails where the sandbox restricts PowerShell.
- *Antigravity.* With CLI 1.6.4, commands in a task could not write any file. As a Brain asked about commits, it no longer ends its turn by trying to read inside `.git`.
- *Changes and scope.* The changes of a task left out removed lines that begin with `-- ` and added ones that begin with `++ `, such as comments in SQL and Lua. A task allowed to change `src/**/*.py` was refused a change to `src/a.py`.
- *Servers and containers.* Commands on an environment connected in the workbench took a detour through the server: files could not be moved, a command ended after 180 seconds, and the computer took no new task meanwhile. They now run directly, also on environments you have already. When another computer has to run a command, it runs at most once, the agent learns whether one without a result may have run, its output no longer stays in the server's database, and it works with a sign-in too. A check that gets no answer keeps the last result, names from `~/.ssh/config` are looked up as ssh does it, and a refused login says why.
- *Opening a project.* A repository not on a branch named `main` was refused, a folder of several repositories became an empty project without a word, and a folder with `node_modules` or a virtual environment and no `.gitignore` was refused as too large. Opening now shows what it is doing, can be given up, and ends by itself when a drive does not answer.
- *Messages.* When an agent could not be installed, the reason now stays, with the installer's last lines and "Try again". Error messages stay until you close them.
- *Command line.* Started on a computer without Git, BrainSwat says so instead of ending with a Python error. `--data-dir ~/…` typed in PowerShell means your user folder. `bswat service install` no longer reports a working server as failed behind a system-wide proxy.

## 0.5.0b5

Antigravity executors stay inside their sandbox, a hosted Brain plans from the current code, and tests repeat less. Upgrade every Worker together with the server.

**Changed**

- A hosted Brain plans from the current code. Before each turn, the Worker on its machine prepares a full, read-only copy of the project at the latest commit of the integration branch; the Brain used to read its working directory, which could be old. When the copy cannot be prepared, the chat says why, and the server refuses new tasks from the Brain for that project in that turn; it can still answer, review and retry tasks. [The guide](docs/en/guides/brain-and-autonomy.md#which-code-it-reads) says what to do for each reason.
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
