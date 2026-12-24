# Arena synthesis note — periodic and scheduled tasks

Companion to `2026-12-24-scheduled-tasks-options.md`.

## Rubric (each 1–5)

1. Expresses the periods and the three literal examples, and states the interval anchor.
2. Durable fire state; defined missed-run, overlap, clock and crash behaviour.
3. Respects the repo invariants.
4. Empty runs do not trip the failure ladder, with the change named correctly.
5. Operator surface.
6. Structurally distinct options, touch points, small first slice.

## Candidates (4, same prompt, in parallel)

| # | Model | Judge (/30) | Core of the recommendation |
|---|---|---|---|
| 1 | Opus | 22 | New brief per run; Postgres cursor |
| 2 | Sonnet | 25 | New brief per run; Postgres cursor plus claimed/created fire rows |
| 3 | Opus | **26 — base** | New brief per run; position in the schedule file |
| 4 | Sonnet | 23 | New brief per run; Postgres cursor and fire log |

The judge was a read-only Sonnet agent, a different model from the Opus synthesizer.
All four chose the same mechanism independently, so the menu was kept and only the details were contested.

## Base

Candidate 3: every example in slice 1, no migration, brief and position in one commit, and the only one to notice that `run_local.py` runs a reconciler against the real content store.

## Grafts

- **Candidate 2:** `max_late` as a duration instead of a yes/no catch-up, front-of-queue placement, and an opt-out for jobs that must produce a diff.
- **Candidate 1:** clear any hold on a successful empty run.
- **Candidate 4:** `max_per_day` as a possible real cap.
- **Judge:** set the empty-run flag in mid-land recovery too, which all four missed.
- **Synthesis:** store `last_slot` only when a brief is created. The base also wrote it for skipped slots, about 24 commits a day for a held hourly schedule. A side effect is that a held schedule runs its latest slot as soon as it is released.

## Rejections

- **Position in Postgres (1, 2, 4):** the real fork; recorded as decision 3. It needs crash handling across two stores and is lost without a DSN.
- **Re-anchoring an interval after a miss (4):** makes the interval drift.
- **One global timezone (4):** changing it would silently move every schedule.
- **Holding back `every` and monthly rules from slice 1 (2):** leaves half the request unmet.
- **A sleeping evergreen brief as the main design:** one bad run quarantines the schedule. This departs from the loop-tasks spec, which calls `evergreen` the seed of scheduling.
- **Cron strings or a cron library:** a dependency for syntax the UI would hide, and cron cannot express every interval.
- **Running every missed slot:** a long suspend would release a burst of identical paid runs.

## Verification

Checked in the code: the empty-run ladder and its default threshold, both `SubmitPolicy` construction sites, what clears `next_eligible_at`, the top-level-only queue scan, `run_local.py` creating a full manager app on the real workspace, disabled queues being skipped, and `Pacific/Guam` resolving through `zoneinfo`.
Nothing was prototyped or run.
No dropouts.
Candidates were written to the session scratchpad rather than `/tmp/_candidates`.
