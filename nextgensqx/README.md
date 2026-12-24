# NextGenSqX — experimental intake

**Status: Phase 0 registry/contract implementation; independent acceptance is not
claimed.** No autonomous supervisor, provider runtime, durable transport, Desktop
integration, or production service is implemented or claimed here. The local executable
is the offline document validator in `tools/check_intake.py`; its sibling control
modules use real temporary Git objects and files.

The typed registry `future_runtime_boundaries` record requires trusted bounded
execution (lease and deadline), provider configuration, worktree fences and
durable transport. Their disposition is `deferred_to_accepted_future_phases`,
with every item explicitly assigned to Phase 2, 3, or 4. Those gates remain
mandatory for the complete program. Phase 0 provides none of these capabilities
and does not import or implement a provider runtime.

## Scope and authority

- Approved plan: `322626b6-b49d-4713-8e7c-c855e450d77a`, approved body revision 4.
- Owner Build item: `cff7c078-f546-4bd3-8598-91aad47f9797 /
  ba349014-2d02-4563-be1e-96250a9db4ed`.
- Non-default integration + verified PR item:
  `4383c6e0-b151-4cdc-be0a-468171e1db75 /
  d357a681-dcb8-4247-8c5a-e8b34e02b053`.
- Original baseline: `75db3fad0aee9cffa6759f8856dd2be528f19f29`.
- This zone owns only `nextgensqx/**` and the one index entry in
  `docs/README.md`. No `docs/PLAN-QUEUE.md`, version release, deployment,
  merge, or production integration is made by this phase.

The [living registry](registry.json) distinguishes **current**, **historical**,
and **intent**, and uses **accepted / provisional / refused** for claims. Accepted
facts mean supported narrow observations; accepted intents mean authorized
future work. Neither is equivalent to passing review, passing checks, phase
completion, or production readiness.

References to separately owned future intent records are deliberately omitted
from this selected-file package. Those records are not executable and do not
validate phases 0–4. They do not replace these preconditions and are
intentionally excluded from the Phase 0 registry acceptance.

## Evidence over memory

At the baseline, `RLAYER.md`, `TODO.md`, `docs/W45.md`, `docs/ГЛАВНОЕ.md`,
`nextgensqx/evidence/supervisor-acceptance.json`, and the old nextgensqx
program/registry are explicitly `no_source`. The legacy canonical next-task
store remains unlocated with `path: null`; no filename or contents are invented.
The validator checks concrete absences at the base with `git ls-tree` and rejects
an absent entry if the path exists. It does not unbounded-search the VPS or make
claims about things outside the recorded path/base.

Sources actually cited are read as immutable Git blobs at the baseline and the
separately specified original CLI source head. Their content SHA-256, line
ranges, and small text assertions are rechecked in that source repository, never
inferred from `--candidate-root`. The typed baseline names the actual origin
repository, canonical non-default ref and exact observed ref-head commit. That
ref must resolve to the recorded head and remain its ancestor of the immutable
base; the observed `origin/HEAD` must also descend from that base. The selected
ref cannot be the default ref, contain a raw-path shorthand, or borrow source
bytes from the candidate checkout.

All Git observation is bounded and fails closed on unknown, missing, replaced or
ambiguous objects and ref movement. A valid source observation is independent
of CURRENT acceptance: it says only that the named strings, hashes and lines
were observed in that explicit repository boundary, not that a provider or
supervisor worked. No source file contents are copied from worktree bytes into
place of Git object verification.

Candidate review coverage never uses `owned_paths` as a Git pathspec filter.
The machine-parsed raw `diff-tree` and binary patch cover the entire
base-to-candidate commit range before authorization is applied. Every modified,
deleted, added, mode/symlink/type-changed or binary path must belong to the fixed
Phase 0 authorization and the attempt's explicit subset. Protected,
second-owned, prefix-collision and excluded future-intent paths are rejected,
even if omitted from an `owned_diff_files` list. Only sorted NUL-framed Git
metadata is parsed; binary patch bytes are opaque review data.

All live evidence is bounded to 1 MiB per file and confined to
`nextgensqx/**` (but not its excluded future-intent subtree) or
`.runtime/nextgensqx/**`. The trusted root is fixed by CLI and traversed with
non-following directory descriptors. Files must be regular, verifier-owned,
single-link and on the root device. Pre-open size, open-descriptor dev/inode,
type/link/owner and size/mtime/ctime are checked before and after a full bounded
read. Early EOF, over-cap reads, mutation, read errors and symlink/ancestor
replacement are rejected. An independent second read and final readback still
compare the exact bytes and digest. There is no live-evidence filesystem fallback
for checked-in fixture declarations.

The registry does not promote design-history documentation, `docs/0.1.2.6/...`
references, or screenshots into current authority without independently pinned
sources. Existing Sqwidix text-task forwarding, `GoalSpec` /
`MissionContract` / `AcceptanceBoard`, compact clean review inputs,
cron/tick/SQLite/monitor modules are **building blocks**, not a claimed
NextGenSqX autonomous supervisor.

The supplied model/configuration identifiers `gpt-6.1-sol-plus` and fallback
`deepseek-v4.1-flash-1214-t2`, plus reviewer profiles `deepseek-a` and
`claude-haiku`, are retained as **intent/configuration strings**. Provider
catalog meaning, availability, actual route, and resolved reviewer identities
are unverified by this directory. No secret files or credential values are read
or serialized. Budgets are seconds, steps and cycles; no token budget exists.

