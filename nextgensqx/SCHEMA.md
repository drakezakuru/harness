# Experimental record contract v2

These envelopes are **documentation and evidence exchange**, not an installed
NextGenSqX supervisor, a replacement `harness.network` protocol, or a promise of
backward-compatible runtime support. `schema_version: 2` applies to the registry,
attempt, review, and outbox envelopes. Each synthetic identity is visibly marked
`experiment_fixture`; `live_observation` is not allowed in checked-in fixtures.

The [implementation attempt schema](schemas/attempt.schema.json),
[review schema](schemas/review.schema.json), and
[outbox schema](schemas/outbox.schema.json) use the shared
[common vocabulary](schemas/common.schema.json).
[two-profile-candidate-review](registry.json) is an authorized future intent,
not an already accepted phase or running service.

## Source and claim semantics

`registry.json` remains a separate source register. Its `baseline` includes the
exact original repository, canonical `refs/heads/...` ref, immutable base and
exact observed source-ref head. These are typed immutable-source observations,
not arbitrary metadata that can select a local checkout. The trusted CLI caller
must independently provide a canonical source repository root, the same full
ref, base and expected head. That ref must resolve to the expected head, be
non-default, preserve base ancestry and remain unchanged at final verification.
The real `origin/HEAD` and its resolved commit are observed independently;
both the selected ref and default must descend from the exact base. No branch
substring test or candidate-root substitution is permitted. Baseline absences
are checked at the base; cited CURRENT object bytes, hashes and lines are read
at the exact observed source head. Refs are resolved again after verification.
Unknown, missing, stale, replaced, differently sourced, or wrong-history inputs
fail closed. The repository identity is the observed non-secret origin URL; no
credentials or provider configuration are read.

The typed `future_runtime_boundaries.trust_requirements` record leaves trusted
bounded execution, lease/deadline enforcement, provider configuration, candidate
worktree fencing and durable transport as mandatory accepted Phases 2–4 gates.
Its disposition is exactly `deferred_to_accepted_future_phases`. Implementing a
provider runtime, supervisor, cancellation/lease enforcement or executor is
forbidden in this Phase 0 zone; no such capability is accepted or claimed.

Every non-empty
`claim.source_entry_ids` must resolve, every claim needs at least one registered
`acceptance_ids` entry, and the claim↔acceptance relation must agree in both
directions. Actionable `temporal_scope: intent` claims require `status: accepted`.
That means the owner authorized the intent; it does **not** mark an implementation,
a test, a review, a phase, production integration, or deployment accepted.

CURRENT source observations carry pinned file SHA-256 values, line anchors and
short assertions. `no_source` entries explicitly have no content digest,
observations or readings. Concrete absent paths are checked with bounded
`git ls-tree` at the immutable base; unlocated stores/catalogues remain unlocated.
An accepted CURRENT claim needs at least one accepted CURRENT literal source
with a pinned content digest and non-empty verified observations. Historical or
`no_source` entries cannot be its only support. Provisional and refused CURRENT
claims are not promoted by this rule.

Jurisdiction over configuration is explicit rather than implied by nearby text.
`model_configuration.configuration_claim_id` resolves to an accepted intent,
`model_configuration.provider_catalog_claim_id` to a provisional CURRENT claim,
and `implementation_boundaries.supervisor_ready_claim_id` to a refused CURRENT
claim. Missing references or the wrong scope/status fail validation; the live
provider catalogue and supervisor-ready capability remain unproved.

An attempt must include both `intent-owner-build` and
`intent-non-default-pr`. Every named claim/intent must resolve, and every named
intent must already have accepted owner backing. Source/claim/acceptance links
can change in a later registry only by rerunning this binding check.

## Candidate, lineage, and evidence

A root has `root_attempt_id == attempt_id` and null parent, retry, and supersession.
Every child has a resolved root with a different ID, one resolved direct parent,
and matching retry/supersession IDs. The parent and child share root and task,
but not candidate SHA. Parent links are traversed to a resolved root; a cycle,
missing parent, dangling root, or same-candidate inheritance is rejected.

