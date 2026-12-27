---
status: approved
date: 2026-12-25
---

# Nightshift — Janitor

**Subject:** A built-in, scheduled code review for each playlist, whose findings wait for the operator before they become tasks.
**Relationship:** builds on `2026-12-24-scheduled-tasks-spec.md` (firing) and `docs/implemented/2026-07-16-workflows.md` (runs that return a document instead of a commit).
**Extended by:** the Quant review (2026-12-27), a second reviewer with its own schedule, settings, inventory and model, whose findings share FINDINGS (`Reviewer` in `janitor.py`).
**Replaces:** the `sniffer` skill and `sniffer-sweep` schedule in the longitude repo (§12).

Paths are relative to `src/nightshift/`.
"Playlist" includes the main queue throughout.

## 1. Problem and goals

A codebase built by a task queue drifts, because each task sees only its own slice.
The same concept is implemented more than once, dead code stays, and weak tests go unnoticed.
Longitude has a skill, `sniffer`, that reviews one area at a time and files tasks for what it finds.
It has three limits:

- It exists only in that repo.
- Its findings enter Up Next directly, with no review by the operator.
- Its settings are spread over a skill, a schedule and a file in the repo.

Goals, in the operator's words:

1. "the sniffer standing instructions"
2. "making the UP NEXT section of the Up Next page collapsable"
3. "adding another collapsable section 'FINDINGS' in the Up Next page with the findings from the latest janitor run in that queue (embargoed)"
4. "operator can select (multi-select) and 'promote' the FINDINGS tasks to the Up Next"
5. "operator can drag tasks from FINDINGS to UP NEXT"
6. "operator can reorder tasks in FINDINGS (for completeness)"
7. "operator can remove/delete tasks in FINDINGS"
8. "operator can 'promote all' tasks in FINDINGS"
9. "operator can 'clear all' tasks in FINDINGS"
10. "operator can select 'auto-promote' on the FINDINGS/Janitor tasks (from the queue info page in Playlists) for each queue"
11. "operator can turn on/off the janitor in the queue info page in Playlists for each queue"
12. "operator can modify the schedule for the janitor in the queue info page for each queue"
13. "operator can modify other parameters for the janitor for each queue (# tasks per run, etc)"
14. "operator can change the model used by the janitor in Settings/Models (in Manager)"
15. "enabling janitor needs to setup the inventory and any directories in the target repo/queue -- which should be under revision control so shared"

Non-goals:

- Fixing anything during a janitor run.
- Reviewing service health or logs. Longitude's `janitor-report` task does that, and is unrelated despite its name.
- Reviewing pull requests or individual landings.
- Moving a task from UP NEXT back to FINDINGS.

## 2. Concepts

| Term | Meaning |
|---|---|
| **Janitor** | A playlist's built-in review schedule and its settings |
| **Inventory** | The list of things to review in the playlist's repo, one row each |
| **Sweep** | The review of one row |
| **Janitor run** | One task that sweeps one or more rows |
| **Finding** | A task brief that a run proposed and nobody has accepted yet |
| **Promote** | Turn a finding into an ordinary task in Up Next |
| **Survey** | The run that fills an empty inventory |

## 3. Who does what

The manager owns the clock and all the state; a worker only reads code and reports.

1. The manager's schedule duty creates a janitor run when one is due, exactly as it does for any schedule.
2. When a worker takes the run, the manager picks the rows and puts them in the work order.
   The order also carries the instructions, the settings and the list of work already filed.
3. The worker checks out the repo, reviews those rows, and returns a report.
   Its checkout is then discarded.
4. The manager checks the report, then writes the findings and the updated inventory in one commit.
5. Findings wait in FINDINGS until the operator promotes or removes them, or are promoted at once if the playlist says so.

**Any worker can do any run.**
Nothing a run needs is left on a worker between runs, so consecutive runs can go to different machines.
Playlist dedication and model matching still apply.

**Nothing lands in the target repo.**
A janitor run is read-only by construction, because its checkout is thrown away.
It therefore needs no validate command, starts no CI, opens no pull request and cannot conflict with other work.

