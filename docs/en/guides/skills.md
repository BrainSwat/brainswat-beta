# Skills: teach agents one kind of work

English · [中文](../../zh/guides/skills.md)

A **skill** is a folder with a `SKILL.md` that says when to use it and how the work is done. It may hold reference files and scripts too. An agent sees the name and the description, and opens the rest when it is of use.

Click "Skills" in the sidebar. Each row of the table is a skill, each column an agent on the canvas, the orchestrator included.

## Add one

Click "Add a skill" and choose a folder or enter a Git address. BrainSwat brings no skills of its own and has no shop.

It reads the skill and shows it to you first: every file, and which of them are scripts. An agent that uses the skill runs its scripts with its own [permissions](permissions.md), so read them if you do not know who wrote them. Then tick who gets it and click "Add".

A skill belongs to the project. BrainSwat keeps the copy you looked at; what happens to the original folder later does not change it.

## Who uses it

A skill **added by you** is handed only to the agents you tick. A change holds from the agent's next task, or the orchestrator's next turn. An agent that is not ticked is not told of the skill and cannot open it by name.

When you take a tick away, the agent no longer gets the files. What it saw and read before stays in the conversation it read it in. To make the orchestrator forget it altogether, start a new conversation.

That is no lock on files. An agent whose permissions let it read the whole computer could still come across the original folder.

For these the table only says how things are, and you cannot change it there:

- **In the project:** skills in the project's code, for example in `.agents/skills`.
- **Already on this computer:** skills you installed yourself for Claude Code, Codex and others. Those on other computers are not shown.

Each product decides by itself who finds these. A tick means that the agent finds it, a dash that it does not, a question mark that nobody has checked. To choose yourself, open the row and click "Add a copy and choose who gets it". Who finds the original does not change.

## Update and remove

BrainSwat never takes a new version by itself. Open a skill and click "Check for changes" to see what is different; it is replaced when you click "Use the new version".

After "Remove", the project's agents no longer use the skill. The original folder is not touched. "Undo" right afterwards brings it back.

## Which agents can be ticked

Claude Code, Codex, AGY and OpenCode. These cannot, and the reason stands below the table:

- DeepSeek Harness, WorkBuddy, other ACP agents and custom commands: how to hand them a skill has not been checked yet.
- Codex as the orchestrator in a folder of yours: it reads skills only from that folder, and BrainSwat puts nothing into it.
- An orchestrator that runs in a window you opened yourself.
- Agents on a computer whose BrainSwat is too old: upgrade it first.

## Limits

- A skill has at most 200 files and 5 MB, a project at most 40 skills. One that holds a link is refused.
- A skill cannot widen what an agent may do. The copy an agent gets comes without settings such as `allowed-tools` and `hooks`, and commands written into its text are not run by themselves. A skill that depends on those may not work.
- A private Git repository is read with the account you signed in with under "[Connections](connect-github.md)".
