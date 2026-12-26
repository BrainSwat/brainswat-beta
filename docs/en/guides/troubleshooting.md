# Troubleshooting

English · [中文](../../zh/guides/troubleshooting.md)

## Report a problem

Open "Settings" at the bottom left → "Report a problem". Write a line about what went wrong, then "Copy the report" and send it to us, or click "Open on GitHub". Add the file from "Download diagnostics" if it can help. If the page does not open, make that file in a terminal:

```bash
bswat diagnostics --data-dir ~/ma-data
```

The file holds versions, the state of each computer's agents, the IDs and exit codes of recent failed tasks and the end of the server's log, but no code, task text or tokens. Nothing is sent by itself. The log can contain file paths and computer names, and reports on GitHub are public, so **look through it before you attach it**.

## Installing and starting

| Symptom | What to do |
| --- | --- |
| `bswat` is not found | Run `uv tool update-shell` and open a new terminal |
| `bswat service` says systemd is not running (WSL) | Put the two lines `[boot]` and `systemd=true` in `/etc/wsl.conf`, run `wsl --shutdown` in Windows and open WSL again. Or run `bswat serve` in a terminal you keep open |
| The port is already in use | Stop the server that holds it, or choose another with `--port` |
| The browser cannot open the page | Run `bswat service status`, then read `logs/serve.log` in the data directory |
| Nothing answers after a Windows restart | With the server in WSL, open WSL once. With the server on Windows, sign in and wait a few seconds, then run `bswat service status` |
| Codex on Windows should be isolated more strongly | When you have chosen no sandbox, BrainSwat runs Codex with its `unelevated` one, which needs no administrator. Open `codex` once on that computer and set up the sandbox it offers, or set `sandbox = "elevated"` under `[windows]` in its `config.toml`; BrainSwat keeps your choice |
| On Windows, `localhost` opens another server than expected | A server inside WSL may answer that name: use `http://127.0.0.1:<port>`, and give the two servers different ports |

## Opening the page from another device

