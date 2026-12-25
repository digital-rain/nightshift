---
status: approved
date: 2026-12-24
---

# Nightshift — Periodic and scheduled tasks

**Subject:** Schedules that belong to a playlist and create an ordinary task each time they come due.
**Background:** `2026-12-24-scheduled-tasks-options.md` compares the four mechanisms considered; this spec builds option A.
**Relationship:** `2026-07-04-loop-tasks.md` repeats a task until it is done; a schedule repeats by time.

Paths are relative to `src/nightshift/`.

## 1. Problem and goals

Nightshift runs a task once.
Recurring work (audits, dependency bumps, reports) has to be re-added by hand, because nothing in the manager acts on a clock.

The operator asked for two kinds of repetition:

- **Periodic:** "on a temporal period (hourly, daily, weekly, etc)".
- **Scheduled:** "a repeating point in time (at 5p every day, at 12a every monday, wednesday, friday, monthly at 2p on the 3rd of each month, etc)".

Goals:

1. Express both kinds, with an explicit timezone.
2. Manage schedules inside the playlist they belong to, because the playlist decides the repo and which workers can take the work.
3. Survive restarts, suspends and clock jumps without lost schedules, duplicate runs or bursts.
4. Stop spending on a schedule whose run failed until that run succeeds or the operator re-activates it.
5. Use one task form for everything: creating, editing, and turning a task into a schedule or back.

Non-goals:

- Guaranteeing a start time. A schedule controls when a task is queued; workers still pull.
- Opening and closing whole playlists at set times.
- Schedules that run a workflow, loop, split or autosplit, or that carry attachments.
- Moving a schedule between playlists.
- Cron syntax.

## 2. Concepts

| Term | Meaning |
|---|---|
| **Schedule** | A saved rule plus a task template, owned by one playlist |
| **Slot** | One due time produced by the rule |
| **Run** | The ordinary task created for a slot, and its attempts |
| **Open run** | A run whose brief is still in the playlist |

A schedule is not a task.
It never appears in the dispatch order, and a run is dispatched, validated, landed and recorded like any other task.

## 3. Where things live

| What | Where | Why |
|---|---|---|
| The schedule: rule, template, status, position | a file, `<queue>/schedules/<id>.md`, in the content store | Same home as briefs: version-controlled, readable, and present without Postgres |
| Each run's brief | `<queue>/<run name>.md`, like any task | Dispatch is unchanged |
| Run history | Postgres, `nightshift.attempts`, with a new nullable `schedule` column | Attempts already live there; the column links them to their schedule |

So both stores are used, each owning different facts.
The file is the only source of truth for a schedule's rule, status and position.
The one thing read from Postgres is whether an open run is blocked, since holds live there; failed and quarantined flags are in the brief itself.
Losing Postgres state therefore cannot cause a missed or repeated run, because an open run prevents another whatever its state.

Queue scans read only top-level `*.md`, so a schedule file is never dispatched.
Renaming or deleting a playlist moves or removes its directory, schedules included, and `rename_queue` already repoints `attempts`.

## 4. The schedule file

```markdown
---
title: Dependency audit
schedule: mon,wed,fri at 00:00
timezone: Pacific/Guam
status: active
priority: 2
model: auto
last_slot: 2026-12-22T14:00:00Z
last_task: dependency-audit-20261222t1400z
---

Audit dependencies and fix anything with a published advisory.
```

`<id>` is derived from the title at creation, or is the task's name when a task is converted (§9). It is unique among the playlist's schedules and does not change when the title does.

**Operator-owned keys**

| Key | Meaning |
|---|---|
| `title`, body (with its notes and original brief) | Copied to each run |
| `schedule` | The rule (§5) |
| `timezone` | IANA name; pre-filled with the manager host's zone |
| `model`, `priority`, `repo`, `mcp`, `docs`, `draft`, `automerge` | Copied to each run, with their normal meanings and playlist defaults |
| `no_change` | `success` (default) or `failure` (§7) |

**Engine-owned keys**, shown read-only

