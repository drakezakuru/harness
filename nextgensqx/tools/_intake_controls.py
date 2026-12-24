"""Offline contract controls, executed only in an isolated temporary Git repository."""
from __future__ import annotations
import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from check_intake import ValidationError, json_pairs, load_examples, sha, validate_attempt, validate_configuration_and_sources, validate_examples, validate_outbox, validate_review, validate_schema_documents
from verification_port import diff_inventory


def reject(counter, name, call, fragment):
    try:
        call()
    except ValidationError as error:
        if fragment not in str(error):
            raise ValidationError(f"negative {name}: unexpected error: {error}") from error
        counter["negative_controls_rejected"] += 1
    else:
        raise ValidationError(f"negative {name}: invalid record was accepted")


def encoded(value):
    return (json.dumps(value, sort_keys=True) + "\n").encode()


def outbox_evidence(root, record, entry, state, prefix):
    """Write typed, digest-linked observations, not real transport results."""
    def write_json(name, value):
        path = root / "nextgensqx" / "observations" / "current" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = encoded(value)
        path.write_bytes(data)
        return {"reference": path.relative_to(root).as_posix(), "sha256": sha(data), "byte_length": len(data), "digest_status": "observed_sha256", "whole_artifact_loaded": True}
    sequence = {"pending": ["process_local_pending_buffer"],
                "delivering": ["process_local_pending_buffer", "send_started"],
                "unknown": ["process_local_pending_buffer", "send_started", "transport_error"],
                "rejected": ["process_local_pending_buffer", "send_started", "receiver_rejection"],
                "delivered": ["process_local_pending_buffer", "send_started", "acknowledgement"]}[state]
    typed = {"process_local_pending_buffer": ("observed_local_pending_buffer", "buffer_present"),
             "send_started": ("observed_send_started", "durable_send_started"),
             "transport_error": ("observed_transport_error", "outcome_unknown"),
             "receiver_rejection": ("observed_receiver_rejection", "rejected_by_receiver"),
             "acknowledgement": ("observed_receiver_acknowledgement", "acknowledged")}
    evidence, events, previous, acknowledgement = [], [], "0" * 64, None
    shared = {"program_id": record["program_id"], "attempt_id": entry["attempt_id"], "entry_id": entry["entry_id"], "operation": entry["operation"], "idempotency_key": entry["idempotency_key"]}
    for index, event_kind in enumerate(sequence, 1):
        typed_kind, flag = typed[event_kind]
        metadata = {**shared, "sequence": index, "previous_event_sha256": previous}
        event = {"kind": typed_kind, flag: True, **metadata}
        if event_kind == "acknowledgement":
            event.update(receiver_id="isolated-test-receiver", acknowledgement_id="ack." + prefix)
        proof = write_json(f"{prefix}-{index}-{event_kind}.json", event)
        event_metadata = {key: event[key] for key in ["program_id", "attempt_id", "entry_id", "sequence", "previous_event_sha256"]}
        evidence.append({"kind": event_kind, "observation_status": "observed", "description": "Isolated typed state control; no external transport result claimed.", **event_metadata, "artifact": proof})
        events.append({**event_metadata, "kind": event_kind, "artifact_sha256": proof["sha256"]})
        previous = proof["sha256"]
        if event_kind == "acknowledgement":
            acknowledgement = proof
    ledger = {"kind": "observed_outbox_event_ledger", **shared, "delivery_state": state, "events": events}
    return evidence, write_json(prefix + "-ledger.json", ledger), acknowledgement


def _load_registry(base):
    registry = json.loads((Path(__file__).resolve().parents[1] / "registry.json").read_text())
    registry["baseline"]["commit"] = base
    return registry


