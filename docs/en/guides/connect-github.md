# Connect GitHub

English · [中文](../../zh/guides/connect-github.md)

When the code lives on GitHub, connect your account once instead of cloning by hand and creating tokens. In Build mode, open **Integrations** in the left panel and click **Connect GitHub**. Studio shows a code; enter it on GitHub's verification page and approve. On GitHub you choose which repositories BrainSwat may reach, and you can change that list there at any time. The login is kept in one file on the Broker's machine (`<data-dir>/secrets/github-app-login.json`, mode 0600) and renewed automatically. It never goes into the database, a task or an agent.

Then create the project from a repository. In the new-project dialog pick **New project: clone from a git address** and click **Choose from GitHub…**. Picking a repository fills in its address and default branch, and the Broker clones it itself. The project's card then offers **Sync ↓**, which fetches the upstream's new commits and brings them into the integration branch in one step, beside **Deliver ↑**; **Push result branch** is in the card's **Settings**. When a run is finished, **Deliver** on its card in the conversation opens a pull request: it goes to the project's repository, against its upstream branch, from a branch named `bswat/<run>`, with nothing more to fill in. Once the pull request already holds the run's latest result, **Deliver** becomes a **View PR #<number> on GitHub** link that opens the pull request directly. The main branch is never pushed and nothing is forced. A repository your account can only read stays selectable and is marked: its results cannot be pushed back.

Typing an address by hand always works, for GitHub and for any other git host; a private repository then needs a token stored for its host, and the dialog has a field for it. Pull requests are opened on GitHub only.

**Disconnect** deletes the login on this machine only. It does not revoke the authorisation on GitHub: do that on GitHub under Settings → Applications → Authorized GitHub Apps (the GitHub window in Studio links to the page). Switching GitHub off under Integrations stops BrainSwat from using the login without deleting it.

It has opened a real pull request on a test repository on github.com, but has not seen much daily use yet.
