# How BrainSwat works

For a contributor, or a coding agent, who is about to change the code. It describes the system as it is now; where it and the code differ, the code is right. To use BrainSwat, read the [quickstart](en/quickstart.md) instead.

In one sentence: a planner agent splits a goal into tasks, a server hands them to coding agents that each work in a git worktree of their own, the server's own checks decide what passes, and nothing reaches your branch until you deliver it.

The rules that no change may break are [the seven invariants](../CONTRIBUTING.md#the-seven-invariants).

**Names.** The code is older than some words of the interface:

| On the page | In the code and the Chinese design documents |
| --- | --- |
| Orchestrator (规划者) | Brain: `ma_brain`, `brains`, `brain_id` |
| Batch (批次) | run: `runs`, `run_id` |
| Computer | node: `worker_nodes`, `node_id` |
| Workbench | `app/` |
| Classic view | Studio: `src/ma_studio/static/` |

The full glossary is [09-concepts.md](09-concepts.md) (Chinese).

## The parts

```mermaid
flowchart LR
    page["Workbench / classic view<br/>(browser)"]
    planner["Planner<br/>(agent CLI)"]
    mcp["ma-broker<br/>(MCP server)"]
    subgraph server["bswat serve: one process"]
        broker["Broker<br/>scheduler, HTTP routes, git gateway"]
        db[("SQLite<br/>+ bare git repositories")]
        local["Built-in Worker<br/>(own thread and event loop)"]
        broker --- db
    end
    remote["Worker on another computer"]
    agents["Executors<br/>(agent CLIs in git worktrees)"]
    page -- "/api/live/*" --> broker
    planner --> mcp -- "/api/v1/brain/*" --> broker
    local -- "/api/v1/worker/*, /git/*" --> broker
    remote -- "/api/v1/worker/*, /git/*" --> broker
    local --> agents
    remote --> agents
```

- **Server** (`bswat serve`): the Broker, the web page, the git gateway and a built-in Worker in one process. The Worker has a thread and an event loop of its own, because it blocks on git and on checks while it fetches from this same server; on the server's loop that would be a deadlock.
- **Broker**: the only part that decides. It stores all state, schedules tasks, merges, and holds one bare git repository for each project.
- **Worker**: one on each computer. It only calls out, so it needs no open port. It asks for work every few seconds (`/claim`); a stream from the Broker (SSE) makes it ask at once. For each task it prepares a worktree, starts the executor, runs the checks, pushes the branch and reports.
- **Executor**: an agent CLI doing one task. One adapter each: Codex, AGY, Claude Code, DeepSeek Harness, agents that speak ACP (such as OpenCode), any command line, and a free mock for tests.
- **Planner**: an agent CLI in the role of planning and reviewing. It has no special access: everything goes through the MCP tools of `ma-broker`. Claude Code, Codex, AGY and DeepSeek Harness can plan. Usually a Worker starts it for one turn when an event needs a decision, so an idle planner costs nothing. A session you opened yourself can also plan, by waiting in `await_events`.

One agent can plan and also do tasks. Which agents may do what in which project is drawn on the **canvas**: its lines are compiled into a policy that the Broker checks when a task is submitted and when it is claimed.

## The life of a task

1. **Goal.** The operator writes in a conversation. The planner gets a turn, reads the project snapshot and answers, or starts a batch.
2. **Plan.** It submits tasks (`submit_task_dag`): what to do, which agent, which files, the check commands, what depends on what. The level of autonomy (`suggest`, `semi`, `full`) decides where the operator has to agree. The operator can also give a task straight to an agent.
3. **Claim.** A task whose dependencies are accepted is `QUEUED`. A Worker claims it for an agent and gets a lease, the starting commit and the agent's instructions.
4. **Work.** The Worker creates a worktree and the branch `agent/<project>/<task>/<agent>-a<attempt>`, runs the project's prepare commands and starts the executor.
5. **Check.** When the executor stops, the Worker's harness runs the check commands itself. If one fails, its output goes back to the executor, in the same attempt (2 rounds by default).
6. **Hand in.** The Worker checks the change (paths, secrets, size), commits, pushes the branch and sends a report: summary, commit, exit codes.
7. **Review.** The task is `IN_REVIEW`. The planner or the operator accepts it or sends it back. A project can demand a second agent's review for certain files.
8. **Merge.** The Broker merges the branch into the integration branch; the task is `ACCEPTED` and what depends on it can start. A conflict (`MERGE_CONFLICT`) is given back to an executor to resolve. Optionally each merge is tested on a temporary branch first (`MERGE_VERIFYING`).
9. **Closing check.** When all tasks of the batch are done, a Worker runs the project's full check on the integration branch, if one is set. If it fails, the batch goes on with fixes.
10. **Delivery.** The operator delivers the integration branch; see below.

Two kinds of task end differently: a read-only task (review, research) merges nothing, and an **exploration** is accepted without being merged. So "merged" means that the task has a `merge_commit`, not that it is `ACCEPTED`.

## Where the truth lives

- **What runs and what happened**: SQLite, `<data-dir>/broker.db`, written by the Broker only. Workers and pages keep nothing that counts.
- **The canvases** (cards, lines, agent settings): `<data-dir>/studio_state.json`. The policy compiled from them is stored in the Broker, and that copy is what is enforced.
- **Code**: git. Control messages carry summaries, paths and commit IDs, never code or whole logs.
- **Events**: every change of state is an event in SQLite, copied to a JSONL log. Events drive the open pages, wake the planner and send notifications. Only the types in `ACTIONABLE_EVENT_TYPES` wake a planner, since each wake-up costs a turn.

## Git

Each project has a bare repository on the server.

| Branch | Who writes it |
| --- | --- |
| `agent/integration` (default name) | The Broker only: accepted work, and new code from the source |
| `agent/<project>/…` | A Worker, only the branch of a lease it holds |
| `import/…`, `ops/…` | Code on its way in: an import, or a push by the operator |
| `main`, `master` | Nothing automated |

The gateway (`/git/<project>.git`) checks every push on the server, so these rules hold against a misbehaving client. Every attempt gets a worktree of its own; a retry goes on from the last pushed branch unless told to start over.

**Where the code came from** is recorded when a project is imported (`project_sources`): a git address, a folder on the server's computer (a repository or a plain folder), a folder on another computer, or several places. Fetching new code and delivering both follow that record, never the path on a canvas card.

**Delivery** happens only when the operator asks for it:

| Source | What delivering does |
| --- | --- |
| Local repository | Merges in a temporary worktree, runs the checks there, then fast-forwards the branch the project came from |
| GitHub | Pushes a result branch and opens or updates a pull request |
| Another git host | Pushes a new branch `bswat/…` |
| Plain folder | Writes the changed files back |

Every push to an outside host goes through one function (`ma_git/upstream.py`): never to a default or protected branch, no force, no deletion, no tags.

**A project from several places** is one repository with a folder for each place. Its integration branch is never pushed as it is: `ma_git/compose.py` makes each place's own commits from it. All places are checked first; if one fails, nothing is sent. If sending breaks off halfway, the delivery is `PARTIAL` and can be finished or cancelled.

## Checks

An agent's own "tests pass" has no effect. Only commands run by the harness, with their real exit codes, count. They run in the task's worktree with the rights of the Worker's user, not in a sandbox. The same harness runs the test after a merge, the closing check and the check before a delivery of several places.

## Limits

All limits are set per project (`guardrails` in `project.schema.json`). The defaults:

| What | Default | When it is reached |
| --- | --- | --- |
| Lease | 120 s, renewed every 20 s | The Broker takes the task back |
| Time for a task | 20 min | The attempt ends, its processes are stopped |
| Attempts per task | 3 | The task has failed; planner or operator decide |
| Failures in a row | 3 | The batch pauses |
| Attempts per batch | 50 | The batch pauses |
| Time for a batch | 8 h | The batch pauses; work under way finishes |

A paused batch keeps everything and goes on when the operator resumes it. Failures of the environment (no network, full disk, quota used up) are counted apart from failures of the work.

## Permission levels

Each task runs at `read`, `edit`, `edit_net` (the default for code) or `full`. The operator sets the highest level for each agent and project. A task that needs more waits until the operator allows it, for that task only; no planner can do so. The adapter turns the level into the sandbox settings of its CLI. Where a computer cannot hold a limit, the Worker reports the gap, and the operator has to accept it once. Check commands and the `ma-env` tools are outside the levels. What each agent can hold: [permissions](en/guides/permissions.md).

## Who may call what

| Route | Used by | How it is protected |
| --- | --- | --- |
| `/api/live/*`, `/api/state` | Pages | `local` mode: this computer only, and no request that comes from another web page. Other modes: the operator token on every request |
| `/api/v1/worker/*` | Workers | Token and HMAC signature |
| `/api/v1/brain/*` | Planners | The planner's own token. Without one: in `local` mode this computer only, in other modes the operator token |
| `/git/*` | Workers, the operator | Credentials, then the branch rules above |

Outside `local` mode, secrets that were not set are generated in `<data-dir>/secrets/`. In `local` mode they are fixed, public values: only the address protects the server there.

**Network modes** (`--network-mode`): `local` (default), `lan`, `tailscale`, and `public_https` for use behind an HTTPS proxy. The server has no TLS of its own.

**Other computers join in one of two ways:**

- **With a code**: `bswat-worker` on the other computer exchanges a one-time pairing code for its own credentials. The server must be reachable, so not in `local` mode, except for WSL and Windows on one computer.
- **Paired over Tailscale**: BrainSwat runs on both, and `local` mode is enough. The host opens a second listener on its Tailscale address with a list of allowed routes in front of the same application (`tailnet_gate.py`). It accepts only a paired computer's own credentials. The helper runs one extra Worker for each host it joined (`joined_worker.py`), and that Worker refuses everything but the work itself. A pairing has one direction.

## The two interfaces

- **Workbench** (`app/`, React and TypeScript): the default. `/` leads to `/app/`. Its build goes to `src/ma_studio/static/app/`, which is not in git; **in a checkout where it was never built, `/` shows the classic view**.
- **Classic view** (`src/ma_studio/static/`, plain scripts): at `/index.html`. It stays because a few functions exist only there.

Both use the same `/api/live/*` routes and the same state. They show only what the Broker reports, and every button must have a real effect. The Windows application (`desktop/`, Tauri) puts the workbench in windows and adds a tray icon; its decisions are made in `ma_core/desktop.py`.

## Files on disk

| Server: `<data-dir>/` | |
| --- | --- |
| `broker.db`, `studio_state.json` | State |
| `repos/`, `clones/` | Bare repositories; checkouts used for merging |
| `artifacts/`, `logs/` | Logs and pictures of tasks; event log and server log |
| `secrets/` | Tokens. Never in SQLite, an event, a log or an answer |
| `local_imports/` | Snapshots of plain folders |
| `local_worker/` | The built-in Worker's folder |
| `joined/` | One folder for each computer this one works for |

A Worker's folder (`C:\ma` on Windows, `~/.ma` elsewhere) holds `repos/`, `wt/` (worktrees), `artifacts/`, `cache/` (prepared project environments) and `brain_code/` (the code a planner's turn reads).

