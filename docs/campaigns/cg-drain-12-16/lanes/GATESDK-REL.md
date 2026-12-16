# Lane GATESDK-REL — release prep for Gate_SDK 1.4.0

Campaign `cg-drain-12-16`. Master CTO session `session_0144YsS2LFjbsxeV43XGghwv`.

## Decisions

- **DR13:** finish only.
- **DR14 (operator, verbatim):** "Approved, launch the Gate_SDK 1.4.0 release-prep
  coding agent". This lifts the SDK release hold, sets the version to 1.4.0, and
  approves the root-protect gate on the version bump.
- Origin: the 2026-12-02 decision to ship the node-side refused-packet failure
  log in the next SDK release (Cursor-Governance
  `docs/campaigns/12-02-26/MASTER_CTO/DECISIONS.md:299-304`).

## Facts at base (`main` 398e3f0)

- #97 (`26bda70`, lane SDK-ERRLOG-2): the node logs a refused packet's reason,
  redacted. Merged, unreleased.
- #106: `cryptography` 43 → 51 (pre-commit hook environment).
- `pyproject.toml` 1.3.4. Ledger `package_version` 1.3.4. Latest tag v1.3.4
  (`5c1cfc2`), and the `v1` channel points to it.

## Spec

1. `pyproject.toml` version is 1.4.0.
2. `contracts/RELEASE_IDENTITY_LEDGER.json` has `package_version` 1.4.0 and
   `release_tag` v1.4.0. Every other field the release-identity contract derives
   from the version is consistent: release URL, wheel/sdist/SBOM names, and the
   provenance observation (the current `v1` object and its observation time).
3. `CHANGELOG.md` has a dated `[1.4.0]` section that lists #97 and the
   dependency bumps merged since v1.3.4. `[Unreleased]` stays, empty.
4. Lockfiles and generated release metadata change only through their
   generators. No lockfile records the package version, and runtime
   dependencies are unchanged since v1.3.4, so none is regenerated.
   `scripts/validate_locks.py` proves they agree.
5. `scripts/validate_release_identity.py` passes. Before the tag exists, the
   default (networked) mode is the gate that applies.
   `--release-gate v1.4.0` requires the tag on the remote and HEAD == the tag
   object. By design it passes only at tag time, in
   `.github/workflows/release-publish.yml`.
6. No tag is pushed, `v1` is not moved, no release is dispatched and no package
   is published. Tag v1.4.0 on the merge commit is pushed by the Founder.

## Non-goals

No feature or code change. No consumer relock PRs (those follow the tag). No EIE
NodeParticipation migration (parked, DR13). No tag or release.
