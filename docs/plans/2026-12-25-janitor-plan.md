---
status: validating
date: 2026-12-25
---

# Janitor: implementation plan

> **For agentic workers:** execute with the `implement` skill, task by task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** each playlist can have a scheduled code review whose findings wait in FINDINGS until the operator promotes or removes them.

**Spec:** `docs/specs/2026-12-25-janitor-spec.md`. Section numbers below refer to it.

**Architecture:** the Janitor is a schedule with the reserved id `_janitor`, so the existing reconciler duty fires it.
At dispatch the manager picks inventory rows and puts them in the work order; the worker reviews a throwaway checkout and returns a report in its submit request.
The manager records the report as files under `<queue>/janitor/` in one tasks-repo commit, and promoting a finding moves its file into the queue.

**Model tiers:** every task is `mechanical`, because its code and tests are given in full. Two reviews are `judgment`: Task 2, which changes the submit path that every task uses, and Task 3, which refactors the schedule endpoints. If a patch no longer applies and has to be redone by hand, that task is `judgment` too.

## The code is in the patches

Each task's complete code and tests are in `docs/plans/2026-12-25-janitor-patches/`, one patch per task.
They were built and run while writing this plan, and they apply in order on top of `fc3a641`.

- If `git apply --check` is clean, apply the patch and read it as you go.
- If `main` has moved and it is not, make the change by hand from the patch. The *Why* notes here say which details matter.

What was checked:

- With all five patches applied, ruff is clean and the full Python and UI suites pass.
- The steps below were run in order. Each task's check failed before its code was applied and passed after it.
- In a headless browser against a throwaway manager: folding, selecting, dragging, promoting, removing and editing findings; turning the Janitor on and off; changing settings; the inventory; the Scheduled tab; and changing the repository.

What was not checked:

- **A run by a real agent.** The tests replace the agent with a script that writes a report. Whether a model follows the standing instructions well is known only after the first real run.
- A worker on a second machine. The tests use two worker identities on one host.
- In a browser: the failed-run notice with *Resume*, the History panel of a Janitor run, and the Stats card. Each has an automated test.

## What changed from the patches

The reviews of Tasks 2 and 3 found faults in the patches, so the code on `main` differs from them:

- Turning the Janitor off works after a failed run, and *Resume* cannot turn it on.
- *Rescan* turns the Janitor off when it changes a playlist's repository.
- After a repository change, a waiting run is held until the operator settles the inventory, and the report of a run in progress is refused.
- An inventory of the wrong form holds only the Janitor's run. Before, it stopped every worker poll that reached it.
- The recording job checks again that the attempt is still running, and writes nothing if the inventory cannot be updated.
- A refused switch-on no longer deletes the failed run.

## Global constraints

- Work in one worktree and squash-merge once, after Task 6. Before Task 5 the feature cannot be turned on from the UI, which rule 2 of `AGENTS.md` forbids on `main`.
- Never run `just manager`, `just worker` or `just stop`.
- Every change to a janitor file, and its commit, is **one** tasks-repo executor job.
- A finding never leaves FINDINGS except through *Promote*, *Remove* or auto-promote. No run, and no reading or editing, may drop one.
- `/api/janitor` is the only door for changing the Janitor. The `/api/schedules` endpoints refuse `_janitor`, so its limit and settings cannot be bypassed.
- No new dependencies and no database migration.

## Files

