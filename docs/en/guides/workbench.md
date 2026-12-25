# Working in the workbench

English · [中文](../../zh/guides/workbench.md)

The [quick start](../quickstart.md) takes you from a goal to the delivery once. This page explains the parts of the window and what else they can do.

The workbench has three columns: the sidebar with your conversations, the canvas in the middle, and the conversation on the right.

## The canvas

The canvas shows who works on the project. Each card says what its agent is doing now.

- **Click a card** for its settings. On an agent's card, click the role, the permission, the model or the quota to go straight to it. The permission is for this project only; the model, the effort and the rest hold for all your projects. All of it counts from the next task.
- **Drag** a card to move it, or the background to move the view. Turn the mouse wheel to zoom; "Fit" shows everything.
- **"Add"** brings in agents, servers and containers.
- **The lines** say who may do what: whom the orchestrator may give work to, and whether an agent may use this project or that server. Click a line to change it or cut it. To make one, point at a card and pull from the dot at its edge to another card. Ctrl+Z takes it back.
- **Delete** takes the selected card off, and Ctrl+Z brings it back. While you drag a card, a bin appears at the lower left after a moment; letting go over it does the same.
- **"Task order"** appears when tasks wait for one another: it shows what runs now and what each one waits for. Click a task for its details.

Not every agent is needed for every job. Under "Settings of this conversation" (the ⋯ menu at the top of a conversation), "Who may work on it" limits one conversation to some of them.

To give a new project the same team as another one, use "Take it over" when you set up its team. It takes the agents, their roles, their instructions and the way of working, but no check commands or schedules. Both projects then share the agents and their quota.

## Conversations

One conversation is for one piece of work. Each goal you agree on becomes a **batch**: a group of tasks, shown as a tree in the conversation. Click a task to open its own conversation:

- "See changes" shows its code, "Details" the checks and what the agent did in each attempt.
- Write to the agent there. While it works, your message is held until the round is done, and you can "Take back" what was not sent yet. After it was merged, writing starts a new task on the merged result.
- Its details can also open the agent's own session in a terminal, if that agent supports it.

"Stop this batch" cancels the tasks at work; what is merged stays. The ⋯ beside a conversation in the sidebar renames or archives it.

## Give work to one agent yourself

The list under the message box says who gets the message. Usually that is the orchestrator. Pick an agent under "Hand directly to", and your text becomes one task for it. The permission for this task can be chosen beside it. The orchestrator reviews the result, and you can approve it yourself in the meantime.

This saves planning when the job is small and clear.

## Tabs and split view

Files, changes and the delivery open as tabs in the middle. The canvas is always the first one.

- One click opens a file for a look: its tab is in italics, and the next file takes its place. Double-click to keep it.
- Close a tab with its cross, the middle mouse button or the right-click menu.
- To see two beside each other, drag a tab to the right half or press Ctrl+\. The line between them can be dragged. In a narrow window they share one row until there is room.

Open tabs are remembered for each window and project.

What each kind of file can show is in [Look at files](preview-files.md).

## Widths

Drag the line beside the sidebar or the conversation. Double-click it for the usual width. Dragged past half of the smallest width, the column folds. Dragged well past its greatest width, the conversation covers the canvas; its left edge pulls it back. Each window keeps its own widths.

## One window for each project

Click the project's name at the top left. Click another project to change to it here, or the icon beside it to open it in a window of its own. If the browser blocks the window, allow pop-ups for this page.

A project is open in one window at a time, so that work is not given out twice. If it is open elsewhere, "Use it here" moves it to this window. Pages opened from another device over plain http cannot check this.

An orange disc with a person means something waits for you, also in another project.

## Archive or delete a project

Archive a project you are done with: click its card on the canvas and press "Archive project" at the end of "Settings".

- It leaves the list, everything in it is kept, and its schedules stop. A project with an unfinished batch or delivery cannot be archived; stop or finish that first.
- **Bring it back:** click the project's name at the top left → "Archived projects" → "Bring back".

**Only an archived project can be deleted.** In the same list click "Delete…", type the project ID it shows and press "Delete for good". If something is still going on, such as a check or a reply of the orchestrator, it says what it waits for.

| Deleted for good | Kept |
| --- | --- |
| Its tasks, conversations, batches, settings and schedules in BrainSwat | Your own project folder and the remote repositories |
| BrainSwat's own copy of the code, with **changes not delivered yet** | What you delivered |
| | The logs, the automatic backups from before an update, and the repository copy beside the agents' work copies; for a plain folder also the copy made of it. To clear all of it, see [Privacy and data](privacy-and-data.md#delete-everything) |

Deleting cannot be undone, and the project's ID cannot be used again.

## Keyboard

| Keys | What they do |
| --- | --- |
| Enter / Shift+Enter | Send / new line |
| Ctrl+B | Fold or show the sidebar |
| Ctrl+Alt+B | Fold or show the conversation |
| Ctrl+E | Let the conversation cover the canvas, and back |
| Ctrl+\ | Split into two, and join again |
| Esc | Close the card's settings; else go back to the canvas |
| Delete | Take the selected card off the canvas |
| Ctrl+Z | Bring it back |

## Appearance, language and phone

"Settings" at the bottom left has the language and the appearance: light, dark, or following the system.

On a phone the conversation lies over the lower part of the canvas, and the entries of the sidebar are in the ⋯ menu. You can follow the work and approve changes there. For how to open it and sign in, see [Use it from your phone or from elsewhere](remote-access.md).

## The classic view

The older interface is still there: "Settings" → "Classic view". Both show the same projects and tasks. You need it only for a few things, and each guide says when.
