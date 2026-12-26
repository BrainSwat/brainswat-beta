<p align="center">
  <img src="docs/brand/brainswat-icon-dark.svg" width="88" height="88" alt="BrainSwat" />
</p>

<h1 align="center">BrainSwat</h1>

<p align="center"><strong>Your subscriptions, your machines, one team.</strong></p>

<p align="center">An open-source agentic development environment (ADE) for running coding agents as a team.</p>

<p align="center">
  <a href="https://github.com/BrainSwat/brainswat-beta/actions/workflows/ci.yml"><img src="https://github.com/BrainSwat/brainswat-beta/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/BrainSwat/brainswat-beta/releases"><img src="https://img.shields.io/github/v/release/BrainSwat/brainswat-beta?include_prereleases&label=release&labelColor=333333&color=FF6B00" alt="Latest release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-666666?labelColor=333333" alt="Apache-2.0 license" /></a>
  <img src="https://img.shields.io/badge/runs%20on-Linux%20%7C%20WSL%20%7C%20Windows-666666?labelColor=333333" alt="Runs on Linux, WSL and Windows" />
</p>

<p align="center">
  <a href="docs/en/quickstart.md"><strong>Quick start</strong></a> ·
  <a href="docs/en/reference/features.md">Features</a> ·
  <a href="#docs">Docs</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="README.zh.md">中文</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/quickstart-en/workbench-dark.png" />
    <img src="docs/assets/quickstart-en/workbench.png" width="100%" alt="The BrainSwat workbench: a goal split into four tasks. One is merged, one waits for your approval, one is at work and one waits for the others" />
  </picture>
  <br /><sub>The workbench with a goal split into four tasks. The agents in this picture are scripted examples.</sub>
</p>

BrainSwat is for developers who already use a coding agent and want several to work on one goal. It runs Claude Code, Codex, Antigravity and others with your own accounts, on one or more of your computers. You say what you want; one agent, the orchestrator, splits it into tasks, hands them out and reviews the results. Your project's own checks decide what passes, and your branch changes only when you deliver.

> [!NOTE]
> Public beta. BrainSwat runs on Linux, WSL and Windows. Running it directly on Windows is new: Antigravity and OpenCode have completed tasks that way, Codex and Claude Code have not yet, and Windows 11 is untested. So is macOS.

## Install

