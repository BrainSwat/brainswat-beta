# Environments: work on servers and in containers

English · [中文](../../zh/guides/environments.md)

Some work does not happen in an agent's own worktree: a build on a remote server, or tests in a container that only one machine can reach. Put such a place on the canvas as an "environment", and the agents connected to it can run commands and move files there.

## Put an environment on the canvas

In Build mode click "+ Env" and fill in the card:

| Field | Meaning |
| --- | --- |
| Env type | `local` (the node itself), `ssh`, `tailscale`, `docker`, `wsl`, `k8s`, `cloud_sandbox` |
| Host and port | SSH accepts `user@host`; WSL takes the distribution's name |
| Credential ref | A reference only, never a password or key: `ssh-agent`, an alias from `~/.ssh/config`, or `env:VARIABLE` |
| Dialer & executor node | The machine that connects to this environment. Commands and files go out from it |
| Work directory | File transfer reads and writes only below this directory; without it no files can be moved |
| Max files and max MB per transfer | 20,000 files and 512 MB by default |
| Exclusive: one command at a time | See "Running alone" below |

"Probe Now" tests from the chosen node whether the environment can be reached. An SSH environment needs that machine to log in without a password already.

## Authorize an agent

Draw an edge from the agent card to the environment card and choose the permission:

- **Exec Commands**: any command, and file transfer.
- **Inspect-Only**: common write operations and dangerous commands are blocked, and so is file transfer. This is a guard, not a sandbox, and can be bypassed with different syntax; for true read-only access, use a read-only account on the server.

A project and an environment are not connected. An agent without an edge does not see the environment.

## Moving files

An agent has three actions: upload one file from its worktree, sync a directory from its worktree, and download files from the environment into its worktree.

- A sync sends only files whose size or content changed; files that exist only on the environment are deleted only when the agent asks for it.
- The local side is always this task's worktree, and the remote side is always below the card's work directory.
- It works for `local`, `ssh`, `tailscale` and `cloud_sandbox` environments, not for `docker`, `wsl` or `k8s`.
- The environment must be bound to the Worker that runs the task; bound to another node, or to none, the transfer is refused.
- Files are moved by a tool process outside the agent's sandbox, with the SSH configuration that machine already has, so keys never enter the sandbox. File contents do not pass through the Broker, which records only paths, sizes and hashes.

## Command log

Every command and file transfer through `ma-env` leaves a record on the Worker machine running that `ma-env` process, under `logs/env-commands/` in the Worker's data directory (next to `env_policy.json`). Each `ma-env` process writes its own file whose name carries the date, task ID, attempt number and process ID.

- **What is recorded**: UTC timestamp, task ID and attempt number, agent, environment ID, operation (`exec`, `upload`, `sync`, `download`), the command text (up to 4,000 characters, marked when truncated), exit code, duration, outcome (`ok`, `failed`, `timeout`, `busy`, `denied`, `lock_error`, `relay_error`, etc.) and a short error message; file transfers record paths, file counts, byte totals and the manifest hash. A command or file transfer that actually starts writes one line before starting and one when it ends (sharing a call ID), so killing the process mid-run or cancelling the call still leaves a record.
- **What is not recorded**: command stdout/stderr and file contents are never recorded. This log itself is never sent to the Broker; when an environment is bound to another machine, the Broker relays the command and its command and output remain in the Broker's database as part of that diagnostic record regardless of this log.
- **Secret redaction**: secrets are redacted before truncation, though only common key and token formats are recognized.
- **Size limits and permissions**: each file is capped at 5 MB and the whole directory at 20 MB, deleting the oldest files first when exceeded. The directory and files are readable only by the current OS user (`0700` / `0600` on POSIX, owner-only ACL on Windows).

## Running alone

When two agents share a server and one runs a benchmark while the other compiles, the numbers are off. Every command on an environment is "shared" by default and runs beside the others; an agent can ask for one command to be "exclusive": it starts when everything else has ended, and other commands and transfers wait while it runs.

- First come, first served: a shared request that arrives later does not jump ahead of a waiting exclusive one.
- The wait is bounded, 30 minutes by default and 2 hours at most. When it passes the command is not run, and the agent learns which task and agent has held the environment and since when.
- When a Worker drops off or the task ends, its hold is released by itself.
- Tick "Exclusive: one command at a time" on the environment card and every command on it runs one after another.

The environment card shows who is using it and how many commands are waiting. A task that waits shows "Waiting for environment …", and that time does not count as being stuck.

One command runs for at most 30 minutes, or 180 seconds when another node runs it on the agent's behalf.

On SSH, Docker and WSL environments, the processes a command started there end with it when it times out, when the task is cancelled, or when the executor's program exits: they get TERM first, so that they can clean up, and those still there 5 seconds later get KILL.

- After a timeout the agent gets the output so far and learns whether those processes are confirmed to have ended. The environment counts as in use until the clean-up is over.
- When a command has ended by itself, programs it left in the background on purpose (for example with `nohup`) keep running. When it times out before it has ended, they end with it, except those in a session of their own (`setsid`).
- When the environment has no `sh` or no `setsid` (macOS has no `setsid` by default), or is a Windows host, the command runs as usual, but there is no guarantee that its processes end. Processes that run as another user (for example started with `sudo`) may not end either. The result the agent gets says so in each case.
- When another node runs the command, a timeout cleans up in the same way. That node is not told when the task is cancelled, though, so the command may run for its full 180 seconds.
- When the network drops, the server cleans up only once its `sshd` notices the lost connection; how long that takes depends on the server's settings.
- On a `local` environment nothing changed: a timeout ends only the command itself.

## What the lock does not cover

- Commands you run on the server yourself.
- Programs still in the background after their command ended, for example started with `nohup`.
- Processes that are not confirmed to have ended: where the result says there is no guarantee, and after a network drop the server has not noticed yet.
- Workers of an older version do not take the lock; upgrade all nodes together.

## Not verified yet

File transfer and exclusive runs were tried for real only with AGY on a local environment on Linux. File transfer was also tried against an SSH server on the same machine, with `ssh` on Linux and with `ssh.exe` on Windows. File transfer and exclusive runs on a remote server, macOS, and other executors calling these two have not been tried.

The clean-up after a timeout or a cancelled task was tried from a Worker on Windows with a real Linux server (login shell bash). A network drop was tried against an SSH server on the same machine, with both `ssh` and `ssh.exe`, and a WSL environment with the real `wsl.exe` from inside WSL. Not tried: a real Docker container, macOS, and servers whose login shell is fish, csh or zsh.

After a task is cancelled, it takes the Worker a few seconds to hear of it and start the clean-up, while the environment lock is released at the moment of the cancel. In those seconds the next task may run beside processes that have not ended yet.
