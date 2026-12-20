# The Brain and its autonomy levels

English · [中文](../../zh/guides/brain-and-autonomy.md)

The Brain is the agent that leads: it reads the code, splits the work, dispatches it to executors, looks at the real diff, and accepts the result or sends it back. It can only manage projects it is connected to, only dispatch to executors you connected it to, and cannot merge anything into `main`.

Claude Code, Codex and AGY can all be a Brain. Claude Code is the one used and tested most so far.

## Activate the Brain

Select the Brain card in Build mode, then:

1. For "Registration scope", choose "Brain working directory only". For "Brain working directory", enter the directory it reads code in, usually the project repository.
2. Click "Activate Brain" and wait until all four checks pass.
3. When "N Agent instruction file(s) pending update" appears at the top, click "Sync" and write the files. Do this again after you change edges or instructions.
4. Choose how it runs:
   - **Hosted:** turn on "Hosted (event-driven turns)" in "Advanced Settings". The server wakes it only when there is something to decide, and it exits afterwards. It uses no quota while idle. Before long unattended use of a subscription, read about [each vendor's terms](#accounts-and-vendor-terms).
   - **Your own session:** start Claude Code in that directory and allow `ma-broker` from `.mcp.json`. Sync first, then start.

When a hosted Brain has code to review, the Worker on its machine fetches the change first, so a Brain on another machine than the server sees the whole diff too. If the change could not be fetched, or the Brain is AGY (its sandbox cannot read the fetched code), the Brain cannot merge it and it comes to you. A Brain you keep open yourself fetches the code on its own.

After upgrading to a version with this feature, sync the instruction files once more from the top bar.

## Talk with it

In Run mode, click the new chat icon (a pen on paper) above the list:

- **Send** (the up arrow) only talks. The Brain reads code and changes nothing.
- **Start work** takes what you typed as the goal and starts a run. You can keep sending messages while it runs, to add requirements or ask how it is going.

Say what you want, when it counts as done and what must not change. The Brain's tasks get much better.

## The three levels

Choose one below the input box. You can change it at any time:

| Level | The plan | Accepting work |
| --- | --- | --- |
| **Suggest** | Starts after you approve it | You |
| **Semi-auto** (default) | The Brain goes ahead | The Brain. A change that is too large (over 400 lines by default), deletes files or touches a path you marked as high risk comes to you |
| **Full-auto** | The Brain goes ahead, and may start work itself when it answers you | The Brain |

Start with "Suggest", and let go once you have seen a few good plans.

At every level, changes only reach the integration branch and you click Deliver. Retries, time and failures in a row all have limits, and reaching one pauses the run.

## When it needs you

"Needs you" in the top bar shows a number: plans to approve, tasks to accept, questions from the Brain and paused runs. Tasks you dispatched by hand are yours to accept, and the Brain leaves them alone. To hand them over, use the "···" menu on the conversation's "Runs" tab.

If the Brain does not respond, see [Troubleshooting](troubleshooting.md#the-brain).

## Accounts and vendor terms

BrainSwat only runs each vendor's official command line, with your own account and quota. It does not read or store their credentials, rotate accounts or get around limits. Check that your use fits each vendor's terms.

As of December 2026, [Antigravity](https://antigravity.google/terms) expressly allows other tools to run its CLI. [Codex](https://learn.chatgpt.com/docs/non-interactive-mode) allows a ChatGPT sign-in but recommends an API key for automation. Anthropic does not say whether unattended runs driven by another tool count as ordinary individual use ([help article](https://support.claude.com/en/articles/15036540), [legal page](https://code.claude.com/docs/en/legal-and-compliance)). For long unattended runs an API key is the safer choice. We cannot make promises about your account.
