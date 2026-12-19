# Verification

English · [中文](../../zh/guides/verification.md)

An agent saying "I tested it" counts for nothing. When a task is done, the Worker runs your commands itself, and only exit code 0 from all of them is a pass. If one fails, its output goes back to the agent for another round, until it passes or the attempts run out.

## Write good checks

Set the **default verification commands** in "Settings" on the project card. New tasks start with them, and you can change them for a single task.

- Put one command in each entry, and the fast ones first: when one fails, the rest do not run.
- Write plain `python`, not a full path.
- For a bug fix, the command should fail before the fix and pass after it. Run it yourself before you dispatch: a wrong command wastes a whole round of quota.
- The commands run on that machine with your permissions, not in a sandbox.

## When the project has its own dependencies

Set **prepare commands** in the project's "Advanced Settings", for example `uv sync --locked` for Python or `npm ci` for Node. Before each task starts, the Worker runs them in its worktree. The agent and the checks then use that environment.

- Use commands that leave the lock file alone, such as `--locked` and `npm ci`. If preparing leaves files that are not ignored, the task does not start and the files are listed.
- To add a dependency, commit that change first and dispatch the work that needs it afterwards: the environment is not prepared again during a task.
- A failed preparation is not a failed task and uses no attempt.
- Install runtimes such as Node on the machine yourself.

## Test again after merging

Two tasks can each pass and still break together. In "Advanced Settings", turn on post-merge verification and enter the full test command. Each merge is then tried on a temporary branch first, and the integration branch moves only if the tests pass.

![The post-merge verification settings](../../assets/quickstart-en/21-post-merge-form.png)

A merge waits as long as this takes.

## Have another agent review

Some files are costly to get wrong, such as sign-in code or database migrations. List them under "Advanced Settings → Coordination Rules → Cross-review paths", for example `src/auth/**`. A change that touches them needs a read-only review of its current commit by another agent, with no serious findings, before it can merge. If the commit changes, it is reviewed again.

![The coordination rules](../../assets/quickstart-en/28-coordination-rules.png)

A Brain dispatches this review itself. When you accept by hand you can confirm to skip it, and that is recorded.

## Send work back

Click "Reject" and write what is wrong. The agent continues in its original session and the checks run again. This uses an attempt too. When none are left the task fails, and you or the Brain decide what comes next.
