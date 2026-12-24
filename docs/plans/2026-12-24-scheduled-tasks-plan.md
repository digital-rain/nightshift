---
status: validating
date: 2026-12-24
---

# Periodic and scheduled tasks: implementation plan

> **For agentic workers:** execute with the `implement` skill, task by task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** a task can repeat, by interval or at set times, from the same form that creates any task.

**Spec:** `docs/specs/2026-12-24-scheduled-tasks-spec.md`. Section numbers below refer to it.

**Architecture:** a schedule is a file, `<queue>/schedules/<id>.md`, holding a rule and a task template.
A reconciler duty turns each due slot into one ordinary task, which is dispatched, validated and landed like any other.
The task form saves either a task or a schedule, depending on its *Repeat* setting.

## The code is in the patches

Each task's complete code and tests are in `docs/plans/2026-12-24-scheduled-tasks-patches/`, one patch per task.
They were built and run together while writing this plan, and they apply in order on top of `c359e3b`.

- If `git apply --check` is clean, apply the patch and read it as you go.
- If `main` has moved and it is not, make the change by hand from the patch. The *Why* notes here say which details matter.

What was checked: with all six patches applied, ruff is clean, the full suite passes (1,418 tests), and the UI tests pass except one that already fails on `main`. The steps below were also run in order: each task's check failed before its code was applied and passed after it, with ruff clean. In a headless browser against a throwaway manager, creating, converting both ways and *Run now* worked without a script error.

What was not checked:

- The migration against a real Postgres. Only the in-memory store was used.
- A run executed by a real worker and agent.
- The Playlists marker, *Keep paused* and *Reset position* in a browser. The API behind each has an automated test.

## Global constraints

- Work in one worktree and squash-merge once, after Task 7. Before the UI exists the feature is unreachable, which rule 2 of `AGENTS.md` forbids on `main`.
- Never run `just manager`, `just worker` or `just stop`.
- Every write to a schedule file, and its commit, is **one** tasks-repo executor job. Writing outside the job and committing inside it, as older endpoints do, would let an edit and a firing overwrite each other.
- UI text says "queued", never "runs at". A schedule controls when work is queued, not when it starts.
- No new dependencies.
- `tests/ui/repo_import_select.test.mjs` already fails on `main` (`REPO_INBOXES is not defined`). It is unrelated; every other UI test must pass.

## Files

| File | Responsibility | Task |
|---|---|---|
| `src/nightshift/schedules.py` (new) | Rules, slot arithmetic, the schedule file, creating runs | 1 |
| `src/nightshift/task_files.py` | Shared brief rewriting; re-activation on success | 1 |
| `src/nightshift/assets/migrations/20261224000001_nightshift_attempt_schedule.sql` (new) | `attempts.schedule` | 2 |
| `src/nightshift/manager/store.py`, `store_sqlite.py`, `views.py`, `api_worker.py` | Record and filter by schedule | 2 |
| `src/nightshift/lifecycle.py`, `transitions.py`, `manager/api_worker.py` | "No changes" as success | 3 |
| `src/nightshift/manager/api_schedules.py` (new) | List, read, delete, pause, resume, run now, preview | 4 |
| `src/nightshift/manager/api_operator.py`, `api_playlists.py` | Saving the form; the Playlists marker | 4 |
| `src/nightshift/manager/reconciler.py`, `app.py`, `run_local.py` | The firing duty and its off switch | 5 |
| `src/nightshift/assets/ui/schedules.js` (new), `app.js`, `index.html`, `style.css` | *Repeat* and the Scheduled tab | 6 |

## How to run each task

```bash
export PYTHONPATH=$PWD/src:$PWD/tests      # a worktree otherwise tests the main checkout's code
PY=/home/claude/workspaces/nightshift/.venv/bin/python
P=docs/plans/2026-12-24-scheduled-tasks-patches
```

For each task `N`:

- [ ] Apply only its tests: `git apply --include='tests/*' $P/N-*.patch`
- [ ] Run the task's check and see it fail for the reason given.
- [ ] Apply the rest: `git apply --exclude='tests/*' $P/N-*.patch`
- [ ] Run the check again, then `$PY -m ruff check src tests`. Both pass.
- [ ] Commit with the message given.

---

### Task 1: Rules, slots and the schedule file

Patch: `1-schedule-files.patch`. Spec §4, §5, §6, §8.

**Produces** (all in `nightshift.schedules`; `root` is the content store, `rel` a queue directory such as `"main"`):

