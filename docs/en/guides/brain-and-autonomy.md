# The orchestrator and how much it decides

English · [中文](../../zh/guides/brain-and-autonomy.md)

The orchestrator is the agent that leads: it reads the code, splits your goal into tasks, hands them to the other agents, looks at the real changes, and accepts them or sends them back. It works only on projects it is connected to, and it cannot merge anything into `main`.

The classic view and the command line call it the **Brain**; it is the same thing.

Claude Code, Codex, AGY and [DeepSeek Harness](acp-agents.md#deepseek-harness) can orchestrate. Claude Code is the one used and tested most so far. Other agents only carry out tasks.

## Choose who orchestrates

When BrainSwat sets up the team, it picks one agent for this: the first it finds of Claude Code, Codex, AGY and DeepSeek Harness. Its card says "Orchestrator".

- **Let another one do it too:** click the role button on its card, the first one under the name, and switch on "Orchestrates too". The card shows "Connecting…" for a few seconds.
- **Choose per conversation:** the list below the message box names who gets your message. Pick another orchestrator there and it takes over from your next message; it knows what was said before. While a batch of tasks is running, this has to wait until the batch is done.
- **Stop it:** switch "Orchestrates too" off. The last one cannot be switched off.

An orchestrator is started only when there is something to decide, and uses no quota while idle. Before long unattended use of a subscription, read about [each vendor's terms](#accounts-and-vendor-terms).

It can also carry out tasks itself. "Who approves its own work" on its card says what happens then:

| Choice | After the checks have passed |
| --- | --- |
| **I do** (default) | It waits for your click |
| **Another agent** | It is merged once another agent's review has passed |
| **It does** | It reviews and merges the work itself. Changes outside the task still come to you |

To tell an agent something for this project only, click its card and use "Instructions for it". Its built-in prompt is under "Advanced" → "View or rewrite…"; a rewritten one holds for every project and no longer follows updates.

## Talk with it

Write in the box and press Enter. The orchestrator works out what you want:

- You want something done: it says in a sentence or two what it will do, and starts.
- You only ask, or want to talk it over: it answers and changes nothing.
- It cannot tell: it asks you.

It is told to speak only twice for a batch, at the start and with one report at the end, and in between only when it has a question, sees a risk or changes the plan. The tree of tasks in the conversation shows how far each one is. You can write at any time, to add something or to ask how it is going.

Say what you want, when it counts as done and what must not change. The tasks get much better.

To give work to one agent yourself, see [Working in the workbench](workbench.md#give-work-to-one-agent-yourself).

## The three levels

Choose one below the box. You can change it at any time:

| Level | The plan | Accepting work |
| --- | --- | --- |
| **Ask me first** | You see it first; work starts when you click "Go ahead". To change it, write what should be different | You |
| **Semi-auto** (default) | It goes ahead, and asks you if the plan grows much larger | The orchestrator. Risky changes come to you |
| **Full auto** | It goes ahead. It asks only before something that cannot be undone, is published outside, costs extra, needs new access or changes your goal | The orchestrator |

The classic view calls the first level "Suggest".

- **Risky** means more than 400 changed lines, a deleted file, or a change to dependencies (`package.json`, `pyproject.toml`, `Cargo.toml` and their lock files), `.github/`, `.env` files, SQL files or `schemas/`.
- **Much larger** means: more than 3 tasks were added, and more than half as many as the first plan had. The new tasks wait for you while the others go on.

Start with "Ask me first", and let go once you have seen a few good plans.

At every level, changes only reach BrainSwat's own branch until you click "Deliver". The one exception is a [pull request](connect-github.md#pull-requests), if you let the project open one by itself.

## Limits

A batch stops by itself after too many failures in a row, and after 8 hours. Tasks at work then finish, no new ones start, and you see "This batch is paused". "Resume" gives it the same time again.

Click the project's card, then "Settings":

- **Files agents may not change:** a task that would touch them is refused. Tasks you hand out yourself are not limited by this.
- **When quota runs out:** see [below](#use-less-quota).
- Under "Advanced": **Longest a batch may take** (up to 48 hours, also for a batch that is running) and **Longest a task may take** (up to 2 hours, for tasks that start afterwards).

## What it remembers

What you say in a conversation can be lost when a long conversation is compacted. What should stay goes into its memory: click "Memory" in the sidebar.

- **This project:** rules and lessons of this project. You write them, and so does the orchestrator when you state a rule that should hold from now on, or when it learns something that changes what it does next time. It tells you when it does.
- **Every project:** how you want it to work, for example "do not wait idly for results". Only you put notes here.

Where the two disagree, the project's note wins. Click a note to change it. Drag it to the other column, or use its ⋯ menu, to move or delete it; "Undo" right afterwards brings it back as it was. A note you wrote or edited is not changed by the orchestrator.

A note of the orchestrator says which conversation it comes from; click to open that. When it thinks a note holds everywhere it can only suggest so: the number of suggestions shows beside "Memory" in the sidebar, and you answer "Agree" or "No". What you change is what the orchestrator reads the next time it starts on something.

There is room for 10 notes for every project and 12 for each project, 200 characters each, because the orchestrator reads all of them every time. The other agents do not read them; what a task needs is written into the task.

## Use less quota

- **When an agent runs out:** choose in the project's "Settings". "Ask me" (the default) lets you hand the task to someone else; without an answer it goes on after the reset. "Give the task to a free agent" does that by itself when the wait is over half an hour. "Wait for the reset" does neither.
- **When the orchestrator runs out:** it waits for the reset and goes on by itself; nothing is lost. If its quota comes back early or you buy more, it goes on once that is read. Open its card and click "try now", or choose another model, and it tries again at once.
- **Less effort for simple tasks:** a switch on the orchestrator's card, off by default. The orchestrator may then give simple tasks a lower effort. Never more than the agent's own setting, and the model stays the same. A task that is sent back runs with the agent's own effort again. A lower effort can mean more rework, so look after a while whether it pays.
- **One account on several computers:** give those agents the same "Name of its account" (on the card, under "Advanced"). Their quota then counts as one, and tasks are not moved between them when it is used up.

Claude Code reports its quota only while it works, so its number can be old.

## When it needs you

A white person in an orange disc marks everything that waits for you: on a card, in the conversation, in the sidebar and beside the project's name when it is in another project.

To hear about it away from the computer, open "Connections" → "Phone messages" → "Set up messages". Choose Feishu, DingTalk, WeCom, Telegram or your own service, enter the bot's address and click "Send a test and save". You get a message when something waits for you, a batch finishes or the orchestrator stops. It names projects and tasks and contains no code.

If the orchestrator does not respond, see [Troubleshooting](troubleshooting.md#the-orchestrator).

## Which code it reads

Before each of its turns, BrainSwat prepares a copy of the project's newest code for it. The copy can only be read, and your folder is not touched. New commits of your own arrive with "Get the newest code" on the project's card. Git submodules are not included.

If the copy is not ready, the orchestrator still answers, reviews and handles the tasks there are, but it cannot hand out new ones, so that it does not plan from old code. It says so, and "Worked through … steps" under its reply has a line that begins "⚠️ No code copy of …", with the reason. Do what the table says, then **write again**:

| Reason | What to do |
| --- | --- |
| `git clone failed`, `git fetch failed`, or it could not tell the server | Check that its computer is on and reaches the server: "Computers" → "Check the network" |
| BrainSwat on its computer is too old | [Upgrade it](upgrade-and-backup.md#workers-on-other-machines) |
| It was not ready within the time limit | The limit is 5 minutes, which can be too short for the first copy of a large repository. The copying goes on; write again a little later |
| An old copy could not be deleted | Close the program on that computer that uses its files |
| Codex's sandbox cannot read the files of the copy | Let Claude Code orchestrate |

With AGY there is one more limit: as an orchestrator it runs no commands, so it cannot look at older Git history.

## Only in the classic view

"Settings" at the bottom left → "Classic view" opens it. There you find:

- **A session of your own as the Brain.** Instead of letting BrainSwat start it, you can keep Claude Code open yourself. Select the Brain's card in "Build", choose "Brain working directory only" as the "Registration scope", enter the directory and click "Activate Brain". Leave "Hosted (event-driven turns)" in "Advanced Settings" off. Then start Claude Code in that directory, allow `ma-broker` from `.mcp.json`, and tell it to work as the Brain. It reads the code in that directory, which you keep up to date.
- **"Revoke Brain"** makes its token invalid at once and removes the `ma-broker` entry from the CLI's configuration. To use the agent again, click "Activate Brain" on the same card; it gets a new ID, and old conversations do not move over.
- **"Reset Brain session"** in a conversation starts a fresh session.
- **Old instruction files.** Versions before 0.5.0b4 wrote a block into `CLAUDE.local.md`, `AGENTS.md` or `GEMINI.md`. "Build" then says how many old files can be removed: click "View", then "Remove old instruction files". Only that block goes.

## Accounts and vendor terms

BrainSwat only runs each vendor's official command line, with your own account and quota. It does not store their sign-ins or keys, rotate accounts or get around limits. If the settings of Claude Code name another provider, as CC Switch does, it uses the key there to run Claude Code and to ask that provider for its models, and DeepSeek also for the balance. Check that your use fits each vendor's terms.

As of December 2026, [Antigravity](https://antigravity.google/terms) expressly allows other tools to run its CLI. [Codex](https://learn.chatgpt.com/docs/non-interactive-mode) allows a ChatGPT sign-in but recommends an API key for automation. Anthropic does not say whether unattended runs driven by another tool count as ordinary individual use ([help article](https://support.claude.com/en/articles/15036540), [legal page](https://code.claude.com/docs/en/legal-and-compliance)). For long unattended runs an API key is the safer choice. We cannot make promises about your account.
