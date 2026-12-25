# Contributing to BrainSwat

This page is for anyone sending a change to BrainSwat for the first time: a developer, or a coding agent (Codex, Gemini CLI, Claude Code or another) that a developer pointed at this repository. It covers how to set up, which tests to run, which rules a change must not break, and what a pull request needs to contain. If you are looking for something to work on, see [docs/good-first-tasks.md](docs/good-first-tasks.md) for self-contained starter tasks. How the system works is in [docs/architecture.md](docs/architecture.md).

## The words used here

The full glossary is [docs/09-concepts.md](docs/09-concepts.md) (Chinese). These are enough to read this page:

- **Broker**: the central server. It schedules tasks, stores all runtime state in SQLite, and hosts the Git gateway and the web interface.
- **Worker**: the daemon on each machine (a *node*) that claims tasks, prepares a git worktree for each one, runs verification and pushes the task branch.
- **Executor**: an agent CLI (Codex, AGY, Claude Code, a custom command, or the built-in mock) in the role of doing a task inside that worktree.
- **Harness**: the part of the Worker that runs a task's verification commands itself and records their real exit codes.
- **Brain**: an agent in the role of planning a run, dispatching its tasks and reviewing the results. It talks to the Broker over MCP. The interface calls it the **orchestrator**, and a run a **batch**.
- **Workbench**: the web interface everyone starts with (`app/`, served at `/app/`). **Studio**, or the classic view, is the older one (`src/ma_studio/static/`, served at `/index.html`). The person using either is the **operator**.

## Set up

You need Python 3.12 (the version CI uses; `pyproject.toml` requires 3.12 or later) and git 2.25 or later. Node.js is needed only for the web interfaces: to build and test the workbench in `app/` (Node 20.19 or later, or 22.12 or later; CI builds with 22), and for the Python tests that execute Studio's browser scripts, which are skipped when no `node` is on the `PATH`.

Create a virtual environment anywhere, inside or outside the clone (the example uses `.venv` in the clone), and install the project in editable mode with the `dev` extra, which adds pytest and pytest-xdist:

```bash
git clone <repository URL>
cd brainswat
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

On Windows, create the environment with `py -3.12 -m venv .venv` and activate it in PowerShell with `.venv\Scripts\Activate.ps1`; the install line is the same. A `.venv/` directory inside the clone is ignored by git, and so is the `src/brainswat.egg-info/` directory that the editable install creates.

After this, `bswat` and the other commands run your checkout, and no `PYTHONPATH` is needed. Two quick ways to see it work, neither of which uses an agent subscription:

```bash
bswat demo                                            # one task through the whole loop with the mock executor; Ctrl-C to stop
bswat serve --port 8443 --data-dir /tmp/bswat-data    # Broker, web interface and a local Worker in one process
```

A fresh clone does not contain the built workbench, so `/` shows the classic view. To get the workbench, build it once: `cd app && npm ci && npm run build`.

Keep the data directory outside the repository; on Windows, replace `/tmp/bswat-data` with a path of your own. Because an editable install imports from `src/`, running `bswat` writes `__pycache__` directories there (git ignores them); run `export PYTHONDONTWRITEBYTECODE=1` once in your shell if you want none.

### What is tested where

The commands on this page were run on Linux (WSL2) with Python 3.12 and git 2.25. The Windows and PowerShell forms were written from the platform's conventions and have not been run by the author of this page; if one is wrong, please correct it. CI (`.github/workflows/ci.yml`) runs the fast test set on Ubuntu and Windows for every pull request, and on Ubuntu it also tests and builds the workbench, builds the wheel and runs the smoke test against the installed package. The workflow also defines macOS jobs, but they are set to run only on a manual trigger or when the repository is public, and the project does not yet treat macOS as tested: expect rough edges there, and a report of what failed is a useful contribution.

## Running the tests

All commands run from the repository root with the virtual environment active.

```bash
# Fast set: everything except the tests marked `slow`. Run this while you work.
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -m "not slow"

