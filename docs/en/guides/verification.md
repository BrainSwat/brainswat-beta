# Checks and review

English · [中文](../../zh/guides/verification.md)

An agent saying "I tested it" counts for nothing. When a task is done, BrainSwat runs your check commands itself, and only exit code 0 from all of them is a pass. If one fails, its output goes back to the agent for another round, until it passes or the attempts run out.

## Set the check commands

Click the project's card, then "Settings" → "Check commands". When a project is opened, BrainSwat fills in a command if the project's own files name one. The commands hold for every new task.

- One command per line, the fast ones first: when one fails, the rest do not run.
- Write plain `python`, not a full path.
- Run a command yourself before you rely on it: a wrong one wastes a whole round of quota.
- The commands run on the agent's computer with your permissions, not in a sandbox.
- Each may run for 5 minutes. To change that, open "Advanced" → "Longest each check command may run".

One conversation can have checks of its own: "More" (⋯) at the top of the conversation → "Settings of this conversation". They apply from the next batch.

A project without check commands works too. You are asked before you hand work to an agent, and delivering a Git repository on this computer offers to add a command or to put the result on a new branch, unchecked. A plain folder is written back unchecked; a project from several places needs a check command first.

## Run everything once at the end

Enter your whole test suite under "Settings" → "Advanced" → "Full check before delivery". It runs when all tasks of a batch are done, and again before anything is merged into your main branch. Each task then only needs the tests for what it changes.

If it fails at the end of a batch, the orchestrator has it fixed in the same batch. If the failure does not matter, click "Count it as finished" in the conversation and give a reason.

With several computers, "Computer for the full check" says where it runs. If that computer is offline, another one takes over.

If the field is empty, nothing extra runs at the end of a batch, and delivering uses the check commands.

## When the project has its own dependencies

Enter the commands that install them under "Advanced" → "Prepare the environment first", for example `uv sync --locked` for Python or `npm ci` for Node. They run in each task's own copy before it starts, and the agent and the checks use that environment.

- Use commands that leave the lock file alone, such as `--locked` and `npm ci`. If they leave files that git does not ignore, the task does not start and the files are listed.
- To add a dependency, commit that change first and hand out the work that needs it afterwards: the environment is not prepared again during a task.
- When preparing fails, that is not a failed attempt.
- Install runtimes such as Node on the computer yourself.

## Have another agent review

Some files are costly to get wrong, such as sign-in code or database migrations. List them under "Advanced" → "Files another agent must review", for example `src/auth/**`. A change that touches them needs a review of its current state by another agent, with no serious findings, before it is merged. The orchestrator arranges the review itself.

## Look at the result

A finished task waits for the orchestrator's review or for yours. "See changes" opens them in a tab. "Approve" merges them into BrainSwat's own branch; your files do not change until you deliver.

Two things are pointed out before you approve:

- **"… changed files are outside its scope":** the agent changed files its task did not name. Approving takes them too.
- **"Careful: it changed no file":** the checks passed, but there is nothing to merge.

## Send it back

Click "Send back" and write what should change. The agent goes on where it stopped, and the checks run again. AGY starts a new session that gets the code so far, its last summary and your comment.

This uses up an attempt. When none are left, the task fails, and you or the orchestrator decide what comes next. Settling a merge conflict does not count, the first two times.

## Do it again, or start over

When a task has failed or was cancelled, open it and click "Do it again…". You can say what to do differently, choose another agent and change the checks for this task. "Start from" decides what it builds on:

- **The last attempt's code** (default): what was written so far comes along, also if it failed its checks.
- **The code of attempt …:** an earlier one.
- **From scratch, without the earlier code:** for when it went the wrong way. The old attempts can still be looked at.

## Undo a task you approved

An approved task can be undone until it is delivered: its change is taken out of BrainSwat's branch, the changes of the other tasks stay, and your own branches and files are not touched. There are three places for it:

- in the conversation, point at the task's line and click the undo arrow on its right;
- when "Deliver" shows you all changes, beside each task's name on the left;
- in the task's "Details", click "Undo".

If other tasks build on it, you are told which ones first. In a project with check commands, they run on the code without the change, and it is undone only if they pass. Afterwards you can "Put it back", or "Do it again…" from the present code. The orchestrator learns of it the next time it works and does not do the task again by itself.

When it cannot be undone, nothing changes and the task says why:

- **Later work changed the same places, or the checks fail without it:** choose an agent and click "Have it taken out". That is an ordinary task, checked and reviewed as usual; the first one counts as undone once you approve it. After failed checks you can also "Undo it unchecked".
- **It is delivered:** once it was merged into your branch, written back to your folder, pushed, or proposed in a pull request (also one that is not merged), it cannot be undone here. Hand over a new task to take it out. In a project from several places, it counts as delivered as soon as one of the places it changed has it. Putting the result on the branch `agent/integration` of your repository does not count; do that again and the branch is updated.

Tasks that only look, and explorations, merged nothing, so there is nothing to undo.

## Only in the classic view: test again after each merge

Two tasks can each pass and still break together. The full check at the end finds that. To find it after each task, open "Settings" at the bottom left → "Classic view" → "Build", select the project's card, and in "Advanced Settings" tick "Enable post-merge verification". Each merge is then tried on a temporary branch first and counts only if the command passes. It takes that much longer.

![The post-merge verification settings in the classic view](../../assets/quickstart-en/21-post-merge-form.png)

There you can also merge a change without the review by another agent, after a question. That is recorded.