**Windows 10 or 11:** download `BrainSwat-<version>-setup.exe` from the [Releases page](https://github.com/BrainSwat/brainswat-beta/releases) and double-click it. You need no terminal, Python, Git or administrator rights. The installer is not signed, so Windows may warn you: [what to do then](docs/en/guides/windows-app.md#install).

**Linux or WSL**, with git 2.25 or later:

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

If the terminal does not find `bswat` afterwards, do what the last lines of the script say and open a new terminal. Then start it:

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

Open <http://127.0.0.1:8443>. On macOS the same script may work, but nobody has tested it. To install from the command line on Windows, see the [quick start](docs/en/quickstart.md#1-install).

## First steps

1. **Open a project:** a folder or a Git address. BrainSwat finds your agents, or helps you install one and sign in.
2. **Say what you want,** for example "Add a dark mode switch".
3. **Look at the changes** that wait for you, and approve them or send them back.
4. **Deliver:** merge into your branch, open a pull request or write the files back.

The [quick start](docs/en/quickstart.md) goes through this step by step. Without an account, `bswat demo` shows one task from start to finish with a mock agent (command line only).

## What it does

- **Plans and reviews.** You choose how much the orchestrator decides: ask you first, ask only when there is a risk, or decide by itself.
- **Checks by itself.** BrainSwat runs your check commands and looks at the exit code. An agent saying "the tests pass" does not count.
- **Leaves your branch alone.** Each task has its own copy of the code. Accepted work is collected on a separate branch until you deliver it.
- **Uses all your computers.** Agents on Windows, WSL and Linux can work on one project.
- **Watches the quota.** Each agent's card shows what is left, and tasks are handed out with that in mind.
- **Limits each agent.** You set what it may do, from read only to no limits. You are told where a limit cannot be guaranteed.

The [feature book](docs/en/reference/features.md) has the full list.

## Supported agents

| Agent | Can orchestrate | Can carry out tasks |
| --- | --- | --- |
| Claude Code | Yes | Yes |
| Codex | Yes | Yes |
| Antigravity (AGY) | Yes; it reads the changes but runs no commands | Yes |
| DeepSeek Harness | Yes | Yes ([what was tried so far](docs/en/guides/acp-agents.md#deepseek-harness)) |
| OpenCode, WorkBuddy and [others](docs/en/guides/acp-agents.md) | No | Yes |

BrainSwat runs each vendor's official command line with your own account. It stores none of their sign-ins and collects no telemetry.

Agents and check commands run on your computer with your user's rights, and the permission levels are not a full sandbox. [Privacy and data](docs/en/guides/privacy-and-data.md) says what is sent where. Read [Security](SECURITY.md) and [Accounts and vendor terms](docs/en/guides/brain-and-autonomy.md#accounts-and-vendor-terms) before you use it on projects that matter.

## Docs

| Guide | Contents |
| --- | --- |
| [Quick start](docs/en/quickstart.md) | From installing to the first delivery |
| [Working in the workbench](docs/en/guides/workbench.md) | Canvas, conversations, tabs, windows, shortcuts |
| [The orchestrator and how much it decides](docs/en/guides/brain-and-autonomy.md) | Who orchestrates, the three levels, vendor terms |
| [Permission levels](docs/en/guides/permissions.md) | What an agent may do, when you are asked, what each agent can guarantee |
| [Checks and review](docs/en/guides/verification.md) | Check commands, project dependencies, review by another agent |
| [BrainSwat for Windows](docs/en/guides/windows-app.md) | Installing, the icon, updating, data, uninstalling |
| [Add another computer](docs/en/guides/add-a-machine.md) | Linux, WSL and Windows |
| [Use it from your phone or from elsewhere](docs/en/guides/remote-access.md) | Phone, local network, Tailscale and HTTPS |
| [Use other agents](docs/en/guides/acp-agents.md) | OpenCode, WorkBuddy, DeepSeek Harness and others |
| [One project, code from several places](docs/en/guides/several-places.md) | Several repositories and folders, delivered together |
| [GitHub and other Git hosts](docs/en/guides/connect-github.md) | Open repositories, deliver pull requests |
| [Look at files](docs/en/guides/preview-files.md) | Pictures, documents, web pages and Office files |
| [Skills](docs/en/guides/skills.md) | Teach agents one kind of work, and choose who gets it |
| [Scheduled work](docs/en/guides/scheduled-runs.md) | Start work at a set time |
| [Try several approaches](docs/en/guides/explorations.md) | Agents work on the same task in different ways; you merge the one you pick |
| [Servers and containers](docs/en/guides/environments.md) | Let agents run commands on SSH hosts, in Docker and WSL |
| [Privacy and data](docs/en/guides/privacy-and-data.md) | What is sent where, where your data is, how to delete it |
| [Upgrades and backups](docs/en/guides/upgrade-and-backup.md) | From 0.5 to 0.6, going back, the background service |
| [Troubleshooting](docs/en/guides/troubleshooting.md) | Common problems, the diagnostics file |
| [Feature book](docs/en/reference/features.md) · [Commands and options](docs/en/reference/cli.md) | The full reference |
| [CHANGELOG](CHANGELOG.md) · [ROADMAP](docs/ROADMAP.md) (Chinese) | What changed and what is planned |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [how it works](docs/architecture.md). Report bugs in [Issues](https://github.com/BrainSwat/brainswat-beta/issues/new/choose).

## Licence

[Apache-2.0](LICENSE). Studio bundles the [Geist](https://github.com/vercel/geist-font) fonts v1.9.2 (SIL Open Font License 1.1, [text](src/ma_studio/static/fonts/OFL.txt)) and [qrcode-generator](src/ma_studio/static/js/vendor-qrcode.js) by Kazuhiko Arase (MIT). The workbench also bundles [Noto Sans SC](https://github.com/notofonts/noto-cjk) (SIL Open Font License 1.1) and the packages listed with their licences in `assets/licenses.txt` of its build.
