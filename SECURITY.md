# Security

## Report a problem privately

Use [a private security report](https://github.com/BrainSwat/brainswat-beta/security/advisories/new) on GitHub, not a public issue. Say which version you run (`bswat --version`), what an attacker needs, and what they gain. Only the latest release gets fixes during the beta.

## What BrainSwat does and does not protect

BrainSwat runs coding agents and your project's test commands **on your machines, with your user's permissions**.

| It does | It does not |
| --- | --- |
| Keep automated work off `main`: the server refuses those writes | Isolate an agent from your machine. A git worktree separates changes, it is not a sandbox |
| Accept a task only on exit codes the Worker observed itself | Make an untrusted repository safe: its tests and install commands run as you |
| Answer only this machine by default, and need a token in every other network mode | Encrypt traffic itself. Use Tailscale or an HTTPS reverse proxy, never a bare public port |
| Keep tokens out of the database, tasks and logs | Control what an agent CLI sends to its own vendor. Their terms and your plan's quota apply |

- **"Inspect only" on an environment is best effort.** It blocks commands that look like writes and can be bypassed. For a machine that matters, give BrainSwat an account that is read-only there.
- **In `local` mode every program on this computer can use Studio without a token.** On WSL that includes programs on the Windows side. If other people use the computer, run another network mode.
- **Use a test repository first**, and keep a copy of anything you cannot lose.