```python
parse_rule(text) -> Rule                    # ValueError with an operator-facing message
parse_timezone(name) -> ZoneInfo            # ValueError
next_slots(rule, zone, anchor, now, count=3) -> list[datetime]
list_schedules(root, rel) -> list[Schedule]
read_schedule(root, rel, id) -> Schedule    # FileNotFoundError
schedule_brief(root, rel, id) -> dict       # read_task's shape, for the form
create_schedule(root, rel, *, title, text, original, meta, rule, timezone, no_change, now) -> str
update_schedule(root, rel, id, *, changes, rule, timezone, no_change, now) -> None
task_to_schedule(root, rel, task, *, changes, rule, timezone, no_change, now) -> str
schedule_to_task(root, rel, id, *, changes) -> str
delete_schedule(root, rel, id) -> None
open_runs(root, rel) -> dict[str, OpenRun]  # by schedule id
fire(root, rel, id, now) -> str | None      # the run it created or adopted
run_now(root, rel, id, now) -> str          # ValueError if a run is open
pause / resume / pause_for_failure / resume_after_success / reset_position
```

None of these commit; the caller does.

- [ ] Check: `$PY -m pytest tests/test_schedules.py -q`. Fails first with `cannot import name 'schedules'`.
- [ ] Also run `tests/test_task_queue_files.py`, because `create_task` and `set_task_meta` were refactored.
- [ ] Commit: `schedules: rules, slots and the schedule file`

**Why it is built this way**

- `due_slot` looks only at the latest slot. That one choice gives the fast-forward behaviour everywhere: pause, downtime, suspend, an open run.
- `fire` re-checks everything, because the schedule can change between the duty's decision and the job running.
- If the brief for the slot already exists, `fire` adopts it. That is the crash between writing the brief and recording the slot.
- Re-activation lives in `drop_completed_task`, because every successful end goes through it: a land, a recovered land, a resolved conflict, a no-change success. Deleting a task goes through `delete_task`, so it does not re-activate.
- The resolver calls `drop_completed_task` from its own process, outside the executor. It already did so for briefs; the schedule write shares that small existing risk.
- `update_schedule` compares parsed rules, not their text. The form writes `every 1w` back as `every 7d`, and that must not reset the schedule's position.
- `import_task` strips the schedule keys, so a run copied to another playlist is an ordinary task there.

---

### Task 2: Run history

Patch: `2-run-history.patch`. Spec §3.

**Produces:** `store.create_attempt(..., schedule=None)`, `store.list_attempts(..., schedule=None)`, and `schedule` in the run view.

- [ ] Check: `$PY -m pytest tests/test_nightshift_store.py tests/test_nightshift_manager.py -q`. Fails first with `unexpected keyword argument 'schedule'`.
- [ ] Commit: `schedules: record which schedule created a run`

**Why:** `create_attempt` names its columns, so a manager on this code without the migration fails **every** dispatch, not just scheduled ones. See Landing.

---

### Task 3: A run that changes nothing can succeed

Patch: `3-no-change.patch`. Spec §7.

**Produces:** `SubmitPolicy.no_change_ok: bool = False`.

- [ ] Check: `$PY -m pytest tests/test_lifecycle.py -q`. Fails first with `unexpected keyword argument 'no_change_ok'`.
- [ ] Commit: `schedules: a run that changes nothing can succeed`

**Why:** it is set only for briefs with `kind: scheduled`. Ordinary tasks keep today's rule, where two empty runs quarantine the task.

---

### Task 4: API

Patch: `4-api.patch`. Spec §9, §10.

**Consumes:** Task 1's functions and Task 2's `list_attempts(schedule=)`.

**Produces:** the endpoints in §10; `api_schedules.run_failed(store, queue, schedule_id, run) -> bool`, used by Task 5; `schedules_failed` on each `/api/playlists` entry.

- [ ] Check: `$PY -m pytest tests/test_schedules_api.py -q`. Fails first on the missing `kind` in the create response.
- [ ] Commit: `schedules: API for saving, converting and managing`

**Why it is built this way**

- `disabled` in the form's payload means *paused* on a schedule. That makes disabled and paused carry across a conversion without extra fields.
- `run_failed` treats a `BLOCKED` hold as failure only if an attempt has finished **and** the reason is not in `UNROUTABLE_REASON_PREFIXES`. The manager also uses `BLOCKED` for "no capable worker", which is waiting.
- Attempts are looked up with queue `""` for main. `None` means every queue there, which would mix in another playlist's schedule of the same name.
- Re-activating through the form's Status control is refused while the run is still failed, exactly like the button.

---

### Task 5: Firing

Patch: `5-firing.patch`. Spec §6, §8.

**Consumes:** `schedules.fire`, `schedules.pause_for_failure`, `run_failed`.

**Produces:** the `schedules` reconciler duty; `Reconciler.clock`, which tests replace; `create_app(..., fire_schedules=True)`.

