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
- **Inspect-Only**: common write operations and dangerous commands are blocked, and so is file transfer. This is a guard, not a sandbox.

A project and an environment are not connected. An agent without an edge does not see the environment.

## Moving files

An agent has three actions: upload one file from its worktree, sync a directory from its worktree, and download files from the environment into its worktree.

- A sync sends only files whose size or content changed; files that exist only on the environment are deleted only when the agent asks for it.
- The local side is always this task's worktree, and the remote side is always below the card's work directory.
- It works for `local`, `ssh`, `tailscale` and `cloud_sandbox` environments, not for `docker`, `wsl` or `k8s`.
- The environment must be bound to the Worker that runs the task; bound to another node, or to none, the transfer is refused.
- Files are moved by a tool process outside the agent's sandbox, with the SSH configuration that machine already has, so keys never enter the sandbox. File contents do not pass through the Broker, which records only paths, sizes and hashes.

## Running alone

When two agents share a server and one runs a benchmark while the other compiles, the numbers are off. Every command on an environment is "shared" by default and runs beside the others; an agent can ask for one command to be "exclusive": it starts when everything else has ended, and other commands and transfers wait while it runs.

- First come, first served: a shared request that arrives later does not jump ahead of a waiting exclusive one.
- The wait is bounded, 30 minutes by default and 2 hours at most. When it passes the command is not run, and the agent learns which task and agent has held the environment and since when.
- When a Worker drops off or the task ends, its hold is released by itself.
- Tick "Exclusive: one command at a time" on the environment card and every command on it runs one after another.

The environment card shows who is using it and how many commands are waiting. A task that waits shows "Waiting for environment …", and that time does not count as being stuck.

One command runs for at most 30 minutes, or 180 seconds when another node runs it on the agent's behalf.

## What the lock does not cover

- Commands you run on the server yourself.
- Commands put in the background, for example with `nohup`, and processes still on the server after a timeout.
- Workers of an older version do not take the lock; upgrade all nodes together.

## Not verified yet

File transfer and exclusive runs were tried for real only with AGY on a local environment on Linux. A real SSH server, `ssh.exe` on Windows, macOS, and other executors calling these tools have not been tried.
