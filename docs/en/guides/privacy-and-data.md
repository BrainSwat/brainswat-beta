# Privacy and data

English · [中文](../../zh/guides/privacy-and-data.md)

BrainSwat has no account of its own and collects nothing: no usage statistics, no crash reports. Your projects and tasks are stored on the computer it runs on. **Your code does leave that computer through the agents:** each one sends code and prompts to its own vendor.

## What is sent, and to whom

**While agents work**

| To | What | When |
| --- | --- | --- |
| The vendor of each agent (OpenAI, Anthropic, Google and so on) | Your messages, the pictures and files you show the orchestrator, the task and the code the agent reads | Whenever it works, plans or answers. It runs under your account, and [that vendor's terms](brain-and-autonomy.md#accounts-and-vendor-terms) apply |
| The provider of OpenCode's free models | The same | Only if you add OpenCode; you are asked first |
| Another provider set in Claude Code, such as DeepSeek | The same. BrainSwat itself also asks it for its list of models, and DeepSeek for your balance, with the key you set there | When it is set up |

An agent, or a command it runs, can reach other addresses too, unless its [permission level](permissions.md) keeps it off the network. What an agent's program reports to its vendor is up to that program.

**When you connect something**

| To | What | When |
| --- | --- | --- |
| GitHub or another Git host | The results you deliver, and the title and text of the pull request | When you open, sync or deliver a project from there, or add a skill from there. Also by itself, if you set the project to open pull requests or a scheduled run to sync first |
| Your other computers | The code and the tasks they work on, and the skills you ticked for their agents | After you [paired or joined them](add-a-machine.md). Each of them can fetch the code of every project here, so add only your own |
| A phone you added | What the page shows: conversations, tasks, changes and files, over your own Tailscale | When you open the page on it |
| Tailscale | Its program talks to Tailscale's own servers | When you use it |
| The chat service for messages to your phone | Project names, titles of tasks and batches, names of agents. Never code, file contents or error texts | When something waits for you, a batch finishes or the orchestrator stops |

**Updates and downloads**

| To | When |
| --- | --- |
| `api.github.com` | The Windows program looks for a new version one minute after it starts and then once a day. BrainSwat installed from the command line does not look |
| `github.com` | You install or update BrainSwat |
| `astral.sh` and Python package sources | You run the install command |
| `nodejs.org`, npm and the agents' own sites | You click "Install" or "Update" for an agent |
| `pkgs.tailscale.com`, or LibreOffice's site and your system's package sources | You install these from the page |

These requests carry nothing about your projects. As with any download, the other side sees your internet address.

The workbench loads nothing from other sites. The exception is the [preview of a web page](preview-files.md#web-pages) that you allow to go online.

## Where it is stored

Everything is in the data directory:

- **From the command line:** the folder you gave with `--data-dir`, in the quick start `~/ma-data`.
- **Windows program:** `%LOCALAPPDATA%\BrainSwat\app\data`.

| In there | What it holds | How long |
| --- | --- | --- |
| `broker.db`, `studio_state.json` | Projects, conversations, tasks, results and what the orchestrator remembers; the canvases | Until you delete the project |
| `attachments` | Pictures and files you added in conversations | Until you delete the project, also after archiving; what you added and did not send is deleted after a day |
| `repos`, `clones`, `artifacts` | BrainSwat's own copy of each project's code, and what the tasks produced | Until you delete the project |
| `skills` | The skills you added | Until you remove them |
| `local_worker` | The agents' work copies | A finished one is removed after about 24 hours; a copy of the repository stays. Pictures and files the orchestrator looked at go after a week without use |
| `local_imports` | Copies of the plain folders you opened | They stay |
| `joined` | Code and tasks of computers this one works for | Until it leaves them |
| `logs` | The server's log, and a record of events by project | They stay |
| `backups` | The database as it was before an update | The last three |
| `secrets` | Tokens, see below | Until you disconnect the service |

The agents also keep their own histories and sign-ins in their own folders. BrainSwat does not manage those.

## Tokens and sign-ins

- Your sign-ins to the agents stay with the agents. BrainSwat does not store them.
- The GitHub login, tokens for Git hosts and the address for phone messages are files in `secrets`. They are not in the database, and the page does not show them again.
- Of a phone you added, the database holds its name, its Tailscale ID, when it was added and last used, and a hash of its credential, never the credential.
- The credentials BrainSwat issues to your other computers are in the database, so they are in its backups too.
- **None of this is encrypted.** The files in `secrets` can be read only by your user account. Treat a copy of the data directory like a password.

## The diagnostics file

"Report a problem" → "Download diagnostics" makes a file on your computer. **It is sent only if you send it.** It holds:

- the versions of BrainSwat, the system, Python and the agents, and whether the agents are ready
- the last 30 failed attempts: task ID, status, exit codes and times
- the end of the server's log

It has no task titles, instructions, code, changes, check output or account details. Known tokens and e-mail addresses are masked. The log can still contain paths, computer names and project IDs, so look through it first.

"Open on GitHub" opens a form there, with your text, the version and the system filled in. What you submit there is public.

## Delete everything

**One project:** archive it, then [delete it](workbench.md#archive-or-delete-a-project). That page says what stays.

**All of BrainSwat:**

1. Deliver what you want to keep. Work that was not delivered is lost.
2. Disconnect GitHub under "Connections". To take back the authorisation as well, use the link to GitHub's settings there.
3. Remove the program:
   - **Windows program:** uninstall it under Settings → Apps and choose to delete your data too.
   - **From the command line:** run `bswat service uninstall` and delete the data directory. Then remove the program itself: `uv tool uninstall brainswat` on Linux, WSL and macOS; on Windows delete the folder `C:\bswat`.
4. If other computers worked for this one: one that was paired deletes its copies when it leaves or notices that it was removed. On one that joined with a command, delete the Worker's folder yourself: `C:\ma\` on Windows, `~/.ma/` elsewhere.

Your own project folders and remote repositories stay. So does what the agents' vendors have received; ask them about it. Copies you made yourself, such as a [full backup](upgrade-and-backup.md#backups), are yours to delete.
