#!/usr/bin/env python3
"""Offline, stdlib-only structural checks for experimental NextGenSqX records.

A passing fixture is not an execution, review, provider or deployment result.
Live acceptance additionally requires observed artifacts and two independent reviews.
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

try:
    from .verification_port import (
        EvidenceStore, SourceAuthority, VerificationError, ancestor, canonical_ref,
        diff_inventory, exact_sha, git, repository_root, resolve_commit,
        resolved_default,
    )
except ImportError:  # Direct console entrypoint.
    from verification_port import (
        EvidenceStore, SourceAuthority, VerificationError, ancestor, canonical_ref,
        diff_inventory, exact_sha, git, repository_root, resolve_commit,
        resolved_default,
    )

SHA = "0" * 64
ROOT = Path(__file__).resolve().parents[2]
AUTHORIZED_OWNED_PATHS = ("nextgensqx/**", "docs/README.md")
EVIDENCE_STORE = EvidenceStore()
EXAMPLE_NAMES = ["attempt-root", "attempt-retry", "review-technical", "review-critic", "outbox-pending-unknown"]


class ValidationError(Exception):
    pass


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key {key}")
        result[key] = value
    return result


def load(path: Path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=no_duplicate_keys)


def json_pairs(data: bytes):
    return json.loads(data, object_pairs_hook=no_duplicate_keys)



def ids(items, key="check_id", label="records"):
    result = {}
    for item in items:
        value = item[key]
        if value in result:
            raise ValidationError(f"{label}: duplicate {key} {value}")
        result[value] = item
    return result


def validate_schema_documents(schemas: dict):
    allowed = {"$schema", "$id", "title", "description", "$defs", "$ref", "type", "properties", "required", "additionalProperties", "items", "enum", "oneOf", "const", "pattern", "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "uniqueItems"}
    checker = SchemaCheck(schemas)
    def visit(schema, path, document):
        if not isinstance(schema, dict):
            raise ValidationError(f"{path}: non-object schema")
        unknown = set(schema) - allowed
        if unknown:
            raise ValidationError(f"{path}: unsupported schema keyword {sorted(unknown)}")
        if "$ref" in schema:
            checker.resolve(schema["$ref"], document)
        for key in ["$defs", "properties"]:
            for name, child in schema.get(key, {}).items():
                visit(child, f"{path}.{key}.{name}", document)
        if "items" in schema:
            visit(schema["items"], path + ".items", document)
        if "oneOf" in schema:
            for index, child in enumerate(schema["oneOf"]):
                visit(child, f"{path}.oneOf[{index}]", document)
    for name, schema in schemas.items():
        visit(schema, name, schema)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def rel(value: str, label="path") -> str:
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or ".." in path.parts or value.endswith("/")
            or str(path) != value):
        raise ValidationError(f"{label}: unsafe relative path {value!r}")
    return value


def evidence_bytes(root: Path, reference: str, label: str) -> bytes:
    """Read only stable, single-link owned regular files within explicit caps."""
    try:
        return EVIDENCE_STORE.read(root, reference, label)
    except VerificationError as error:
        raise ValidationError(str(error)) from error


class SchemaCheck:
    """Required, documented JSON Schema subset; no permissive fallback."""
    def __init__(self, documents):
        self.documents = documents

    def resolve(self, reference, document):
        if reference.startswith("#"):
            target = document
            pointer = reference[1:]
        else:
            filename, pointer = reference.split("#", 1)
            if filename not in self.documents:
                raise ValidationError(f"unknown local schema {filename}")
            target = self.documents[filename]
            document = target
        if not pointer.startswith("/"):
            raise ValidationError(f"invalid schema pointer {reference}")
        for piece in pointer[1:].split("/"):
            if not isinstance(target, dict) or piece not in target:
                raise ValidationError(f"unresolved schema pointer {reference}")
            target = target[piece]
        return target, document

    def check(self, value, schema, where="$", document=None):
        if not isinstance(schema, dict):
            raise ValidationError(f"{where}: non-object schema")
        document = document or schema
        if "$ref" in schema:
            target, referenced_document = self.resolve(schema["$ref"], document)
            self.check(value, target, where, referenced_document)
        if "type" in schema:
            expected = schema["type"]
            expected = [expected] if isinstance(expected, str) else expected
            allowed = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool, "null": type(None)}
            actual = type(value)
            if "number" in expected:
                valid = isinstance(value, (int, float)) and not isinstance(value, bool)
            else:
                valid = any(actual is allowed[name] for name in expected)
            if not valid:
                raise ValidationError(f"{where}: wrong JSON type")
        if "oneOf" in schema:
            matches = 0
            for child in schema["oneOf"]:
                try:
                    self.check(value, child, where, document)
                except ValidationError:
                    continue
                matches += 1
            if matches != 1:
                raise ValidationError(f"{where}: expected exactly one schema alternative, got {matches}")
        if "const" in schema and value != schema["const"]:
            raise ValidationError(f"{where}: expected constant {schema['const']!r}")
        if "enum" in schema and value not in schema["enum"]:
            raise ValidationError(f"{where}: value outside enum")
        if isinstance(value, str):
            if len(value) < schema.get("minLength", 0) or ("maxLength" in schema and len(value) > schema["maxLength"]):
                raise ValidationError(f"{where}: invalid length")
            if "pattern" in schema:
                import re
                if re.fullmatch(schema["pattern"], value) is None:
                    raise ValidationError(f"{where}: invalid format")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                raise ValidationError(f"{where}: below minimum")
            if "maximum" in schema and value > schema["maximum"]:
                raise ValidationError(f"{where}: above maximum")
        if isinstance(value, list):
            if len(value) < schema.get("minItems", 0) or ("maxItems" in schema and len(value) > schema["maxItems"]):
                raise ValidationError(f"{where}: length outside declared bound")
            if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True) for item in value}) != len(value):
                raise ValidationError(f"{where}: duplicate items")
            if "items" in schema:
                for index, item in enumerate(value):
                    self.check(item, schema["items"], f"{where}[{index}]", document)
        if isinstance(value, dict):
            for field in schema.get("required", []):
                if field not in value:
                    raise ValidationError(f"{where}: missing required property {field}")
            properties = schema.get("properties", {})
            if "properties" not in schema and schema.get("additionalProperties") is False:
                raise ValidationError(f"{where}: unsupported closed object")
            if schema.get("additionalProperties") is False and set(value) - set(properties):
                raise ValidationError(f"{where}: unknown field {sorted(set(value) - set(properties))[0]}")
            for field, item in value.items():
                if field in properties:
                    self.check(item, properties[field], f"{where}.{field}", document)


def artifact(root: Path, value: dict, fixture: bool, label: str, *, session_declaration: bool = False) -> bytes | None:
    if session_declaration:
        if not fixture or value["digest_status"] != "declared_in_session":
            raise ValidationError(f"{label}: identity declaration must be fixture-local")
        return None
    digest = value["sha256"]
    if fixture:
        if value["digest_status"] != "unverified_declaration" or value["whole_artifact_loaded"]:
            raise ValidationError(f"{label}: fixture must be explicitly unobserved")
        if not value["reference"].startswith("synthetic://") or value["byte_length"] != 0 or digest != sha(b""):
            raise ValidationError(f"{label}: fixture must use zero-byte synthetic evidence")
        return None
    if value["digest_status"] != "observed_sha256" or not value["whole_artifact_loaded"]:
        raise ValidationError(f"{label}: live evidence must be fully observed")
    data = evidence_bytes(root, value["reference"], label)
    if value["byte_length"] != len(data) or digest != sha(data):
        raise ValidationError(f"{label}: artifact digest/length mismatch")
    return data


def observed_json(data: bytes | None, kind: str, label: str) -> dict | None:
    if data is None:
        return None
    try:
        value = json_pairs(data)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValidationError(f"{label}: evidence is not JSON") from error
    if not isinstance(value, dict) or value.get("kind") != kind:
        raise ValidationError(f"{label}: wrong typed observation kind")
    return value


def _candidate_identity(root: Path, attempt: dict):
    """Bind an exact candidate to a separately supplied trusted candidate root."""
    label = f"attempt {attempt['attempt_id']}"
    try:
        root = repository_root(root)
        base = exact_sha(attempt["base_sha"], "candidate base")
        commit = exact_sha(attempt["candidate"]["sha"], "candidate")
        if attempt["candidate"]["expected_sha"] != commit or commit == base:
            raise ValidationError(f"{label}: candidate is not an exact non-base expected SHA")
        default_ref, default_sha = resolved_default(root)
        ancestor(root, base, default_sha, "candidate base/default")
        if attempt["base_ref"] != default_ref:
            raise ValidationError(f"{label}: base_ref must be the actual observed default ref")
        branch, ref = attempt["branch"], attempt["candidate"]["ref"]
        if ref != "refs/heads/" + branch or branch == default_ref.removeprefix("refs/remotes/origin/"):
            raise ValidationError(f"{label}: candidate is not the genuine non-default branch ref")
        canonical_ref(ref)
        if resolve_commit(root, ref, "candidate ref") != commit:
            raise ValidationError(f"{label}: candidate ref is stale or replaced")
        if default_sha == commit:
            raise ValidationError(f"{label}: candidate must not be the actual default branch head")
        if not attempt["candidate"]["repository_object_verified"] or attempt["candidate"]["matches_expected_sha"] is not True:
            raise ValidationError(f"{label}: candidate identity observation is incomplete")
        return root, base, commit
    except VerificationError as error:
        raise ValidationError(f"{label}: candidate is not a genuine non-default bound ref: {error}") from error


def validate_candidate_ref(root: Path, attempt: dict):
    _candidate_identity(root, attempt)


def _authorize_path(path: str, owned_paths) -> bool:
    if path == "nextgensqx/post_phase4" or path.startswith("nextgensqx/post_phase4/"):
        return False
    for pattern in owned_paths:
        if pattern.endswith("/**") and (path == pattern[:-3] or path.startswith(pattern[:-2])):
            return True
        if path == pattern:
            return True
    return False


def canonical_diff(root: Path, attempt: dict) -> bytes:
    """Full-tree Git truth first; owned_paths is an authorization set, not a pathspec."""
    root, base, commit = _candidate_identity(root, attempt)
    label = f"attempt {attempt['attempt_id']}"
    patterns = attempt["owned_paths"]
    if not patterns or len(set(patterns)) != len(patterns) or any(pattern not in AUTHORIZED_OWNED_PATHS for pattern in patterns):
        raise ValidationError(f"{label}: owned_paths exceed or duplicate the Phase 0 authorization set")
    try:
        inventory, diff = diff_inventory(root, base, commit)
    except VerificationError as error:
        raise ValidationError(f"{label}: full-tree candidate observation failed: {error}") from error
    actual = [item["path"] for item in inventory]
    for path in actual:
        if not _authorize_path(path, patterns):
            raise ValidationError(f"{label}: unauthorized path in complete candidate inventory: {path}")
    if actual != attempt["candidate"]["owned_diff_files"]:
        raise ValidationError(f"{label}: owned diff inventory is empty or incomplete")
    if attempt["candidate"]["diff_encoding"] != "git-diff-binary-full-index-v1":
        raise ValidationError(f"{label}: wrong diff encoding")
    _candidate_identity(root, attempt)  # The ref/default must stay bound throughout the complete diff check.
    return diff


def require_not_run(test: dict, label: str):
    if test["result"] != "not_run" or test["executed"] or test["exit_code"] is not None or not test["blocking_reason"]:
        raise ValidationError(f"{label}: not_run requires reason, false executed and null exit code")


def validate_configuration_and_sources(registry: dict):
    claims = ids(registry["claims"], "claim_id", "registry claims")
    sources = ids(registry["sources"], "source_id", "registry sources")
    for claim_id, claim in claims.items():
        if claim["temporal_scope"] != "current":
            continue
        evidence = [sources[sid] for sid in claim["source_entry_ids"] if sid in sources]
        if not evidence:
            continue  # The independent pinned-source pass reports dangling references.
        active = any(source["status"] == "accepted" and source["temporal_scope"] == "current"
                     and not source["no_readings"] and source["observations"]
                     and source["content_sha256"] for source in evidence)
        if claim["status"] == "accepted" and not active:
            raise ValidationError(f"claim {claim_id}: accepted CURRENT claim lacks active CURRENT literal source observations")
    expected = {
        "configuration_claim_id": ("intent", "accepted"),
        "provider_catalog_claim_id": ("current", "provisional"),
        "supervisor_ready_claim_id": ("current", "refused"),
    }
    locations = {"configuration_claim_id": registry["model_configuration"],
                 "provider_catalog_claim_id": registry["model_configuration"],
                 "supervisor_ready_claim_id": registry["implementation_boundaries"]}
    for field, (temporal, status) in expected.items():
        configured = locations[field].get(field)
        claim = claims.get(configured)
        if claim is None or (claim["temporal_scope"], claim["status"]) != (temporal, status):
            raise ValidationError(f"{field}: dangling or wrong-scope/status authority reference {configured!r}")
    contract = registry.get("future_execution_trust_contract")
    if not isinstance(contract, dict) or contract.get("phase0_status") != "deferred_to_explicit_future_acceptance_gates":
        raise ValidationError("future execution/trust contract lacks the explicit Phase 0 deferral")
    requirements = contract.get("requirements", [])
    requirement_ids = [item.get("requirement_id") for item in requirements]
    required = {"durable_intent_before_dispatch", "bounded_seconds_steps_cycles", "worktree_scope_fencing",
                "actor_lease_fencing_and_deadlines", "durable_cancellable_execution", "outbox_reconciliation",
                "immutable_candidate_reviews", "provider_identity_and_parity", "resource_focus_scheduler"}
    if set(requirement_ids) != required or len(requirement_ids) != len(required):
        raise ValidationError("future execution/trust requirements must be complete and unique")
    acceptance = {item["acceptance_id"]: item for item in registry["acceptance_requirements"]}
    for item in requirements:
        if (item.get("required_before_execution") is not True or item.get("phase0_status") != "required_future_gate"
                or item.get("required_phase") not in {2, 3, 4}
                or acceptance.get(item.get("acceptance_id"), {}).get("execution_status") != "future_gate"):
            raise ValidationError("future execution/trust requirement lacks an accepted later gate and deferral")
    if contract.get("runtime_established") is not False or contract.get("execution_capability_claimed") is not False:
        raise ValidationError("Phase 0 cannot claim runtime or execution capability")


def validate_lineages(root: Path, attempts: dict, reviews: dict):
    for attempt in attempts.values():
        aid = attempt["attempt_id"]
        parent_id = attempt["parent_attempt_id"]
        dispositions = attempt["parent_finding_dispositions"]
        if parent_id is None:
            if (dispositions or attempt["parent_review_digest"] is not None or attempt["parent_review_artifact"] is not None
                    or attempt["retry_of_attempt_id"] is not None or attempt["supersedes_attempt_id"] is not None
                    or attempt["root_attempt_id"] != aid):
                raise ValidationError(f"attempt {aid}: root must not claim parent/retry/supersession")
            continue
        parent = attempts.get(parent_id)
        if parent is None or attempt["retry_of_attempt_id"] is None or attempt["supersedes_attempt_id"] is None or attempt["root_attempt_id"] != parent["root_attempt_id"]:
            raise ValidationError(f"attempt {aid}: parent/retry/root binding is incomplete")
        seen = {aid}
        ancestor = parent
        while ancestor is not None:
            if ancestor["attempt_id"] in seen:
                raise ValidationError(f"attempt {aid}: cyclic attempt lineage")
            seen.add(ancestor["attempt_id"])
            ancestor = attempts.get(ancestor["parent_attempt_id"])
        fixture = attempt["record_kind"] == "experiment_fixture"
        if attempt["parent_review_artifact"] is None or attempt["parent_review_digest"] is None:
            raise ValidationError(f"attempt {aid}: child lacks the immutable parent-review artifact")
        if attempt["parent_review_digest"] != attempt["parent_review_artifact"]["sha256"]:
            raise ValidationError(f"attempt {aid}: parent-review artifact/digest binding mismatch")
        observed = observed_json(artifact(root, attempt["parent_review_artifact"], fixture, aid + " parent reviews"), "observed_parent_review_set", aid)
        parent_reviews = [review for review in reviews.values() if review["attempt_id"] == parent_id]
        if fixture:
            if attempt["parent_review_digest"] != sha(b""):
                raise ValidationError(f"attempt {aid}: fixture cannot claim an observed parent-review digest")
        else:
            expected = {"program_id": attempt["program_id"], "parent_attempt_id": parent_id, "parent_candidate_sha": parent["candidate"]["sha"]}
            if observed["program_id"] != expected["program_id"] or observed["parent_attempt_id"] != parent_id or observed["parent_candidate_sha"] != parent["candidate"]["sha"]:
                raise ValidationError(f"attempt {aid}: parent-review set has wrong program/attempt/candidate")
            serialized = {(review["review_id"], sha((json.dumps(review, sort_keys=True) + "\n").encode())): review for review in observed.get("reviews", [])}
            if len(serialized) != len(parent_reviews) or any((review["review_id"], sha((json.dumps(review, sort_keys=True) + "\n").encode())) not in serialized for review in parent_reviews):
                raise ValidationError(f"attempt {aid}: parent-review set does not reproduce the complete immutable parent reviews")
        unresolved = {(review["review_id"], finding["finding_id"]): (review, finding)
                      for review in parent_reviews for finding in review["findings"]
                      if finding["resolution_kind"] == "unresolved" or finding["status"] == "blocked_owner"}
        if len(dispositions) != len(unresolved):
            raise ValidationError(f"attempt {aid}: every unresolved parent finding needs a typed disposition")
        seen_findings = set()
        for disposition in dispositions:
            pair = (disposition["parent_review_id"], disposition["finding_id"])
            if pair in seen_findings or pair not in unresolved:
                raise ValidationError(f"attempt {aid}: duplicate or unknown parent finding disposition")
            seen_findings.add(pair)
            review, finding = unresolved[pair]
            expected = {
                "program_id": attempt["program_id"], "parent_review_sha256": sha(b"") if fixture else sha((json.dumps(review, sort_keys=True) + "\n").encode()),
                "parent_body_sha256": review["whole_body"]["artifact"]["sha256"], "parent_tail_sha256": review["tail"]["artifact"]["sha256"],
                "previous_candidate_sha": parent["candidate"]["sha"], "candidate_sha": attempt["candidate"]["sha"],
            }
            if any(disposition[field] != value for field, value in expected.items()):
                raise ValidationError(f"attempt {aid}: disposition does not bind immutable parent review/diff/program and new candidate")
            kind = disposition["kind"]
            if kind == "candidate_repair":
                if attempt["candidate"]["sha"] == parent["candidate"]["sha"]:
                    raise ValidationError(f"attempt {aid}: candidate_repair requires a new candidate")
                if any(disposition[field] is not None for field in ["owner_action_id", "owner_action", "owner_reference"]) or disposition["next_allowed_transition"] != "not_applicable":
                    raise ValidationError(f"attempt {aid}: repair must not carry contradictory owner authority")
            elif kind == "owner_referenced_out_of_scope":
                if not disposition["owner_reference"] or disposition["owner_reference"] not in attempt["intent_refs"] or attempt["attempt_state"] == "blocked_owner":
                    raise ValidationError(f"attempt {aid}: owner out-of-scope disposition needs accepted intent authority")
            else:
                if (not disposition["owner_action_id"] or not disposition["owner_action"] or not disposition["owner_reference"]
                        or disposition["owner_reference"] not in attempt["intent_refs"] or disposition["next_allowed_transition"] != "owner_reaccept_required"
                        or attempt["attempt_state"] != "blocked_owner"):
                    raise ValidationError(f"attempt {aid}: owner action must remain blocked_owner pending owner_reaccept_required")
            for proof in disposition["evidence_artifacts"]:
                data = artifact(root, proof, fixture, aid + " parent finding")
                typed = observed_json(data, "observed_parent_finding_disposition", aid)
                if typed is not None:
                    payload = typed.get("disposition")
                    if not isinstance(payload, dict) or any(payload.get(field) != value for field, value in disposition.items() if field != "evidence_artifacts"):
                        raise ValidationError(f"attempt {aid}: typed parent disposition evidence mismatches immutable identity/action")


def validate_attempt(root: Path, attempt: dict, registry: dict):
    aid = attempt["attempt_id"]
    label = f"attempt {aid}"
    fixture = attempt["record_kind"] == "experiment_fixture"
    if attempt["base_sha"] != registry["baseline"]["commit"] or attempt["program_id"] != registry["program"]["program_id"]:
        raise ValidationError(f"{label}: program/base mismatch")
    if attempt["candidate"].get("ref") != "refs/heads/" + attempt["branch"] or attempt["branch"] == attempt["base_ref"].removeprefix("refs/remotes/origin/"):
        raise ValidationError(f"{label}: candidate is not the genuine non-default branch ref matching its branch")
    required = attempt["required_check_ids"]
    evidence = ids(attempt["test_evidence"], label=label)
    if not required or set(required) != set(evidence) or set(attempt["executed_check_ids"]) != {key for key, value in evidence.items() if value["executed"]}:
        raise ValidationError(f"{label}: nonempty required checks must share exact evidence/executed identity bindings")
    if fixture and (attempt["record_status"] != "provisional" or attempt["attempt_state"] in {"accepted", "running"}):
        raise ValidationError(f"{label}: fixture cannot be accepted or running")
    accepted = attempt["record_status"] == "accepted" or attempt["attempt_state"] == "accepted"
    if accepted and not (attempt["record_status"] == "accepted" and attempt["attempt_state"] == "accepted"):
        raise ValidationError(f"{label}: record/state acceptance must agree")
    if not fixture and attempt["attempt_state"] == "running":
        raise ValidationError(f"{label}: running requires the later durable fencing runtime gate")
    if attempt["attempt_state"] == "blocked_owner":
        if fixture or attempt.get("blocking_evidence") is None:
            raise ValidationError(f"{label}: blocked_owner requires real typed branch evidence")
        block = observed_json(artifact(root, attempt.get("blocking_evidence"), False, label), "observed_owner_block", label)
        if block["attempt_id"] != aid or not block["owner_action"] or block["next_allowed_transition"] != "owner_reaccept_required":
            raise ValidationError(f"{label}: blocked_owner branch evidence mismatch")
    elif attempt.get("blocking_evidence") is not None:
        raise ValidationError(f"{label}: blocking evidence requires a blocked_owner branch")
    if not fixture:
        validate_candidate_ref(root, attempt)
        canonical_diff(root, attempt)
    for check in evidence.values():
        if check["candidate_sha"] != attempt["candidate"]["sha"]:
            raise ValidationError(f"{label}: check candidate mismatch")
        data = None
        observations = []
        for proof in check["evidence_artifacts"]:
            content = artifact(root, proof, fixture, f"{label} {check['check_id']}")
            if content is not None and proof["reference"].endswith(".json"):
                observations.append(observed_json(content, "observed_check", label))
        if len(observations) > 1:
            raise ValidationError(f"{label}: ambiguous check observations")
        if observations and observations[0].get("check_metadata") != {key: check[key] for key in ["check_id", "candidate_sha", "command", "executed", "result", "exit_code"]}:
            raise ValidationError(f"{label}: check observation is not bound to immutable check metadata")
        if fixture:
            for proof in check["evidence_artifacts"]:
                if proof["whole_artifact_loaded"] or proof["digest_status"] != "unverified_declaration":
                    raise ValidationError(f"{label}: fixture check artifact is observed")
            require_not_run(check, label)
        elif check["result"] == "passed":
            if not check["executed"] or check["exit_code"] != 0 or not check["evidence_artifacts"] or len(observations) != 1:
                raise ValidationError(f"{label}: passed requires executed exit 0 with typed file digest evidence")
        elif check["result"] == "not_run":
            require_not_run(check, label)
        elif not check["executed"] or check["exit_code"] is None or check["exit_code"] == 0 or len(observations) != 1:
            raise ValidationError(f"{label}: failed/unknown check needs observed execution and exit evidence")
    summary = attempt["execution_summary_evidence"]
    for field, expected in [("attempt_id", aid), ("candidate_sha", attempt["candidate"]["sha"]), ("executed_check_ids", attempt["executed_check_ids"]), ("outbox_entry_ids", attempt["outbox_entry_ids"])]:
        if summary[field] != expected:
            raise ValidationError(f"{label}: execution summary binding mismatch: {field}")
    observed_summary = observed_json(artifact(root, attempt["evidence_artifact"], fixture, label), "observed_execution_envelope", label)
    if observed_summary is not None and any(observed_summary.get(field) != value for field, value in summary.items()):
        raise ValidationError(f"{label}: observed execution envelope does not match candidate/check/outbox bindings")
    return not accepted


def review_coverage(root: Path, attempt: dict, review: dict):
    fixture = review["record_kind"] == "experiment_fixture"
    expected = canonical_diff(root, attempt) if not fixture else None
    for part in ["whole_body", "tail"]:
        data = artifact(root, review[part]["artifact"], fixture, review["review_id"] + " " + part)
        if data is not None:
            if expected is None or expected not in data:
                raise ValidationError(f"review {review['review_id']}: body does not contain complete canonical candidate diff")
            if part == "tail":
                if review["tail"]["diff_encoding"] != "git-diff-binary-full-index-v1" or sha(data) != sha(expected):
                    raise ValidationError(f"review {review['review_id']}: tail is not the complete canonical base...candidate diff")
                for path in attempt["candidate"]["owned_diff_files"]:
                    if path.encode() not in data:
                        raise ValidationError(f"review {review['review_id']}: tail omits owned path {path}")


def validate_review(root: Path, review: dict, attempt: dict, implementer_ids: set[str]):
    rid = review["review_id"]
    fixture = attempt["record_kind"] == "experiment_fixture"
    if review["record_kind"] != attempt["record_kind"] or review["attempt_id"] != attempt["attempt_id"]:
        raise ValidationError(f"review {rid}: wrong attempt record kind/reference")
    accepted = review["verdict"] == "accepted" or review["record_status"] == "accepted"
    if fixture and accepted:
        raise ValidationError(f"review {rid}: fixture cannot claim acceptance")
    if accepted and not (review["verdict"] == "accepted" and review["record_status"] == "accepted"):
        raise ValidationError(f"review {rid}: verdict/status acceptance disagree")
    sha_value = attempt["candidate"]["sha"]
    if {review["candidate_sha"], review["whole_body"]["candidate_sha"], review["tail"]["candidate_sha"]} != {sha_value}:
        raise ValidationError(f"review {rid}: all artifacts use the same candidate SHA")
    if review["tail"]["current_branch_head_used_instead"] or review["tail"]["repairs_since_body_review"] != 0:
        raise ValidationError(f"review {rid}: branch head differs from reviewed candidate body")
    if set(review["required_check_ids"]) != set(attempt["required_check_ids"]) or set(review["requested_check_ids"]) != set(attempt["required_check_ids"]) or set(review["executed_check_ids"]) != set(attempt["executed_check_ids"]):
        raise ValidationError(f"review {rid}: check IDs differ from attempt")
    if review["whole_body"]["artifact"]["reference"] == review["tail"]["artifact"]["reference"]:
        raise ValidationError(f"review {rid}: body and tail cannot be the same file")
    reviewer = review["reviewer"]
    if not reviewer["session_id"].strip() or reviewer["session_id"] in implementer_ids or reviewer["backend_session_id"] in implementer_ids:
        raise ValidationError(f"review {rid}: reviewer reuses implementer session")
    artifact(root, reviewer["identity_artifact"], fixture, rid + " identity", session_declaration=fixture)
    identity = None if fixture else observed_json(artifact(root, reviewer["identity_artifact"], False, rid + " identity"), "observed_reviewer_identity", rid)
    if identity is not None:
        expected = [reviewer["profile_id"], reviewer["requested_model_id"], reviewer["resolved_model_id"], reviewer["resolved_provider_id"], reviewer["session_id"], reviewer["backend_session_id"], sha_value]
        actual = [identity[field] for field in ["configured_profile_id", "requested_model_id", "actual_model_id", "actual_provider_id", "session_id", "backend_session_id", "candidate_sha"]]
        if expected != actual or identity["builder_backend_session_id"] not in implementer_ids:
            raise ValidationError(f"review {rid}: resolved identity/session observation mismatch")
        flags = [identity[key] for key in ["independent_from_implementer", "clean_context", "read_only"]]
        if flags != [True, True, True] or identity["received_implementer_history"]:
            raise ValidationError(f"review {rid}: observed review independence is false")
    review_coverage(root, attempt, review)
    owner_findings = [finding for finding in review["findings"] if finding["status"] == "blocked_owner"]
    if (review["verdict"] == "blocked_owner") != bool(owner_findings):
        raise ValidationError(f"review {rid}: blocked_owner verdict and actionable findings must agree")

    for finding in review["findings"]:
        owner_fields = [finding[field] for field in ["owner_action_id", "owner_action", "owner_reference"]]
        if finding["status"] == "blocked_owner":
            if any(not value for value in owner_fields) or finding["next_allowed_transition"] != "owner_reaccept_required" or len(finding["owner_action_evidence"]) != 1:
                raise ValidationError(f"review {rid}: blocked_owner finding lacks action/owner_reaccept_required evidence")
            if finding["owner_reference"] not in attempt["intent_refs"]:
                raise ValidationError(f"review {rid}: owner action must cite accepted attempt intent authority")
            if not fixture and attempt["attempt_state"] != "blocked_owner":
                raise ValidationError(f"review {rid}: blocked owner finding must keep live attempt blocked_owner")
            observed = observed_json(artifact(root, finding["owner_action_evidence"][0], fixture, rid + " owner action"), "observed_owner_action", rid)
            if observed is not None:
                expected = {"kind": "observed_owner_action", "finding_id": finding["finding_id"], "attempt_id": attempt["attempt_id"], "candidate_sha": sha_value, "next_allowed_transition": "owner_reaccept_required", **{field: finding[field] for field in ["owner_action_id", "owner_action", "owner_reference"]}}
                if any(observed.get(field) != value for field, value in expected.items()):
                    raise ValidationError(f"review {rid}: typed owner action is not bound to finding/candidate/transition")
        elif any(value is not None for value in owner_fields) or finding["owner_action_evidence"] or finding["next_allowed_transition"] != "not_applicable":
            raise ValidationError(f"review {rid}: owner fields are exclusive to blocked_owner findings")
        kind, status = finding["resolution_kind"], finding["status"]
        if status == "open" and kind != "unresolved":
            raise ValidationError(f"review {rid}: open finding wrongly resolved")
        if kind == "unresolved" and status not in {"open", "verification_required", "blocked_owner"}:
            raise ValidationError(f"review {rid}: unresolved finding status invalid")
        if kind == "candidate_repair" and status != "repaired":
            raise ValidationError(f"review {rid}: candidate repair needs repaired status")
        if kind == "owner_referenced_out_of_scope" and status != "out_of_scope":
            raise ValidationError(f"review {rid}: owner-referenced resolution needs out_of_scope status")
        if kind != "unresolved":
            if finding["resolution_candidate_sha"] != sha_value or not finding["resolution_reason"]:
                raise ValidationError(f"review {rid}: resolution is not bound to the repair candidate and reason")
            if not finding["resolution_evidence_artifacts"]:
                raise ValidationError(f"review {rid}: resolved finding lacks typed evidence")
            for proof in finding["resolution_evidence_artifacts"]:
                observed = observed_json(artifact(root, proof, fixture, rid + " finding"), "observed_finding_resolution", rid)
            if observed is not None:
                expected = ["finding_id", "candidate_sha", "resolution_kind", "justification"]
                actual = [finding["finding_id"], sha_value, kind, finding["resolution_reason"]]
                if [observed[key] for key in expected] != actual:
                    raise ValidationError(f"review {rid}: finding-resolution observation mismatch")
        else:
            if finding["resolution_candidate_sha"] is not None or finding["resolution_reason"] or finding["resolution_evidence_artifacts"]:
                raise ValidationError(f"review {rid}: unresolved finding must not carry fabricated resolution")
    if accepted:
        if fixture or review["tail"]["full_tail_reviewed"] is not True or reviewer["identity_status"] != "configured_identity_observed":
            raise ValidationError(f"review {rid}: accepted requires complete coverage and configured identity")
        flags = [reviewer[key] for key in ["independent_from_implementer", "clean_context", "read_only", "independent_session"]]
        if flags != [True, True, True, True] or reviewer["received_implementer_history"] is not False:
            raise ValidationError(f"review {rid}: accepted requires an independent clean read-only session")
        if not reviewer["backend_session_id"] or not reviewer["resolved_model_id"] or not reviewer["resolved_provider_id"] or not reviewer["requested_model_id"]:
            raise ValidationError(f"review {rid}: accepted needs actual non-secret configured identity observations")
        if any(f["resolution_kind"] == "unresolved" for f in review["findings"]):
            raise ValidationError(f"review {rid}: accepted review contains open blocker")
        if any(not t["executed"] or t["result"] != "passed" or t["exit_code"] != 0 for t in attempt["test_evidence"]):
            raise ValidationError(f"review {rid}: accepted lacks observed passing checks")


def validate_outbox(root: Path, record: dict, attempts: dict):
    fixture = record["record_kind"] == "experiment_fixture"
    if fixture and record["record_status"] != "provisional":
        raise ValidationError("fixture outbox must be provisional")
    entries = ids(record["entries"], "entry_id", "outbox")
    matrix = {
        "pending": (False, 0, None, False, "unverified", None, [
            "process_local_pending_buffer"]),
        "delivering": (True, 1, None, True, "durable_send_started", None, [
            "process_local_pending_buffer", "send_started"]),
        "unknown": (True, 1, None, True, "unverified", None, [
            "process_local_pending_buffer", "send_started", "transport_error"]),
        "rejected": (True, 1, False, False, "local_only", None, [
            "process_local_pending_buffer", "send_started", "receiver_rejection"]),
        "delivered": (True, 1, True, False, "receiver_acknowledged", {"receiver_id", "acknowledgement_id", "artifact"}, [
            "process_local_pending_buffer", "send_started", "acknowledgement"]),
    }
    typed_kind = {
        "process_local_pending_buffer": ("observed_local_pending_buffer", "buffer_present"),
        "durable_local_record": ("observed_durable_outbox_record", "recorded"),
        "send_started": ("observed_send_started", "durable_send_started"),
        "transport_error": ("observed_transport_error", "outcome_unknown"),
        "receiver_rejection": ("observed_receiver_rejection", "rejected_by_receiver"),
        "acknowledgement": ("observed_receiver_acknowledgement", "acknowledged"),
    }
    for eid, entry in entries.items():
        if entry["attempt_id"] not in attempts:
            raise ValidationError(f"outbox {eid}: dangling attempt")
        attempt = attempts[entry["attempt_id"]]
        if eid not in attempt["outbox_entry_ids"] or record["program_id"] != attempt["program_id"]:
            raise ValidationError(f"outbox {eid}: attempt/program binding mismatch")
        if fixture != (attempt["record_kind"] == "experiment_fixture"):
            raise ValidationError(f"outbox {eid}: record kind mismatch")
        state = entry["delivery_state"]
        if state not in matrix:
            raise ValidationError(f"outbox {eid}: unsupported state")
        attempted, count, acknowledged, reconcile, evidence_status, ack_fields, sequence = matrix[state]
        actual = (entry["delivery_attempted"], entry["delivery_attempt_count"], entry["acknowledged"], entry["reconciliation_required"], entry["evidence_status"])
        target = (attempted, count, acknowledged, reconcile, evidence_status)
        ack = entry["receiver_acknowledgement"]
        if actual != target or (ack_fields is None and ack is not None) or (ack_fields is not None and (ack is None or not ack_fields <= set(ack))):
            raise ValidationError(f"outbox {eid}: invalid state/acknowledgement matrix")
        kinds = [item["kind"] for item in entry["evidence"] if item["kind"] != "durable_local_record"]
        if kinds != sequence or len(set(kinds)) != len(kinds):
            raise ValidationError(f"outbox {eid}: observations violate the ordered state ledger {sequence}")
        if (attempt["record_status"] == "accepted") != (state == "delivered") or (attempt["attempt_state"] == "accepted") != (state == "delivered"):
            raise ValidationError(f"outbox {eid}: delivery and attempt acceptance disagree")
        previous_sha = "0" * 64
        ledger_events = []
        typed_acks = []
        for index, item in enumerate(entry["evidence"], 1):
            if item["observation_status"] != ("declared_fixture" if fixture else "observed"):
                raise ValidationError(f"outbox {eid}: wrong observation status")
            expected_metadata = {"program_id": record["program_id"], "attempt_id": attempt["attempt_id"], "entry_id": eid, "sequence": index, "previous_event_sha256": previous_sha}
            if any(item.get(field) != value for field, value in expected_metadata.items()):
                raise ValidationError(f"outbox {eid}: unordered or wrong-program observation metadata, sequence {index}")
            content = artifact(root, item["artifact"], fixture, f"outbox {eid} {item['kind']}")
            ledger_events.append({**expected_metadata, "kind": item["kind"], "artifact_sha256": item["artifact"]["sha256"]})
            observed = observed_json(content, typed_kind[item["kind"]][0], eid)
            if observed is not None:
                for field in ["entry_id", "attempt_id", "operation", "idempotency_key"]:
                    if observed.get(field) != entry[field]:
                        raise ValidationError(f"outbox {eid}: {item['kind']} lacks immutable attempt/operation binding")
                if any(observed.get(field) != value for field, value in expected_metadata.items()) or observed.get(typed_kind[item["kind"]][1]) is not True:
                    raise ValidationError(f"outbox {eid}: typed observation lacks ordered program/outcome evidence")
                if item["kind"] == "acknowledgement":
                    typed_acks.append(observed)
            previous_sha = item["artifact"]["sha256"]
        ledger_data = artifact(root, entry["event_ledger"], fixture, f"outbox {eid} event ledger")
        ledger = observed_json(ledger_data, "observed_outbox_event_ledger", eid)
        if ledger is not None:
            expected_ledger = {"program_id": record["program_id"], "attempt_id": attempt["attempt_id"], "entry_id": eid, "delivery_state": state, "events": ledger_events}
            if any(ledger.get(field) != expected for field, expected in expected_ledger.items()):
                raise ValidationError(f"outbox {eid}: event ledger does not match all immutable observation digests")
        if state == "delivered":
            if fixture or len(typed_acks) != 1:
                raise ValidationError(f"outbox {eid}: delivered needs exactly one observed receiver acknowledgement; fixture delivery is not a result")
            observation = typed_acks[0]
            for field in ["receiver_id", "acknowledgement_id"]:
                if observation.get(field) != ack[field]:
                    raise ValidationError(f"outbox {eid}: acknowledgement identity mismatch")
            matching = [item for item in entry["evidence"] if item["kind"] == "acknowledgement"]
            if len(matching) != 1 or ack["artifact"] != matching[0]["artifact"]:
                raise ValidationError(f"outbox {eid}: acknowledgement references different or unverified artifact")
    return entries

def validate_examples(root: Path, examples: dict, registry: dict):
    attempts = ids([value for key, value in examples.items() if key.startswith("attempt-")], "attempt_id", "attempts")
    reviews = ids([value for key, value in examples.items() if key.startswith("review-")], "review_id", "reviews")
    claims = ids(registry["claims"], "claim_id", "claims")
    acceptance = ids(registry["acceptance_requirements"], "acceptance_id", "acceptance")
    validate_configuration_and_sources(registry)
    for claim_id, item in claims.items():
        if item["temporal_scope"] == "intent" and item["status"] != "accepted":
            raise ValidationError(f"claim {claim_id}: actionable intent is not accepted")
        if not item["acceptance_ids"] or not set(item["acceptance_ids"]) <= set(acceptance):
            raise ValidationError(f"claim {claim_id}: missing accepted acceptance mapping")
    for acceptance_id, item in acceptance.items():
        if not item["supported_claim_ids"]:
            raise ValidationError(f"acceptance {acceptance_id}: empty reverse claim mapping")
        for claim_id in item["supported_claim_ids"]:
            if claim_id not in claims or acceptance_id not in claims[claim_id]["acceptance_ids"]:
                raise ValidationError(f"acceptance {acceptance_id}: bidirectional claim mapping missing")
    for claim_id, item in claims.items():
        for acceptance_id in item["acceptance_ids"]:
            if claim_id not in acceptance[acceptance_id]["supported_claim_ids"]:
                raise ValidationError(f"claim {claim_id}: acceptance lacks reverse mapping {acceptance_id}")
    for aid, attempt in attempts.items():
        for field in ["claim_refs", "intent_refs"]:
            if not set(attempt[field]) <= set(claims):
                raise ValidationError(f"attempt {aid}: dangling {field}")
        if not {"intent-owner-build", "intent-non-default-pr"} <= set(attempt["intent_refs"]):
            raise ValidationError(f"attempt {aid}: owner Build and Non-default+PR intent are mandatory")
        for intent in attempt["intent_refs"]:
            if claims[intent]["temporal_scope"] != "intent" or claims[intent]["status"] != "accepted":
                raise ValidationError(f"attempt {aid}: actionable intent lacks accepted mapping {intent}")
        for field in ["review_refs", "outbox_entry_ids"]:
            if field == "review_refs" and not set(attempt[field]) <= set(reviews):
                raise ValidationError(f"attempt {aid}: dangling review reference")
        if attempt["record_kind"] != "experiment_fixture" and len(attempt["review_refs"]) != 2:
            raise ValidationError(f"attempt {aid}: live attempt must record both configured reviews")
        validate_attempt(root, attempt, registry)
        edges = [attempt[key] for key in ["parent_attempt_id", "retry_of_attempt_id", "supersedes_attempt_id"] if attempt[key] is not None]
        if attempt["root_attempt_id"] == aid:
            if edges:
                raise ValidationError(f"attempt {aid}: singleton root must be rootless")
        else:
            if not edges or attempt["root_attempt_id"] not in attempts:
                raise ValidationError(f"attempt {aid}: child needs resolved parent and root")
            if attempt["parent_attempt_id"] != attempt["retry_of_attempt_id"] or attempt["parent_attempt_id"] != attempt["supersedes_attempt_id"]:
                raise ValidationError(f"attempt {aid}: retry/supersession must bind direct parent")
        seen = set()
        current = attempt
        while current["attempt_id"] != current["root_attempt_id"]:
            if current["attempt_id"] in seen:
                raise ValidationError(f"attempt {aid}: cyclic lineage")
            seen.add(current["attempt_id"])
            parent = attempts.get(current["parent_attempt_id"])
            if parent is None or parent["root_attempt_id"] != attempt["root_attempt_id"] or parent["task_id"] != attempt["task_id"]:
                raise ValidationError(f"attempt {aid}: unresolved or mismatched lineage parent")
            if parent["candidate"]["sha"] == attempt["candidate"]["sha"]:
                raise ValidationError(f"attempt {aid}: child reuses parent candidate")
            current = parent
    entries = validate_outbox(root, next(value for key, value in examples.items() if key.startswith("outbox-")), attempts)
    for review in reviews.values():
        if review["attempt_id"] not in attempts:
            raise ValidationError(f"review {review['review_id']}: missing attempt")
    for aid, attempt in attempts.items():
        matching = [r for r in reviews.values() if r["attempt_id"] == aid]
        if set(attempt["review_refs"]) != {r["review_id"] for r in matching}:
            raise ValidationError(f"attempt {aid}: bidirectional review references differ")
        if set(attempt["outbox_entry_ids"]) != {eid for eid, entry in entries.items() if entry["attempt_id"] == aid}:
            raise ValidationError(f"attempt {aid}: bidirectional outbox references differ")
        for review in matching:
            validate_review(root, review, attempt, {a["implementer_backend_session_id"] for a in attempts.values()})
        if attempt["attempt_state"] == "blocked_owner" and not any(review["verdict"] == "blocked_owner" for review in matching):
            raise ValidationError(f"attempt {aid}: blocked_owner needs a current independently observed owner-action finding")
        accepted_reviews = [r for r in matching if r["record_status"] == "accepted" and r["verdict"] == "accepted"]
        independent = len({r["reviewer"]["profile_id"] for r in accepted_reviews}) == 2 and len({r["reviewer"]["backend_session_id"] for r in accepted_reviews}) == 2 and len({r["reviewer"]["session_id"] for r in accepted_reviews}) == 2
        complete = (len(accepted_reviews) == 2 and independent and {r["reviewer"]["profile_id"] for r in accepted_reviews} == {"deepseek-a", "claude-haiku"}
                    and all(t["executed"] and t["result"] == "passed" and t["exit_code"] == 0 for t in attempt["test_evidence"])
                    and bool(attempt["test_evidence"])
                    and attempt["attempt_state"] == "accepted" and attempt["candidate"]["repository_object_verified"])
        if (attempt["record_status"] == "accepted") != complete:
            raise ValidationError(f"attempt {aid}: bidirectional accepted gate requires candidate, exit-0 checks, and exactly two independent accepted profiles")
    validate_lineages(root, attempts, reviews)
    try:
        EVIDENCE_STORE.finalize()
    except VerificationError as error:
        raise ValidationError(str(error)) from error


def sources(registry: dict, authority: SourceAuthority):
    """Validate objects under a separate CLI-bound original-source observation."""
    if not isinstance(authority, SourceAuthority):
        raise ValidationError("source validation requires an immutable SourceAuthority observation")
    baseline = registry["baseline"]
    try:
        if baseline["commit"] != authority.base or baseline["ref"] != authority.ref or baseline["observed_head_sha"] != authority.head:
            raise ValidationError("source registry baseline/ref/observed HEAD differs from the trusted CLI binding")
        if baseline["branch"] != authority.ref.removeprefix("refs/heads/"):
            raise ValidationError("source registry branch is not the selected canonical non-default ref")
        if git(authority.root, "remote", "get-url", "origin").strip() != baseline["repository"]:
            raise ValidationError("original source repository identity differs from the observed origin")
        sources_by_id = ids(registry["sources"], "source_id", "sources")
        for source in sources_by_id.values():
            sid = source["source_id"]
            if source["status"] == "no_source":
                if not source["no_readings"] or source["content_sha256"] is not None or source["observations"]:
                    raise ValidationError(f"source {sid}: no_source cannot have observations/digest")
                paths = ([source["path"]] if source["path"] else []) + source.get("absence_checked_paths", [])
                if not paths and source["kind"] not in {"runtime_provider_catalog", "legacy_path"}:
                    raise ValidationError(f"source {sid}: absence needs explicit scope")
                for path in paths:
                    authority.absent(rel(path))
            elif source["kind"] == "repository_file":
                path = rel(source["path"])
                # Literal CURRENT sources are reread at the exact non-default
                # source-ref head; the immutable base is also verified above.
                data = authority.blob(path)
                if sha(data) != source["content_sha256"]:
                    raise ValidationError(f"source {sid}: source-HEAD object digest mismatch")
                try:
                    lines = data.decode("utf-8").splitlines()
                except UnicodeDecodeError as error:
                    raise ValidationError(f"source {sid}: source object is not UTF-8 text") from error
                for observation in source["observations"]:
                    if observation["line_end"] > len(lines) or observation["line_start"] > observation["line_end"]:
                        raise ValidationError(f"source {sid}: pinned line range exceeds source object")
                    text = "\n".join(lines[observation["line_start"] - 1:observation["line_end"]])
                    if any(fragment not in text for fragment in observation["contains"]):
                        raise ValidationError(f"source {sid}: pinned line assertion missing")
            elif source["content_sha256"] is not None:
                raise ValidationError(f"source {sid}: unsupported immutable external source digest")
        claim_ids = set()
        for claim in registry["claims"]:
            claim_ids.add(claim["claim_id"])
            if not claim["source_entry_ids"] or not set(claim["source_entry_ids"]) <= set(sources_by_id):
                raise ValidationError(f"claim {claim['claim_id']}: dangling source reference")
            bidirectional = {other["claim_id"] for sid in claim["source_entry_ids"]
                             for other in registry["claims"] if sid in other["source_entry_ids"]}
            if claim["claim_id"] not in bidirectional:
                raise ValidationError(f"claim {claim['claim_id']}: missing source-to-claim link")
            if claim["temporal_scope"] == "historical" and claim["status"] == "accepted":
                raise ValidationError(f"claim {claim['claim_id']}: historical claim promoted to accepted authority")
        authority.finalize()
    except VerificationError as error:
        raise ValidationError(f"trusted source observation failed: {error}") from error


def load_examples(root: Path):
    base = root / "nextgensqx"
    schemas = {name: load(base / "schemas" / name) for name in ["common.schema.json", "registry.schema.json", "attempt.schema.json", "review.schema.json", "outbox.schema.json"]}
    checker = SchemaCheck(schemas)
    validate_schema_documents(schemas)
    registry = load(base / "registry.json")
    checker.check(registry, schemas["registry.schema.json"], "registry")
    examples = {}
    for name, schema in [("attempt-root", "attempt.schema.json"), ("attempt-retry", "attempt.schema.json"), ("review-technical", "review.schema.json"), ("review-critic", "review.schema.json"), ("outbox-pending-unknown", "outbox.schema.json")]:
        examples[name] = load(base / "examples" / "intake" / (name + ".json"))
        checker.check(examples[name], schemas[schema], name)
    return registry, examples, checker


def reject(name: str, operation, text: str, counter: dict):
    try:
        operation()
    except ValidationError as error:
        if text not in str(error):
            raise ValidationError(f"negative {name}: wrong error: {error}") from error
        counter["negative_controls_rejected"] += 1
    else:
        raise ValidationError(f"negative {name}: invalid record was accepted")


def self_test(root: Path):
    # The console entrypoint places this tool directory on sys.path.
    from _intake_controls import self_test as run_controls
    return run_controls(root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-root", "--repo", type=Path, default=ROOT,
                        help="Trusted candidate/evidence checkout only; never a source identity claim.")
    parser.add_argument("--self-test", action="store_true", help="Execute isolated offline negative controls; never calls a provider.")
    parser.add_argument("--source-repo", type=Path, help="Separate trusted original CLI repository root.")
    parser.add_argument("--source-ref", help="Exact non-default refs/heads/ name selected in that repository.")
    parser.add_argument("--source-base", help="Immutable base commit observed in the original source repository.")
    parser.add_argument("--source-head", help="Exact commit resolved from --source-ref at observation time.")
    args = parser.parse_args()
    source_values = [args.source_repo, args.source_ref, args.source_base, args.source_head]
    any_source = any(value is not None for value in source_values)
    all_sources = all(value is not None for value in source_values)
    try:
        root = repository_root(args.candidate_root)
        registry, examples, _ = load_examples(root)
        validate_examples(root, examples, registry)
        if (any_source and not all_sources) or (not args.self_test and not all_sources):
            raise ValidationError("source validation requires all four explicit --source-repo/ref/base/head trusted observations")
        counter = self_test(root) if args.self_test else {}
        source_validated = False
        if all_sources:
            authority = SourceAuthority(args.source_repo, args.source_ref, args.source_base, args.source_head)
            sources(registry, authority)
            source_validated = True
        result = {"status": "valid_experimental_documents_only", "examples": len(examples), "sources": len(registry["sources"]), "source_binding_validated": source_validated, "no_source_entries": sum(s["status"] == "no_source" for s in registry["sources"]), "claims": len(registry["claims"]), "acceptance_mappings": len(registry["acceptance_requirements"]), "base_commit": registry["baseline"]["commit"], "fixtures_executed": False, "attempts_accepted": 0, **counter}
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (ValidationError, VerificationError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"nextgensqx intake: INVALID: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
