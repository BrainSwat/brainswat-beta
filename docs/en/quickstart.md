# Quick start

English · [中文](../zh/quickstart.md)

Install BrainSwat, open a project, say what you want, approve the result and deliver it. Everything happens on one computer.

You need an account for at least one agent: Claude Code, Codex, AGY (Antigravity) or [DeepSeek Harness](guides/acp-agents.md#deepseek-harness). It does not have to be installed or signed in yet; step 3 does that. The work uses that account's quota.

To see BrainSwat work without any account, install it from the command line and run [`bswat demo`](#without-an-account).

## 1. Install

**Windows 10 or 11 (64-bit):** download `BrainSwat-<version>-setup.exe` from the [Releases page](https://github.com/BrainSwat/brainswat-beta/releases) and double-click it. You need no Python, Git or administrator rights. The installer is not signed, so Windows may warn that it does not know the program; [what to do then](guides/windows-app.md#install). This way is new, and [not every agent was tried with it](guides/windows-app.md).

BrainSwat opens when it is done. Go on with [step 3](#3-open-a-project).

**Linux or WSL** (needs git 2.25 or later; macOS is untested):

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

The script needs no sudo and brings its own Python. If the terminal does not find `bswat` afterwards, do what the last lines of the script say and open a new terminal.

**Windows, from the command line:** you need this instead of the installer to open BrainSwat in the browser of another computer, or for other computers to join with a command. Install [Git for Windows](https://git-scm.com/download/win), then run in PowerShell:

```powershell
irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
```

## 2. Start it

Only after an installation from the command line:

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

BrainSwat now runs in the background, also after you close the terminal. If the command says that systemd is not running, use `bswat serve --port 8443 --data-dir ~/ma-data` and leave that terminal open.

Open <http://127.0.0.1:8443> in the browser.

## 3. Open a project

Click "Choose a folder…" and pick your project, or enter a path or a Git address. Then click "Open project". A Git repository opens at the branch it is on; a plain folder works too. BrainSwat works on a copy: your files stay as they are until you deliver.

- **Changes you have not committed** do not come along; the page says how many there are. Commit them, click the project's card and then "Get the newest code".
- **Your home folder or a whole drive** is refused. Choose the folder that holds the code.
- **Keys and logins** in a plain folder, such as `.ssh` or `.pem` files, are listed and left out: "Open without them".
- **Several repositories in the folder:** open them as one project or pick one. See [One project, code from several places](guides/several-places.md).

BrainSwat then sets up the team: it finds the agents on this computer and picks one as the **orchestrator**, which plans the work, hands it out and reviews it. An agent that is missing something is listed with a button:

- **Not installed:** click the download button beside it. You see the command before it runs.
- **Not signed in:** click "Sign in" and sign in on the page that opens. If none opens, click "Open the page again" or "Sign in in a terminal".

The set-up then goes on by itself. An API key or a provider chosen with CC Switch is recognised within half a minute, without "Sign in". If an agent you installed yourself is not found, see [Troubleshooting](guides/troubleshooting.md#agents-and-tasks).

## 4. Say what you want

Write it in the box on the canvas, for example "Add a dark mode switch", and send it. The orchestrator splits the goal into tasks, and the agents work on them at the same time. If you only ask something, it answers and changes nothing.

Below the box you choose how much the orchestrator decides:

| Choice | What happens |
| --- | --- |
| "Ask me first" | You see the plan and click "Go ahead"; you approve every result |
| "Semi-auto" (default) | It starts and reviews by itself; risky changes come to you |
| "Full auto" | It decides by itself, for when you are away; it still asks before something that cannot be undone |

![The workbench: a goal split into four tasks; one is merged, one waits for approval, one is at work and one waits for the others](../assets/quickstart-en/workbench.png)

In the middle is the canvas: a card for each agent with its task and the step it is at. On the right is the conversation with the same tasks. **An orange disc with a person means it waits for you.** (The agents in these pictures are scripted examples.)

**The first task may ask "Needs your OK to start".** Not every agent can be held inside the project on every computer, Claude Code on Windows for example. The question says what is not guaranteed; "Allow" holds for that agent from then on. See [Permission levels](guides/permissions.md).

## 5. Look at the changes and approve

When an agent has finished, BrainSwat runs your project's check command itself, such as the tests. Only when it passes does the task come to a review. BrainSwat works the command out from the project; to change it, click the project's card and then "Settings".

What the orchestrator does not approve by itself waits for you. This includes its own changes. Click "See changes":

![The changes of a task in a tab: the files on the left, the new lines on the right, "Send back" and "Approve" above them](../assets/quickstart-en/changes.png)

- **"Approve"** merges the task into BrainSwat's own branch, not into yours.
- **"Send back"** asks what should be different, and the agent does it again.

If the orchestrator needs to know something, it asks in the conversation. Answer there.

## 6. Deliver

When everything is merged, the conversation says "Ready to deliver". The button beside it opens all changes once more, and nothing is sent until you click the button at the top right of that tab. What it does depends on where the code came from:

| Your project | The button | What it does |
| --- | --- | --- |
| A Git repository on this computer | "Deliver to main", then "Merge into main" (or the name of your branch) | Runs the checks on the merged result and updates your branch only if they pass. If the repository has an `origin`, it **also pushes** |
| A GitHub repository | "Open a pull request" | Opens a pull request. Where GitHub is not connected yet, it leads you there first |
| Another Git address, such as GitLab or Gitea | "Deliver…", then "Push to the new branch" | Pushes the result to a new branch there, `bswat/agent-integration`; the original branch stays as it is. It asks for a token on the spot when one is needed |
| A plain folder | "Deliver" | Writes the changed files back over the old ones |
| Several places | "Deliver to 2 places", then "Deliver…" | Shows what each place gets and checks everything first; then a pull request, a new branch or files for each |

**A repository on this computer without a check command** has the button "Deliver…" instead. Enter a command in the window that opens, or click "Unchecked, on a new branch": your branch stays as it is, and you look at the new one yourself. A plain folder gets its files without any check. A project from several places needs a check command first, in its card's "Settings".

That was the whole way once. Your next goal goes into the same conversation or a new one.

## Without an account

```bash
bswat demo
```

A mock agent does one small task in a sample project: the first attempt fails the check, the second passes and is merged. It uses no quota and touches none of your projects. The page it opens at the end is the classic view, BrainSwat's older interface. Press Ctrl+C to stop it. The Windows program does not have this command.

## Next

- [Working in the workbench](guides/workbench.md): the canvas, tabs, split view, several projects, shortcuts
- [The orchestrator and how much it decides](guides/brain-and-autonomy.md)
- [Checks and review](guides/verification.md): check commands, dependencies, a review by another agent
- [Add another computer](guides/add-a-machine.md)
- [BrainSwat for Windows](guides/windows-app.md): the icon, updating, uninstalling
- [Upgrades, backups and running in the background](guides/upgrade-and-backup.md)
- [Troubleshooting](guides/troubleshooting.md), and "Settings" → "Report a problem"
