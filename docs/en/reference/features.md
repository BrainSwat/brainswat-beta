# Feature book

English · [中文](../../zh/reference/features.md)

Every feature has a fixed ID that release notes, issues and tests refer to. Expand a layer for details.

> **This is the goal for the full release; some entries are not finished or not verified in the beta.** The ones that matter most: macOS is untested, and the server has not run directly on Windows (NET-02); Codex and AGY have not completed a full run as the Brain (ORC-07); webhook and GitHub issue triggers do not exist yet (ORC-13). Section 2 of the [ROADMAP](../../ROADMAP.md) (Chinese) lists what is open for each ID.

<details>
<summary><b>🧠 Orchestration: the Brain leads</b> (15)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| ORC-01 | Goal breakdown | Describe a goal in one sentence; the Brain reads the code and splits it into a dependency-ordered task graph, each task with an objective, acceptance criteria, allowed paths and verification commands |
| ORC-02 | Routing by strengths | The Brain assigns each task to the agent best suited for it (backend, frontend, review, …); independent tasks run in parallel |
| ORC-03 | Real diff review | The Brain reads the actual change, not the executor's own summary, checks every acceptance criterion, and sends work back with file-and-line feedback |
| ORC-04 | Cross review | For risky changes, ask a different agent for a read-only review before accepting |
| ORC-05 | Autonomy levels | One choice per run: Suggest shows you every plan first, Semi-auto follows the plan on its own and asks you when the plan grows or a change is risky, Full-auto runs unattended all night |
| ORC-06 | Hand risky calls to you | Changes above a size threshold, deletions, or edits to paths you mark as high-risk stop and wait for your review (on by default in Semi-auto, optional in Full-auto) |
| ORC-07 | Resident Brain | The Brain can stay resident in the background and wake up only when an event needs it; Claude, Codex and AGY can all act as the Brain |
| ORC-08 | Talk to the Brain | Message the Brain from Studio, add requirements mid-run, and read its replies |
| ORC-09 | Stall recovery | A stuck Brain, or one out of quota, is detected and woken up automatically once its quota resets |
| ORC-10 | Bounded runs | Every run has retry, timeout and consecutive-failure limits; hitting one trips a circuit breaker and pauses the run, so quota never burns without end |
| ORC-11 | Quota-aware planning | Before planning, the Brain looks up every reachable agent's remaining quota and reset time: big tasks go to the most headroom, small ones use up quota about to reset, and non-urgent work waits for the next reset |
| ORC-12 | Any model can be the Brain | Guardrails live in the framework, not the prompt: tasks that touch protected files, scopes that cover the whole repo, and plans that keep growing are stopped at submission with the reason, costing no attempt; a machine with a broken environment is paused and you are told. Even a cheaper model can safely be the Brain |
| ORC-13 | Timer triggers | Set timer rules in a project's settings (every day at a time, on chosen weekdays at a time, or every few hours, in the Broker machine's time zone); at each time a conversation and a run open on their own and hand the goal you wrote to the Brain, for example a nightly dependency upgrade. The levels are the usual Suggest, Semi-auto and Full-auto, Suggest by default (tasks wait for your approval). Before the run starts, the main branch's new commits are synced into the integration branch; on a conflict no run opens and you are told. A time is skipped while the project has an open run, missed times are made up once, and a rule switches itself off and tells you after the number of failed runs in a row you set. Results go to the integration branch only. Webhook and GitHub issue triggers come in a later version |
| ORC-14 | Memory: preferences and project notes | What you said once is not lost when a session ends. Memory has two layers: **preferences** hold for every project, say how you want the Brain to work, and only you write them; **project notes** are one project's rules and lessons, written by you and by the Brain, and win where they disagree with a preference. The Brain reads both every time it looks at a project, also after its session was compacted, restarted or moved to another model. When the Brain thinks a project note holds everywhere it can only suggest that: the suggestion shows in your inbox and you decide whether it becomes a preference or stays in the project. "Memory" in a project's settings shows who wrote each note and which conversation it came from, and lets you edit, delete and move notes between the layers; each layer has a limit, and executors do not read them |
| ORC-15 | Explorations: try several approaches, keep one | When the right approach is unclear, have several agents try one each and compare: mark a task "Exploration (do not merge)" and it runs and is verified as usual, and several explorations may change the same files at once; accepting one merges nothing and keeps its report and its branch. Pick one and click "Continue from this": the next task starts from its commit, and accepting that task merges both changes. The Brain can use it and so can you when you dispatch; you delete an exploration's branch in the task's details, the Brain cannot |