**Findings travel in the submit request.**
The existing decomposition path (`split: true`) is not reused.
It collects briefs from a directory on the manager's own disk, so a worker on another machine cannot return any.

## 4. Where things live

Everything is in the playlist's folder in the tasks repo, `nightshift-tasks/<queue>/`:

| What | Where |
|---|---|
| On/off, schedule, settings, extra instructions, position | `schedules/_janitor.md` |
| Inventory | `janitor/inventory.json` |
| Each finding | `janitor/findings/<name>.md` |
| Order of findings, and removed findings | `janitor/findings.json` |
| Janitor model | `janitor_model` in the manager's settings |
| Standing instructions | shipped as `assets/prompts/janitor.md` |

- The tasks repo is a git repository, so all of this is under revision control, and every worker receives what it needs from the manager.
- Dispatch reads only top-level `*.md` files, so a finding cannot run while it is in `janitor/`.
  That is the embargo: it depends on location, not on a flag that could be missed.
- Renaming or deleting a playlist moves or removes its Janitor with it.

**This is one reading of requirement 15.**
"In the target repo/queue" allows either the target repo or the queue's own folder.
The operator confirmed the queue's folder; §13 gives the reasons.

## 5. The schedule and settings

The Janitor is a schedule with the reserved id `_janitor`.
It inherits everything schedules already do: no overlapping runs, one catch-up run after downtime, pausing after a failure, and an empty run counting as success.
Its runs keep `kind: scheduled` with `schedule: _janitor`, and that id is the only marker of a janitor run.
A repo cannot publish a schedule under this id, and creating or renaming one to it is refused.

| Setting | Key | Default | Limits |
|---|---|---|---|
| Janitor | `status` | off | on / off |
| Schedule | `schedule`, `timezone` | `daily at 02:00`, manager host's zone | the existing schedule rules |
| Areas per run | `areas_per_run` | 1 | 1–5 |
| Bugs per run (the first review) | `max_findings` | 3 | 1–10 |
| Thermo review (§8) | `thermo` | on | on / off |
| Thermo bugs per run, on top of the others | `max_thermo` | 2 | 1–10 |
| Cleanup review (§8) | `cleanup` | on | on / off |
| Cleanup items per run, on top of the others | `max_cleanup` | 3 | 1–10 |
| Auto-promote | `auto_promote` | off | on / off |
| Priority of promoted tasks | `finding_priority` | not set, as for any new task | the existing priorities |
| Skip runs at this many open | `max_open` | 20 | 1–100 |
| Extra instructions | the file's body | empty | text |

**Turning it on** for the first time creates the files in §4 in one commit and queues the first run at once.
That run is a survey if the inventory is empty, and an ordinary sweep if rows are already there.
It needs a playlist bound to an available repo; otherwise the switch is disabled and says why.

**Turning it off** stops new runs.
It is the schedule's existing `paused` state, set by the operator.
A pause after a failure is different: the switch stays on, and the page shows the failure and *Resume*.
The inventory, findings and settings stay, and turning it on again continues from them.
A run already in the queue finishes normally.

**Changing the playlist's repo** turns the Janitor off, because the inventory describes the old repo.
Turning it on again asks whether to start a new inventory or keep the current one.

**The limit on open work** stops a backlog from growing unread.
It counts findings waiting in FINDINGS plus every unfinished task in Up Next, whoever added it, including disabled ones, but not the Janitor's own runs.
Until 2026-12-26 it counted only promoted janitor tasks; the operator asked for the total, which also matches the counts in the two section headers.
The page shows the present count beside the setting.
At the limit no run is created, and the Janitor shows, for example, "Waiting: 20 open (4 in FINDINGS, 16 in Up Next)".
The position does not move, so one run follows as soon as the count drops.

**Two playlists on one repo** may both have a Janitor.
Each has its own inventory, and both see what the other has filed (§7).

## 6. The inventory