## Files

- [Registry schema](schemas/registry.schema.json) and [registry](registry.json):
  21 source entries (`7 no_source`), 15 narrowly framed claims, and 10 explicit
  acceptance mappings, checked bidirectionally.
- [Attempt schema](schemas/attempt.schema.json), [root example](examples/intake/attempt-root.json),
  [retry example](examples/intake/attempt-retry.json): explicit intent, lineage,
  non-default candidate, required checks, test observations and execution summary.
- [Review schema](schemas/review.schema.json), [technical](examples/intake/review-technical.json),
  [critic](examples/intake/review-critic.json): candidate-bound independent
  sessions, canonical body/tail artifacts, typed findings and non-accepted verdicts.
- [Outbox schema](schemas/outbox.schema.json), [pending/unknown example](examples/intake/outbox-pending-unknown.json):
  explicit pending/delivering/unknown/rejected/delivered matrix, program-bound
  ordered event ledgers, and typed receiver acknowledgement requirements.
- [Contract details](SCHEMA.md): immutable acceptance, finding-resolution,
  complete outbox matrix, supported JSON Schema subset, and offline controls.

All five checked-in examples are `experiment_fixture`, `provisional`, and
unexecuted. Their declared SHA values and synthetic artifacts are not claimed as
existing repository objects or observed provider/session/check evidence. No test
pass is attributed to them. A live acceptance requires an immutable Git candidate
whose exact branch ref resolves to its SHA, an immutable base related to both the
candidate and the repository's resolved `origin/HEAD`, complete owned-diff
inventory, required checks with actual exit-0 typed observations, two distinct
configured independent review sessions, both accepted verdicts, and complete
canonical body/tail coverage. Live rejected and other non-accepted reviews use
the same observed file-backed identity requirements; their verdict never turns
them into fixture declarations.
Missing reviews or failed/unrun checks force a non-accepted state in this checker.
That rule applies in both directions, not merely when an attempt claims acceptance.

Review findings may clear acceptance only as `candidate_repair` or
`owner_referenced_out_of_scope` with a justification and typed candidate-bound
resolution evidence. Open, blocked, or verification-required findings remain
unresolved. A repair gets a new candidate and new binding, rather than rewriting
old proof or replacing candidate SHA by branch HEAD. Every unresolved parent
finding needs a typed disposition bound to the immutable parent review and
diff, old and new candidates, and this attempt's verification evidence. Exact
transition and digest requirements are in [SCHEMA.md](SCHEMA.md).

Pending intent and attempted transport are not delivery. `unknown` remains
unknown; rejected requires explicit receiver rejection. Delivered requires an
observed typed receiver acknowledgement bound to the attempt, operation,
idempotency key and receiver identity. Every live state has an exact compatible
observation sequence and a program-bound hash-chained event ledger; contradictory
extra outcomes are rejected. Acceptance and receiver-acknowledged delivery must
agree. The outbox schema is not an actual networking implementation.

## Checks

From the repository root:

```bash
# Validation of the checked-in declarations uses an explicitly observed source.
python3 nextgensqx/tools/check_intake.py \
  --candidate-root /path/to/candidate-checkout \
  --source-repo /path/to/original-cli-checkout \
  --source-ref refs/heads/impl/nextgen-intake \
  --source-base 75db3fad0aee9cffa6759f8856dd2be528f19f29 \
  --source-head 07b0e23e3f32aba6a1b2e9cf8e680ced4a4a0f9f

# The entire real-Git/filesystem control battery remains local and isolated.
python3 nextgensqx/tools/check_intake.py --self-test
./scripts/check-docs
```

All four source arguments are required for declaration validation. They come
from the trusted CLI caller, not record strings. `--source-head` is the exact
commit to which `--source-ref` resolves; it is not interchangeable with the
candidate ref or whatever HEAD another checkout currently happens to name.
The recorded ref must still resolve to that exact commit and is re-resolved
after source verification. Passing a stale/replaced/missing ref fails closed.
The registry's original-source observation can precede a repair candidate; it
does not assert that the unrelated candidate checkout is its original source.
If the source ref advances, an authorized integrator must produce a new typed
source observation and revalidate it, not silently substitute newer bytes.

`--self-test` uses isolated non-default source repositories, separate candidate
roots, default-ref advancement, two source roots with different bytes, protected
and second-owned hidden changes, binary/mode/type inventories, and real
single-link and filesystem-race controls. Without the four source arguments it
returns `source_binding_validated: false`, even when all other controls pass.

The isolated controls do **not** call a provider, inspect credentials or contact
an external receiver. Their two configured local reviewer identities and local
test receiver exercise document acceptance machinery only. Successful rejection
controls mean this offline checker rejected malformed or contradictory input,
not that NextGenSqX phases or experiments pass. No claim of phase-gate acceptance,
complete repository CI, production acceptance or self-approval is made.

See [RUNBOOK.md](RUNBOOK.md) for the focused repository guards and integration
handoff. The actual future implementer/reviewer/runtime loop, secret-backed
routing, worktree fencing, idempotent delivery, Desktop, and full CI still need
implementation and their own evidence in the approved phases.