Every child also names an immutable `parent_review_artifact` and matching
`parent_review_digest`. Live evidence is `observed_parent_review_set` JSON that
reproduces every parent review, its exact bytes/digest, the parent attempt, program,
and previous candidate. Every unresolved parent finding—including
`blocked_owner`—has exactly one typed disposition in
`parent_finding_dispositions`. A disposition binds parent review/finding IDs,
program, canonical parent-review digest, body/tail artifact digests, previous and
new candidate SHAs, rationale, and at least one evidence artifact. Each live
artifact is `observed_parent_finding_disposition` JSON whose nested `disposition`
object repeats the disposition exactly (apart from its artifact list).
`candidate_repair` requires a distinct candidate and no owner-action fields.
`owner_referenced_out_of_scope` cites accepted intent authority.
`owner_action_required` supplies action ID/text/reference, requires
`owner_reaccept_required`, and keeps the child `blocked_owner`. Missing, duplicate,
wrong-program, wrong-digest, or wrong-candidate dispositions fail closed. Synthetic
fixtures carry only explicitly unobserved lineage declarations, never this live
observation claim.

A live candidate has a 40-character expected SHA equal to the resolved SHA,
`immutable: true`, positive repository-object observations, and a non-default
branch. The checker resolves the symbolic target of `refs/remotes/origin/HEAD`,
requires `base_ref` to name that exact target and the immutable base to be its
ancestor, and never relies on a literal `main`/`master` denylist. `candidate.ref`
must be exactly `refs/heads/<branch>`, resolve to a commit equal to
`candidate.sha`, and differ from the actual default branch name and current
default-tip commit. The current worktree HEAD is not a substitute. The checker
also verifies the Git object and that the exact base is an ancestor of the
candidate. The `owned_paths` declaration is a nonempty subset of the fixed Phase 0
authorization (`nextgensqx/**`, excluding its explicitly selected subdirectory,
and the one `docs/README.md` entry). It is not a source of a Git pathspec filter.
The checker computes an unfiltered raw `diff-tree` inventory and a complete
binary patch over the exact immutable base/candidate commits. It compares every
raw record with the candidate tree, including additions, deletions, executable
mode changes, binary objects, symlinks and regular-to-symlink transitions.
Every single changed path must be explicitly authorized by the attempt; even
one protected, second-owned, prefix-collision, outside-deleted, cross-boundary
renamed or excluded-future path invalidates the attempt. Declared
`candidate.owned_diff_files` must exactly equal that complete, sorted unique
inventory; paths may never disappear into a scoped set diff or misleading
summary. The candidate ref and base are separately resolved from the candidate
CLI root. No `.git` file is treated as evidence.

The locally produced canonical review diff uses the two full immutable commits
and no path limiting. NUL framing applies only to the machine-readable raw
metadata and output boundary; binary payload is preserved opaque bytes, never
parsed as raw front-matter. `--no-renames` makes each cross-boundary move an
explicit deletion and addition. Equivalent fixed queries are:

```bash
git diff-tree --root -r --raw -z --full-index --abbrev=40 \
  --no-renames --no-commit-id "$base" "$candidate" --
git diff-tree --root -r --binary -z --full-index --abbrev=40 \
  --no-renames --no-commit-id --no-ext-diff --no-textconv \
  "$base" "$candidate" --
```

The raw command and named binary patch command must each produce exactly the
same bytes on two independent observations. Its complete per-path inventory and
final canonical tail must not be a path-limited variant.

The validator does **not** execute `test_evidence.command` from an untrusted
record. Check observations are supplied by the later execution evidence boundary.
A live check requires `executed: true`, an observed exit code, and file-backed
typed `observed_check` JSON whose `check_metadata` exactly matches its check ID,
candidate SHA, command, execution flag, result, and exit code. A passing result
must additionally have exit code 0. Live evidence paths are confined to
`nextgensqx/**` or `.runtime/nextgensqx/**` beneath the repository root. Every
path component, including ancestors, must be a non-symlink directory or the final
regular file. The checker caps the explicit pre-open size at 1 MiB, opens each
path component relative to the fixed trusted root with no-follow descriptors,
and compares owner/device, dev/inode, type, link count, size and modification/
change timestamps before and after a complete bounded read. Every live file
must have exactly one link and be owned by the effective verifier. Early EOF,
over-cap reads, mutation and read failures are rejected. A second independent
read must match the descriptor/path identity, exact bytes and SHA-256; another
readback after all helper observations remains mandatory. Bytes can be binary;
there is no text-only or unbounded-read shortcut. More than one typed
check result per check is ambiguous. An unrun check has `not_run`, null exit,
false executed, and a blocking reason. There is no `required: false` shortcut for
required checks.

