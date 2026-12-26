# Feature book

English · [中文](../../zh/reference/features.md)

Every feature has a fixed ID that release notes, issues and tests refer to. Expand a layer for details. The Brain is the agent that plans; the workbench calls it the orchestrator.

> **This is the goal for the full release; some entries are not finished or not verified in the beta.** The ones that matter most: macOS is untested, and with the server running directly on Windows, tasks have been completed with Antigravity and OpenCode but not yet with Codex or Claude Code (NET-02); AGY and DeepSeek Harness have not completed a full run as the Brain (ORC-07); webhook and GitHub issue triggers do not exist yet (ORC-13). Section 2 of the [ROADMAP](../../ROADMAP.md) (Chinese) lists what is open for each ID.

<details>
<summary><b>🧠 Orchestration: the Brain leads</b> (17)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| ORC-01 | Goal breakdown | Describe a goal in one sentence; the Brain reads the code and splits it into a dependency-ordered task graph, each task with an objective, acceptance criteria, allowed paths and verification commands |
| ORC-02 | Routing by strengths | The Brain assigns each task to the agent best suited for it (backend, frontend, review, …); independent tasks run in parallel |
| ORC-03 | Real diff review | The Brain reads the actual change, not the executor's own summary, checks every acceptance criterion, and sends work back with file-and-line feedback |
| ORC-04 | Cross review | For risky changes, ask a different agent for a read-only review before accepting |
| ORC-05 | Autonomy levels | Choose beside the message box, at any time: "Ask me first" shows you every plan and leaves the approval to you, "Semi-auto" goes on by itself and asks when the plan grows or a change is risky, "Full auto" decides by itself, also overnight. The classic view calls the first one Suggest |
| ORC-06 | Hand risky calls to you | In Semi-auto, a change of more than 400 lines, a deleted file, or an edit to dependency files, `.github/`, `.env`, SQL files or `schemas/` stops and waits for your review. With "Ask me first" every result waits for you; in Full auto the Brain decides about these too |
| ORC-07 | The Brain sleeps between events | The Brain starts only when something needs a decision and uses no quota in between; Claude Code, Codex, AGY and DeepSeek Harness can all act as the Brain, and a conversation can change from one to another between batches, or in the middle of one while its Brain is on another computer that is offline |
| ORC-08 | Talk to the Brain | Write to the Brain at any time, add requirements mid-run, and read its replies. What you typed and did not send is kept for each project, conversation and task, also when the page is loaded again |
| ORC-09 | Stall recovery | A stuck Brain, or one out of quota, is detected and woken up automatically once its quota resets |
| ORC-10 | Bounded runs | Every run has retry, timeout and consecutive-failure limits; hitting one trips a circuit breaker and pauses the run, so quota never burns without end |
| ORC-11 | Quota-aware planning | Before planning, the Brain looks up every reachable agent's remaining quota and reset time: big tasks go to the most headroom, small ones use up quota about to reset, and non-urgent work waits for the next reset |
| ORC-12 | Any model can be the Brain | Guardrails live in the framework, not the prompt: tasks that touch protected files, scopes that cover the whole repo, and plans that keep growing are stopped at submission with the reason, costing no attempt; a machine with a broken environment is paused and you are told. Even a cheaper model can safely be the Brain |
| ORC-13 | Scheduled work | Write down what should happen and when: every day, on chosen weekdays, or every few hours. At each time a new conversation opens and the Brain gets your text, for example a nightly dependency upgrade. "Ask me first" is preset. New commits of the main branch are brought in first; on a conflict nothing starts and you are told. A time is skipped while a batch is open, missed times are made up once, and after three failures in a row it switches itself off and tells you. Results wait for you to deliver them, unless you let the project open pull requests by itself. Webhook and GitHub issue triggers do not exist yet |
| ORC-14 | Memory: preferences and project notes | What you said once is not lost when a session ends. Memory has two layers: **preferences** hold for every project, say how you want the Brain to work, and only you write them; **project notes** are one project's rules and lessons, written by you and by the Brain, and win where they disagree with a preference. The Brain reads both every time it looks at a project, also after its session was compacted, restarted or moved to another model. When the Brain thinks a project note holds everywhere it can only suggest that: the suggestion shows in your inbox and you decide whether it becomes a preference or stays in the project. "Memory" in the sidebar opens a page that shows who wrote each note and which conversation it came from, and opens that; there you add, edit and delete notes and drag them to the other layer, and moving and deleting can be undone; each layer has a limit, and executors do not read them |
| ORC-15 | Explorations: try several approaches, keep one | When the right approach is unclear, several agents try one each: an exploration runs and is checked as usual, several may change the same files at once, and approving one merges nothing and keeps its report and its branch. "Go on from here…" builds on the one you choose, and approving that task merges both changes. Ask the Brain for explorations in the conversation; to hand one out yourself, use the classic view. Only you can delete an exploration's branch |
| ORC-16 | Child conversations | Every task is a conversation you can go on with, kept under the one it came from: see what happened, the checks and the result. Going on after it ended makes a follow-up task; what you say while the agent works waits and is passed on when that round ends. You can also hand work straight to one agent, past the orchestrator |
| ORC-17 | One agent can do both | The Brain can also carry out tasks, so one agent is enough to start. You choose who approves its own work: you (the default), another agent's review, or itself once the checks pass |
| ORC-18 | Stop at any time | One click ends the orchestrator's answer while it is still working on it: what it said stays, and the tasks go on. "Stop batch" cancels the tasks and stops the orchestrator too. It does not start again by itself, and your next message continues in the same session. The same goes for an orchestrator on another computer that is connected |
| ORC-19 | Show pictures and files to the orchestrator | Paste a screenshot, drop files or choose them: up to 10 a message, 20 MB each. Only the orchestrator sees them and writes what matters into the tasks; they never go into the repository or to another agent. When it is not known whether the model can see pictures, the page says so before you send |

