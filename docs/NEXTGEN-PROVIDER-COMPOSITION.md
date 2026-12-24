# Bounded NextGen provider composition — local offline phase

## Honest starting point and authority

The accepted `26c4621a46187a02ecdb4d5f21f1bff497add945` implementation is **not autonomous production NextGenSqX**. Its `ProgramRunner.trusted_fixture` and `NextGenProgramAdapter` use a deterministic fixture, and the NextGen CLI reports that it is "fixture-only (no normal Harness/provider config)". The child processes, detached commits, immutable artifacts, paired-review pipeline and lifecycle store are real; provider-backed composition is the missing piece this branch addresses.

This work follows the owner's explicit [Build authorization](item:cff7c078-f546-4bd3-8598-91aad47f9797/ba349014-2d02-4563-be1e-96250a9db4ed), [ordinary provider-use authorization](item:cff7c078-f546-4bd3-8598-91aad47f9797/ef2ac42d-f3d4-490b-b91c-80e2428e416e), and [local-only publication decision](item:cff7c078-f546-4bd3-8598-91aad47f9797/158e377c-92e4-47a3-b1a3-4bbddf99d7dc). The parent request `c73a32fe-8546-4e38-80ef-9f7cba523d41` scopes this initial phase to architecture, implementation and independent review.

The accepted base is exact commit `26c4621a46187a02ecdb4d5f21f1bff497add945`, tree `16eddbd169dd9e028b0b248a36748f3ab0a3a5a7`. Work is on the non-default local branch `impl/nextgen-provider-composition`. The preserved `impl/nextgen-integration` remains untouched. **No provider call (including catalog probes), deployment, runtime activation, GitHub authentication, push, PR, merge or release is allowed in this phase.**

## Existing routes and the proposed bounded composition

The normal `Config`/`ModelConfig` loader, `read_secret_file` (0600), `_local_model` and `HttpModel`/`FallbackModel` already provide the supported transport. `nextgen_executor.configured_builder` already loads a trusted serialized Config and constructs normal `_default_deps` for the detached child. `ReviewPipeline` already launches fresh technical and client child processes and validates `RouteReply` against the two declared `ReviewerProfile` identities. No new transport, shell provider or installed package is needed.

The implementation must connect those seams rather than reinvent the supervisor:

1. A trusted parent entry point loads the owner-provided `/home/ubuntu/.config/sqwidix/harness.toml` by default. It never prints or serializes a secret and never accepts intake/provider JSON as authority over host, model, key path, profiles, code commands or Git mutations. Tests supply a dedicated temporary 0600 key pointer, never the real file.
2. Only provider host/protocol configuration is exported to a private child configuration file through the existing `configured_builder`. The primary expected model identity is checked before a call. No `max_tokens` is sent; budgets remain finite positive seconds/steps/cycles (one bounded cycle, two build steps plus two review steps).
3. A trusted `ReviewerGateway` constructs main and explicit fallback routes from the same Config, uses per-call remaining seconds, and returns actual observed identities (`RouteIdentity`) rather than declaring an unobserved fallback. Authentication rejection and timeouts propagate typed failures. Every technical/client invocation receives a fresh gateway and the existing fresh `ReviewerSession` in a separate child.
4. The existing program adapter's hard-coded fixture `_spec`, review-profile/spec and artifact identity/verdict assertions need minimal, explicit provider hooks if extension cannot otherwise preserve all lifecycle/store checks. Do not silently bypass `_Mod`, process registration, detached lineage, fresh response/admission proofs, or source integrity. Preserve every existing fixture behavior and exact old-path bytes outside required hooks.
5. `ProgramRunner` already accepts the exact existing `NextGenProgramAdapter` type; no `nextgen_supervisor.py` change, subclass whitelist or constructor bypass is needed. The provider mode of that adapter is constructed explicitly by the trusted parent. The old `nextgen` CLI and its fixture path remain untouched. This trusted command must operate the existing `ProgramGenerationStore` and parent/adapter lifecycle, not create an in-process pretend completion. Its source repository must be clean and its base SHA exact. It creates only a separate detached worktree from the already-clean review base, permits only the nominated file, and seals a candidate commit; no parent tree or mutable parent binding is written. Stop/cancel must reap registered children and not synthesize success.
6. The adapter owns `composition_spec(...)`: fixture mode delegates exactly to its existing construction, while provider mode derives the approved routes and fixed checks from the trusted configuration. At the two final admission/recovery bindings, `nextgen_store.py` uses this method on the already-bound one-use `admission._owner`, not serialized review content or a reconstructed adapter. Keep fresh nonces, exact adapter type and one-use admission.
7. Candidate-free auth, route, malformed-review and deadline failures must remain non-pass with complete cleanup and honest receipts. A receipt records provider/model route, request/candidate/input digests, declared final disposition and outcome, without API keys, secret raw contents or unredacted logs. Final receipt bytes pass the real secret scanner. It is evidence, not a trusted admission capability.