| Key | Meaning |
|---|---|
| `status` | `active` or `paused` |
| `paused_reason`, `paused_by` | `operator` or `run failed`, and the failed run if there was one |
| `anchor` | Start of the interval grid for periodic rules |
| `last_slot`, `last_task` | The latest slot handled, and the run it created |

Frontmatter holds one scalar per line, which is why the rule is a single string.

## 5. Rules

| Request | `schedule` value |
|---|---|
| Hourly, daily, weekly period | `every 1h`, `every 1d`, `every 7d` |
| 5pm every day | `daily at 17:00` |
| 12am Monday, Wednesday, Friday | `mon,wed,fri at 00:00` |
| 2pm on the 3rd of each month | `monthly on 3 at 14:00` |

- **Periodic** rules count fixed elapsed time from `anchor`. A late run does not shift later slots. The first slot is one full period after the schedule is created. The minimum period is 15 minutes.
- **Scheduled** rules are wall-clock times in the schedule's own timezone.
- Days 29–31 fall on the last day of a shorter month.
- A local time skipped by daylight saving fires just after the gap. A repeated local time fires once, the first time.
- An invalid rule or timezone is rejected on save. If one reaches the file another way, that schedule shows the error and does not fire; the others are unaffected.

The rule is parsed and expanded in one server-side module, which also produces the UI's preview.

## 6. Firing

The reconciler gains a duty that runs each tick, before hold set/clear.
For every schedule in every enabled playlist:

1. **Check the open run.** If it failed, pause the schedule (§8) and stop.
2. **Find the slot.** Take the latest slot at or before now. If it is not later than `last_slot`, stop.
3. **Do not overlap.** If the schedule is paused, or has an open run, stop. `last_slot` stays where it is.
4. **Create the run.** In one tasks-repo executor job: re-read the schedule, write the brief, put it in the playlist order, set `last_slot` and `last_task`, and commit.

**Fast-forward.**
Only the latest slot is ever considered.
If five slots pass while the schedule is paused, the manager is down, the VM is suspended or a run is still open, one run is created afterwards, not five, and the schedule continues from its next slot.
If no slot passed, nothing is created.

**Run name.**
A run is named `<id>-<slot in UTC>`, for example `dependency-audit-20261222t1400z`.
UTC keeps names unique through daylight saving, and separate names give each run its own counters, branch and history.

**Brief contents.**
The run's brief is the template without the schedule keys, plus `kind: scheduled`, `schedule: <id>` and the schedule's `no_change` value.
Once created it is independent: editing the schedule changes later runs only.

**Placement.**
In a manually ordered playlist a run goes to the front; otherwise a 5pm job would wait behind the whole backlog.
In priority order, `priority` decides.

**Crash safety.**
If the manager dies after writing the brief but before recording the slot, the startup pass finds a brief named for that slot and completes the record instead of creating another.
That pass finishes before workers can poll.

**`run_local.py`** starts a temporary manager on the real content store, so this duty is off there.

## 7. Runs that change nothing

Today a run with no diff is treated as a failure, and a second one quarantines the task.
For a scheduled run it is a normal result: the audit found nothing.

With `no_change: success`, such a run is recorded as `NO_CHANGE`, its counter and any hold are cleared, its brief is dropped, and the playlist's failure watch is not armed.
A run with nothing to land never enters the landing stage, so this only concerns the normal submit path.
With `no_change: failure`, for jobs that must always produce a diff, today's handling applies and the schedule pauses.

Errors, failed validation, conflicts and blocks are failures either way.
The accepted cost is that an agent which wrongly gives up looks successful.

## 8. Pausing and re-activating

| Status | Meaning |
|---|---|
| `active` | Fires when due |
| `paused` | Creates nothing until it is re-activated |

**What pauses a schedule**

- The operator pauses it.
- Its open run fails: an attempt left the task failed, quarantined or blocked. The schedule becomes `paused` and names the run. The task stays "in whatever failed state its in" and is retried, edited or deleted as usual.

**What does not**