</details>

<details>
<summary><b>🤖 Execution: bring the agents you already have</b> (9)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| EXE-01 | Three CLIs built in | Claude Code, Codex CLI and Antigravity (AGY) work out of the box with your own signed-in subscriptions |
| EXE-02 | Any ACP agent | Any agent that speaks the Agent Client Protocol becomes an executor with a one-line launch command. Verified with OpenCode (`opencode acp`); DeepSeek Harness, Cursor, Grok Build and WorkBuddy are discovered automatically but not yet run end to end; other ACP agents are configured the same way, and Gemini CLI needs an API key and is not verified. An ACP executor reads and writes the disk itself, so its isolation depends on the agent's own settings (a guard, not a sandbox) |
| EXE-03 | Any command-line tool | CLIs without ACP support plug in through a command template |
| EXE-04 | Isolated worktrees | Each task runs in its own git worktree, so many agents work at once without stepping on each other or on your working copy (for ACP executors see EXE-02: where they can write depends on the agent's own settings) |
| EXE-05 | Fixes resume the session | When work is sent back, the executor continues in its original session with its context intact instead of starting over; AGY starts a new session that gets the code so far, the last summary and the comments |
| EXE-06 | Quota-aware dispatch | Tasks go automatically to executors that still have quota; when one runs out, its task moves to an equally capable executor or waits for the reset |
| EXE-07 | Quota at a glance | Studio shows each agent's remaining quota, reset time and actual usage, read only from each CLI's official output |
| EXE-08 | Free mock executor | A built-in mock executor lets you try the whole flow without spending any quota |
| EXE-09 | A lower effort per task | With a switch on, the Brain may give simple tasks a lower effort and says why; the executor card's effort is the ceiling and the model stays; you can choose it too when you dispatch, and the task's details show the effort that ran |

</details>

<details>
<summary><b>✅ Verification: tests decide</b> (5)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| VER-01 | Only real exit codes count | "I tested it" from an executor counts for nothing; the Worker runs your verification commands itself and decides by their real exit codes |
| VER-02 | Automatic fix rounds | When verification fails, the failure output goes back to the executor for another round, until it passes or the retry budget is spent |
| VER-03 | Verify after merge | Optionally rerun the full test suite on the merged result, and advance the integration branch only if it passes; or run the full verification once on the integration branch after a run's tasks have merged (the closing check), and fix any failure within the same run |
| VER-04 | Scope checks | Each task may change only its allowed paths; out-of-scope edits are caught and rejected, and concurrent tasks never fight over the same files |
| VER-05 | Project default checks and environment | Give a project default verification commands that every dispatch picks up, and override them per task; for an existing repository, add prepare commands (such as `uv sync --locked` or `npm ci`) that install the project's own dependencies before each task, so the executor and the checks run in the project's own environment |

</details>

<details>
<summary><b>📦 Delivery: get results safely</b> (5)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| DLV-01 | Integration branch | Every accepted change lands on `agent/integration` first; automation never touches your main branch |
| DLV-02 | GitHub PRs | Accepted work is packaged into a GitHub pull request with its test results attached, so you review it on GitHub like a teammate's code. A project created from a GitHub repository needs no repository name or token filled in: the pull request goes to the project's repository, against its upstream branch, with the login you connected GitHub with. A project created from a git address (on any host) can also push its integration branch to the upstream as a branch of its own for you to open a pull request there; it never pushes the main branch and never forces |
| DLV-03 | One-click merge to the target branch (`main` by default) | A finished run's card and the project's card have a **Deliver ↑** button (on the project's card it sits beside **Sync ↓**, and their numbers count the commits waiting to be delivered and to be synced); what it does follows where the project's code came from (a repository on the Broker's machine merges into the target branch, a project from GitHub opens a pull request, a plain folder or a node's directory gets its files written back), and hovering it says exactly what a click will do, or why it cannot. Merging happens on a temporary branch and runs the full tests; the target branch (the imported branch for projects taken over from another branch) moves only if everything passes, and failures roll back |
| DLV-04 | Fetch to local | Pull the integration branch into your own source repository (on the Broker's machine, or on the node the project was imported from) and merge when you decide; a project imported from a plain directory (on the Broker's machine or on a node) gets its files back. The other direction is **Sync ↓** on the project's card: it brings the new changes of the source repository's `main`, the upstream branch or the node's directory into the integration branch (a plain folder is snapshotted again and never written); when both sides have new commits it makes a merge commit, verified first when the project verifies task merges, and on a conflict nothing changes and a conflict-resolving task can be dispatched |
| DLV-05 | Beyond code | Designs, documents and other non-code deliverables go through the same dispatch, execute, review and merge flow. Pictures, PDFs, Markdown, web pages, audio and video open in Studio, with changed pictures side by side; Word, Excel and PowerPoint open too after a one-click install on the Integrations page, converted on your own machine |

</details>

<details>
<summary><b>🖥️ Multi-machine: home and office machines work together</b> (7)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| NET-01 | Join with one command | Generate a one-time pairing code in Studio, run one command on another machine, and it joins with its installed CLIs detected automatically |
| NET-02 | Cross-platform | The Broker, Workers and the Brain all run natively on Linux, macOS and Windows, mixed freely in one team |
| NET-03 | Tailscale networking | Connect machines on different networks over Tailscale in split-tunnel mode, without changing your default route or DNS |
| NET-04 | Remote environments | Put a server or container that only one machine can reach onto the canvas, and authorized agents run commands there; for local environments and SSH servers they can also move files: sync code from the task worktree (only what changed) and bring results back, only under the work directory you set on the environment card; when several agents share one, a benchmark can ask to run alone while other commands and transfers wait for it |
| NET-05 | Nothing lost on disconnect | Work is leased and heartbeated; when a machine drops, its expired tasks are reclaimed and dispatched again |
| NET-06 | One-click node upgrades | Each node card shows the machine's version; when it falls behind, one click brings it up to the server's version, and a failed upgrade rolls back on its own |
| NET-07 | Import a project from any node | Import the code from the machine it lives on: pick the node and the path in Studio, preview the files, the size and what will be skipped, then confirm, and that machine's Worker pushes it with its own credential: no token to find, no command to assemble. A directory that is not a git repository works too (on the Broker's machine as well), and the directory itself is left untouched. Finished work goes back to that directory in one click, and changes made there later come in with one click too (a plain directory is snapshotted again). When the code lives on GitHub, GitLab or another host, create the project from the repository's git address and the Broker clones it itself (a private repository's token is kept only in a file on the Broker's machine); new upstream commits come in later with one click. Once GitHub is connected under Integrations (you enter a code on GitHub's site and approve, and only the repositories you choose are opened), you pick the repository from a list when creating a project, with no address or token to find |