`required_check_ids` is non-empty and equals the evidence ID set. The executed
set, review requested/executed/required sets, and both reviewers' bindings must
agree. An accepted attempt requires **every required check** observed passed with
exit 0. `execution_summary_evidence` binds the candidate, executed checks, and
outbox IDs to `evidence_artifact`; a live artifact must contain matching
`observed_execution_envelope` JSON.

`blocked_owner` needs file-backed `observed_owner_block` evidence with an owner
action and `owner_reaccept_required`; it cannot accept or cancel itself. These
records do not implement a lease, cancellation mechanism, or durable runner.

## Independent review and finding resolution

The two configured profile slots are `deepseek-a` and `claude-haiku`. Their
configured provider/model semantics remain provisional until a later actual
configuration observation. Every **live** review, regardless of accepted,
rejected, blocked, or other verdict, requires non-empty requested, actual model
and provider identities and a typed `observed_reviewer_identity` artifact. This
observation binds the requested/resolved identities, profile, candidate,
implementer backend session, distinct session/backend-session IDs, clean context,
read-only access, and independence. It is not a credential dump. An accepted
review additionally requires configured identity status, a fully reviewed tail,
and no unresolved findings.

Two accepted reviews must occupy both configured profile slots and be distinct
in both session and backend session. Neither may share an implementer backend
session. A live rejected review therefore preserves real observed identity without
becoming accepted evidence.

`declared_in_session` is an explicitly **unresolved fixture-only review artifact**
with a `declared://` reference. It permits no runtime, configuration, session,
provider, independent-review, or identity claim. Live identity artifacts instead
use a regular contained file with an observed digest. Synthetic attempts and
reviews cannot be `accepted`. The checked-in synthetic outbox examples remain
pending/unknown declarations, never receiver-confirmed delivery.
Body and tail must have different artifact file references, both bind the exact
candidate SHA, and both must be fully observed. The candidate-bound **tail** is the
exact complete canonical diff above, byte-for-byte; the **whole body** must also
contain that diff in its review context. A branch head, shortened file list,
unviewable corpus summary, stale SHA, or same body/tail artifact is insufficient.
Inspector parsing restrictions or a corpus-size limit belong to the later reviewer
runtime, not this offline document checker.

Findings are not free-text resolutions. Their allowed statuses and resolution are:

| finding status | `resolution_kind` | Requirement |
|---|---|---|
| `open` | `unresolved` | No resolution fields/evidence; prevents accepted verdict |
| `verification_required` | `unresolved` | No resolution fields/evidence; prevents accepted verdict |
| `blocked_owner` | `unresolved` | No resolution fields/evidence; prevents accepted verdict |
| `repaired` | `candidate_repair` | Candidate SHA plus reason plus typed resolution evidence |
| `out_of_scope` | `owner_referenced_out_of_scope` | Candidate SHA plus owner-bound reason plus typed resolution evidence |

Live resolution artifacts are `observed_finding_resolution` JSON, binding finding
ID, reviewed candidate, resolution kind, and rationale. A `blocked_owner` finding
additionally requires `owner_action_id`, actionable `owner_action` text, an
`owner_reference` to accepted attempt intent, `owner_reaccept_required`, and
exactly one `observed_owner_action` artifact. That artifact binds the finding,
attempt, candidate, complete action, owner reference, and allowed transition.
Other finding statuses must not carry owner-action fields or evidence.
Out-of-scope does not silently mean fixed. Accepted requires no unresolved finding;
both accepted reviews and all required check outcomes are combined by the checker.
An attempt whose reviews are not both accepted must stay `planned`,
`verification_required`, `repair_required`, `rejected`, `unknown`,
`waiting_owner`, or `blocked_owner` as appropriate.
The same check applies to test outcomes: missing/failed/unknown proof cannot be
silently represented as an accepted attempt.

The immutable resolution is: **repair → commit a distinct immutable candidate →
rerun required checks → rebind both independent reviewers → re-review complete
body/tail → revisit prior findings with typed evidence → only then consider
acceptance**. Old repair or open findings do not become valid by changing HEAD.

## Outbox evidence matrix

Every entry has a stable attempt/operation/idempotency identity. The allowed
states below are semantic combinations, not a running transport:

