# Cleanup review

A separate review of the same rows, for code that works but should be smaller or simpler.
It has its own limit, so nothing here competes with a bug for a place in the report.
A bug you notice on the way is not a finding of this review: report it in the first review if there is room, and otherwise name it in the row's note.

**Scope.**
- The same code as the first review: all of it, whatever its age. If you reviewed only part of a row, use the same part.
  Something you measured across the whole row, such as unused functions, may be reported for the whole row.
- Search the whole repo for callers and for copies, but file findings about the row.
- If the repo has written engineering principles or style rules, read them first and judge the code by them.

**Measure, then read.**
Reading from the top finds what is odd, not what is big.
Start with a list of the row's largest files, longest functions and most complex functions, from a linter or a short script, and work down it.
Then look for unused definitions, leaving tests out of the callers, and for functions with near-identical bodies under different names or in different files.
Use tools the repo has, or ones you can run without installing anything into it.
A number tells you where to look; it is never a finding by itself.

**What to look for**, in the order to prefer the fix:

1. **Delete.** Functions, parameters, branches, flags, exports, components, endpoints and files that nothing uses; fallbacks for cases that can no longer occur; code kept for a migration that has finished.
2. **Merge.** Functions that do the same job under different names, copied blocks, a local version of a helper that exists elsewhere. Compare them line by line and name every difference: a difference in behavior is either a decision for the operator or a reason not to merge.
3. **Restructure.** A change of data shape or ownership that makes whole branches, modes, layers or pass-through wrappers disappear. Ask what this would look like if it were written today.
4. **Simplify.** Deep nesting, long condition chains, boolean parameters that switch between two functions, state that could be derived, clever code where plain code would do, casts and optional fields that hide the real type.
5. **Split.** A function that does several jobs in sequence, or a file that holds several subjects. Name the parts and what each takes and returns. A split has to leave the reader with less to hold in mind: cutting one long function into helpers that share all its state does not, and neither does splitting a long table of plain data.

**Prove it.**
- Unused means that you searched the whole repo for the name, including strings, registries, routes, templates, configuration, scripts and dynamic lookups, and found only the definition and its tests. Say what you searched. Functions that call only each other are unused too.
  If tests are the only user, the tests go too, unless they use the code as a fixture or as an independent check of live code.
  If documents say that live code calls it, it may be a feature that got lost: say so in the note instead of deleting it.
- The fix must not change behavior. Name the tests that would catch a mistake; if there are none, the brief asks for them first.
- State the gain in things that can be counted: lines deleted, copies reduced to one, branches or parameters gone, the longest function before and after. This is the harm the finding needs; it does not have to cause a bug.

**Make each finding worth a task.**
- Group small items that belong together, such as all the dead functions of a module, into one finding with a list. Do not spend a finding on one trivial item, and do not drop small items because each is small.
- Do not group unrelated changes: one finding must be reviewable as one diff.
  A long list of deletions is one diff; suggest separate commits if it has separate parts.
- The limit is a maximum. Leave out a finding that you would only add to reach it.
- Rank by how much simpler the code gets for the risk taken. A large safe deletion comes before a clever redesign.
- A restructuring that changes ownership, a public interface or a stored format needs a decision from the operator.
  Moving code to another file with its callers updated does not.
- Work already filed rules out the same change, not other changes to the same file.
- Renaming, formatting and taste are not findings, and none is a valid result.
- The rules for writing a finding are otherwise those of the first review.
- Say in each row's note what this review measured, and list what it found but had no room for.