| File | Responsibility | Task |
|---|---|---|
| `src/nightshift/janitor.py` (new) | Settings, inventory, findings, report checking and recording, the open-work limit; no HTTP | 1 |
| `src/nightshift/schedules.py`, `repo_tasks.py`, `task_files.py` | The reserved id; the keys a finding keeps | 1 |
| `src/nightshift/assets/prompts/janitor.md`, `janitor-report.md` (new) | The standing instructions (§8); the report format | 2 |
| `src/nightshift/worker/execute.py`, `loop.py`, `client.py`, `prompts.py` | The read-only run | 2 |
| `src/nightshift/lifecycle.py`, `transitions.py` | The report in the outcome; the transition that records it | 2 |
| `src/nightshift/manager/api_worker.py`, `work_orders.py`, `scheduler.py`, `registry.py`, `reconciler.py`, `wire.py` | Dispatch, worker support, recording, the limit when firing | 2 |
| `src/nightshift/config/manager.py`, `docs/user/configuration-reference.md` | `janitor_model` | 2 |
| `src/nightshift/manager/api_janitor.py` (new) | The endpoints of §11 | 3 |
| `src/nightshift/manager/api_schedules.py`, `api_operator.py`, `api_playlists.py` | Shared write and re-activation; a new repository turns the Janitor off | 3 |
| `src/nightshift/assets/ui/findings.js` (new) | The FINDINGS section, folding, the finding page, a run's History panel | 4 |
| `src/nightshift/assets/ui/analytics.js`, `manager/views.py` | Stats keeps Janitor runs apart | 4 |
| `src/nightshift/assets/ui/janitor.js` (new) | The Janitor section of the info page; its row in the Scheduled tab | 5 |
| `src/nightshift/assets/ui/app.js`, `schedules.js`, `index.html`, `style.css` | Where those attach | 4, 5 |
| `tools/janitors/` (deleted), `ARCHITECTURE.md`, `docs/user/setup-guide.md` | One meaning for "Janitor"; docs | 6 |

## How to run each task

```bash
export PYTHONPATH=$PWD/src:$PWD/tests      # a worktree otherwise tests the main checkout's code
PY=/home/claude/workspaces/nightshift/.venv/bin/python
P=docs/plans/2026-12-25-janitor-patches
```

For each task `N` from 1 to 5:

- [ ] Apply only its tests: `git apply --include='tests/*' $P/N-*.patch`
- [ ] Run the task's check and see it fail for the reason given.
- [ ] Apply the rest: `git apply --exclude='tests/*' $P/N-*.patch`
- [ ] Run the check again, then `$PY -m ruff check src tests`. Both pass.
- [ ] Commit with the message given.

`addopts` already has `-q`, so adding another hides the pass count. Go by the exit code.

---

### Task 1: The files

Patch: `1-files.patch`. Spec §4, §5, §6, §7 (checking and recording), §9.

**Produces** (all in `nightshift.janitor`; `root` is the content store, `rel` a queue directory such as `"main"`):

```python
JANITOR_ID = "_janitor"; DEFAULT_RULE; LIMITS      # LIMITS: key -> (default, low, high)
class DamagedFile(ValueError)                      # a janitor JSON file that cannot be read
read_settings(root, rel) -> Settings
save_settings(root, rel, changes, *, now, on=None, schedule=None, timezone=None,
              repo=None, new_inventory=False) -> str | None   # the first run's name, if queued
turn_off(root, rel) -> bool
inventory(root, rel) -> {"repo": str | None, "rows": [...]}
choose_rows(rows, count) -> list[dict]
edit_inventory(root, rel, *, rows, removed) -> None
findings(root, rel) -> list[dict]; read_finding; edit_finding; reorder_findings
promote(root, rel, names, *, before=None) -> list[str]; promote_all(root, rel)
remove(root, rel, names, *, now); forget_removed(root, rel); removed_count(root, rel)
open_work(root, rel) -> {"findings": int, "queued": int}; limit_reason(root, rel) -> str | None
fire(root, rel, schedule_id, now) -> str | None; run_now(root, rel, now) -> str
work_block(...) -> dict; persisted_block(block) -> dict; attempt_block(stored) -> dict | None
read_report(directory) -> dict; check_report(report, block) -> Report    # ValueError refuses it whole
record(root, rel, *, run_id, task, block, report, now)
is_run(meta) -> bool; filed_work(root, repo) -> list[dict]     # what the prompt lists as already filed
runs_per_day(rule) -> float; host_timezone() -> str; last_run(root, rel) -> dict | None
```

None of these commit; the caller does.

- [ ] Check: `$PY -m pytest tests/test_janitor.py tests/test_schedule_import.py tests/test_schedules.py`. Fails first with `cannot import name 'janitor'`.
- [ ] Commit: `janitor: the files, the choice of rows and the report check`

**Why it is built this way**

