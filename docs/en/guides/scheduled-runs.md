# Timer rules

English · [中文](../../zh/guides/scheduled-runs.md)

Give a project a timer rule and, at each time you set, BrainSwat opens a new conversation and hands the goal you wrote to the project's Brain, as if you had pressed "Start work". It suits repeated work such as a nightly dependency upgrade or a weekly check.

## Create a rule

In Build mode select the project card, click "Schedule" in the panel, then "+ New rule".

| Field | What to enter |
| --- | --- |
| Name | For example "Nightly dependency upgrade"; it appears in the conversation's title |
| When | Every day at a time; every week on the days you pick, at a time; or every few hours (a whole number from 1 to 168) |
| Goal | The text handed to the Brain as written, every time; up to 4,000 characters |
| Autonomy | Suggest, Semi-auto or Full-auto. The default is Suggest: the task graph waits for your approval |
| Switch off after this many failed runs in a row | 1 to 20, 3 by default |

Times are in the time zone of the machine the Broker runs on; the window names it. A rule that runs every few hours counts from the moment it was created, switched on or rescheduled.

Each rule has a switch, "Run now", Edit and Delete. Deleting a rule keeps the conversations and runs it opened.

## What happens at each time

1. If the project still has an open run, this time is skipped.
2. The baseline's new commits are brought into the integration branch first, as "Sync ↓" does. On a conflict or a failed sync no run starts and your inbox says so.
3. A new conversation opens, titled with the rule's name and the time, and a run starts at the rule's autonomy level. From there it is a run like any you start yourself: planning, approval, verification, the time limit and the circuit breaker all apply.

Results go to the integration branch only. Merging into the main branch, opening a pull request and writing back to a folder never happen on their own; you still click "Deliver ↑".

## When a time was missed

- After the machine slept or the service was down, only the latest missed time runs, once.
- When no active Brain works on the project, the sync is blocked or something goes wrong, no run starts and your inbox shows a notice; it goes away when a later time goes through or you dismiss it.
- When the runs a rule opened fail as many times in a row as you set, the rule switches itself off and tells you; switch it on again to resume. A run you cancel counts as neither a failure nor a success.

Under each rule you see the last result and the next time.

## Not there yet

Webhook and GitHub issue triggers do not exist yet. Only you create and change rules, in Studio; the Brain cannot.