def live_control(counter):
    """Run fixed harmless Git/JSON commands, never a provider or external receiver."""
    with tempfile.TemporaryDirectory(prefix="nextgensqx-contract-") as directory:
        root = Path(directory)
        def git(*args):
            result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=15)
            if result.returncode:
                raise ValidationError(f"temporary Git setup failed: {args}: {result.stderr}")
            return result.stdout.strip()
        def write_json(name, value):
            path = root / "nextgensqx" / "observations" / "current" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(encoded(value))
            return path
        def watch(path):
            data = path.read_bytes()
            return {"reference": path.relative_to(root).as_posix(), "sha256": sha(data), "byte_length": len(data), "digest_status": "observed_sha256", "whole_artifact_loaded": True}
        git("init", "-q")
        git("config", "--local", "user.name", "NextGen contract test")
        git("config", "--local", "user.email", "nextgen-contract@localhost")
        git("checkout", "-q", "-b", "trunk-contract")
        (root / "nextgensqx").mkdir()
        (root / "nextgensqx" / "candidate.txt").write_text("draft\n")
        (root / "nextgensqx" / "remove-me.txt").write_text("owned deletion control\n")
        (root / "nextgensqx" / "rename-source.txt").write_text("owned rename control\n")
        (root / "nextgensqx" / "type-change.txt").write_text("regular file becomes a symlink in the accepted control\n")
        (root / "other-zone").mkdir()
        (root / "other-zone" / "remove.txt").write_text("outside deletion control\n")
        (root / "intent.json").write_bytes(encoded({"goal": "inspect experimental contract", "status": "intent"}))
        git("add", "nextgensqx", "intent.json", "other-zone/remove.txt")
        git("commit", "-q", "-m", "temporary contract base")
        base = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/trunk-contract", base)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk-contract")

        def commit_candidate(branch, content, delete=False):
            git("checkout", "-q", "-b", branch)
            (root / "nextgensqx" / "candidate.txt").write_text(content + "\n")
            git("add", "nextgensqx/candidate.txt")
            if delete:
                git("rm", "-q", "nextgensqx/remove-me.txt")
                git("mv", "nextgensqx/rename-source.txt", "nextgensqx/rename-target.txt")
                (root / "nextgensqx" / "binary.bin").write_bytes(b"immutable candidate binary\x00\xff\n")
                (root / "nextgensqx" / "candidate-link").symlink_to("candidate.txt")
                git("rm", "-q", "nextgensqx/type-change.txt")
                (root / "nextgensqx" / "type-change.txt").symlink_to("candidate.txt")
                (root / "nextgensqx" / "candidate.txt").chmod(0o755)
                git("add", "nextgensqx/candidate.txt", "nextgensqx/binary.bin", "nextgensqx/candidate-link", "nextgensqx/type-change.txt", "nextgensqx/rename-target.txt")
            git("commit", "-q", "-m", "temporary " + branch)
            return git("rev-parse", "HEAD")

        def blank_documents():
            _, examples, _ = load_examples(Path(__file__).resolve().parents[2])
            examples.pop("attempt-retry")
            for review in [examples["review-technical"], examples["review-critic"]]:
                review["findings"] = []
            return examples

        def populate(examples, candidate, state="accepted", prefix="root"):
            attempt = examples["attempt-root"]
            accepted = state == "accepted"
            branch = git("branch", "--show-current")
            attempt.update(record_kind="live_observation", record_status="accepted" if accepted else "provisional", attempt_state=state,
                           base_sha=base, base_ref="refs/remotes/origin/trunk-contract", branch=branch,
                           owned_paths=["nextgensqx/**"], blocking_evidence=None,
                           parent_review_digest=None, parent_review_artifact=None, parent_finding_dispositions=[])
            attempt["review_refs"] = [examples["review-technical"]["review_id"], examples["review-critic"]["review_id"]]
            owned_files = [item["path"] for item in diff_inventory(root, base, candidate)[0]]
            attempt["candidate"].update(sha=candidate, expected_sha=candidate, ref="refs/heads/" + branch,
                                        repository_object_verified=True, matches_expected_sha=True, owned_diff_files=owned_files)
            executed = []
            for index, check in enumerate(attempt["test_evidence"]):
                check["check_id"] = f"contract.{prefix}.{index}"
                check["candidate_sha"] = candidate
                check["command"] = f"git diff --check {base}...{candidate}" if index == 0 else f"{sys.executable} -m json.tool intent.json"
                result = subprocess.run(check["command"], cwd=root, shell=True, timeout=15, capture_output=True, text=True)
                check.update(executed=result.returncode == 0, result="passed" if result.returncode == 0 else "failed", exit_code=result.returncode, blocking_reason=None)
                check["evidence_artifacts"] = [watch(write_json(f"{prefix}-check-{index}.json", {"kind": "observed_check", "check_metadata": {key: check[key] for key in ["check_id", "candidate_sha", "command", "executed", "result", "exit_code"]}, "stdout_text": result.stdout, "stderr_text": result.stderr}))]
                executed.append(check["check_id"])
            attempt["required_check_ids"] = executed
            attempt["executed_check_ids"] = executed
            attempt["execution_summary_evidence"].update(candidate_sha=candidate, executed_check_ids=executed, outbox_entry_ids=attempt["outbox_entry_ids"])
            attempt["evidence_artifact"] = watch(write_json(prefix + "-execution-envelope.json", attempt["execution_summary_evidence"]))
            diff = diff_inventory(root, base, candidate)[1]
            body = root / "nextgensqx" / "observations" / "current" / (prefix + "-body.diff")
            body.write_bytes(b"Immutable candidate body context follows:\n" + diff)
            tail = root / "nextgensqx" / "observations" / "current" / (prefix + "-tail.diff")
            tail.write_bytes(diff)
            reviews = [examples["review-technical"], examples["review-critic"]]
            for index, (review, profile) in enumerate(zip(reviews, ["deepseek-a", "claude-haiku"])):
                reviewer = review["reviewer"]
                reviewer.update(identity_status="configured_identity_observed", resolved_model_id=profile,
                                resolved_provider_id="local-test-configuration", requested_model_id=profile,
                                session_id=f"local-session-{prefix}-{profile}", backend_session_id=f"local-backend-{prefix}-{profile}")
                identity = {"kind": "observed_reviewer_identity", "configuration_source": "temporary_contract_control",
                            "configured_profile_id": profile, "requested_model_id": profile, "actual_model_id": profile,
                            "actual_provider_id": "local-test-configuration", "session_id": reviewer["session_id"],
                            "backend_session_id": reviewer["backend_session_id"], "builder_backend_session_id": attempt["implementer_backend_session_id"],
                            "candidate_sha": candidate, "independent_from_implementer": True, "clean_context": True, "read_only": True,
                            "received_implementer_history": False}
                reviewer["identity_artifact"] = watch(write_json(f"{prefix}-identity-{profile}.json", identity))
                review.update(record_kind="live_observation", record_status="accepted" if accepted else "provisional",
                              verdict="accepted" if accepted else "rejected", candidate_sha=candidate, attempt_id=attempt["attempt_id"],
                              required_check_ids=executed, requested_check_ids=executed, executed_check_ids=executed,
                              verdict_reason="Isolated local contract record; not a provider or actual reviewer result.")
                review["whole_body"] = {"candidate_sha": candidate, "artifact": watch(body)}
                review["tail"] = {"candidate_sha": candidate, "artifact": watch(tail), "full_tail_reviewed": True,
                                  "repairs_since_body_review": 0, "current_branch_head_used_instead": False, "diff_encoding": "git-diff-binary-full-index-v1"}
                if not accepted:
                    review["findings"] = [{"finding_id": f"finding.{prefix}.{index}", "status": "open", "owner_action_id": None, "owner_action": None, "owner_reference": None,
                        "next_allowed_transition": "not_applicable", "owner_action_evidence": [], "locator": "nextgensqx/candidate.txt:1",
                        "summary": "Immutable parent finding to repair.", "resolution_kind": "unresolved", "resolution_candidate_sha": None,
                        "resolution_reason": "", "resolution_evidence_artifacts": []}]
            outbox = examples["outbox-pending-unknown"]
            outbox["entries"] = [outbox["entries"][0]]
            outbox["record_kind"] = "live_observation"
            entry = outbox["entries"][0]
            delivery = "delivered" if accepted else "rejected"
            entry["evidence"], entry["event_ledger"], ack = outbox_evidence(root, outbox, entry, delivery, prefix + "-" + delivery)
            entry.update(delivery_state=delivery, delivery_attempted=True, delivery_attempt_count=1,
                         acknowledged=accepted, reconciliation_required=delivery in {"delivering", "unknown"},
                         evidence_status="receiver_acknowledged" if accepted else "local_only")
            entry["receiver_acknowledgement"] = {"receiver_id": "isolated-test-receiver", "acknowledgement_id": "ack." + prefix + "-" + delivery, "artifact": ack} if accepted else None
            return examples

        def one(document):
            return document

        root_documents = populate(blank_documents(), commit_candidate("impl/root-control", "root candidate"))
        examples = root_documents
        attempt = examples["attempt-root"]
        candidate = attempt["candidate"]["sha"]
        entry = examples["outbox-pending-unknown"]["entries"][0]
        registry = _load_registry(base)
        validate_examples(root, examples, registry)
        counter["nested_artifact_positive_controls"] = 1

        stale = copy.deepcopy(examples)
        stale["attempt-root"]["candidate"]["expected_sha"] = base
        for review in [stale["review-technical"], stale["review-critic"]]:
            review.update(record_status="provisional", verdict="verification_required")
        reject(counter, "stale candidate binding", lambda: validate_examples(root, stale, registry), "non-base expected SHA")
        duplicate = copy.deepcopy(examples)
        duplicate["review-critic"] = copy.deepcopy(duplicate["review-technical"])
        duplicate["review-critic"]["review_id"] = "review.fixture.critic"
        reject(counter, "same identity on two reviews", lambda: validate_examples(root, duplicate, registry), "accepted gate")
        for name, change, error in [
            ("wrong branch name", lambda a: a.update(branch="production-not-candidate"), "genuine non-default"),
            ("default branch taxonomy", lambda a: a.update(branch="trunk-contract", candidate={**a["candidate"], "ref": "refs/heads/trunk-contract"}), "genuine non-default"),
            ("stale candidate ref", lambda a: a["candidate"].update(ref="refs/heads/refs-does-not-exist"), "genuine non-default"),
            ("unresolved candidate object", lambda a: a["candidate"].update(ref="refs/heads/impl/child-does-not-exist"), "genuine non-default"),
        ]:
            bad = copy.deepcopy(examples)
            change(bad["attempt-root"])
            reject(counter, name, lambda bad=bad: validate_examples(root, bad, registry), error)
        # Resolve origin/HEAD by its real non-main name, not a literal taxonomy.
        bad = copy.deepcopy(examples)
        bad["attempt-root"]["branch"] = "impl/root-control"
        bad["attempt-root"]["candidate"]["ref"] = "refs/heads/impl/root-control"
        git("update-ref", "refs/heads/impl/root-control", base)
        reject(counter, "candidate ref points to wrong commit", lambda: validate_examples(root, bad, registry), "stale or replaced")
        git("update-ref", "refs/heads/impl/root-control", candidate)
        bad = copy.deepcopy(examples)
        bad["attempt-root"]["candidate"]["owned_diff_files"] = []
        reject(counter, "empty declared candidate inventory", lambda: validate_examples(root, bad, registry), "empty or incomplete")

        # Both final-component and ancestor symlinks fail; nested regular files passed above.
        for name, relative in [("parent symlink", "nextgensqx/observations/escape/identity.json"), ("final symlink", "nextgensqx/observations/current/final-escape.json")]:
            bad = copy.deepcopy(examples)
            outside_dir = root / (name.replace(" ", "-") + "-outside")
            outside_dir.mkdir()
            outside = outside_dir / "identity.json"
            outside.write_bytes((root / bad["review-technical"]["reviewer"]["identity_artifact"]["reference"]).read_bytes())
            target = root / relative
            if name == "parent symlink":
                target.parent.symlink_to(outside_dir, target_is_directory=True)
            else:
                target.symlink_to(outside)
            bad["review-technical"]["reviewer"]["identity_artifact"] = watch(target)
            reject(counter, name + " artifact escape", lambda bad=bad: validate_examples(root, bad, registry), "symlink")
        bad = copy.deepcopy(examples)
        artifact = bad["review-technical"]["reviewer"]["identity_artifact"]
        artifact["reference"] = "outside.json"
        (root / "outside.json").write_bytes(b"{}")
        reject(counter, "artifact outside selected prefix", lambda: validate_examples(root, bad, registry), "outside nextgensqx")

        # Exact state sequence is valid for all five states, not just delivered.
        matrix_cases = []
        for state in ["pending", "delivering", "unknown", "rejected", "delivered"]:
            case = copy.deepcopy(entry)
            case.update(delivery_state=state, delivery_attempted=state != "pending", delivery_attempt_count=0 if state == "pending" else 1,
                        acknowledged=True if state == "delivered" else False if state == "rejected" else None,
                        reconciliation_required=state in {"delivering", "unknown"},
                        evidence_status={"pending": "unverified", "delivering": "durable_send_started", "unknown": "unverified", "rejected": "local_only", "delivered": "receiver_acknowledged"}[state],
                        receiver_acknowledgement=None)
            case["evidence"], case["event_ledger"], ack = outbox_evidence(root, examples["outbox-pending-unknown"], case, state, "matrix-" + state)
            if ack:
                case["receiver_acknowledgement"] = {"receiver_id": "isolated-test-receiver", "acknowledgement_id": "ack.matrix-" + state, "artifact": ack}
            matrix_cases.append(case)
            state_attempt = copy.deepcopy(attempt)
            if state != "delivered":
                state_attempt.update(record_status="provisional", attempt_state={"pending": "running", "delivering": "running", "unknown": "unknown", "rejected": "rejected"}[state])
            validate_outbox(root, dict(examples["outbox-pending-unknown"], entries=[case]), {attempt["attempt_id"]: state_attempt})
        counter["outbox_state_controls"] = 5
        for index, state in enumerate(["pending", "delivering", "unknown"]):
            bad = copy.deepcopy(matrix_cases[index])
            bad["evidence"].append(copy.deepcopy(matrix_cases[4]["evidence"][-1]))
            bad["evidence"][-1]["sequence"] = len(bad["evidence"])
            reject(counter, "terminal ack contradicts " + state, lambda bad=bad: validate_outbox(root, dict(examples["outbox-pending-unknown"], entries=[bad]), {attempt["attempt_id"]: attempt}), "ordered state ledger")
        for index, state in [(3, "rejected"), (4, "delivered")]:
            bad = copy.deepcopy(matrix_cases[index])
            bad["evidence"] = copy.deepcopy(matrix_cases[3 if state == "delivered" else 4]["evidence"])
            reject(counter, "ack contradicts declared " + state, lambda bad=bad: validate_outbox(root, dict(examples["outbox-pending-unknown"], entries=[bad]), {attempt["attempt_id"]: attempt}), "ordered state ledger")
        bad = copy.deepcopy(examples["outbox-pending-unknown"])
        bad["program_id"] = "unrelated-program"
        bad["entries"][0]["evidence"][0]["program_id"] = "unrelated-program"
        reject(counter, "unbound outbox program", lambda: validate_outbox(root, bad, {attempt["attempt_id"]: attempt}), "attempt/program binding")
        bad = copy.deepcopy(examples)
        bad["outbox-pending-unknown"]["entries"][0]["event_ledger"]["reference"] = bad["outbox-pending-unknown"]["entries"][0]["evidence"][0]["artifact"]["reference"]
        reject(counter, "outbox ledger digest does not cover observations", lambda: validate_examples(root, bad, registry), "event ledger")
        bad = copy.deepcopy(examples)
        transport_path = root / bad["outbox-pending-unknown"]["entries"][0]["evidence"][1]["artifact"]["reference"]
        transport = json.loads(transport_path.read_text())
        transport["durable_send_started"] = False
        mutated_path = write_json("outbox-durable-false.json", transport)
        bad["outbox-pending-unknown"]["entries"][0]["evidence"][1]["artifact"] = watch(mutated_path)
        reject(counter, "outbox typed outcome must be true", lambda: validate_examples(root, bad, registry), "typed observation lacks")

        # Resolve current findings with typed evidence; never edit old proof.
        finding_review = copy.deepcopy(examples["review-technical"])
        finding = {"finding_id": "finding.contract.repair", "status": "open", "owner_action_id": None, "owner_action": None,
                   "owner_reference": None, "next_allowed_transition": "not_applicable", "owner_action_evidence": [],
                   "locator": "nextgensqx/candidate.txt:1", "summary": "Contract-only finding control.",
                   "resolution_kind": "unresolved", "resolution_candidate_sha": None, "resolution_reason": "", "resolution_evidence_artifacts": []}
        finding_review["findings"] = [finding]
        reject(counter, "open finding cannot accept", lambda: validate_review(root, finding_review, attempt, {attempt["implementer_backend_session_id"]}), "open blocker")
        repaired = copy.deepcopy(finding)
        repaired.update(status="repaired", resolution_kind="candidate_repair", resolution_candidate_sha=candidate, resolution_reason="Candidate repaired this exact finding")
        repaired["resolution_evidence_artifacts"] = [watch(write_json("finding-repair.json", {"kind": "observed_finding_resolution", "finding_id": finding["finding_id"], "candidate_sha": candidate, "resolution_kind": "candidate_repair", "justification": repaired["resolution_reason"]}))]
        out_scope = copy.deepcopy(finding)
        out_scope.update(finding_id="finding.contract.outscope", status="out_of_scope", resolution_kind="owner_referenced_out_of_scope", resolution_candidate_sha=candidate, resolution_reason="Outside the recorded owner zone")
        out_scope["resolution_evidence_artifacts"] = [watch(write_json("finding-outscope.json", {"kind": "observed_finding_resolution", "finding_id": out_scope["finding_id"], "candidate_sha": candidate, "resolution_kind": "owner_referenced_out_of_scope", "justification": out_scope["resolution_reason"]}))]
        finding_review["findings"] = [repaired, out_scope]
        validate_review(root, finding_review, attempt, {attempt["implementer_backend_session_id"]})
        counter["typed_resolution_positive_controls"] = 2
        repaired["resolution_evidence_artifacts"] = []
        reject(counter, "repair without typed evidence", lambda: validate_review(root, finding_review, attempt, {attempt["implementer_backend_session_id"]}), "resolved finding lacks")
        blocked_finding = copy.deepcopy(finding)
        blocked_finding.update(status="blocked_owner", owner_action_id="owner.contract.action", owner_action="Provide the required owner decision.", owner_reference="intent-owner-build", next_allowed_transition="owner_reaccept_required")
        blocked_finding["owner_action_evidence"] = [watch(write_json("owner-action.json", {"kind": "observed_owner_action", **{key: blocked_finding[key] for key in ["finding_id", "owner_action_id", "owner_action", "owner_reference", "next_allowed_transition"]}, "attempt_id": attempt["attempt_id"], "candidate_sha": candidate}))]
        owner_attempt = copy.deepcopy(attempt)
        owner_attempt.update(record_status="provisional", attempt_state="blocked_owner")
        owner_review = copy.deepcopy(examples["review-technical"])
        owner_review.update(record_status="provisional", verdict="blocked_owner", findings=[blocked_finding])
        validate_review(root, owner_review, owner_attempt, {attempt["implementer_backend_session_id"]})
        for field in ["owner_action", "owner_reference", "owner_action_evidence"]:
            bad = copy.deepcopy(owner_review)
            bad["findings"][0][field] = [] if field.endswith("evidence") else None
            reject(counter, "missing blocked-owner " + field, lambda bad=bad: validate_review(root, bad, owner_attempt, {attempt["implementer_backend_session_id"]}), "owner")

        # A rejected live review preserves its observed identity and opens no acceptance path.
        git("checkout", "-q", "trunk-contract")
        parent_candidate = commit_candidate("impl/parent-control", "immutable rejected parent")
        parent = populate(blank_documents(), parent_candidate, "rejected", "parent")
        validate_examples(root, parent, registry)
        counter["live_rejected_identity_controls"] = 1
        bad = copy.deepcopy(examples)
        for review in [bad["review-technical"], bad["review-critic"]]:
            review.update(record_status="provisional", verdict="rejected")
        reject(counter, "rejected profile cannot accept attempt", lambda: validate_examples(root, bad, registry), "accepted gate")
        bad = copy.deepcopy(parent)
        bad["review-technical"]["verdict"] = "accepted"
        reject(counter, "rejected review acceptance mismatch", lambda: validate_examples(root, bad, registry), "acceptance disagree")

        # Repair gets a distinct candidate, re-executed checks, fresh reviews and exact lineage.
        git("checkout", "-q", "trunk-contract")
        child_candidate = commit_candidate("impl/child-control", "repaired child", delete=True)
        child = populate(blank_documents(), child_candidate, "accepted", "child")
        child_attempt = child["attempt-root"]
        child_attempt.update(attempt_id="attempt.control.child", parent_attempt_id="attempt.fixture.root",
                             retry_of_attempt_id="attempt.fixture.root", supersedes_attempt_id="attempt.fixture.root",
                             review_refs=["review.control.child.technical", "review.control.child.critic"],
                             outbox_entry_ids=["outbox.control.child"])
        child_attempt["execution_summary_evidence"].update(attempt_id=child_attempt["attempt_id"], outbox_entry_ids=child_attempt["outbox_entry_ids"])
        child_attempt["evidence_artifact"] = watch(write_json("child-bound-envelope.json", child_attempt["execution_summary_evidence"]))
        for index, name in enumerate(["review-technical", "review-critic"]):
            review = child[name]
            old_id = review["review_id"]
            review.update(attempt_id=child_attempt["attempt_id"], review_id=child_attempt["review_refs"][index])
            identity_path = root / review["reviewer"]["identity_artifact"]["reference"]
            identity = json.loads(identity_path.read_text())
            identity["builder_backend_session_id"] = child_attempt["implementer_backend_session_id"]
            identity_path.write_bytes(encoded(identity))
            review["reviewer"]["identity_artifact"] = watch(identity_path)
            assert old_id != review["review_id"]
        child_entry = child["outbox-pending-unknown"]["entries"][0]
        child_entry.update(entry_id="outbox.control.child", attempt_id=child_attempt["attempt_id"])
        child_entry["evidence"], child_entry["event_ledger"], ack = outbox_evidence(root, child["outbox-pending-unknown"], child_entry, "delivered", "child-bound")
        child_entry["receiver_acknowledgement"] = {"receiver_id": "isolated-test-receiver", "acknowledgement_id": "ack.child-bound", "artifact": ack}
        parent_reviews = [parent["review-technical"], parent["review-critic"]]
        parent_set = {"kind": "observed_parent_review_set", "program_id": registry["program"]["program_id"],
                      "parent_attempt_id": parent["attempt-root"]["attempt_id"], "parent_candidate_sha": parent_candidate, "reviews": parent_reviews}
        child_attempt["parent_review_artifact"] = watch(write_json("child-parent-reviews.json", parent_set))
        child_attempt["parent_review_digest"] = child_attempt["parent_review_artifact"]["sha256"]
        dispositions = []
        for review in parent_reviews:
            for finding in review["findings"]:
                disposition = {"kind": "candidate_repair", "program_id": registry["program"]["program_id"], "parent_review_id": review["review_id"],
                    "finding_id": finding["finding_id"], "parent_review_sha256": sha(encoded(review)),
                    "parent_body_sha256": review["whole_body"]["artifact"]["sha256"], "parent_tail_sha256": review["tail"]["artifact"]["sha256"],
                    "previous_candidate_sha": parent_candidate, "candidate_sha": child_candidate,
                    "owner_action_id": None, "owner_action": None, "owner_reference": None, "next_allowed_transition": "not_applicable",
                    "justification": "This repaired candidate addresses the immutable parent finding."}
                disposition["evidence_artifacts"] = [watch(write_json("child-disposition-" + finding["finding_id"] + ".json", {"kind": "observed_parent_finding_disposition", "disposition": disposition}))]
                dispositions.append(disposition)
        child_attempt["parent_finding_dispositions"] = dispositions
        combined = dict(child)
        combined.update({"attempt-root": child_attempt, "attempt-retry": parent["attempt-root"],
                         "review-parent-technical": parent["review-technical"], "review-parent-critic": parent["review-critic"]})
        combined["outbox-pending-unknown"] = dict(child["outbox-pending-unknown"], entries=[child_entry, parent["outbox-pending-unknown"]["entries"][0]])
        # Moving the default tip to another descendant of the immutable base must not invalidate either selected candidate.
        git("update-ref", "refs/remotes/origin/trunk-contract", candidate)
        validate_examples(root, combined, registry)
        counter["live_positive_acceptance_controls"] = 2
        counter["typed_parent_disposition_controls"] = len(dispositions)
        for name, mutate, error in [
            ("missing parent disposition", lambda c: c["attempt-root"]["parent_finding_dispositions"].pop(), "every unresolved parent finding"),
            ("wrong parent finding program", lambda c: c["attempt-root"]["parent_finding_dispositions"][0].update(program_id="other-program"), "disposition does not bind immutable parent review/diff/program"),
            ("wrong parent body digest", lambda c: c["attempt-root"]["parent_finding_dispositions"][0].update(parent_body_sha256="0" * 64), "disposition does not bind immutable parent review/diff/program"),
            ("wrong parent candidate", lambda c: c["attempt-root"]["parent_finding_dispositions"][0].update(previous_candidate_sha=child_candidate), "disposition does not bind immutable parent review/diff/program"),
            ("wrong parent review artifact digest", lambda c: c["attempt-root"].update(parent_review_digest="0" * 64), "parent-review artifact/digest binding mismatch"),
        ]:
            bad = copy.deepcopy(combined)
            mutate(bad)
            reject(counter, name, lambda bad=bad: validate_examples(root, bad, registry), error)
        git("update-ref", "refs/remotes/origin/trunk-contract", base)
        # A false root parent reference cannot bypass the empty root disposition rule.
        bad = copy.deepcopy(examples)
        bad["attempt-root"]["parent_attempt_id"] = "attempt.fixture.root"
        reject(counter, "root cannot point to itself", lambda: validate_examples(root, bad, registry), "rootless")

        from _intake_boundary_controls import run as run_boundaries
        run_boundaries(counter, root, registry, examples, base, child_candidate)

        # A genuinely unrelated selected base is rejected by Git ancestry.
        git("checkout", "-q", "--orphan", "contract-unrelated-base")
        git("rm", "-q", "-r", "--cached", ".")
        (root / "unrelated.txt").write_text("unrelated\n")
        git("add", "unrelated.txt")
        git("commit", "-q", "-m", "temporary unrelated root")
        unrelated = git("rev-parse", "HEAD")
        bad = copy.deepcopy(combined)
        bad["attempt-root"]["base_sha"] = unrelated
        git("update-ref", "refs/remotes/origin/trunk-contract", unrelated)
        reject(counter, "non-ancestor base", lambda: validate_examples(root, bad, _load_registry(unrelated)), "base is not an ancestor")


