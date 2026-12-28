"""Public trusted construction of one bounded provider ``ProgramRunner``.

There is deliberately no provider subclass: both ``ProgramRunner`` and the
store require the concrete ``NextGenProgramAdapter`` type. The typed provider
composition supplies all non-fixture behavior while preserving those exact
lifecycle and one-use admission checks.
"""
from __future__ import annotations

import json

from .nextgen_policy import NextGenPolicy, RootBinding
from .nextgen_program_adapter import NextGenProgramAdapter
from .nextgen_provider_runtime import (
    PROVIDER_ACTION, PROVIDER_TOOL, ProviderComposition, configured_provider_builder,
)
from .nextgen_store import NextGenStore
from .nextgen_supervisor import ProgramRunner
from .nextgen_work import (
    AttemptBudget, OwnerGrant, RetryPolicy, StopSemantics, WorkIntent, canonical_json,
)


def provider_grant(composition: ProviderComposition) -> OwnerGrant:
    return OwnerGrant(
        composition.program_id, "provider-detached-grant", 1, composition.decision_ref,
        (PROVIDER_ACTION,), (PROVIDER_TOOL,), (composition.target,),
    )


def provider_intent(binding: RootBinding, composition: ProviderComposition) -> WorkIntent:
    """Create only a non-fixture, one-file, one-attempt immutable intake."""
    from .nextgen_policy import PolicyError

    if type(binding) is not RootBinding or binding.fixture:
        raise PolicyError("root:provider_prebound_required")
    grant = provider_grant(composition)
    # The model receives a task, never authority over tools, providers, hosts,
    # credentials, imports, or commands. Verification uses selected_input_json.
    title = (
        "Create or replace only " + composition.target
        + " with the exact UTF-8 content below, then return finish. "
        + "Do not call shell or write any other path. Exact content JSON: "
        + json.dumps(composition.content, ensure_ascii=True)
    )
    if composition.target_edit is not None:
        composition.validate_source_target(binding.path)
        title = composition.target_edit_goal()
    return WorkIntent(
        program_id=composition.program_id,
        task_id=composition.task_id,
        stable_task_key=composition.task_id,
        title=title,
        source_ref="provider:trusted-config:" + composition.config_digest,
        parent_id=None,
        parent_attempt_id=None,
        branch=composition.branch,
        worktree=".",
        session_id="provider-builder-session",
        grant=grant,
        owner_id="human:local-owner",
        selected_action=PROVIDER_ACTION,
        selected_input_json=canonical_json(composition.selected_input()),
        owned_paths=(composition.target,),
        tools=(PROVIDER_TOOL,),
        parent_base_sha=composition.base_sha,
        evidence_paths=(composition.target,),
        budget=AttemptBudget(composition.seconds, composition.budget.steps, composition.budget.cycles),
        retry=RetryPolicy(max_attempts=1, backoff_seconds=0.0),
        stop=StopSemantics(cancel_grace_seconds=0.2, pause_between_attempts=False),
        accepted_intent=True,
        fixture=False,
        priority=0,
    )


def trusted_provider_runner(binding: RootBinding, composition: ProviderComposition, *,
                            store: NextGenStore, pair_reviews=False) -> ProgramRunner:
    """The explicit foreground seam used by both public CLI and real E2E tests."""
    if type(pair_reviews) is not bool:
        raise TypeError("provider:pair_reviews_requires_bool")
    intent = provider_intent(binding, composition)
    policy = NextGenPolicy(provider_grant(composition), max_pending_candidates=1)
    policy.validate_intent(intent)
    adapter = NextGenProgramAdapter(
        binding,
        state_root=store.directory / "composition",
        seconds=composition.seconds,
        builder=configured_provider_builder,
        gateway_factory=lambda settings: composition.reviewer_gateway(settings["runtime_config_ref"]),
        provider=composition,
        pair_reviews=pair_reviews,
    )
    # Keep this as a concrete construction assertion, not a lifecycle patch.
    if type(adapter) is not NextGenProgramAdapter:
        raise TypeError("provider:concrete_adapter_required")
    return ProgramRunner(binding, policy, (intent,), composition.config_digest,
                         store=store, program_adapter=adapter)


__all__ = ["provider_grant", "provider_intent", "trusted_provider_runner"]
