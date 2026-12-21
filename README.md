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
  <img src="https://img.shields.io/badge/runs%20on-Linux%20%7C%20WSL-666666?labelColor=333333" alt="Runs on Linux and WSL" />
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
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme/hero-en-light.png" />
    <img src="docs/assets/readme/hero-en-dark.png" width="100%" alt="Illustration: you state a goal, the Brain splits it between agents on three machines, your tests decide what passes, accepted work merges into an integration branch, and you deliver it" />
  </picture>
</p>

BrainSwat coordinates Claude Code, Codex and Antigravity across your machines. One agent acts as the Brain: it plans the work, assigns tasks and reviews the code. Every change must pass your tests before it merges.

> [!NOTE]
> Public beta. The server runs on Linux and WSL; Windows machines can join as workers. macOS passes automated tests only.

## Features

- **Planning and review.** The Brain splits a goal into ordered tasks, reviews each diff and returns work that falls short. Three autonomy levels control what needs your approval.
- **Verification.** BrainSwat runs your test commands itself and accepts a task only on exit code 0.
- **Protected main branch.** Changes merge into an integration branch. You deliver them by merging, opening a pull request or exporting files.
- **Multiple machines.** Agents on Windows, WSL and Linux share one server. Each task runs in its own git worktree.
- **Quota-aware dispatch.** Remaining quota is visible per agent and considered when tasks are assigned.
- **Access control.** A canvas defines which agents can work on which projects and who can assign work to whom.

See the [feature reference](docs/en/reference/features.md) for the full list.

## Install

Requires git 2.25 or later.

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

Run a demo. It uses a mock agent, so no account is needed:

```bash
bswat demo
```

Start the server and open <http://127.0.0.1:8443>:

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

Continue with the [quick start](docs/en/quickstart.md).

## Task review

Each task shows its timeline, check results and full diff.

<p align="center">
  <img src="docs/assets/readme/review-en.png" width="520" alt="Studio: a finished task waiting for you to accept it" />
</p>

## Supported agents

| Agent | Brain | Executor |
| --- | --- | --- |
| Claude Code | Yes | Yes (untested on Windows) |
| Codex | Yes | Yes |
| Antigravity (AGY) | Planning only; you review the code | Yes |
| [ACP](https://agentclientprotocol.com) agents such as OpenCode | No | Yes ([how to connect](docs/en/guides/acp-agents.md)) |

BrainSwat calls each vendor's official CLI with your own account. It stores no vendor credentials and collects no telemetry.

Agents run with your user permissions and are not sandboxed. Read [Security](SECURITY.md) and [Accounts and vendor terms](docs/en/guides/brain-and-autonomy.md#accounts-and-vendor-terms) before using it on real projects.

## Docs

| Guide | Contents |
| --- | --- |
| [Quick start](docs/en/quickstart.md) | From installing to a first merged task |
| [The Brain and its autonomy levels](docs/en/guides/brain-and-autonomy.md) | Activation, autonomy levels, vendor terms |
| [Verification](docs/en/guides/verification.md) | Checks, project dependencies, cross-review |
| [Add another machine](docs/en/guides/add-a-machine.md) | Linux, WSL and Windows |
| [Connect an ACP agent](docs/en/guides/acp-agents.md) | OpenCode, Cursor, Grok Build, WorkBuddy, DeepSeek Harness and others; switching from a custom command |
| [Connect GitHub](docs/en/guides/connect-github.md) | Create projects from repositories, deliver pull requests |
| [Look at files](docs/en/guides/preview-files.md) | Open pictures, documents, web pages and Office files in Studio |
| [Timer rules](docs/en/guides/scheduled-runs.md) | Start a run on a schedule, with the goal you wrote |
| [Explorations](docs/en/guides/explorations.md) | Try several approaches at once, merge only the one you pick |
| [Environments](docs/en/guides/environments.md) | Servers and containers: commands, file transfer, running alone |
| [Upgrades and backups](docs/en/guides/upgrade-and-backup.md) | Upgrading, backups, background service |
| [Troubleshooting](docs/en/guides/troubleshooting.md) | Common problems, the diagnostics file |
| [Feature book](docs/en/reference/features.md) · [Commands and options](docs/en/reference/cli.md) | Full feature list and CLI reference |
| [CHANGELOG](CHANGELOG.md) · [ROADMAP](docs/ROADMAP.md) (Chinese) | Release notes and plans |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Report bugs in [Issues](https://github.com/BrainSwat/brainswat-beta/issues/new/choose).

## Licence

[Apache-2.0](LICENSE). Studio bundles the [Geist](https://github.com/vercel/geist-font) fonts v1.9.2 (SIL Open Font License 1.1, [text](src/ma_studio/static/fonts/OFL.txt)) and [qrcode-generator](src/ma_studio/static/js/vendor-qrcode.js) by Kazuhiko Arase (MIT).
