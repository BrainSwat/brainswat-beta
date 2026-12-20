# Changelog

What each release changes for people who use BrainSwat. Versions follow [PEP 440](https://peps.python.org/pep-0440/): `b` marks a beta.

## 0.5.0b3

Files open in Studio, and the conversation page works properly on a phone.

**New**

- Look at files in Studio: pictures, PDFs, Markdown, web pages, audio and video open from a run's card, from a task's changes and from the new project file browser. Changed pictures are shown side by side, and any file can be downloaded before and after. Web pages open in an isolated frame, without a network unless you allow it.
- Word, Excel and PowerPoint files open too, once you install the Office document preview on the Integrations page. It needs no administrator password, and files are converted on your machine.
- Task and file names in the Brain's replies and in the conversation's cards open the task or the file.
- A calmer conversation page and task panel: the changes come first, the timeline is folded away, and common actions are icons. On a phone, Back closes one screen at a time instead of leaving Studio, and the review buttons stay at the bottom. The canvas can be moved with one finger and zoomed with two, and tapping a card opens its settings, such as the model and its effort.

**Fixed**

- When the Brain has stopped (a used-up limit, for example), the conversation says so, gives the reason and has a button to start it again. It used to show the Brain as online and keep waiting. Choosing another model for a stopped Brain makes it try once more by itself.

## 0.5.0b2

The first public beta.

**New**

- One command installs or updates BrainSwat, with its own Python (`install.sh`, and `install.ps1` for a Windows Worker).
- `bswat service install` keeps the server running in the background on Linux and WSL.
- "Report a problem" in Studio and `bswat diagnostics` create a file to attach to a report. Nothing is sent by itself.
- The database and the canvas configuration are copied before a new version opens it for the first time.
- Opening Studio from another device shows a sign-in page, and `bswat login` prints the link and the token for it. If a sign-in ends while you work, Studio asks for the token without leaving the page.
- Agents' instructions have their own page, with the exact text each agent receives.
- Cards show an agent's remaining quota and model, who is using an environment, and how many commits wait to be delivered. The settings changed most often are on the panel's first screen.

**Fixed**

- The server's access log no longer records the token of a Studio sign-in link. If you shared a log from an earlier version, delete `secrets/dashboard_token` and restart.
- Pairing the Windows side of the computer that runs the server in WSL no longer replaces the server's own machine: both have the same host name, so the new one is now called `<name>-windows`.
- The buttons that install or update an agent's CLI and upgrade a Worker work in the default local mode. They asked for a token that local mode never gives you.
- `bswat service install --host <address>` no longer reports a failure after the server has started.
- On Windows, Codex can run the checks itself: the files the installer puts in `C:\bswat` are now readable by its sandbox.
- Antigravity's remaining quota is shown before you choose a model.
- A hosted Brain on another machine, or on Windows with the server in WSL, now gets the code it reviews from its Worker. If it cannot read the code (an AGY Brain cannot yet), it no longer merges the change; it comes to you.
- A hosted Claude Code Brain can search the web while planning.
- Installing Codex from Studio uses OpenAI's own installer and no longer needs Node.js. A CLI installed from Studio is found without restarting the Worker.
- Stopping or restarting the server no longer hangs while a Brain is waiting for events.

**Known limits**

- macOS has not been tested. On Windows, run the server inside WSL; only the Worker runs on Windows itself.
- On Windows, Codex and Antigravity have been tried on a fresh machine. Claude Code has not. A console window may appear while Antigravity works.
- An Antigravity Brain cannot read the code it should review yet, so it passes every change to you. Use Codex or Claude Code as the Brain.
- A worktree separates changes, it is not a sandbox. See [SECURITY.md](SECURITY.md).
- Guides for remote access, environments and scheduled runs are still to come.