# The same in parallel (pytest-xdist). CI runs this, with MA_TEST_TIMING=1 (see below).
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -m "not slow" -n auto

# Full suite, serial and parallel. Run it once before you open a pull request.
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -n auto

# One file while you iterate.
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q tests/test_invariants.py
```

In PowerShell, set the variable first with `$env:PYTHONDONTWRITEBYTECODE = "1"` and then run the `python -m pytest ...` part.

**No caches in the repository.** `PYTHONDONTWRITEBYTECODE=1` stops Python from writing `__pycache__` directories and `-p no:cacheprovider` stops pytest from writing `.pytest_cache`. The project's convention is that a test run leaves the working tree exactly as it found it; please use both every time.

**What `slow` means.** The marker is registered in `pyproject.toml` and is about run time only: a `slow` test boots a real server process or drives a whole dispatch, execute, verify and merge loop. It says nothing about importance, and all tests must pass. Tests in `tests/test_invariants.py` are never marked `slow` or `timing`.

**What `timing` means.** Such a test passes only when a real process answers within a time limit, so a busy machine can fail it without a defect. These tests are skipped unless `MA_TEST_TIMING=1` is set, which CI does. Prefer a test that does not depend on time over adding the mark.

**Skipped tests.** Some tests are skipped by default: Windows-only checks on other systems (and the reverse), tests that need Node.js or a real agent CLI, and the test below that needs an external Broker.

**The workbench has tests of its own**, beside the source as `app/src/*.test.ts` (Vitest). Any change in `app/` needs both of these, run in `app/`; only the build checks the types:

```bash
npm test
npm run build
```

**The smoke test.** `tests/test_serve_process_smoke.py` starts the real `bswat serve` process and sends a task through the whole loop. By default it uses the mock executor and costs nothing:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q tests/test_serve_process_smoke.py
```

Setting `MA_SMOKE_EXECUTOR=codex` (or `agy`) makes the same test run one small task with that real, signed-in CLI. That spends quota or money on your own account, so it is opt-in: run it only when your change touches that executor's adapter and you mean to. Nobody is expected to run it for an ordinary pull request, and CI never does.

## Tests for your change

The rule the project applies to its own agents applies to contributors too:

- Cover each behaviour you changed with **one test that would fail if your change were reverted**. Check that it does: a test that passes with and without your change proves nothing.
- Prefer adding a case to an existing test file over creating a new file.
- Do not stack several tests on the same behaviour. Test an error or edge case only where your change handles one.
- If you change scheduler behaviour (anything under `src/ma_broker/scheduling/`), extend `tests/test_invariants.py` instead of relying on the end-to-end tests. Shared fixtures such as `sample_project_cfg`, `sample_task` and `make_report` are in `tests/helpers.py`.
- Never delete, skip or weaken an existing test, hard-code an expected value, or special-case the test environment to get a pass. If a test is wrong, say so in the pull request and fix it for the stated reason.

## The seven invariants

These come from [docs/01 §4](docs/01-architecture-overview.md) (Chinese). No change may break them, and `tests/test_invariants.py` guards them.

1. **The Broker's SQLite database is the single source of runtime truth.** Task states, retry counts, lease ownership and circuit-breaker counters live there and nowhere else. A repository's `.collab/` directory holds documents for people and agents only.
2. **An executor's own report never counts.** Acceptance depends only on verification commands that the Worker's Harness runs itself as subprocesses in the task's worktree, with their real exit codes recorded. An agent saying "tests pass" has no effect.
3. **Nothing automated writes or force-pushes `main` or `master`.** Automatic merges, rebases and rollbacks touch only the integration branch (`agent/integration` by default) and `agent/*` task branches. The Git gateway enforces this on the server side, so it holds even against a misbehaving client.
4. **Control-plane payloads carry summaries, paths and commit SHAs, never full code or full logs.** Code travels through git and long logs are stored as artifact files. This protects the Brain's context window.
5. **Dispatch and reports are idempotent** on `task_id + attempt_no + idempotency_key`, so that a reconnect, a Worker restart or a repeated wake-up cannot create a second branch, submit a report twice or merge the same commit twice.
6. **Work is leased and heartbeated.** A Worker holds a task only for a limited lease that it must keep renewing. When a machine goes offline or to sleep, or an executor hangs, the lease expires and the Broker reclaims the task.
7. **Every task and every run is bounded** by retry, timeout, consecutive-failure, total-attempt and duration limits. Hitting any bound opens the circuit breaker: the run pauses safely and a person is notified.

## Repository map

| Path | Contents |
| --- | --- |
| `src/ma_core/` | Config, secret resolution, HMAC signing, schema validation, audit log. `serve.py` is the `bswat serve` entry point; its routes are in `serve_routes/` |
| `src/ma_core/schemas/` | The JSON Schemas. These are the wire contracts between Broker, Worker and Brain: change them deliberately and say so in the pull request |
| `src/ma_broker/` | The Broker: SQLite storage, HTTP routes in `routes/`, and the scheduler, composed from one mixin per concern in `scheduling/` |
| `src/ma_brain/` | The MCP server a Brain uses (`ma-broker`) and the policy that keeps its tool results compact |
| `src/ma_worker/` | Worker daemon, `harness.py` (verification), one adapter per executor in `adapters/`. `templates/` holds the role prompts for the agents the product drives; they are not instructions for working on this repository |
| `src/ma_git/` | Git Smart HTTP gateway with the ref-write policy, worktree manager, integration merger, delivery to outside repositories, projects made of several sources |
| `src/ma_network/` | Tailscale split-tunnel checks and ACL generator |
| `src/ma_studio/` | The canvas on the server: models, the compilers that turn it into a policy and into instructions for agents, setting up a team. `static/` is the classic view (Studio) |
| `app/` | The workbench: React, TypeScript, Vite. Its tests are beside the source. The build goes to `src/ma_studio/static/app/`, which is not checked in |
| `desktop/` | The window program of the Windows application (Rust, Tauri). Its decisions are made in `src/ma_core/desktop.py` |
| `packaging/windows/` | Builds the Windows installer |
| `configs/` | Example configuration files |
| `tests/` | The Python tests; those of the canvas and the classic view are in `tests/studio/` |

The Python packages keep the older `ma_` prefix, the MCP server is still named `ma-broker`, and the old `ma*` commands remain as aliases of `bswat*`.

## Things that will trip you up

- **Git 2.25 is the floor.** Runtime code must work with it: no `git init --initial-branch` (2.28+), no `zdiff3` conflict style (2.35+), no `git switch` or `git restore`. To use something newer when it is available, gate it on `ma_git.git_http_gateway.git_version()`, which returns `(major, minor)`; that module shows the pattern.
- **Windows and POSIX both matter.** Workers run on Windows, and CI runs the tests on Ubuntu and Windows. Keep Windows-only code (`pywin32`, Job Objects, short worktree paths) behind platform checks, and do not assume a POSIX shell in code or tests without a skip condition for the other platform.
- **Runtime code must never read from the source checkout.** Users install a wheel, so there is no checkout. Anything read at runtime ships as package data.
- **A new non-`.py` runtime file must be listed as package data** under `[tool.setuptools.package-data]` in `pyproject.toml`. An editable install hides this mistake because it reads your checkout; CI's install-smoke job, which tests the built wheel, is what catches it.
- **The workbench's build is not checked in but is part of the wheel**, so run `npm ci && npm run build` in `app/` before `uv build --wheel`. While you work on it, `BSWAT_URL=http://127.0.0.1:8443 npm run dev` runs it against a server that is already up. Text is written in both languages where it is used: `T("中文", "English")`.
- **A new script of the classic view must be added to `src/ma_studio/static/index.html`.** That client is plain classic scripts in `static/js/` that share one global scope and load in the order listed there, with `bootstrap.js` last. There is no bundler.
- **Do not add authentication exemptions.** The routes the web interfaces use (`/api/live/*` and others) can dispatch tasks whose verification commands run on Workers, so the `bswat serve` middleware gates them through `ma_core/operator_auth.py`. A new route is covered automatically. The only paths outside that gate are the health check and the Broker's own prefixes (Worker, Brain, dashboard and Git), which authenticate themselves; do not add to them.
- **MCP tool descriptions stay static:** no names, counts or times. They are part of the Brain's cached prompt prefix, and a description that changes between calls defeats the cache. `tests/test_token_efficiency.py` checks this.

## Pull requests

Branch from `main`, and never commit to `main` directly. Keep one pull request to one purpose; an unrelated refactor or reformatting belongs in its own pull request.

The description should say:

- **What changed and why**, in a few sentences.
- **How you verified it**: the exact commands you ran, the platform, and their results (the pytest summary line and exit code are enough). Say plainly which checks you could not run.
- **Any user-visible change.** If a flow, command or option that users see has changed, update the page that describes it in both `docs/en/` and `docs/zh/` (and both READMEs if they mention it) in the same pull request; the two languages have the same files and structure. If you cannot write the Chinese, say so in the pull request.

A change that touches only documentation needs just this check, which catches whitespace errors and leftover conflict markers:

```bash
git diff --check
```

**Commit messages.** The history uses a short subject line in plain English that says what the change does, often starting with the area or file it concerns and a colon, for example `README: note the push to origin, narrow the network and status claims` or `CI: 30-minute limit for the test jobs, git identity in the install smoke`. Conventional Commits prefixes (`feat:`, `fix:`) are not used. Add a body when the reason is not obvious from the subject.

## For coding agents

Everything above applies to you unchanged. In addition:

- **Report only what you ran.** List the commands you actually executed and their real exit codes. If you could not run a check (no network, no Windows machine, no Node.js), say that instead of describing the expected result.
- **Do not weaken, skip or delete tests to get a green run**, and do not hard-code expected values. A failing test is information for the person reviewing your change.
- **Stay within the task you were given.** Do not refactor, reformat or "clean up" code the task does not concern, and do not switch branches or push unless asked to.
- **When you are blocked, say so.** If the task conflicts with the code, an invariant or this page, stop and describe the conflict with concrete options instead of guessing.
- **Do not spend money without being asked.** The real-CLI smoke test and anything else that calls a paid model is run only when the person you work for asks for it.

This file is the common source of rules for every agent. `CLAUDE.md`, where present, holds one maintainer's machine-specific notes; where it and this file differ on a general rule, follow this file. There is intentionally no `AGENTS.md` or `GEMINI.md` at the repository root for now, because BrainSwat itself delivers per-task instructions to the agents it drives through those file names; if your tool looks for one of them, read this file instead.

## Docs and language

Start with [docs/architecture.md](docs/architecture.md): how the system works today, and where to look in the code. If your change makes something in it false, correct it in the same pull request.

The user guides in `docs/en/` and `docs/zh/` mirror each other. The numbered documents directly under `docs/` are in Chinese; 01 to 07 are the early design, kept as background. `docs/ROADMAP.md`, also in Chinese, tracks progress and known issues. Contributions in English are welcome, including issues, pull requests, comments and new docs; nobody needs to write Chinese to contribute. Two more documents are worth knowing early:

- [docs/09-concepts.md](docs/09-concepts.md) is the agreed glossary. Use its names in code, UI text and docs.
- [docs/en/reference/features.md](docs/en/reference/features.md) and [docs/zh/reference/features.md](docs/zh/reference/features.md) are the feature book: the user-facing feature set with stable feature IDs, identical in both files. Change it only on purpose, and change both files together.

## Questions, security and licence

Ask questions and report problems in [Issues](https://github.com/BrainSwat/brainswat-beta/issues). Report a security problem privately, as [SECURITY.md](SECURITY.md) describes.

BrainSwat is licensed under [Apache-2.0](LICENSE). Under section 5 of that licence, a contribution you intentionally submit for inclusion is under the same licence unless you explicitly state otherwise. No separate contributor agreement is asked for today.
