# Servers and containers

English · [中文](../../zh/guides/environments.md)

Some work does not happen in an agent's own copy of the project: a build on a server, or tests in a container. Put such a place on the canvas, and the agents you allow can run commands and move files there. On its card and below it is called an **environment**.

## Connect one

Click "Add" at the top left of the canvas → "Connect a server, Docker or WSL…", choose "Server (SSH)", "Docker container" or "WSL", and fill in:

| Field | Meaning |
| --- | --- |
| Address and port, container name, or distribution | Where it is. For SSH, `user@host` works, and so does a name from `~/.ssh/config` |
| Name | What you and the agents call it |
| Folder for files | Agents may move files only inside it. Empty means no transfers |
| Which computer connects to it | Shown when you have several. Commands and files go out from that computer |
| One command at a time | See [Running alone](#running-alone) |

An SSH server must let that computer in without a password. BrainSwat stores no password.

Click "Connect". The card shows whether it can be reached; "Check now" looks again, and "Open a terminal" opens one there. When the computer that connects to it does not answer, the last result stays.

Other kinds can be added in the classic view only ("Settings" at the bottom left → "Classic view" → "Build" → "+ Env"): `local` (the computer itself), `tailscale`, `k8s` and `cloud_sandbox`. The limits for one transfer, 20,000 files and 512 MB, are changed there too.

## Choose who may use it

Click the environment's card. Under "Who may use it", choose for each agent:

- **May not use it.** This is the default, and the agent does not know that the place exists.
- **May look at its state.** Common commands that write, and dangerous ones, are blocked, and so is moving files. This is a guard, not a sandbox: another way of writing a command can get past it. For true read-only access, use a read-only account on the server.
- **May run commands and transfer files.** Any command.

## Moving files

An agent can upload a file, sync a directory, and download files into its own copy of the project.

- A sync sends only files whose size or content changed; files that exist only on the environment are deleted only when the agent asks for it.
- On this side it reaches only its own copy, on the other side only the folder on the card.
- It works for `local`, `ssh`, `tailscale` and `cloud_sandbox` environments, not for `docker`, `wsl` or `k8s`.
- The agent and the connection must be on the same computer. If another computer connects to the environment, the transfer is refused; commands still work, see [Through another computer](#through-another-computer).
- Files are moved by a tool process outside the agent's sandbox, with the SSH set-up that computer already has, so keys never enter the sandbox. The contents go there directly; BrainSwat records only paths, sizes and hashes.

## Command log

Every command and transfer is recorded on the computer the agent runs on, under `logs/env-commands/` in the Worker's directory.

- **Recorded:** the time (UTC), task, attempt, agent and environment; the command (up to 4,000 characters), its exit code, how long it took and a short error message; for transfers the paths, counts, sizes and a hash. One line is written before the start and one at the end, so an interrupted command leaves a record too.
- **Not recorded:** what the command printed, and file contents. The log stays on that computer. When another computer connects to the environment, the command goes through the server. The server's database keeps the command, its exit code and how long it took, but not its output.
- **Secrets** are blacked out, but only common forms of keys and tokens are recognised.
- **Size:** 5 MB per file and 20 MB in all; the oldest files go first. Only your own user can read them.

## Running alone

When two agents share a server and one runs a benchmark while the other compiles, the numbers are off. Every command on an environment is "shared" by default and runs beside the others; an agent can ask for one command to be "exclusive": it starts when everything else has ended, and other commands and transfers wait while it runs.

- First come, first served: a shared request that arrives later does not jump ahead of a waiting exclusive one.
- The wait is bounded, 30 minutes by default and 2 hours at most. When it passes the command is not run, and the agent learns which task and agent has held the environment and since when.
- When a Worker drops off or the task ends, its hold is released by itself.
- Tick "One command at a time" on the environment's card, and every command on it runs one after another.

The environment's card says who is using it and how many wait; click it to see their tasks. Time a task spends waiting does not count as being stuck.

One command runs for at most 30 minutes, or 180 seconds when another computer runs it for the agent. The agent gets the first 8,000 characters of its output and the first 4,000 of its error output; longer output belongs in a file.

On SSH, Docker and WSL environments, the processes a command started there end with it when it times out, when the task is cancelled, or when the agent's program exits: they get TERM first, so that they can clean up, and those still there 5 seconds later get KILL.

- After a timeout the agent gets the output so far and learns whether those processes are confirmed to have ended. The environment counts as in use until the clean-up is over.
- When a command has ended by itself, programs it left in the background on purpose (for example with `nohup`) keep running. When it times out before it has ended, they end with it, except those in a session of their own (`setsid`).
- When the environment has no `sh` or no `setsid` (macOS has no `setsid` by default), or is a Windows host, the command runs as usual, but there is no guarantee that its processes end. Processes that run as another user (for example started with `sudo`) may not end either. The result the agent gets says so in each case.
- When another computer runs the command, a timeout cleans up in the same way. That computer is not told when the task is cancelled, though, so the command may run for its full 180 seconds. The environment counts as in use until it has ended.
- When the network drops, the server cleans up only once its `sshd` notices the lost connection; how long that takes depends on the server's settings.
- On a `local` environment nothing changed: a timeout ends only the command itself.

## Through another computer

An agent can also run commands on an environment that another of your computers connects to. The server passes the command on, and that computer runs it.

- One command may take 180 seconds, and files cannot be moved.
- A command is never run twice by itself. When that computer does not take it within 30 seconds, it is withdrawn and will not run later.
- When no result comes back, the agent is told whether the command was not run, or may have run and has to be checked first.
- An agent on a computer paired over Tailscale can only use environments that its own computer connects to. It is told so for the others.

## What the lock does not cover

- Commands you run on the server yourself.
- Programs still in the background after their command ended, for example started with `nohup`.
- Processes that are not confirmed to have ended: where the result says there is no guarantee, and after a network drop the server has not noticed yet.
- Computers with an older BrainSwat, which do not take part. Upgrade them all together.

## Not verified yet

File transfer and exclusive runs were tried for real only with AGY on a local environment on Linux. File transfer was also tried against an SSH server on the same machine, with `ssh` on Linux and with `ssh.exe` on Windows. File transfer and exclusive runs on a remote server, macOS, and other agents using these two have not been tried.

The clean-up after a timeout or a cancelled task was tried from a Worker on Windows with a real Linux server (login shell bash). A network drop was tried against an SSH server on the same machine, with both `ssh` and `ssh.exe`, and a WSL environment with the real `wsl.exe` from inside WSL. Not tried: a real Docker container, macOS, and servers whose login shell is fish, csh or zsh.

After a task is cancelled, it takes the Worker a few seconds to hear of it and start the clean-up, while the environment lock is released at the moment of the cancel (not for a command that another computer runs). In those seconds the next task may run beside processes that have not ended yet.
