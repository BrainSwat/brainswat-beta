# Explorations

English · [中文](../../zh/guides/explorations.md)

When you cannot tell which approach is better, have several agents try one each and decide after you have seen the results. An ordinary task is merged once it passes, and tasks that change the same files wait for one another; an exploration is not merged and does not wait.

## Dispatch an exploration

In the dispatch window tick "Exploration (do not merge)". Fill in the rest as for any task: who gets it, what it may change, the verification commands.

An exploration runs and is verified as usual. Several explorations may change the same files at once, each on its own branch. The task graph, the task's details, the conversation and the inbox all mark it "Exploration".

The Brain can dispatch explorations too. When you want it to try several approaches, say in the conversation that it should use explorations.

## Compare, then pick one

When an exploration comes back, its report, verification output and full changes are in the task's details. There is no side-by-side view of two explorations yet; open each one in turn.

"Accept exploration (no merge)" leaves the integration branch as it was and keeps the branch and the report.

Once you have picked one, click "Continue from this" in its task details and dispatch a follow-up task. The follow-up starts from the exploration's commit; when it passes, the exploration's changes and its own are merged into the integration branch together. Whether the work comes to you for review, needs a cross-review or may merge on its own is decided on both sets of changes together.

## Clean up

Exploration branches are not part of the regular clean-up. For one you do not want, click "Delete exploration branch" in its task details; after that its full changes can no longer be viewed and it can no longer be continued. The Brain cannot delete an exploration's branch. Archiving the project removes them too.

## Not verified yet

This has only been walked through in a browser with the mock executor, not yet with a real executor and a real Brain for a whole round.
