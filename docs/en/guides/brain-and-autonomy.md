# The Brain and its autonomy levels

English · [中文](../../zh/guides/brain-and-autonomy.md)

The Brain is the agent that leads: it reads the code, splits the work, dispatches it to executors, looks at the real diff, and accepts the result or sends it back. It can only manage projects it is connected to, only dispatch to executors you connected it to, and cannot merge anything into `main`.

Claude Code, Codex and AGY can all be a Brain. Claude Code is the one used and tested most so far.

## Activate the Brain

Select the Brain card in Build mode, then:

1. For "Registration scope", choose "Brain working directory only". For "Brain working directory", enter the directory it reads code in, usually the project repository.
2. Click "Activate Brain" and wait until all four checks pass.
3. Choose how it runs:
   - **Hosted:** turn on "Hosted (event-driven turns)" in "Advanced Settings". The server wakes it only when there is something to decide, and it exits afterwards. It uses no quota while idle. Before long unattended use of a subscription, read about [each vendor's terms](#accounts-and-vendor-terms).
   - **Your own session:** start Claude Code in that directory, allow `ma-broker` from `.mcp.json`, and tell it to work as the Brain. It then fetches its instructions from the server.

The Brain's instructions (its duties and what the canvas connects it to) come with its session, so there is nothing to sync: a hosted Brain gets them in the first message of each new session and again with the next turn after you change the canvas or after its CLI compacted a long session, and a session of your own fetches them when you tell it to work as the Brain. Nothing is written into the working directory, so other sessions you open there are not told to act as the Brain.

When a hosted Brain has code to review, the Worker on its machine fetches the change first, so a Brain on another machine than the server sees the whole diff too. If the change could not be fetched, or the Brain is AGY (its sandbox cannot read the fetched code), the Brain cannot merge it and it comes to you. A Brain you keep open yourself fetches the code on its own.

Earlier versions wrote these instructions into a file in the working directory (`CLAUDE.local.md`, `AGENTS.md` or `GEMINI.md`). After upgrading, Build mode shows "N old instruction file(s) can be removed" at the top: click "View", then "Remove old instruction files". Only the block BrainSwat wrote is removed; the rest of the file stays.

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
| **Semi-auto** (default) | The Brain goes ahead | The Brain. A change that is too large (over 400 lines by default), deletes files or touches a path you marked as high risk comes to you |
| **Full-auto** | The Brain goes ahead, and may start work itself when it answers you. It settles choices that can be undone, and asks only before something irreversible, published outside, costing extra, needing new access or changing your goal | The Brain |

Start with "Suggest", and let go once you have seen a few good plans.

At every level, changes only reach the integration branch and you click Deliver. Retries, time and failures in a row all have limits, and reaching one pauses the run.

A run may take 8 hours by default; the line under its title says until when. At the limit, tasks in progress finish, no new ones start, and resuming gives it the same time again. To allow more, change it on the project card under "Advanced Settings → Coordination Rules", up to 48 hours. A change applies to open runs at once.

## Memory

What you tell the Brain in a chat lives in that session, and a long session is compacted or replaced. Memory is what stays: select a project's card, open its settings and go to "Memory".

- **Preferences (all projects):** how you want the Brain to work, for example "do not wait idly for results". Only you write them.
- **Project notes (this project):** the project's rules and lessons. You write them, and so does the Brain when you state a rule that should hold from now on or when it learns something that changes what it does next time. It tells you what it recorded. A project note wins where it disagrees with a preference.

The Brain reads both layers every time it looks at the project, whichever model it runs on. When it thinks one of its project notes holds everywhere, a suggestion appears in your inbox: "Make a preference" moves the note up, "Keep in this project" leaves it where it is and the Brain does not suggest it again.

Each note shows who wrote it and the conversation it came from. You can edit, delete and move every note; a note you wrote or edited is yours, and the Brain cannot change it. A layer holds a few short notes (10 preferences, 12 project notes, 200 characters each), because the Brain reads all of them at every turn: when one is full, merge or delete. Executors do not read memory; the Brain puts what a task needs into the task.

Rules about a role on one canvas still belong in the card's instructions; memory is for what you and the Brain learn along the way.

## Use less quota

- **A lower effort per task:** select the Brain's card and turn on "Let the Brain lower the effort per task" (off by default). The Brain may then give simple, fully specified tasks a lower effort, and says why. While it is off, the Brain does not do this. A task that is sent back or retried runs with the card's effort again. The model stays the same, and the effort on the executor's card is the ceiling. Executors whose card sets no effort are not affected. When you dispatch a task yourself, you can choose the effort under "More options" without the switch. The task's technical details show the effort that ran, or why your choice was not applied. A lower effort usually needs fewer tokens but may need more rework, so check after a while whether rework has increased.
- **One account:** if executors on several machines are signed in to the same subscription, give them the same "Account label". Their quota is then counted as one, using the latest reading for display and for dispatch.
- **Out of quota:** a hosted Brain waits for the reset and continues by itself; what happens meanwhile is kept for it. Give it another model and it tries again at once.
- **The Brain's own usage:** a run's card shows "Brain usage" apart from the executors' usage. When a task finishes while others in its run are still being worked on, the Brain waits up to 10 minutes and reviews them together. Your messages, failures and questions never wait. When a conversation has grown long, the next run starts in a fresh session that carries only the latest messages and the last report.

BrainSwat on the executor's machine needs a version with this feature too. Otherwise an effort set per task is not applied, and the task's details say so.

## When it needs you

"Needs you" in the top bar shows a number: plans to approve, tasks to accept, questions from the Brain and paused runs. Tasks you dispatched by hand are yours to accept, and the Brain leaves them alone. To hand them over, use the "···" menu on the conversation's "Runs" tab.

To hear about it away from the computer, open "Integrations" → "Phone notifications", choose Feishu, DingTalk, WeCom or Telegram, paste your bot's address and click "Send a test and save". It is saved once the service has taken the test message. You then get a message when something new waits for you, a run finishes or a Brain stops. Messages name projects, runs and tasks; they contain no code or conversation text. If the server has an address other devices can open, the message links to it.

If the Brain does not respond, see [Troubleshooting](troubleshooting.md#the-brain).

## Accounts and vendor terms

BrainSwat only runs each vendor's official command line, with your own account and quota. It does not read or store their credentials, rotate accounts or get around limits. Check that your use fits each vendor's terms.

As of December 2026, [Antigravity](https://antigravity.google/terms) expressly allows other tools to run its CLI. [Codex](https://learn.chatgpt.com/docs/non-interactive-mode) allows a ChatGPT sign-in but recommends an API key for automation. Anthropic does not say whether unattended runs driven by another tool count as ordinary individual use ([help article](https://support.claude.com/en/articles/15036540), [legal page](https://code.claude.com/docs/en/legal-and-compliance)). For long unattended runs an API key is the safer choice. We cannot make promises about your account.