- Waiting: a paused playlist, red CI, an unavailable repo, or no capable worker. The run stays open and the UI says what it is waiting for.
- Environment failures, which Nightshift already treats as the worker's fault and retries.

**Re-activating by itself**

A schedule paused by a failure becomes `active` again when the run that paused it succeeds.
Nightshift retries a failed task once by itself, when its playlist is playing and has nothing else ready, so a passing glitch clears without the operator.
A retry by hand, or a resolved conflict, counts in the same way: what matters is that the run succeeded, not who retried it.

- The change is made in the same commit that removes the finished run's brief.
- Deleting the failed run is not success. The schedule stays paused.
- A schedule the operator paused is never re-activated this way. *Keep paused* in the row menu turns a failure pause into the operator's own.
- If the automatic retry fails too, Nightshift quarantines the task and pauses the whole playlist, as it does for any task.


**Re-activating by hand**

- Sets `active` and keeps `last_slot`, so the fast-forward rule applies: one run if any slot was missed, otherwise none.
- Is refused while the failed run is still in a failed state, because it would pause again at once. The message links to the run and offers to delete it and re-activate in one step.

**Changing the rule or timezone** sets `last_slot` (and `anchor`, for periodic rules) to now, so an edit never triggers an immediate run.
Creating a schedule, or converting a task into one, does the same.

**A disabled playlist** creates no runs. Re-enabling it fast-forwards each active schedule in the same way.

## 9. Managing schedules in the UI

Schedules are managed inside their playlist, not in a separate facility.
The Up Next screen gains a two-way switch under the playlist's name:

```
longitude                                   ▶ Play   + Add
[ Up Next (9) ]  [ Scheduled (3) ]
```

It works for every playlist and for the main queue, and follows whichever playlist is in focus.
The main queue has no default repo, so a schedule there must name one.

**Scheduled tab.** One row per schedule:

| Shown | Example |
|---|---|
| Title and rule in words | Dependency audit · Mon, Wed, Fri at 12:00 AM (Pacific/Guam) |
| Next slot | Queued next Fri 12:00 AM |
| Last result, linked to the run | Landed · no changes · failed |
| State | Active · Waiting: CI is red · Paused: last run failed |

| Operation | How |
|---|---|
| **Create** | "+ Add → New task…", then set *Repeat* in the form |
| **Read** | Click a row: the task form, plus next three slots and past runs |
| **Update** | Edit in that form; applies to later runs |
| **Schedule a task** | Open the task and set *Repeat* |
| **Unschedule** | Open the schedule and set *Repeat* to *Never* |
| **Delete** | Row menu. Asks first, and says whether a run is still open; that run is left alone |
| **Pause / Re-activate** | Button on the row |
| **Keep paused** | Row menu, on a schedule paused by a failure (§8) |
| **Run now** | Row menu. Creates a run immediately |

**One form.** There is one task form and no separate "new scheduled task" command.
Its settings gain a *Repeat* control:

```
Repeat   [ Never | Every… | At… ]
         Mon Wed Fri   at 00:00   Pacific/Guam
         Next: Fri 25 Dec 00:00 · Mon 28 Dec 00:00 · Wed 30 Dec 00:00
```

- *Never* is the default and gives an ordinary task.
- *Every* takes a number and unit. *At* takes daily, chosen weekdays or a day of the month, with a time and timezone.
- The next three slots are computed by the server.
- While *Repeat* is set, the Status control offers Active and Paused in place of the task states, and the "no changes" choice (§7) appears.
- Workflow, loop, split, evergreen and attachments cannot be combined with *Repeat*. Whichever is set disables the other and says why; nothing is dropped silently.
- "Enhance" rewrites the brief once, when the task or schedule is created, not on every run.

Save looks at *Repeat* and creates, updates or converts as needed:

| Opened as | *Repeat* on save | Result |
|---|---|---|
| New | Never | A task |
| New | Set | A schedule |
| Task | Set | The task becomes a schedule |
| Schedule | Set | The schedule is updated |
| Schedule | Never | The schedule becomes a task |

