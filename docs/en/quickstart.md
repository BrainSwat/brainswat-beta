# Quick start

English · [中文](../zh/quickstart.md)

From installing to a first merged task, all on one machine. Go through it once with the built-in **mock executor**: it needs no sign-in and uses no quota. Then switch to a real Claude Code, Codex or AGY.

## 1. Install

You need Linux or WSL, and git 2.25 or later (macOS is untested). Run:

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

The script brings uv and Python 3.12 with it and never uses sudo. If the terminal does not find `bswat` afterwards, follow the last lines the script prints and open a new terminal.

## 2. Start it and open Studio

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

The server runs in the background and keeps going after you close the terminal. If the command says there is no systemd, run `bswat serve --port 8443 --data-dir ~/ma-data` instead and keep the terminal open.

Open <http://127.0.0.1:8443>. Studio has two modes, switched in the top bar. In **Build mode** you place cards, connect them and configure them. In **Run mode** you talk with the Brain, follow progress and accept work. The first visit opens Build mode, where a guide card lists the next three steps:

![Studio on first open: an empty canvas with the guide card](../assets/quickstart-en/01-first-open.png)

## 3. Add an agent

Click "Open Node Hub → Agent" on the guide card.

- **To try the flow:** the mock executor `local-mock-1` is already listed. Put it on the canvas.
- **To use a real agent:** find its CLI and click "Install" if it is missing. If it says "Not logged in", run the command shown on the card in a terminal on this machine, sign in with your own account and click "Re-check". Then click "+ Enable".

Claude Code is a **Brain** by default: it plans, dispatches and reviews. Other CLIs are **executors** by default: they change code. Enable the Brain first and the executors after it, and the canvas connects them for you.

## 4. Add a project

Click "+ Project" on the left, choose to import from a local path on the Broker's machine, enter a project ID and the directory's absolute path, and create it. A git repository or a plain folder both work, and your directory is not changed. **Use a test repository the first time.**

![The new project window](../assets/quickstart-en/05-project-dialog.png)

Then set the **verification command** under "Settings" in the panel on the right. It is usually the project's test command, for example `python -m pytest -q`. BrainSwat runs it itself after each task, and only exit code 0 counts as a pass. If the project has dependencies of its own, see [Verification](guides/verification.md#when-the-project-has-its-own-dependencies).

## 5. Connect the cards

Drag from the dot on the right of the executor's card to the project card. The executor may now change that project in an isolated worktree. An edge is a permission: without one, an agent can neither change the project nor be given work.

![The canvas with its cards connected](../assets/quickstart-en/07-project-edges.png)

## 6. Dispatch a first task

Click "+ Dispatch" at the top right, describe the work, pick `local-mock-1` under "Pick an Agent directly", check the verification command and click "Dispatch".

![The dispatch window](../assets/quickstart-en/14-dispatch-dialog.png)

Studio switches to Run mode and shows whether the task is queued, being worked on or being verified. The mock executor does not follow the description. It always writes the same example and test, only to show the flow.

## 7. Look at the change and accept it

When the task reaches "Review", click "View changes". The drawer on the right shows what was done and whether the checks passed. Click "View diff" there for the full diff; the exit code of each command is under "Technical Details":

![A task waiting for review](../assets/quickstart-en/15-task-review.png)

- If it is right, click "Accept & Merge". The change goes into the integration branch, `agent/integration`.
- If not, click "Reject" and say why. The executor continues in its original session (AGY starts a new one with the code so far and your comments).

Your `main` has not been touched so far.

## 8. Deliver

Back in Build mode, select the project card and click **Deliver ↑**. What it does depends on where the code came from. Hover to see it, and confirm before it runs:

| Where the code came from | What Deliver does |
| --- | --- |
| A git repository on this machine | Merges on a temporary branch and runs the checks; only if they pass does it update `main`, and **it also pushes** if there is an `origin` |
| A GitHub repository | Opens a pull request |
| A plain folder | Writes the project's files back |

To leave `main` alone, use "Pull to Local" in "Settings": it only updates the `agent/integration` branch in your repository, and you merge it yourself. **Sync ↓** goes the other way and brings your repository's new commits into the integration branch.

## 9. Hand it to the Brain

With Claude Code, Codex or AGY, a Brain can split the work, dispatch it and review it. [Activate it](guides/brain-and-autonomy.md#activate-the-brain) first, then click the new chat icon (a pen on paper) above the list in Run mode:

- **Send** (the up arrow) only talks: discuss a plan or ask about the code. Nothing is changed.
- **Start work** takes what you typed as the goal. The Brain splits it into tasks and dispatches them.

Start with the "Suggest" level: you approve the plan first, and you accept the work.

## Next

- [Verification](guides/verification.md): testing again after a merge, cross-review, a project's own dependencies
- [The Brain and its autonomy levels](guides/brain-and-autonomy.md)
- [Add another machine](guides/add-a-machine.md), Windows included
- [Upgrades, backups and running in the background](guides/upgrade-and-backup.md)
- [Troubleshooting](guides/troubleshooting.md)
