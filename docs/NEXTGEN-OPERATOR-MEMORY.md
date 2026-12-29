# Offline NextGen curated-memory operator CLI

This document describes the foreground entry point implemented by
[`nextgen_curated_memory_cli.py`](../harness/src/harness/nextgen_curated_memory_cli.py)
for the accepted [`nextgen_curated_memory.py`](../harness/src/harness/nextgen_curated_memory.py)
kernel. It is an additional `python -m sqwidix.nextgen_curated_memory_cli`
entry point, not a new `sqwidix memory` command and not automatic project memory.

## Trust and scope boundary

The command is a local, offline adapter for a trusted foreground operator. It
has no model, provider, broker, credential, Git, network, source-file, home, or
configuration discovery. It does not change directory, migrate project memory,
learn in the background, or retain a persistent model profile.

Every invocation requires all four scope arguments:

- `--root`: an already existing absolute private storage root accepted by the
  kernel. The CLI never creates or repairs it.
- `--workspace`, `--user`, and `--profile`: explicit scope values supplied by
  the operator. The kernel alone validates them and computes the scoped name.

These values select storage; they are not authentication, authorization,
provider visibility, or grants. Likewise, `--approval-ref` is only an opaque
external evidence marker, and `--operator-ref` / `--projection-ref` are opaque
context. None is verified approval or tool authority. Every `put` and `forget`
constructs its public kernel context with `posted_to_provider=False` and reports
that value. The CLI has no provider flags or provider ledger operations.

Run with a package source already available on `PYTHONPATH`; the command does
not select a checkout or installed shadow on the operator's behalf:

```sh
python -m sqwidix.nextgen_curated_memory_cli status \
  --root /absolute/preexisting/private-root \
  --workspace sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --user local-operator --profile local-profile
```

The root must be supplied exactly in the absolute canonical form required by
the kernel. Root ownership, mode, symlink, document, and CAS enforcement remain
in the kernel. A missing, relative, unsafe, or unavailable root produces bounded
`memory_unavailable` JSON rather than a substitute root.

## Commands and input

### `status`

`status` accepts only the four common scope arguments and empty stdin. It opens
a fresh scope and calls the public `ScopedHandle.load()`. It performs no memory
write and emits one of:

- `missing_empty`: no document in a valid cold scope; revision zero;
- `present_empty`: a document exists but has no active projected facts;
- `available`: active facts exist;
- `memory_unavailable`: no safe usable projection exists.

The bounded status view includes `revision`, `raw_sha256`, `head_token`,
`record_count`, `active_fact_count`, `tombstone_count`, and sorted active
`active_fact_ids`. `record_count` includes retained audit records and
tombstones, which distinguishes `present_empty` from a missing document.

### `put`

A `put` additionally requires:

```text
--text FACT
--quote EXACT_QUOTE
--candidate-sha LOWERCASE_40_HEX
--input-sha256 LOWERCASE_64_HEX
--approval-ref OPAQUE_EXTERNAL_MARKER
--mutation-id OPERATOR_MUTATION_ID
--operator-ref OPAQUE_CONTEXT
--projection-ref OPAQUE_CONTEXT
[--head-token EXACT_EARLIER_HEAD]
[--expires-at YYYY-MM-DDTHH:MM:SS.mmmZ]
```

`--expires-at` is optional. When supplied it must be a strict UTC timestamp of the
form `YYYY-MM-DDTHH:MM:SS.mmmZ` (exactly three millisecond digits, calendar-valid
date/time, literal `Z`); any other value is rejected as `invalid_request` with
`reason="invalid_timestamp"` and exit 2. A fact written without `--expires-at` keeps
the legacy shape with no expiry (`expires_at` is `null` on active recall). Expiry
is evaluated only when `recall --as-of` observes the fact; it never deletes or
rewrites the stored record automatically.

The CLI reads operator-supplied binary evidence only from stdin, with one
`read(MAX_DOCUMENT_BYTES + 1)` (1,048,577 bytes) through EOF. Empty, oversized,
and malformed-UTF-8 evidence is rejected before opening or mutating memory.
There is no source path option.

The source digest is SHA-256 over exactly those bytes. The quote digest is
SHA-256 over the exact UTF-8 bytes of the explicit `--quote`. The CLI checks
that quote bytes occur in the decoded source evidence without extraction,
normalization, or truncation. Fact and quote UTF-8 encoding and size limits are
checked before mutation; NFC/display policy and all remaining validation remain
in the kernel. Basis values are operator attestations, not Git verification.

The public objects are constructed directly: `FactBasis(CANDIDATE, INPUT)`,
`FactProvenance("operator_input", "stdin", ...)`,
`TrustedSourceEvidence(source)`, and `FactDraft(...)`. The `stdin` reference is
an opaque label, not a file claim, secret-validation claim, or source discovery.

Example initial write, where `h1:0` is the missing-scope head previously
returned by `status`:

```sh
printf '%s' 'Synthetic evidence contains an exact quote.' |
python -m sqwidix.nextgen_curated_memory_cli put \
  --root /absolute/preexisting/private-root \
  --workspace sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --user local-operator --profile local-profile \
  --text 'Operator supplied fact.' --quote 'an exact quote' \
  --candidate-sha cccccccccccccccccccccccccccccccccccccccc \
  --input-sha256 dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd \
  --approval-ref opaque-external-evidence --mutation-id local-write-001 \
  --operator-ref opaque-local-context --projection-ref opaque-local-projection \
  --head-token h1:0
```

A confirmed new write reports `status="acknowledged"` and
`disposition="written"`. The whitelisted `receipt` contains only the operation,
fact/receipt/mutation/request identifiers, revision, and base/result hashes.
`base_head_token` records the exact head used to compute that kernel request.