def self_test(root: Path):
    registry, examples, _ = load_examples(root)
    counter = {"negative_controls_rejected": 0}
    attempt = examples["attempt-root"]
    def alteration(key, value, name, text, op=validate_attempt):
        changed = copy.deepcopy(attempt)
        changed[key] = value
        reject(counter, name, lambda: op(root, changed, registry), text)
    alteration("attempt_state", "accepted", "accepted no proof", "cannot be accepted")
    alteration("required_check_ids", [], "empty required checks", "nonempty required")
    bad = copy.deepcopy(attempt)
    bad["test_evidence"][0]["check_id"] = "declared.different"
    reject(counter, "mismatched check identity", lambda: validate_attempt(root, bad, registry), "exact evidence")
    bad = copy.deepcopy(attempt)
    bad["test_evidence"][0].update(executed=True, result="passed", exit_code=0)
    bad["executed_check_ids"].append("declared.intake-shape")
    reject(counter, "fixture passed result", lambda: validate_attempt(root, bad, registry), "not_run")
    bad = copy.deepcopy(attempt)
    bad["test_evidence"][0]["evidence_artifacts"][0]["sha256"] = "0" * 64
    reject(counter, "false zero-byte digest", lambda: validate_attempt(root, bad, registry), "zero-byte")
    bad = copy.deepcopy(examples["review-technical"])
    bad["verdict"] = "accepted"
    reject(counter, "accepted review/status disagreement", lambda: validate_review(root, bad, attempt, set()), "acceptance")
    bad["record_status"] = "accepted"
    reject(counter, "accepted fixture identity", lambda: validate_review(root, bad, attempt, set()), "fixture cannot claim acceptance")
    bad = copy.deepcopy(examples["review-technical"])
    bad["tail"]["artifact"] = bad["whole_body"]["artifact"]
    reject(counter, "same body and tail", lambda: validate_review(root, bad, attempt, set()), "same file")
    bad = copy.deepcopy(examples["review-technical"])
    bad["reviewer"]["session_id"] = attempt["implementer_backend_session_id"]
    reject(counter, "reviewer reused implementer session", lambda: validate_review(root, bad, attempt, {attempt["implementer_backend_session_id"]}), "reuses")
    bad = dict(examples, **{"attempt-retry": copy.deepcopy(examples["attempt-retry"])})
    bad["attempt-retry"]["parent_attempt_id"] = "attempt.fixture.missing"
    reject(counter, "missing lineage parent", lambda: validate_examples(root, bad, registry), "parent")
    bad = dict(examples, **{"attempt-root": copy.deepcopy(attempt)})
    bad["attempt-root"]["claim_refs"] = ["unknown.claim"]
    reject(counter, "unknown claim ref", lambda: validate_examples(root, bad, registry), "claim_refs")
    for index, state in [(0, "delivered"), (1, "pending"), (1, "rejected")]:
        bad = copy.deepcopy(examples["outbox-pending-unknown"])
        bad["entries"][index]["delivery_state"] = state
        attempts = {a["attempt_id"]: a for a in [examples["attempt-root"], examples["attempt-retry"]]}
        reject(counter, "invalid outbox matrix " + state, lambda bad=bad: validate_outbox(root, bad, attempts), "matrix")
    bad = copy.deepcopy(examples["outbox-pending-unknown"])
    bad["entries"][0]["evidence"][0]["sequence"] = 2
    reject(counter, "fixture outbox missing sequence", lambda: validate_outbox(root, bad, {a["attempt_id"]: a for a in [examples["attempt-root"], examples["attempt-retry"]]}), "sequence")
    bad = dict(examples, **{"review-technical": copy.deepcopy(examples["review-technical"])})
    bad["review-technical"]["attempt_id"] = "attempt.fixture.missing"
    reject(counter, "unresolved review", lambda: validate_examples(root, bad, registry), "missing attempt")
    bad = copy.deepcopy(attempt)
    bad["intent_refs"] = ["missing-intent"]
    reject(counter, "dangling intent ref", lambda: validate_examples(root, dict(examples, **{"attempt-root": bad}), registry), "intent_refs")
    bad = dict(examples, **{"attempt-root": copy.deepcopy(attempt)})
    bad["attempt-root"]["intent_refs"] = ["intent-two-profile-candidate-review"]
    reject(counter, "omitted accepted intent", lambda: validate_examples(root, bad, registry), "owner Build")
    altered_registry = copy.deepcopy(registry)
    next(claim for claim in altered_registry["claims"] if claim["claim_id"] == "intent-owner-build")["status"] = "refused"
    reject(counter, "unaccepted actionable intent", lambda: validate_examples(root, examples, altered_registry), "actionable intent")
    altered_registry = copy.deepcopy(registry)
    altered_registry["acceptance_requirements"][0]["supported_claim_ids"] = []
    reject(counter, "empty reverse claim mapping", lambda: validate_examples(root, examples, altered_registry), "acceptance")
    bad = copy.deepcopy(examples)
    bad["attempt-root"]["branch"] = "main"
    reject(counter, "default branch attempt", lambda: validate_examples(root, bad, registry), "non-default")
    historical_only = copy.deepcopy(registry)
    next(claim for claim in historical_only["claims"] if claim["claim_id"] == "current-loop-text-forwarding")["source_entry_ids"] = ["legacy-rlayer"]
    reject(counter, "CURRENT claim supported only by history", lambda: validate_configuration_and_sources(historical_only), "CURRENT literal source")
    for field in ["configuration_claim_id", "provider_catalog_claim_id", "supervisor_ready_claim_id"]:
        altered_registry = copy.deepcopy(registry)
        target = altered_registry["model_configuration"] if field != "supervisor_ready_claim_id" else altered_registry["implementation_boundaries"]
        target[field] = "missing.claim"
        reject(counter, "dangling authority " + field, lambda altered_registry=altered_registry: validate_examples(root, examples, altered_registry), "authority reference")
    reject(counter, "duplicate JSON key", lambda: json_pairs(b'{"kind": 1, "kind": 2}'), "duplicate JSON key")
    reject(counter, "unknown schema keyword", lambda: validate_schema_documents({"test": {"type": "object", "unknownScoringKeyword": 1}}), "unsupported schema keyword")
    for name, mutation, error in [
        ("future runtime falsely established", lambda c: c["future_execution_trust_contract"].update(runtime_established=True), "cannot claim runtime"),
        ("future lease/deadline gate omitted", lambda c: c["future_execution_trust_contract"].update(requirements=[item for item in c["future_execution_trust_contract"]["requirements"] if item["requirement_id"] != "actor_lease_fencing_and_deadlines"]), "complete and unique"),
        ("future gate marked accepted in Phase 0", lambda c: c["future_execution_trust_contract"]["requirements"][0].update(phase0_status="accepted"), "later gate and deferral"),
    ]:
        altered_registry = copy.deepcopy(registry)
        mutation(altered_registry)
        reject(counter, name, lambda altered_registry=altered_registry: validate_configuration_and_sources(altered_registry), error)
    live_control(counter)
    return counter