| Field | Meaning |
|---|---|
| `kind` | `concept` (an idea that may have several implementations) or `area` (a path whose code and tests are reviewed) |
| `name` | The concept, or the path |
| `last_swept`, `last_commit` | When it was last reviewed, and at which commit; empty means never |
| `note` | One or two sentences from the latest sweep, replaced each time |
| `disabled` | `true` if the operator has disabled the row; otherwise absent |

**Choosing.**
The manager takes the rows with the oldest `last_swept`; never swept is oldest, and ties go to the higher row.
The agent does not choose, so it cannot skip or repeat a row.

**Disabling a row** (added 2026-12-25, operator).
A disabled row stays in the inventory with its history, but no run reviews it until the operator enables it again.
It does not count towards the pace, and a survey still knows it, so *Discover* does not add it again.
A run already reviewing the row finishes normally, and the row stays disabled.
If every row is disabled, no run is created and the Janitor shows why; a run already in the queue waits.

**The survey.**
When the inventory is empty, the run is a survey.
It reads the repo and returns rows, with no findings.
A survey that returns no rows is a failure.

**Discover** (added 2026-12-25, operator).
The button queues a survey at any time, whether the Janitor is on or off and whether or not there are rows.
With rows, the survey only adds: it is given the rows there are, it retires none, and finding nothing new is a success.
Rows the operator removed or renamed are remembered in `inventory.json` under `removed`, and no run adds them again until the operator does.
The limit on open work does not hold it, because it reports no findings.

**Keeping it current.**
Any run may add rows, split a row that is too big, or retire a row whose subject no longer exists.
The unreviewed parts of a split row are recorded as never swept.

**Pace.**
A full pass takes (enabled rows ÷ areas per run) runs.
The info page shows it, for example "29 areas, 4 runs a day: a full pass takes about 7 days".

## 7. The run

**What the work order carries**, besides the usual fields:

- the standing instructions (§8), followed by the playlist's extra instructions;
- the chosen rows, or a request for a survey;
- the maximum number of findings;
- work already filed for the same repo in any playlist: queued tasks, open findings and removed findings, each with its title and file locations.

**What the report contains:**

- for each row, a note, and whether all of it or only part was reviewed;
- rows to add, split or retire;
- the findings, most harmful first, each a Markdown brief with a `title`, its `locations` (`file:line`, or a URL for something read from an API) and, if needed, `needs_decision: true`.

**Checking the report.**
The worker checks it so that a mistake is caught before submitting, and the manager checks it again.
A report is refused whole if a chosen row is missing, there are too many findings, or a finding lacks a title or location.
Refusing it whole means a row is never recorded as swept while its findings are lost.
A refused report is an ordinary failed attempt.

**What an agent may set.**
Only the keys above are kept from a finding's frontmatter.
Priority comes from the setting in §5, and the model, landing and disabled settings take their normal defaults, so an agent cannot give a task special treatment.

**Recording.**
One tasks-repo job writes the findings, the row updates and any auto-promotions, in one commit, before the attempt is marked finished.
It first confirms that the attempt still belongs to that worker.
Repeating it for the same run changes nothing, so a crash at any point neither loses nor duplicates findings.

**Older workers.**
A worker that does not know about janitor runs would treat one as an ordinary task.
Workers therefore advertise support at check-in and in each poll, and a run waits, with the reason shown, until one that has it is available.

**Model.**
The run uses `janitor_model`, or the default model if that is empty.
It is resolved at dispatch, so a change applies to a run already waiting.
A pinned model goes only to workers that offer it, as today.

**Gates.**
Paused and disabled playlists and the red-CI hold apply to janitor runs as to any other task.

## 8. Standing instructions

Shipped as `assets/prompts/janitor.md`.
They are the sniffer's instructions with the bookkeeping removed, since the manager now does it.
An operator copy in `.nightshift/prompts/` replaces them, as for workflow prompts.