### `forget`

`forget` requires the common scope arguments, a `--fact-id` from an earlier
receipt, the same opaque mutation/context arguments as `put`, empty stdin, and
an optional `--head-token`. It calls `ScopedHandle.forget` directly. It never
matches or searches fact text.

A confirmed forget creates a kernel tombstone and a new revision. A subsequent
cold `status` is `present_empty` with zero active facts but nonzero record and
tombstone counts while the accepted kernel retains those audit records. Forget
does not reread or erase the original external source, does not promise secure
erasure, and does not delete or imply a provider ledger.

### `recall`

`recall` requires the four common scope arguments, a `--fact-id` from an earlier
receipt, `--as-of TIMESTAMP`, an optional `--head-token`, and empty stdin. It opens
the scope read-only and calls `ScopedHandle.recall(...)`; it performs no memory
write, no clock fallback, no deletion, and no provider ledger operation.

`--as-of` uses the same strict UTC timestamp form as `put --expires-at`: exactly
`YYYY-MM-DDTHH:MM:SS.mmmZ` (three fractional digits, calendar-valid date/time,
literal `Z`). Bare dates, missing milliseconds, numeric offsets, and invalid
calendar dates produce `invalid_request` with `reason="invalid_timestamp"` and
exit 2. A missing or malformed fact id, missing `--as-of`, or non-empty stdin also
exits 2 as `invalid_request`.

Example with a synthetic placeholder fact id and a strict timestamp:

```sh
python -m sqwidix.nextgen_curated_memory_cli recall \
  --root /absolute/preexisting/private-root \
  --workspace sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --user local-operator --profile local-profile \
  --fact-id fact-0000000000000000000000000000000000000000000000000000000000000000 \
  --as-of 2026-01-02T03:04:06.000Z
```

A stored fact with `expires_at` is expired for the supplied `--as-of` if and only if
`expires_at <= as_of` (the boundary is inclusive: equal timestamps are expired).
An active result (`status="recall_active"`, exit 0) includes the bounded view with
fact text, `fact_id`, `expires_at` (or `null` without expiry), basis digests,
revisions, head token, revision, and scope/raw digests. An expired result
(`status="recall_expired"`, exit 0) deliberately omits the stored fact text and
provenance/basis, retaining only bounded identity, revision, timestamp, head and
digest fields. Expiry changes only this read-only view; the stored record and
audit history are not deleted or rewritten, and no purge is automatic.

Unknown facts (`reason="fact_not_found"`), forgotten facts
(`reason="fact_forgotten"`), a mismatched `--head-token` (`reason="head_mismatch"`),
and corrupt or unavailable storage return `memory_unavailable` with exit 4 and never
include fact text or provenance. `--head-token` on `recall` is only a read-only
assertion of an exact earlier head; it never writes.

## Fresh heads, exact replay, and conflicts

Without `--head-token`, `put` and `forget` use the head obtained from their own
fresh `load()`. The kernel re-reads and enforces that raw-byte and opened-file
identity under its lock. A different legitimate mutation therefore follows CAS
normally, and an explicitly supplied stale head produces `conflict`, not a new
success claim.

The kernel includes the complete `MemoryHead` in a mutation request hash,
including its device/inode/ctime identity. Consequently, merely repeating a CLI
command with a newly loaded head is **not** an exact replay. For cold-process
exact replay, repeat the same complete command, evidence bytes, and the original
`--head-token` from that request's `base_head_token` (or the earlier status
head). The accepted kernel then returns the equal receipt without a write. The
CLI marks this `disposition="replay"`; receipt, base hash, and result hash stay
equal and document bytes/mtime remain unchanged.

For a first write from a missing scope, using `--head-token h1:0` on both
invocations gives an directly repeatable request. The same rule applies to
forget: retain the token used for the original forget and repeat that complete
request. Reusing a mutation ID with any changed request field produces
`mutation_id_reused` conflict; it is not treated as replay.

`write_unknown` is never converted to success, even when its bounded
observation contains a newer revision or result hash. The CLI performs no blind
retry and reports `acknowledged=false`, `retry_performed=false`. An operator
must inspect fresh status and deliberately decide whether an exact replay of
the original request is appropriate.

## Output, redaction, and exits

Each command outcome is one canonical JSON document with sorted keys and a
fixed 8,192-byte output bound. Expected kernel outcomes go to stdout;
argument/input and adapter errors go to stderr. Full kernel results, stored fact
text, quotes, evidence, instructions, source references, approval references,
operator/projection references, private paths, and raw argparse values are never
serialized. Reasons are reduced to bounded type-like characters. Unexpected
exceptions produce typed generic JSON rather than a stack trace. Argparse help,
`KeyboardInterrupt`, and `SystemExit` retain their natural behavior.

| Exit | Meaning |
|---:|---|
| 0 | `missing_empty`, `present_empty`, `available`, `recall_active`, `recall_expired`, confirmed write, or exact replay |
| 2 | `invalid_request`: arguments, stdin, UTF-8/evidence/head/timestamp precheck, or typed kernel field validation |
| 3 | `conflict`: stale/CAS conflict or mutation ID reuse |
| 4 | `memory_unavailable`: unsafe/unavailable state, `fact_not_found`, `fact_forgotten`, `head_mismatch`, or a kernel rejection not reclassified as input syntax |
| 5 | `write_unknown`: durable publication result remains unknown; no retry occurred |
| 65 | `serialization_error` |
| 70 | bounded unexpected `internal_error` |
| 74 | local stream `io_error` |

No nonzero exit is an acknowledged success. In particular, corrupt stored bytes
remain untouched and `memory_unavailable` preserves their actual
`raw_sha256`; corruption never becomes a blank or `missing_empty` projection.
