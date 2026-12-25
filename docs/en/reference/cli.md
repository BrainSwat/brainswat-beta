# Commands and options

English · [中文](../../zh/reference/cli.md)

These commands come with the installation from the command line. The Windows program needs none of them. Each lists all its options with `--help`.

| Command | What it does |
| --- | --- |
| `bswat demo` | Runs one task from start to end with a built-in stand-in agent, in a temporary directory and without signing in. `--keep` keeps the directory, `--no-browser` opens no page, `--exit-when-done` stops at the end |
| `bswat serve` | Starts the server in this terminal |
| `bswat service install` | Runs it in the background with the same options as `bswat serve`; there are also `status`, `start`, `stop`, `restart` and `uninstall`, see [Running in the background](../guides/upgrade-and-backup.md#running-in-the-background) |
| `bswat login` | Prints the link and the token that sign a browser in. It finds a server installed with `bswat service install`; for one started by hand, add the `--data-dir` and `--port` it uses |
| `bswat diagnostics --data-dir <directory>` | Creates the [diagnostics file](../guides/troubleshooting.md#report-a-problem) in the current directory; `--out` names another file |
| `bswat-worker` | Starts a Worker on another computer; the first time, use the [command the workbench gives you](../guides/add-a-machine.md#3-join) |
| `bswat-doctor check` | Checks that this computer's Tailscale settings keep its normal network untouched (no exit node, no DNS takeover, no subnet routes); `gen-acl` writes Tailscale access rules, `gen-tls` a certificate authority of your own with a certificate |
| `bswat-mcp` | The MCP server a Brain uses, started by the Brain's CLI; its configuration is written when an agent becomes the orchestrator, so you do not run it yourself |
| `bswat-broker` | Starts only the Broker, without the pages and the built-in Worker; normally use `bswat serve` |

## Common `bswat serve` options

| Option | Meaning |
| --- | --- |
| `--data-dir` | Where the database, bare repositories and workspaces live |
| `--port` | Port, 8443 by default |
| `--no-mock` | Leave out the built-in stand-in agent |
| `--network-mode` | `local` (default), `lan`, `tailscale` or `public_https` |
| `--host`, `--public-url` | Bind address; the address other computers use to join |
| `--no-local-worker` | Do not start the built-in Worker (for a server that runs no tasks) |
| `--demo` | Register the example project shipped in the package if no project exists |
| `--config` | A settings file (`.toml` or `.json`) |
| `--version` | Prints the version |

## Other ACP agents

How to add one is in [Use other agents](../guides/acp-agents.md#add-another-acp-agent). Its entry in the Worker's settings is of type `acp` and holds the command that starts it:

```json
{
  "agent_id": "local-opencode-1",
  "executor_type": "acp",
  "command": ["opencode", "acp"],
  "model_hint": "opencode/big-pickle"
}
```

`model_hint` is optional: it is applied through the session's model option when the agent offers one, otherwise the agent runs its own default. What an ACP agent cannot do is under [Limits](../guides/acp-agents.md#limits).

Setting `MA_ACP_RECORD=1` on the Worker writes each session's raw protocol traffic under the Worker's local directory for debugging.
