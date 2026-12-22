# Stamp

workflow_id: WF-20261223-CI-REVIEWER-INSTALL
type/lane: code / Agent Infrastructure
class: 3
authority: Taz merge approval only; agents propose via PR, PASS never approves merge
always_human_flags: [merge, workflow-change, stamp-change]
allowed_paths:
  - aos/**
  - tests/**
  - docs/**
  - scripts/**
  - "*.md"

## Acceptance criteria

- C1: Given a pull request, when the Fresh Reviewer workflow runs, then
  changed paths outside `allowed_paths` produce a BLOCK verdict in
  `review.json` and a failed job.
- C2: Given a pull request that edits `.factory/stamp.md`,
  `ci_reviewer.py`, or any `.github/workflows/` file, then the verdict
  is BLOCK as always-human, because the head never supplies the judge
  or the rules.
- C3: Given a pull request inside `allowed_paths` with no secret-shaped
  content and no test deletion, then the verdict is PASS or
  PASS_WITH_NOTES and the job succeeds.
- C4: The reviewer runs with a read-only token, no secrets, and no
  model calls. A PASS is never an approval to merge.

## Authority and gates

- Install approved by Taz 2026-12-23 (repo choice: agentic-harness).
- Merge: human only (Class 3). Bootstrap PR fails closed by design:
  no base copy of `ci_reviewer.py` exists until this lands.
- Scope change: re-stamp on the base branch before continuing.
  Weakening `allowed_paths` needs named approval.
