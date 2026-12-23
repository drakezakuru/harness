"""Real detached provider composition against loopback-only mock transports."""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dontdo.guards.secrets import scan_lines
from sqwidix.config import MODEL_KEY
from sqwidix.nextgen_policy import prebind_root
from sqwidix.nextgen_program_store import GenerationReview
from sqwidix.nextgen_provider_adapter import trusted_provider_runner
from sqwidix.nextgen_provider_cli import _composition, main
from sqwidix.nextgen_review_artifact import ReviewArtifact
from sqwidix.nextgen_review_models import canonical
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_work import AttemptLease, TaskStatus


def git(root: Path, *args: str) -> str:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(["git", *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def commit(root: Path, message: str) -> None:
    git(root, "-c", "user.name=Offline Fixture", "-c", "user.email=fixture@localhost",
        "commit", "-q", "-m", message)


class LoopbackProvider:
    def __init__(self, mode: str = "pass"):
        self.mode = mode
        self.calls = []
        self.builder_calls = 0
        self.forbidden = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                fixture.forbidden.append(self.path)
                self.send_error(404)

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    fixture.forbidden.append(self.path)
                    self.send_error(404)
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 32 * 1024 * 1024:
                        raise ValueError("request size")
                    request = json.loads(self.rfile.read(size))
                    model = request["model"]
                    messages = request["messages"]
                    is_review = False
                    try:
                        last = json.loads(messages[-1].get("content", "{}"))
                        is_review = isinstance(last, dict) and "review_input" in last
                    except (ValueError, TypeError, KeyError, IndexError):
                        pass
                    is_builder = not is_review
                    fixture.calls.append((model, "builder" if is_builder else "review"))
                    if self.headers.get("Authorization") != "Bearer offline-test-value":
                        self._reply(401, {"error": {"code": "invalid_api_key"}})
                        return
                    primary = model == "mock-primary"
                    if primary and fixture.mode == "auth":
                        self._reply(401, {"error": {"code": "invalid_api_key"}})
                        return
                    if primary and fixture.mode == "review-auth" and not is_builder:
                        self._reply(401, {"error": {"code": "invalid_api_key"}})
                        return
                    if primary and fixture.mode == "fallback" and not is_builder:
                        self._reply(500, {"error": {"code": "offline_fallback_required"}})
                        return
                    delay = fixture.mode == "builder-timeout" and is_builder \
                        or fixture.mode == "review-timeout" and not is_builder
                    if primary and delay:
                        time.sleep(3.0)
                        raise BrokenPipeError("owned offline timeout client departed")
                    if is_builder:
                        text = fixture._builder_reply()
                    else:
                        text, finish = fixture._review_reply(messages)
                        self._reply(200, fixture._envelope(model, text, finish))
                        return
                    self._reply(200, fixture._envelope(model, text, "stop"))
                except BrokenPipeError:
                    return
                except Exception:
                    self._reply(400, {"error": {"code": "invalid_mock_request"}})

            def _reply(self, status: int, value):
                try:
                    raw = json.dumps(value).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def _builder_reply(self) -> str:
        self.builder_calls += 1
        if self.mode == "delete" and self.builder_calls == 1:
            return json.dumps({"action": "delete", "params": {"path": "README"}})
        if self.builder_calls % 2:
            return json.dumps({"action": "write", "params": {
                "path": "harness/tests/nextgen_provider_live_example.txt",
                "content": "bounded offline candidate\n"}})
        if self.mode in {"second-path", "out-ofscope-symlink"}:
            other = "harness/tests/unapproved-second-file.txt" if self.mode == "second-path" \
                else "harness/tests/outside-link"
            return json.dumps({"action": "write", "params": {"path": other, "content": "not allowed\n"}})
        return json.dumps({"action": "finish", "params": {
            "summary": "offline candidate complete", "limitations": "loopback mock only"}})

    @staticmethod
    def _review_reply(messages):
        payload = json.loads(messages[-1]["content"])
        source = payload["review_input"]
        raw = json.dumps({
            "schema": "nextgen.review.v1", "schema_version": 1, "read_only": True,
            "candidate_sha": source["candidate_sha"], "input_sha256": source["input_sha256"],
            "body_sha256": source["body_sha256"], "tail_sha256": source["tail_sha256"],
            "whole_body_read": True, "tail_read": source["tail"] is not None,
            "checks_run": source["required_checks"], "view": source["view"],
            "verdict": "pass", "findings": [], "summary": "loopback reviewer approved",
        })
        return raw, "stop"

    @staticmethod
    def _envelope(model: str, text: str, finish: str):
        return {"id": "offline-response", "model": model,
                "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _review_reply(self, messages):
    payload = json.loads(messages[-1]["content"])
    source = payload["review_input"]
    raw = json.dumps({
        "schema": "nextgen.review.v1", "schema_version": 1, "read_only": True,
        "candidate_sha": source["candidate_sha"], "input_sha256": source["input_sha256"],
        "body_sha256": source["body_sha256"], "tail_sha256": source["tail_sha256"],
        "whole_body_read": True, "tail_read": source["tail"] is not None,
        "checks_run": source["required_checks"], "view": source["view"],
        "verdict": "pass", "findings": [], "summary": "loopback reviewer approved",
    })
    if self.mode == "malformed":
        return "not-json", "stop"
    if self.mode == "extra":
        return "Unexpected stream readiness\n" + raw, "stop"
    if self.mode == "truncate":
        return raw[:20], "length"
    return raw, "stop"


LoopbackProvider._review_reply = _review_reply


def source_repository(tmp_path: Path, *, symlink: str = ""):
    base = tmp_path / "base"
    base.mkdir()
    git(base, "init", "-q", "-b", "main")
    (base / "README").write_text("offline base\n")
    git(base, "add", "README")
    commit(base, "base")
    source = tmp_path / "source"
    branch = "impl/nextgen-provider-loopback"
    git(base, "worktree", "add", "-q", "-b", branch, str(source))
    program_id = "provider-loopback-test"
    marker = {"schema_version": 1, "program_id": program_id, "root": str(source), "fixture": False}
    (source / ".nextgen-prebound-root.json").write_bytes(canonical(marker))
    (source / "harness").mkdir()
    (source / "harness/tests").mkdir()
    (source / "harness/tests/README").write_text("existing target parent\n")
    sentinel = tmp_path / "external-sentinel.txt"
    if symlink:
        sentinel.write_text("external sentinel must remain unchanged\n")
        (source / symlink).symlink_to(sentinel)
    git(source, "add", ".nextgen-prebound-root.json", "harness/tests/README")
    if symlink:
        git(source, "add", symlink)
    commit(source, "private prebound root")
    head = git(source, "rev-parse", "HEAD")
    tree = git(source, "rev-parse", "HEAD^{tree}")
    binding = prebind_root(source, program_id=program_id, branch=branch)
    return source, head, tree, binding, program_id, branch


def case_files(tmp_path: Path, provider: LoopbackProvider, *, fallback: bool = False,
               live: bool = False, seconds: float = 30.0, symlink: str = ""):
    source, head, tree, binding, program_id, branch = source_repository(tmp_path, symlink=symlink)
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    for name in ("primary", "fallback"):
        path = keys / (name + ".key")
        path.write_text(MODEL_KEY + "=offline-test-value\n")
        path.chmod(0o600)
    sections = ["[model]", f'base_url = "{provider.url}"', 'model = "mock-primary"',
                f'key_file = "{keys / "primary.key"}"',
                f"timeout = {0.25 if 'timeout' in provider.mode else seconds}", "retry_max = 0",
                "empty_retries = 0", "stream = false"]
    if fallback:
        sections += ["", "[model.fallback]", f'base_url = "{provider.url}"', 'model = "mock-fallback"',
                     f'key_file = "{keys / "fallback.key"}"',
                     f"timeout = {0.25 if 'timeout' in provider.mode else seconds}", "retry_max = 0",
                     "empty_retries = 0", "stream = false"]
    harness = tmp_path / "harness.toml"
    harness.write_text("\n".join(sections) + "\n")
    harness.chmod(0o600)
    composition = {
        "format": "nextgen.provider-composition.v1", "source_repository": str(source),
        "branch": branch, "base_sha": head, "base_tree": tree, "program_id": program_id,
        "task_id": "provider-task", "target": "harness/tests/nextgen_provider_live_example.txt",
        "content": "bounded offline candidate\n", "seconds": seconds,
        "decision_ref": "owner:one-time-live:offline-ack" if live
        else "offline:loopback-mock:" + provider.mode,
    }
    path = tmp_path / "composition.json"
    path.write_bytes(canonical(composition))
    path.chmod(0o600)
    state = tmp_path / "state"
    return {"composition": path, "harness": harness, "state": state, "source": source,
            "head": head, "tree": tree, "binding": binding, "body": composition}


def invoke(case, command: str, *extra: str):
    args = [command, "--composition", str(case["composition"]),
            "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]), *extra]
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = main(args, stdout=stdout, stderr=stderr)
    return rc, stdout.getvalue(), stderr.getvalue(), args


def assert_parent_clean(case):
    assert git(case["source"], "rev-parse", "HEAD") == case["head"]
    assert git(case["source"], "status", "--porcelain") == ""
    assert not (case["source"] / "harness/tests/nextgen_provider_live_example.txt").exists()


def test_validate_and_real_detached_acceptance_with_receipt_hashes(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "validate")
        assert rc == 0, err
        validated = json.loads(out)
        assert validated["provider_calls"] == 0 and not case["state"].exists()
        public_args = ["validate", "--composition", str(case["composition"]),
                       "--harness-config", str(case["harness"]), "--state-dir", str(case["state"])]
        public = subprocess.run([sys.executable, "-m", "sqwidix.nextgen_provider_cli", *public_args],
            cwd=Path(__file__).parents[1], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path),
                "PYTHONPATH": str(Path(__file__).parents[1] / "src"), "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True, text=True, timeout=15, check=False)
        assert public.returncode == 0, public.stderr
        assert json.loads(public.stdout)["provider_calls"] == 0
        assert provider.calls == [] and not case["state"].exists()
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        result = json.loads(out)
        receipt = result["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated", (out, err)
        assert receipt["task_status"] == "reviewed"
        assert receipt["candidate_sha"] != case["head"]
        assert receipt["source_sha"] == case["head"] and receipt["source_tree_sha256"] == case["tree"]
        assert receipt["executor_request_sha256"] and receipt["review_result_sha256"]
        assert len(receipt["route_receipts"]) == 2
        assert {item["view"] for item in receipt["routes"]["reviewers"]} == {"technical", "client"}
        assert all(item["model_identity"] == "mock-primary" for item in receipt["routes"]["reviewers"])
        assert all(item["process_receipt_sha256"] for item in receipt["route_receipts"])
        saved = json.loads(Path(result["receipt_path"]).read_bytes())
        assert saved == receipt
        assert scan_lines(Path(result["receipt_path"]).read_text().splitlines()) == []
        # The candidate SHA is real and the accepted target exists only in detached work.
        with NextGenStore(case["state"]) as store:
            delivery = store.outbox()[0]
            artifact = ReviewArtifact(Path(delivery.payload["candidate_ref"]["artifact_path"])).validated_read()
            assert artifact.candidate.candidate_sha == receipt["candidate_sha"]
            assert (Path(artifact.candidate.candidate_path) / receipt_target()).read_text() == "bounded offline candidate\n"
            assert store.task("provider-task").status is TaskStatus.REVIEWED
        for request in (case["state"] / "composition" / "review").glob("**/request.json"):
            assert "offline-test-value" not in request.read_text()
            assert '"_key"' not in request.read_text()
        assert_parent_clean(case)
        assert provider.calls and all(model in {"mock-primary", "mock-fallback"} for model, _kind in provider.calls)
        assert provider.forbidden == []


def receipt_target() -> str:
    return "harness/tests/nextgen_provider_live_example.txt"


def test_primary_to_fallback_is_observed_in_both_review_children(tmp_path):
    with LoopbackProvider("fallback") as provider:
        case = case_files(tmp_path, provider, fallback=True)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated", (out, err)
        assert {item["model_identity"] for item in receipt["routes"]["reviewers"]} == {"mock-fallback"}
        for item in receipt["routes"]["reviewers"]:
            assert item["fallback_identities"] == [{"provider_identity": "openai-compatible", "model_identity": "mock-fallback"}]
        assert "mock-primary" in {model for model, _kind in provider.calls}
        assert "mock-fallback" in {model for model, _kind in provider.calls}
        assert provider.forbidden == []
        assert_parent_clean(case)


@pytest.mark.parametrize("mode", ["malformed", "extra", "truncate"])
def test_malformed_extra_or_truncated_review_never_accepts(tmp_path, mode):
    with LoopbackProvider(mode) as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert receipt["task_status"] != "reviewed"
        assert receipt["candidate_sha"]  # Sealed failure evidence is not thrown away.
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
        assert_parent_clean(case)


def test_rejected_authentication_is_candidate_free_and_clean(tmp_path):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert not receipt["candidate_sha"] and not receipt["execution_result_sha256"] is None
        assert scan_lines(Path(json.loads(out)["receipt_path"]).read_text().splitlines()) == []
        assert_parent_clean(case)


def test_reviewer_authentication_rejection_is_not_accepted(tmp_path):
    with LoopbackProvider("review-auth") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
        assert_parent_clean(case)


def test_builder_timeout_is_candidate_free_and_reaped(tmp_path):
    with LoopbackProvider("builder-timeout") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert not receipt["candidate_sha"]
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
            assert not store.component_processes("attempt-1") or all(
                not os.path.exists("/proc/" + str(identity.pid) + "/stat")
                for identity in store.component_processes("attempt-1"))
        assert_parent_clean(case)


def test_review_deadline_has_no_second_cycle_or_acceptance(tmp_path):
    with LoopbackProvider("review-timeout") as provider:
        case = case_files(tmp_path, provider, seconds=30.0)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert receipt["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
        assert_parent_clean(case)


def test_durable_stop_owner_kills_real_builder_without_success(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        with NextGenStore(case["state"]) as store:
            runner = trusted_provider_runner(case["binding"], _composition(
                str(case["composition"]), str(case["harness"])), store=store)
            adapter = runner.program_adapter
            original = adapter._spawn

            def cancel_after_registration(component, *args, **kwargs):
                child = original(component, *args, **kwargs)
                if component == "builder":
                    adapter.cancel.request("interrupt", reason="offline-stop-owner")
                return child

            adapter._spawn = cancel_after_registration
            runner.run_bounds(1)
            assert store.task("provider-task").status is not TaskStatus.REVIEWED
            assert not store.outbox()
        assert_parent_clean(case)


def ack_for(case, args):
    composition = _composition(str(case["composition"]), str(case["harness"]))
    return {
        "format": "nextgen.provider-live-ack.v1", "ack_id": "offline-ack",
        "source_repository": composition.source_repository, "branch": composition.branch,
        "base_sha": composition.base_sha, "base_tree": composition.base_tree,
        "target": composition.target,
        "budget": {"seconds": composition.seconds, "steps": 4, "cycles": 1},
        "route_sha256": composition.route_digest, "config_digest": composition.config_digest,
        "one_time": True, "command": args,
    }


def test_live_ack_mismatch_and_replay_never_make_a_provider_call(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider, live=True)
        ack_path = tmp_path / "ack.json"
        # Compute the exact command while the ack still names a wrong tree.
        initial = ["run-once", "--composition", str(case["composition"]),
                   "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]),
                   "--live-ack", str(ack_path)]
        ack = ack_for(case, initial)
        ack["base_tree"] = "0" * 40
        ack_path.write_bytes(canonical(ack))
        ack_path.chmod(0o600)
        rc, out, err, _args = invoke(case, "run-once", "--live-ack", str(ack_path))
        assert rc == 2 and not out and provider.calls == []
        assert "live_ack_mismatch" in err
        assert not case["state"].exists()
        ack = ack_for(case, initial)
        ack_path.write_bytes(canonical(ack))
        markers = case["state"] / "live-acks"
        markers.mkdir(parents=True, mode=0o700)
        case["state"].chmod(0o700)
        markers.chmod(0o700)
        (markers / "offline-ack.json").write_bytes(canonical({"already": "consumed"}))
        (markers / "offline-ack.json").chmod(0o600)
        rc, out, err, _args = invoke(case, "run-once", "--live-ack", str(ack_path))
        assert rc == 2 and not out and provider.calls == []
        assert "live_ack_already_consumed" in err
        assert_parent_clean(case)


def test_second_path_write_is_a_nonpass_before_parent_admission(tmp_path):
    with LoopbackProvider("second-path") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert not receipt["candidate_sha"]
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
        assert_parent_clean(case)


def test_provider_recovery_rebuilds_profiles_and_checks_with_fresh_adapter(tmp_path):
    with LoopbackProvider("fallback") as provider:
        case = case_files(tmp_path, provider, fallback=True)
        composition = _composition(str(case["composition"]), str(case["harness"]))
        with NextGenStore(case["state"]) as store:
            first = trusted_provider_runner(case["binding"], composition, store=store)
            first_adapter = first.program_adapter
            first.start()
            claim = store.claim(first._run)
            store.prepare_execution(claim.lease, {composition.target: None})
            generated = first_adapter.generate(first, claim)
            candidate_sha = generated.candidate.candidate_sha
            first.close()
        calls_after_builder = list(provider.calls)
        assert calls_after_builder == [("mock-primary", "builder"), ("mock-primary", "builder")]
        with NextGenStore(case["state"]) as store:
            resumed = trusted_provider_runner(case["binding"], composition, store=store)
            assert resumed.program_adapter is not first_adapter
            result = resumed.run_bounds(1, resume=True)
            assert result["tasks"][0]["status"] == "reviewed", result
            assert store.outbox()[0].payload["candidate_ref"]["candidate_sha"] == candidate_sha
            task = store.task("provider-task")
            attempt = store.attempts(task.task_id)[-1]
            lease = AttemptLease(task.task_id, attempt.attempt_id, attempt.lease_epoch,
                                 attempt.run_id, attempt.run_epoch, attempt.task_revision)
            saved = [GenerationReview.from_dict(item["record"]) for item in store.program().records(lease)
                     if item["kind"] == "reviewed"]
            assert len(saved) == 1
            spec = resumed.program_adapter.composition_spec(
                task.intent, saved[0].review_spec["request_id"], saved[0].review_spec["parent_correlation_id"],
                case["state"] / "composition" / "review")
            assert [profile.model_identity for profile in spec.profiles] == ["mock-primary", "mock-primary"]
            assert all(profile.fallback_routes[0].model_identity == "mock-fallback" for profile in spec.profiles)
            assert spec.required_checks[0].argv[-2:] == (composition.target, composition.content)
        later = provider.calls[len(calls_after_builder):]
        assert later and {kind for _model, kind in later} == {"review"}
        assert {model for model, _kind in later} == {"mock-primary", "mock-fallback"}
        assert_parent_clean(case)


def test_out_of_scope_delete_is_typed_nonpass(tmp_path):
    with LoopbackProvider("delete") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert json.loads(out)["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert (case["source"] / "README").read_text() == "offline base\n"
        assert_parent_clean(case)


def test_target_symlink_write_preserves_external_sentinel(tmp_path):
    target = "harness/tests/nextgen_provider_live_example.txt"
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider, symlink=target)
        sentinel = (tmp_path / "external-sentinel.txt").read_bytes()
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc in {0, 2}, err
        assert (case["source"] / target).is_symlink()
        assert (tmp_path / "external-sentinel.txt").read_bytes() == sentinel
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
        assert git(case["source"], "rev-parse", "HEAD") == case["head"]
        assert git(case["source"], "status", "--porcelain") == ""


def test_out_of_scope_symlink_write_is_not_admitted(tmp_path):
    with LoopbackProvider("out-ofscope-symlink") as provider:
        case = case_files(tmp_path, provider, symlink="harness/tests/outside-link")
        sentinel = (tmp_path / "external-sentinel.txt").read_bytes()
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert json.loads(out)["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert (case["source"] / "harness/tests/outside-link").is_symlink()
        assert (tmp_path / "external-sentinel.txt").read_bytes() == sentinel
        assert_parent_clean(case)


def test_public_status_and_stop_do_not_start_new_work(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        calls = list(provider.calls)
        rc, status_out, status_err, _args = invoke(case, "status")
        assert rc == 0, status_err
        assert json.loads(status_out)["status"]["initialized"] is True
        rc, stop_out, stop_err, _args = invoke(case, "stop")
        assert rc == 0, stop_err
        stopped = json.loads(stop_out)
        assert stopped["stop_requested"] is True and stopped["provider_calls"] == 0
        assert stopped["cleanup"] in {"confirmed", "unknown"}
        assert provider.calls == calls
        assert_parent_clean(case)


def test_changed_parent_head_is_refused_before_any_provider_call(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        (case["source"] / "alternate-parent.txt").write_text("alternate base\n")
        git(case["source"], "add", "alternate-parent.txt")
        commit(case["source"], "alternate parent")
        assert git(case["source"], "rev-parse", "HEAD") != case["head"]
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 2 and not out and provider.calls == []
        assert "root:marker_changed" in err or "source_base_mismatch" in err
        assert not case["state"].exists()