> This codebase is built by a task queue where each task sees only its own slice, so the same concept gets reimplemented more than once and weak code goes unnoticed.
> You find that and report it.
> You fix nothing: your checkout is discarded, and only your report is kept.
>
> **Sweep.**
> Review the rows you were given, and only those.
> One row deep beats the codebase shallow.
> If a row is too big for one run, review a coherent part of it and split the row, so that the rest stays unreviewed.
> Read the list of work already filed first.
> Do not report anything on it again, including findings the operator removed.
>
> **`concept` rows: drift.**
> - Search for the concept's name and known identifiers (tables, functions, endpoints) across the repo.
> - Use `git log -S '<key symbol>'` to find independent commits. The signature of drift is several commits, days apart, each a minimal "make X work" slice.
> - Compare the implementations: same defaults, same validation? Does one duplicate inline what another gets from a helper, or assume what another creates?
> - Ask whether a reframing deletes the duplication, and whether silent fallbacks are papering over an invariant.
>
> **`area` rows: code and its tests.**
> - Duplicates of something that already exists elsewhere, especially against the repo's own guidance on where things go.
> - Dead code: nothing calls it, checked by a search that includes string and dynamic references.
> - Code that hides faults: swallowed exceptions, silent defaults, stale comments that contradict the code.
> - Functions or files that have grown past one clear job.
> - Weak tests: assertions that cannot fail, mocks of the very thing under test, tests that pin implementation detail, and risky logic with no test.
>
> **What counts.**
> Style preferences are not findings.
> Every finding needs `file:line` evidence that you read yourself, and a concrete harm: a bug it causes or will cause, or work it makes harder.
> A clean sweep is a valid result; never stretch a finding to fill the quota.
> Report the most harmful first, up to the limit, and name anything left over in the row's note.
>
> **Writing a finding.**
> Write it as a task for an agent that has none of your context.
> Give the evidence, the harm and a **Suggested direction**: a direction, not a prescribed diff.
> Say what you could not check.
> When the fix needs a decision from the operator, such as which implementation becomes canonical or a schema or API change, set `needs_decision: true` and open with the question and your recommended answer.
> Label them `**Question:**` and `**Recommended answer:**`, each starting its own line, and make the first line of the answer say what to do: the operator sees that line in the list and can accept it as it stands.
>
> **Survey.**
> If you were asked for a survey, review nothing.
> List what is worth reviewing: each main directory of code as an `area`, and each domain idea that appears in several places as a `concept`.
> Make each row small enough for one run, and put the riskiest first.

**Thermo review** (added 2026-12-25, operator).
After the sweep, the same run reviews the same rows again with the two lenses of longitude's `thermo-review` skill: correctness and security, then code quality.
The skill reviews a branch's changes; this variant, `assets/prompts/janitor-thermo.md`, covers all the code of the row, whatever its age.
Its findings carry `thermo: true`, have a limit of their own and are badged "Thermo".
A survey has no thermo review.

**Cleanup review** (added 2026-12-26, operator).
Then the same run reviews the same rows for code to delete, merge, restructure, simplify or split (`assets/prompts/janitor-cleanup.md`).
The other reviews put the most harmful finding first, so under their limits a bug always displaced a cleanup; this one has a limit of its own and reports no bugs.
It measures size and complexity before it reads, and groups small items of one module into one finding.
While it is on, the other two leave findings that only tidy code to it.
Its findings carry `cleanup: true` and are badged "Cleanup"; a finding belongs to one review.
A survey has no cleanup review.
What a repo wants its code judged by, such as its own written principles, goes in the playlist's extra instructions.

## 9. Findings

**Which findings are shown.**
FINDINGS holds every finding not yet promoted or removed, from every run, and marks those from the latest run "New".
Only the operator empties it: opening or reading a finding does not remove it, and neither does a later run.
With auto-promote on it is empty, because nothing is left unpromoted.

**Promoting** moves the finding to the playlist as an ordinary task and records the run that found it.

- *Promote all* leaves out the findings that wait for a decision. *Promote* on chosen findings takes them too.
- *Accept and Promote all* accepts every recommended answer first, so only findings whose brief recommends nothing stay.
- These add tasks at the end of a manually ordered playlist, keeping their FINDINGS order.
- Dragging puts them where they are dropped.
- In a playlist sorted by priority, both place them by priority.