</details>

<details>
<summary><b>🤖 Execution: bring the agents you already have</b> (9)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| EXE-01 | Four CLIs built in | Claude Code, Codex CLI and Antigravity (AGY) work out of the box with your own signed-in subscriptions; DeepSeek Harness uses your own DeepSeek account, paid by use, and has done only a few small tasks with it so far |
| EXE-02 | Any ACP agent | Any agent that speaks the Agent Client Protocol becomes an executor with a one-line launch command. OpenCode, Cursor, Grok Build and WorkBuddy are found by themselves and added with a click; only OpenCode has been run end to end. Others are added by their command in the classic view. An ACP executor reads and writes the disk itself, so its isolation depends on the agent's own settings (a guard, not a sandbox) |
| EXE-03 | Any command-line tool | CLIs without ACP support plug in through a command template |
| EXE-04 | Isolated worktrees | Each task runs in its own git worktree, so many agents work at once without stepping on each other or on your working copy (for ACP executors see EXE-02: where they can write depends on the agent's own settings) |
| EXE-05 | Fixes resume the session | When work is sent back, the executor continues in its original session with its context intact instead of starting over; AGY starts a new session that gets the code so far, the last summary and the comments |
| EXE-06 | Quota-aware dispatch | An agent without quota gets no new tasks. When one runs out you choose, for each project, what happens: ask you (the default; without an answer the task waits for the reset), give the task to a free agent of the same kind, or always wait. Agents that share an account count as one |
| EXE-07 | Quota at a glance | Each agent's card shows its remaining quota and reset time as its own program reports them. An agent paid by use with a DeepSeek account shows the balance instead. Usage is shown for each batch and task |
| EXE-08 | Free mock executor | A built-in mock executor lets you try the whole flow without spending any quota |
| EXE-09 | A lower effort per task | With a switch on, the Brain may give simple tasks a lower effort and says why; the executor card's effort is the ceiling and the model stays; in the classic view you can choose it too when you dispatch, and the task's details show the effort that ran |
| EXE-10 | Skills, and who gets them | Add a skill from a folder or a Git address: you see all of its files and scripts first, then tick in one table which agents get it. An agent that is not ticked is not told of it and cannot open it by name. A new version shows what changed and is taken only on your click. A skill cannot widen an agent's permissions. Skills in the project and those you installed yourself are listed too, with who finds them. Claude Code, Codex, AGY and OpenCode can be ticked |

</details>

<details>
<summary><b>✅ Verification: tests decide</b> (5)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| VER-01 | Only real exit codes count | "I tested it" from an executor counts for nothing; the Worker runs your verification commands itself and decides by their real exit codes |
| VER-02 | Automatic fix rounds | When verification fails, the failure output goes back to the executor for another round, until it passes or the retry budget is spent |
| VER-03 | A full check at the end | The full test suite can run once when all tasks of a batch are done, and again before delivery; a failure is fixed within the same batch. In the classic view you can also have every single merge tested before it counts |
| VER-04 | Scope checks | Each task names the paths it may change, and tasks with the same paths wait for each other. A change outside them is pointed out before anyone approves it, and the Brain can approve it only with a reason |
| VER-05 | Project default checks and environment | Give a project default verification commands that every dispatch picks up, and override them per task; for an existing repository, add prepare commands (such as `uv sync --locked` or `npm ci`) that install the project's own dependencies before each task, so the executor and the checks run in the project's own environment |
| VER-06 | Undo an approved task | Until it is delivered, an approved task can be undone: its change leaves BrainSwat's branch, the other tasks' changes stay, and it counts only if the checks pass. If it conflicts with later work, nothing changes and an agent can take it out. An undone task can be put back or done again |

</details>

<details>
<summary><b>📦 Delivery: get results safely</b> (6)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| DLV-01 | Integration branch | Every accepted change lands on `agent/integration` first; automation never touches your main branch |
| DLV-02 | GitHub pull requests | A project opened from GitHub is delivered as a pull request with its test results, with the login you connected; a local repository whose `origin` is on GitHub can get one on top of its merge. The main branch is never pushed and nothing is forced. For a repository on another host (GitLab, Gitea, a server of your own) the result is pushed to a new branch, `bswat/agent-integration`, and you decide there whether to merge it. So far this was tried with a simulated Git host only |
| DLV-03 | One-click delivery | "Deliver" on the project's card shows all changes, sorted by task, and says what will happen: a local repository gets them merged into its branch (`main` by default), a project from GitHub a pull request, one from another Git address a new branch there, a plain folder its files written back. A merge runs on a temporary branch with the full check, and your branch moves only if everything passes. Without a check command, the result can go to a new branch instead |
| DLV-04 | Get the newest code | One click brings what is new in your repository, on GitHub or in your folder to the agents. When both sides changed, a merge is made; on a conflict nothing changes, and an agent can settle it. Uncommitted changes are named, because agents do not see them |
| DLV-05 | Beyond code | Designs, documents and other non-code deliverables go through the same dispatch, execute, review and merge flow. Pictures, PDFs, Markdown, web pages, audio and video open in the workbench, with changed pictures side by side; Word, Excel and PowerPoint open too after a one-click install under Connections, converted on your own computer |
| DLV-06 | One project, code from several places | Git repositories in different places, Git addresses and plain folders can be opened as one project, and agents see all of it. Sync and delivery act only when every place passed its checks: a pull request for each GitHub repository, linked to each other, a new branch for other repositories, files written back for folders. Several pull requests on real GitHub repositories are not verified yet |

</details>

<details>
<summary><b>🖥️ Multi-machine: home and office machines work together</b> (7)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| NET-01 | Join with one command | Create a command in the workbench, run it on another computer within ten minutes, and it joins, with its installed agents found by themselves |
| NET-02 | Cross-platform | The server, the Workers and the Brain run on Linux (WSL included) and on Windows, mixed freely in one team. macOS is meant to work too, but nobody has tested it |
| NET-03 | Pairing over Tailscale | Download, switch on and sign in to Tailscale under "Connections", and your own computers find each other. Press "Join", compare a six-digit number, press "Approve": one now works for the other, and Claude Code or Codex there can also be the orchestrator. Both sides show whether the other is online and what it works on, and reconnect by themselves. Your Tailscale settings stay as they were |
| NET-04 | Servers and containers | Put a server, a container or WSL onto the canvas, and the agents you allow run commands there; on SSH servers they can also move files, only inside the folder you name. When several agents share one, a benchmark can ask to run alone while other commands and transfers wait for it |
| NET-05 | Nothing lost on disconnect | Work is leased and heartbeated; when a machine drops, its expired tasks are reclaimed and dispatched again |
| NET-06 | One-click upgrades of other computers | "Computers" shows the version on each computer; when one differs, one click brings it to the server's version, and a failed upgrade goes back by itself |
| NET-07 | Open a project from anywhere | From a folder on this computer or on another one that joined, from a Git address, or from the list of your GitHub repositories. Before a folder on another computer is taken, you see what will come along; a folder that is not a Git repository works too. The original is not changed until you deliver. A token for a private repository stays in a file on the computer that runs BrainSwat |

</details>

<details>
<summary><b>👀 Observability and control</b> (14)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| OBS-01 | Canvas | Agents, the project and the servers they use are cards on one canvas, and each card says what it is doing and what it needs from you. What is not on a project's canvas has no access to it. Archived projects can be restored or, in the classic view, deleted for good. The lines between the cards are the permissions: click one to change or cut it, pull from the edge of a card to draw one |
| OBS-11 | The chat is the workbench | Everything starts in a conversation: talk to the Brain, discuss approaches, ask about the code or check status without creating tasks; when it's time to build, say so and the Brain begins (at "Ask me first" it shows you the plan before), and the tasks, their progress and their checks show up in the same conversation, with approve and send-back one click away. Who plans and how much it decides is chosen beside the message box; which agents may work and what checks run can be set for one conversation |
| OBS-12 | The conversation is the Brain's session | Whatever the Brain says in its session lands in the conversation, so nothing it reports gets lost; while it plans, watch which files it reads and which tools it calls, then expand the folded thinking steps afterwards |
| OBS-13 | Tabs and a window for each project | Files, changes and deliveries open in tabs beside the canvas, two next to each other if you like. Each project can have a window of its own, and is open in only one, so that work is not given out twice |
| OBS-14 | Search | Press Ctrl+K to find conversations of the project by title and by what was said in them, archived ones too, and files by name. Click a sentence to land on it in its conversation |
| OBS-02 | The classic view | The older interface with its Run and Build modes shows the same projects and is one click away under Settings. A few advanced settings exist only there |
| OBS-03 | What waits for you | Everything that needs a decision has one mark, an orange disc with a person: on the card, in the conversation, in the sidebar and beside other projects, with the buttons to decide right there |
| OBS-04 | Live progress | See which file an agent is editing, which command it runs and which step it is on: on its card, in the tree of tasks in the conversation, and in the order of tasks on the canvas, which shows what waits for what |
| OBS-05 | Task details and changes | Each task's request, every attempt with its log, the output of the checks, and all changes with colours, in one column or side by side |
| OBS-06 | One-step dispatch | Choose an agent instead of the Brain under the message box, and your text becomes its task |
| OBS-07 | Plain-language status | Every run and task says in one plain sentence what is happening and who the next step waits on |
| OBS-08 | Messages to your phone | Get a message in Feishu/Lark, DingTalk, WeCom, Telegram or your own service when something waits for you, a batch finishes or the Brain stops. It names projects and tasks and holds no code |
| OBS-09 | Chinese/English UI, light/dark themes | Switch the interface between Chinese and English, in a light or dark theme or following the system; results, refusal reasons and common errors from the server follow the switch |
| OBS-10 | BrainSwat on your phone | Switch it on under "Connections" and scan a code once: follow progress and files, send messages, decide what waits for you, approve or send back work, undo and deliver. It goes over your own Tailscale and works with the Windows program too; settings are changed on the computer only, and a lost phone is removed by itself |

</details>

<details>
<summary><b>🛡️ Safety and compliance</b> (8)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| SAF-01 | Main branch protection | Automation never writes or force-pushes `main` / `master`; the server-side Git gateway enforces it |
| SAF-02 | Edges are permissions | Agents dispatch only to teammates and change only projects their edges allow, checked at both dispatch and claim time (for ACP executors see EXE-02: acceptance checks the scope of changes inside the worktree only) |
| SAF-03 | Network authentication | Local-only by default; on LAN or Tailscale every request needs the operator token. A paired computer comes in by an entrance of its own that allows only what its work needs, never your pages. Phones have another one: it takes only a phone of your own Tailscale account that has scanned a code, allows only the actions on a list, and the operator token never reaches the phone |
| SAF-04 | Official CLIs only | Agents are driven only through their official programs' headless modes with your own sign-in; subscription sign-ins are never read or copied, accounts are never rotated, and quotas are never bypassed. If Claude Code's settings name another provider, their key is used to run Claude Code and to ask that provider for its models and, with DeepSeek, the balance; it is not stored or shown |
| SAF-05 | Zero telemetry | No usage data is collected or sent. Outbound requests come from features you set up or click (messages to your phone, git hosts, installing agents, a provider's models and balance); the Windows program also looks for a new version once a day |
| SAF-06 | Full audit trail | Every dispatch, execution, verification and merge is recorded in an event stream, so you can trace who did what and when |
| SAF-07 | Read-only inspection guard | Let an agent only look at the state of a server; common write operations and dangerous commands are blocked, and so is file transfer (a guard, not a sandbox) |
| SAF-08 | Four permission levels | Every task runs at one level: read only, change code, change code with network, or no limits. You set the limit of each agent in each project; the orchestrator chooses within it and asks you for more, which then holds for that one task. Limits an agent cannot guarantee on a computer are named, and you are asked once. What each agent can guarantee: [Permission levels](../guides/permissions.md). Not verified on Windows and macOS |

</details>

<details>
<summary><b>🚀 Install and get started</b> (6)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| INS-01 | One-line trial | Once installed, `bswat demo` runs a full round on your machine with the mock executor, no subscription needed |
| INS-02 | One-line install | One `curl` command installs it with its own Python; `bswat service install` keeps it running in the background, and you open your browser |
| INS-03 | From a folder to a team | Open a folder, and BrainSwat finds the agents on your computer, connects them, chooses one to plan and works out the check command. Or take over the team of another project |
| INS-04 | Bilingual docs | The README, quick start and this document all come in English and Chinese |
| INS-05 | One-click install, update and sign-in of agents | Under "Computers", in "Add" and while the team is set up: "Install" or "Update" Claude Code, Codex, AGY, DeepSeek Harness and WorkBuddy, and "Sign in" with the agent's own sign-in page. If the last two need a Node.js and there is none, BrainSwat downloads one that only they use. For an agent on another computer, the command to sign in there is shown |
| INS-06 | Windows program | An installer for Windows: no terminal, Python, Git or administrator rights needed. It opens a window, stays at the bottom right of the screen when that is closed, looks for new versions, and opens a folder you drop on it or right-click. When something waits for you or a batch is done while no window is in front, Windows shows a notification; the switch is under "Settings" at the lower left. Its pages open on that computer only; it can be paired with your other computers (NET-03). It has not been tried on Windows 11 |

</details>
