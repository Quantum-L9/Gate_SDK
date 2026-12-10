# Lane SDK-PRS — converge the open Gate_SDK PRs (campaign conv1210)

Brief kind: builder. Scope: the branches of #80, #102, #97 and #98; no merges.

## Q1 — the gate-5-dep-audit failure

- Failing runs: #97 `46815186604` (job `143235085292`, 2026-12-02) and #98
  `47494501058` (job `145594537718`, 2026-12-05).
- Cause: no advisory. `scripts/pip_audit_gated.sh` failed closed with
  `FAIL: pip-audit suppressions expired on 2026-12-01.` The base those heads
  were built on still listed six cryptography suppressions in
  `.github/pip-audit-ignore.txt` (PYSEC-2026-35, PYSEC-2026-2141,
  PYSEC-2026-3552, PYSEC-2026-3553, PYSEC-2026-3554, GHSA-537c-gmf6-5ccf) under
  `EXPIRES: 2026-12-01`.
- Main does not fail: #101 (`f789706`, "drop stale cryptography suppressions;
  clear filelock advisories") emptied the list after re-review (every lock pins
  cryptography 50.0.2) and made the expiry apply only to active suppressions.
  gate-5-dep-audit is green on main `160c7a5`.

## Q2 — fix

The fix already lives at its owner on main, so no new PR and no ignore-list
entry. Both PRs were 2 commits behind main; main was merged into each branch
(merge, not rebase). Neither PR touches a dependency or lock file (#97: runtime
failure log + tests + spec + changelog; #98: `release-publish.yml` only).

## Q3 — #80 and #102

#102 was current with main and clean. #80 was 12 commits behind; main was
merged into it.

The brief placed this spec on #80, but the publication gate (File-Scope
Invariant, ADR-0052) refuses a new path outside #80's footprint on that
branch, so the spec is carried by its own docs-only PR against main.

## Q4 — merge order

The four PRs touch disjoint paths, so their heads do not interact. Suggested
order: #102 (lock refresh), #98, #97, #80, then this spec PR.

## Decisions

- Merge main instead of an empty retrigger or a suppression edit: the gate's
  verdict was about the base, and main already holds the reviewed repair.
- SonarCloud automatic analysis is off org-wide; a stale Sonar result is
  refreshed by the merge, not treated as a finding.