**Findings that need a decision** are badged "Needs decision", and the row shows the first line of the recommended answer, or "no recommendation".
*Accept decision* in the row menu, or *ACCEPT* on the finding's page, takes that answer: it records the acceptance at the top of the brief, for the agent, and removes the badge.
It does not promote the finding; *Accept and Promote*, in both places, does both.
Neither is available when the brief recommends nothing.
Once the operator has written another answer in the brief, *Decided* on the finding's page, or *Mark as decided* in its row menu, removes the badge and it promotes like any other finding.
One promoted before that, by the operator or, when its brief recommends nothing, by auto-promote, arrives in Up Next disabled and keeps the badge.
Enabling it is then the operator's confirmation that the question is answered, and removes the badge.

**Removing** deletes the finding and remembers its title and locations, so later runs do not report it again.
*Clear all* does the same for every finding, after a confirmation that states the count.
*Forget removed findings* on the info page empties that memory.
The deleted text stays in the tasks repo's history.

**Auto-promote** accepts the recommended answers and promotes everything a run reports, in the same commit that records it.
Turning it on does the same for the findings already waiting, in the same commit as the setting, so that nothing is left unpromoted.
The switch states how many that is before it is turned on.
Turning it off affects only later runs.

## 10. In the UI

**Up Next, "Up next" tab.**
The page has two collapsible sections, UP NEXT and FINDINGS.

- Each header has a chevron, its name and its count, and stays visible when collapsed.
- The collapsed state is remembered per browser.
- FINDINGS appears when the Janitor is on or findings exist.
- When it is empty, it says when the last run was, what it reviewed, and when the next one is. With auto-promote on, it also says that findings go straight to UP NEXT.

**The FINDINGS section.**

- Rows look and select like task rows: click, shift-click, and the "…" menu with *Open*, *Promote* and *Remove*.
- With rows selected, the header shows *Promote (n)*, *Accept and Promote (n)* and *Remove (n)*. Otherwise it shows *Promote all*, *Accept and Promote all* and *Clear all*.
- Beside them, *Run now* starts a run; while one is in the queue it says so instead.
- Only one section has a selection at a time, so Delete never acts on both.
- Dragging within the section reorders it. Dragging a selected row moves the whole selection.
- Dropping on the collapsed UP NEXT header adds to the end.
- *Open* shows the brief in the task page, where it can be edited before promotion.
- Every drag action also has a menu or button equivalent, except choosing an exact position, which can be done in UP NEXT afterwards.

**Janitor runs** appear in Up Next, History and Stats badged "Janitor".
Each run in History links to its findings that still exist and shows the rows it reviewed.

**Playlist info page.**
It opens from Playlists or from the info button in Up Next's header, and its back arrow returns to the page that opened it.
A run opened from it goes back to it, with any unsaved edits still there.
A *Janitor* section holds the switch, all the settings in §5, the last and next run, *Run now*, the pace estimate and *Forget removed findings*.
Beside *Auto-promote* it says "Also promotes the 4 findings waiting now" when there are any.
If the Janitor paused after a failure, it says so, with a link to the failed run and *Resume*.
Below it, *Inventory* lists the rows with their last sweep and note, and lets the operator add, edit, disable or remove a row, or *Discover* rows (§6).
Its header says how many sessions a full pass takes with the saved settings and schedule.

**Scheduled tab.**
The Janitor is listed with its next run and state.
*Run now* works there as for any schedule, and pausing or activating it is the same as the switch.
Editing it opens the info page, so there is one place to change its settings.
It cannot be deleted or converted to a task, because that would separate it from its inventory and findings; turning it off is the way to stop it.

**Settings → Models.**
*Janitor model* sits beside *Planner model*, with "use default" as its empty state.

## 11. Interfaces

All endpoints take the existing `?queue=` parameter.

