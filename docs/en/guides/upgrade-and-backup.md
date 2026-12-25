# Upgrades, backups and running in the background

English · [中文](../../zh/guides/upgrade-and-backup.md)

This page is about BrainSwat installed from the command line. The Windows program updates itself: see [BrainSwat for Windows](windows-app.md#update).

## From 0.5 to 0.6

You upgrade as always, and your projects, conversations, tasks and agents are all there afterwards. The data directory is the same (`~/ma-data` if you followed the quick start). What is different:

- **Another start page.** The same address now opens the [workbench](workbench.md). The interface you know is still there and shows the same data: "Settings" at the bottom left → "Classic view", or `/index.html` after the address. A few things are only there; each guide says so.
- **Another name.** The workbench calls the Brain the **orchestrator**. The classic view and the command line still say Brain.
- **A question before the first task of an agent.** Agents now have [permission levels](permissions.md). If an agent cannot be held to its level on its computer, you are asked once. Claude Code needs `bubblewrap` and `socat` for it on Linux and WSL.
- **Other computers** should be [upgraded too](#workers-on-other-machines). Until then their tasks run without permission levels.
- **The Windows program is a separate BrainSwat** with its own, empty data. To keep what you have, upgrade from the command line as below.

You can [go back](#go-back-to-the-version-before), but what you did after the upgrade is then missing in BrainSwat. If that would hurt, make a [full backup](#backups) first.

## Upgrade

1. Wait for running tasks to finish. Restarting BrainSwat interrupts them.
2. Run the install command again. It installs the latest version:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
   ```

   On Windows, in PowerShell:

   ```powershell
   irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
   ```

3. Restart BrainSwat with `bswat service restart`. On Windows the script has done this already. If you started it with `bswat serve`, press Ctrl+C and start it again.

Your data stays where it is. The [CHANGELOG](../../../CHANGELOG.md) says what each version changed.

### Workers on other machines

Another computer runs a Worker, which can be upgraded from the workbench:

1. Download the `.whl` of the version your server runs from the [Releases page](https://github.com/BrainSwat/brainswat-beta/releases) and put it into `releases/` in the server's data directory.
2. Open "Computers" and click "Upgrade to <version>" beside that computer while it has no work. If the new version does not start, it goes back to the old one.

If it says that the version there is too old, or the new version changed its dependencies, close the Worker on that computer and run the install command there.

## Backups

**Automatic:** at its first start, a new version copies the database and the canvases to `backups/` in the data directory. The last three copies are kept. Your projects' code is not in them.

**Everything:** stop BrainSwat (`bswat service stop`; in 0.5, `systemctl --user stop bswat`) and copy the whole data directory. It contains `secrets/` with tokens, so keep the copy where only you can read it.

### Go back to the version before

1. Stop BrainSwat with `bswat service stop`, or Ctrl+C if you started it with `bswat serve`.
2. In the data directory, move `broker.db-wal` and `broker.db-shm` away if they are there.
3. Copy `broker.db` and `studio_state.json` from the newest folder in `backups/` over the ones in the data directory. Its name ends with the version it came from.
4. Install the old version:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | BSWAT_VERSION=<old version> bash
   ```

   On Windows, in PowerShell:

   ```powershell
   $env:BSWAT_VERSION = '<old version>'
   irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
   ```

5. Start it with `bswat service restart`, or as you did before.

What you delivered stays in your repositories and folders.

## Running in the background

| Command | What it does |
| --- | --- |
| `bswat service install` | Installs and starts the background service with any `bswat serve` option; run it again to change options |
| `bswat service status` | Shows whether it is running |
| `bswat service stop`, `start`, `restart` | Stops it, starts it or does both; a stopped server starts again when you sign in |
| `bswat service uninstall` | Stops and removes it; the data directory stays |

- **Linux and WSL:** it is a systemd user service and needs no root. It does not replace another service of the same name; choose one with `--name`.
- **Windows:** it is a hidden process that starts when you sign in to Windows, not before, and needs no administrator rights. If the server fails, it is started again. `BrainSwat (bswat)` in Task Manager's startup apps switches the automatic start off.
- **WSL:** after a Windows restart, open WSL once so that the service starts.
- On Linux and WSL, installing records the current PATH, which is how background agents find their CLIs. If a CLI you installed later is not found, run `bswat service install` again with the same options.
- The log is `logs/serve.log` in the data directory. On Windows, `logs/service.log` beside it says when the server was started again and why.