Implement the actual two-review `ReviewerGateway` protocol and its `complete(profile, messages, remaining_seconds=...) -> RouteReply` contract. The paired `super-review` session consumes two fresh typed replies. `SuperReviewerGateway` and `SuperReviewResult` do not exist in the accepted source.

## Offline validation and failure coverage

New focused tests must exercise the real entry point, composed parent adapter and deterministic local/fake gateways, with live transport disabled. Reuse the actual child, detached-git, immutable-candidate, paired-review and store code wherever feasible. Cover:

- default remains fixture-only; opt-in config must be valid, private and explicitly trusted;
- ordinary configured routes, missing/rejected authentication and no authorization for arbitrary intake host/model;
- exact primary/fallback observed identities, including a mismatch and no claimed fallback;
- actual deadline propagation, timeout, cancellation/stop-owner and cleanup/recovery;
- typed review-child stdout/result behavior, including a real `Unexpected stream readiness` assertion before the existing protocol boundary;
- malformed/invalid review, secret-bearing review input, step/deadline exhaustion, no automatic retry or overnight work;
- final receipts without secrets, source/parent/candidate hashes, and no mutation of parent checkout;
- existing `test_nextgen_program_adapter.py`, `test_nextgen_executor.py`, `test_nextgen_review_pipeline.py`, `test_nextgen_policy_models.py` (or their current exact names), and policy close/journal controls remain green.

Local testing is narrowly selected files only. Skip tests when optional pytest is absent, not by copying output or fabricating counts. Guards run from the candidate root: `./scripts/check-docs`, `python3 scripts/secret_scan.py`, `python3 scripts/rename_guard.py`, `python3 scripts/gen_secret_paths.py --check`, `python3 scripts/unwired_guard.py`.

Every new production module is called by a real foreground entry point or has a narrowly justified `scripts/unwired-allowlist.json` entry. Core stdlib dependencies stay `[]`; within-package imports are relative. Do not change `ToolPort`, core nine command flags, A20, production settings or real owner configuration.

## Later live boundary — not approval to execute now

A later request must be one explicit foreground command backed by an owner-opt-in file bound to the reviewed full source commit and tree, the exact source repository/target fenced candidate, transport host selected from the trusted config, remaining seconds/steps/cycles, candidate-only mutation, and technical offline/independent review evidence. Ordinary provider authorization does not itself activate this missing integration or start a service. The parent will publish the proposed exact script invocation, source SHA and evidence before asking for a one-time bounded live acknowledgement; it must not execute a live call in this initial phase or ask for any secret in chat.

The proposed first detached target, subject to the final reviewed implementation's exact fenced contract, is a newly created `harness/tests/nextgen_provider_live_example.txt` in a disposable worktree of this non-default branch, with a short fixed expected content. It is not a claim of self-improvement or production deployment. The live source identity will be filled only after a clean locally committed and independently reviewed candidate exists.

## Explicit local experimental pair-review option

The internal `sqwidix.nextgen_provider_cli` commands `validate`, `run-offline`, and `run-once` accept `--pair-reviews`; `stop` and `status` do not. The option is a typed trusted-caller switch, default `False`; runtime/source JSON, profile aliases, and model text cannot enable it. Without the flag, the existing sequential one-argument review call and all prior result/receipt schemas remain unchanged. With it, the concrete program adapter passes only its already-bound accepted `_ParentReviewPipeline._review_pair` method to the existing review API. Budgets remain two builder steps plus two review steps, one cycle, and the original seconds/deadline.

Paired `validate` only reports `pair_reviews: true` and `children: 0` alongside the existing validation fields, with zero provider calls and no credential resolution or state creation. `run-offline --pair-reviews` remains restricted to literal loopback fixtures. `run-once --pair-reviews` is deliberately rejected before credential resolution or acknowledgement consumption: the legacy one-route live acknowledgement does not authorize pair execution. Future live pair execution requires a separately reviewed bounded two-route configuration and a distinct one-time acknowledgement pinned to the exact flag, source, and reviewed tree. No such live acknowledgement schema or activation is implemented here.
