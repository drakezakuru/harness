# Phase 0 runbook and handoff

This file covers only the bounded intake/registry implementation zone. It is not
an operational supervisor runbook.

## One-time baseline checks

1. Work in the assigned non-default branch/worktree; do not use `git stash`.
2. Read the approved NextGenSqX plan body revision 4, root `AGENTS.md`, and
   `dontdo/` first. The authoritative source remains the current owner grant,
   not a historical story/project-memory file.
3. Record the **complete** `git rev-parse HEAD` value, not an abbreviated hash,
   and compare later evidence against the expected base.
4. Hash only source files actually cited by the registry with `sha256sum`.
   Confirm each cited line range from the same base. Keep observations narrowly
   scoped; reusing another thread's inventory is not itself verification.
5. Verify every named absent path at the base with `git ls-tree --name-only
   "$base" -- "$path"`; require both exit status 0 and empty output, because a
   missing object and missing path cannot share one exit status. Absence is about that commit, not an unbounded live-host
   search or a proof of absolute nonexistence. If a path is found, stop and mark
   the intake stale: the change is not accepted until an integrator updates and
   verifies the registry.

## Focused local validation

```bash
python3 nextgensqx/tools/check_intake.py \
  --candidate-root /path/to/candidate-checkout \
  --source-repo /path/to/original-cli-checkout \
  --source-ref refs/heads/impl/nextgen-intake \
  --source-base 75db3fad0aee9cffa6759f8856dd2be528f19f29 \
  --source-head 07b0e23e3f32aba6a1b2e9cf8e680ced4a4a0f9f
python3 nextgensqx/tools/check_intake.py --self-test
./scripts/check-docs
python3 scripts/secret_scan.py
python3 scripts/rename_guard.py
python3 scripts/gen_secret_paths.py --check
python3 scripts/unwired_guard.py
./checks/run_cli_smoke.sh
```

The four source observations are mandatory for declaration validation and are
supplied by the trusted CLI, independently of the candidate root. The source
path is a canonical separate original-CLI repository root; the canonical ref
must be non-default and resolve exactly to `--source-head`. That exact commit
must match `baseline.observed_head_sha`. `-repo`, `-ref`, `-base` and `-head`
form one all-or-nothing argument group. The selected ref and resolved origin
default preserve the immutable base, source objects/line assertions are read in
that repository, and ref/default observations are repeated at finalization.
A moved ref, missing object, free-text ref, changed source root bytes or
free-standing expected source SHA is an invalid input, never authority to
replace the source binding with candidate bytes.

`--self-test` controls are likewise rooted in the canonical candidate checkout;
without explicit source arguments they do not claim actual original-source
validation. Their real-Git source and full-inventory controls preserve positive
cases for immutably bound non-default candidates and default advancement while
testing hidden protected/second-owned paths, prefix collisions, mode/symlink/
binary records and separate source-root anomalies. Evidence cases test real
hardlinks/symlinks, directory descriptors, size caps, complete bounded reads,
early EOF, append/mutation/read failures and final stable readback.

These are local/targeted checks only; no live providers, new long-running
background worker, real Desktop package, production service, or secret material
is needed. Save exact commands and exit statuses in the handoff. Do not describe
schema/example validation as passing supervisor fixtures, or CLI smoke as proof
of an independent Electron UI. The `nextgen_supervisor.py` name in the approved
future plan is not created or wired here.

## Intake discipline for the next integrator

- Keep the registry under one integrator, with accepted intent/ownership before
  candidate mutation. All source/claim/intent references are bidirectionally
  checked: every claim needs acceptance and every accepted CURRENT claim needs
  accepted current evidence.
- Preserve `no_source` for unlocated legacy material. No implicit next-task
  import from RLayer/TODO/W45/ГЛАВНОЕ/old canonical storage or legacy model
  cache statistics. Historical `docs/0.1.2.6/...` references are not current
  authority merely because they are present in the repository.
- Keep fallback/profile identities explicit but provisional until verified by
  later owner-configured routing. Do not expose configuration secret contents.
  A working route or connectivity probe does not prove complete review logic.
- Gate implementation on the exact immutable candidate + full unfiltered
  base-to-candidate inventory + robust required-test evidence + two independent
  configured review profiles + observed complete body/tail. Machine-parse the
  raw Git NUL records before path authorization; no `owned_paths` diff filter,
  hidden protected/second-owned change or prefix collision is admissible.
  Resolve source/candidate/default repository identities separately rather than
  trusting branch-name strings or current HEAD. Refuse stale, replaced,
  unknown, wrong-root or wrong-history source claims. Preserve repair/reject/timeout/
  malformed/stale outcomes and their lineage. Every unresolved parent finding
  needs a typed disposition in the repair attempt, and every live verdict needs
  independently observed reviewer identity.
- Publish through a durable/idempotent mechanism in a later implementation
  phase; when result is uncertain, stop bounded repetition, reconcile, or wait
  for owner. Process-local disappearance does not prove delivery. Bind every
  observation and event ledger to the attempt/program and reject contradictory
  terminal outcomes.
- `docs/PLAN-QUEUE.md`, version releases, main, remote deployment, server
  publication and background root watchkills are outside this phase/zone.
- Phase 0 has no trusted runtime, provider configuration, lease/deadline
  enforcement or durable transport implementation. The registry's typed
  `future_runtime_boundaries` requirements remain mandatory accepted future
  Phase 2/3/4 dispositions, not optional followups implemented or claimed here.

## Parent integration step

Parent `NextGenSqX Oracle Captain` (thread
`a1ac4355-7c99-4b65-bbd8-741e3ea73e50`) owns integration. It should:

1. freeze a repair candidate commit, then commission fresh read-only full-range
   independent review of its exact base/head and complete body/tail; review the
   exact file list, validator negative controls, and known unimplemented/future
   gates without treating this worker's green self-test as acceptance;
2. re-run declaration validation with the exact four trusted source arguments
   recorded above plus isolated `--self-test` after other-zone integration;
   update stale registry base/pinned source observations as needed instead of
   resolving mechanically to unrelated newer text or using candidate bytes;
3. integrate the explicitly enumerated Phase0 files (the four registry/contract
   documents, schemas, tools and intake examples) plus `docs/README.md` when
   changed. Never use a wildcard that could include separately owned future
   intent records. Verify a new selected-file extraction by rerunning the
   complete self-test from that directory; then execute targeted integration
   checks and the repository acceptance gates requested by the owner plan;
4. independently validate both non-default PR and production boundaries. This
   worker will not push, open/merge a PR, deploy, release, or claim a verified
   autonomous system.
