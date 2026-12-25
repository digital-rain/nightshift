# Adding Nightshift tasks from a repo

**Audience:** AI agents that add tasks to their own repo's `.tasks/<queue>/` directory.
**Scope:** one-off tasks, and tasks that repeat on an interval or at set times.

## The short version

To add a task, write one markdown file and get it onto the `main` branch:

```markdown
---
title: Reject unknown currencies in the FX loader
---

`load_rates()` in `src/fx/loader.py` silently drops rows whose currency code is unknown.
Raise `UnknownCurrency` with the code and row number instead.

Done when:
- a row with currency `XXX` raises `UnknownCurrency`, covered by a test in `tests/test_loader.py`;
- the existing loader tests still pass.
```

To make it repeat, add two lines to the frontmatter:

```markdown
---
title: Audit dependencies
schedule: mon,wed,fri at 09:00
timezone: Pacific/Guam
---

Check every direct dependency for published security advisories.
Upgrade any affected package to the nearest fixed version, and run the tests.
If nothing is affected, change nothing.
```

Save it as `.tasks/<queue>/<name>.md`.
Nightshift picks it up, queues it, and **deletes the file from `main`**.
That deletion means it worked, so do not restore the file.

## Where the file goes

| Rule | Detail |
|---|---|
| Directory | `.tasks/<queue>/`. Use a queue directory the repo already has; the operator tells you if there is a choice. |
| Not directly in `.tasks/` | Files there are not picked up automatically. |
| Name | Lowercase words joined by hyphens, such as `audit-dependencies.md`. The name identifies the task, so choose it with care (see *Changing something you already added*). |
| Avoid `_` or `.` as the first character | Those files are never imported. |
| One file per task | Each file should be one change that can land on its own. |

**It must reach `main`.**
Nightshift reads the committed `main` branch, not your working tree and not other branches.
Follow this repo's own rules for landing and pushing changes; this guide does not override them.
If those rules do not let you put the file on `main`, tell the user what is left to do.

**Order.**
`.tasks/<queue>/config.json` may hold an `order` list of file names without `.md`.
Append your task's name to the end, and leave the other entries and settings alone.
Files that are not listed come after those that are, by file name.
The order matters only within one import: imported tasks join the end of the queue.

**When it is picked up.**
With auto-import on, this usually takes about a minute.
With auto-import off, the file waits until the operator imports it from the Nightshift UI.

## Writing the brief

The worker that runs the task is another AI agent, in a fresh checkout of the repo.
It has not seen your conversation, so the file must contain everything it needs.

- Say what to change and why.
- Name the files, functions or commands involved, if you know them.
- Quote the user's exact wording for requirements and visible text.
- List concrete conditions for "done" that the worker can check.
- Say what must not be touched, if other work is in progress nearby.
- Do not refer to "the discussion above", local paths, or uncommitted files.

An ordinary task that changes nothing counts as a failed attempt.
If there may be nothing to do, check first, and add the task only if there is work.

The queue's own validation command runs before anything lands, so you do not need to ask for lint or the full test suite.

If one task needs another to land first, put it later in `order` and say so in its text.
This is a preference, not a lock: with several workers, both may run at once.
If they cannot run at once, make them one task.

## Frontmatter

The block between the two `---` lines looks like YAML but is **not parsed as YAML**.
Each line is `key: value`, and the value is everything after the first colon.

- The first line of the file must be exactly `---`. With anything above it, even a blank line, the whole block is ignored.
- Write keys in lowercase: `Schedule:` is ignored.
- Do not use quotes: they become part of the value.
- Do not add comments after a value: `priority: 2 # high` is not a number.
- Do not use lists or values that span several lines: they are lost.
- Do not write `---` inside a value.

| Key | Use |
|---|---|
| `title` | One concise line; it becomes the commit title. Always set it. |
| `priority` | `0` (first) to `5` (last, the default). It has an effect only in queues sorted by priority. |
| `docs` | Files in the repo the worker should read, separated by commas: `docs: docs/spec/auth.md, docs/login.png`. They must be committed. |
| `split` | `true` asks the worker to break the work into smaller tasks instead of doing it. Use it when you cannot tell in advance how to divide the work. |
| `disabled` | `true` queues the task but holds it until the operator enables it. |
| `schedule`, `timezone`, `no_change` | Make the task repeat; see the next section. |

Leave out everything else unless the user asks for it.
In particular, leave out `model`: the operator's default applies.
If the user names a model, use its full id, such as `claude-code/claude-opus-5-6`; a short name like `opus` is replaced by the default.

