# Try several approaches

English · [中文](../../zh/guides/explorations.md)

When you cannot tell which approach is better, let several agents try one each and choose afterwards. An ordinary task is merged once it is approved, and tasks that change the same files wait for one another. An **exploration** is not merged and does not wait.

## Start

Ask for it in the conversation, for example: "Let two agents each try a way to speed up the search. Use explorations, so that nothing is merged." The orchestrator hands them out.

To hand one out yourself, use the classic view: "Settings" at the bottom left → "Classic view" → "+ Dispatch", and tick "Exploration (do not merge)". The workbench has no such option yet.

Explorations are checked like any task. Several may change the same files at once, each in its own copy.

## Compare and choose

Open each finished exploration from the conversation: "See changes" shows its code, "Details" its report and checks. Two of them cannot be shown side by side as a comparison; in a wide window you can put their changes [next to each other](workbench.md#tabs-and-split-view).

"Approve" keeps the result and merges nothing. For the one you want, open "Details" → "Go on from here…" and say what is left to do. The new task starts from the exploration's code. When it is approved, the changes of both are merged together, and both count when it is decided whether the work needs your review or another agent's.

## Clean up

BrainSwat never deletes an exploration's code by itself. For one you do not want, open "Details" → "Delete this exploration's branch". Its changes can then no longer be shown or built on. Only you can do this, not the orchestrator. Archiving the project deletes them too.

## Not tried yet

This has been tried with the built-in stand-in agent, not yet from start to end with real agents.
