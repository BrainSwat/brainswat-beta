# BrainSwat for Windows

English · [中文](../../zh/guides/windows-app.md)

The Windows program is BrainSwat with everything it needs, for one computer. It opens in windows of its own and keeps working in the background when you close them.

To work together with another computer of yours, [pair them over Tailscale](add-a-machine.md#pair-them-over-tailscale) under "Connections". To use it on your phone, see [Open it on your phone](remote-access.md#open-it-on-your-phone). A browser on another computer cannot open it: for that, [install BrainSwat from the command line](../quickstart.md#1-install) instead.

**It is new.** Antigravity and OpenCode have completed tasks with BrainSwat running directly on Windows; Codex and Claude Code have not yet. The program was tried on Windows 10, not on Windows 11.

## Install

You need Windows 10 or 11, 64-bit. Python, Git and administrator rights are not needed. If you have Git 2.25 or later, BrainSwat uses yours.

1. Download `BrainSwat-<version>-setup.exe` from the [Releases page](https://github.com/BrainSwat/brainswat-beta/releases).
2. Double-click it, leave the folder as it is and go on to the end. "Open BrainSwat" is ticked on the last page.

**Windows warns you.** The program is not signed, so the browser or Windows may say that it is not known or was blocked. This does not mean that something was found in it. Check that the file came from the Releases page; then open the details of the warning ("More info" or similar) and choose to run it anyway. To be sure about the file, compare the output of this command with the line in `SHA256SUMS` on the same page:

```powershell
Get-FileHash .\BrainSwat-<version>-setup.exe
```

**WebView2 is missing.** BrainSwat shows its windows with Microsoft Edge WebView2, which most computers have. If yours does not, the installer says so and offers Microsoft's download page. Install the "Evergreen Bootstrapper" from there and start the installer again.

The first start can take half a minute.

## Open a project

Besides "Choose a folder…" there are two more ways:

- Drop the folder on the window.
- Right-click the folder in Explorer and choose "Open with BrainSwat". On Windows 11 it is under "Show more options".

BrainSwat shows what it found; nothing is opened until you click "Open project". Several folders dropped at once become [one project from several places](several-places.md).

Go on with [step 3 of the quick start](../quickstart.md#3-open-a-project).

## Windows and the icon

Each project can have a [window of its own](workbench.md#one-window-for-each-project). When you close the last one, BrainSwat keeps running: its icon stays at the right end of the taskbar, perhaps behind the small arrow there. Click the icon to get the window back.

The window has no title bar: drag it by the empty space at its top, double-click there to maximise or restore it. The classic view still has the title bar of Windows.

A right-click on the icon has:

| Choice | What it does |
| --- | --- |
| "Open BrainSwat" | Shows the window |
| "Start when I sign in" | On at first: BrainSwat starts in the background, with its icon only. Untick it to switch this off |
| "Check for updates" | See [below](#update) |
| "Quit" | Stops BrainSwat |

If work is going on when you quit, you choose:

- **"Quit when done"** finishes the tasks at work and starts no new ones. Until then the menu has "Keep running".
- **"Stop now"** ends them. They run again next time, which uses up one of their retries.

## Notifications

When something waits for you (a review, an approval, a decision, a task that failed or got stuck), or a batch is done, Windows shows a notification. That happens only while no BrainSwat window is in front: closed to the icon, minimised or behind another window. Each thing is told once, and several at the same time become one notification.

A notification holds only the names of projects, batches, tasks and agents; no code, file contents or error texts. Click it while it is on the screen, and the window of that project opens.

To switch them off, click "Settings" at the lower left and turn off "Windows notifications". Turned on again, it tells you only what is new from then on.

**If it is on and none appear:** notifications may be switched off in Windows itself; the text below the switch says so. In the Windows settings under System → Notifications ("Notifications & actions" on Windows 10), turn them on, and check that BrainSwat is on in the list below. Windows may also hold them back while Focus assist or Do not disturb is on.

## Update

BrainSwat looks for a new version once a day. If there is one, the menu of the icon says "A new version" with its number; nothing pops up. Click it, then "Update and restart". BrainSwat downloads the installer, compares it with the published checksum, backs up its data, installs it and opens again. If tasks are at work, it tells you first.

Your projects stay, and so does your choice about starting at sign-in.

## Where the data is

| What | Where |
| --- | --- |
| The program | `%LOCALAPPDATA%\Programs\BrainSwat`, unless you chose another folder |
| Projects, tasks, settings | `%LOCALAPPDATA%\BrainSwat\app\data` |
| Automatic backups | `backups\` in there; to go back, quit BrainSwat, do [steps 2 and 3](upgrade-and-backup.md#go-back-to-the-version-before) and run the older installer |
| Logs | `logs\` in there |

**It does not share data with a BrainSwat from the command line.** Both can run on the same computer, each with its own projects, data and address. If you used the command line before, the Windows program starts empty: open your projects again, or stay with the command line. There is no import.

## Uninstall

In Windows, under Settings → Apps. You are asked whether to delete your data too; it is kept by default. Deleting it removes all tasks, conversations and work not delivered yet, for good; your own project folders are not touched. The [Node.js](acp-agents.md#nodejs) that BrainSwat downloaded, and the agents installed with it, are always removed. Agents you installed in another way stay.

Quitting BrainSwat first is not needed.

## When it does not start

The message says why and offers "Try again". If it stays like this, look at the end of `service.log` in `%LOCALAPPDATA%\BrainSwat\app\data\logs`, and [report it](troubleshooting.md#report-a-problem).