**From a repo.** A brief published in a repo's `.tasks/` inbox with a `schedule` line is imported as a schedule; see `adding-tasks.md`.

**Task to schedule.** The task leaves Up Next and becomes the template, with every other edit in the form applied.
Its first run is at the next slot; *Run now* covers wanting one immediately.
Any failed state, hold or retry counter is cleared, because the operator is choosing to start afresh.
A disabled task becomes a paused schedule and any other an active one, unless the operator picks otherwise.
Past attempts stay in History under the task's name.

**Schedule to task.** The schedule is removed and exactly one task is left in the playlist:

- With no open run, a new task is added where any new task goes. An active schedule gives a ready task and a paused one a disabled task, unless the operator picks otherwise. A ready task can start as soon as a worker is free, and the form says so.
- With an open run, that run becomes the task. It takes the form's contents and keeps its name, place and state, so no second copy is created.

A newly added task uses the schedule's id as its name, with a number added if that name is taken. Past runs keep their history.

**Limits.** A running task cannot be converted, as it already cannot be edited; nor can a schedule be unscheduled while its run is running.
A task that a schedule created shows "Created by *Dependency audit*", linked, in place of *Repeat*. Editing it changes that run only.

Each conversion is one tasks-repo executor job and one commit, so history never holds half of one.
The new file is written before the old one is removed: a crash in between can leave both, never neither.

**Run now** names its run `<id>-run-<time in UTC>`, leaves `last_slot` alone, and is refused while a run is open.
It works on a paused schedule without re-activating it.

**Elsewhere**

- Runs carry a "scheduled" badge in Up Next and History, linking to the schedule.
- The Playlists screen shows a marker on any playlist with a schedule paused by a failure, so it is noticed without opening that playlist. The main queue is not listed there, so it has no marker; its schedules show the pause on the Scheduled tab.
- Text says "queued at", never "runs at".

**Clock problems.** The existing clock-skew banner covers a slow or fast manager clock.
If `last_slot` is in the future, left behind by a clock that was once wrong, the row says so and offers "Reset position", which sets it to now.

## 10. Interfaces

All endpoints take `?queue=`, like the task endpoints.
The form saves through the task endpoints, or `PATCH /api/schedules/{id}` when it opened a schedule, and the server decides what to write.
The response names the kind and id of the result.

| Endpoint | Purpose |
|---|---|
| `GET /api/schedules` | List, with computed next slot, state and last result |
| `POST /api/tasks` | Existing. With a `schedule` value, creates a schedule instead of a task |
| `PATCH /api/tasks/{task}` | Existing. With a `schedule` value, converts the task |
| `GET`, `DELETE /api/schedules/{id}` | Read (same shape as a task, so the form can load it), delete |
| `PATCH /api/schedules/{id}` | Edit. With `schedule: null`, converts to a task |
| `POST /api/schedules/{id}/pause`, `/resume` | Change status; `resume` accepts "delete the failed run" |
| `POST /api/schedules/{id}/run` | Run now |
| `POST /api/schedules/{id}/reset-position` | Set `last_slot` to now |
| `POST /api/schedules/preview` | Next three slots for an unsaved rule |

Changes reach open browsers over the existing event stream.

| Component | Responsibility |
|---|---|
| `schedules.py` (new) | Rule parsing, slot arithmetic, schedule file I/O; no server dependencies |
| `manager/api_schedules.py` (new) | The other schedule endpoints |
| `manager/api_operator.py` | `schedule` on task create and edit; saving a schedule |
| `manager/reconciler.py` | The firing duty |
| `transitions.py`, `lifecycle.py` | The no-change policy |
| `task_files.py` | Re-activation when a finished run's brief is removed |
| `manager/store.py`, `manager/store_sqlite.py`, one migration | The `attempts.schedule` column |
| `assets/ui/` | The Scheduled tab, *Repeat* in the task form, and badges |

`zoneinfo` from the standard library is sufficient, so there is no new dependency.

## 11. Decisions and alternatives