| State | attempted / count | acknowledged | reconciliation | Required typed evidence |
|---|---|---|---|---|
| `pending` | false / 0 | null | false | `observed_local_pending_buffer`, `buffer_present: true` |
| `delivering` | true / 1 | null | true | `observed_send_started`, `durable_send_started: true` |
| `unknown` | true / 1 | null | true | `observed_transport_error`, `outcome_unknown: true` |
| `rejected` | true / 1 | false | false | `observed_receiver_rejection`, `rejected_by_receiver: true` |
| `delivered` | true / 1 | true | false | `observed_receiver_acknowledgement`, `acknowledged: true` |

Every observation binds its outbox `program_id`, entry ID, attempt ID, and exact
operation/idempotency key. Each state starts with
`process_local_pending_buffer`; `delivering` adds `send_started`, `unknown` adds
`send_started` then `transport_error`, `rejected` adds `send_started` then
`receiver_rejection`, and `delivered` adds `send_started` then `acknowledgement`.
Optional `durable_local_record` observations never replace this exact remaining
sequence. Extra send, error, rejection, or acknowledgement outcomes that
contradict the declared state are rejected rather than ignored.

Live observations also carry consecutive sequence numbers and the previous
artifact's digest. `event_ledger` is a fully observed
`observed_outbox_event_ledger` containing the same program/attempt/entry binding,
declared state, every event kind and artifact digest, and the complete hash chain.
The outbox and observation program IDs must equal the attempt's program, and
attempt/outbox references must agree bidirectionally. Every entry has a stable
attempt/operation/idempotency identity. Receiver acknowledgement additionally
binds receiver ID and acknowledgement ID and points to the same fully observed
artifact in both record locations. A send observation alone is not delivery;
delivered requires exactly one matching typed receiver acknowledgement.

A local buffer, durable record or successful send does not mean receipt. Unknown
is not inferred failure or success, nor permission for unbounded retry. An
accepted attempt and accepted attempt state both require `delivered`; every other
outbox state keeps the attempt non-accepted. Conversely, an accepted attempt
cannot carry an unacknowledged or rejected outbox. Actual networking and
idempotency enforcement are explicitly later runtime gates.

## Validator scope and controls

`tools/check_intake.py` supports local `$ref`, `$defs`, `type`, `properties`,
`required`, `additionalProperties`, `items`, `enum`, `const`, `pattern`,
`minLength`, `maxLength`, `minimum`, `maximum`, `minItems`, `maxItems`, and
`uniqueItems`. JSON Schema metadata `$schema`, `$id`, `title`, and `description`
are honored as declarations, not evaluated. Unknown schema keywords fail closed;
there are no remote references or third-party schema dependencies. Both registry
and typed evidence JSON reject duplicate object keys.

`tools/_intake_controls.py` preserves the static/live contract controls;
`tools/_intake_boundary_controls.py` adds real-Git and descriptor/race boundary
cases through `tools/verification_port.py`. They create isolated candidate and
separate trusted source repositories and use only local fixed Git observations,
local file-backed artifacts and two harmless Git/JSON checks. Source controls
resolve actual non-default refs/head/base ancestry and real origin defaults,
exercise missing/replaced/stale refs and two different source roots, and never
accept a synthesized expected refusal as a positive source proof. Diff controls
exercise protected, second-owned, prefix-collision, deleted, renamed, binary,
symlink and mode/type changes. Filesystem cases include real hardlinks, ancestor
symlinks, pre-open replacement, byte caps, truncation/early EOF, append/same-size
mutation, read errors and final readback races. Fault injections drive actual
owned files/descriptors at those race points; they do not fake provider results.
**No provider is called and no credential configuration is read.** The temporary
two-profile reviewer identities and receiver observation are only machine tests.
The real checked-in examples remain unexecuted fixtures with 0 accepted attempts.

The controls cover fabricated acceptance, empty/missing/mismatched checks,
nonzero exits, missing observation files/digests, ancestor symlink escapes,
nested regular artifacts, resolved non-default refs, stale/non-ancestor candidate
ranges, incomplete/different review artifacts, observed rejected identities,
same sessions, unresolved and resolved findings, parent-finding dispositions,
owner-action requirements, acyclic lineage, bidirectional references, accepted
intent, CURRENT/configuration authority, and all outbox states and contradictions. Passing this
battery means the documented contract and its rejection paths were exercised;
it is **not** a Phase 1 implementation, an actual provider call/service, a
validated roadmap, full repository CI, a production readiness claim, or a merge,
release or deployment approval.
