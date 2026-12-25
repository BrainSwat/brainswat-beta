# One project, code from several places

English · [中文](../../zh/guides/several-places.md)

When the frontend, the backend and the docs live apart, you can open them as one project. Agents see all of the code side by side, one task can change several places, and everything is delivered in one go.

## Open it

Under "Where is the project?", click "Add another place" and add them one by one. A place can be:

- a Git repository anywhere on this computer
- a Git address that starts with `https://`, or a repository from your GitHub list
- a plain folder

Each place is one folder in the project; you can change its name. Opening only reads: your files stay as they are.

Add all of them now. A place cannot be added or removed once the project is open; open a new project instead. A folder on another computer can only be opened on its own.

If the folder you pick already holds several Git repositories, you are asked whether each should keep its history.

## Work on it

It works like any other project, with two differences:

- A task says which folder it changes. The orchestrator writes that itself; when you give work to an agent directly, it may change every place.
- Each folder has its own check commands, found when the project is opened. By default every task runs the checks of all folders.

## Bring in the newest code

Click the project card, then "Get the newest code": what is new in every place comes in together. If one of them cannot be read, nothing changes and you are told which. This has to wait while a delivery is unfinished.

If the new code conflicts with the agents' changes, nothing is changed. Have an agent resolve it, or settle it in your own code and click "Fetch it again".

## Deliver

Click "Deliver" to see the changes of all places. "Deliver…" at the top right then shows what happens at each place, and you confirm it there:

| It came from | What delivering does |
| --- | --- |
| A GitHub repository | Opens a pull request |
| A local Git repository whose `origin` is on GitHub | Opens a pull request if GitHub already has your local commits, else writes a new local branch |
| Any other Git repository | Writes a new branch |
| A plain folder | Writes the changes back to the files |

A later delivery updates the same pull request; a title or text that somebody edited there stays. A place without changes is left alone. No repository's main branch is changed directly. The pull requests name and link each other; if one of the repositories is private, you are warned first that its name will show in the others.

**Everything is checked first, then sent.** If the checks of one place fail, or it cannot be reached or has changes that were not fetched yet, nothing is sent anywhere, and you are told which place it is. For new changes, click "Get the newest code first". If the connection breaks halfway after that, what arrived stays; click "Deliver the rest" to go on, or cancel.

To get a branch instead of a pull request, switch pull requests off for that repository in the project card's "Settings".

## What does not come along

You are told for each place when you open it: changes that are not committed, files inside submodules, and the contents of Git LFS files. SSH addresses and repositories with only part of their history (shallow clones) are not supported yet.

## Not verified yet

Two local repositories and a folder were taken from a goal to delivery with real agents (Claude Code planned, OpenCode did the work). Two real private GitHub repositories and a folder were delivered too: one pull request each, nothing sent while one of them could not be written to, and the same pull requests updated by the next delivery; a script did the tasks there. Windows, and a real agent resolving a conflict, have not been tried in full.
