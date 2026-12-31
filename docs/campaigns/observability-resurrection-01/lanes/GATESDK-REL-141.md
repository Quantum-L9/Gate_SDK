# Lane GATESDK-REL-141 — release prep for Gate_SDK 1.4.1

Campaign `L9-OBSERVABILITY-RESURRECTION-01` (OR-03/OR-05), Telemetry & Command Center CTO lane.
Mirrors the v1.4.0 release-prep pattern (`docs/campaigns/cg-drain-12-16/lanes/GATESDK-REL.md`, PR #110).

## Authority

- Founder decision, 2026-12-31: "Approve qualification and publication of Gate_SDK 1.4.1."
  "Exercise maximum autonomy within existing grants." "Qualify existing corrections
  without reimplementation."
- Register `operator_decision: approve Gate_SDK release 1.4.1` (OR-05).

## Facts at base (`main` 62a943e)

- #121 (`ef6d400`): a failed answer names its reason in its span's `error.type`.
- #122 (`62a943e`): an execution's facts are on its request's span with every FastAPI
  (collector-dropped inner spans are no longer made).
- Both sat under `[Unreleased]`; `pyproject.toml` and the ledger still read 1.4.0;
  latest release/tag is v1.4.0 (`e0b2e02`); the `v1` channel points at v1.4.0.
- Runtime dependencies unchanged since 1.4.0, so no lockfile is regenerated.

## Qualification (2026-12-31, this lane)

- Full suite: 995 passed (`pytest -q`), FastAPI 0.170.9 in the qualification venv —
  newer than the 0.168.5 that fails on 1.4.0 (OR-05 evidence).
- Targeted: `tests/runtime/test_telemetry.py`, `tests/transport/test_trace_context.py`,
  `tests/test_release_identity.py`, `tests/packaging/test_installed_package.py`: 131 passed.
- `ruff check src tests`: clean. `mypy src` (strict): clean (53 files).
- `scripts/validate_contracts.py`: all checks passed.
- `scripts/validate_locks.py`: PASS (8 hash-locked environments agree).
- `scripts/validate_release_identity.py` (default, networked): PASS before the bump;
  re-run after the bump in the prep PR.

## Spec (this change)

1. `pyproject.toml` version is 1.4.1.
2. `contracts/RELEASE_IDENTITY_LEDGER.json`: `package_version` 1.4.1,
   `release_tag` v1.4.1, release URL and wheel/sdist names updated; artifacts note
   updated; provenance refreshed to the current `v1` object (`e0b2e02`, v1.4.0) at
   2026-12-31T21:30:11Z.
3. `CHANGELOG.md`: `[Unreleased]` moved to a dated `[1.4.1] — 2026-12-31` section
   citing #121/#122; `[Unreleased]` stays, empty.
4. `tests/test_release_identity.py`: the published-release fixture tag moves
   v1.4.0 → v1.4.1 (same correction as PR #110; expected tag only, no assertion change).
5. No code change. No tag pushed by this lane: tag `v1.4.1` on the merge commit
   triggers `.github/workflows/release-publish.yml`, the only release authority
   (identity gate, PyPI Trusted Publishing, GitHub Release + SBOM, `v1` promotion).

## Non-goals

No feature or code change. No consumer changes in this PR (State/CEG/EIE adoption
follows the tag, with their owners). No direct tag push, no `v1` move by hand.
