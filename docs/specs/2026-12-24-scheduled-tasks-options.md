# Nightshift — Periodic and scheduled tasks: options

**Subject:** How to run tasks on an interval (hourly, daily, weekly) and at repeating points in time (5pm daily; midnight Mon/Wed/Fri; 2pm on the 3rd of each month).
**Status:** Decided 2026-12-24: option A. `2026-12-24-scheduled-tasks-spec.md` is the design of record and overrides §3–§5 where they differ.
**Relationship:** `2026-07-04-loop-tasks.md` repeats a task until it is done; this repeats a task by time. The arena record is `2026-12-24-scheduled-tasks-options.arena-note.md`.

Paths are relative to `src/nightshift/`.

## 1. What the code constrains

- **A schedule controls when work is queued, not when it starts.** Workers pull, and queue pauses, a red-CI hold, worker capability and queue order still apply (`manager/api_worker.py`, `worker_poll`).
- **A run that changes nothing counts as a failure.** `transitions._no_change_transition` runs the failure ladder: the brief is marked failed, and at the default `quarantine_threshold` of 2 a second empty run quarantines it. A clean nightly audit would be stopped, so every option needs a change here.
- **`next_eligible_at` cannot hold a schedule.** It belongs to retry backoff, and landing, retry and release all clear it.
- **`evergreen` is not a schedule.** The brief survives landing and is immediately eligible again.
- **Nothing runs on a clock today.** `spawn_daily` is a CLI nobody triggers, and the `repeat` mode and `repeat_interval` are stored but never acted on.
- **The host clock is unreliable.** This VM has fallen hours behind and then jumped forward, so firing must tolerate both.

## 2. Options

The options differ in what the clock acts on.

| | A. New brief per run | B. One sleeping brief | C. Scheduled queue | D. External clock |
|---|---|---|---|---|
| Clock acts on | a saved schedule, which creates an ordinary brief | one permanent brief, hidden until due | a queue, opened and closed | nothing inside Nightshift |
| State | schedule files in the content store | brief frontmatter plus a new Postgres column | queue `config.json` and `queue_state` | systemd, cron or CI files |
| Expresses the request | fully | fully | no: it gates work but creates none | fully |
| One bad run | affects that run; the schedule shows why it is held | quarantines the schedule itself | n/a | next call collides or stacks |
| Visible in the UI | yes | yes | yes | no, which breaks the UI-first rule |
| Size | largest | medium | medium | almost none |
| Best for | audits, upkeep, reports | one standing chore | "drain this backlog overnight" | a stopgap |

**A. New brief per run.**
A reconciler duty copies a template into the queue when it comes due.
Each run has its own name, branch, counters and history, and dispatch and landing are unchanged.
Touches: new `schedules.py` and `manager/api_schedules.py`; `manager/reconciler.py`, `manager/app.py`, `manager/api_worker.py`, `lifecycle.py`, `transitions.py`, `run_local.py`, `assets/ui/`.

**B. One sleeping brief.**
`evergreen` gains a rule, and `worker_poll` skips the brief until it is due.
It is the smallest concept and can never overlap itself, but every run shares one (queue, task) identity.
Touches: `manager/api_worker.py`, `transitions.py`, `manager/store.py`, `manager/store_sqlite.py`, a migration, the task editor.

**C. Scheduled queue.**
The manager unpauses a queue at a set time and pauses it again when the window ends.
It answers "when may this queue run?", and must never override an operator or failure pause.
It is a compatible later addition to A.
Touches: `queue_config.py`, `manager/reconciler.py`, `manager/api_operator.py` transport, UI.

**D. External clock.**
A systemd timer calls `POST /api/tasks`, or a repo's CI commits a brief into `.tasks/<host-queue>/` for auto-import.
Both work today, with no overlap rule and with the empty-run problem unsolved.
Touches: none.

## 3. Recommendation: A

### Schedule file

`<queue>/schedules/<id>.md` in the content store.
Queue scans read only top-level `*.md`, so a template is never dispatched, and renaming or deleting a queue carries its schedules along.

```markdown
---
title: Dependency audit
schedule: mon,wed,fri at 00:00
timezone: Pacific/Guam
enabled: true
priority: 2
model: auto
---

Audit dependencies and fix anything with a published advisory.
```

| Request | `schedule` value |
|---|---|
| Hourly / daily / weekly period | `every 1h` / `every 1d` / `every 7d` |
| 5pm every day | `daily at 17:00` |
| Midnight Mon, Wed, Fri | `mon,wed,fri at 00:00` |
| 2pm on the 3rd of each month | `monthly on 3 at 14:00` |