- The settings are read from `schedules/_janitor.md` at dispatch, not copied into the run's brief. A change therefore applies to a run already waiting.
- `record` is keyed on the attempt's id, so replaying it after a crash does nothing. It writes the finding files, then `findings.json`, then `inventory.json`, then promotes. A crash between two of these can leave findings that the index does not mention; the run's next attempt clears them and files its own.
- `inventory.json` holds the repository its rows describe. A missing repository counts as a match, which lets longitude's rows be committed by hand (§12).
- Rows are compared without a trailing slash, so `src/a/` and `src/a` are one row.
- The open-work limit lives here, not in `schedules.py`, because counting findings from there would import in a circle.
- With auto-promote on, `save_settings` and `record` promote everything waiting, in the same job. That includes findings that need a decision; `promote` disables those.

---

### Task 2: The run

Patch: `2-runs.patch`. Spec §3, §7, §8.

**Consumes:** `work_block`, `persisted_block`, `attempt_block`, `read_report`, `check_report`, `record`, `fire` from Task 1.

**Produces:** the `janitor` part of the work order; `Outcome.janitor`, the report in the submit request; the worker feature `janitor`; the setting `janitor_model`; the test helpers in `tests/_janitor.py`.

- [ ] Check: `$PY -m pytest tests/test_janitor_runs.py tests/test_lifecycle.py`. Fails first because no work order carries a janitor block, and on the missing `janitor` key in the submit payload.
- [ ] Commit: `janitor: runs that review rows and return findings`

**Why it is built this way**

- The agent writes a directory, `report.json` and `findings/*.md`, and the worker assembles the report from it. Briefs inside JSON strings are a common source of broken reports.
- The format is a separate file, `janitor-report.md`, that belongs to the worker. An operator's own `.nightshift/prompts/janitor.md` replaces the instructions without being able to break the format.
- Work already filed goes to the agent as a file, because the list can be long. The report is limited to 256 KB.
- The rows and the finding limit given to a run are kept on its attempt, in the existing `workflow` column. The manager checks the report against those, not against settings that may have changed since.
- The report is recorded before the attempt is marked finished, after confirming that it still belongs to that worker. If the manager is down when a worker submits, the attempt expires and its rows are reviewed again.
- A damaged inventory holds the run as blocked at dispatch, with the reason, instead of starting a survey over it.
- `janitor_model` takes effect on a manager restart, like `planner_model` beside it. After that it applies to a run already waiting. The Settings page is built from the config model, so the field needs no UI code.

---

### Task 3: API

Patch: `3-api.patch`. Spec §5, §11.

**Consumes:** Task 1's functions.

**Produces:** the endpoints in §11. `GET /api/janitor`, and every change made there except *Run now*, returns the same state:

```text
{on, unavailable, repo, timing, settings, limits, inventory: {repo, rows},
 pace: {runs_per_day, days} | null, open: {findings, queued}, removed, last_run}
```

`GET /api/findings` returns `{findings, on, timing, auto_promote, last_run}`.
Two refusals, both 409, carry a question for the UI: `failed_run` (send `delete_failed_run: true` to go on) and `inventory_repo` (send `new_inventory: true` or `false`).

- [ ] Check: `$PY -m pytest tests/test_janitor_api.py tests/test_schedules_api.py tests/test_schedules_manager.py`. Fails first with `Method Not Allowed`.
- [ ] Commit: `janitor: endpoints for settings, inventory and findings`

**Why it is built this way**

- `ScheduleOps` in `api_schedules.py` shares the existing write job, the view and the failed-run check with the new endpoints, so there is one copy of each.
- An inventory edit is sent as changes, not as the whole list. A run can add rows while the page is open, and they must survive the save.
- The playlist page and the main queue's settings change a repository through one shared function, which also turns the Janitor off in the same commit.
- *Run now* at the open-work limit is refused with the reason. Otherwise it would be a way around the limit.

---

### Task 4: FINDINGS in Up Next

Patch: `4-findings-ui.patch`. Spec §9, §10.

**Consumes:** `/api/findings…` from Task 3.