</details>

<details>
<summary><b>👀 Observability and control: Studio</b> (12)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| OBS-01 | Topology canvas | Lay out agents, projects and environments as a graph in your browser; edges are permissions, and what you see is exactly what is enforced. A canvas is one complete setup: copy it for another project and the team's edges move with it and the Brain takes on the new project, with nothing to reconnect or re-activate; delete canvases you no longer need. Projects on no canvas and archived projects are listed on the left in build mode, where you can put one back on a canvas, archive or unarchive it; an archived project with no work in progress can be deleted for good: you first see what will be removed, then its records and repository on the Broker are deleted, its project ID can never be used again, and its mirror repository and worktrees on each Worker node are left for you to clean up |
| OBS-11 | The chat is the workbench | The run center is a chat box: talk to the Brain, discuss approaches, ask about the code or check status without creating tasks; when it's time to build, hit "Start work" (in a Full-auto conversation the Brain may also start in its reply to you) and the task graph, live progress and verification show up as cards in the same conversation, with approve and send-back one click away. Options such as autonomy level, available agents and verification commands become pickers next to the input and project defaults |
| OBS-12 | The Studio chat is the Brain's session | Whatever the Brain says in its session lands in the Studio chat, so nothing it reports gets lost; while it plans, watch which files it reads and which tools it calls, then expand the folded thinking steps afterwards |
| OBS-02 | Run and Build modes | Build mode sets up the team; Run mode follows run progress; each stays uncluttered |
| OBS-03 | "Needs you" inbox | Everything waiting on you in one place: work to accept, tripped breakers, questions from the Brain |
| OBS-04 | Live progress | While a task runs, see which file the agent is editing, which command it runs and which plan step it is on, so you never wonder whether it is stuck |
| OBS-05 | Task details and diffs | Each task's spec, every attempt, verification output and the full diff, in one drawer |
| OBS-06 | One-step dispatch | Skip the Brain and send a task straight to one agent yourself |
| OBS-07 | Plain-language status | Every run and task says in one plain sentence what is happening and who the next step waits on |
| OBS-08 | Event notifications | Get notified through a webhook in your chat tool when a run finishes or needs your decision |
| OBS-09 | Chinese/English UI, light/dark themes | Switch the interface between Chinese and English, in a light or dark theme; results, refusal reasons and common errors from the server follow the switch |
| OBS-10 | Studio on your phone | Open Studio in your phone's browser over Tailscale: follow progress, work through the "Needs you" inbox, accept or send back work, message the Brain, and change an agent's model and effort, in a layout made for phone screens |

