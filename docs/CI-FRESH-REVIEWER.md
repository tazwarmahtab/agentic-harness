# CI Fresh Reviewer

Deterministic Gate 2 check that runs in GitHub Actions on every pull
request. Installed 2026-12-23 via PR #33 (bootstrap, always-human merge).

## How it works

- The workflow extracts `ci_reviewer.py` from the pull request base ref
  and runs that copy. The head under review never supplies the judge.
- The frozen stamp is loaded from the base tree at `.factory/stamp.md`.
  Its `allowed_paths` field is the scope contract for every PR.
- Verdict lands in the `fresh-reviewer-verdict` artefact as
  `review.json`: PASS, PASS_WITH_NOTES, or BLOCK.
- Read-only token, no secrets, no model calls.

## What BLOCKs

- Changed paths outside the stamp `allowed_paths`.
- Edits to `.factory/stamp.md`, `ci_reviewer.py`, or any
  `.github/workflows/` file (always-human: judge and rules are frozen).
- Secret-shaped content in changed blobs (heuristic, fail-closed on
  known forms; a PASS is not a guarantee a change is secret-free).
- Test deletion while source changes, symlink escape, gitlink entries.

## Authority

A PASS is never an approval to merge. Merge stays human-only.
Scope changes re-stamp on the base branch before continuing; widening
`allowed_paths` inside a PR BLOCKs as always-human by design.