## Where to look

| To change | Start at |
| --- | --- |
| Start-up, which routes exist | `src/ma_core/serve.py`, `serve_routes/` |
| Submitting, leasing, claiming | `src/ma_broker/scheduling/dispatch.py`, `runs.py` |
| Review and merging | `scheduling/review.py`, `merge_checks.py`, `run_checks.py`; `src/ma_git/integration_merger.py` |
| Retries, limits, pausing | `scheduling/recovery.py` |
| Planner turns, conversations | `scheduling/brain_turns.py`, `conversations.py`; `src/ma_worker/brain_turns.py` |
| The planner's tools and duties | `src/ma_brain/mcp_server.py`; `src/ma_worker/templates/BRAIN.md` |
| Running a task | `src/ma_worker/daemon.py`, `workspace_git.py`, `harness.py` |
| Support for an agent CLI | `src/ma_worker/adapters/`, `discovery.py` |
| Permission levels | `src/ma_core/permission_levels.py`; `scheduling/task_permission.py` |
| Canvas to policy and instructions | `src/ma_studio/policy_compiler.py`, `compiler.py` |
| Push rules | `src/ma_git/git_http_gateway.py`, `upstream.py` |
| Delivery | `src/ma_git/land_main.py`, `github_pr.py`; `scheduling/deliveries.py`; `src/ma_core/serve_routes/live_runs.py` |
| Sign-in and access | `src/ma_core/operator_auth.py`, `tailnet_gate.py` |
| Messages between the parts | `src/ma_core/schemas/` |
| Database tables | `src/ma_broker/storage.py` |
| Text from the server in two languages | `src/ma_core/messages.py` |

The Chinese documents [01](01-architecture-overview.md) to [07](07-visual-topology-studio.md) are the early design. They give the reasons behind many choices; they are not a description of the present system.
