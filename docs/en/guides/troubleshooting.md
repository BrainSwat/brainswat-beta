# Troubleshooting

English · [中文](../../zh/guides/troubleshooting.md)

## Report a problem

Click the speech bubble, "Report a problem", in Studio's top bar. Click "Download diagnostics" first and then "Continue on GitHub". If Studio does not open, make the file in a terminal:

```bash
bswat diagnostics --data-dir ~/ma-data
```

It holds versions, the state of each machine's agents, the IDs and exit codes of recent failed tasks and the end of the server's log, but no code, task text or tokens. Nothing is sent by itself. The log can contain file paths and machine names, and reports on GitHub are public, so **look through it before you attach it**.

## Installing and starting

| Symptom | What to do |
| --- | --- |
| `bswat` is not found | Run `uv tool update-shell` and open a new terminal |
| `bswat service` says systemd is not running (WSL) | Put the two lines `[boot]` and `systemd=true` in `/etc/wsl.conf`, run `wsl --shutdown` in Windows and open WSL again |
| The port is already in use | Stop the server that holds it, or choose another with `--port` |
| The browser cannot open Studio | Run `bswat service status`, then read `logs/serve.log` in the data directory |
| Nothing answers after a Windows restart | Open WSL once |

## Agents and tasks

| Symptom | What to do |
| --- | --- |
| An agent says "Not logged in" | On the machine that runs it, run the sign-in command from the card as the user who runs the Worker, then click "Re-check" |
| A CLI is installed but Studio does not find it | The background service uses the PATH from when it was installed: run `bswat service install` again with the same options |
| A check cannot find pytest or another tool | The project has dependencies of its own and needs prepare commands; see [Verification](verification.md#when-the-project-has-its-own-dependencies) |
| An AGY executor cannot install software or open a browser | AGY's commands run only in its sandbox: they reach other hosts only by name over HTTP or HTTPS (no SSH, no other ports), and write only in the task's workspace and the temporary directory. Put an installation elsewhere into the prepare commands, which the Worker runs, and browser tests into the verification commands |
| The report says `FAILED_EXECUTOR` | The agent's own CLI failed. Run it directly on that machine and check that it is signed in and online |
| A task is stuck after its machine went offline | Nothing: it is taken back after a while and queued again |
| A run is paused by the circuit breaker | It failed several times in a row or used up its attempts. Look at the failed task, fix the cause, then resume |
| The Claude card shows no quota | It appears after Claude has run a task, or a turn as a managed Brain |
| An AGY task fails with `auto-denied` | AGY refused an action not allowed in this run (most commonly reading a file outside the workspace). For reads, put the file in the workspace or paste its contents into the task description; for file writes, write only inside the workspace (read-only tasks cannot write); for other actions, adjust the task so it does not need them. Do not bypass permission checks with `--dangerously-skip-permissions` or broad allow rules |

## The Brain

| Symptom | What to do |
| --- | --- |
| A run stays at "Pending planning · Brain disconnected" | Turn on hosted mode, or start Claude Code in the Brain working directory |
| A hosted turn says the working directory is not trusted | Run `claude` in that directory once, accept the trust prompt, then turn hosted mode on again |
| The session has no `ma-broker` tools | Restart Claude Code and allow `ma-broker` from `.mcp.json` |
| You changed the canvas and the Brain does not seem to know | A hosted Brain gets the change with its next turn. In a session of your own, tell it to read its Brain instructions again |
| "Hosted Circuit Open" | It failed three times in a row. Fix the cause and click "Re-enable Hosted" |
