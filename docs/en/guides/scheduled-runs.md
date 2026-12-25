# Scheduled work

English · [中文](../../zh/guides/scheduled-runs.md)

Write down once what should happen and when. At each time BrainSwat opens a new conversation and hands your text to the orchestrator, as if you had typed it. That suits repeated work, such as a nightly dependency upgrade or a weekly check.

## Add one

Click the project's card, then "Settings" → "Scheduled work" → "Add one".

| Field | What to enter |
| --- | --- |
| What to do | The text for the orchestrator, up to 4,000 characters. Its first line becomes the name |
| How often | Every day; every week on the days you pick; or every few hours (1 to 168) |
| Time | In the time zone of the computer that runs BrainSwat, which is shown below the list |
| Autonomy | "Ask me first" is preset: the plan waits for you. For work that should go on without you, pick "Semi-auto" or "Full auto" |

"Every few hours" counts from the moment you add the entry, switch it on or change it.

Each entry has a switch, "Run now", "Edit" and "Delete", and shows how it went last time and when it is next. Deleting one keeps the conversations it opened.

## What happens at the time

1. If the project's last batch is still open, this time is skipped.
2. New commits of your main branch are fetched first, as with "Get the newest code". If they conflict or cannot be fetched, nothing starts and you are told.
3. A new conversation opens and the work starts. From there it is like any other: plan, approval, checks and limits all apply.

The result stays in BrainSwat's own branch until you click "Deliver". The one exception is a pull request, if you let the project [open one by itself](connect-github.md#pull-requests).

## When it did not run

- After the computer slept or BrainSwat was off, only the latest missed time runs, once.
- If no orchestrator is available or something goes wrong, nothing starts and a notice waits for you.
- After 3 failures in a row the entry switches itself off and tells you. Switch it on again when the cause is fixed. A batch you cancelled counts as neither a failure nor a success.

## Not there yet

- Starting work from a webhook or a GitHub issue.
- Only you can add and change entries; the orchestrator cannot.
- A name of its own and another limit than 3 failures can be set in the classic view only: "Settings" at the bottom left → "Classic view" → "Build", select the project's card, "Schedule".
