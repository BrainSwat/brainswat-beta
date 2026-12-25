# Add another computer

English · [中文](../../zh/guides/add-a-machine.md)

Agents on another computer can join your team. There are two ways:

| Your case | Use |
| --- | --- |
| Both are your own computers, with BrainSwat on each | [Pair them over Tailscale](#pair-them-over-tailscale): a few clicks, no commands |
| The other one only does the work, or Tailscale is not possible | [Join with a command](#1-make-the-server-reachable) |

## Pair them over Tailscale

[Tailscale](https://tailscale.com) is a free program that links your own computers, also when they are on different networks. Once two are paired, a task on one can be done by the agents of the other.

**A pairing has one direction.** The computer on which you press "Join" helps; the one it joins hands out the work. Projects, conversations and canvases stay on that one. To have both help each other, press "Join" on the other side as well.

**1. Do this once on both computers:** open "Connections" → "Tailscale".

- Without Tailscale, on Windows, press "Download and switch on". It downloads Tailscale, checks its signature and installs it; Windows asks for administrator rights once. On Linux and macOS, follow the page.
- Press "Sign in" and sign in on the page that opens. **Use the same Tailscale account on every computer**; a computer of another account cannot join.
- If Tailscale is installed and signed in already, just press "Switch on". Your Tailscale settings stay as they are.

If it says on Windows that the firewall keeps other computers out, press "Let other computers join". This lets in BrainSwat only, and only from computers in your Tailscale network.

**2. On the computer that will help,** find the other one under "Your other computers" and press "Join". A six-digit number appears.

**3. On the computer that hands out the work,** a request appears. Check that both show the same number, then press "Approve". A request is valid for 5 minutes.

**Join only your own computers.** The one you join can run commands on this computer and uses the quota of the agents here. Once you approve a computer, the project's code is sent to it.

After that:

- **Hand out work:** press "Add" on the canvas; the agents of that computer are in the list.
- **Let one of them plan:** Claude Code or Codex on that computer can also be the orchestrator. Switch on "Orchestrates too" in its card. Antigravity and Cursor can work for another computer but not plan for it. While the orchestrator's computer is offline, tasks already handed out go on, and planning and review wait for it. If you do not want to wait, choose an agent on this computer instead.
- **See how it stands:** "Connections" on both sides shows whether the other one is online, what it works on and whether the versions match. After sleep, a restart or a change of network it reconnects by itself. When that computer quits normally it shows as offline at once; after sudden sleep or a power cut that takes about a minute and a half.
- **Quota and work at the same time:** that computer's own tasks and the ones it does for you together stay within the limit set there for each agent.
- **Install, sign in, update:** agents and BrainSwat are installed, signed in and updated on that computer itself.
- **Part them:** "Leave" on the helping computer finishes the work in hand first. "Remove this computer" under "Computers" on the other one ends it at once. Either works while the other is offline; it learns of it when it is back.

"Switch off" only pauses: every pairing is kept, and Tailscale itself is not touched.

The rest of this page is about joining with a command. A small program there, the **Worker**, connects to the computer BrainSwat runs on (the server) and gets the code from it, so there is nothing to clone. BrainSwat from the Windows installer cannot be such a server: it answers only its own computer and the pairing above. Use a server [installed from the command line](../quickstart.md#1-install).

## 1. Make the server reachable

By default the server answers only its own computer. Choose the row that fits:

| The other computer | How to start the server |
| --- | --- |
| The Windows side of this computer, with the server in WSL | No change; the address is `http://127.0.0.1:8443` |
| Somewhere else, with Tailscale on both (recommended) | `--network-mode tailscale` |
| On the same local network | `--network-mode lan` |

For the last two, install the service again with the server's own address:

```bash
bswat service install --port 8443 --data-dir ~/ma-data --network-mode tailscale --host <server IP> --public-url http://<server IP>:8443
```

The page now has a new address and asks you to sign in: run `bswat login` on the server's computer and open the link it prints. For signing in on a phone and signing out, see [Use it from your phone or from elsewhere](remote-access.md#sign-in). **Whoever has the link or the token can run commands on your computers, so do not share them.**

**With Tailscale:**

- If the server runs in WSL, install Tailscale inside WSL. With Tailscale only on Windows, other computers cannot reach WSL.
- Use no exit node on either side and start Tailscale with these options. The Worker checks this and refuses to start otherwise:

  ```bash
  tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false
  ```

"Computers" → "Check the network" says whether other computers can reach this one, and what to do if not.

Never open the port to the public internet. If neither way is possible, see [Behind an HTTPS reverse proxy](remote-access.md#behind-an-https-reverse-proxy).

## 2. Install on the other computer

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

Also install the agents it should use, or do that later from the workbench.

## 3. Join

1. On the server, open "Computers" and click "Create the join command" under "Add a computer". The address you opened the page at goes into the command, so open it at the address from step 1.
2. "Copy" it and run it on the other computer. It works once, within 10 minutes. The page hides the code in it; **keep the command out of screenshots.**
3. "Computers" then says "The new computer has joined." Leave the terminal window on the other computer open: the Worker stops when you close it. From then on, `bswat-worker` starts it.

With the server in WSL and unchanged (the first row above), "Computers" does not offer the command. Create it in the classic view: "Settings" at the bottom left → "Classic view" → "Build" → "+ Connect a Machine", with `http://127.0.0.1:8443` as the "External Broker URL".

"Computers" shows the agents of each computer. "Install" and "Update" work from here. Signing in does not: run the command shown there on that computer, as the user who runs the Worker.

If something about the computer stands in the way, for example a folder where files cannot be replaced, it is written under its name. Click "Check again" after you have changed something.

## 4. Give it work

Click "Add" at the top left of the canvas. The agents on all connected computers are listed, with the computer's name; one click puts one on the canvas and connects it. Then the orchestrator can hand it tasks, and so can you.

The checks of a task run on the agent's computer. On Windows, the project's tests must work there too. Plain `python` already points at the right interpreter; do not write a full path.

## Open a project from that computer

If the code is on the other computer, choose that computer beside "Here or a Git address" when you open a project, enter the full path and click "Look at the folder". It shows what will come along before you click "Open project".

- A git repository comes with the commit it has checked out, without uncommitted changes. A plain folder becomes one snapshot, minus what its `.gitignore` excludes. The folder itself is not changed.
- "Deliver" takes the work back there. In a git repository it only updates the branch `agent/integration`. **In a plain folder it overwrites the files that belong to the project**; other files are left alone.
- Only folders under the user's home can be opened, up to 20,000 files and 256 MB. To change that, create `import.json` in the Worker's directory on that computer (`C:\ma\` on Windows, `~/.ma/` elsewhere). No restart is needed. `roots` replaces the default, so list your home folder too if you still want it:

  ```json
  {"roots": ["C:\\me", "D:\\work"], "max_files": 50000, "max_bytes": 536870912}
  ```

## When it does not connect

| What you see | What to do |
| --- | --- |
| Pairing: the other computer does not appear | Open BrainSwat there, switch on Tailscale under "Connections" and check that it is the same account. Then press "Look again" |
| Pairing: it says userspace networking, and cannot be switched on | That mode hides which computer a connection comes from. Remove `--tun=userspace-networking` from `tailscaled` and start it again. A container without `/dev/net/tun` cannot be paired |
| Pairing: the ports are in use | It uses one of 47610 to 47613. Close the program that holds them |
| The join command is refused | It has expired or was used; create another |
| The Worker says the Split-Tunnel check failed | Run `tailscale up` again with the options from step 1 |
| The Worker cannot reach the server | Run `tailscale status` on both sides and check that both are online |
| The page answers 502 on a company network | The system proxy intercepts Tailscale addresses. Add `100.*` to the exceptions under Windows Settings → Network & internet → Proxy |
| Windows reports that a path is too long | Run the `git config` line from step 2 |
| Two agents have the same name | Click "Rename" in the classic view, under "Node Hub". Agents with the same name compete for the same tasks |

"Remove this computer" under "Computers" ends its membership. Its files stay.
