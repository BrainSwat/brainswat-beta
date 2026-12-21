# Changelog

What each release changes for people who use BrainSwat. Versions follow [PEP 440](https://peps.python.org/pep-0440/): `b` marks a beta.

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