- **Periodic** rules count fixed elapsed time from an engine-written `anchor`, so a late run does not shift later ones. The minimum is 15 minutes.
- **Scheduled** rules are wall-clock times in the schedule's own `timezone`.
- Days 29–31 run on the last day of a shorter month. A time skipped by daylight saving runs just after the gap, and a repeated time runs once.
- `max_late: 2h` is optional: a run later than that is dropped instead of caught up.
- `no_change: failure` is optional, for jobs that must always produce a diff.
- `evergreen`, `loop`, `split`, `autosplit`, `workflow` and attachments are rejected in the first version.
- `zoneinfo` from the standard library is enough, so there is no new dependency.

### Fire state

The engine writes `anchor`, `last_slot` and `last_task` into the schedule file, following the `ENGINE_META_KEYS` precedent in `task_files.py`.
This needs no migration, survives running without Postgres, and lets the brief and the position be committed together.

`last_slot` is written only when a brief is created, or when the schedule is created, re-enabled or given a new rule.
"Held" and "missed" are computed for display rather than stored, so a held hourly schedule adds no commits.

### Firing

A reconciler duty runs each tick, before hold set/clear, for every enabled schedule in every enabled queue:

1. Compute `slot`, the latest due time at or before now. If `slot <= last_slot`, stop.
2. If `max_late` is set and exceeded, stop.
3. If a brief from this schedule is still in the queue, stop. If that brief is for this same slot, a crash interrupted step 4: repair the order entry and `last_slot`.
4. In one tasks-repo executor job: re-read the schedule, write `<id>-<slot in UTC>.md`, add it to the queue order, set `last_slot`, and commit.

Only the latest slot is considered, so any backlog collapses into one run.
The brief carries `kind: scheduled` and `schedule: <id>`; `kind` already reaches the attempt row and History.
In a manually sorted queue it goes to the front, because appending would leave a 5pm job behind the whole backlog.

### Empty runs

Add a `SubmitPolicy` flag that makes `_no_change_transition` record `NO_CHANGE`, reset progress, clear any hold and drop the brief, without arming the failure watch.
Set it at both places that build a `SubmitPolicy`: the submit handler (`manager/api_worker.py`) and mid-land recovery (`manager/reconciler.py`).
Errors, failed validation and blocks keep today's handling.
The cost is that an agent which wrongly gives up looks successful.

### When things go wrong

| Situation | Behaviour |
|---|---|
| Manager down, VM suspended, or clock jumps forward | One catch-up run, or none past `max_late` |
| Clock hours behind | Runs late; the existing clock-skew banner explains why |
| Clock steps backward | Nothing repeats, because `last_slot` only moves forward |
| `last_slot` is in the future after a bad clock | The row shows a warning with a Re-arm action |
| Queue paused, CI red, or no capable worker | One brief waits; nothing stacks |
| Run failed, blocked or quarantined | The schedule is held and links to that brief; once it is resolved, the latest slot runs |
| Invalid rule | That schedule shows the error; others continue |
| `run_local.py` | The duty is off, because its temporary manager uses the real content store |

### Operator surface

- A **Schedules** list with title, queue, rule in words, next time with zone, last result, and what is holding it.
- Create, edit, enable, delete, and **Run now**, which is refused while a run is open and leaves `last_slot` alone.
- An editor with Every and At modes that previews the next three times, computed by the server.
- A "scheduled" badge on Queue and History rows.
- Wording is "Queued at 17:00", never "Runs at 17:00".

### Dead settings

`max_concurrent_queues`, `max_nights_before_parking` and `scheduled_models_allow` have no effect on the manager and should be retired.
`max_per_day` is equally inert; it could become a real daily cap on scheduled briefs.

## 4. Slices

1. All rule forms, the firing duty, empty-run handling, the `run_local.py` guard, and the Schedules list with create, edit, enable, delete, Run now and preview. This covers every example in the request.
2. "Make recurring" on an existing task, per-schedule history, a notice when a schedule is held, the daily cap, and removal of the dead settings.
3. Workflows and attachments in schedules, and option C if run windows are wanted.

Slice 1 needs tests for month ends, daylight saving, clock steps in both directions, the crash window, and empty runs on both submit paths.

## 5. Decisions for the operator

1. **Should a failed run hold its schedule?** Recommended: yes. It caps spend and makes the problem visible, but a nightly job stays stopped until someone looks.
2. **Should missed runs catch up by default?** Recommended: yes, once, because this VM suspends.
3. **Should fire state live in the schedule file or in Postgres?** Recommended: the file, for the reasons in §3. Postgres matches the usual split of coordination state, but needs a migration and a claimed/created record to survive a crash between two stores.