</details>

<details>
<summary><b>🛡️ Safety and compliance</b> (7)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| SAF-01 | Main branch protection | Automation never writes or force-pushes `main` / `master`; the server-side Git gateway enforces it |
| SAF-02 | Edges are permissions | Agents dispatch only to teammates and change only projects their edges allow, checked at both dispatch and claim time (for ACP executors see EXE-02: acceptance checks the scope of changes inside the worktree only) |
| SAF-03 | Network authentication | Local-only by default; on LAN or Tailscale every request needs the operator token |
| SAF-04 | Official CLIs only | Agents are driven only through their official CLIs' headless modes with your own sign-in; credentials are never read or copied, accounts are never rotated, and quotas are never bypassed |
| SAF-05 | Zero telemetry | No usage data is collected or sent; outbound requests come only from features you configure or click (notification webhooks, git hosts, installing official CLIs) |
| SAF-06 | Full audit trail | Every dispatch, execution, verification and merge is recorded in an event stream, so you can trace who did what and when |
| SAF-07 | Read-only inspection guard | Grant an agent read-only inspection of an environment; common write operations and dangerous commands are blocked, and so is file transfer (a guard, not a sandbox) |

</details>

<details>
<summary><b>🚀 Install and get started</b> (5)</summary>

| ID | Feature | What you can do |
| --- | --- | --- |
| INS-01 | One-line trial | Once installed, `bswat demo` runs a full round on your machine with the mock executor, no subscription needed |
| INS-02 | One-line install | One `curl` command installs it with its own Python; `bswat service install` keeps it running in the background, and you open your browser |
| INS-03 | Guided setup | An empty canvas starts a guide: enable an agent → create a project → connect them → dispatch your first task |
| INS-04 | Bilingual docs | The README, quick start and this document all come in English and Chinese |
| INS-05 | One-click CLI installation and updates | In Node Hub → Agents, select a machine and click Install or Update for Codex, AGY or Claude Code. The same product icons identify agents here and on the canvas. Studio shows the login status detected by the Worker. If it says “Not logged in”, sign in on that machine by running the displayed command as the Worker user, then click Re-check. |

</details>
