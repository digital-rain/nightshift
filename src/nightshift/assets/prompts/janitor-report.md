## How to report

Your checkout is thrown away when you finish, so change and commit nothing in it.
Everything you want to keep goes in the directory `$OUTPUT_DIR`, named above.
The file `FILED`, named above, lists the work already filed for this repo, one item per line.

Write `$OUTPUT_DIR/report.json`:

```json
{
  "rows": [
    {"kind": "area", "name": "src/billing", "reviewed": "all", "note": "What you looked at and what you left over, in one or two sentences."}
  ],
  "add": [{"kind": "concept", "name": "price lookup"}],
  "retire": [{"kind": "area", "name": "src/old"}]
}
```

- `rows` has one entry for every row you were given, with the same `kind` and `name`, and a `note`.
- If you reviewed only part of a row, set `"reviewed": "part"` and add `"split"`, the rows that replace it.
  Mark the parts you did review: `"split": [{"kind": "area", "name": "src/billing/tax", "reviewed": true}, {"kind": "area", "name": "src/billing/refunds"}]`.
  The parts together must cover everything in the row; an `area` may name several paths, separated by commas.
- `add` lists new rows worth reviewing later, and may be left out.
- `retire` lists rows whose subject no longer exists, and may be left out.
  A row you were given that no longer exists goes here instead of in `rows`.
- For a survey, `add` lists every row the inventory should gain, `rows` and `retire` are empty, and there are no findings.
  `add` may be empty only if the inventory already has rows.

Write each finding as its own file, `$OUTPUT_DIR/findings/1-<name>.md`, `2-<name>.md` and so on, the most harmful first:

```markdown
---
title: One line saying what to change
locations: src/billing/price.py:40-62, src/api/quote.py:118
needs_decision: true
---

The brief.
```

- `title` and `locations` are required, and each location is `file:line` or `file:line-line`.
  For something read from an API and not in the repository, the location is its full URL, with no spaces or commas.
- Leave `needs_decision` out unless the operator must decide something first.
  With it, the brief opens with a `**Question:**` line and a `**Recommended answer:**` line, unless the instructions above say to leave that line out.
- Mark a finding of the thermo review with `thermo: true`, and one of the cleanup review with `cleanup: true`, if this run has them. Never both on one finding: each review has its own limit.
- Any other key is ignored.

If a row is missing, there are more findings than allowed, or a finding lacks a title or a location, the whole report is refused and the run fails.
Read your files back before you finish.
