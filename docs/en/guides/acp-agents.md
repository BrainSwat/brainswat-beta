# Use other agents

English · [中文](../../zh/guides/acp-agents.md)

Besides Claude Code, Codex and AGY, BrainSwat finds the agents below by itself. They carry out tasks. Of the ones on this page, only [DeepSeek Harness](#deepseek-harness) can also be the orchestrator.

Click "Add" at the top left of the canvas. An agent that is installed is one click away, and some that are not have an "Install" button.

## Known ACP agents

These agents speak the [Agent Client Protocol](https://agentclientprotocol.com) (ACP), which lets BrainSwat show their steps, continue their sessions and choose their model.

| Agent | Command | State |
| --- | --- | --- |
| OpenCode | `opencode acp` | Tried from start to end. Listed when `opencode` is on the `PATH` |
| Cursor (Agent CLI) | `cursor-agent acp` | Listed when `cursor-agent` from Cursor's installer is on the `PATH`. Sign in first with `cursor-agent login` |
| Grok Build (xAI) | `grok agent stdio` | Listed when the official `grok` is on the `PATH`. Sign in first with `grok login`. The community grok-cli, also called `grok`, is not listed |
| WorkBuddy (CodeBuddy Code) | `codebuddy --acp` | Listed, and installed with one click when it is missing; see [WorkBuddy](#workbuddy) |

Apart from OpenCode, none of these has done a whole task with a real account in BrainSwat yet, so start with a small one. Each signs in and bills through its own program; BrainSwat does not need its key.

## Add another ACP agent

An ACP agent that is not listed is added in the classic view.

1. **Try its command in a terminal first**, as the user who runs BrainSwat, for example `my-agent acp`. It should print nothing and wait; press Ctrl+C to quit. If it is not found, use the full path. The path must not contain spaces.
2. Open "Settings" at the bottom left → "Classic view" → "Node Hub" → "Agents", select the computer, open "Add Other CLI (Advanced)" and fill in:
   - **Agent ID**: a new one, for example `local-my-agent-1`;
   - **Binary name**: for example `my-agent`;
   - **Command template**: the command, for example `my-agent acp`, without placeholders such as `{prompt_file}`;
   - tick "This command starts an ACP agent" and click "Add to …".
3. Go back to the workbench, click "Add" on the canvas and add it to your project.
4. **Try a small task** that changes one or two files. Check that it finishes and that it goes on where it was after "Send back".

## Add an agent without ACP

A command-line agent that takes a task, finishes on its own and exits can be used too: "Add" → "Another command-line agent". Write the command that runs one task; `{prompt_file}` becomes the file with the task.

If the agent supports ACP, use ACP. **When you let an agent set up BrainSwat for you, tell it this too.** The difference:

| | ACP | Command |
| --- | --- | --- |
| After "Send back" | Goes on in its session and remembers what it did | Starts over with the whole task |
| Steps while it works | Shown | Only the final output |
| Model | Chosen on the card | Fixed in the command |
| Usage | What the protocol reports | None |

To change an agent from a command to ACP, add it as a new one with a new ID, then take the old one off the canvas.

## WorkBuddy

WorkBuddy by Tencent has a command line called CodeBuddy Code (`codebuddy`), and BrainSwat uses it to carry out tasks. It cannot be the orchestrator yet. So far this was tried with version 2.191.6 on Linux against a stand-in for the model service, not with a real account, and not on Windows or macOS, so start with a small task.

- **Install.** Click "Add" on the canvas, then "Install" beside WorkBuddy. This runs `npm install -g @tencent-ai/codebuddy-code`, about 420 MB. It needs Node.js 18.20.8 or later; if the computer has none, [BrainSwat brings its own](#nodejs). A copy installed with the vendor's own script works too and needs no Node.js; update that one the way you installed it.
- **The desktop app alone is not enough.** The command line inside it cannot take tasks. When BrainSwat finds the desktop app it says so and offers to install the command line as well.
- **Sign in.** Click "Sign in" on its card; a terminal window opens. The first time it asks whether to trust its folder, an empty one made by BrainSwat. Then choose a site (China, international or an enterprise domain) and sign in on the page that opens; the card updates by itself. If it works on another computer, run `codebuddy` there in an empty folder. An API key needs no sign-in: put `CODEBUDDY_API_KEY` into `env` in `~/.codebuddy/settings.json`, and for the China edition also `CODEBUDDY_INTERNET_ENVIRONMENT` with the value `internal`.
- **Cost.** Tasks use the credits of your WorkBuddy account, and models differ in how many they take. It does not report how many are left, so the card shows only the tokens its tasks used. When the credits are used up, tasks stop and wait for you.
- **Model and effort.** The card lists the models it offers and the effort levels of the chosen one.
- **Permissions.** It asks before each write, command and network access, and BrainSwat answers from the task's permission and scope. At "Read only" it has tools for looking and searching only, and MCP servers you set up for it are left out. This was measured on Linux; on other systems you are asked the first time. At the other levels its commands run without a sandbox: they may write outside the project and reach the network, so you are asked the first time it is to change code.
- **What leaves the computer.** Your task and the code it reads go to the service of the chosen model.
- **Not possible.** A session continues only in the directory it started in, so a retry starts over with the whole task. Agents that it starts for itself during a task use credits too, but are left out of the usage shown.

## Node.js

WorkBuddy and DeepSeek Harness run on Node.js. If the computer has one that fits, they use yours and are installed into your npm folder, as if you had run `npm install -g` yourself.

If it has none, or one that is too old, "Install" gets them one that only BrainSwat uses:

- **Where it comes from.** nodejs.org, about 35 MB, checked against the SHA-256 checksum published there; a file that does not match is not used. It is the newest long-term release of Node.js 24, and a later "Install" or "Update" also brings a newer one.
- **Where it is.** On the computer the agent runs on, in BrainSwat's own folder: `%LOCALAPPDATA%\BrainSwat\app\data\local_worker\tools\node` with the Windows installer, `local_worker/tools/node` in the data directory when installed from the command line, and `tools/node` in the Worker's directory on a computer that joined. The agents installed with it are there too.
- **Whom it affects.** Only these agents see it. It needs no administrator rights and changes neither the computer's PATH nor your own Node.js and npm folders. So `codebuddy` and `dsh` are not commands in your own terminal; where BrainSwat asks you to sign in there, it shows the whole command.
- **Commands an agent runs.** A project's commands use the computer's Node.js first and this one only if there is none. Checks use only the computer's: if your project's tests need Node.js, install it yourself.
- **When it cannot be had.** If nodejs.org cannot be reached, or has no version for the system (Alpine Linux, for example), BrainSwat says why. Install Node.js yourself then, and restart BrainSwat. The proxy set in Windows or macOS is used, and so is `HTTPS_PROXY`.
- **Removing it.** Uninstalling BrainSwat from the Windows installer deletes it and the agents installed with it, whether you keep your data or not. When installed from the command line, stop BrainSwat and delete the folder named above.

## DeepSeek Harness

DeepSeek Harness (`dsh`) does not need ACP: BrainSwat runs it directly, like Codex. It can carry out tasks and be the orchestrator. So far it was tried with version 0.3.0-rc.4 on Linux, with a few small tasks on a real account, so start with a small task.

- **Install.** Click "Install" in BrainSwat, or run `npm install -g @deepseek-ai/dsh` yourself. It needs Node.js 24.22.3 or a later 24, or 26.13.1 or later; if the computer has none, [BrainSwat brings its own](#nodejs).
- **Sign in.** Click "Sign in" on its card, then sign in to DeepSeek or add an API key on the page that opens. If it works on another computer, run `dsh web` there. `DEEPSEEK_API_KEY` in the environment of BrainSwat works too. Every use is paid for on your DeepSeek account.
- **Balance.** Where other agents show a quota ring, its card shows the balance of the account. Open the card for the amount in each currency and the time it was read, or to read it again. Below 10 CNY (or 1.50 USD) it changes colour: roughly enough for a few more tasks, which is an estimate. When nothing is left it gets no new tasks. After a top-up the new balance is read within a few minutes and it goes on by itself; if not, press "Resume". The harness asks DeepSeek itself, without calling a model and at no cost, so its sign-in and key stay with it. If you gave it another service address (`DEEPSEEK_BASE_URL`), BrainSwat asks for no balance and shows none. The amount is shown on screen only: the orchestrator learns whether the balance is ok, low or empty, and a problem report leaves it out. Claude Code pointed straight at DeepSeek's own address shows its balance too: BrainSwat asks `api.deepseek.com`, and no other host, with the key from its settings.
- **Model and effort.** The card offers `deepseek-flash` and `deepseek-v4-pro`; you can type another name. The effort levels are off, low, high and max.
- **Sandbox.** It limits where commands write, not the network. If BrainSwat reports that it has no working sandbox on a Linux computer, install `bubblewrap`.
- **What leaves the computer.** Your task and the code it reads go to DeepSeek. The harness can also upload whole session logs; BrainSwat switches that off in every run it starts, without changing your own settings.
- **Not possible.** A session cannot be continued in a terminal. The usage shown leaves out agents that the harness starts for itself during a task.

An agent you added earlier as `dsh --profile acp` keeps working. To change over, add the new one and take the old one off the canvas.

## Limits

- **No sandbox.** An ACP agent reads and writes the disk with its own tools, so its isolation depends on its own settings. BrainSwat answers its permission requests from the task's scope and shows you when files outside it were changed. This is a guard, not isolation.
- **The task's code goes to the model service the agent is configured with**, so an ACP agent that was found takes no work until you add it.
- When quota runs out, a read-only task such as a review is never passed on to an ACP agent by itself. You can still give it one.
- **Effort depends on the model.** The card lists only the levels the chosen model offers and reads them again when you change the model; a model without levels shows no choice. "Default" leaves it to the agent's own configuration, for example `reasoningEffort` under a model's `options` in OpenCode. If a level turns out to be unavailable, the task runs with the default and its progress says so.
- There is no quota data. Usage is what the protocol reports, and empty when the agent reports none.
- To troubleshoot, set `MA_ACP_RECORD=1` on the Worker: each session's raw protocol traffic is written to the Worker's local folder. The fields of an entry in the settings file are in [Commands and options](../reference/cli.md#other-acp-agents).
