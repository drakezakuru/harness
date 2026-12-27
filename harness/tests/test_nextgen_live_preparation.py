"""Side-effect-free live proposals through the actual provider CLI; no provider runs."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import socket
import stat
import subprocess
from pathlib import Path

import pytest

import sqwidix.nextgen_provider_cli as provider_cli
import sqwidix.nextgen_provider_runtime as runtime
from sqwidix.config import MODEL_KEY
from sqwidix.loop import parse_action
from sqwidix.nextgen_policy import prebind_root
from sqwidix.nextgen_provider_adapter import provider_intent
from sqwidix.nextgen_provider_cli import _ack_command, _clean_binding, _composition, main
from sqwidix.nextgen_provider_preparation import LIVE_PROPOSAL_FORMAT
from sqwidix.nextgen_provider_runtime import ACK_FORMAT, ProviderComposition, read_private_json
from sqwidix.nextgen_review_models import canonical

BRANCH = "impl/nextgen-live-proposal-test"
PROGRAM = "owner-live-proposal-test"
TASK = "owner-literal-task"
TARGET = "artifacts/exact.txt"
CONTENT = "exact bounded proposal artifact\n"
ACK_ID = "owner-proposal:001"
MARKER = ".nextgen-prebound-root.json"
ACK_FIELDS = {
    "format", "ack_id", "source_repository", "branch", "base_sha", "base_tree", "target",
    "budget", "route_sha256", "config_digest", "one_time", "command",
}


def git(root: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.devnull, "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        ["git", *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10, check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def commit(root: Path, message: str) -> None:
    git(root, "-c", "user.name=Proposal Fixture", "-c", "user.email=proposal@localhost",
        "-c", "commit.gpgSign=false", "commit", "-q", "-m", message)


@pytest.fixture(autouse=True)
def forbid_provider_ack_and_secret_access(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("proposal validation reached a forbidden provider/ACK/secret operation")

    monkeypatch.setattr(runtime, "read_secret_file", forbidden)
    monkeypatch.setattr(ProviderComposition, "assert_credentials", forbidden)
    monkeypatch.setattr(provider_cli, "_consume_live_ack", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def source_fixture(root: Path, *, extra_delta: bool = False) -> dict[str, object]:
    root.mkdir(mode=0o700)
    upstream = root / "upstream"
    upstream.mkdir(mode=0o700)
    git(upstream, "init", "-q", "-b", "main")
    (upstream / ".gitignore").write_text("ignored.tmp\n", encoding="utf-8")
    (upstream / "artifacts").mkdir()
    (upstream / "artifacts" / "README").write_text("upstream parent seed\n", encoding="utf-8")
    git(upstream, "add", ".gitignore", "artifacts/README")
    commit(upstream, "caller-designated upstream parent")
    upstream_sha = git(upstream, "rev-parse", "HEAD")
    upstream_tree = git(upstream, "rev-parse", "HEAD^{tree}")

    source = root / "source"
    git(upstream, "worktree", "add", "-q", "-b", BRANCH, str(source))
    source.chmod(0o700)
    marker = {"schema_version": 1, "program_id": PROGRAM, "root": str(source), "fixture": False}
    (source / MARKER).write_bytes(canonical(marker))
    paths = [MARKER]
    if extra_delta:
        (source / "artifacts" / "unauthorized-source-edit.txt").write_text(
            "not a marker-only private binding\n", encoding="utf-8")
        paths.append("artifacts/unauthorized-source-edit.txt")
    git(source, "add", "--", *paths)
    commit(source, "private prebound marker only" if not extra_delta else "invalid additional delta")
    return {
        "root": root, "upstream": upstream, "source": source,
        "upstream_sha": upstream_sha, "upstream_tree": upstream_tree,
        "head": git(source, "rev-parse", "HEAD"), "tree": git(source, "rev-parse", "HEAD^{tree}"),
    }


def proposal_args(case: dict[str, object]) -> list[str]:
    root = Path(case["root"])
    keys = root / "keys"
    keys.mkdir(mode=0o700)
    key = keys / "owner-selected.key"
    key.write_text(MODEL_KEY + "=metadata-only-test-value\n", encoding="utf-8")
    key.chmod(0o600)
    ack_parent = root / "future-ack"
    ack_parent.mkdir(mode=0o700)
    return [
        "prepare-live-once", "--source-repository", str(case["source"]),
        "--branch", BRANCH, "--program-id", PROGRAM, "--task-id", TASK,
        "--target", TARGET, "--content", CONTENT,
        "--base-url", "https://provider.invalid/v1", "--model", "owner-selected-test-model",
        "--key-file", str(key), "--seconds", "30",
        "--output-dir", str(root / "output"), "--state-dir", str(root / "state"),
        "--upstream-base-sha", str(case["upstream_sha"]),
        "--upstream-base-tree", str(case["upstream_tree"]),
        "--proposal-ack-id", ACK_ID, "--proposal-ack-path", str(ack_parent / "owner.json"),
    ]


def invoke(arguments: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = main(arguments, stdout=stdout, stderr=stderr)
    combined = stdout.getvalue() + stderr.getvalue()
    assert "metadata-only-test-value" not in combined
    return rc, stdout.getvalue(), stderr.getvalue()


def typed_error(arguments: list[str], expected: str | None = None) -> str:
    rc, out, err = invoke(arguments)
    assert rc == 2 and out == ""
    value = json.loads(err)
    assert set(value) == {"error"} and value["error"]
    assert CONTENT not in value["error"] and "metadata-only-test-value" not in value["error"]
    if expected is not None:
        assert value["error"] == expected
    return value["error"]


def value(arguments: list[str], name: str) -> str:
    return arguments[arguments.index(name) + 1]


def output_bytes(arguments: list[str]) -> dict[str, bytes]:
    output = Path(value(arguments, "--output-dir"))
    return {path.name: path.read_bytes() for path in output.iterdir()}


def assert_source_unchanged(case: dict[str, object]) -> None:
    source = Path(case["source"])
    assert git(source, "rev-parse", "HEAD") == case["head"]
    assert git(source, "rev-parse", "HEAD^{tree}") == case["tree"]
    assert git(source, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching") == ""
    assert not (source / TARGET).exists()


def assert_no_proposal_effects(case: dict[str, object], arguments: list[str], *,
                               ack_absent: bool = True) -> None:
    assert not Path(value(arguments, "--output-dir")).exists()
    assert not Path(value(arguments, "--state-dir")).exists()
    if ack_absent:
        assert not Path(value(arguments, "--proposal-ack-path")).exists()
    assert_source_unchanged(case)


def test_public_live_proposal_replay_and_secret_free_validation(tmp_path):
    case = source_fixture(tmp_path / "positive")
    arguments = proposal_args(case)
    rc, out, err = invoke(arguments)
    assert rc == 0, err
    report = json.loads(out)
    output = Path(report["report_path"]).parent
    composition_path = Path(report["composition_path"])
    harness_path = Path(report["harness_config_path"])
    state = Path(report["state_dir"])
    ack_path = Path(report["proposal_ack_path"])

    assert report["format"] == LIVE_PROPOSAL_FORMAT
    assert report["proposal_command"] == "prepare-live-once"
    assert report["offline"] is False and report["ready_for_owner_ack"] is True
    assert report["decision_ref"] == "owner:one-time-live:" + ACK_ID
    assert report["live_admission_granted"] is False
    assert report["provider_calls"] == 0 and report["credentials_read"] is False
    assert report["provider_readiness_verified"] is False and report["model_verified"] is False
    assert report["candidate_created"] is False and report["state_created_by_prepare"] is False
    assert report["ack_created_by_prepare"] is False and report["ack_read_by_prepare"] is False
    assert report["source_kind"] == "existing-private-binding"
    assert report["source_sha"] == case["head"] and report["source_tree_sha256"] == case["tree"]
    assert report["upstream_base_sha"] == case["upstream_sha"]
    assert report["upstream_base_tree"] == case["upstream_tree"]
    assert report["source_base_relation"] == "direct-parent-marker-only"
    assert report["source_delta"] == [MARKER]
    assert report["source_tree_sha256"] != report["upstream_base_tree"]
    assert report["target_bytes"] == len(CONTENT.encode())
    assert report["target_sha256"] == hashlib.sha256(CONTENT.encode()).hexdigest()
    assert CONTENT not in json.dumps(report) and "metadata-only-test-value" not in json.dumps(report)

    source = Path(case["source"])
    assert git(source, "rev-list", "--parents", "-n", "1", "HEAD").split() == [
        case["head"], case["upstream_sha"],
    ]
    assert git(source, "rev-parse", f"{case['upstream_sha']}^{{tree}}") == case["upstream_tree"]
    assert git(source, "diff", "--name-only", str(case["upstream_sha"]), "HEAD") == MARKER
    marker = json.loads((source / MARKER).read_bytes())
    assert marker == {"schema_version": 1, "program_id": PROGRAM, "root": str(source), "fixture": False}
    assert report["source_marker_sha256"] == hashlib.sha256(canonical(marker)).hexdigest()

    assert report["command"] == [
        "run-once", "--composition", str(composition_path), "--harness-config", str(harness_path),
        "--state-dir", str(state), "--live-ack", str(ack_path),
    ]
    assert "--resume" not in report["command"] and "--pair-reviews" not in report["command"]
    actual_command = _ack_command(argparse.Namespace(
        command="run-once", composition=str(composition_path), harness_config=str(harness_path),
        state_dir=str(state), live_ack=str(ack_path), resume=False,
    ))
    assert actual_command == report["command"]
    resumed = argparse.Namespace(
        command="run-once", composition=str(composition_path), harness_config=str(harness_path),
        state_dir=str(state), live_ack=str(ack_path), resume=True,
    )
    assert _ack_command(resumed) != report["command"]

    contract = report["owner_ack_contract"]
    assert contract["format"] != ACK_FORMAT and contract["required_ack_format"] == ACK_FORMAT
    assert set(contract["required_fields"]) == ACK_FIELDS
    assert contract["ack_id"] == ACK_ID and contract["one_time"] != True  # noqa: E712
    assert contract["command"] == actual_command
    assert contract["source_repository"] == str(source) and contract["branch"] == BRANCH
    assert contract["base_sha"] == case["head"] and contract["base_tree"] == case["tree"]
    assert contract["target"] == TARGET and contract["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
    assert contract["config_digest"] == report["config_digest"]
    assert contract["route_sha256"] == report["route_sha256"]

    assert report["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
    assert report["call_entitlements"] == {
        "roles": {"builder": 2, "technical": 1, "client": 1}, "total": 4,
    }
    protocol = report["builder_protocol"]
    assert protocol["literal_actions"] == ["write", "finish"]
    assert protocol["minimum_builder_provider_calls"] == 2
    assert protocol["builder_provider_call_limit"] == 2 and protocol["builder_payload_steps"] == 2
    assert protocol["ordinary_read_write_finish_minimum_builder_calls"] == 3
    assert protocol["ordinary_read_write_finish_supported"] is False
    assert protocol["read_before_write_required_by_intent"] is False
    assert protocol["ordinary_read_write_claimed"] is False

    route = report["primary_route"]
    assert route["base_url"] == "https://provider.invalid/v1"
    assert route["model"] == "owner-selected-test-model" and route["offline"] is False
    assert route["key_file"] == value(arguments, "--key-file")
    assert route["key_file_metadata"] == {
        "type": "regular-file", "mode": "0600", "uid": os.getuid(),
        "bytes": Path(route["key_file"]).stat().st_size, "nlink": 1, "content_read": False,
    }
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert {path.name for path in output.iterdir()} == {"composition.json", "harness.toml", "prepare-report.json"}
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in output.iterdir())
    saved, saved_raw, _path = read_private_json(output / "prepare-report.json")
    assert saved == report and saved_raw == canonical(report)

    composition = _composition(str(composition_path), str(harness_path))
    binding = _clean_binding(composition)
    assert composition.offline is False and composition.decision_ref == report["decision_ref"]
    assert composition.base_sha == case["head"] and composition.base_tree == case["tree"]
    assert composition.primary.offline is False and composition.fallback is None
    assert composition.config_digest == report["config_digest"]
    assert composition.route_digest == report["route_sha256"]
    assert binding == prebind_root(source, program_id=PROGRAM, branch=BRANCH)

    # The ordinary validate route is safe for live input without --pair-reviews:
    # _load does not call assert_credentials for non-offline compositions.
    rc, validation_out, validation_err = invoke([
        "validate", "--composition", str(composition_path), "--harness-config", str(harness_path),
        "--state-dir", str(state),
    ])
    assert rc == 0, validation_err
    validated = json.loads(validation_out)
    assert validated["mode"] == "live-ack-required" and validated["provider_calls"] == 0
    assert validated["candidate_created"] is False and validated["config_digest"] == report["config_digest"]
    assert "pair_reviews" not in validated

    # One JSON response carries one action. Three literal actions therefore need
    # three builder replies, exceeding the existing two-call builder allowance.
    actions = [
        parse_action(json.dumps({"action": "read", "params": {"path": "artifacts/README"}})),
        parse_action(json.dumps({"action": "write", "params": {"path": TARGET, "content": CONTENT}})),
        parse_action(json.dumps({"action": "finish", "params": {"summary": "done"}})),
    ]
    assert [action.type for action in actions] == ["read", "write", "finish"]
    assert len(actions) > composition.call_entitlement("builder").limit
    intent = provider_intent(binding, composition)
    assert intent.title.startswith("Create or replace only " + TARGET)
    assert "then return finish" in intent.title and "read before" not in intent.title
    assert composition.executor_payload()["limits"]["steps"] == 2

    before = output_bytes(arguments)
    rc, replay_out, replay_err = invoke(arguments)
    assert rc == 0, replay_err
    assert replay_out.encode() == canonical(report) + b"\n"
    assert output_bytes(arguments) == before
    assert not state.exists() and not ack_path.exists() and not (source / TARGET).exists()
    assert_source_unchanged(case)


@pytest.mark.parametrize("overrides,extra", [
    ({"--base-url": ""}, []),
    ({"--base-url": "ftp://provider.invalid/v1"}, []),
    ({"--base-url": "https://user@provider.invalid/v1"}, []),
    ({"--base-url": "https://provider.invalid/v1?key=value"}, []),
    ({"--model": ""}, []),
    ({"--model": "ambient model\n"}, []),
    ({"--key-file": "relative-owner.key"}, []),
    ({"--seconds": "NaN"}, []),
    ({"--seconds": "True"}, []),
    ({"--seconds": "30.001"}, []),
    ({"--seconds": "0.0001"}, []),
    ({"--target": "../escape"}, []),
    ({"--target": ".github/workflow.yml"}, []),
    ({"--content": ""}, []),
    ({"--content": "x" * 1025}, []),
    ({"--proposal-ack-id": ""}, []),
    ({"--proposal-ack-id": ".bad"}, []),
    ({"--proposal-ack-id": "x" * 129}, []),
    ({"--proposal-ack-path": "relative/ack.json"}, []),
    ({"--upstream-base-sha": "not-a-sha"}, []),
    ({"--upstream-base-tree": "0" * 39}, []),
    ({}, ["--fixture-root", "must-not-create"]),
    ({}, ["--live-ack", "must-not-read"]),
    ({}, ["--decision-ref", "owner:one-time-live:other"]),
    ({}, ["--fallback-url", "https://fallback.invalid/v1"]),
    ({}, ["--fallback-model", "other-model"]),
    ({}, ["--model-profile", "ambient-profile"]),
    ({}, ["--global-profile", "ambient-global-profile"]),
    ({}, ["--secret-config", "must-not-read-secret-config"]),
    ({}, ["--max-tokens", "1"]),
    ({}, ["--retry-max", "1"]),
    ({}, ["--resume"]),
    ({}, ["--model-verified"]),
    ({}, ["--pair-reviews"]),
    ({}, ["--goal", "sensitive goal that must not be echoed"]),
])
def test_invalid_live_owner_inputs_fail_before_outputs(tmp_path, overrides, extra):
    case = source_fixture(tmp_path / "invalid-input")
    arguments = proposal_args(case)
    for name, replacement in overrides.items():
        arguments[arguments.index(name) + 1] = replacement
    arguments.extend(extra)
    error = typed_error(arguments)
    assert "sensitive goal" not in error and str(case["root"]) not in error
    assert not (case["root"] / "must-not-create").exists()
    assert_no_proposal_effects(case, arguments)


@pytest.mark.parametrize("mutation", [
    "missing-marker", "wrong-marker", "marker-symlink", "dirty", "ignored", "source-wide",
    "source-group-writable", "wrong-parent", "wrong-upstream-tree", "unknown-upstream",
    "additional-delta", "second-commit", "shadow-program", "target-conflict",
])
def test_private_binding_and_lineage_fail_closed(tmp_path, mutation):
    root = tmp_path / mutation
    case = source_fixture(root, extra_delta=mutation == "additional-delta")
    arguments = proposal_args(case)
    source = Path(case["source"])
    if mutation == "missing-marker":
        (source / MARKER).unlink()
    elif mutation == "wrong-marker":
        (source / MARKER).write_bytes(canonical({
            "schema_version": 1, "program_id": PROGRAM, "root": str(source), "fixture": True,
        }))
        git(source, "add", MARKER)
        commit(source, "invalid fixture marker")
    elif mutation == "marker-symlink":
        (source / MARKER).unlink()
        (source / MARKER).symlink_to(root / "upstream" / "artifacts" / "README")
    elif mutation == "dirty":
        (source / "untracked.tmp").write_text("dirty\n", encoding="utf-8")
    elif mutation == "ignored":
        (source / "ignored.tmp").write_text("ignored dirt\n", encoding="utf-8")
    elif mutation == "source-wide":
        source.chmod(0o755)
    elif mutation == "source-group-writable":
        source.chmod(0o770)
    elif mutation == "wrong-parent":
        arguments[arguments.index("--upstream-base-sha") + 1] = str(case["head"])
        arguments[arguments.index("--upstream-base-tree") + 1] = str(case["tree"])
    elif mutation == "wrong-upstream-tree":
        arguments[arguments.index("--upstream-base-tree") + 1] = "0" * 40
    elif mutation == "unknown-upstream":
        arguments[arguments.index("--upstream-base-sha") + 1] = "1" * 40
    elif mutation == "second-commit":
        (source / "artifacts" / "later.txt").write_text("second commit\n", encoding="utf-8")
        git(source, "add", "artifacts/later.txt")
        commit(source, "advance private head beyond marker commit")
        case["head"] = git(source, "rev-parse", "HEAD")
        case["tree"] = git(source, "rev-parse", "HEAD^{tree}")
    elif mutation == "shadow-program":
        arguments[arguments.index("--program-id") + 1] = "different-owner-program"
    elif mutation == "target-conflict":
        (source / TARGET).write_text("existing target\n", encoding="utf-8")
        git(source, "add", TARGET)
        commit(source, "target must not be replaced")
        case["head"] = git(source, "rev-parse", "HEAD")
        case["tree"] = git(source, "rev-parse", "HEAD^{tree}")
    typed_error(arguments)
    assert not Path(value(arguments, "--output-dir")).exists()
    assert not Path(value(arguments, "--state-dir")).exists()
    assert not Path(value(arguments, "--proposal-ack-path")).exists()


def test_wrong_uid_symlink_source_ack_overlap_and_existing_paths_are_inert(tmp_path, monkeypatch):
    for label in ("wrong-uid", "source-symlink", "ack-output", "ack-source", "ack-state",
                  "ack-existing-directory", "ack-key-path", "missing-ack-parent", "key-wide", "key-empty"):
        case = source_fixture(tmp_path / label)
        arguments = proposal_args(case)
        if label == "source-symlink":
            alias = case["root"] / "alias"
            alias.symlink_to(case["source"], target_is_directory=True)
            arguments[arguments.index("--source-repository") + 1] = str(alias)
        elif label.startswith("ack-") and label in {"ack-output", "ack-source", "ack-state"}:
            selected = {
                "ack-output": Path(value(arguments, "--output-dir")) / "ack.json",
                "ack-source": Path(case["source"]) / "ack.json",
                "ack-state": Path(value(arguments, "--state-dir")) / "ack.json",
            }[label]
            arguments[arguments.index("--proposal-ack-path") + 1] = str(selected)
        elif label == "ack-existing-directory":
            Path(value(arguments, "--proposal-ack-path")).mkdir(mode=0o700)
        elif label == "ack-key-path":
            arguments[arguments.index("--proposal-ack-path") + 1] = value(arguments, "--key-file")
        elif label == "missing-ack-parent":
            arguments[arguments.index("--proposal-ack-path") + 1] = str(
                case["root"] / "missing-parent" / "ack.json")
        elif label == "key-wide":
            Path(value(arguments, "--key-file")).chmod(0o644)
        elif label == "key-empty":
            Path(value(arguments, "--key-file")).write_bytes(b"")
        if label == "wrong-uid":
            with monkeypatch.context() as patch:
                patch.setattr("sqwidix.nextgen_provider_preparation._current_uid", lambda: os.getuid() + 1)
                typed_error(arguments)
        else:
            typed_error(arguments)
        assert_no_proposal_effects(
            case, arguments, ack_absent=label not in {"ack-existing-directory", "ack-key-path"},
        )


def test_replay_id_mismatch_and_conflicts_never_become_a_grant(tmp_path):
    case = source_fixture(tmp_path / "replay-conflict")
    arguments = proposal_args(case)
    rc, out, err = invoke(arguments)
    assert rc == 0, err
    original = json.loads(out)
    before = output_bytes(arguments)
    changed = list(arguments)
    changed[changed.index("--proposal-ack-id") + 1] = "different-proposal-id"
    typed_error(changed, "provider:prepare_output_conflict")
    assert output_bytes(arguments) == before
    saved = json.loads((Path(original["report_path"])).read_bytes())
    assert saved == original and saved["live_admission_granted"] is False
    assert not Path(original["proposal_ack_path"]).exists() and not Path(original["state_dir"]).exists()
    assert_source_unchanged(case)


@pytest.mark.parametrize("flag,replacement", [
    ("--proposal-ack-id", "offline-cannot-be-live"),
    ("--proposal-ack-path", "unused-future-ack.json"),
    ("--upstream-base-sha", "0" * 40),
    ("--upstream-base-tree", "0" * 40),
])
def test_live_only_flags_cannot_flip_prepare_once(tmp_path, flag, replacement):
    case = source_fixture(tmp_path / "offline-stays-offline")
    arguments = [
        "prepare-once", "--source-repository", str(case["source"]), "--branch", BRANCH,
        "--program-id", PROGRAM, "--task-id", TASK, "--target", TARGET, "--content", CONTENT,
        "--base-url", "http://127.0.0.1:9/v1", "--model", "offline-explicit-model",
        "--key-file", "relative-is-rejected-first-if-used", "--seconds", "30",
        "--output-dir", str(case["root"] / "output"), "--state-dir", str(case["root"] / "state"),
        flag, replacement,
    ]
    typed_error(arguments, "provider:prepare_option_unsupported")
    assert not (case["root"] / "output").exists()
    assert not (case["root"] / "state").exists()
    assert_source_unchanged(case)