| Endpoint | Purpose |
|---|---|
| `GET /api/janitor` | Settings, status, pace, inventory |
| `PUT /api/janitor` | Change settings, including on/off |
| `POST /api/janitor/run` | Run now |
| `POST /api/janitor/discover` | Survey the repo and add to the inventory |
| `POST /api/janitor/resume` | Resume after a failure |
| `PUT /api/janitor/inventory` | Save edited rows |
| `DELETE /api/janitor/removed` | Forget removed findings |
| `GET /api/findings` | Findings in order |
| `PUT /api/findings/order` | Reorder |
| `POST /api/findings/promote` | Promote the named findings, or all, optionally before a given task |
| `POST /api/findings/accept-and-promote` | Accept the recommended answers of the named findings, and promote those that then wait for no decision |
| `POST /api/findings/remove` | Remove the named findings, or all |
| `GET`, `PUT /api/findings/{name}` | Read or edit one finding |

"All" sends the names the operator was shown, so a finding that arrives while a confirmation is open is not swept up in it.
Changes are announced on the existing live-update stream.

| Component | Responsibility |
|---|---|
| `janitor.py` | Files, row choice, report checking and recording, promotion, the limit on open work; no HTTP |
| `manager/api_janitor.py` | The endpoints above |
| `schedules.py` | The reserved id |
| `manager/work_orders.py` | The janitor part of the work order |
| `worker/execute.py` | The janitor run, sharing the read-only path of workflow document steps |
| `lifecycle.py`, `transitions.py` | The report in the outcome, and the transition that records it |

## 12. Moving longitude over

These steps happen in the longitude repo once the feature is running, in this order:

1. Pause the `sniffer-sweep` schedule, so the two never run together.
2. Commit a converted copy of the 29 inventory rows, with their dates and notes, to `longitude/janitor/inventory.json` in the tasks repo.
3. Turn the Janitor on for the `longitude` playlist. The inventory is not empty, so the first run is a sweep.
4. After the operator has seen one good run, delete the schedule, the `sniffer` skill and `.agents/sniffer/`, and update that repo's operator guide.

The rows are converted once, by hand or script; there is no import feature.
Sniffer tasks already in the playlist stay as they are.

## 13. Decisions and alternatives

| Decision | Taken | Rejected, and why |
|---|---|---|
| What fires a run | The existing schedule duty in the manager | A timer in workers: two workers would both fire, and none would if all were off |
| Which worker runs it | Any capable one | A designated janitor worker: a single point of failure, with nothing gained, since runs keep no local state. Dedicating a playlist already covers the wish to choose |
| Where the inventory lives | The playlist's folder in the tasks repo | The target repo: each run would land a commit, which triggers CI, is subject to the validate command, and in PR mode leaves the row unswept until a merge. Findings and inventory would be in two repos and could disagree |
| Return of findings | In the submit request | A directory, as `split` does: does not work across machines. Files on the run's branch: needs a landing for a run that should change nothing |
| Filing through the repo's `.tasks/` inbox | Not used | It imports straight into Up Next, which bypasses the embargo |
| Embargo | A separate folder | A `disabled` or `embargoed` flag in Up Next: one missed check would run the task, and it would mix with tasks the operator disabled |
| Who picks the row and dates it | The manager | The agent, as in the sniffer: it can skip, repeat or misdate a row |
| Earlier findings when a new run reports | Kept until the operator promotes or removes them, with the latest marked (operator) | Replaced: loses unread findings for a full pass |
| Findings that need a decision, with auto-promote on | Recommended answer accepted and promoted enabled (operator, 2026-12-26); with no recommendation, promoted disabled (operator: nothing stays unpromoted) | Held in FINDINGS: the operator would have two places to check. Promoted enabled with no answer: a worker would start before the question is answered |
| Findings waiting when auto-promote is turned on | Promoted at once | Left waiting: FINDINGS would hold unpromoted findings while auto-promote is on |
| Removed findings | Remembered | Forgotten: the next sweep of that row reports them again |
| Form | A schedule with its own page section | An `evergreen` workflow ending in a `split` step, the "recurring dispatcher" of the workflows spec: no embargo, no inventory, and its split step has the one-machine limit in §3. A shipped schedule template: could not hold findings back or manage an inventory |
| Settings | In the schedule's file | In the playlist's `config.json`: splits one feature's state over two files |
| Model | One setting for the manager (operator) | Per playlist: not asked for, and can be added later |

