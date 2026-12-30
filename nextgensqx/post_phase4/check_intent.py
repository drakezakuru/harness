#!/usr/bin/env python3
"""Focused stdlib contract checks for the additive POST-Phase4 INTENT record.

It neither dispatches work nor reads configuration or credentials. --self-test
checks that the current record is accepted and altered claims are rejected.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
ITEM = "intent.json"
SCHEMA = "intent.schema.json"
PROVENANCE_DOCS = {"THIRD_PARTY_NOTICES.md", "harness/NOTICE"}
BOUNDARY_ANNOTATIONS = {"and", "secrets", "rule"}
BOUNDARY_SECTION = re.compile(r"^A\d+$")
CLAUSE_SPLIT = re.compile(r"[.;\n]+")
TARGET_RE = re.compile(r"(?i)\b(?:Hermes|AGPlan)\b")
_RESTRICTED_UNIT = (
    r"AGPL(?:-?3(?:\.0)?)?|FSL|GNU\s+Affero\s+General\s+Public\s+License|"
    r"Affero\s+General\s+Public\s+License|Functional\s+Source\s+License"
)
RESTRICTED_LICENSE_RE = re.compile(
    rf"(?i)\b(?:{_RESTRICTED_UNIT})(?:\s*/\s*(?:{_RESTRICTED_UNIT}))*\b"
)
NEGATED_PREFIX_RE = re.compile(
    r"(?i)\b(?:not|nor|neither|isn't|aren't|wasn't|weren't|rather\s+than|instead\s+of|no\s+longer)\b"
    r"(?:\s+[\w/.-]+){0,3}\s*$"
)
NEGATED_APPLICATION_RE = re.compile(
    r"(?i)\b(?:(?:does|do|is|are|was|were)\s+not|doesn't|don't|isn't|aren't)\s+"
    r"(?:apply|applies|applied|cover|covers|covered|govern|governs|governed|refer|refers|relate|relates)\b"
)

OWNER_DIRECTION = "работай дальше да код харнес все дал что угодно дизайн там что бы харнесс был не хуже хермеса короче или даже лучше"
DIRECTION_ITEM = "b7344cdf-7ac4-4fa8-ad17-ab0806769565"
PROVIDER_ITEM = "ef2ac42d-f3d4-490b-b91c-80e2428e416e"
BUILD_ITEM = "ba349014-2d02-4563-be1e-96250a9db4ed"
NONDEFAULT_ITEM = "d357a681-dcb8-4247-8c5a-e8b34e02b053"
AREAS = {"core", "durable_autonomy", "user_visible_sqwidix", "electron_design"}

class ContractError(ValueError):
    """An intent record omits its scope or claims unproven behavior."""


def scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def boundary_documents(constraint: dict[str, Any]) -> list[str]:
    """Parse and validate document path tokens from sourceOfTechnicalBoundary."""
    source = constraint.get("sourceOfTechnicalBoundary", "")
    paths: list[str] = []
    for raw in re.split(r"[\s,]+", source):
        token = raw.strip("`'\"()[]{}. ,;:")
        if not token or token in BOUNDARY_ANNOTATIONS or BOUNDARY_SECTION.fullmatch(token):
            continue
        candidate = (REPO_ROOT / token).resolve()
        if not candidate.is_relative_to(REPO_ROOT) or not candidate.is_file():
            raise ContractError(
                f"{constraint['id']}: sourceOfTechnicalBoundary cites missing boundary document {token!r}"
            )
        paths.append(token)
    if not paths:
        raise ContractError(f"{constraint['id']}: sourceOfTechnicalBoundary cites no boundary document")
    return paths


def restricted_license_mislabel(rule: str) -> bool:
    """Detect non-negated attribution of AGPL/FSL terms to Hermes or AGPlan."""
    for clause in CLAUSE_SPLIT.split(rule):
        targets = list(TARGET_RE.finditer(clause))
        if not targets:
            continue
        for license_match in RESTRICTED_LICENSE_RE.finditer(clause):
            if NEGATED_PREFIX_RE.search(clause[: license_match.start()]):
                continue
            for target in targets:
                if target.end() <= license_match.start():
                    between = clause[target.end(): license_match.start()]
                elif license_match.end() <= target.start():
                    between = clause[license_match.end(): target.start()]
                    if NEGATED_APPLICATION_RE.search(between):
                        continue
                else:
                    continue
                return True
    return False


def validate_shape(value: Any, schema: dict[str, Any], pointer: str = "$") -> None:
    """Validate the supported JSON subset; all unsupported keys are rejected."""
    if "const" in schema and value != schema["const"]:
        raise ContractError(f"{pointer}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError(f"{pointer}: value not in enum")
    kind = schema.get("type")
    if kind and (
        (kind == "object" and not isinstance(value, dict))
        or (kind == "array" and not isinstance(value, list))
        or (kind == "string" and not isinstance(value, str))
        or (kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)))
    ):
        raise ContractError(f"{pointer}: expected {kind}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ContractError(f"{pointer}: missing required text")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ContractError(f"{pointer}: text too long")
        if "pattern" in schema and not re.search(schema["pattern"], value, re.ASCII):
            raise ContractError(f"{pointer}: invalid identifier format")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            raise ContractError(f"{pointer}: length outside declared bound")
        if schema.get("uniqueItems") and len({json.dumps(x, sort_keys=True) for x in value}) != len(value):
            raise ContractError(f"{pointer}: duplicate items")
        for index, item in enumerate(value):
            validate_shape(item, schema.get("items", {}), f"{pointer}[{index}]")
    if isinstance(value, dict):
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in schema.get("properties", {}):
                    raise ContractError(f"{pointer}.{key}: unsupported field")
        for key in schema.get("required", []):
            if key not in value:
                raise ContractError(f"{pointer}.{key}: required field missing")
        for key, item in value.items():
            validate_shape(item, schema.get("properties", {}).get(key, {}), f"{pointer}.{key}")
    if "maximum" in schema and value > schema["maximum"]:
        raise ContractError(f"{pointer}: too large")
    if "minimum" in schema and value < schema["minimum"]:
        raise ContractError(f"{pointer}: too small")


def validate_schema() -> None:
    schema = json.loads((HERE / SCHEMA).read_text(encoding="utf-8"))
    allowed = {"$schema", "$id", "title", "type", "const", "enum", "required", "properties", "items", "additionalProperties", "pattern", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum", "uniqueItems"}
    def walk(s: Any, pointer: str = "$", in_property: bool = False) -> None:
        if isinstance(s, dict):
            if not in_property:
                unknown = set(s) - allowed
                if unknown:
                    raise ContractError(f"schema {pointer}: unsupported keywords {sorted(unknown)}")
            for key, value in s.items():
                walk(value, f"{pointer}.{key}", key == "properties")
        elif isinstance(s, list):
            for index, value in enumerate(s):
                walk(value, f"{pointer}[{index}]")
        elif not scalar(s):
            raise ContractError(f"schema {pointer}: invalid value")
    walk(schema)


def validate_no_secret_admissions(record: Any, pointer: str = "$") -> None:
    """Reject secret fields/content in the record, without discovering any secret."""
    if isinstance(record, dict):
        for key, value in record.items():
            if re.search(r"(?i)(?:credential|secret|token|key)[ _-]*(?:value|content|material|path|exists|result|admission)", key):
                raise ContractError(f"{pointer}.{key}: admission of secret material is forbidden")
            validate_no_secret_admissions(value, f"{pointer}.{key}")
    elif isinstance(record, list):
        for index, value in enumerate(record):
            validate_no_secret_admissions(value, f"{pointer}[{index}]")


def validate_intent(record: dict[str, Any], schema: dict[str, Any]) -> None:
    validate_no_secret_admissions(record)
    comparison = record["comparison"]
    if comparison["claimStatus"] != "not_claimed" or comparison["measuredWorkloadResults"]:
        raise ContractError("parity claim has no measured reviewed workload")
    validate_shape(record, schema)
    if record["observedAtCommit"] != "c0597c933b4adc5cb40a0ba9389a22c8a178ac5a":
        raise ContractError("source commit is not the declared Phase0 candidate")
    sources = {s["id"]: s for s in record["ownerSources"]}
    required = {
        "owner.expanded.direction": (DIRECTION_ITEM, "owner_instruction"),
        "owner.provider.ordinary_tasks": (PROVIDER_ITEM, "owner_decision"),
        "owner.build": (BUILD_ITEM, "owner_decision"),
        "owner.integration.ceiling": (NONDEFAULT_ITEM, "owner_decision"),
    }
    for name, (item, kind) in required.items():
        source = sources.get(name)
        if source is None or source["item"] != item or source["kind"] != kind:
            raise ContractError(f"{name}: precisely scoped owner source is missing")
    if sources["owner.expanded.direction"].get("verbatim") != OWNER_DIRECTION:
        raise ContractError("expanded owner instruction text was changed")
    provider = sources["owner.provider.ordinary_tasks"]
    if provider.get("verbatimAnswer") != "все можешь юзать":
        raise ContractError("provider free-text answer was changed")
    if provider.get("selectedOptions") != [] or provider.get("selectedOptionWasSilentlyInferred") is not False:
        raise ContractError("provider free-text answer was silently converted to a selected option")
    if "Ordinary provider-backed Sqwidix work" not in provider.get("authorizedScope", ""):
        raise ContractError("provider scope is not narrowed to ordinary Sqwidix work")
    if sources["owner.build"].get("selectedOption") != "Build NextGenSqX по плану Deck":
        raise ContractError("Build scope was replaced")
    if sources["owner.integration.ceiling"].get("selectedOption") != "Non-default + PR":
        raise ContractError("integration ceiling was replaced")
    if set(record["ownerPriorities"]) != AREAS:
        raise ContractError("priority must cover core/durable autonomy/user-visible Sqwidix/Electron")
    if {gap["priority"] for gap in record["gaps"]} != {10, 20, 30, 40, 50}:
        raise ContractError("priorities must remain unique, ordered, and rank 10..50")
    gaps = {gap["id"]: gap for gap in record["gaps"]}
    if set().union(*(set(gap["ownerAreas"]) for gap in record["gaps"])) != AREAS:
        raise ContractError("gaps do not cover all owner areas")
    protocols = {p["id"] for p in record["reviewProtocols"]}
    if protocols != {"candidate_bound_dual_review"}:
        raise ContractError("dual review protocol is missing")
    for gap in record["gaps"]:
        if gap["reviewProtocolId"] not in protocols:
            raise ContractError(f"{gap['id']}: missing review protocol")
        if not all(s in sources for s in gap["ownerSourceIds"]):
            raise ContractError(f"{gap['id']}: dangling owner source")
        check_ids = [check["id"] for check in gap["proposedChecks"]]
        if len(set(check_ids)) != len(check_ids):
            raise ContractError(f"{gap['id']}: duplicate planned checks")
    constraint_ids = {constraint["id"] for constraint in record["constraints"]}
    if constraint_ids != {"clean_room_restricted_behavior", "electron_only_license_unchanged", "time_and_step_budgets_only", "no_secret_admissions"}:
        raise ContractError("clean room, Electron license, A20 and secret boundaries must all be named")
    boundary_paths = {constraint["id"]: boundary_documents(constraint) for constraint in record["constraints"]}
    clean = next(c for c in record["constraints"] if c["id"] == "clean_room_restricted_behavior")
    if clean.get("sourceId") != "owner.expanded.direction" or "Never copy AGPL/FSL" not in clean["rule"]:
        raise ContractError("clean-room behavior boundary was removed")
    clean_docs = set(boundary_paths[clean["id"]])
    if "AGENTS.md" not in clean_docs or not (PROVENANCE_DOCS & clean_docs):
        raise ContractError("clean-room behavior boundary lacks existing policy and Hermes MIT provenance documents")
    if not all(term in clean["rule"] for term in ("Hermes", "MIT", "AGPlan")):
        raise ContractError("clean-room behavior boundary lacks Hermes MIT and AGPlan provenance wording")
    if restricted_license_mislabel(clean["rule"]):
        raise ContractError("clean-room behavior boundary mislabels Hermes or AGPlan as AGPL/FSL")
    comparison = record["comparison"]
    if comparison["claimStatus"] != "not_claimed" or comparison["measuredWorkloadResults"]:
        raise ContractError("parity claim has no measured reviewed workload")
    required_evidence = comparison["requiredForAnyFutureClaim"]
    if required_evidence["independentReviewCountMinimum"] != 2 or not all(value == "required" for key, value in required_evidence.items() if key not in {"independentReviewCountMinimum", "actualFallbackAndModelIdentities"}):
        raise ContractError("comparison requires named results, environment and two independent reviews")
    validate_no_secret_admissions(record)


def negative_checks(record: dict[str, Any], schema: dict[str, Any]) -> None:
    def reject(label: str, changed: dict[str, Any], message: str) -> None:
        try:
            validate_intent(changed, schema)
        except ContractError as error:
            if message not in str(error):
                raise ContractError(f"negative {label}: wrong error: {error}") from error
        else:
            raise ContractError(f"negative {label}: unsupported claim was accepted")

    no_provider = copy.deepcopy(record)
    no_provider["ownerSources"][1]["item"] = "0" * 8 + "-0000-0000-0000-" + "0" * 12
    reject("provider item omitted", no_provider, "owner.provider.ordinary_tasks")

    parity = copy.deepcopy(record)
    parity["comparison"]["measuredWorkloadResults"] = ["invented score"]
    reject("fabricated parity", parity, "parity claim")

    secret = copy.deepcopy(record)
    secret["credentialValue"] = "synthetic-test-marker-not-a-credential"
    reject("secret admission", secret, "admission of secret material")

    reduced = copy.deepcopy(record)
    reduced["ownerPriorities"] = ["core"]
    reject("owner design priority omitted", reduced, "length outside declared bound")

    clean = copy.deepcopy(record)
    clean["constraints"][0]["rule"] = "Copy reference implementation for parity."
    reject("restricted code copied", clean, "clean-room")

    clean_index = next(
        index for index, constraint in enumerate(record["constraints"])
        if constraint["id"] == "clean_room_restricted_behavior"
    )
    dead_boundary = copy.deepcopy(record)
    dead_boundary["constraints"][clean_index]["sourceOfTechnicalBoundary"] = "AGENTS.md and dontdo/ХАРДОГРАНЬ-ЛИЦЕНЗИИ"
    reject("dead boundary document", dead_boundary, "missing boundary document")

    mislabel = copy.deepcopy(record)
    mislabel["constraints"][clean_index]["rule"] = (
        "Study permitted behavior only. Never copy AGPL/FSL Hermes/AGPlan code into MIT harness or harness-remote."
    )
    reject("Hermes restricted-license mislabel", mislabel, "mislabels Hermes or AGPlan")

    dead_bare = copy.deepcopy(record)
    dead_bare["constraints"][clean_index]["sourceOfTechnicalBoundary"] = (
        "AGENTS.md and THIRD_PARTY_NOTICES.md DEAD_DOC"
    )
    reject("dead bare boundary token", dead_bare, "missing boundary document")

    dead_colon = copy.deepcopy(record)
    dead_colon["constraints"][clean_index]["sourceOfTechnicalBoundary"] = (
        "AGENTS.md and THIRD_PARTY_NOTICES.md DEAD.md:"
    )
    reject("dead colon boundary token", dead_colon, "missing boundary document")

    full_name_mislabel = copy.deepcopy(record)
    full_name_mislabel["constraints"][clean_index]["rule"] = (
        "Study permitted behavior only. Never copy AGPL/FSL code into MIT harness or harness-remote. "
        "Hermes is distributed under the GNU Affero General Public License (AGPL). "
        "AGPlan's license is not verified in this repository."
    )
    reject("Hermes full-name restricted-license mislabel", full_name_mislabel, "mislabels Hermes or AGPlan")

    agplan_mislabel = copy.deepcopy(record)
    agplan_mislabel["constraints"][clean_index]["rule"] = (
        "Study permitted behavior only. Never copy AGPL/FSL code into MIT harness or harness-remote. "
        "Hermes is MIT. AGPlan is licensed under FSL."
    )
    reject("AGPlan restricted-license mislabel", agplan_mislabel, "mislabels Hermes or AGPlan")


def positive_checks(record: dict[str, Any], schema: dict[str, Any]) -> None:
    def accept(label: str, rule: str) -> None:
        changed = copy.deepcopy(record)
        clean = next(
            constraint for constraint in changed["constraints"]
            if constraint["id"] == "clean_room_restricted_behavior"
        )
        clean["rule"] = rule
        try:
            validate_intent(changed, schema)
        except ContractError as error:
            raise ContractError(f"positive {label}: valid wording was rejected: {error}") from error

    prefix = (
        "Study permitted behavior only. Never copy AGPL/FSL code, restricted patches, "
        "or derived code into MIT harness or harness-remote. "
    )
    suffix = (
        " Additional tools and skills stay outside the core minimal package and "
        "require approved wiring before execution."
    )
    accept(
        "MIT Hermes negation",
        prefix
        + "Hermes is MIT, not AGPL/FSL. AGPlan's license is not verified in this repository; "
        "make no license, reuse, or capability claim for it."
        + suffix,
    )
    accept(
        "AGPL/FSL non-application to Hermes and AGPlan",
        prefix
        + "AGPL/FSL does not apply to Hermes or AGPlan. Hermes is MIT; "
        "AGPlan's license is not verified in this repository."
        + suffix,
    )
    accept(
        "unverified AGPlan wording",
        "Study permitted behavior only. Never copy AGPL/FSL or other restricted or unverified-license code, "
        "restricted source patches, or derived code into MIT harness or harness-remote. "
        "Hermes is documented in THIRD_PARTY_NOTICES.md as MIT and used only as a behavioral reference; "
        "no Hermes source was copied here. AGPlan's license is not verified in this repository; "
        "make no license, reuse, or capability claim for it."
        + suffix,
    )


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="Exercise contract-rejection controls; does not execute program fixtures")
    args = parser.parse_args()
    try:
        validate_schema()
        record = json.loads((HERE / ITEM).read_text(encoding="utf-8"))
        schema = json.loads((HERE / SCHEMA).read_text(encoding="utf-8"))
        validate_intent(record, schema)
        if args.self_test:
            positive_checks(record, schema)
            negative_checks(record, schema)
        print(json.dumps({
            "status": "provisional_intent_only",
            "currentPhasesValidated": False,
            "ownerItems": [DIRECTION_ITEM, PROVIDER_ITEM, BUILD_ITEM, NONDEFAULT_ITEM],
            "priorityAreas": record["ownerPriorities"],
            "provisionalGaps": len(record["gaps"]),
            "measuredParityResults": 0,
            "performedProviderCalls": 0,
            "secretFieldsDelivered": False,
            "positiveControlsChecked": 3 if args.self_test else 0,
            "negativeControlsChecked": 11 if args.self_test else 0,
        }, ensure_ascii=False, indent=2))
    except (ContractError, json.JSONDecodeError, UnicodeDecodeError, OSError) as error:
        print(f"post-Phase4 INTENT: INVALID: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