| Decision | Taken | Rejected, and why |
|---|---|---|
| Mechanism | A new task per run | One sleeping `evergreen` brief: a bad run quarantines the schedule itself. This departs from the loop-tasks spec, which calls `evergreen` the seed of scheduling |
| After a failed run | Schedule becomes `paused` until the run succeeds or the operator re-activates it (operator) | Carrying on at the next slot: repeats the spend every night |
| Missed slots | Fast-forward to one run (operator) | Running all: a burst of near-identical paid runs. Running none: a suspended VM would silently skip work |
| Rule and position | The schedule file | Postgres: position and brief could not be committed together, and it would be lost without a DSN |
| Run history | Postgres, linked by a column | Listing runs in the schedule file: duplicates attempts and adds commits |
| Management surface | A tab in the playlist's Up Next | A global Schedules screen: separates a schedule from the repo and workers it depends on. The playlist info page: hides daily controls behind settings |
| Creating and editing | One task form with a *Repeat* setting (operator) | A separate scheduled-task form or menu item: two forms to keep in step, and no natural way to convert |
| Unscheduling with an open run | The run becomes the task | Adding a new task beside it: the same work would run twice |
| Timezone | Stored per schedule | One global setting: changing it would silently move every schedule |
| Rule format | Short phrases | Cron: needs a parser, is hard to read, and cannot express every interval |
| Interval grid | Fixed from `anchor` | From the last completion: drifts, and stalls behind a waiting run |

The file format and run names are the one-way doors: they are committed to the content store and copied into history.
Everything else can change later without migrating data.

## 12. Invariants touched

- **Pull-based routing:** unchanged. The manager adds work to a queue and never pushes it.
- **Task state in the manager's store; briefs on disk:** respected. The engine writing position and status into a file follows the existing engine-owned workflow keys in briefs.
- **Content-store writes** by the duty and the new endpoints go through the tasks-repo executor, so an edit and a firing cannot overwrite each other.
- **One DSN, one schema:** one reversible migration, mirrored in the SQLite fallback.
- **UI-first:** every operation is available in the manager UI.

## 13. Acceptance criteria

1. Each row of the table in §5 can be created in the UI, and its preview shows the correct next three slots.
2. A schedule created in the `longitude` playlist produces tasks only in that playlist, using its repo and worker routing.
3. When a slot passes, exactly one task appears at the front of a manually ordered playlist, badged "scheduled".
4. With a schedule paused across five slots, re-activating it creates one task; the next appears at the next slot.
5. The same holds when the manager is stopped across five slots and restarted.
6. Re-activating a schedule when no slot was missed creates nothing.
7. When a run fails, its schedule shows "Paused: last run failed" with a link, creates no further tasks, and the task keeps its own failed state.
8. Re-activating while that task is still failed is refused, with the option to delete it and continue.
9. A run that changes nothing shows as "no changes" in History, disappears from Up Next, and leaves the schedule active, however many times in a row it happens.
10. With red CI or a paused playlist, at most one run waits, and the schedule shows what it is waiting for.
11. Restarting the manager at any moment never produces two runs for one slot.
12. Setting the manager's clock back creates no repeated run.
13. Renaming a playlist keeps its schedules, their position and their run history.
14. Deleting a schedule leaves its open run and past history in place.
15. Without Postgres, schedules still fire correctly after a restart; only history is lost.
16. "+ Add" has one "New task…" entry; saving it creates a task with *Repeat* at *Never* and a schedule otherwise.
17. Setting *Repeat* on a queued task removes it from Up Next, adds it to Scheduled with the same title, brief and settings, and creates no run until the next slot.
18. Setting *Repeat* to *Never* leaves exactly one task and no schedule, whether or not a run was open.
19. Converting a task to a schedule and back preserves its title, brief, notes and settings.
20. Every setting chosen in the form is present in the created task or schedule, including model and automerge.
21. When the automatic retry of a failed run succeeds, its schedule becomes active again without the operator.
22. Deleting the failed run, or a success after the operator chose *Keep paused*, leaves the schedule paused.
