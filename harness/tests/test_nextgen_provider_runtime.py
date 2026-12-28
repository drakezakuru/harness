"""Offline trusted-route and live-ack validation tests; no external network."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from sqwidix.config import MODEL_KEY
from sqwidix.model import HttpModel, ModelDeadline, ModelReply
from sqwidix.nextgen_provider_runtime import (
    ProviderComposition, ProviderConfigError, ProviderReviewerGateway, ProviderRoute, ProviderTargetEdit,
    read_private_json,
)
from sqwidix.nextgen_review_artifact import ReviewArtifact
from sqwidix.nextgen_review_models import ReviewError, canonical
from sqwidix.nextgen_store import NextGenStore
from test_nextgen_provider_composition import LoopbackProvider, case_files, git, invoke


def route(tmp_path: Path, *, model: str = "mock-primary", offline: bool = True) -> ProviderRoute:
    key = tmp_path / (model + ".key")
    key.write_text(MODEL_KEY + "=offline-test-value\n")
    key.chmod(0o600)
    return ProviderRoute("http://127.0.0.1:65535/v1", model, str(key), 5.0, offline=offline)


def composition(tmp_path: Path, *, live: bool = False) -> ProviderComposition:
    primary = route(tmp_path, offline=not live)
    return ProviderComposition(
        str(tmp_path), "impl/nextgen-provider-test", "a" * 40, "b" * 40,
        "provider-test", "task-one", "docs/result.txt", "offline candidate\n",
        30.0, "owner:one-time-live:test-ack" if live else "offline:loopback-mock:test-ack",
        "sha256:" + "c" * 64, primary,
    )


def gateway_for(value: ProviderComposition, tmp_path: Path) -> ProviderReviewerGateway:
    path = tmp_path / "review-config.json"
    path.write_bytes(canonical(value.reviewer_payload()))
    path.chmod(0o600)
    return value.reviewer_gateway(str(path))


def test_non_loopback_and_non_file_secret_authority_are_rejected(tmp_path):
    key = tmp_path / "key"
    key.write_text(MODEL_KEY + "=offline-test-value\n")
    key.chmod(0o600)
    for url in ("https://provider.invalid/v1", "http://localhost/v1", "http://user:pass@127.0.0.1/v1"):
        with pytest.raises(ValueError):
            ProviderRoute(url, "mock", str(key), 5.0, offline=True)
    for reference in ("env:OFFLINE_TEST_KEY", "!printf unused", "relative.key"):
        with pytest.raises(ValueError):
            ProviderRoute("http://127.0.0.1/v1", "mock", reference, 5.0, offline=True)


def test_composition_is_typed_non_fixture_and_four_bounded_steps(tmp_path):
    value = composition(tmp_path)
    assert value.budget.steps == 4 and value.budget.cycles == 1
    assert value.executor_payload()["model"]["retry_max"] == 0
    assert "fallback" not in value.executor_payload()["model"]
    assert "max_tokens" not in json.dumps(value.executor_payload())
    assert value.review_spec("review-one", "correlation", tmp_path / "review", value.budget).required_checks[0].argv[-2:] == (
        "docs/result.txt", "offline candidate\n")
    value.assert_credentials()
    (tmp_path / "mock-primary.key").unlink()
    with pytest.raises(ValueError, match="credentials_unavailable"):
        value.assert_credentials()
    with pytest.raises(ValueError):
        read_private_json(tmp_path / "missing.json")


def test_private_config_rejects_group_access_and_noncanonical_bytes(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"z":1,"a":2}')
    path.chmod(0o600)
    with pytest.raises(ValueError, match="canonical"):
        read_private_json(path)
    path.write_text('{"a":2,"z":1}')
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private_config"):
        read_private_json(path)


def test_gateway_checks_profile_and_propagates_real_remaining_seconds(tmp_path, monkeypatch):
    configured = composition(tmp_path)
    gateway = gateway_for(configured, tmp_path)
    profile = configured.profiles()[0]
    observed = []

    class RecordingModel(HttpModel):
        def __init__(self):
            pass

        def complete_with_timeout(self, messages, remaining):
            observed.append((messages, remaining))
            return ModelReply('{"schema_version":1}', finish_reason="stop", used_fallback=False)

    model = RecordingModel()
    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg, **_kwargs: model)
    reply = gateway.complete(profile, [{"role": "user", "content": "bounded"}], remaining_seconds=3.25)
    assert reply.model_identity == "mock-primary"
    assert reply.fallback_identities == ()
    assert observed == [([{"role": "user", "content": "bounded"}], 3.25)]
    wrong = configured.profiles()[1]
    object.__setattr__(wrong, "model_identity", "unapproved-model")
    assert not gateway.available(wrong)
    with pytest.raises(ReviewError, match="model_identity_mismatch"):
        gateway.complete(wrong, [], remaining_seconds=1.0)


def test_gateway_config_tamper_stops_before_model_construction(tmp_path, monkeypatch):
    configured = composition(tmp_path)
    gateway = gateway_for(configured, tmp_path)
    path = tmp_path / "review-config.json"
    path.write_bytes(canonical({**configured.reviewer_payload(), "unexpected": True}))
    path.chmod(0o600)
    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg, **_kwargs: (_ for _ in ()).throw(
        AssertionError("model construction must not follow a changed config")))
    with pytest.raises(ReviewError, match="provider_config_mismatch|provider_config_invalid"):
        gateway.complete(configured.profiles()[0], [], remaining_seconds=1.0)


def test_private_reader_closes_real_descriptors_on_success_and_failure(tmp_path):
    def targets():
        result = set()
        for entry in os.listdir("/proc/self/fd"):
            try:
                result.add(os.readlink("/proc/self/fd/" + entry))
            except FileNotFoundError:
                pass
        return result

    path = tmp_path / "reader.json"
    baseline = targets()
    path.write_bytes(canonical({"a": 1}))
    path.chmod(0o600)
    assert read_private_json(path)[0] == {"a": 1}
    assert targets() == baseline
    path.write_bytes(b"not-json")
    with pytest.raises(ValueError):
        read_private_json(path)
    assert targets() == baseline
    path.write_bytes(canonical({"a": 1}))
    path.chmod(0o644)
    with pytest.raises(ValueError):
        read_private_json(path)
    assert targets() == baseline


def test_gateway_deadline_is_typed_and_never_fakes_a_route(tmp_path, monkeypatch):
    configured = composition(tmp_path)
    gateway = gateway_for(configured, tmp_path)
    profile = configured.profiles()[0]

    class DeadlineModel(HttpModel):
        def __init__(self):
            pass

        def complete_with_timeout(self, _messages, _remaining):
            raise ModelDeadline("offline deadline")

    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg, **_kwargs: DeadlineModel())
    with pytest.raises(ReviewError, match="review_timeout"):
        gateway.complete(profile, [], remaining_seconds=0.5)
    with pytest.raises(ReviewError, match="review_timeout"):
        gateway.complete(profile, [], remaining_seconds=0)


class ReadEditProvider(LoopbackProvider):
    """Scripted model actions through the real loopback transport and child runtime."""

    def _builder_reply(self) -> str:
        self.builder_calls += 1
        first_read = {"path": "harness/tests/README"}
        style = getattr(self, "read_style", "plain")
        if style == "hashline":
            first_read["hashline"] = True
        elif style == "full-limit":
            first_read["limit"] = 1024
        elif style == "hashline-range":
            first_read.update(hashline=True, start_line=1, end_line=999)
        elif style != "plain":
            raise AssertionError("unknown fixture read style")
        actions = (
            {"action": "read", "params": first_read},
            {"action": "write", "params": {
                "path": "harness/tests/README", "content": self.target_content,
            }},
            {"action": "finish", "params": {
                "summary": "bounded read edit complete", "limitations": "loopback mock only",
            }},
        )
        return json.dumps(actions[self.builder_calls - 1])


class WriteFirstProvider(ReadEditProvider):
    """Adversarial write → read → finish script through the ordinary real runtime."""

    def _builder_reply(self) -> str:
        self.builder_calls += 1
        actions = (
            {"action": "write", "params": {
                "path": "harness/tests/README", "content": self.target_content,
            }},
            {"action": "read", "params": {"path": "harness/tests/README"}},
            {"action": "finish", "params": {
                "summary": "write first must not pass", "limitations": "loopback mock only",
            }},
        )
        return json.dumps(actions[self.builder_calls - 1])


class ReadFailureProvider(ReadEditProvider):
    """One failed or insufficient target read followed by a write attempt."""

    def _builder_reply(self) -> str:
        if self.builder_calls == 0 and getattr(self, "before_first_action", None) is not None:
            self.before_first_action()
        self.builder_calls += 1
        actions = (
            self.first_read,
            {"action": "write", "params": {
                "path": "harness/tests/README", "content": self.target_content,
            }},
            {"action": "finish", "params": {
                "summary": "no successful full target read", "limitations": "loopback mock only",
            }},
        )
        return json.dumps(actions[self.builder_calls - 1])


def test_old_literal_four_step_budget_blocks_real_read_write_finish(tmp_path):
    """The unversioned literal contract cannot silently acquire a third builder step."""
    original = b"existing target parent\n"
    replacement = "bounded targeted replacement\n"
    with ReadEditProvider() as provider:
        case = case_files(tmp_path, provider, content=replacement)
        case["source"].chmod(0o700)
        case["body"].update(target="harness/tests/README", content=replacement)
        case["composition"].write_bytes(canonical(case["body"]))
        case["composition"].chmod(0o600)
        provider.target_content = replacement

        rc, out, err, _args = invoke(case, "run-offline")

        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", receipt
        assert receipt["task_status"] == "blocked" and receipt["reason"], receipt
        assert receipt["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
        assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder")]
        assert provider.forbidden == []
        evidence_path = case["state"] / "composition/executor/gen-attempt-1/evidence/gen-attempt-1.json"
        evidence = json.loads(evidence_path.read_bytes())
        stdout = next(base64.b64decode(entry["content_base64"]) for entry in evidence["files"]
                      if entry["path"] == "builder.stdout").decode()
        assert "provider_call_limit" in stdout and "builder allocation 2/2" in stdout, stdout
        assert receipt["provider_call_usage"]["roles"]["builder"]["receipts"] == []
        assert receipt["provider_call_usage"]["roles"]["builder"]["remaining_allocation"] == 0
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        assert not receipt["candidate_sha"]
        assert (case["source"] / "harness/tests/README").read_bytes() == original
        assert git(case["source"], "rev-parse", "HEAD") == case["head"]
        assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all") == ""


def _read_edit_case(provider: ReadEditProvider, tmp_path: Path, *, content: str):
    original = b"existing target parent\n"
    case = case_files(tmp_path, provider, content=content)
    case["source"].chmod(0o700)
    case["body"].update(
        target="harness/tests/README",
        content=content,
        target_edit={
            "format": "nextgen.provider-target-edit.v1",
            "source_sha256": hashlib.sha256(original).hexdigest(),
            "steps": 5,
            "cycles": 1,
            "builder_calls": 3,
            "technical_calls": 1,
            "client_calls": 1,
        },
    )
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    provider.target_content = content
    assert (case["source"] / "harness/tests/README").read_bytes() == original
    return case


def _builder_transcript(case) -> str:
    session_path = case["state"] / "composition/executor/gen-attempt-1/gen-attempt-1/runtime/sessions/builder-gen-attempt-1-0/transcript.jsonl"
    if session_path.exists():
        return session_path.read_text()
    evidence_path = case["state"] / "composition/executor/gen-attempt-1/evidence/gen-attempt-1.json"
    evidence = json.loads(evidence_path.read_bytes())
    return next(base64.b64decode(entry["content_base64"]).decode()
                for entry in evidence["files"] if entry["path"].endswith("transcript.jsonl"))


def test_versioned_write_first_cannot_read_after_and_finish_with_candidate(tmp_path):
    with WriteFirstProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0 or rc == 2 and "attempt:budget_exhausted" in err, (rc, out, err)
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        session_path = case["state"] / "composition/executor/gen-attempt-1/gen-attempt-1/runtime/sessions/builder-gen-attempt-1-0/session.jsonl"
        if session_path.exists():
            session_raw = session_path.read_bytes()
            transcript_raw = session_path.with_name("transcript.jsonl").read_bytes()
        else:
            evidence_path = case["state"] / "composition/executor/gen-attempt-1/evidence/gen-attempt-1.json"
            evidence = json.loads(evidence_path.read_bytes())
            entries = {entry["path"]: base64.b64decode(entry["content_base64"])
                       for entry in evidence["files"]}
            session_raw = next(raw for path, raw in entries.items() if path.endswith("session.jsonl"))
            transcript_raw = next(raw for path, raw in entries.items() if path.endswith("transcript.jsonl"))
        session = [json.loads(line) for line in session_raw.splitlines()]
        actions = [(entry.get("step"), entry.get("action"), entry.get("note"))
                   for entry in session if entry.get("action") in {"read", "write"}]
        assert actions[0] == (1, "write", "ошибка"), actions
        transcript = transcript_raw.decode()
        assert "provider:target_read_required" in transcript
        assert (case["source"] / "harness/tests/README").read_bytes() == b"existing target parent\n"
        inspected_rc, inspected_out, inspected_err, _args = invoke(case, "inspect-once")
        assert inspected_rc == 0, inspected_err
        inspected = json.loads(inspected_out)
        assert inspected["model_verified"] is False
        assert inspected["candidate"] == {"present": False, "accepted": False, "pending": False}
        assert inspected["outbox"]["accepted"] is False


@pytest.mark.parametrize("shape", [
    "foreign", "traversal", "malformed_range", "partial_read", "partial_hashline",
    "missing_target", "symlink_target",
])
def test_versioned_failed_or_nonfull_read_cannot_unlock_write(tmp_path, shape):
    with ReadFailureProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")
        target = "harness/tests/README"
        provider.first_read = {"action": "read", "params": {"path": target}}
        if shape == "foreign":
            provider.first_read["params"]["path"] = "README"
        elif shape == "traversal":
            provider.first_read["params"]["path"] = "../README"
        elif shape == "malformed_range":
            provider.first_read["params"].update(hashline=True, start_line=3, end_line=2)
        elif shape == "partial_read":
            provider.first_read["params"]["limit"] = 1
        elif shape == "partial_hashline":
            provider.first_read["params"].update(hashline=True, start_line=2)
        extra_leak = None
        if shape in {"missing_target", "symlink_target"}:
            sentinel = case["source"].parent / "outside-read-sentinel.txt"
            extra_leak = "outside bytes must not leak"
            sentinel.write_text(extra_leak, encoding="utf-8")

            def before_first_action():
                allocations = list((case["state"] / "composition/work/gen-attempt-1").glob("epoch-*"))
                assert len(allocations) == 1
                candidate_target = allocations[0] / target
                candidate_target.unlink()
                if shape == "symlink_target":
                    candidate_target.symlink_to(sentinel)

            provider.before_first_action = before_first_action

        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", receipt
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        transcript = _builder_transcript(case)
        if shape == "symlink_target":
            assert "provider:target_read_required" in transcript or "denied: " in transcript
        else:
            assert "provider:target_read_required" in transcript
        if shape == "foreign":
            assert "provider:target_read_forbidden" in transcript
            assert "offline base\n" not in transcript
        if extra_leak is not None:
            assert extra_leak not in transcript
        assert provider.calls == [("mock-primary", "builder")] * 3
        assert provider.forbidden == []
        assert (case["source"] / target).read_bytes() == b"existing target parent\n"
        inspected_rc, inspected_out, inspected_err, _args = invoke(case, "inspect-once")
        assert inspected_rc == 0, inspected_err
        inspected = json.loads(inspected_out)
        assert inspected["model_verified"] is False
        assert inspected["candidate"] == {"present": False, "accepted": False, "pending": False}
        assert inspected["outbox"]["accepted"] is False


@pytest.mark.parametrize("read_style", ["plain", "hashline", "full-limit", "hashline-range"])
def test_versioned_read_write_finish_produces_reviewed_candidate_and_exact_diff(tmp_path, read_style):
    original = b"existing target parent\n"
    replacement = "bounded targeted replacement\n"
    with ReadEditProvider() as provider:
        provider.read_style = read_style
        case = _read_edit_case(provider, tmp_path, content=replacement)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated", receipt
        assert receipt["task_status"] == "reviewed" and receipt["candidate_sha"]
        assert receipt["budget"] == {"seconds": 30.0, "steps": 5, "cycles": 1}
        assert provider.calls == [
            ("mock-primary", "builder"),
            ("mock-primary", "builder"),
            ("mock-primary", "builder"),
            ("mock-primary", "review"),
            ("mock-primary", "review"),
        ]
        assert provider.forbidden == []
        assert receipt["provider_call_usage"]["total"] == {
            "limit": 5,
            "reserved_attempts": 5,
            "transport_started": 5,
            "transport_completed": 5,
            "transport_incomplete": 0,
            "blocked_attempts": 0,
            "exhaustion_count": 0,
            "remaining_allocation": 0,
        }
        with NextGenStore(case["state"], readonly=True) as store:
            deliveries = store.outbox(pending_only=False)
            assert len(deliveries) == 1
        artifact = ReviewArtifact(Path(deliveries[0].payload["candidate_ref"]["artifact_path"])).validated_read()
        candidate = Path(artifact.candidate.candidate_path)
        target = candidate / "harness/tests/README"
        assert target.read_bytes() == replacement.encode()
        assert hashlib.sha256(target.read_bytes()).hexdigest() == hashlib.sha256(replacement.encode()).hexdigest()
        assert artifact.candidate.parent_sha == case["head"]
        assert artifact.candidate.candidate_sha == receipt["candidate_sha"]
        assert git(case["source"], "diff", "--name-only", case["head"], artifact.candidate.candidate_sha) == "harness/tests/README"
        assert b"-existing target parent" in artifact.candidate.diff
        assert b"+bounded targeted replacement" in artifact.candidate.diff
        builder = json.loads(artifact.candidate.builder_body)
        assert builder["delegate"]["steps"] == 3
        assert builder["delegate"]["cycles"] == 1
        observer = next(item for item in builder["journals"] if item["source"] == "observer.jsonl")
        journal = base64.b64decode(observer["content_base64"], validate=True).decode()
        session_path = case["state"] / "composition/executor/gen-attempt-1/gen-attempt-1/runtime/sessions/builder-gen-attempt-1-0/session.jsonl"
        session = [json.loads(line) for line in session_path.read_text().splitlines()]
        actions = [(entry.get("step"), entry.get("action"), entry.get("note"))
                   for entry in session if entry.get("action") in {"read", "write", "finish"}]
        assert actions == [(1, "read", "ok"), (2, "write", "ok")], actions
        report = next(entry for entry in session if entry.get("kind") == "report")
        assert report["stop_reason"] == "finish" and report["steps"] == 3 and report["partial"] is False
        transcript_path = session_path.with_name("transcript.jsonl")
        transcript_entries = [json.loads(line) for line in transcript_path.read_text().splitlines()]
        assert any(entry.get("role") == "observation" and original.decode() in entry.get("content", "")
                   for entry in transcript_entries)
        write_action = next(json.loads(entry["content"]) for entry in transcript_entries
                            if entry.get("role") == "assistant" and '"action": "write"' in entry.get("content", ""))
        assert write_action["params"] == {"path": "harness/tests/README", "content": replacement}
        assert "read" in journal and "write" in journal
        assert (case["source"] / "harness/tests/README").read_bytes() == original
        assert git(case["source"], "rev-parse", "HEAD") == case["head"]
        assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all") == ""

        rc, inspected_out, inspected_err, _args = invoke(case, "inspect-once")
        assert rc == 0, inspected_err
        inspected = json.loads(inspected_out)
        assert inspected["planned_limits"] == {
            "seconds": 30.0,
            "steps": 5,
            "cycles": 1,
            "provider_calls_by_role": {"builder": 3, "technical": 1, "client": 1},
        }
        assert inspected["model_verified"] is True
        assert inspected["candidate"]["accepted"] is True
        assert inspected["outbox"]["accepted"] is True


class OutsideReadProvider(ReadEditProvider):
    def _builder_reply(self) -> str:
        self.builder_calls += 1
        actions = (
            {"action": "read", "params": {
                "path": "README", **({"hashline": True} if getattr(self, "hashline", False) else {}),
            }},
            {"action": "finish", "params": {
                "summary": "no permitted target change", "limitations": "loopback mock only",
            }},
        )
        return json.dumps(actions[self.builder_calls - 1])


@pytest.mark.parametrize("hashline", [False, True])
def test_versioned_read_edit_denies_non_target_read_before_unchanged_finish(tmp_path, hashline):
    original = b"existing target parent\n"
    with OutsideReadProvider() as provider:
        provider.hashline = hashline
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")
        other = case["source"] / "README"
        assert other.read_bytes() == b"offline base\n"
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", receipt
        assert not receipt["candidate_sha"]
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        evidence_path = case["state"] / "composition/executor/gen-attempt-1/evidence/gen-attempt-1.json"
        evidence = json.loads(evidence_path.read_bytes())
        transcript = next(base64.b64decode(entry["content_base64"]).decode()
                          for entry in evidence["files"] if entry["path"].endswith("transcript.jsonl"))
        assert "provider:target_read_forbidden" in transcript
        assert "offline base\n" not in transcript
        assert other.read_bytes() == b"offline base\n"
        assert (case["source"] / "harness/tests/README").read_bytes() == original


@pytest.mark.parametrize("shape", ["missing", "invalid_utf8", "oversize", "symlink", "wrong_hash"])
def test_versioned_read_edit_rejects_untrusted_source_before_provider_or_state(tmp_path, shape):
    with ReadEditProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")
        target = case["source"] / "harness/tests/README"
        if shape == "missing":
            target.unlink()
        elif shape == "invalid_utf8":
            target.write_bytes(b"\xff\xfe")
        elif shape == "oversize":
            target.write_bytes(b"x" * 1025)
        elif shape == "symlink":
            external = tmp_path / "external.txt"
            external.write_bytes(b"existing target parent\n")
            target.unlink()
            target.symlink_to(external)
        if shape != "wrong_hash":
            git(case["source"], "add", "harness/tests/README")
            git(case["source"], "-c", "user.name=fixture", "-c", "user.email=fixture@localhost",
                "commit", "-qm", "own target mutation fixture")
            case["head"] = git(case["source"], "rev-parse", "HEAD")
            case["tree"] = git(case["source"], "rev-parse", "HEAD^{tree}")
            case["body"].update(base_sha=case["head"], base_tree=case["tree"])
        else:
            case["body"]["target_edit"]["source_sha256"] = "0" * 64
        case["composition"].write_bytes(canonical(case["body"]))
        case["composition"].chmod(0o600)

        rc, out, err, _args = invoke(case, "validate")
        assert rc == 2 and out == ""
        assert "provider:target_edit_" in err, err
        assert provider.calls == [] and provider.forbidden == []
        assert not case["state"].exists()
        assert git(case["source"], "rev-parse", "HEAD") == case["head"]


def test_versioned_read_edit_rejects_unchanged_candidate(tmp_path):
    original = "existing target parent\n"
    with ReadEditProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content=original)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", receipt
        assert not receipt["candidate_sha"]
        assert provider.calls[:3] == [("mock-primary", "builder")] * 3
        assert not any(kind == "review" for _model, kind in provider.calls)
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        assert (case["source"] / "harness/tests/README").read_bytes() == original.encode()


def test_versioned_read_edit_rejects_wrong_result_bytes_at_review(tmp_path):
    with ReadEditProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")
        provider.target_content = "wrong replacement bytes\n"
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", receipt
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        assert (case["source"] / "harness/tests/README").read_bytes() == b"existing target parent\n"


class StaleWriteProvider(ReadEditProvider):
    def before_second_call(self):
        raise NotImplementedError

    def _builder_reply(self) -> str:
        if self.builder_calls == 1:
            self.before_second_call()
        return super()._builder_reply()


def test_versioned_read_edit_rejects_stale_source_replacement(tmp_path):
    with StaleWriteProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")

        def replace_after_read():
            allocations = list((case["state"] / "composition/work/gen-attempt-1").glob("epoch-*"))
            assert len(allocations) == 1
            (allocations[0] / "harness/tests/README").write_bytes(b"concurrent stale bytes\n")

        provider.before_second_call = replace_after_read
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", receipt
        with NextGenStore(case["state"], readonly=True) as store:
            assert not store.outbox(pending_only=False)
        session_path = case["state"] / "composition/executor/gen-attempt-1/gen-attempt-1/runtime/sessions/builder-gen-attempt-1-0/session.jsonl"
        if session_path.exists():
            session = [json.loads(line) for line in session_path.read_text().splitlines()]
        else:
            evidence_path = case["state"] / "composition/executor/gen-attempt-1/evidence/gen-attempt-1.json"
            evidence = json.loads(evidence_path.read_bytes())
            raw = next(base64.b64decode(entry["content_base64"]) for entry in evidence["files"]
                       if entry["path"].endswith("session.jsonl"))
            session = [json.loads(line) for line in raw.splitlines()]
        writes = [entry for entry in session if entry.get("action") == "write"]
        assert len(writes) == 1 and writes[0].get("note") == "ошибка", writes
        assert (case["source"] / "harness/tests/README").read_bytes() == b"existing target parent\n"


def _target_edit_fields():
    return {
        "format": "nextgen.provider-target-edit.v1",
        "source_sha256": "a" * 64,
        "steps": 5,
        "cycles": 1,
        "builder_calls": 3,
        "technical_calls": 1,
        "client_calls": 1,
    }


@pytest.mark.parametrize("name,value", [
    ("format", "nextgen.provider-target-edit.v2"),
    ("source_sha256", "A" * 64),
    ("steps", 4),
    ("cycles", 2),
    ("builder_calls", 2),
    ("technical_calls", 0),
    ("client_calls", 2),
    ("unexpected", True),
])
def test_target_edit_rejects_wrong_format_or_numeric_or_schema_binding(name, value):
    fields = _target_edit_fields()
    fields[name] = value
    with pytest.raises(ProviderConfigError, match="provider:target_edit_"):
        ProviderTargetEdit.from_dict(fields)


def test_target_edit_role_counts_are_explicit_and_live_mode_is_typed(tmp_path):
    bound = ProviderTargetEdit.from_dict(_target_edit_fields())
    legacy = composition(tmp_path)
    assert legacy.budget.steps == 4 and legacy.executor_payload()["limits"]["steps"] == 2
    assert tuple(item.limit for item in legacy.call_entitlements) == (2, 1, 1)
    with pytest.raises(ProviderConfigError, match="provider:target_edit_budget"):
        replace(legacy, target_edit=bound)
    opted = replace(legacy, call_entitlements=None, target_edit=bound)
    assert opted.budget.steps == 5 and opted.budget.cycles == 1
    assert opted.executor_payload()["limits"] == {"steps": 3, "seconds": 30.0, "cycles": 1}
    assert tuple(item.limit for item in opted.call_entitlements) == (3, 1, 1)
    assert opted.selected_input() == legacy.selected_input()
    assert "max_tokens" not in json.dumps(opted.executor_payload())
    live = replace(composition(tmp_path, live=True), call_entitlements=None, target_edit=bound)
    assert live.offline is False and live.budget.steps == 5 and live.budget.cycles == 1
    assert live.executor_payload()["limits"] == {"steps": 3, "seconds": 30.0, "cycles": 1}
    assert tuple(item.limit for item in live.call_entitlements) == (3, 1, 1)


def test_target_edit_path_traversal_is_rejected_before_provider_or_state(tmp_path):
    with ReadEditProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content="bounded targeted replacement\n")
        case["body"]["target"] = "../README"
        case["composition"].write_bytes(canonical(case["body"]))
        case["composition"].chmod(0o600)
        rc, out, err, _args = invoke(case, "validate")
        assert rc == 2 and out == "" and err
        assert provider.calls == [] and provider.forbidden == []
        assert not case["state"].exists()