- [ ] Check: `$PY -m pytest tests/test_schedules_manager.py tests/test_reconciler.py tests/test_run_local.py -q`. Fails first because no run is queued.
- [ ] Commit: `schedules: queue due runs and pause on failure`

**Why it is built this way**

- The duty runs in the startup pass, before the API opens, so a restart cannot race a worker.
- Each schedule is isolated: one unreadable file is logged and the rest still fire.
- `run_local` starts a whole manager on the real content store, so it passes `fire_schedules=False`.

---

### Task 6: UI

Patch: `6-ui.patch`. Spec §9.

**Consumes:** the endpoints from Task 4.

- [ ] Check: `node --test tests/ui/`. Fails first on the missing `schedules.js`. Afterwards only `repo_import_select` fails.
- [ ] Open a throwaway manager in a browser, never the operator's. Serve `create_app(build_workspace(...), store=SqliteStore())` with uvicorn on a free port.
- [ ] Create a schedule with *At…* and some weekdays; the "Next" line matches them.
- [ ] Open it from the Scheduled tab, set *Never*, save: one task, no schedule.
- [ ] Open a queued task, set *Every…*, save: it moves to the Scheduled tab.
- [ ] *Run now* puts a badged task at the top of Up Next, and its form shows "Created by …".
- [ ] Mark a run failed: the row reads "Paused: last run failed", *Keep paused* appears in its menu, and the Playlists screen shows the marker (use a playlist, not the main queue).
- [ ] Commit: `schedules: Repeat in the task form and the Scheduled tab`

**Why:** `schedules.js` loads before `app.js` and uses its globals only when called. `task_form_payload.test.mjs` checks that every key the form sends is declared by the server, which is the mistake that used to lose settings on create.

---

### Task 7: Docs

- [ ] In `docs/user/setup-guide.md`, before `## Add a second worker`, add:

```markdown
### 8. Repeat a task

Set *Repeat* in the task form to run a task on an interval or at set times.
It then appears under *Scheduled* on that playlist's Up Next screen, and each time it is due it queues an ordinary task there.

If a run fails, the schedule pauses until that run succeeds or you re-activate it.
If runs were missed, one run catches up.
```

- [ ] In the component table of `ARCHITECTURE.md`, after the `auto_import.py` row, add:

```markdown
| `schedules.py` | Schedules: the rule grammar and slot arithmetic, the `<queue>/schedules/<id>.md` file, and the ordinary task each due slot creates. The reconciler decides when; this module does the writing |
```

- [ ] Set this plan to `status: validating`.
- [ ] Commit: `docs: scheduled tasks`

## Landing

- [ ] Run the full suite and ruff in the worktree, and `node --test tests/ui/`.
- [ ] Squash-merge to local `main`, then remove the worktree and branch. Do not push.
- [ ] Run `just migrate` from the primary checkout.
- [ ] Tell the operator to restart the manager, **after** the migration. In the other order every dispatch fails.
- [ ] The worker needs no restart: it uses none of the changed functions, and the manager starts the resolver as a fresh process.

## Acceptance

| Spec §13 | Covered by |
|---|---|
| 1 | `test_next_slots_for_each_requested_rule`, `task_form_payload.test.mjs`, Task 6 browser check |
| 2 | By hand: create one in the `longitude` playlist |
| 3 | `test_a_due_schedule_queues_one_committed_run` |
| 4, 5, 6 | `test_five_slots_missed_while_paused_…`, `…_while_stopped_…`, `test_missed_slots_fast_forward_to_one_run` |
| 7, 21 | `test_a_failed_run_pauses_and_its_retry_reactivates` |
| 8 | The same test, and `test_reactivating_can_delete_the_failed_run` |
| 9 | `test_a_run_that_changes_nothing_succeeds_every_time` |
| 10 | `test_waiting_for_a_worker_does_not_pause`; red CI by hand |
| 11, 12 | `test_a_run_written_before_a_crash_is_adopted`, `test_a_clock_set_back_does_not_repeat_a_run` |
| 13 | By hand: rename a playlist that has a schedule with past runs |
| 14 | `test_deleting_a_schedule_keeps_its_open_run` |
| 15 | `test_five_slots_missed_while_stopped_give_one_run`, which restarts on an empty store |
| 16, 17, 18 | `test_the_form_converts_both_ways`, `test_unscheduling_with_an_open_run_leaves_that_one_task` |
| 19 | `test_task_to_schedule_and_back_keeps_the_brief` |
| 20 | `task_form_payload.test.mjs` |
| 22 | `test_deleting_the_failed_run_leaves_it_paused`, `test_the_operators_pause_is_never_lifted` |