**Produces** (globals in `findings.js`): `JANITOR_ID`, `namedQueue(queue)`, `smallBadge(text, title, cls)`, `openTaskIn(task, queue)`; in `schedules.js`, `openActionMenu(anchor, entries)`; in `app.js`, `markdownField(label, value, id, {rows, placeholder})`.

- [ ] Check: `node --test tests/ui/` and `$PY -m pytest tests/test_nightshift_manager.py`. The first fails on the missing `findings.js`.
- [ ] Open a throwaway manager in a browser, never the operator's. Serve `create_app(build_workspace(...), store=SqliteStore())` with uvicorn on a free port, after filing findings with `janitor.record`.
- [ ] Fold each section and reload: both stay as they were.
- [ ] Select two findings and drag them between two tasks: they land there in order. One that needs a decision arrives disabled.
- [ ] Open a finding, go back: it is still there.
- [ ] Open a finished Janitor run in History, if the throwaway manager has one: it lists the rows it reviewed and links to its findings.
- [ ] Commit: `janitor: FINDINGS section, finding page and Stats card`

**Why it is built this way**

- Requests here always name their playlist. An omitted `?queue=` means "the focused one" to the server, which may not be the one on screen.
- Selecting in one section clears the other, and folding clears the selection, so Delete never acts on a row out of sight.
- Stats counts Janitor runs on a card of their own. They land nothing, so counting them as tasks would lower the land rate and raise the cost per change.
- `.queue-tabs` gets `flex: none`. Without it, the Up Next / Scheduled switch shrinks to a blank line whenever the page is taller than the window. That fault is already on `main`, and FINDINGS would make it common.

---

### Task 5: Settings and inventory

Patch: `5-settings-ui.patch`. Spec §5, §6, §10.

**Consumes:** `/api/janitor…` from Task 3, and Task 4's globals.

- [ ] Check: `node --test tests/ui/`. Fails first on the missing `janitor.js`.
- [ ] In the throwaway manager, open the info page of a playlist with no repository: the switch is disabled and says why.
- [ ] On one with a repository, change *Areas per run* and turn the Janitor on: the setting is saved and a run is queued.
- [ ] Turn *Auto-promote* on with findings waiting: it says how many it promotes, and after Save FINDINGS is empty.
- [ ] Change the repository: the Janitor is off, and turning it on asks about the inventory.
- [ ] In the Scheduled tab, *Pause* and the row's click behave as in §10, and its menu has no *Delete…*.
- [ ] Commit: `janitor: settings and inventory on the info page`

**Why it is built this way**

- The switch, the buttons and inventory rows act at once; the other settings wait for the page's *Save*. An action saves pending settings first, so *Run now* uses what is on screen.
- *Save* sends the Janitor's changes before the playlist's own. A rename moves its folder, and a new repository turns it off.
- Only changed settings are sent, so a page left open cannot undo another change.
- `timingInputs` is taken out of the task form's *Repeat* control, so there is one set of timing inputs. The Janitor leaves out *Never* and *If nothing changes*, which do not apply to it.

---

### Task 6: Docs, and one meaning for "Janitor"

`tools/janitors/` is an unused design for a different thing: agents that open pull requests from CI.
Its `just janitors-up` and `janitors-down` recipes do not exist, and nothing refers to the folder except `ARCHITECTURE.md`.
The operator approved deleting it (§16).

- [ ] Check that nothing uses it: `git grep -n "tools/janitors\|janitors-up" -- ':!tools/janitors' ':!docs'` prints nothing. If it prints something, stop and report it.
- [ ] `git rm -r tools/janitors`
- [ ] In `ARCHITECTURE.md`, replace `the end-to-end smoke driver + maintenance janitors` with `the end-to-end smoke driver`.
- [ ] In the *Shared core* table of `ARCHITECTURE.md`, after the `schedules.py` row, add:

```markdown
| `janitor.py` | The Janitor: a playlist's scheduled code review. Its settings (`schedules/_janitor.md`), inventory and findings (`<queue>/janitor/`), the choice of rows, checking and recording a report, and promotion. A run lands nothing; its report comes back in the submit request |
```

- [ ] In `docs/user/setup-guide.md`, before `## Add a second worker`, add:

```markdown
### 9. Review the code on a schedule

Each playlist has a *Janitor*, which is off until you turn it on in the playlist's info page (Playlists → the playlist → *Get info*).
Its first run lists what is worth reviewing in the repository. Each later run reviews the part that has waited longest and lands nothing.

What it finds waits under *FINDINGS* on Up Next, and stays there until you act on it.
*Promote* or drag a finding to UP NEXT to make it an ordinary task, or remove it, and the Janitor will not report it again.
With *Auto-promote* on, findings go straight to UP NEXT. Those that need a decision from you arrive disabled.

The schedule, the number of areas and findings per run and the inventory are on the same page.
The model is *Janitor model* in Settings → Models, and changing it needs a manager restart.
```

- [ ] Set this plan to `status: validating`.
- [ ] Commit: `janitor: docs, and remove the unused tools/janitors`

## Landing

- [ ] In the worktree, run the full suite, ruff, and `node --test tests/ui/`.
- [ ] Squash-merge to local `main`, then remove the worktree and branch. Do not push.
- [ ] Tell the operator to restart the manager **and every worker**. A worker still on the old code gets no Janitor runs; if all are old, the run waits and says so.
- [ ] The first real run is the test this plan could not make. Ask the operator to turn the Janitor on for one playlist with *Auto-promote* off, and read the survey and the first findings with them before moving longitude over (§12), which is separate work in that repo.

## Acceptance

| Spec §15 | Covered by |
|---|---|
| 1 | `test_the_first_switch_on_is_one_commit_and_a_survey`, `test_survey_then_sweeps_by_two_workers` |
| 2 | `test_it_needs_an_available_repo`, `janitor.test.mjs` |
| 3 | `test_survey_then_sweeps_by_two_workers`, `test_the_oldest_rows_are_chosen_and_never_swept_is_oldest` |
| 4 | `test_findings_are_ordered_edited_promoted_and_removed`, `test_a_promoted_finding_runs_as_an_ordinary_task` |
| 5 | `test_survey_then_sweeps_by_two_workers`, on one host; across machines by hand |
| 6 | `test_survey_then_sweeps_by_two_workers`, which compares every ref in the target repo; that the agent opened no pull request, by hand after the first real run |
| 7 | `test_survey_then_sweeps_by_two_workers` |
| 8 | `findings.test.mjs`, Task 4 browser check |
| 9 | `test_promoting_several_keeps_their_order` |
| 10 | `test_promoting_before_a_task`, Task 4 browser check |
| 11 | `test_reorder_and_edit`, `test_findings_are_ordered_edited_promoted_and_removed` |
| 12 | `findings.test.mjs`, `test_findings_are_ordered_edited_promoted_and_removed` |
| 13 | `test_removed_findings_are_remembered_until_forgotten` and `test_the_prompt_says_what_to_review_and_what_is_filed` show that the agent is told; that it obeys, by hand |
| 14 | `test_auto_promote_is_one_commit`, `test_auto_promote_leaves_nothing_waiting`, `test_turning_auto_promote_on_promotes_what_waits` |
| 15 | `test_settings_are_saved_and_checked`, `test_the_prompt_says_what_to_review_and_what_is_filed` |
| 16 | `test_the_janitor_model_applies_to_a_waiting_run`; needs a manager restart, as for *Planner model* |
| 17 | `test_a_refused_report_fails_the_run_and_pauses`, `test_a_failed_run_pauses_it_and_resume_asks`, `janitor.test.mjs` |
| 18 | `test_a_due_janitor_waits_at_the_limit`, `test_run_now_is_refused_at_the_limit` |
| 19 | `test_a_crash_after_recording_neither_loses_nor_repeats`, `test_a_recording_cut_short_leaves_no_duplicates` |
| 20 | `test_a_worker_without_support_gets_no_janitor_run` |
| 21 | `test_renaming_the_playlist_keeps_it` |
| 22 | The API and run tests use the main queue; `test_it_works_in_another_playlist` covers a named one |
| 23 | `test_earlier_findings_stay_and_only_the_latest_are_new`, Task 4 browser check |
