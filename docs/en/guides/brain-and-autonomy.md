# The Brain and its autonomy levels

English · [中文](../../zh/guides/brain-and-autonomy.md)

The Brain is the agent that leads: it reads the code, splits the work, dispatches it to executors, looks at the real diff, and accepts the result or sends it back. It can only manage projects it is connected to, only dispatch to executors you connected it to, and cannot merge anything into `main`.

Claude Code, Codex and AGY can all be a Brain. Claude Code is the one used and tested most so far. [Upgrade the Worker on the Brain's machine](upgrade-and-backup.md#workers-on-other-machines) so a hosted AGY Brain can dispatch new tasks from [each turn's code copy](#which-code-a-hosted-brain-reads), review changes and merge them.

## Activate the Brain

Select the Brain card in Build mode, then:

1. For "Registration scope", choose "Brain working directory only". For "Brain working directory", enter the directory it runs in, usually the project repository. A Brain you keep open yourself reads the code there; a hosted Brain reads [a copy prepared for it](#which-code-a-hosted-brain-reads).
2. Click "Activate Brain" and wait until all four checks pass.
3. Choose how it runs:
   - **Hosted:** turn on "Hosted (event-driven turns)" in "Advanced Settings". The server wakes it only when there is something to decide, and it exits afterwards. It uses no quota while idle. Before long unattended use of a subscription, read about [each vendor's terms](#accounts-and-vendor-terms).
   - **Your own session:** start Claude Code in that directory, allow `ma-broker` from `.mcp.json`, and tell it to work as the Brain. It then fetches its instructions from the server.

When you no longer use this Brain, click "Revoke Brain" on its card: its token stops working immediately, and its machine removes the `ma-broker` entry that activation wrote into the CLI's configuration (once it is connected, if it is offline now). An entry another Brain wrote since then is left alone. A Worker of an older version does not remove it, and Studio then tells you to do it by hand.

To use a Brain again after revoking it, click "Activate Brain" on the same card. The old ID and the old token cannot be restored, so the card gets a new ID (for example `my-brain-2` after `my-brain`). The new identity starts with its permission switches and hosting off; turn on the ones you need again. Runs and conversations of the old identity do not move over.

The Brain's instructions (its duties and what the canvas connects it to) come with its session, so there is nothing to sync: a hosted Brain gets them in the first message of each new session and again with the next turn after you change the canvas or after its CLI compacted a long session, and a session of your own fetches them when you tell it to work as the Brain. Nothing is written into the working directory, so other sessions you open there are not told to act as the Brain.

The Worker on a hosted Brain's machine fetches each change for review, so the Brain sees the full diff even when the server runs elsewhere. For AGY, the Worker writes the commit list and full diff to files so AGY can review the change and merge it into the integration branch. If the fetch fails or the review files aren't ready, the change comes to you for review. A Brain you keep open yourself fetches the code on its own.

Earlier versions wrote these instructions into a file in the working directory (`CLAUDE.local.md`, `AGENTS.md` or `GEMINI.md`). After upgrading, Build mode shows "N old instruction file(s) can be removed" at the top: click "View", then "Remove old instruction files". Only the block BrainSwat wrote is removed; the rest of the file stays.

## Which code a hosted Brain reads

The code in the working directory may be old. So before each hosted turn, the Worker on the Brain's machine prepares a full copy of the project's code, exactly at the latest commit of the integration branch when the turn starts, and the Brain plans from it. The copy is in the Worker's own directory, and your working directory is not touched. The Brain can only read it, and it is restored to a clean state every turn.

When the copy is not ready, the turn still runs: the Brain can answer you, review, and handle existing tasks. But the server refuses new tasks from it for that project, so that it does not plan from old code. You will see:

- The Brain tells you in the chat that it has no code in this turn and cannot dispatch new tasks.
- "Thinking process" under that reply has a line "⚠️ No code copy of … in this turn", followed by the reason. When the Worker is too old there is no such line, only what the Brain says.

Act on the reason, then **send another message** so that the Brain goes on. The new turn prepares the copy again:

| Reason | What to do |
| --- | --- |
| Fetching the code failed (`git clone failed`, `git fetch failed`), or the Broker could not be told | Check that the machine can reach the server: open "Node Hub → Diagnostics", select it and run "Ping" |
| The Worker is too old | [Upgrade the Worker on that machine](upgrade-and-backup.md#workers-on-other-machines) |
| It was not ready within the time limit | Preparation may take up to 5 minutes, which can be too short for the first clone of a large repository. The clone goes on in the background, so send your message a little later |
| An old copy could not be deleted | Close the program on that machine that is using files of the copy |
| Codex's sandbox cannot read the files of the copy | Use Claude Code as the Brain, or keep a Brain open yourself |

There is one exception: if the Worker loses contact with the server while preparing the code, the turn may not start; it counts as a failure and is retried automatically a little later, stopping after three failures in a row. What to do is the same as in the "Fetching the code failed" row above.

If a permission denial interrupts an AGY turn, the system marks the turn as failed, lists the denied permissions and retries automatically. It stops after three consecutive failures.

There are some limits:

- This is for hosted Brains only. A Brain you keep open yourself reads the code in its working directory, which you keep up to date.
- A hosted AGY Brain has no terminal, so it cannot inspect earlier Git history. In testing, allowing terminal commands let AGY bypass the sandbox and write files without human approval.
- The copy follows the integration branch. New commits in the upstream repository or your local one arrive only after you click "Sync ↓" on the project card.
- The content of git submodules is not included.
- Only the projects a turn is about are prepared. When a Brain is connected to several projects, ask for work on another one in that project's conversation.

## Talk with it

In Run mode, click the new chat icon (a pen on paper) above the list:

- **Send** (the up arrow) only talks. The Brain reads code and changes nothing.
- **Start work** takes what you typed as the goal and starts a run. You can keep sending messages while it runs, to add requirements or ask how it is going.

Say what you want, when it counts as done and what must not change. The Brain's tasks get much better.

Each time the Brain looks at a run it sees which of its executors are free and on which environments a task's command is running, and before it stops it gives a free executor the work that does not depend on what is still running. Rules of your own for a project ("measure on both servers at once") go into the Brain card's instructions, under "This canvas only": the Brain gets them with its next turn.

## The three levels

Choose one below the input box. You can change it at any time:

| Level | The plan | Accepting work |
| --- | --- | --- |
| **Suggest** | Starts after you approve it | You |
| **Semi-auto** (default) | The Brain goes ahead; asks you if the plan grows much larger | The Brain. A change that is too large (over 400 lines by default), deletes files or touches a path you marked as high risk comes to you |
| **Full-auto** | The Brain goes ahead, and may start work itself when it answers you. It settles choices that can be undone, and asks only before something irreversible, published outside, costing extra, needing new access or changing your goal | The Brain |

In semi-auto, the original plan is the tasks the Brain dispatched first. When tasks added later exceed half of the original plan and are more than 3, the new tasks wait for your approval while tasks already dispatched keep running; once you approve them, the addition count starts over.

Start with "Suggest", and let go once you have seen a few good plans.

At every level, changes only reach the integration branch and you click Deliver. Retries, time and failures in a row all have limits, and reaching one pauses the run.

A run may take 8 hours by default; the line under its title says until when. At the limit, tasks in progress finish, no new ones start, and resuming gives it the same time again. To allow more, change it on the project card under "Advanced Settings → Coordination Rules", up to 48 hours. A change applies to open runs at once. In the same "Coordination Rules" section, you can also set "Default task time limit (minutes)" (1 to 120 minutes, used for tasks without their own limit and applied to tasks that start after the change) and "Protected files" (Brain-dispatched tasks whose scope touches these files are rejected, while tasks you dispatch yourself are not limited; leave blank to protect none).

## Memory

What you tell the Brain in a chat lives in that session, and a long session is compacted or replaced. Memory is what stays: select a project's card, open its settings and go to "Memory".

- **Preferences (all projects):** how you want the Brain to work, for example "do not wait idly for results". Only you write them.
- **Project notes (this project):** the project's rules and lessons. You write them, and so does the Brain when you state a rule that should hold from now on or when it learns something that changes what it does next time. It tells you what it recorded. A project note wins where it disagrees with a preference.

The Brain reads both layers every time it looks at the project, whichever model it runs on. When it thinks one of its project notes holds everywhere, a suggestion appears in your inbox: "Make a preference" moves the note up, "Keep in this project" leaves it where it is and the Brain does not suggest it again.

Each note shows who wrote it and the conversation it came from. You can edit, delete and move every note; a note you wrote or edited is yours, and the Brain cannot change it. A layer holds a few short notes (10 preferences, 12 project notes, 200 characters each), because the Brain reads all of them at every turn: when one is full, merge or delete. Executors do not read memory; the Brain puts what a task needs into the task.

Rules about a role on one canvas still belong in the card's instructions; memory is for what you and the Brain learn along the way.

## Use less quota

- **A lower effort per task:** select the Brain's card and turn on "Let the Brain lower the effort per task" (off by default). The Brain may then give simple, fully specified tasks a lower effort, and says why. While it is off, the Brain does not do this. A task that is sent back or retried runs with the card's effort again. The model stays the same, and the effort on the executor's card is the ceiling. Executors whose card sets no effort are not affected. When you dispatch a task yourself, you can choose the effort under "More options" without the switch. The task's technical details show the effort that ran, or why your choice was not applied. A lower effort usually needs fewer tokens but may need more rework, so check after a while whether rework has increased. Each CLI accepts different effort levels: "Reasoning Effort" on an Agent card lists only the levels that CLI supports (ACP has no reasoning effort setting), and if an unsupported level is already selected, Studio notes that it does not take effect and the CLI uses its default effort.
- **One account:** if executors on several machines are signed in to the same subscription, give them the same "Account label". Their quota is then counted as one, using the latest reading for display and for dispatch.
- **Out of quota:** a hosted Brain waits for the reset and continues by itself; what happens meanwhile is kept for it. Give it another model and it tries again at once. When an executor runs out, its task waits for the reset, and starts early if a new reading shows quota left before then. Claude Code reports its quota only after it has run, so its tasks cannot always start early.
- **The Brain's own usage:** a run's card shows "Brain usage" apart from the executors' usage. When a task finishes while others in its run are still being worked on, the Brain waits up to 10 minutes and reviews them together. Your messages, failures and questions never wait. When a conversation has grown long, the Brain switches to a fresh session: when a new run starts, or during a run if the conversation gets very long. The fresh session carries the latest messages and the last report; during a run it also carries the run's goal, the status of its tasks and the latest reasons for accepting work or sending it back.

BrainSwat on the executor's machine needs a version with this feature too. Otherwise an effort set per task is not applied, and the task's details say so.

## When it needs you

"Needs you" in the top bar shows a number: plans to approve, tasks to accept, questions from the Brain and paused runs. Tasks you dispatched by hand are yours to accept, and the Brain leaves them alone. To hand them over, use the "···" menu on the conversation's "Runs" tab.

To hear about it away from the computer, open "Integrations" → "Phone notifications", choose Feishu, DingTalk, WeCom or Telegram, paste your bot's address and click "Send a test and save". It is saved once the service has taken the test message. You then get a message when something new waits for you, a run finishes or a Brain stops. Messages name projects, runs and tasks; they contain no code or conversation text. If the server has an address other devices can open, the message links to it.

If the Brain does not respond, see [Troubleshooting](troubleshooting.md#the-brain).

## Accounts and vendor terms

BrainSwat only runs each vendor's official command line, with your own account and quota. It does not read or store their credentials, rotate accounts or get around limits. Check that your use fits each vendor's terms.

As of December 2026, [Antigravity](https://antigravity.google/terms) expressly allows other tools to run its CLI. [Codex](https://learn.chatgpt.com/docs/non-interactive-mode) allows a ChatGPT sign-in but recommends an API key for automation. Anthropic does not say whether unattended runs driven by another tool count as ordinary individual use ([help article](https://support.claude.com/en/articles/15036540), [legal page](https://code.claude.com/docs/en/legal-and-compliance)). For long unattended runs an API key is the safer choice. We cannot make promises about your account.
