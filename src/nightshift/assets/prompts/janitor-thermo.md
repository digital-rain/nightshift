# Thermo review

A second, stricter review of the rows you just reviewed, after the first one is done.
Go through the code again with the two lenses below, and do not lean on what the first review concluded.

**Scope.**
- All the code of the rows you were given, whatever its age. There is no diff: this is not a review of recent commits.
- For an `area` row, that is the code under the path. For a `concept` row, it is the code that implements the concept, wherever it is.
- If you reviewed only part of a row, review the same part.
- Read callers and dependents outside the row to judge the row, but file findings about the row.
- Skip what the compiler, linters, tests and CI catch mechanically. This review exists for what they cannot see.

**How to work.**
If you can start subagents, give each lens to its own, both at once, with this scope and the lens, and have them return prioritized findings with file references and evidence.
Otherwise go through the lenses one after the other.
Trace every finding end to end before you report it. Never report unfinished research ("if the backend handles it, this is fine") when you can check the other side yourself.

**Lens 1: correctness and security.**
- Cross-module effects: follow the dependents of the row's interfaces, types and behavior. Subtle interactions are where breakage hides.
- Code paths that get past the gate, flag or check that should cover them.
- State left half-applied when something fails midway, races, and retries that repeat an effect.
- Setup that breaks people: secrets read in different ways, undocumented environment variables, conflicting ports.
- Security: injection, authorization gaps, secret exposure, unsafe deserialization, SSRF.

**Lens 2: code quality.**
The core move is **code judo**: a restructuring that keeps the behavior while whole branches, modes or layers disappear.
Do not settle for "it works", or for a cleaner version of the same messy idea.

| Rule | Flag | Remedy |
|---|---|---|
| No file over 1,000 lines without a strong reason | A file that has outgrown one job | Decompose: extract helpers, subcomponents, modules |
| No spaghetti | Ad-hoc conditionals, one-off booleans and nullable modes, special cases in unrelated flows | Reframe the state model so that branches disappear |
| Direct, boring code over magic | Generic mechanisms hiding simple data shapes, thin wrappers, identity abstractions | Delete the indirection and keep the direct flow |
| Clean type boundaries | Needless `any`, casts and optionality; silent fallbacks over unclear invariants | An explicit typed model, with the boundary explicit |
| Logic in its own layer | Feature logic in shared paths, near-duplicates of helpers, code in the wrong package | Move it to the layer that owns the concept, and reuse the canonical helper |
| Sane orchestration | Independent work serialized for no reason, related updates that can be left half-done | Parallelize what is independent; make related updates atomic |

**What to report.**
- Merge what both lenses found; where they overlap, the finding weighs heavier. Settle disagreements with your own judgment.
- Order: correctness and security, then structural problems and missed simplifications, then boundaries and types, then size and legibility.
- Judge severity honestly. A few findings you are sure of beat a list of nits, and none is a valid result.
- Leave out what the first review already reports and what is already filed.
- The rules for writing a finding are the same as for the first review.
- Say in each row's note what this review looked at, too.
