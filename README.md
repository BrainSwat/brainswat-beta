<p align="left">
  <img src="docs/brand/brainswat-icon-dark.svg" alt="BrainSwat" width="96" />
</p>

# BrainSwat

English · [中文](README.zh.md)

**Your subscriptions, your machines, one team.** A Brain leads Claude Code, Codex and AGY: it splits the work, dispatches it and reviews the code, and you look at the result. **Only changes whose tests really ran can merge.**

> This is a **beta**: start with a test repository. It runs on Linux and WSL, Windows machines can join as workers, and macOS is untested.

## Install

You need git 2.25 or later. One command installs everything else:

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

Watch it work once. This is free, needs no sign-in and leaves nothing behind:

```bash
bswat demo
```

To start using it, run this and open <http://127.0.0.1:8443>:

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

The [quick start](docs/en/quickstart.md) takes you from there to a first merged task.

![A finished task waiting for you to accept it](docs/assets/quickstart-en/15-task-review.png)

## How it is different

| | Typical agent tools | **BrainSwat** |
| --- | --- | --- |
| Who is in charge | You, watching several windows | **The Brain**: splits tasks, dispatches, reviews, sends work back |
| Who decides "done" | The agent says so | **Your tests**: real exit codes only |
| Your `main` | Up to you to be careful | **Automation cannot write it**; the server enforces this |
| Machines | The one in front of you | **Several machines** working together |
| While you are away | Waits for you | **Keeps working**, with limits on attempts and time |

- **Talk first, then start.** State the goal in a conversation. The Brain reads the code and splits it into ordered tasks. You decide how far to let go: Suggest, Semi-auto or Full-auto.
- **Quota goes where it counts.** The Brain checks what each agent has left before it dispatches, and work moves to a suitable agent when one runs out.
- **Edges are permissions.** Connect agents and projects on a canvas. What is not connected cannot be touched.
- **You deliver the result.** Changes go into an integration branch first. Click Deliver to merge into `main`, open a GitHub pull request or write the files back to a folder.

The [feature book](docs/en/reference/features.md) lists everything.

## How it works

```
   You ── Studio (browser) ── server ◄── Brain: plans, reviews, accepts
                                │
                     ┌──────────┴──────────┐
              Worker (this machine)   Worker (another machine)
              agents change code in isolated worktrees
              → the Worker runs the tests itself and reads the exit codes
              → passed and accepted work merges into agent/integration
```

## Before you use it

- **It is not a sandbox.** Agents and your project's tests run on your machines with your permissions. Read [SECURITY.md](SECURITY.md) first.
- **It uses your own accounts and quota.** BrainSwat only runs each vendor's official command line. It does not read or store their credentials, rotate accounts or get around limits.
- **Check each vendor's terms yourself.** As of December 2026, [Antigravity](https://antigravity.google/terms) expressly allows other tools to run its CLI. [Codex](https://learn.chatgpt.com/docs/non-interactive-mode) allows a ChatGPT sign-in but recommends an API key for automation. Anthropic does not say whether unattended runs driven by another tool count as ordinary individual use ([help article](https://support.claude.com/en/articles/15036540), [legal page](https://code.claude.com/docs/en/legal-and-compliance)). For long unattended runs an API key is the safer choice. We cannot make promises about your account.
- **Acceptance is only as good as your tests.** With weak tests, a wrong change can pass.
- **Nothing is collected.** There is no telemetry and no cloud service of ours. Each agent still talks to its own vendor as usual.

## Docs

| | |
| --- | --- |
| [Quick start](docs/en/quickstart.md) | From installing to a first merged task |
| [The Brain and its autonomy levels](docs/en/guides/brain-and-autonomy.md) | Activate a Brain and decide how far to let go |
| [Verification](docs/en/guides/verification.md) | Checks, project dependencies, cross-review |
| [Add another machine](docs/en/guides/add-a-machine.md) | Linux, WSL and Windows |
| [Connect GitHub](docs/en/guides/connect-github.md) | Create projects from repositories, deliver pull requests |
| [Upgrades, backups and running in the background](docs/en/guides/upgrade-and-backup.md) | |
| [Troubleshooting](docs/en/guides/troubleshooting.md) | Common problems, the diagnostics file |
| [Feature book](docs/en/reference/features.md) · [Commands and options](docs/en/reference/cli.md) | Reference |
| [CHANGELOG](CHANGELOG.md) · [ROADMAP](docs/ROADMAP.md) (Chinese) | What changed, what comes next |

To contribute, read [CONTRIBUTING.md](CONTRIBUTING.md). If something goes wrong, use "Report a problem" in Studio's top bar or [open an issue](https://github.com/BrainSwat/brainswat-beta/issues/new/choose).

## Licence

[Apache-2.0](LICENSE). Studio bundles the [Geist](https://github.com/vercel/geist-font) fonts v1.9.2 (SIL Open Font License 1.1, [text](src/ma_studio/static/fonts/OFL.txt)) and [qrcode-generator](src/ma_studio/static/js/vendor-qrcode.js) by Kazuhiko Arase (MIT).