The inventory's location departs from the workflows spec (§6.5), which says that what a recurring run should remember, "it lands (in the target repo)".
That rule suits runs that already land work; a janitor run has nothing else to land.

The reserved id, the `janitor/` folder layout and the report format are the one-way doors.
The first two are committed to the tasks repo, and the third is shared with workers on other versions.

## 14. Invariants touched

- **Pull-based routing:** unchanged. The manager queues a run and workers take it.
- **Workers keep no state between tasks:** respected, and it is what lets any worker do any run.
- **The manager is the only writer to `main`:** respected. Janitor runs write nothing to a target repo.
- **Content-store writes** all go through the tasks-repo executor, so a drag, a promotion and an arriving report cannot overwrite each other.
- **Task state in the manager's store; briefs on disk:** respected. A finding is a file, and has no attempt until it is promoted and run.
- **UI-first:** every setting and action has a place in the manager UI.

## 15. Acceptance criteria

1. Turning the Janitor on for a playlist with a repo creates its files in one tasks-repo commit and queues a survey; when the survey finishes, the info page lists the inventory.
2. The switch is disabled, with the reason shown, for a playlist with no repo.
3. After the survey, a run reviews the oldest rows, and the info page shows their new date and note.
4. A run's findings appear in FINDINGS, and no worker takes one until it is promoted.
5. A run on a worker on a different machine from the manager returns its findings, and the next run can go to another worker and continue with the next row.
6. The target repo has no new commit, branch or pull request after a run.
7. A run that finds nothing shows as successful, updates its rows and leaves the schedule active.
8. UP NEXT and FINDINGS collapse separately and stay collapsed after a reload.
9. Several findings can be selected and promoted together, and keep their order.
10. A finding dragged between two tasks in a manually ordered UP NEXT lands there and stays there after a reload.
11. Findings can be reordered, and the order survives a reload.
12. *Promote all* moves every finding that does not wait for a decision to UP NEXT; *Accept and Promote all* also those with a recommended answer. *Clear all* empties FINDINGS after a confirmation.
13. A removed finding is not reported again when its row is next reviewed.
14. With auto-promote on, every new finding goes straight to UP NEXT, with its recommended answer accepted; those that need a decision and recommend none arrive disabled. Turning it on also promotes the findings already waiting, so FINDINGS is empty.
15. Changing the schedule, areas per run, findings per run or priority on the info page affects the next run.
16. Changing *Janitor model* in Settings → Models changes the model of the next dispatched run, including one already waiting.
17. A failed run pauses the Janitor, and the info page links to it and offers *Resume*.
18. With the open-work limit reached, no run is created and the info page says why; clearing one finding lets the next run start.
19. Stopping the manager while a report is being recorded neither loses nor duplicates findings after restart.
20. With only workers that lack janitor support connected, the run waits and says why.
21. Renaming a playlist keeps its Janitor, inventory and findings.
22. All of this works in the main queue.
23. Findings from earlier runs stay in FINDINGS, in order, after they have been opened and after later runs, until they are promoted or removed.

## 16. Decisions confirmed by the operator

There are no open questions.
On 2026-12-25 the operator accepted all four recommendations, with one correction:

1. The inventory lives in the playlist's folder in the tasks repo.
2. Findings stay until the operator acts on them: "reading it and not doing anything with it should not remove it at the next run".
   The correction is that with auto-promote on "there will be nothing that hasn't been promoted" (§9).
3. A removed finding is not reported again; *Forget removed findings* undoes that. *Clear all* works the same way.
4. `tools/janitors/` is deleted with this feature, so that "Janitor" means one thing.
