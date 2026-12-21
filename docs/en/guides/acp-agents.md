# Connect an ACP agent

An agent that speaks the [Agent Client Protocol](https://agentclientprotocol.com) (ACP) works as an executor through ACP, with no command template to write.

**If an agent supports ACP, connect it through ACP, not through a custom command template.** When you let an agent set up BrainSwat for you, tell it this too. The difference:

| | ACP | Custom command template |
| --- | --- | --- |
| Rework | Continues the previous session, so the agent remembers what it did | Starts over each round with the whole task |
| Steps while it works | Shown in Studio | Not shown, only the final output |
| Model | Chosen on the card | Fixed in the command |
| Usage | Tokens and cost the protocol reports | None |

## Known ACP agents

| Agent | Launch command | Status |
| --- | --- | --- |
| OpenCode | `opencode acp` | Verified. Listed automatically when `opencode` is on the `PATH`; one click enables it |
| DeepSeek Harness (dsh) | `dsh --profile acp` | Listed automatically when `@deepseek-ai/dsh`, installed with npm, is on the `PATH`; one click enables it. Not yet run end to end, so try a small task as in step 4 below |
| Cursor (Agent CLI) | `cursor-agent acp` | Listed automatically when `cursor-agent` from Cursor's installer is on the `PATH`. It used to be found as a command template, which did not work on Windows |
| Grok Build (xAI) | `grok agent stdio` | Listed automatically when the official `grok` is on the `PATH`. The community grok-cli, also called `grok`, is not listed; if the official one is not listed either, add it by hand as below |
| WorkBuddy (CodeBuddy Code) | `codebuddy --acp` | Listed automatically when `@tencent-ai/codebuddy-code`, installed with npm, is on the `PATH`. The copy inside the WorkBuddy desktop app does not serve ACP |
| Other agents | The ACP launch command from their docs | Add them by hand as below |

Apart from OpenCode, none of these has run end to end in BrainSwat yet, so try a small task as in step 4 below after enabling one. Each signs in and bills through its own CLI; BrainSwat neither needs nor stores their keys:

- **DeepSeek Harness**: its own docs only show `pnpm dsh --profile acp`, run from its source folder; with `@deepseek-ai/dsh` installed globally from npm the command is usually `dsh --profile acp`. Billed per use on a DeepSeek API key.
- **Cursor**: sign in first with `cursor-agent login`.
- **Grok Build**: sign in first with `grok login`. BrainSwat does not pass `--always-approve`, so it answers Grok's permission requests from the task's scope.
- **WorkBuddy**: set `CODEBUDDY_API_KEY` where the Worker runs, and for the China edition also `CODEBUDDY_INTERNET_ENVIRONMENT=internal`. It offers no model choice and uses its own default; do not turn on its multitask mode.

## Add one

For an agent listed automatically, click "+ Enable" in "Node Hub → Agents" and continue at step 3. Add any other as below.

1. **Try the launch command in a terminal first.** On that machine, as the user who runs the Worker, run the launch command (for example `dsh --profile acp`). It should print nothing and wait for input; press Ctrl+C to quit. If the command is not found, use its full path. Studio splits the command on spaces and ignores quotes, so the path must not contain any.
2. **Add it in Studio.** Open "Node Hub → Agents", select the machine, open "Add Other CLI (Advanced)" and fill in:
   - **Agent ID**: a new one, for example `local-dsh-1`;
   - **Binary name**: for example `dsh`;
   - **Command template**: the launch command, for example `dsh --profile acp`, with no placeholders such as `{prompt_file}`;
   - tick "This command starts an ACP agent" and click "Add to …".

   The agent's card appears on the canvas. If there is no such box, [upgrade](upgrade-and-backup.md) first.
3. **Connect it.** Connect the card to the project and the Brain to the card, like any executor. The connections take effect when they are saved; there is nothing else to click.
4. **Try a small task.** Dispatch a task that changes a file or two. Check that it finishes, that rework continues the same session, and that the card shows the right model.

## Switch from a custom command template to ACP

1. Add the ACP executor as above (enable DeepSeek Harness if it is listed), **with a new Agent ID**. Do not change the type of the old ID: its card still describes a custom CLI, and Studio refuses and asks for another ID.
2. Give the new card the same connections as the old one on the canvas.
3. Once the new one has passed a test, click "Remove" on the old executor in "Node Hub → Agents" and delete its card from the canvas. You can also keep both for a few days to compare.

## Limits

- **No sandbox.** An ACP agent reads and writes the disk with its own tools, so its isolation depends on its own settings. BrainSwat answers its permission requests from the task's scope, and acceptance checks that the changes in the worktree stay in scope. This is a guard, not isolation.
- **The task's code goes to the model service the agent is configured with**, so ACP agents found automatically are off until you turn them on.
- Rerouting on exhausted quota never moves a read-only task (review, research) to an ACP executor; one dispatched to it directly runs as usual.
- The effort setting on the card does not apply to ACP executors.
- There is no account or quota data. Usage is what the protocol reports, and empty when the agent reports none.
- To troubleshoot, set `MA_ACP_RECORD=1` on the Worker: each session's raw protocol traffic is written to the Worker's local folder. The fields of an executor entry are in [Commands and options](../reference/cli.md#other-acp-agents).
