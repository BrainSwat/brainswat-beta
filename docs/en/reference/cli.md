# Commands and options

English · [中文](../../zh/reference/cli.md)

Every command lists all its options with `--help`.

| Command | What it does |
| --- | --- |
| `bswat demo` | Runs the whole loop with the mock executor in a temporary directory, without signing in; `--keep` keeps the directory |
| `bswat serve` | Starts the server in this terminal |
| `bswat service install` | Runs it in the background with the same options as `bswat serve`; there are also `status`, `restart` and `uninstall`, see [Running in the background](../guides/upgrade-and-backup.md#running-in-the-background) |
| `bswat login` | Prints the link and the token that sign a browser in to Studio. It finds a server installed with `bswat service install`; for one started by hand, add the `--data-dir` and `--port` it uses |
| `bswat diagnostics --data-dir <directory>` | Creates the diagnostics file |
| `bswat-worker` | Starts a Worker on another machine; the first time, use the pairing command Studio gives you |
| `bswat-doctor check` | Checks that this machine's Tailscale settings keep its normal network untouched (no exit node, no DNS takeover, no subnet routes); `gen-acl` writes Tailscale access rules |
| `bswat-mcp` | The MCP server a Brain uses, started by the Brain's CLI; activating a Brain writes its configuration, so you do not run it yourself |
| `bswat-broker` | Starts only the Broker, without Studio and the built-in Worker; normally use `bswat serve` |

## Common `bswat serve` options

| Option | Meaning |
| --- | --- |
| `--data-dir` | Where the database, bare repositories and workspaces live |
| `--port` | Port, 8443 by default |
| `--no-mock` | Do not load the built-in mock executor |
| `--network-mode` | `local` (default), `lan`, `tailscale` or `public_https` |
| `--host`, `--public-url` | Bind address; the externally reachable URL other nodes use when pairing |
| `--no-local-worker` | Do not start the built-in Worker (for a Broker machine that runs no tasks) |
| `--demo` | Register the example project shipped in the package if no project exists (the canvas stays blank) |

## Other ACP agents

An ACP agent is an executor of type `acp` with the command that starts it. If `opencode` is on the Worker's `PATH`, Studio's node window lists "OpenCode (ACP)" and one click enables it; DeepSeek Harness, Cursor, Grok Build and WorkBuddy are listed the same way, see [Connect an ACP agent](../guides/acp-agents.md#known-acp-agents). For another agent, open "Add Other CLI (Advanced)" there, enter its launch command and tick the ACP box; step by step in [Connect an ACP agent](../guides/acp-agents.md). The stored executor entry looks like this:

```json
{
  "agent_id": "local-opencode-1",
  "executor_type": "acp",
  "command": ["opencode", "acp"],
  "model_hint": "opencode/big-pickle"
}
```

`model_hint` is optional: it is applied through the session's model option when the agent offers one, otherwise the agent runs its own default. Two things differ from the built-in executors. An ACP agent reads and writes the disk with its own tools, so how far it is isolated depends on the agent's own settings; BrainSwat answers the permission requests an agent sends from the task's scope, and acceptance still checks that the changes in the worktree stay inside that scope. The task's code goes to whatever model service the agent is set up with (OpenCode's free models come from third parties), so a discovered ACP agent is listed but off until you enable it. And usage is what the protocol reports (tokens and cost per round), with no account or quota data. Setting `MA_ACP_RECORD=1` on the Worker writes each session's raw protocol traffic under the Worker's local directory for debugging.
