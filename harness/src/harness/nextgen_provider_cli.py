"""Foreground CLI for explicitly trusted NextGen provider compositions.

``prepare-once`` assembles one literal offline input set without provider or
credential access. ``prepare-live-once`` assembles a distinct owner-ACK proposal
from an existing private binding, still without provider, credential, or ACK access.
``validate`` performs no provider calls and creates no candidate. ``inspect-once``
only reopens already validated state/receipt evidence through read-only database
connections, without ACK or credential access. ``run-offline``
is restricted to literal loopback mocks. ``run-once`` is the later live boundary
and requires a one-time acknowledgement pinned to the exact reviewed input; this
phase tests its validation but does not execute a live provider request.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text
from .model import validate_provider_call_receipt
from .nextgen_policy import NextGenPolicy, PolicyError, prebind_root
from .nextgen_owner_integration import integrate_once
from .nextgen_program_store import GenerationExecution, GenerationReview, read_composition_file
from .nextgen_provider_adapter import provider_grant, provider_intent, trusted_provider_runner
from .nextgen_provider_inspection import inspect_provider_state
from .nextgen_provider_preparation import _live_ack_values, prepare_live_once, prepare_once
from .nextgen_transport_failure import MAX_OBSERVED_AT_UNIX_S
from .nextgen_provider_runtime import (
    ACK_FORMAT, ACK_ID_RE, CONFIG_FORMAT, DECISION_REF_LIVE_PREFIX, DECISION_REF_OFFLINE_PREFIX,
    DEFAULT_HARNESS_CONFIG, ProviderComposition, ProviderConfigError, ProviderRoute,
    ProviderTargetEdit, load_provider_routes, read_private_json, require_decision_ref,
)
from .nextgen_review_artifact import ReviewArtifact, _git, assert_reviewable_text
from .nextgen_review_models import canonical
from .nextgen_store import NextGenStore, find_generation_result
from .nextgen_work import (
    AttemptLease, TaskStatus, WorkError, load_json_object, reject_budget_aliases,
)


class ProviderCliError(WorkError):
    pass


def _composition(composition_path: str, harness_path: str) -> ProviderComposition:
    raw, raw_bytes, _path = read_private_json(composition_path)
    expected = {"format", "source_repository", "branch", "base_sha", "base_tree", "program_id",
                "task_id", "target", "content", "seconds", "decision_ref"}
    if set(raw) - expected - {"target_edit"} or set(raw) != expected | ({"target_edit"} if "target_edit" in raw else set()) \
            or raw.get("format") != CONFIG_FORMAT:
        raise ProviderConfigError("provider:composition_schema")
    decision_ref = require_decision_ref(raw.get("decision_ref"))
    reject_budget_aliases(raw)
    offline = decision_ref.startswith(DECISION_REF_OFFLINE_PREFIX)
    primary, fallback = load_provider_routes(harness_path, offline=offline)
    route_digest = hashlib.sha256(canonical({
        "primary": primary.as_dict(), "fallback": None if fallback is None else fallback.as_dict(),
    })).hexdigest()
    config_digest = "sha256:" + hashlib.sha256(canonical({
        "composition": raw, "composition_sha256": hashlib.sha256(raw_bytes.rstrip(b"\n")).hexdigest(),
        "route_sha256": route_digest,
    })).hexdigest()
    fields = {name: raw[name] for name in expected - {"format"}}
    if "target_edit" in raw:
        fields["target_edit"] = ProviderTargetEdit.from_dict(raw["target_edit"])
    return ProviderComposition(**fields, config_digest=config_digest, primary=primary, fallback=fallback)


def _clean_binding(composition: ProviderComposition):
    binding = prebind_root(composition.source_repository, program_id=composition.program_id,
                           branch=composition.branch)
    if binding.fixture or binding.base_sha != composition.base_sha:
        raise ProviderConfigError("provider:source_base_mismatch")
    tree = _git(binding.path, "rev-parse", composition.base_sha + "^{tree}", text=True).strip()
    if tree != composition.base_tree or _git(binding.path, "rev-parse", "HEAD", text=True).strip() != composition.base_sha:
        raise ProviderConfigError("provider:source_tree_mismatch")
    if _git(binding.path, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", text=True):
        raise ProviderConfigError("provider:source_dirty")
    binding.verify()
    return binding


def _state_path(value: str, source: Path) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=False) != path or path.is_symlink() \
            or path == source or source in path.parents or path.exists() and not path.is_dir():
        raise ProviderConfigError("provider:state_path")
    if path.exists() and (path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o700):
        raise ProviderConfigError("provider:private_state_required")
    return path


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid() \
            or stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise ProviderConfigError("provider:private_state_required")


def _load(arguments: argparse.Namespace, *, credentials: bool = False):
    composition = _composition(arguments.composition, arguments.harness_config)
    # Bind mode to this single canonical load before any credentials, ACK or state effect.
    if arguments.command == "run-offline" and not composition.offline:
        raise ProviderConfigError("provider:offline_mode_required")
    if arguments.command == "run-once" and composition.offline:
        raise ProviderConfigError("provider:live_mode_required")
    binding = _clean_binding(composition)
    state = _state_path(arguments.state_dir, binding.path)
    if composition.target_edit is not None:
        # Prove exact source bytes before credentials, model construction or state creation.
        composition.validate_source_target(binding.path)
    if arguments.command in {"run-offline", "run-once"}:
        # Also validates title/input bounds and protected-target policy before
        # any credential, ACK or state effect.
        intent = provider_intent(binding, composition)
        NextGenPolicy(provider_grant(composition), max_pending_candidates=1).validate_intent(intent)
    if credentials and (composition.offline or arguments.command == "run-offline"):
        composition.assert_credentials()
    if arguments.command not in {"run-offline", "run-once"}:
        # Also validates title/input bounds before any process or state mutation.
        provider_intent(binding, composition)
    return composition, binding, state


def _ack_command(arguments: argparse.Namespace) -> list[str]:
    command = [arguments.command, "--composition", arguments.composition,
               "--harness-config", arguments.harness_config, "--state-dir", arguments.state_dir,
               "--live-ack", arguments.live_ack]
    if arguments.resume:
        command.append("--resume")
    return command


def _same_json_value(raw: Any, expected: Any) -> bool:
    """Recursively require one exact JSON type and value, never numeric coercion."""
    if type(raw) is not type(expected):
        return False
    if isinstance(expected, dict):
        return raw.keys() == expected.keys() and all(
            _same_json_value(raw[name], value) for name, value in expected.items()
        )
    if isinstance(expected, list):
        return len(raw) == len(expected) and all(
            _same_json_value(raw_item, expected_item)
            for raw_item, expected_item in zip(raw, expected)
        )
    return raw == expected


def _matches_live_ack(raw: Any, composition: ProviderComposition, command: list[str]) -> bool:
    """Pure strict admission comparison; performs no ACK, state or credential IO."""
    if not isinstance(raw, dict):
        return False
    comparisons = _live_ack_values(composition, command)
    expected = {"format", "ack_id", "one_time", *comparisons}
    ack_id = raw.get("ack_id")
    return set(raw) == expected and raw.get("format") == ACK_FORMAT \
        and raw.get("one_time") is True and not composition.offline \
        and isinstance(ack_id, str) \
        and ACK_ID_RE(ack_id) is not None \
        and composition.decision_ref == DECISION_REF_LIVE_PREFIX + ack_id \
        and all(_same_json_value(raw.get(name), value) for name, value in comparisons.items())


def _consume_live_ack(arguments: argparse.Namespace, composition: ProviderComposition, state: Path) -> str:
    raw, raw_bytes, _path = read_private_json(arguments.live_ack)
    if not _matches_live_ack(raw, composition, _ack_command(arguments)):
        raise ProviderConfigError("provider:live_ack_mismatch")
    acknowledgements = state / "live-acks"
    # Create the validated root before a nested child. ``parents=True`` applies
    # the requested mode only to the leaf, not to newly created parent folders.
    _private_directory(state)
    _private_directory(acknowledgements)
    marker = acknowledgements / (raw["ack_id"] + ".json")
    proof = {"format": "nextgen.provider-live-ack-consumption.v1", "ack_id": raw["ack_id"],
             "ack_sha256": hashlib.sha256(raw_bytes.rstrip(b"\n")).hexdigest(),
             "disposition": "consumed-before-any-provider-call"}
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(marker, flags, 0o600)
    except FileExistsError as exc:
        raise ProviderConfigError("provider:live_ack_already_consumed") from exc
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(canonical(proof))
    return hashlib.sha256(raw_bytes.rstrip(b"\n")).hexdigest()


def _bounded_json(root: Path, path: Path) -> dict[str, Any]:
    relative = path.relative_to(root)
    raw, _digest, _info = read_composition_file(root, relative)
    return load_json_object(raw)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw.rstrip(b"\n")).hexdigest()


_PROVIDER_COUNTERS = ("reserved_attempts", "transport_started", "transport_completed", "transport_incomplete",
                      "blocked_attempts", "exhaustion_count", "remaining_allocation")


def _read_provider_call_receipt(root: Path, relative: Path, role: str) -> dict[str, Any]:
    try:
        raw, _digest, _info = read_composition_file(root, relative)
        value = load_json_object(raw)
        if raw.rstrip(b"\n") != canonical(value):
            raise ProviderCliError("provider:call_receipt_mismatch")
        return validate_provider_call_receipt(value, expected_role=role)
    except (OSError, ValueError, TypeError, WorkError) as exc:
        raise ProviderCliError("provider:call_receipt_mismatch") from exc


def _provider_call_usage(store: NextGenStore, composition: ProviderComposition) -> dict[str, Any]:
    """Reopen only derived per-child receipts; never claim server-side usage."""
    root = (store.directory / "composition").resolve(strict=True)
    roles = {role: {"limit": composition.call_entitlement(role).limit, "receipts": []}
             for role in ("builder", "technical", "client")}
    try:
        attempts = store.attempts(composition.task_id)
        attempt = attempts[-1] if attempts else None
        request_id = "gen-" + attempt.attempt_id if attempt is not None else ""
        if attempt is not None:
            builder = Path("executor") / request_id / request_id / "runtime" / "provider-call-receipt.json"
            if (root / builder).is_file():
                roles["builder"]["receipts"].append(_read_provider_call_receipt(root, builder, "builder"))
            receipt_root = Path("inputs") / (request_id + ".json.review.provider-calls")
            directory = root / receipt_root
            if directory.is_dir():
                entries = sorted(directory.iterdir(), key=lambda path: path.name)
                if len(entries) > 16:
                    raise ProviderCliError("provider:call_receipt_mismatch")
                for path in entries:
                    if path.name.endswith(".lineage.json"):
                        continue
                    role = next((item for item in ("technical", "client")
                                 if path.name.startswith(item + "-")), None)
                    suffix = "" if role is None else path.name[len(role) + 1:]
                    if role is None or re.fullmatch(
                            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\.json", suffix) is None:
                        raise ProviderCliError("provider:call_receipt_mismatch")
                    roles[role]["receipts"].append(_read_provider_call_receipt(
                        root, receipt_root / path.name, role))
    except ProviderCliError:
        raise
    except (OSError, ValueError, TypeError, WorkError) as exc:
        raise ProviderCliError("provider:call_receipt_mismatch") from exc

    for role, entry in roles.items():
        receipts = entry["receipts"]
        for name in _PROVIDER_COUNTERS:
            entry[name] = sum(item[name] for item in receipts)
    total = {"limit": sum(entry["limit"] for entry in roles.values())}
    for name in _PROVIDER_COUNTERS:
        total[name] = sum(entry[name] for entry in roles.values())
    return {"format": "nextgen.provider-call-usage.v1", "scope": "child-process-receipts-no-distributed-quota",
            "roles": roles, "total": total}


def _assert_accepted_call_usage(usage: dict[str, Any], composition: ProviderComposition) -> None:
    expected = {"builder": 3 if composition.target_edit is not None else 2,
                "technical": 1, "client": 1}
    expected_total = sum(expected.values())
    for role, count in expected.items():
        entry = usage["roles"][role]
        if len(entry["receipts"]) != 1 or entry["reserved_attempts"] != count \
                or entry["transport_started"] != count or entry["transport_completed"] != count \
                or entry["remaining_allocation"] != 0:
            raise ProviderCliError("provider:accepted_call_usage_mismatch")
    total = usage["total"]
    if total["reserved_attempts"] != expected_total or total["transport_started"] != expected_total \
            or total["transport_completed"] != expected_total or total["transport_incomplete"] != 0 \
            or total["blocked_attempts"] != 0 or total["exhaustion_count"] != 0 \
            or total["remaining_allocation"] != 0:
        raise ProviderCliError("provider:accepted_call_usage_mismatch")


def _run_receipt(store: NextGenStore, composition: ProviderComposition, *,
                 source_status_before: str, source_head_before: str,
                 live_ack_sha256: str = "") -> dict[str, Any]:
    task = store.task(composition.task_id)
    attempts = store.attempts(composition.task_id)
    attempt = attempts[-1] if attempts else None
    lease = AttemptLease(task.task_id, attempt.attempt_id, attempt.lease_epoch,
                         attempt.run_id, attempt.run_epoch, attempt.task_revision) if attempt is not None else None
    records = store.program().records(lease) if lease is not None else []
    candidates = [GenerationExecution.from_dict(item["record"]) for item in records if item["kind"] == "candidate"]
    reviews = [GenerationReview.from_dict(item["record"]) for item in records if item["kind"] == "reviewed"]
    if len(candidates) > 1 or len(reviews) > 1:
        raise ProviderCliError("provider:receipt_lineage")
    execution = candidates[0] if candidates else None
    review = reviews[0] if reviews else None
    composition_root = (store.directory / "composition").resolve(strict=True)
    execution_result = find_generation_result(execution, composition_root) if execution is not None else None
    review_result = _bounded_json(composition_root, Path(review.result_path)) if review is not None else None
    candidate = execution.candidate if execution is not None else None
    artifact = ReviewArtifact(Path(candidate.artifact_path)).validated_read() if candidate is not None else None
    request_sha256 = ""
    if execution is not None:
        request = composition_root / "executor" / ("gen-" + attempt.attempt_id) / (
            "gen-" + attempt.attempt_id) / "executor-request.json"
        request_sha256 = _sha(read_composition_file(composition_root, request.relative_to(composition_root))[0])
    routes = {
        "builder": None if execution_result is None else {
            "provider_identity": execution_result.get("builder_provider_identity"),
            "model_identity": execution_result.get("builder_model_identity"),
        },
        "reviewers": [],
    }
    route_receipts = []
    if review_result is not None:
        for raw_attempt in review_result.get("attempts", []):
            for view in ("technical", "client"):
                decision = raw_attempt.get(view)
                if decision is None:
                    continue
                routes["reviewers"].append({
                    "view": view, "provider_identity": decision["provider_identity"],
                    "model_identity": decision["model_identity"],
                    "fallback_identities": decision["fallback_identities"],
                })
                route_receipts.append({
                    "view": view, "session_id": decision["session_id"],
                    "process_receipt_sha256": _sha(read_composition_file(
                        composition_root,
                        (Path(review.result_path).parent / "processes" / decision["session_id"] /
                         "process-receipt.json").relative_to(composition_root))[0]),
                    "decision_sha256": hashlib.sha256(canonical(decision)).hexdigest(),
                })
    outbox = store.outbox()
    accepted = task.status is TaskStatus.REVIEWED and candidate is not None and review is not None \
        and review.verdict == "accepted" and len(outbox) == 1 \
        and outbox[0].payload.get("candidate_ref") == candidate.to_dict() \
        and outbox[0].payload.get("integration") == "pending-separate-integrator"
    if task.status is TaskStatus.REVIEWED and not accepted:
        raise ProviderCliError("provider:reviewed_without_detached_handoff")
    provider_call_usage = _provider_call_usage(store, composition)
    if accepted:
        _assert_accepted_call_usage(provider_call_usage, composition)
    source_head_after = _git(composition.source_repository and Path(composition.source_repository),
                             "rev-parse", "HEAD", text=True).strip()
    source_status_after = _git(Path(composition.source_repository), "status", "--porcelain=v1",
                               "--untracked-files=all", "--ignored=matching", text=True)
    if source_head_after != source_head_before or source_status_after != source_status_before \
            or source_status_after or source_head_after != composition.base_sha:
        raise ProviderCliError("provider:parent_tree_changed")
    source_tree_after = _git(Path(composition.source_repository), "rev-parse", "HEAD^{tree}", text=True).strip()
    if source_tree_after != composition.base_tree:
        raise ProviderCliError("provider:parent_tree_changed")
    digest_input = composition.selected_input()
    receipt = {
        "format": "nextgen.provider-run-receipt.v1",
        "mode": "offline-loopback" if composition.offline else "one-time-live-acknowledged",
        "final_disposition": "detached-reviewed-not-integrated" if accepted else "nonpass-not-integrated",
        "task_status": task.status.value,
        "reason": task.reason or "",
        "integrated": False,
        "source_repository": composition.source_repository,
        "source_branch": composition.branch,
        "source_sha": composition.base_sha,
        "source_tree_sha256": composition.base_tree,
        "parent_head_unchanged": True,
        "parent_status_clean": True,
        "candidate_sha": "" if candidate is None else candidate.candidate_sha,
        "candidate_tree_sha256": "" if artifact is None else artifact.candidate.tree_sha,
        "candidate_artifact_sha256": "" if candidate is None else candidate.artifact_sha256,
        "candidate_input_sha256": "" if candidate is None else candidate.input_sha256,
        "candidate_body_sha256": "" if candidate is None else candidate.body_sha256,
        "candidate_tail_sha256": "" if candidate is None else candidate.tail_sha256,
        "intent_digest": task.intent.intent_digest,
        "input_sha256": hashlib.sha256(canonical(digest_input)).hexdigest(),
        "config_digest": composition.config_digest,
        "route_sha256": composition.route_digest,
        "executor_request_sha256": request_sha256,
        "execution_result_sha256": "" if execution is None else execution.result_sha256,
        "review_request_sha256": "" if review is None else hashlib.sha256(canonical(review.review_spec)).hexdigest(),
        "review_result_sha256": "" if review is None else review.result_sha256,
        "route_receipts": route_receipts,
        "routes": routes,
        "budget": {"seconds": composition.seconds, "steps": composition.budget.steps,
                   "cycles": composition.budget.cycles},
        "live_ack_sha256": live_ack_sha256,
        "provider_transport": "literal-loopback-mock" if composition.offline else "configured-openai-compatible",
        "provider_call_usage": provider_call_usage,
        "evidence_not_admission": True,
    }
    # Receipt bytes themselves cross the canonical unreviewable-content fence.
    raw = canonical(receipt)
    assert_reviewable_text(raw.decode("utf-8"))
    directory = store.directory / "receipts"
    _private_directory(directory)
    atomic_write_text(directory / (composition.task_id + ".json"), raw.decode("utf-8"), encoding="utf-8")
    return receipt


def _dispatch(arguments: argparse.Namespace) -> dict[str, Any]:
    if arguments.command == "run-once" and arguments.pair_reviews:
        # The old one-route acknowledgement cannot authorize pair-live. A
        # separately reviewed two-route design and distinct ack are required.
        raise ProviderConfigError("provider:pair_live_requires_distinct_ack")
    if arguments.command == "prepare-once":
        return prepare_once(arguments)
    if arguments.command == "prepare-live-once":
        return prepare_live_once(arguments)
    if arguments.command == "integrate-once":
        composition = _composition(arguments.composition, arguments.harness_config)
        state = _state_path(arguments.state_dir, Path(composition.source_repository))
        return integrate_once(composition, state, destination=arguments.destination,
                              branch=arguments.branch, apply=arguments.apply)
    if arguments.command == "inspect-once":
        if arguments.as_of_unix_s is not None and not arguments.recovery:
            raise ProviderCliError("provider:recovery_clock_requires_recovery")
        as_of = None
        if arguments.as_of_unix_s is not None:
            # Bound the decimal text before int conversion as well as the typed
            # epoch. argparse itself remains unchanged for every other command.
            raw_clock = arguments.as_of_unix_s
            if not isinstance(raw_clock, str) or re.fullmatch(r"[0-9]{1,12}", raw_clock) is None:
                raise ProviderCliError("provider:recovery_clock_invalid")
            as_of = int(raw_clock)
            if not 0 <= as_of <= MAX_OBSERVED_AT_UNIX_S:
                raise ProviderCliError("provider:recovery_clock_invalid")
        composition, binding, state = _load(arguments)
        return inspect_provider_state(
            composition, binding, state, recovery=arguments.recovery, as_of_unix_s=as_of,
        )
    if arguments.command == "validate":
        # Explicit pair validation is configuration-only, including no secret
        # resolution. The legacy default validation flow remains byte-stable.
        composition, binding, _state = _load(arguments, credentials=not arguments.pair_reviews)
        result = {
            "format": "nextgen.provider-validation.v1", "status": "validated",
            "mode": "offline-loopback" if composition.offline else "live-ack-required",
            "source_sha": composition.base_sha, "source_tree_sha256": composition.base_tree,
            "target": composition.target, "route_sha256": composition.route_digest,
            "config_digest": composition.config_digest, "provider_calls": 0,
            "candidate_created": False, "source_branch": binding.branch,
        }
        if arguments.pair_reviews:
            result.update(pair_reviews=True, children=0)
        return result
    if arguments.command in {"stop", "status"}:
        composition, binding, state = _load(arguments)
        with NextGenStore(state) as store:
            if arguments.command == "status":
                return {"command": "status", "provider_calls": 0, "status": store.status()}
            runner = trusted_provider_runner(binding, composition, store=store)
            store.initialize(binding, runner.policy, (provider_intent(binding, composition),),
                             composition.config_digest)
            return {"command": "stop", "provider_calls": 0, **runner.stop()}
    composition, binding, state = _load(arguments, credentials=True)
    live_ack_sha256 = _consume_live_ack(arguments, composition, state) \
        if arguments.command == "run-once" else ""
    if arguments.command == "run-once":
        # A valid one-time acknowledgement precedes any secret resolution.
        composition.assert_credentials()
    source_head_before = _git(binding.path, "rev-parse", "HEAD", text=True).strip()
    source_status_before = _git(binding.path, "status", "--porcelain=v1",
                                  "--untracked-files=all", "--ignored=matching", text=True)
    with NextGenStore(state) as store:
        runner = trusted_provider_runner(binding, composition, store=store,
                                         pair_reviews=arguments.pair_reviews)
        # Re-prove the current HEAD/tree/base immediately before the sole run.
        _clean_binding(composition)
        result = runner.run_bounds(1, resume=arguments.resume)
        receipt = _run_receipt(store, composition, source_status_before=source_status_before,
                               source_head_before=source_head_before, live_ack_sha256=live_ack_sha256)
        return {"command": arguments.command, "mode": receipt["mode"], "provider_calls": "loopback-only" \
                if composition.offline else "one-time-acknowledged", "result": result, "receipt": receipt,
                "receipt_path": str((store.directory / "receipts" / (composition.task_id + ".json")).resolve())}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nextgen-provider", description="Bounded trusted provider composition")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "inspect-once", "run-offline", "run-once", "stop", "status"):
        command = commands.add_parser(name)
        command.add_argument("--composition", required=True)
        command.add_argument("--harness-config", default=DEFAULT_HARNESS_CONFIG)
        command.add_argument("--state-dir", required=True)
        command.add_argument("--live-ack", default="")
        command.add_argument("--resume", action="store_true")
        if name == "inspect-once":
            command.add_argument(
                "--recovery", "--recovery-checklist", action="store_true", default=False,
            )
            command.add_argument(
                "--as-of-unix-s", "--operator-as-of-unix-s", dest="as_of_unix_s", default=None,
            )
        if name in {"validate", "run-offline", "run-once"}:
            command.add_argument("--pair-reviews", action="store_true", default=False)
    prepare = commands.add_parser(
        "prepare-once", help="Assemble one literal offline-loopback provider input set",
    )
    sources = prepare.add_mutually_exclusive_group(required=True)
    sources.add_argument("--source-repository", help="Existing canonical private prebound source")
    sources.add_argument("--fixture-root", help="New private Git fixture to create, or exact replay")
    prepare.add_argument("--branch", required=True)
    prepare.add_argument("--program-id", required=True)
    prepare.add_argument("--task-id", required=True)
    prepare.add_argument("--target", required=True, help="One relative unprotected target path")
    prepare.add_argument("--content", required=True, help="Exact bounded UTF-8 target content")
    prepare.add_argument(
        "--target-edit-source-sha256", default=None,
        help="Bind an existing source target's exact 64-hex SHA-256; enables offline read-write-finish",
    )
    prepare.add_argument("--base-url", required=True, help="Literal loopback OpenAI-compatible base URL")
    prepare.add_argument("--model", required=True, help="Explicit offline mock model identity")
    prepare.add_argument("--key-file", required=True, help="Canonical owned 0600 key reference; bytes not read")
    prepare.add_argument("--seconds", default="30", help="Finite route/task seconds in the existing 0.001..300 bounds")
    prepare.add_argument("--output-dir", required=True, help="Dedicated private directory for three new outputs")
    prepare.add_argument("--state-dir", required=True, help="Selected future run state; not created by preparation")
    for name in ("live-ack", "decision-ref", "fallback-url", "fallback-model", "fallback-key-file",
                 "retry-max", "max-tokens", "model-profile", "global-profile", "goal", "config-extra",
                 "secret-config", "upstream-base-sha", "upstream-base-tree", "proposal-ack-id", "proposal-ack-path"):
        prepare.add_argument("--" + name, default=None, help=argparse.SUPPRESS)
    for name in ("resume", "model-verified", "pair-reviews"):
        prepare.add_argument("--" + name, action="store_true", default=False, help=argparse.SUPPRESS)
    live = commands.add_parser(
        "prepare-live-once", help="Assemble one literal live proposal; owner ACK remains separate",
    )
    live.add_argument("--source-repository", required=True,
                      help="Existing canonical 0700 private prebound source; never a new fixture")
    live.add_argument("--fixture-root", default=None, help=argparse.SUPPRESS)
    live.add_argument("--branch", required=True)
    live.add_argument("--program-id", required=True)
    live.add_argument("--task-id", required=True)
    live.add_argument("--target", required=True,
                      help="One relative unprotected literal-new or explicitly bound existing target")
    live.add_argument("--content", required=True, help="Exact bounded UTF-8 target content")
    live.add_argument(
        "--target-edit-source-sha256", default=None,
        help="Bind exact existing target bytes; enables a targeted live proposal, never live admission",
    )
    live.add_argument("--base-url", required=True, help="Explicit owner-selected OpenAI-compatible URL")
    live.add_argument("--model", required=True, help="Explicit owner-selected model identity")
    live.add_argument("--key-file", required=True, help="Canonical owned 0600 key reference; bytes not read")
    live.add_argument("--seconds", default="30", help="Finite route/task seconds in the 0.001..30 proposal bounds")
    live.add_argument("--output-dir", required=True, help="Dedicated private directory for three new outputs")
    live.add_argument("--state-dir", required=True, help="Selected future run state; not created by preparation")
    live.add_argument("--upstream-base-sha", required=True,
                      help="Caller-designated actual direct parent commit of the private marker commit")
    live.add_argument("--upstream-base-tree", required=True,
                      help="Caller-designated tree verified against that actual parent commit")
    live.add_argument("--proposal-ack-id", required=True,
                      help="Future ACK identifier only; does not create or grant an ACK")
    live.add_argument("--proposal-ack-path", required=True,
                      help="Canonical absent future ACK path; never opened or created here")
    for name in (
        "live-ack", "decision-ref", "fallback-url", "fallback-model", "fallback-key-file",
        "retry-max", "max-tokens", "model-profile", "global-profile", "goal", "config-extra",
        "secret-config",
    ):
        live.add_argument("--" + name, default=None, help=argparse.SUPPRESS)
    for name in ("resume", "model-verified", "pair-reviews"):
        live.add_argument("--" + name, action="store_true", default=False, help=argparse.SUPPRESS)
    integrate = commands.add_parser(
        "integrate-once", help="Inspect or explicitly fast-forward one reviewed detached candidate",
    )
    integrate.add_argument("--composition", required=True)
    integrate.add_argument("--harness-config", default=DEFAULT_HARNESS_CONFIG)
    integrate.add_argument("--state-dir", required=True)
    integrate.add_argument("--destination", required=True,
                           help="Canonical original prebound repository, never a borrowed worktree")
    integrate.add_argument("--branch", required=True,
                           help="Declared non-default branch matching the original composition")
    integrate.add_argument("--apply", action="store_true", default=False,
                           help="Explicit owner gesture; without it the command is strictly read-only")
    integrate.add_argument("--live-ack", default="", help=argparse.SUPPRESS)
    integrate.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)
    return parser


def _safe_error(exc: BaseException) -> str:
    text = str(exc) if isinstance(exc, (ProviderConfigError, ProviderCliError, PolicyError, WorkError, ValueError)) else ""
    if not text:
        text = "provider:typed_component_unavailable"
    text = re.sub(r"[^a-z0-9_.:-]+", ".", text.lower()).strip(".")[:240]
    return text or "provider:typed_component_unavailable"


def main(argv=None, *, stdout=None, stderr=None) -> int:
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        arguments = _parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        if arguments.command == "integrate-once" and arguments.live_ack:
            raise ProviderConfigError("owner:live_ack_forbidden")
        if arguments.command == "integrate-once" and arguments.resume:
            raise ProviderConfigError("owner:resume_forbidden")
        if arguments.command in {"validate", "inspect-once", "run-offline", "stop", "status"} \
                and (arguments.live_ack or arguments.resume):
            raise ProviderConfigError("provider:unexpected_ack_or_resume")
        result = _dispatch(arguments)
        print(canonical(result).decode("utf-8"), file=stdout)
        if arguments.command == "integrate-once" \
                and result.get("decision") == "applied_receipt_unconfirmed":
            return 2
        return 0
    except (ProviderConfigError, ProviderCliError, PolicyError, WorkError, OSError, ValueError, TypeError) as exc:
        print(canonical({"error": _safe_error(exc)}).decode("utf-8"), file=stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
