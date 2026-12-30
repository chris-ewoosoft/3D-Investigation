---
name: change-evidence
description: Measure and verify individual source, test, build or CI changes in 3D-Reconstruction. Use before editing code or auditing evidence for a patch. Skip prose-only tasks.
---

# Evidence per change

1. Map each requested behavior to its owning path or symbol and an observable
   acceptance condition. Group files only when they implement the same decision.
   Name the reproducer or test that would detect the wrong result.
2. Measure the current working state before editing production code. Record the
   revision, relevant local changes, input, command, environment and value
   with units or denominator. A new regression test can run against unchanged
   code. Confirm the failure is for the intended reason.
3. Change only what the observation justifies. Repeat the same probe with
   the same inputs and configuration. Run the owning route's full required
   checks in AGENTS.md. Reuse one run across items only if it observes each.
4. Report one compact row per decision. Give shared setup and commands once.

| Path / decision | Reproducer or test | Before → after | Acceptance / gaps |
| --- | --- | --- | --- |

## Choose a meaningful measure

- Bug or feature — failed/total cases or unsupported/required inputs.
  Include a boundary case and check existing behavior still works.
- Refactor — count the targeted duplication or dependency edges and compare
  outputs on the same fixtures. Test count alone cannot show simplification.
- Guard or test — show the failure on the old behavior or inverted decision,
  then passing cases on the fix. Report killed/attempted mutants when run.
- Speed or memory — hold workload, hardware and build fixed. Report warm-up,
  sample size, median and spread with units. Flag differences within noise.
- CI — identify the failing step and compare affected jobs, trigger cases
  or repeated run times. Distinguish local validation from hosted runs.

If execution is blocked, try a relevant static count or deterministic fixture
and limit the claim to what it proves. With no baseline, defer that edit,
name the missing evidence and continue independent work. Never reset a user's
tree to reconstruct a baseline. For an existing patch, use a known clean
comparison in isolation or mark the comparison unavailable.

Diff size, exit status alone and estimates do not demonstrate behavior.
If results miss the target, investigate the first mismatch before widening
scope. Label remaining uncertainty and omit secrets and raw logs.