| Symptom | What to do |
| --- | --- |
| Another computer or a phone cannot open it at all | By default BrainSwat answers only its own computer. A phone has to be [added](remote-access.md#open-it-on-your-phone) first; for a browser elsewhere, see [Open it by address](remote-access.md#open-it-by-address); to add a computer that does work, see [Add another computer](add-a-machine.md) |
| "Sign in" asks for a token | Run `bswat login` on the computer that runs BrainSwat and paste the token |
| "Wrong token" | Copy it again, all of it. If you run several BrainSwats on that computer, give `bswat login` the `--name` or `--data-dir` of this one |
| "The code has expired." | Click "Make another". A code works once and for a few minutes |
| "Copy" does nothing | Browsers allow copying only over https or on the computer itself. Select the text by hand |
| "Connection lost, reconnecting" stays | Check that BrainSwat still runs: `bswat service status` |

## Agents and tasks

**The agent**

| What you see | What to do |
| --- | --- |
| "Not signed in, so it cannot work yet" or "Paused: its sign-in no longer works" | Click "Sign in" on its card, then "Resume" if that is offered. If it is on another computer, run the command shown there, as the user who runs the Worker |
| "Sign in" opens nothing in the browser | Click "Open the page again" or "Sign in in a terminal". If BrainSwat runs on a server without a desktop, run the command shown on that server |
| You installed an agent, but it is not listed | Click "Check again" under "Computers". If that does not help: on Linux and WSL, run `bswat service install` again with the same options, because the service remembers the PATH from when it was installed. On Windows, run `bswat service restart`; with the Windows program, quit it from its icon and open it again |
| An installation fails | The reason stands beside the agent, and "What the installer said" shows its last lines. If the download site cannot be reached, check the network or the proxy. BrainSwat downloads the Node.js that WorkBuddy and DeepSeek Harness need; [if that fails](acp-agents.md#nodejs), you can install it yourself |
| "Out of quota until …" | Its tasks go on by themselves at that time. To go on sooner, click "Give to …" where it is offered. What should happen the next time is set in the [project's settings](brain-and-autonomy.md#use-less-quota) |
| "No balance left; waits for a top-up" | Top up the account. It goes on by itself within a few minutes; if not, click "Resume" |
| Claude Code shows no quota | It reports its quota only while it works, so give it a task first |
| "Its computer is offline" | Check that the computer is on and that BrainSwat runs there. Its task is taken back after a while and queued again |

**The task waits**

| What it says | Meaning |
| --- | --- |
| "Waits for your OK" | The plan waits for you: "Go ahead" in the conversation |
| "Needs your OK" | It is finished and waits for "Approve" or "Send back", or it has not started and needs a permission: see [When you are asked](permissions.md#when-you-are-asked) |
| "Waits for others" | Tasks before it are not done. "Task order" on the canvas shows which |
| "Waits its turn" | Its agent is at another task. "Tasks at the same time" in the agent's settings allows more |
| "Waits for Env" | Another task uses the server or container alone |
| "Computer offline", "Waits for quota" | See the table above |
| "Gone quiet" | No output for a long while. Open "Details" to see the last step. It ends by itself at its time limit |

**The checks fail**

| Symptom | What to do |
| --- | --- |
| "Checks failed" | The agent gets the output and tries again by itself. "Details" shows what was run and what it printed |
| It fails again and again | Run the command yourself in your own folder. If it fails there too, the command is wrong: change it under "Settings" on the project's card, or for this task only with "Do it again…" → "Change the checks" |
| A check cannot find pytest or another tool | The project has dependencies of its own: see [Checks](verification.md#when-the-project-has-its-own-dependencies) |
| "Paused after repeated errors" | Look at the failed tasks, fix the cause, then click "Resume" |
| "… conflicts with other work" | Two tasks changed the same lines. Click "Send back", and the agent settles it on the newest code |

**Messages from an agent's own program**

| Symptom | What to do |
| --- | --- |
| The report says `FAILED_EXECUTOR` | The agent's own program failed. Run it directly on that computer and check that it is signed in and online |
| AGY cannot install software or open a browser | Its commands run only in its sandbox: they reach other hosts only by name over HTTP or HTTPS (no SSH, no other ports), and write only in the task's copy and the temporary directory. Put installations into "Prepare the environment first", and browser tests into the check commands |
| An AGY task fails with `auto-denied` | AGY refused something this task may not do, most often reading a file outside the project. Put the file into the project or its contents into the task. Do not get around it with `--dangerously-skip-permissions` or broad allow rules |

## The orchestrator

| Symptom | What to do |
| --- | --- |
| "This project has no orchestrator" | Click "Let … plan" above the message box, or click an agent's card and switch on "Orchestrates too" |
| "The orchestrator stopped" | The reason stands below it. If its sign-in was not accepted, click "Sign in again", or correct the key in CC Switch or the agent's own program, then "Resume". Otherwise fix the cause and click "Wake the orchestrator" |
| "The orchestrator is out of quota" | It goes on at the reset, or as soon as a new reading shows quota, for example after you bought more. To go on at once, open its card and click "try now" or choose another model, or another orchestrator for the conversation once the batch is done |
| "Its last turn failed; it tries again soon" | Nothing yet. After three failures in a row it stops and tells you why |
| It says it cannot hand out new tasks | Its copy of the code was not ready: see [Which code it reads](brain-and-autonomy.md#which-code-it-reads) |
| Its folder is not trusted | Run `claude` in that folder once and accept the question, then "Wake the orchestrator" |

In a session of your own that acts as the Brain:

| Symptom | What to do |
| --- | --- |
| There are no `ma-broker` tools | Restart Claude Code and allow `ma-broker` from `.mcp.json` |
| You changed the canvas and it does not seem to know | Tell it to read its Brain instructions again |
