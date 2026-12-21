# Add another machine

English · [中文](../../zh/guides/add-a-machine.md)

The other machine runs a **Worker** that connects to your server, and its agents join the team. The server hands out the code, so there is nothing to clone there.

## 1. Make the server reachable

By default the server answers only its own machine. Choose the row that fits:

| The other machine | How to start the server |
| --- | --- |
| The Windows side of this computer, with the server in WSL | No change; the address is `http://127.0.0.1:8443` |
| Somewhere else, with Tailscale on both (recommended) | `--network-mode tailscale` |
| On the same local network | `--network-mode lan` |

For the last two, install the service again with the server's own address:

```bash
bswat service install --port 8443 --data-dir ~/ma-data \
  --network-mode tailscale --host <server IP> --public-url http://<server IP>:8443
```

Studio now asks you to sign in. On the server's computer, run `bswat login`: it prints a sign-in link and the operator token. Open the link, or enter the token on the sign-in page, and that browser stays signed in for 30 days. For a phone, click "Log in on phone" on a computer that is signed in and scan the code. **Whoever has this token can run commands on your machines, so do not share it.**

**With Tailscale:**

- If the server runs in WSL, install Tailscale inside WSL. With Tailscale only on Windows, other machines cannot reach WSL.
- Use no exit node on either side and start Tailscale with these options. The Worker checks this and refuses to start otherwise:

  ```bash
  tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false
  ```

Never open the port to the public internet.

## 2. Install on that machine

**Linux or WSL:**

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

**Windows:** install [Git for Windows](https://git-scm.com/download/win) first, then run this in PowerShell. It needs no administrator rights:

```powershell
git config --global core.longpaths true
irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
```

Then open a new PowerShell window. BrainSwat and its own Python go into `C:\bswat` instead of your user folder, because Codex on Windows runs commands as a separate sandbox account that cannot read your user folder.

> The Windows install script has not been tried on a fresh machine yet. Please [report](troubleshooting.md#report-a-problem) what goes wrong.

## 3. Pair

1. In Studio's Build mode, click "+ Connect a Machine" on the left. Enter the address from step 1 as the "External Broker URL" and click "Generate One-Time Pair Command".
2. Copy the command and run it on that machine. The pairing code works once, within 10 minutes. **Keep it out of screenshots and shared screens.**
3. Leave that window open: the Worker stops when you close it. From then on, `bswat-worker` starts it.

CLIs already installed on the machine are enabled automatically. To install others, choose the machine under "Node Hub → Agents". Sign in on that machine, with your own account. Other agents that support ACP, such as DeepSeek Harness, are added as in [Connect an ACP agent](acp-agents.md), not with a custom command template.

Before the first task, open "Node Hub → Diagnostics", choose the machine, and run "Ping" or "Probe Env". The `worktree_rewrite` check rewrites and replaces an existing file in the directory where task worktrees are placed: some shared or mounted paths let a new file be created but not an existing one changed. If it fails, move the Worker's work directory to a local disk. A CLI added with a custom command template shows as ready as soon as its program is found; whether its credentials work cannot be checked, so run it once in a terminal on that machine after adding it.

## 4. Give it work

Place the new agent's card on the canvas, connect it to the project, and connect the Brain to it. Then pick it when you dispatch.

On Windows, checks run on Windows, so the project's tests must work there too. Plain `python` already points at the right interpreter; do not write a full path.

## Import a project from that machine

If the code is on that machine, create the project by importing from a directory on a node. Enter the full path, click "Preview" to see what will be imported, and then create it.

- A git repository is imported at the commit it has checked out, without uncommitted changes. A plain folder becomes one snapshot, minus what its `.gitignore` excludes. The original directory is never changed by an import.
- When the work is done, "Deliver ↑" on the project card writes it back. In a git repository it only updates the `agent/integration` branch. **In a plain folder it overwrites the files that belong to the project**, after asking you; other files are left alone.
- By default only directories under the user's home can be imported, up to 20,000 files and 256 MB. To change that, create `import.json` in the Worker's directory on that machine (`C:\ma\` on Windows, `~/.ma/` elsewhere). No restart is needed. `roots` replaces the default, so list your home directory too if you still want it:

  ```json
  {"roots": ["C:\\me", "D:\\work"], "max_files": 50000, "max_bytes": 536870912}
  ```

## When it does not connect

| Symptom | What to do |
| --- | --- |
| The pairing code is not valid | It has expired or was used; generate another |
| The Worker says the Split-Tunnel check failed | Run `tailscale up` again with the options from step 1 |
| The Worker cannot reach the server | Run `tailscale status` on both sides and check that both are online |
| Studio answers 502 on a company network | The system proxy intercepts Tailscale addresses. Add `100.*` to the exceptions under Windows Settings → Network & internet → Proxy |
| Windows reports that a path is too long | Run the `git config` line from step 2 |
| An agent has the same name as one on another node | Click "Rename" in the Node Hub. Agents with the same name compete for the same tasks |