An unknown key is ignored without a warning.
`cron:`, `repeat:` and `every:` are unknown keys, so a file using them becomes an ordinary task that runs **once**.

## Repeating tasks

A file with a `schedule` line becomes a **schedule**.
A schedule is not run itself: each time it is due, Nightshift queues an ordinary task with the same text.

### The rule

| Form | Meaning |
|---|---|
| `every 6h` | A fixed interval. Units are `m`, `h`, `d` and `w`. The shortest is `every 15m`, the longest 366 days. |
| `daily at 17:00` | Every day at that time. |
| `mon,wed,fri at 09:00` | On those weekdays. Use three-letter names, with commas and no spaces. |
| `monthly on 3 at 14:00` | On that day of each month. Days 29 to 31 use the last day of a shorter month. |

Times are 24-hour `HH:MM`.
Cron expressions are not accepted.

| Key | Values |
|---|---|
| `timezone` | An IANA name such as `Pacific/Guam` or `America/New_York`. **Required** for every form except `every`. If the user did not say which timezone they mean, ask. |
| `no_change` | `success` (default): a run that changes nothing is a normal result, such as an audit with no findings. `failure`: every run must produce a change. |

### What to expect

- **The first run is at the next due time**, not when the file is imported. For `every 1d`, that is one day later. If the work is also needed now, add an ordinary task as well, under a different name.
- **The time is when the task is queued.** It starts when a worker is free.
- **Runs do not overlap.** If a run is still open at the next due time, no second one is added.
- **Missed times are not repeated.** After any gap, one run catches up.
- **A failed run pauses the schedule** until that run succeeds on a retry or the operator re-activates it.

### Writing a brief that repeats

- Write it so it is correct every time, not just the first time. Avoid "today", fixed dates and "the new file".
- Say what to do when there is nothing to do. Usually that is "change nothing".
- Each run starts fresh and does not remember earlier runs. If runs must build on each other, name a file in the repo where they keep notes.
- Choose the longest interval that serves the purpose, because every run costs money.

### Cannot be combined

`schedule` cannot be used with `split`, `loop`, `evergreen`, `workflow`, `autosplit` or `attachments`.

## Changing something you already added

Your file is gone from `main` after import, so publish a new file **with the same name**.
Write the whole file again: it replaces the old text and settings completely.

| What exists under that name | What your new file does |
|---|---|
| A queued task that has not started | Replaces it, and keeps its place in the queue. With a `schedule` line, turns it into a schedule. |
| A task that has started and is still in the queue | Is refused. See below. |
| A schedule, and your file has a `schedule` line | Updates the schedule. Later runs use the new text; a run already queued keeps the old one. The timing restarts only if you changed the rule or timezone. |
| A schedule, and your file has no `schedule` line | Is refused. See below. |
| Nothing | Adds a new task or schedule. |

Publishing exactly the same schedule file again changes nothing.

**To pause a schedule,** publish it again with `disabled: true`.
Publishing it without that line does **not** re-activate it, because the operator or a failed run may have paused it.

**Only the operator can** re-activate, delete or run a schedule immediately, or turn it back into an ordinary task.
They do this in the Nightshift UI, on the queue's *Scheduled* tab.

## If your file is still there

A file that stays on `main` was not imported.
Read `main` again, because Nightshift may have written the reason into the file.

| What you find | Meaning | What to do |
|---|---|---|
| `import_error: <reason>` | The file cannot be imported, for example because the rule is wrong. | Correct the file and get it onto `main` again. You may leave the `import_error` line; it is removed on import. |
| `disabled: true` that you did not write | A task of that name has already started, so its text cannot change. | Rename the file and remove `disabled` to add it as a new task. Or wait for the task to finish, then remove `disabled`. |
| `quarantined: true` | Someone marked the file as not to be run. | Leave it alone. |
| Nothing new | It has not been read yet. | Check that it is in `.tasks/<queue>/` on `main`, and does not set `autosplit`. If so, auto-import may be off: tell the user. |

## Checklist

1. The file is `.tasks/<queue>/<name>.md`, and the name does not belong to a different task.
2. The frontmatter has a `title`, and plain `key: value` lines only.
3. The text makes sense to someone who has not seen your conversation, and says when it is done.
4. For a repeating task: the rule matches one of the four forms, and `timezone` is set if it has a time.
5. The file, and `config.json` if you changed it, are on `main`, or you told the user what is left to do.
6. You told the user the file's path and, for a repeating task, the rule and timezone.
