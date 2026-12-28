"""Public offline task assembly, real loopback execution, and exact owner application."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from unittest import mock

import pytest

import sqwidix.nextgen_provider_preparation as preparation
from sqwidix.atomic_write import atomic_write_bytes
from sqwidix.nextgen_program_store import CandidateRef, GenerationReview
from sqwidix.nextgen_provider_cli import _clean_binding, _composition, main
from sqwidix.nextgen_provider_runtime import read_private_json
from sqwidix.nextgen_review_artifact import ReviewArtifact
from sqwidix.nextgen_review_models import canonical
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_work import AttemptLease, TaskStatus
from test_nextgen_provider_composition import LoopbackProvider, git, source_repository

BRANCH = "impl/nextgen-provider-loopback"
TARGET = "harness/tests/nextgen_provider_live_example.txt"
CONTENT = "exact prepared offline artifact: 40 bounded bytes!\n"
EDIT_TARGET = "harness/tests/README"
EDIT_ORIGINAL = b"existing target parent\n"
EDIT_CONTENT = "bounded targeted replacement\n"
SECRET = "offline-test-" + "value"


class TargetEditLoopbackProvider(LoopbackProvider):
    """Three explicit builder actions through the ordinary loopback transport."""

    def _builder_reply(self) -> str:
        self.builder_calls += 1
        actions = (
            {"action": "read", "params": {"path": EDIT_TARGET}},
            {"action": "write", "params": {"path": EDIT_TARGET, "content": EDIT_CONTENT}},
            {"action": "finish", "params": {
                "summary": "bounded read edit complete", "limitations": "loopback mock only",
            }},
        )
        return json.dumps(actions[self.builder_calls - 1])


def _invoke(arguments: list[str]):
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = main(arguments, stdout=stdout, stderr=stderr)
    assert SECRET not in stdout.getvalue() + stderr.getvalue()
    return rc, stdout.getvalue(), stderr.getvalue()


def _key(root: Path) -> Path:
    directory = root / "keys"
    directory.mkdir(mode=0o700)
    path = directory / "primary.key"
    path.write_text("SQWIDIX_API_KEY=" + SECRET + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _args(root: Path, provider: LoopbackProvider | None = None, *, existing: Path | None = None,
          content: str = CONTENT) -> list[str]:
    url = provider.url if provider is not None else "http://127.0.0.1:9/v1"
    return [
        "prepare-once", *(("--source-repository", str(existing)) if existing is not None else
                         ("--fixture-root", str(root / "source"))),
        "--branch", BRANCH, "--program-id", "provider-loopback-test", "--task-id", "provider-task",
        "--target", TARGET, "--content", content, "--base-url", url, "--model", "mock-primary",
        "--key-file", str(_key(root)), "--seconds", "30", "--output-dir", str(root / "output"),
        "--state-dir", str(root / "state"),
    ]


def _value(arguments: list[str], name: str) -> str:
    return arguments[arguments.index(name) + 1]


def _target_edit_args(root: Path, provider: LoopbackProvider, source: Path, *,
                      source_sha256: str | None = None, target: str = EDIT_TARGET) -> list[str]:
    arguments = _args(root, provider, existing=source, content=EDIT_CONTENT)
    arguments[arguments.index("--target") + 1] = target
    arguments.extend([
        "--target-edit-source-sha256",
        hashlib.sha256(EDIT_ORIGINAL).hexdigest() if source_sha256 is None else source_sha256,
    ])
    return arguments


def _prepared(root: Path, provider: LoopbackProvider):
    provider.target_content = CONTENT
    arguments = _args(root, provider)
    rc, out, err = _invoke(arguments)
    assert rc == 0, err
    report = json.loads(out)
    return {"args": arguments, "report": report, "output": Path(_value(arguments, "--output-dir")),
            "composition": Path(report["composition_path"]), "harness": Path(report["harness_config_path"]),
            "state": Path(report["state_dir"]), "source": Path(report["source_repository"]),
            "provider": provider}


def _command(case, command: str, *extra: str):
    return _invoke([command, "--composition", str(case["composition"]),
                    "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]), *extra])


def _integrate(case, *extra: str):
    return _invoke(["integrate-once", "--composition", str(case["composition"]),
                    "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]),
                    "--destination", str(case["source"]), "--branch", BRANCH, *extra])


def _output_bytes(case) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in case["output"].iterdir()}


def _state_bytes(case) -> dict[str, bytes]:
    return {str(path.relative_to(case["state"])): path.read_bytes()
            for path in case["state"].rglob("*") if path.is_file()}


def _history(case):
    with NextGenStore(case["state"], readonly=True) as store:
        return ([asdict(item) for item in store.outbox(pending_only=False)],
                store.task("provider-task").to_dict())


def _typed_error(result, expected: str | None = None) -> str:
    rc, out, err = result
    assert rc == 2 and out == ""
    value = json.loads(err)
    assert set(value) == {"error"} and value["error"]
    assert CONTENT not in value["error"] and SECRET not in value["error"]
    if expected is not None:
        assert value["error"] == expected
    return value["error"]


@pytest.fixture
def safe_umask():
    # Match the existing owner-integration fixture: checked-out target files must
    # satisfy its unchanged non-group/other-writable post-apply invariant.
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def test_public_help_mentions_real_prepare_entrypoint(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home),
           "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0"}
    for args in (["--help"], ["prepare-once", "--help"]):
        result = subprocess.run([sys.executable, "-B", "-m", "sqwidix.nextgen_provider_cli", *args],
                                cwd=Path(__file__).parents[1], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15, check=False)
        assert result.returncode == 0, result.stderr
        assert "prepare-once" in result.stdout and not result.stderr


def test_prepared_inputs_run_review_and_owner_fast_forward(tmp_path, safe_umask):
    with LoopbackProvider() as provider:
        case = _prepared(tmp_path, provider)
        report = case["report"]
        assert provider.calls == [] and not case["state"].exists()
        assert report["format"] == "nextgen.provider-preparation.v1"
        assert report["offline"] is True and report["decision_ref"] == "offline:loopback-mock:pass"
        assert report["provider_transport"] == "literal-loopback-mock"
        assert report["provider_calls"] == 0 and report["model_verified"] is False
        assert report["model_health_verified"] is False and report["provider_readiness_verified"] is False
        assert report["live_admission_granted"] is False and report["credentials_read"] is False
        assert report["candidate_created"] is False and report["state_created_by_prepare"] is False
        assert report["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
        assert report["primary_route"]["model"] == "mock-primary"
        assert report["primary_route"]["retry_max"] == 0 and report["primary_route"]["empty_retries"] == 0
        assert {entry["type"] for entry in report["files"]} == {"canonical-json", "toml"}
        assert all(entry["mode"] == "0600" and entry["bytes"] > 0 and len(entry["sha256"]) == 64
                   for entry in report["files"])
        assert {entry["path"] for entry in report["files"]} == {
            str(case["composition"]), str(case["harness"])}
        assert report["target_sha256"] == hashlib.sha256(CONTENT.encode()).hexdigest()
        assert report["target_bytes"] == len(CONTENT.encode())
        assert CONTENT not in json.dumps(report) and SECRET not in json.dumps(report)
        assert stat.S_IMODE(case["source"].stat().st_mode) == 0o700
        assert stat.S_IMODE(case["output"].stat().st_mode) == 0o700
        for name in ("composition.json", "harness.toml", "prepare-report.json"):
            assert stat.S_IMODE((case["output"] / name).stat().st_mode) == 0o600
        saved, saved_raw, _path = read_private_json(case["output"] / "prepare-report.json")
        assert saved == report and saved_raw == canonical(report)
        assert git(case["source"], "rev-parse", "HEAD") == report["source_sha"]
        assert git(case["source"], "rev-parse", "HEAD^{tree}") == report["source_tree_sha256"]
        assert git(case["source"], "rev-list", "--count", "HEAD") == "1"
        marker = json.loads((case["source"] / ".nextgen-prebound-root.json").read_bytes())
        assert marker == {"schema_version": 1, "program_id": "provider-loopback-test",
                          "root": str(case["source"]), "fixture": False}
        composition = _composition(str(case["composition"]), str(case["harness"]))
        binding = _clean_binding(composition)
        assert not binding.fixture and composition.content == CONTENT and composition.target == TARGET
        assert composition.config_digest == report["config_digest"]
        assert composition.route_digest == report["route_sha256"]
        before = _output_bytes(case)
        rc, replay_out, replay_err = _invoke(case["args"])
        assert rc == 0, replay_err
        assert replay_out.encode() == canonical(report) + b"\n"
        assert _output_bytes(case) == before and git(case["source"], "rev-list", "--count", "HEAD") == "1"
        assert provider.calls == [] and not case["state"].exists()

        rc, out, err = _command(case, "validate")
        assert rc == 0, err
        validated = json.loads(out)
        assert validated["provider_calls"] == 0 and validated["config_digest"] == report["config_digest"]
        assert validated["source_sha"] == report["source_sha"]
        assert not case["state"].exists() and provider.calls == []

        rc, out, err = _command(case, "run-offline")
        assert rc == 0, err
        result = json.loads(out)
        receipt = result["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated"
        assert receipt["mode"] == "offline-loopback" and receipt["provider_transport"] == "literal-loopback-mock"
        assert receipt["source_sha"] == report["source_sha"]
        assert receipt["source_tree_sha256"] == report["source_tree_sha256"]
        assert receipt["parent_head_unchanged"] and receipt["parent_status_clean"]
        assert receipt["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
        assert receipt["provider_call_usage"]["total"] == {
            "limit": 4, "reserved_attempts": 4, "transport_started": 4, "transport_completed": 4,
            "transport_incomplete": 0, "blocked_attempts": 0, "exhaustion_count": 0,
            "remaining_allocation": 0,
        }
        assert {role: entry["reserved_attempts"]
                for role, entry in receipt["provider_call_usage"]["roles"].items()} == {
                    "builder": 2, "technical": 1, "client": 1,
                }
        assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder"),
                                  ("mock-primary", "review"), ("mock-primary", "review")]
        assert provider.forbidden == []
        assert git(case["source"], "rev-parse", "HEAD") == report["source_sha"]
        assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all",
                   "--ignored=matching") == ""
        assert not (case["source"] / TARGET).exists()

        with NextGenStore(case["state"]) as store:
            attempt = store.attempts("provider-task")[-1]
            lease = AttemptLease("provider-task", attempt.attempt_id, attempt.lease_epoch,
                                 attempt.run_id, attempt.run_epoch, attempt.task_revision)
            reviews = [GenerationReview.from_dict(item["record"])
                       for item in store.program().records(lease) if item["kind"] == "reviewed"]
            assert len(reviews) == 1 and reviews[0].verdict == "accepted"
            delivery = store.outbox()[0]
        candidate = CandidateRef.from_dict(delivery.payload["candidate_ref"])
        artifact = ReviewArtifact(Path(candidate.artifact_path)).validated_read()
        target = Path(artifact.candidate.candidate_path) / TARGET
        assert target.read_bytes() == CONTENT.encode()
        assert hashlib.sha256(target.read_bytes()).hexdigest() == report["target_sha256"]
        review_result = json.loads(Path(reviews[0].result_path).read_bytes())
        assert len(review_result["attempts"]) == 1
        reviewed = review_result["attempts"][0]
        assert reviewed["required_checks"] == ["provider-content"]
        assert all(item["ok"] and item["status"] == "done" for item in reviewed["observed_checks"])
        for view in ("technical", "client"):
            decision = reviewed[view]
            assert decision["view"] == view and decision["verdict"] == "pass"
            assert decision["whole_body_read"] is True and decision["checks_run"] == ["provider-content"]
            assert decision["model_identity"] == "mock-primary"
            assert all(check["ok"] and check["status"] == "done" for check in decision["checks"])
        assert len(receipt["route_receipts"]) == 2

        rc, out, err = _command(case, "inspect-once")
        assert rc == 0, err
        inspected = json.loads(out)
        assert inspected["reaped"] is True and inspected["usage"]["total"]["transport_incomplete"] == 0
        state_before_prepare = _state_bytes(case)
        calls = list(provider.calls)
        rc, out, err = _invoke(case["args"])
        assert rc == 0, err
        assert json.loads(out) == report and _state_bytes(case) == state_before_prepare
        assert provider.calls == calls and git(case["source"], "rev-list", "--count", "HEAD") == "1"

        history = _history(case)
        state_before = _state_bytes(case)
        rc, out, err = _integrate(case)
        assert rc == 0, err
        decision = json.loads(out)
        assert decision["decision"] == "requires_owner_apply" and decision["integrated"] is False
        assert decision["requires_owner_apply"] is True and decision["provider_calls"] == 0
        assert decision["receipt"] is None and not (case["state"] / "owner-integration").exists()
        assert _history(case) == history and _state_bytes(case) == state_before
        assert git(case["source"], "rev-parse", "HEAD") == report["source_sha"]
        _typed_error(_integrate(case, "--apply", "--live-ack", str(case["composition"])),
                     "owner:live_ack_forbidden")
        _typed_error(_integrate(case, "--apply", "--resume"), "owner:resume_forbidden")
        assert _state_bytes(case) == state_before and provider.calls == calls

        rc, out, err = _integrate(case, "--apply")
        assert rc == 0, err
        applied = json.loads(out)
        assert applied["decision"] == "owner-applied" and applied["integrated"] is True
        assert applied["provider_calls"] == 0 and applied["receipt"]["model_verified"] is False
        assert applied["receipt"]["provider_live_ack"] == "not-read-not-used"
        assert git(case["source"], "rev-parse", "HEAD") == candidate.candidate_sha
        assert git(case["source"], "rev-parse", "HEAD^{tree}") == artifact.candidate.tree_sha
        assert git(case["source"], "rev-list", "--parents", "-n", "1", "HEAD").split()[1:] == [
            report["source_sha"]]
        assert (case["source"] / TARGET).read_bytes() == CONTENT.encode()
        assert hashlib.sha256((case["source"] / TARGET).read_bytes()).hexdigest() == \
            applied["receipt"]["target"]["sha256"] == report["target_sha256"]
        assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all",
                   "--ignored=matching") == ""
        owner_path = Path(applied["receipt_path"])
        assert owner_path.name == candidate.candidate_sha + ".json"
        assert stat.S_IMODE(owner_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(owner_path.parent.stat().st_mode) == 0o700
        assert owner_path.read_bytes() == canonical(applied["receipt"])
        assert _history(case) == history and _state_bytes(case) == {
            **state_before, "owner-integration/" + owner_path.name: owner_path.read_bytes()}
        assert provider.calls == calls

        owner_before = owner_path.read_bytes()
        rc, out, err = _integrate(case, "--apply")
        assert rc == 0, err
        repeated = json.loads(out)
        assert repeated["decision"] == "already-owner-applied"
        assert repeated["receipt_sha256"] == applied["receipt_sha256"]
        assert owner_path.read_bytes() == owner_before and _history(case) == history
        assert provider.calls == calls
        _typed_error(_invoke(case["args"]), "provider:prepare_fixture_not_created")
    assert not provider.thread.is_alive()


def test_existing_prebound_source_prepares_without_reading_secret_body(tmp_path, monkeypatch):
    with LoopbackProvider() as provider:
        source, head, tree, _binding, _program, _branch = source_repository(tmp_path)
        source.chmod(0o700)
        arguments = _args(tmp_path, provider, existing=source)
        monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file",
                            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                                AssertionError("prepare must not resolve key bytes")))
        rc, out, err = _invoke(arguments)
        assert rc == 0, err
        report = json.loads(out)
        assert report["source_kind"] == "existing-prebound-source"
        assert report["source_sha"] == head and report["source_tree_sha256"] == tree
        assert git(source, "rev-list", "--count", "HEAD") == "2"
        assert provider.calls == [] and not Path(report["state_dir"]).exists()
        assert not (source / TARGET).exists()


def test_public_target_edit_prepare_validate_run_offline(tmp_path, monkeypatch):
    with TargetEditLoopbackProvider() as provider:
        source, head, tree, _binding, _program, _branch = source_repository(tmp_path)
        source.chmod(0o700)
        arguments = _target_edit_args(tmp_path, provider, source)
        with monkeypatch.context() as no_credentials:
            no_credentials.setattr(
                "sqwidix.nextgen_provider_runtime.read_secret_file",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    AssertionError("prepare and replay must not resolve key bytes")),
            )
            first = _invoke(arguments)
            replay = _invoke(arguments)
        assert first[0] == replay[0] == 0, first[2] + replay[2]
        assert first[1] == replay[1] and first[2] == replay[2] == ""
        report = json.loads(first[1])
        expected_edit = {
            "format": "nextgen.provider-target-edit.v1",
            "source_sha256": hashlib.sha256(EDIT_ORIGINAL).hexdigest(),
            "steps": 5, "cycles": 1, "builder_calls": 3, "technical_calls": 1, "client_calls": 1,
        }
        assert report["source_kind"] == "existing-prebound-source"
        assert report["source_sha"] == head and report["source_tree_sha256"] == tree
        assert report["target_edit"] == expected_edit
        assert report["budget"] == {"seconds": 30.0, "steps": 5, "cycles": 1}
        assert report["target_bytes"] == len(EDIT_CONTENT.encode())
        assert report["target_sha256"] == hashlib.sha256(EDIT_CONTENT.encode()).hexdigest()
        assert report["credentials_read"] is False and report["state_created_by_prepare"] is False
        assert provider.calls == [] and provider.builder_calls == 0
        assert (source / EDIT_TARGET).read_bytes() == EDIT_ORIGINAL
        assert git(source, "rev-parse", "HEAD") == head
        assert git(source, "status", "--porcelain=v1", "--untracked-files=all",
                   "--ignored=matching") == ""

        case = {
            "args": arguments, "report": report,
            "output": Path(_value(arguments, "--output-dir")),
            "composition": Path(report["composition_path"]),
            "harness": Path(report["harness_config_path"]),
            "state": Path(report["state_dir"]), "source": source,
        }
        raw, raw_bytes, _path = read_private_json(case["composition"])
        assert raw_bytes == case["composition"].read_bytes()
        assert raw["target_edit"] == expected_edit
        composition = _composition(str(case["composition"]), str(case["harness"]))
        assert composition.target_edit is not None
        assert composition.target_edit.source_sha256 == expected_edit["source_sha256"]
        assert composition.budget.steps == 5 and composition.budget.cycles == 1
        assert composition.executor_payload()["limits"] == {"steps": 3, "seconds": 30.0, "cycles": 1}
        assert tuple(item.limit for item in composition.call_entitlements) == (3, 1, 1)
        assert "Read only " + EDIT_TARGET in composition.target_edit_goal()
        assert "max_tokens" not in json.dumps(composition.executor_payload())
        assert not case["state"].exists()
        output_before = _output_bytes(case)

        validations = [_command(case, "validate") for _ in range(2)]
        for rc, out, err in validations:
            assert rc == 0, err
            validated = json.loads(out)
            assert validated["provider_calls"] == 0
            assert validated["source_sha"] == head and validated["target"] == EDIT_TARGET
            assert validated["config_digest"] == report["config_digest"]
        assert validations[0][1] == validations[1][1]
        assert not case["state"].exists() and provider.calls == []
        assert _output_bytes(case) == output_before

        rc, out, err = _command(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated"
        assert receipt["budget"] == {"seconds": 30.0, "steps": 5, "cycles": 1}
        assert receipt["provider_call_usage"]["total"] == {
            "limit": 5, "reserved_attempts": 5, "transport_started": 5, "transport_completed": 5,
            "transport_incomplete": 0, "blocked_attempts": 0, "exhaustion_count": 0,
            "remaining_allocation": 0,
        }
        assert {role: entry["reserved_attempts"]
                for role, entry in receipt["provider_call_usage"]["roles"].items()} == {
                    "builder": 3, "technical": 1, "client": 1,
                }
        assert provider.builder_calls == 3
        assert provider.calls == [
            ("mock-primary", "builder"), ("mock-primary", "builder"),
            ("mock-primary", "builder"), ("mock-primary", "review"),
            ("mock-primary", "review"),
        ]
        assert provider.forbidden == []
        assert (source / EDIT_TARGET).read_bytes() == EDIT_ORIGINAL
        assert hashlib.sha256((source / EDIT_TARGET).read_bytes()).hexdigest() == \
            expected_edit["source_sha256"]
        assert git(source, "rev-parse", "HEAD") == head
        assert git(source, "status", "--porcelain=v1", "--untracked-files=all",
                   "--ignored=matching") == ""

        with NextGenStore(case["state"], readonly=True) as store:
            deliveries = store.outbox(pending_only=False)
        assert len(deliveries) == 1
        artifact = ReviewArtifact(Path(
            deliveries[0].payload["candidate_ref"]["artifact_path"]
        )).validated_read()
        candidate = Path(artifact.candidate.candidate_path)
        candidate_target = candidate / EDIT_TARGET
        assert candidate_target.read_bytes() == EDIT_CONTENT.encode()
        assert hashlib.sha256(candidate_target.read_bytes()).hexdigest() == report["target_sha256"]
        assert artifact.candidate.parent_sha == head
        assert artifact.candidate.candidate_sha == receipt["candidate_sha"]
        assert git(source, "diff", "--name-only", head, artifact.candidate.candidate_sha) == EDIT_TARGET
        assert b"-existing target parent" in artifact.candidate.diff
        assert b"+bounded targeted replacement" in artifact.candidate.diff
        builder = json.loads(artifact.candidate.builder_body)
        assert builder["delegate"]["steps"] == 3 and builder["delegate"]["cycles"] == 1

        state_before = _state_bytes(case)
        calls = list(provider.calls)
        rc, out, err = _invoke(arguments)
        assert rc == 0, err
        assert out == first[1] and _output_bytes(case) == output_before
        assert _state_bytes(case) == state_before and provider.calls == calls
        assert (source / EDIT_TARGET).read_bytes() == EDIT_ORIGINAL
    assert not provider.thread.is_alive()


@pytest.mark.parametrize("shape,expected", [
    ("wrong-hash", "provider:target_edit_source_sha256"),
    ("malformed-hash", "provider:target_edit_binding"),
    ("fixture", "provider:prepare_target_edit_source_required"),
    ("non-private-source", "provider:prepare_private_directory"),
    ("missing-target", "provider:target_edit_source_unreadable"),
    ("glob-target", "provider:prepare_target"),
])
def test_public_target_edit_prepare_rejects_invalid_source_or_target(
        tmp_path, monkeypatch, shape, expected):
    with TargetEditLoopbackProvider() as provider:
        source = None
        if shape == "fixture":
            arguments = _args(tmp_path, provider, content=EDIT_CONTENT)
            arguments[arguments.index("--target") + 1] = EDIT_TARGET
            arguments.extend([
                "--target-edit-source-sha256", hashlib.sha256(EDIT_ORIGINAL).hexdigest(),
            ])
        else:
            source, head, _tree, _binding, _program, _branch = source_repository(tmp_path)
            source.chmod(0o755 if shape == "non-private-source" else 0o700)
            source_sha256 = {
                "wrong-hash": "0" * 64,
                "malformed-hash": "A" * 64,
            }.get(shape)
            target = "harness/tests/absent.txt" if shape == "missing-target" else EDIT_TARGET
            if shape == "glob-target":
                target = "harness/tests/*.txt"
            arguments = _target_edit_args(
                tmp_path, provider, source, source_sha256=source_sha256, target=target,
            )
        monkeypatch.setattr(
            "sqwidix.nextgen_provider_runtime.read_secret_file",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("invalid prepare must not resolve key bytes")),
        )
        _typed_error(_invoke(arguments), expected)
        assert not Path(_value(arguments, "--state-dir")).exists()
        assert not Path(_value(arguments, "--output-dir")).exists()
        assert provider.calls == [] and provider.builder_calls == 0 and provider.forbidden == []
        if source is not None:
            assert (source / EDIT_TARGET).read_bytes() == EDIT_ORIGINAL
            assert git(source, "rev-parse", "HEAD") == head
            assert git(source, "status", "--porcelain=v1", "--untracked-files=all",
                       "--ignored=matching") == ""
    assert not provider.thread.is_alive()


def test_public_target_edit_budget_and_owner_mode_boundaries_before_state(tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("composition validation reached a forbidden secret/provider/ACK operation")

    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", forbidden)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.ProviderComposition.assert_credentials", forbidden)
    monkeypatch.setattr("sqwidix.nextgen_provider_cli._consume_live_ack", forbidden)
    monkeypatch.setattr("sqwidix.nextgen_provider_cli.trusted_provider_runner", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    with TargetEditLoopbackProvider() as provider:
        source, _head, _tree, _binding, _program, _branch = source_repository(tmp_path)
        source.chmod(0o700)
        arguments = _target_edit_args(tmp_path, provider, source)
        rc, out, err = _invoke(arguments)
        assert rc == 0, err
        report = json.loads(out)
        case = {
            "composition": Path(report["composition_path"]),
            "harness": Path(report["harness_config_path"]), "state": Path(report["state_dir"]),
        }
        original = case["composition"].read_bytes()
        raw = json.loads(original)

        changed = dict(raw)
        changed["target_edit"] = dict(raw["target_edit"], steps=4)
        case["composition"].write_bytes(canonical(changed))
        case["composition"].chmod(0o600)
        _typed_error(_command(case, "validate"), "provider:target_edit_budget")
        assert not case["state"].exists() and provider.calls == []

        changed = dict(raw, decision_ref="owner:one-time-live:not-used")
        case["composition"].write_bytes(canonical(changed))
        case["composition"].chmod(0o600)
        rc, validation_out, validation_err = _command(case, "validate")
        assert rc == 0, validation_err
        validated = json.loads(validation_out)
        assert validated["mode"] == "live-ack-required" and validated["provider_calls"] == 0
        assert validated["candidate_created"] is False and validated["source_sha"] == report["source_sha"]
        assert validated["source_tree_sha256"] == report["source_tree_sha256"]
        assert validated["target"] == EDIT_TARGET
        owner = _composition(str(case["composition"]), str(case["harness"]))
        assert owner.target_edit is not None and owner.budget.steps == 5 and owner.budget.cycles == 1
        assert tuple(item.limit for item in owner.call_entitlements) == (3, 1, 1)
        assert not case["state"].exists() and provider.calls == []

        _typed_error(_command(case, "run-offline"), "provider:offline_mode_required")
        assert not case["state"].exists() and provider.calls == [] and provider.builder_calls == 0
        assert case["composition"].read_bytes() == canonical(changed)
        case["composition"].write_bytes(original)
        case["composition"].chmod(0o600)
        assert (source / EDIT_TARGET).read_bytes() == EDIT_ORIGINAL
        assert provider.forbidden == []
    assert not provider.thread.is_alive()


@pytest.mark.parametrize("overrides,extra", [
    ({"--base-url": "https://127.0.0.1:9/v1"}, []),
    ({"--base-url": "http://localhost:9/v1"}, []),
    ({"--base-url": "http://0127.0.0.1:9/v1"}, []),
    ({"--base-url": "http://user@127.0.0.1:9/v1"}, []),
    ({"--base-url": "http://192.0.2.1:9/v1"}, []),
    ({"--model": ""}, []),
    ({"--model": "not printable\n"}, []),
    ({"--branch": "main"}, []),
    ({"--program-id": "missing/id"}, []),
    ({"--task-id": "../escape"}, []),
    ({"--seconds": "True"}, []), ({"--seconds": "NaN"}, []),
    ({"--seconds": "inf"}, []), ({"--seconds": "0"}, []),
    ({"--seconds": "-1"}, []), ({"--seconds": "301"}, []),
    ({"--seconds": "0.0001"}, []), ({"--seconds": "1e999"}, []),
    ({"--seconds": "9" * 100}, []),
    ({"--target": "../outside"}, []), ({"--target": "/absolute"}, []),
    ({"--target": "harness/tests/*.txt"}, []), ({"--target": ".github/workflow.yml"}, []),
    ({"--target": "harness/tests/private.key"}, []),
    ({"--target": "harness/tests/README"}, []),
    ({"--content": ""}, []), ({"--content": "x" * 1025}, []),
    ({"--content": "contains\x00nul"}, []),
    ({"--output-dir": "relative/output"}, []),
    ({"--state-dir": "relative/state"}, []),
    ({"--fixture-root": "relative/source"}, []),
    ({}, ["--live-ack", "owner:one-time-live:used"]),
    ({}, ["--decision-ref", "owner:one-time-live:used"]),
    ({}, ["--fallback-model", "mock-fallback"]),
    ({}, ["--retry-max", "1"]), ({}, ["--max-tokens", "1"]),
    ({}, ["--resume"]), ({}, ["--model-verified"]),
    ({}, ["--goal", "sensitive goal that must not be echoed"]),
    ({}, ["--model-profile", "river-profile"]),
])
def test_invalid_inputs_are_typed_before_private_effects(tmp_path, overrides, extra):
    root = tmp_path / "case"
    root.mkdir()
    arguments = _args(root)
    for name, value in overrides.items():
        arguments[arguments.index(name) + 1] = value
    arguments.extend(extra)
    error = _typed_error(_invoke(arguments))
    assert error
    assert not (root / "source").exists() and not (root / "output").exists()
    assert not (root / "state").exists()
    assert "sensitive goal" not in error and str(root) not in error


def test_invalid_key_path_metadata_and_overlap_fail_before_effects(tmp_path):
    scenarios = []
    for label in ("missing", "relative", "wide", "symlink", "overlap"):
        root = tmp_path / label
        root.mkdir()
        arguments = _args(root)
        if label == "missing":
            Path(_value(arguments, "--key-file")).unlink()
        elif label == "relative":
            arguments[arguments.index("--key-file") + 1] = "relative.key"
        elif label == "wide":
            Path(_value(arguments, "--key-file")).chmod(0o644)
        elif label == "symlink":
            key = Path(_value(arguments, "--key-file"))
            actual = root / "actual-key"
            actual.write_bytes(key.read_bytes())
            actual.chmod(0o600)
            key.unlink()
            key.symlink_to(actual)
        else:
            arguments[arguments.index("--output-dir") + 1] = str(root / "source" / "nested")
        scenarios.append((root, arguments))
    for root, arguments in scenarios:
        _typed_error(_invoke(arguments))
        assert not (root / "source").exists() and not (root / "state").exists()


def _existing_case(root: Path):
    source, head, tree, _binding, _program, _branch = source_repository(root)
    source.chmod(0o700)
    return source, head, tree, _args(root, existing=source)


def test_source_binding_dirty_ignored_mode_and_symlink_fail_before_outputs(tmp_path):
    for label in ("branch", "marker", "dirty", "ignored", "mode", "symlink", "conflict", "existing-fixture"):
        root = tmp_path / label
        root.mkdir()
        source, _head, _tree, arguments = _existing_case(root)
        if label == "branch":
            arguments[arguments.index("--branch") + 1] = "impl/nextgen-wrong-branch"
        elif label == "marker":
            marker = source / ".nextgen-prebound-root.json"
            value = json.loads(marker.read_bytes())
            value["fixture"] = True
            marker.write_bytes(canonical(value))
            git(source, "add", ".nextgen-prebound-root.json")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=f@localhost", "commit", "-q", "-m", "bad marker")
        elif label == "dirty":
            (source / "untracked.tmp").write_text("dirty\n")
        elif label == "ignored":
            (source / ".gitignore").write_text("ignored.tmp\n")
            git(source, "add", ".gitignore")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=f@localhost",
                "commit", "-q", "-m", "ignore test dirt")
            (source / "ignored.tmp").write_text("ignored dirt\n")
        elif label == "mode":
            source.chmod(0o770)
        elif label == "symlink":
            alias = root / "alias"
            alias.symlink_to(source, target_is_directory=True)
            arguments[arguments.index("--source-repository") + 1] = str(alias)
        elif label == "existing-fixture":
            arguments[arguments.index("--source-repository")] = "--fixture-root"
        else:
            (source / TARGET).write_text("must not be replaced\n")
            git(source, "add", TARGET)
            git(source, "-c", "user.name=Fixture", "-c", "user.email=f@localhost", "commit", "-q", "-m", "target conflict")
        _typed_error(_invoke(arguments))
        assert not (root / "output").exists()


def test_source_base_mutation_is_rejected_without_candidate_or_repair(tmp_path):
    with LoopbackProvider() as provider:
        source, head, tree, _binding, _program, _branch = source_repository(tmp_path)
        source.chmod(0o700)
        arguments = _args(tmp_path, provider, existing=source)
        rc, out, err = _invoke(arguments)
        assert rc == 0, err
        case = {"composition": tmp_path / "output" / "composition.json",
                "harness": tmp_path / "output" / "harness.toml", "state": tmp_path / "state"}
        before = {path.name: path.read_bytes() for path in (tmp_path / "output").iterdir()}
        (source / "later.txt").write_text("later source commit\n")
        git(source, "add", "later.txt")
        git(source, "-c", "user.name=Fixture", "-c", "user.email=f@localhost", "commit", "-q", "-m", "advance base")
        assert git(source, "rev-parse", "HEAD") != head
        _typed_error(_command(case, "validate"), "provider:source_base_mismatch")
        _typed_error(_invoke(arguments), "provider:prepare_output_conflict")
        assert {path.name: path.read_bytes() for path in (tmp_path / "output").iterdir()} == before
        assert not case["state"].exists() and provider.calls == []
        assert git(source, "rev-parse", "HEAD^{tree}") != tree


def test_output_uid_mode_symlink_state_and_conflicts_are_not_repaired(tmp_path):
    for label in ("output-mode", "output-uid", "output-symlink", "state-mode", "state-nonempty",
                  "partial", "conflicting-existing"):
        root = tmp_path / label
        root.mkdir()
        source, _head, _tree, arguments = _existing_case(root)
        output = root / "output"
        state = root / "state"
        if label == "output-mode":
            output.mkdir(mode=0o755)
        elif label == "output-symlink":
            real = root / "real-output"
            real.mkdir(mode=0o700)
            output.symlink_to(real, target_is_directory=True)
        elif label in {"state-mode", "state-nonempty"}:
            state.mkdir(mode=0o755 if label == "state-mode" else 0o700)
            if label == "state-nonempty":
                (state / "occupied").write_bytes(b"already selected state\n")
        elif label in {"partial", "conflicting-existing", "output-uid"}:
            output.mkdir(mode=0o700)
            names = {"prepare-report.json"} if label == "partial" else {
                "composition.json", "harness.toml", "prepare-report.json"}
            for name in names:
                (output / name).write_bytes(b"different existing private output\n")
                (output / name).chmod(0o600)
        before = {path.name: path.read_bytes() for path in output.iterdir()} if output.is_dir() \
            and not output.is_symlink() else {}
        if label == "output-uid":
            with mock.patch.object(preparation, "_current_uid", return_value=os.getuid() + 1):
                _typed_error(_invoke(arguments), "provider:prepare_directory_owner")
        else:
            _typed_error(_invoke(arguments))
        if before:
            assert {path.name: path.read_bytes() for path in output.iterdir()} == before
        assert git(source, "rev-parse", "HEAD") == _head


def test_changed_replay_and_manual_budget_or_body_tamper_fail_closed(tmp_path):
    with LoopbackProvider() as provider:
        case = _prepared(tmp_path, provider)
        original = _output_bytes(case)
        commits = git(case["source"], "rev-list", "--count", "HEAD")
        for name in original:
            path = case["output"] / name
            original_bytes = path.read_bytes()
            path.write_bytes(b"private conflicting replacement\n")
            path.chmod(0o600)
            _typed_error(_invoke(case["args"]))
            assert path.read_bytes() == b"private conflicting replacement\n"
            path.write_bytes(original_bytes)
            path.chmod(0o600)
        changed = list(case["args"])
        changed[changed.index("--content") + 1] = "different requested content\n"
        _typed_error(_invoke(changed), "provider:prepare_output_conflict")
        assert _output_bytes(case) == original
        assert git(case["source"], "rev-list", "--count", "HEAD") == commits

        body = json.loads(case["composition"].read_bytes())
        body["max_tokens"] = 1
        case["composition"].write_bytes(canonical(body))
        case["composition"].chmod(0o600)
        _typed_error(_command(case, "validate"), "provider:composition_schema")
        assert not case["state"].exists() and provider.calls == []

        body.pop("max_tokens")
        body["content"] = "tampered exact body\n"
        case["composition"].write_bytes(canonical(body))
        case["composition"].chmod(0o600)
        _typed_error(_invoke(case["args"]), "provider:prepare_output_conflict")
        assert json.loads(case["composition"].read_bytes())["content"] == "tampered exact body\n"
        assert not case["state"].exists() and provider.calls == []


def test_public_late_valid_composition_replacement_is_not_reported_as_success(tmp_path):
    """A valid replacement between real validations must fail, never reshape the report."""
    with LoopbackProvider() as provider:
        source, original_head, original_tree, _binding, _program, _branch = source_repository(tmp_path)
        source.chmod(0o700)
        arguments = _args(tmp_path, provider, existing=source)
        rc, out, err = _invoke(arguments)
        assert rc == 0, err
        original_report = json.loads(out)
        output = Path(original_report["report_path"]).parent
        composition_path = Path(original_report["composition_path"])
        original_raw = composition_path.read_bytes()
        alternate_body = "second different exact body\n"
        alternate = json.loads(original_raw)
        alternate["content"] = alternate_body
        alternate_raw = canonical(alternate)
        # Prove the alternate bytes themselves are valid through a separate private file.
        alternate_path = output.parent / "alternate-composition.json"
        alternate_path.write_bytes(alternate_raw)
        alternate_path.chmod(0o600)
        alternate_composition = _composition(
            str(alternate_path), original_report["harness_config_path"])
        assert alternate_composition.content == alternate_body
        assert alternate_composition.config_digest != original_report["config_digest"]
        source_commits = git(source, "rev-list", "--count", "HEAD")
        real_validated = preparation._validated
        validation_calls = 0

        def replace_after_first_validation(composition, harness):
            nonlocal validation_calls
            result = real_validated(composition, harness)
            validation_calls += 1
            if validation_calls == 1:
                atomic_write_bytes(
                    composition_path, alternate_raw, workspace=output, mode=0o600,
                    expected_base_sha256=hashlib.sha256(original_raw).hexdigest(),
                )
            return result

        with mock.patch.object(preparation, "_validated", replace_after_first_validation):
            result = _invoke(arguments)
        loaded_replacement = _composition(
            str(composition_path), original_report["harness_config_path"])
        if result[0] != 2:
            raise AssertionError({
                "old_false_success": True,
                "public_returncode": result[0],
                "validation_calls": validation_calls,
                "actual_body": json.loads(composition_path.read_bytes())["content"],
                "reported_config_digest": original_report["config_digest"],
                "loaded_config_digest": loaded_replacement.config_digest,
                "report_file_hash_matches_actual": hashlib.sha256(original_raw).hexdigest() ==
                hashlib.sha256(composition_path.read_bytes()).hexdigest(),
            })
        _typed_error(result, "provider:prepare_output_changed")
        assert alternate_body not in result[2] and str(tmp_path) not in result[2]
        assert validation_calls == 2
        assert composition_path.read_bytes() == alternate_raw
        assert json.loads(composition_path.read_bytes())["content"] == alternate_body
        assert loaded_replacement.config_digest == alternate_composition.config_digest
        assert (output / "prepare-report.json").read_bytes() == canonical(original_report)
        assert git(source, "rev-parse", "HEAD") == original_head
        assert git(source, "rev-parse", "HEAD^{tree}") == original_tree
        assert git(source, "rev-list", "--count", "HEAD") == source_commits
        assert not Path(original_report["state_dir"]).exists() and provider.calls == []

        # Deliberate test restoration is separate from the refused command: the
        # command itself never repairs the replacement or emits a success report.
        atomic_write_bytes(
            composition_path, original_raw, workspace=output, mode=0o600,
            expected_base_sha256=hashlib.sha256(alternate_raw).hexdigest(),
        )
        rc, replay_out, replay_err = _invoke(arguments)
        assert rc == 0, replay_err
        assert replay_out.encode() == canonical(original_report) + b"\n"
        restored = _composition(str(composition_path), original_report["harness_config_path"])
        assert restored.config_digest == original_report["config_digest"]
        assert restored.route_digest == original_report["route_sha256"]
        assert composition_path.read_bytes() == original_raw
        assert (output / "prepare-report.json").read_bytes() == canonical(original_report)
        assert git(source, "rev-list", "--count", "HEAD") == source_commits
        assert not Path(original_report["state_dir"]).exists() and provider.calls == []

        # A valid same-route TOML change has the same composition/route digest;
        # exact raw bytes and inode identity still have to be enforced.
        harness_path = Path(original_report["harness_config_path"])
        original_harness = harness_path.read_bytes()
        changed_harness = original_harness + b"# valid same-route replacement\n"
        validation_calls = 0

        def replace_harness_after_first_validation(composition, harness):
            nonlocal validation_calls
            result = real_validated(composition, harness)
            validation_calls += 1
            if validation_calls == 1:
                atomic_write_bytes(
                    harness_path, changed_harness, workspace=output, mode=0o600,
                    expected_base_sha256=hashlib.sha256(original_harness).hexdigest(),
                )
            return result

        with mock.patch.object(preparation, "_validated", replace_harness_after_first_validation):
            harness_result = _invoke(arguments)
        _typed_error(harness_result, "provider:prepare_output_changed")
        assert validation_calls == 2 and harness_path.read_bytes() == changed_harness
        same_route = _composition(str(composition_path), str(harness_path))
        assert same_route.config_digest == original_report["config_digest"]
        assert same_route.route_digest == original_report["route_sha256"]
        assert (output / "prepare-report.json").read_bytes() == canonical(original_report)
        assert git(source, "rev-parse", "HEAD") == original_head
        assert git(source, "rev-list", "--count", "HEAD") == source_commits
        assert not Path(original_report["state_dir"]).exists() and provider.calls == []
        alternate_path.unlink()
    assert not provider.thread.is_alive()
