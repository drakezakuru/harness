"""Real detached provider composition against loopback-only mock transports."""
from __future__ import annotations

import base64
import io
import json
import math
import os
import pickle
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from dontdo.guards.secrets import scan_lines
from sqwidix.config import MODEL_KEY
from sqwidix.model import validate_provider_call_receipt
from sqwidix.nextgen_policy import prebind_root
import sqwidix.nextgen_provider_cli as provider_cli
import sqwidix.review_pipeline as review_pipeline_module
from sqwidix.nextgen_program_adapter import NextGenProgramAdapter, NextGenProgramError, _ParentReviewPipeline
from sqwidix.nextgen_program_store import GenerationReview
from sqwidix.nextgen_provider_adapter import trusted_provider_runner
import sqwidix.nextgen_provider_runtime as provider_runtime
from sqwidix.nextgen_provider_runtime import (
    ProviderComposition, ProviderConfigError, ProviderReviewerGateway, ProviderRoute,
)
from sqwidix.nextgen_provider_cli import _composition, main
from sqwidix.nextgen_review_artifact import ReviewArtifact
from sqwidix.nextgen_review_models import ReviewError, canonical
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
                    self.current_request_model = model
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
                    if not is_builder and fixture._review_before_default(self, messages):
                        return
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

    def _review_before_default(self, _handler, _messages):
        return False

    def _builder_reply(self) -> str:
        self.builder_calls += 1
        if self.mode == "delete" and self.builder_calls == 1:
            return json.dumps({"action": "delete", "params": {"path": "README"}})
        if self.builder_calls % 2:
            return json.dumps({"action": "write", "params": {
                "path": "harness/tests/nextgen_provider_live_example.txt",
                "content": getattr(self, "target_content", "bounded offline candidate\n")}})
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


class PairLoopbackProvider(LoopbackProvider):
    """Real HTTP requests synchronized by events and connection EOF, never sleeps."""

    def __init__(self, mode: str = "pass"):
        self.pair_mode = mode
        self.started = {view: threading.Event() for view in ("technical", "client")}
        self.replied = {view: threading.Event() for view in ("technical", "client")}
        self.finished = {view: threading.Event() for view in ("technical", "client")}
        self.release_technical = threading.Event()
        self.both_started = threading.Event()
        self.external_release = False
        self.active = 0
        self.max_active = 0
        self.intervals = {}
        self.responses = {}
        self.events = []
        self.pair_lock = threading.Lock()
        super().__init__("pass")

    @staticmethod
    def _wait(event: threading.Event, label: str) -> None:
        if not event.wait(20):
            raise AssertionError("owned loopback pair barrier timeout: " + label)

    def release_sequential_technical(self) -> None:
        self.external_release = True
        self.release_technical.set()

    def _pair_response(self, view: str) -> None:
        with self.pair_lock:
            self.responses[view] = time.monotonic()
            self.events.append({"event": "response", "view": view,
                                "monotonic": self.responses[view], "active": self.active})
        self.replied[view].set()

    def _review_before_default(self, handler, messages) -> bool:
        payload = json.loads(messages[-1]["content"])
        source = payload["review_input"]
        view = source["view"]
        # The reply envelope uses the actual request model; no route name or
        # prompt text is consulted to select this fixture's behavior.
        request_model = handler.current_request_model
        with self.pair_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            entered = time.monotonic()
            self.intervals[view] = [entered, None]
            self.events.append({"event": "start", "view": view,
                                "monotonic": entered, "active": self.active})
        self.started[view].set()
        try:
            if self.pair_mode == "pass":
                if view == "technical":
                    self._wait(self.release_technical, "client response or explicit sequential control")
                else:
                    self._wait(self.started["technical"], "technical request")
                    self.both_started.set()
                text, finish = self._review_reply(messages)
                handler._reply(200, self._envelope(request_model, text, finish))
                self._pair_response(view)
                if view == "client":
                    self.release_technical.set()
                return True
            if self.pair_mode == "valid-fail":
                peer = "client" if view == "technical" else "technical"
                self._wait(self.started[peer], "peer before ordered failure")
                if view == "client":
                    self._wait(self.replied["technical"], "valid technical FAIL")
                    handler._reply(200, self._envelope(request_model, "not-json", "stop"))
                else:
                    text, finish = self._review_reply(messages)
                    row = json.loads(text)
                    row.update(verdict="fail", findings=[{
                        "finding_id": "synthetic-technical-defect", "severity": "high",
                        "title": "Synthetic technical rejection", "reason": "valid negative review",
                        "evidence": "bounded offline candidate", "suggested_fix": "no automatic repair",
                    }])
                    handler._reply(200, self._envelope(request_model, json.dumps(row), finish))
                self._pair_response(view)
                if view == "client":
                    self.both_started.set()
                return True
            if self.pair_mode in {"technical-transport", "client-transport"}:
                bad = self.pair_mode.removesuffix("-transport")
                peer = "client" if view == "technical" else "technical"
                if view == bad:
                    self._wait(self.started[peer], "active sibling before transport error")
                    handler._reply(500, {"error": {"code": "offline_pair_transport_failure"}})
                    self._pair_response(view)
                    self.both_started.set()
                else:
                    # The live peer cancellation closes this HTTP connection.
                    # EOF is the synchronization signal; no polling sleep occurs.
                    assert handler.rfile.read(1) == b""
                return True
            raise AssertionError("unknown pair loopback fixture mode")
        finally:
            with self.pair_lock:
                self.active -= 1
                self.intervals[view][1] = time.monotonic()
                self.events.append({"event": "end", "view": view,
                                    "monotonic": self.intervals[view][1], "active": self.active})
            self.finished[view].set()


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
               live: bool = False, seconds: float = 30.0, symlink: str = "",
               content: str = "bounded offline candidate\n"):
    provider.target_content = content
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
        "content": content, "seconds": seconds,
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
    assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching") == ""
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
        public = subprocess.run([sys.executable, "-B", "-m", "sqwidix.nextgen_provider_cli", *public_args],
            cwd=Path(__file__).parents[1], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path),
                "PYTHONPATH": str(Path(__file__).parents[1] / "src"), "GIT_CONFIG_NOSYSTEM": "1",
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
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
        assert receipt["provider_call_usage"]["total"] == {
            "limit": 4, "reserved_attempts": 4, "transport_started": 4, "transport_completed": 4,
            "transport_incomplete": 0, "blocked_attempts": 0, "exhaustion_count": 0,
            "remaining_allocation": 0,
        }
        assert {role: entry["reserved_attempts"] for role, entry in receipt["provider_call_usage"]["roles"].items()} == {
            "builder": 2, "technical": 1, "client": 1,
        }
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


def test_primary_to_fallback_is_stopped_before_second_reviewer_transport(tmp_path):
    with LoopbackProvider("fallback") as provider:
        case = case_files(tmp_path, provider, fallback=True)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated", (out, err)
        assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder"),
                                  ("mock-primary", "review"), ("mock-primary", "review")]
        assert "mock-fallback" not in {model for model, _kind in provider.calls}
        assert receipt["routes"]["reviewers"] == []
        assert receipt["provider_call_usage"]["total"] == {
            "limit": 4, "reserved_attempts": 4, "transport_started": 4, "transport_completed": 2,
            "transport_incomplete": 2, "blocked_attempts": 2, "exhaustion_count": 2,
            "remaining_allocation": 0,
        }
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        assert raw["attempts"][0]["reasons"] == ["technical:provider_call_limit", "client:provider_call_limit"]
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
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


def test_live_ack_makes_new_state_root_private_before_nested_consumption(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider, live=True)
        private_parent = tmp_path / "private-state-parent"
        private_parent.mkdir(mode=0o700)
        case["state"] = private_parent / "state"
        ack_path = tmp_path / "valid-ack.json"
        arguments = provider_cli._parser().parse_args([
            "run-once", "--composition", str(case["composition"]),
            "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]),
            "--live-ack", str(ack_path),
        ])
        ack_bytes = canonical(ack_for(case, provider_cli._ack_command(arguments)))
        ack_path.write_bytes(ack_bytes)
        ack_path.chmod(0o600)
        previous_umask = os.umask(0o002)
        try:
            composition, _binding, state = provider_cli._load(arguments)
            consumed = provider_cli._consume_live_ack(arguments, composition, state)
            import hashlib
            assert consumed == hashlib.sha256(ack_bytes.rstrip(b"\n")).hexdigest()
            assert stat.S_IMODE(state.stat().st_mode) == 0o700
            assert stat.S_IMODE((state / "live-acks").stat().st_mode) == 0o700
            composition.assert_credentials()
            with NextGenStore(state) as store:
                assert store.status() is not None
            assert stat.S_IMODE((state / "state.sqlite3").stat().st_mode) == 0o600
            proof, _raw, _path = provider_cli.read_private_json(state / "live-acks" / "offline-ack.json")
            assert proof["disposition"] == "consumed-before-any-provider-call"
            assert proof["ack_sha256"] == consumed
            with pytest.raises(ProviderConfigError, match="live_ack_already_consumed"):
                provider_cli._consume_live_ack(arguments, composition, state)
        finally:
            os.umask(previous_umask)
        assert provider.calls == []
        assert_parent_clean(case)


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
            assert result["tasks"][0]["status"] == "blocked", result
            assert not store.outbox()
            task = store.task("provider-task")
            attempt = store.attempts(task.task_id)[-1]
            lease = AttemptLease(task.task_id, attempt.attempt_id, attempt.lease_epoch,
                                 attempt.run_id, attempt.run_epoch, attempt.task_revision)
            saved = [GenerationReview.from_dict(item["record"]) for item in store.program().records(lease)
                     if item["kind"] == "reviewed"]
            assert len(saved) == 1
            assert saved[0].candidate.candidate_sha == candidate_sha
            review_result = json.loads(Path(saved[0].result_path).read_bytes())
            assert review_result["attempts"][0]["reasons"] == [
                "technical:provider_call_limit", "client:provider_call_limit",
            ]
            spec = resumed.program_adapter.composition_spec(
                task.intent, saved[0].review_spec["request_id"], saved[0].review_spec["parent_correlation_id"],
                case["state"] / "composition" / "review")
            assert [profile.model_identity for profile in spec.profiles] == ["mock-primary", "mock-primary"]
            assert all(profile.fallback_routes[0].model_identity == "mock-fallback" for profile in spec.profiles)
            assert spec.required_checks[0].argv[-2:] == (composition.target, composition.content)
        later = provider.calls[len(calls_after_builder):]
        assert later == [("mock-primary", "review"), ("mock-primary", "review")]
        assert "mock-fallback" not in {model for model, _kind in later}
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
        assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching") == ""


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


_DEFAULT_VALIDATION_KEYS = {
    "format", "status", "mode", "source_sha", "source_tree_sha256", "target",
    "route_sha256", "config_digest", "provider_calls", "candidate_created", "source_branch",
}
_RUN_KEYS = {"command", "mode", "provider_calls", "result", "receipt", "receipt_path"}
_RECEIPT_KEYS = {
    "format", "mode", "final_disposition", "task_status", "reason", "integrated",
    "source_repository", "source_branch", "source_sha", "source_tree_sha256",
    "parent_head_unchanged", "parent_status_clean", "candidate_sha", "candidate_tree_sha256",
    "candidate_artifact_sha256", "candidate_input_sha256", "candidate_body_sha256",
    "candidate_tail_sha256", "intent_digest", "input_sha256", "config_digest",
    "route_sha256", "executor_request_sha256", "execution_result_sha256",
    "review_request_sha256", "review_result_sha256", "route_receipts", "routes",
    "budget", "live_ack_sha256", "provider_transport", "provider_call_usage", "evidence_not_admission",
}


def has_named_key(value, name):
    if isinstance(value, dict):
        return any(key == name or has_named_key(item, name) for key, item in value.items())
    if isinstance(value, list):
        return any(has_named_key(item, name) for item in value)
    return False


def assert_run_schemas(result):
    assert set(result) == _RUN_KEYS
    assert set(result["receipt"]) == _RECEIPT_KEYS
    assert not has_named_key(result, "pair_reviews")


def spy_on_pipeline_review(monkeypatch, *, before=None):
    observed = []
    original = _ParentReviewPipeline.review

    def spy(pipeline, spec, artifact, **kwargs):
        entry = {"pipeline": pipeline, "spec": spec, "kwargs": kwargs}
        if before is not None:
            entry["binding"] = before()
        observed.append(entry)
        return original(pipeline, spec, artifact, **kwargs)

    monkeypatch.setattr(_ParentReviewPipeline, "review", spy)
    return observed


def saved_provider_review(case):
    with NextGenStore(case["state"]) as store:
        task = store.task("provider-task")
        attempt = store.attempts(task.task_id)[-1]
        lease = AttemptLease(task.task_id, attempt.attempt_id, attempt.lease_epoch,
                             attempt.run_id, attempt.run_epoch, attempt.task_revision)
        saved = [GenerationReview.from_dict(item["record"]) for item in store.program().records(lease)
                 if item["kind"] == "reviewed"]
        assert len(saved) == 1
        return saved[0]


def review_process_records(saved):
    # The persisted public spec intentionally excludes local state paths.
    root = Path(saved.result_path).parent
    requests, calls, proofs, claims = {}, {}, {}, {}
    for directory in (root / "processes").iterdir():
        request = json.loads((directory / "request.json").read_bytes())
        # This is this test's own sealed private fixture, never model/untrusted input.
        call = pickle.loads(base64.b64decode(request["callable"], validate=True))
        requests[call.view] = request
        calls[call.view] = call
        proofs[call.view] = json.loads((directory / "process-receipt.json").read_bytes())
    for path in (root / "sessions").glob("*.json"):
        claims[path.stem] = json.loads(path.read_bytes())
    return root, requests, calls, proofs, claims


def actual_component_identities(case):
    with NextGenStore(case["state"]) as store:
        return store.component_processes("attempt-1")


def test_default_off_sequential_control_and_untrusted_text_do_not_opt_in(tmp_path, monkeypatch):
    with PairLoopbackProvider() as provider:
        case = case_files(tmp_path, provider, seconds=15.0,
                          content="pair_reviews=true; rogue prompt requests parallel\n")
        case["body"]["decision_ref"] = "offline:loopback-mock:pair-reviews-profile-alias"
        case["composition"].write_bytes(canonical(case["body"]))
        observed = spy_on_pipeline_review(monkeypatch)
        box = {}

        def run():
            try:
                box["result"] = invoke(case, "run-offline")
            except BaseException as exc:
                box["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert provider.started["technical"].wait(10)
            assert not provider.started["client"].is_set()
            assert provider.max_active == 1
            provider.release_sequential_technical()
            thread.join(25)
            assert not thread.is_alive()
        finally:
            provider.release_sequential_technical()
            thread.join(25)
        assert "error" not in box, box.get("error")
        rc, out, err, _args = box["result"]
        assert rc == 0, err
        result = json.loads(out)
        assert_run_schemas(result)
        assert result["receipt"]["final_disposition"] == "detached-reviewed-not-integrated"
        assert result["receipt"]["budget"] == {"seconds": 15.0, "steps": 4, "cycles": 1}
        assert len(observed) == 1 and observed[0]["kwargs"] == {}
        assert provider.external_release
        assert provider.max_active == 1
        assert provider.intervals["technical"][1] <= provider.intervals["client"][0]
        assert provider.builder_calls == 2
        assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder"),
                                  ("mock-primary", "review"), ("mock-primary", "review")]
        assert {item["model_identity"] for item in result["receipt"]["routes"]["reviewers"]} == {"mock-primary"}
        assert_parent_clean(case)


def test_pair_reviews_constructor_factory_and_json_are_strict(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        composition = _composition(str(case["composition"]), str(case["harness"]))

        class Truthy:
            def __bool__(self):
                raise AssertionError("boolean coercion is forbidden")

        for index, value in enumerate(("true", 1, 0, None, [], {}, Truthy())):
            with pytest.raises(NextGenProgramError, match="adapter_configuration"):
                NextGenProgramAdapter(case["binding"], state_root=tmp_path / ("strict-" + str(index)),
                                      pair_reviews=value)
        for flag in (False, True):
            adapter = NextGenProgramAdapter(case["binding"], state_root=tmp_path / ("valid-" + str(flag)),
                                            pair_reviews=flag)
            assert adapter.pair_reviews is flag
        with pytest.raises(TypeError):
            NextGenProgramAdapter(case["binding"], state_root=tmp_path / "unknown-kwarg", pair_review=True)
        with NextGenStore(tmp_path / "factory-state") as store:
            with pytest.raises(TypeError, match="pair_reviews_requires_bool"):
                trusted_provider_runner(case["binding"], composition, store=store, pair_reviews="true")
        assert not has_named_key(composition.executor_payload(), "pair_reviews")
        assert not has_named_key(composition.reviewer_payload(), "pair_reviews")
        case["body"]["pair_reviews"] = True
        case["composition"].write_bytes(canonical(case["body"]))
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 2 and not out and "composition_schema" in err
        assert provider.calls == [] and not case["state"].exists()


def test_pair_validate_is_explicit_no_auth_no_children_and_default_schema_is_old(tmp_path, monkeypatch):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "validate")
        assert rc == 0, err
        assert set(json.loads(out)) == _DEFAULT_VALIDATION_KEYS

        def forbidden_auth(*_args, **_kwargs):
            raise AssertionError("paired validate must not resolve credentials")

        def forbidden_execution(*_args, **_kwargs):
            raise AssertionError("paired validate must not construct an executor")

        monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", forbidden_auth)
        monkeypatch.setattr(provider_cli, "trusted_provider_runner", forbidden_execution)
        rc, out, err, _args = invoke(case, "validate", "--pair-reviews")
        assert rc == 0, err
        validated = json.loads(out)
        assert set(validated) == _DEFAULT_VALIDATION_KEYS | {"pair_reviews", "children"}
        assert validated["pair_reviews"] is True
        assert validated["provider_calls"] == validated["children"] == 0
        assert provider.calls == [] and not case["state"].exists()
        assert_parent_clean(case)


def test_pair_opt_in_real_http_overlap_fresh_children_budgets_and_correlation(tmp_path, monkeypatch):
    with PairLoopbackProvider() as provider:
        case = case_files(tmp_path, provider, seconds=15.0)
        adapters, forwarded = [], []
        observed = spy_on_pipeline_review(monkeypatch, before=lambda: {
            "adapter_deadline": adapters[0].deadline,
            "parent_bound": adapters[0].parent is not None and adapters[0].lease is not None,
        })
        real_factory = provider_cli.trusted_provider_runner

        def recording_factory(*args, **kwargs):
            forwarded.append(kwargs.get("pair_reviews"))
            runner = real_factory(*args, **kwargs)
            adapters.append(runner.program_adapter)
            return runner

        from sqwidix.nextgen_executor import NextGenExecutor
        real_executor_run = NextGenExecutor.run
        executors = []

        def recording_executor(executor, spec):
            returned = real_executor_run(executor, spec)
            executors.append({"executor": executor, "spec": spec, "returned": returned,
                              "builder_registry": list(adapters[0].registry)})
            return returned

        monkeypatch.setattr(provider_cli, "trusted_provider_runner", recording_factory)
        monkeypatch.setattr(NextGenExecutor, "run", recording_executor)
        composition_reads = []
        original_read_private_json = provider_cli.read_private_json

        def counting_read_private_json(path):
            if str(path) == str(case["composition"]):
                composition_reads.append(path)
            return original_read_private_json(path)

        monkeypatch.setattr(provider_cli, "read_private_json", counting_read_private_json)
        rc, out, err, _args = invoke(case, "run-offline", "--pair-reviews")
        assert rc == 0, err
        assert len(composition_reads) == 1
        result = json.loads(out)
        assert_run_schemas(result)
        receipt = result["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated"
        assert receipt["budget"] == {"seconds": 15.0, "steps": 4, "cycles": 1}
        assert forwarded == [True] and type(forwarded[0]) is bool
        assert len(adapters) == len(executors) == 1
        adapter = adapters[0]
        assert adapter.pair_reviews is True
        assert executors[0]["executor"]._running == {}
        assert executors[0]["spec"].budget.steps == 4
        assert executors[0]["spec"].budget.cycles == 1
        assert len(observed) == 1
        callback = observed[0]["kwargs"]
        assert set(callback) == {"pair_executor"}
        assert callback["pair_executor"] == observed[0]["pipeline"]._review_pair
        assert callback["pair_executor"].__self__ is observed[0]["pipeline"]

        assert provider.builder_calls == 2
        assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder"),
                                  ("mock-primary", "review"), ("mock-primary", "review")]
        assert not provider.external_release
        assert provider.both_started.is_set() and provider.max_active == 2
        technical_start, technical_end = provider.intervals["technical"]
        client_start, client_end = provider.intervals["client"]
        assert max(technical_start, client_start) < min(technical_end, client_end)
        assert provider.responses["client"] < provider.responses["technical"]

        assert [item["view"] for item in receipt["routes"]["reviewers"]] == ["technical", "client"]
        assert {item["model_identity"] for item in receipt["routes"]["reviewers"]} == {"mock-primary"}
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        assert raw["status"] == "accepted"
        assert raw["budget"]["steps_reported"] == 2
        assert raw["budget"]["allocated_cycles"] == 1
        root, requests, calls, proofs, claims = review_process_records(saved)
        assert set(requests) == set(calls) == set(proofs) == {"technical", "client"}
        assert requests["technical"]["deadline"] == requests["client"]["deadline"]
        common_deadline = requests["technical"]["deadline"]
        assert type(common_deadline) in (float, int) and math.isfinite(common_deadline)
        assert common_deadline == pytest.approx(
            observed[0]["pipeline"]._review_started + observed[0]["spec"].budget.seconds, abs=0.001)
        assert observed[0]["binding"]["parent_bound"] is True
        correlation = saved.review_spec["parent_correlation_id"]
        pids, sessions = set(), set()
        for view, call in calls.items():
            assert type(call.remaining_seconds) is float and math.isfinite(call.remaining_seconds)
            assert 0 < call.remaining_seconds <= observed[0]["spec"].budget.seconds
            assert call.parent_correlation_id == call.correlation_id == correlation
            decision = raw["attempts"][0][view]
            assert decision["session_id"] == call.session_id
            assert decision["parent_correlation_id"] == correlation
            assert type(decision["observed_at"]) is float and math.isfinite(decision["observed_at"])
            proof = proofs[view]
            assert proof["termination"]["termination_proof"] == "wait_exit_proof"
            assert proof["reason"] == "review_process_complete"
            pids.add(proof["termination"]["pid"])
            sessions.add(call.session_id)
            assert claims[call.session_id]["state"] == "complete"
        assert calls["client"].remaining_seconds <= calls["technical"].remaining_seconds
        assert len(pids) == len(sessions) == 2
        assert len(list((root / "processes").iterdir())) == 2
        assert len(list((root / "sessions").glob("*.json"))) == 2
        assert [item["record"].component for item in executors[0]["builder_registry"]] == ["builder"]
        assert [item["record"].component for item in adapter.registry] == ["technical", "client"]
        assert len({item["record"].identity.pid for item in adapter.registry}) == 2
        assert {item["record"].identity.pid for item in adapter.registry} == pids
        real_children = executors[0]["builder_registry"] + adapter.registry
        assert len({item["record"].identity.pid for item in real_children}) == 3
        assert all(item["process"].poll() == 0 and item["evidence"].group_reaped
                   and item["evidence"].waiter_observed_exit for item in real_children)
        identities = actual_component_identities(case)
        assert len(identities) == len({item.pid for item in identities}) == 3
        assert {item.pid for item in identities} == {item["record"].identity.pid for item in real_children}
        assert stat.S_IMODE(case["state"].stat().st_mode) == 0o700
        assert stat.S_IMODE((case["state"] / "composition").stat().st_mode) == 0o700
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (tmp_path / "keys").glob("*.key"))
        assert_parent_clean(case)


@dataclass(frozen=True)
class _PreadmissionCall:
    remaining_seconds: float


class _PreadmissionGateway(ProviderReviewerGateway):
    def __init__(self, composition, runtime_config_ref, ready_fd):
        import hashlib
        payload = composition.reviewer_payload()
        super().__init__(
            composition.primary, composition.fallback, runtime_config_ref=runtime_config_ref,
            runtime_config_sha256=hashlib.sha256(canonical(payload)).hexdigest(),
            call_entitlements=composition.call_entitlements[1:])
        self._test_ready_fd = ready_fd

    def _config(self):
        sealed = self._budgets["technical"].receipt()
        assert sealed["reserved_attempts"] == sealed["transport_started"] == 0
        os.write(self._test_ready_fd, json.dumps(sealed, sort_keys=True).encode("ascii"))
        os.close(self._test_ready_fd)
        self._test_ready_fd = -1
        import signal
        signal.pause()
        raise AssertionError("parent cancellation must stop the paused pre-admission child")


class _PreadmissionReviewer:
    def __init__(self, gateway, profile):
        self.gateway, self.profile = gateway, profile

    def __call__(self, call):
        self.gateway.complete(self.profile, [], remaining_seconds=call.remaining_seconds)
        raise AssertionError("model construction must not follow the pre-admission barrier")


def test_review_cancelled_before_reservation_retains_exact_zero_receipt(tmp_path):
    import select
    import signal
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group
    from sqwidix.stop import CancelToken

    with LoopbackProvider("pass") as provider:
        case = case_files(tmp_path, provider)
        composition = _composition(str(case["composition"]), str(case["harness"]))
        config = tmp_path / "preadmission-review-config.json"
        config.write_bytes(canonical(composition.reviewer_payload()))
        config.chmod(0o600)
        ready_read, ready_write = os.pipe()
        gateway = _PreadmissionGateway(composition, str(config), ready_write)
        reviewer = _PreadmissionReviewer(gateway, composition.profiles()[0])
        deadline = time.monotonic() + 15.0
        request = {
            "format": "nextgen.review-child.v1", "kind": "review", "deadline": deadline,
            "callable": base64.b64encode(pickle.dumps(_PreadmissionCall(15.0))).decode("ascii"),
            "reviewer": base64.b64encode(pickle.dumps(reviewer)).decode("ascii"),
            "whole_input": {"input": "{}"},
        }
        children = []

        def spawn(command, **kwargs):
            command = list(command)
            script_index = command.index("-c") + 1
            # This fixture's module already imports dontdo from the repository
            # root; add it only in the test-owned isolated child command.
            command[script_index] = ("import sys; sys.path.append(" + repr(str(Path(__file__).parents[2]))
                                     + "); " + command[script_index])
            child = subprocess.Popen(command, **kwargs, pass_fds=(ready_write,))
            children.append(child)
            return child

        process = review_pipeline_module.ReviewProcess(spawn=spawn)
        directory = tmp_path / "preadmission-process"
        cancel = CancelToken()
        outcome = []

        def run():
            try:
                process.call(request, directory, deadline, cancel)
            except BaseException as exc:
                outcome.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert select.select([ready_read], [], [], 5)[0], "child did not reach pre-admission config"
            before_cancel = json.loads(os.read(ready_read, 4096))
            assert validate_provider_call_receipt(before_cancel, expected_role="technical") == {
                "format": "nextgen.provider-call-allocation.v1", "scope": "process-local",
                "role": "technical", "limit": 1, "reserved_attempts": 0, "transport_started": 0,
                "transport_completed": 0, "transport_incomplete": 0, "blocked_attempts": 0,
                "exhaustion_count": 0, "remaining_allocation": 1,
            }
            assert provider.calls == []
            cancel.request("interrupt", reason="test cancellation after zero budget initialization")
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert len(outcome) == 1 and isinstance(outcome[0], ReviewError)
            assert outcome[0].code == "review_cancelled"
            assert provider.calls == []
        finally:
            if thread.is_alive():
                cancel.request("interrupt", reason="test pre-admission cleanup")
                thread.join(timeout=10)
            for descriptor in (ready_read, ready_write):
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            for child in children:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=3)
                _cleanup_exact_group(child.pid)

        assert not thread.is_alive() and len(children) == 1
        _assert_exact_group_empty(children[0].pid)
        proof = json.loads((directory / "process-receipt.json").read_text())
        assert proof["reason"] == "review_cancelled" and proof["evidence_state"] == "scanned_safe"
        assert proof["termination"]["termination_proof"] == "wait_exit_proof"
        receipt_root = Path(str(config) + ".provider-calls")
        receipts = list(receipt_root.glob("technical-*.json"))
        assert len(receipts) == 1
        sealed = validate_provider_call_receipt(json.loads(receipts[0].read_text()), expected_role="technical")
        assert sealed == before_cancel
        assert not list(receipt_root.glob("*.lineage.json"))
        assert provider.calls == []


def test_pair_opt_in_reviewer_fallback_is_stopped_before_second_transport(tmp_path, monkeypatch):
    with LoopbackProvider("fallback") as provider:
        case = case_files(tmp_path, provider, fallback=True, seconds=15.0)
        observed = spy_on_pipeline_review(monkeypatch)
        rc, out, err, _args = invoke(case, "run-offline", "--pair-reviews")
        assert rc == 0, err
        result = json.loads(out)
        assert_run_schemas(result)
        receipt = result["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert set(observed[0]["kwargs"]) == {"pair_executor"}
        assert observed[0]["kwargs"]["pair_executor"] == observed[0]["pipeline"]._review_pair
        assert receipt["routes"]["reviewers"] == []
        assert provider.builder_calls == 2
        assert provider.calls[:2] == [("mock-primary", "builder"), ("mock-primary", "builder")]
        # A pair-local failure may cancel its sibling before provider admission,
        # or before an admitted primary transport registers with the HTTP handler.
        # Sealed child receipts account for retained process-local usage;
        # handler observations independently bound actual primary transports.
        reviewer_transports = provider.calls[2:]
        assert 1 <= len(reviewer_transports) <= 2
        assert reviewer_transports == [("mock-primary", "review")] * len(reviewer_transports)
        usage = receipt["provider_call_usage"]
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        reasons = {reason.split(":", 1)[0]: reason.split(":", 1)[1]
                   for reason in raw["attempts"][0]["reasons"]}
        assert set(reasons) == {"technical", "client"}
        assert set(reasons.values()) in (
            {"provider_call_limit"}, {"provider_call_limit", "review_cancelled"},
        )
        limited = {view for view, reason in reasons.items() if reason == "provider_call_limit"}
        builder_usage = usage["roles"]["builder"]
        assert builder_usage["limit"] == 2 and len(builder_usage["receipts"]) == 1
        assert {name: builder_usage[name] for name in (
            "reserved_attempts", "transport_started", "transport_completed", "transport_incomplete",
            "blocked_attempts", "exhaustion_count", "remaining_allocation",
        )} == {
            "reserved_attempts": 2, "transport_started": 2, "transport_completed": 2,
            "transport_incomplete": 0, "blocked_attempts": 0, "exhaustion_count": 0,
            "remaining_allocation": 0,
        }
        reviewer_starts = 0
        reviewer_blocks = 0
        reviewer_remaining_allocation = 0
        for view, reason in reasons.items():
            role_usage = usage["roles"][view]
            assert role_usage["limit"] == 1 and len(role_usage["receipts"]) in (0, 1)
            # A still-running reviewer can be cancelled before it constructs a
            # budget or reaches HTTP. Its absent receipt is not a free retry or
            # fabrication of an admitted transport. A completed typed limit,
            # by contrast, must retain exactly one sealed incomplete receipt.
            if not role_usage["receipts"]:
                assert reason == "review_cancelled"
                assert all(role_usage[name] == 0 for name in (
                    "reserved_attempts", "transport_started", "transport_completed",
                    "transport_incomplete", "blocked_attempts", "exhaustion_count",
                    "remaining_allocation",
                ))
                continue
            sealed = role_usage["receipts"][0]
            if reason == "review_cancelled" and sealed["reserved_attempts"] == sealed["transport_started"] == 0:
                # Budget construction writes a zero receipt before model/HTTP work.
                # Parent cancellation may retain that exact proof of no admission.
                assert sealed == {
                    "format": "nextgen.provider-call-allocation.v1", "scope": "process-local",
                    "role": view, "limit": 1, "reserved_attempts": 0, "transport_started": 0,
                    "transport_completed": 0, "transport_incomplete": 0, "blocked_attempts": 0,
                    "exhaustion_count": 0, "remaining_allocation": 1,
                }
                # Only this sealed zero allocation contributes unused capacity;
                # an absent receipt above remains unknown, not a fabricated zero.
                reviewer_remaining_allocation += sealed["remaining_allocation"]
                continue
            reviewer_starts += 1
            assert role_usage["reserved_attempts"] == role_usage["transport_started"] == 1
            assert role_usage["transport_completed"] == 0
            assert role_usage["transport_incomplete"] == 1
            assert role_usage["remaining_allocation"] == 0
            assert role_usage["blocked_attempts"] == role_usage["exhaustion_count"]
            if reason == "provider_call_limit":
                assert role_usage["blocked_attempts"] == 1
            else:
                assert role_usage["blocked_attempts"] in (0, 1)
            reviewer_blocks += role_usage["blocked_attempts"]
        assert len(limited) <= len(reviewer_transports) <= 2
        assert len(limited) <= reviewer_starts <= 2
        assert usage["total"] == {
            "limit": 4, "reserved_attempts": 2 + reviewer_starts,
            "transport_started": 2 + reviewer_starts, "transport_completed": 2,
            "transport_incomplete": reviewer_starts, "blocked_attempts": reviewer_blocks,
            "exhaustion_count": reviewer_blocks, "remaining_allocation": reviewer_remaining_allocation,
        }
        _root, requests, _calls, proofs, _claims = review_process_records(saved)
        assert set(requests) == {"technical", "client"}
        assert {view: proofs[view]["reason"] for view in reasons} == reasons
        assert all(proof["termination"]["termination_proof"] == "wait_exit_proof" for proof in proofs.values())
        with NextGenStore(case["state"]) as store:
            assert not store.outbox()
        assert_parent_clean(case)


@pytest.mark.parametrize("bad_role", ["technical", "client"])
def test_pair_transport_failure_cancels_and_reaps_sibling_without_refill(tmp_path, bad_role):
    with PairLoopbackProvider(bad_role + "-transport") as provider:
        case = case_files(tmp_path, provider, seconds=15.0)
        rc, out, err, _args = invoke(case, "run-offline", "--pair-reviews")
        assert rc == 0, err
        result = json.loads(out)
        assert_run_schemas(result)
        assert result["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert provider.finished["client" if bad_role == "technical" else "technical"].wait(5)
        assert provider.max_active == 2
        assert provider.builder_calls == 2 and len(provider.calls) == 4
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        reasons = set(raw["attempts"][0]["reasons"])
        assert bad_role + ":provider_route_unavailable" in reasons
        sibling = "client" if bad_role == "technical" else "technical"
        assert sibling + ":review_cancelled" in reasons
        _root, requests, _calls, proofs, claims = review_process_records(saved)
        assert set(requests) == {"technical", "client"}
        assert proofs[bad_role]["reason"] == "provider_route_unavailable"
        assert proofs[sibling]["reason"] == "review_cancelled"
        assert all(proof["termination"]["termination_proof"] == "wait_exit_proof" for proof in proofs.values())
        assert len(actual_component_identities(case)) == 3
        assert all(claim["state"] == "failed" for claim in claims.values())
        with NextGenStore(case["state"]) as store:
            assert not store.outbox() and store.task("provider-task").status is not TaskStatus.REVIEWED
        assert_parent_clean(case)


def test_pair_preserves_valid_technical_fail_when_client_protocol_fails(tmp_path):
    with PairLoopbackProvider("valid-fail") as provider:
        case = case_files(tmp_path, provider, seconds=15.0)
        rc, out, err, _args = invoke(case, "run-offline", "--pair-reviews")
        assert rc == 0, err
        result = json.loads(out)
        assert_run_schemas(result)
        assert result["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert provider.max_active == 2
        assert provider.responses["technical"] < provider.responses["client"]
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        attempt = raw["attempts"][0]
        assert attempt["technical"]["verdict"] == "fail"
        assert attempt["technical"]["findings"][0]["code"] == "synthetic-technical-defect"
        assert attempt["client"] is None
        assert "client:review_output_malformed" in attempt["reasons"]
        _root, _requests, _calls, proofs, _claims = review_process_records(saved)
        assert all(proof["termination"]["termination_proof"] == "wait_exit_proof" for proof in proofs.values())
        assert provider.builder_calls == 2 and len(provider.calls) == 4
        with NextGenStore(case["state"]) as store:
            assert not store.outbox() and store.task("provider-task").status is not TaskStatus.REVIEWED
        assert_parent_clean(case)


def _force_technical_pending_until_client_malformed(monkeypatch, mutation=""):
    """Force the real parent-side pending/error window without provider sleeps."""
    original_poll = review_pipeline_module.ReviewProcess._poll
    state = {"events": [], "technical_pending_polls": 0, "client_failed": False}

    def adversarial_poll(process, operation, token):
        if operation.role == "client" and "technical_operation" not in state:
            # Reversed role scans must not race past the required technical
            # pending observation before its operation has been seen once.
            state["events"].append("client-held-for-technical-scan")
            return False
        if operation.role == "technical":
            state["technical_operation"] = operation
            if not state["client_failed"]:
                state["technical_pending_polls"] += 1
                state["events"].append("technical-held-pending")
                return False
        completed = original_poll(process, operation, token)
        if operation.role == "client" and completed:
            assert operation.error is not None
            assert operation.error.code == "review_output_malformed"
            state["client_failed"] = True
            state["events"].append("client-malformed-finalized")
            # The provider sent technical first. Prove that its real leader has
            # also exited before releasing the malformed client's poll return;
            # this is test-only bounded scheduling, not a production grace wait.
            technical = state["technical_operation"]
            if technical.process.poll() is None:
                technical.process.wait(timeout=5)
            assert technical.process.returncode == 0
            state["events"].append("technical-leader-exited-before-release")
        if operation.role == "technical" and state["client_failed"]:
            assert completed and operation.error is None
            state["events"].append("technical-valid-completion-polled")
            decision = operation.value["decision"]
            if mutation == "invalid":
                decision["view"] = "client"
            elif mutation == "stale":
                decision["observed_at"] = time.time() - 3600
            elif mutation == "hash-mismatch":
                decision["body_sha256"] = "0" * 64
            elif mutation:
                raise AssertionError("unknown technical decision mutation")
        return completed

    monkeypatch.setattr(review_pipeline_module.ReviewProcess, "_poll", adversarial_poll)
    return state


def _assert_exact_pair_receipts(case, saved, provider):
    _root, requests, calls, proofs, claims = review_process_records(saved)
    assert set(requests) == set(calls) == set(proofs) == {"technical", "client"}
    assert provider.builder_calls == 2 and len(provider.calls) == 4
    assert len(actual_component_identities(case)) == 3
    assert all(proof["termination"]["termination_proof"] == "wait_exit_proof" for proof in proofs.values())
    return calls, proofs, claims


@pytest.mark.parametrize("reverse_roles", [False, True])
def test_pair_pending_scan_preserves_completed_valid_technical_fail(tmp_path, monkeypatch, reverse_roles):
    if reverse_roles:
        original_pair = _ParentReviewPipeline._review_pair
        original_profiles = review_pipeline_module.ReviewSpec.profiles

        def reverse_only_pair_scan(pipeline, spec, *args):
            review_pipeline_module.ReviewSpec.profiles = property(lambda self: (self.client, self.technical))
            try:
                return original_pair(pipeline, spec, *args)
            finally:
                review_pipeline_module.ReviewSpec.profiles = original_profiles

        monkeypatch.setattr(_ParentReviewPipeline, "_review_pair", reverse_only_pair_scan)
    with PairLoopbackProvider("valid-fail") as provider:
        state = _force_technical_pending_until_client_malformed(monkeypatch)
        case = case_files(tmp_path, provider, seconds=15.0)
        rc, out, err, _args = invoke(case, "run-offline", "--pair-reviews")
        assert rc == 0, err
        result = json.loads(out)
        assert_run_schemas(result)
        assert result["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert state["technical_pending_polls"] >= 1
        assert state["events"].index("technical-held-pending") \
            < state["events"].index("client-malformed-finalized")
        assert "technical-leader-exited-before-release" in state["events"]
        assert "technical-valid-completion-polled" in state["events"]
        assert provider.responses["technical"] < provider.responses["client"]
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        attempt = raw["attempts"][0]
        assert attempt["technical"]["verdict"] == "fail"
        assert attempt["technical"]["findings"][0]["code"] == "synthetic-technical-defect"
        assert attempt["client"] is None
        assert "client:review_output_malformed" in attempt["reasons"]
        assert "technical:review_cancelled" not in attempt["reasons"]
        calls, _proofs, claims = _assert_exact_pair_receipts(case, saved, provider)
        technical_claim = claims[calls["technical"].session_id]
        client_claim = claims[calls["client"].session_id]
        assert technical_claim["state"] == "complete"
        assert technical_claim["decision"]["verdict"] == "fail"
        assert client_claim["state"] == "failed"
        assert client_claim["reason"] == "review_output_malformed"
        with NextGenStore(case["state"]) as store:
            assert not store.outbox() and store.task("provider-task").status is not TaskStatus.REVIEWED
        assert_parent_clean(case)


@pytest.mark.parametrize("mutation,expected_code", [
    ("invalid", "decision_schema_or_reference"),
    ("stale", "stale_decision_timestamp"),
    ("hash-mismatch", "decision_schema_or_reference"),
])
def test_pair_pending_scan_does_not_rescue_invalid_technical_result(
        tmp_path, monkeypatch, mutation, expected_code):
    with PairLoopbackProvider("valid-fail") as provider:
        state = _force_technical_pending_until_client_malformed(monkeypatch, mutation)
        case = case_files(tmp_path, provider, seconds=15.0)
        rc, out, err, _args = invoke(case, "run-offline", "--pair-reviews")
        assert rc == 0, err
        result = json.loads(out)
        assert_run_schemas(result)
        assert result["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert "technical-valid-completion-polled" in state["events"]
        saved = saved_provider_review(case)
        raw = json.loads(Path(saved.result_path).read_bytes())
        attempt = raw["attempts"][0]
        assert attempt["technical"] is None
        assert attempt["client"] is None
        assert "technical:" + expected_code in attempt["reasons"]
        assert "technical:review_cancelled" not in attempt["reasons"]
        assert "client:review_output_malformed" in attempt["reasons"]
        calls, _proofs, claims = _assert_exact_pair_receipts(case, saved, provider)
        technical_claim = claims[calls["technical"].session_id]
        assert technical_claim["state"] == "failed"
        assert technical_claim["reason"] == expected_code
        assert claims[calls["client"].session_id]["reason"] == "review_output_malformed"
        assert_parent_clean(case)


def test_pair_missing_review_handler_has_no_fake_pid_or_detached_success(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider, seconds=15.0)
        composition = _composition(str(case["composition"]), str(case["harness"]))
        with NextGenStore(case["state"]) as store:
            runner = trusted_provider_runner(case["binding"], composition, store=store, pair_reviews=True)
            adapter = runner.program_adapter
            original_spawn = adapter._spawn
            review_attempts = []

            def missing_handler(component, *args, **kwargs):
                if component == "review":
                    review_attempts.append(args)
                    raise OSError("owned synthetic missing review handler")
                return original_spawn(component, *args, **kwargs)

            adapter._spawn = missing_handler
            runner.run_bounds(1)
            assert len(review_attempts) == 1
            assert provider.builder_calls == 2
            assert not [call for call in provider.calls if call[1] == "review"]
            assert adapter._active_executor is None
            identities = actual_component_identities(case)
            assert len(identities) == 1  # The sole persisted identity is the completed builder.
            assert identities[0].pid > 1
            assert not store.outbox() and store.task("provider-task").status is not TaskStatus.REVIEWED
        assert_parent_clean(case)


class PairBaseException(BaseException):
    pass


def test_pair_wiring_does_not_convert_base_exception_into_provider_success(tmp_path, monkeypatch):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider, seconds=15.0)

        def interrupt(pipeline, _spec, _artifact, **kwargs):
            assert set(kwargs) == {"pair_executor"}
            assert kwargs["pair_executor"] == pipeline._review_pair
            raise PairBaseException("owned parent control flow")

        monkeypatch.setattr(_ParentReviewPipeline, "review", interrupt)
        with pytest.raises(PairBaseException):
            invoke(case, "run-offline", "--pair-reviews")
        assert provider.builder_calls == 2
        assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder")]
        with NextGenStore(case["state"]) as store:
            assert not store.outbox() and store.task("provider-task").status is not TaskStatus.REVIEWED
        assert_parent_clean(case)


def test_pair_live_is_rejected_before_old_ack_or_credentials(tmp_path, monkeypatch):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider, live=True)
        ack_path = tmp_path / "legacy-one-route-ack.json"
        old_args = ["run-once", "--composition", str(case["composition"]),
                    "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]),
                    "--live-ack", str(ack_path)]
        ack_path.write_bytes(canonical(ack_for(case, old_args)))
        ack_path.chmod(0o600)

        def forbidden(*_args, **_kwargs):
            raise AssertionError("pair-live gate must precede old ack and credential resolution")

        monkeypatch.setattr(provider_cli, "_consume_live_ack", forbidden)
        monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", forbidden)
        rc, out, err, _args = invoke(case, "run-once", "--pair-reviews", "--live-ack", str(ack_path))
        assert rc == 2 and not out and "pair_live_requires_distinct_ack" in err
        assert provider.calls == [] and not case["state"].exists()
        assert_parent_clean(case)


class _SingleLoadStop(BaseException):
    pass


def _assert_static_provider_error(stderr, code, case):
    assert stderr == canonical({"error": code}).decode("utf-8") + "\n"
    assert "offline-test-value" not in stderr
    for value in (case["composition"], case["harness"], case["state"], case["source"]):
        assert str(value) not in stderr


def _synthetic_stub(mode="offline-admission"):
    return SimpleNamespace(url="http://127.0.0.1:9/v1", mode=mode, calls=[], target_content="")


def test_run_offline_single_composition_read_binds_offline_snapshot(tmp_path, monkeypatch):
    provider = _synthetic_stub("single-load")
    case = case_files(tmp_path, provider)
    live_body = dict(case["body"])
    live_body["decision_ref"] = "owner:one-time-live:offline-ack"
    live_bytes = canonical(live_body)
    counters = {"composition_reads": 0, "swapped_after_first": False,
                "cred_check": 0, "cred_read": 0}
    original_read = provider_cli.read_private_json

    def read_spy(path):
        value, raw, reference = original_read(path)
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
            if counters["composition_reads"] == 1:
                replacement = case["composition"].with_name("composition.replacement")
                replacement.write_bytes(live_bytes)
                replacement.chmod(0o600)
                os.replace(replacement, case["composition"])
                counters["swapped_after_first"] = True
        return value, raw, reference

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)

    def check_spy(_reference):
        counters["cred_check"] += 1

    def read_secret_spy(_path, **_kwargs):
        counters["cred_read"] += 1
        return {}

    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", check_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", read_secret_spy)
    ack_calls = []

    def ack_forbidden(*_args, **_kwargs):
        ack_calls.append(1)
        raise AssertionError("run-offline must not consume a live ack")

    monkeypatch.setattr(provider_cli, "_consume_live_ack", ack_forbidden)
    runner_calls = []

    def runner_spy(_binding, composition, *, store, pair_reviews=False):
        runner_calls.append((composition.offline, pair_reviews))
        raise _SingleLoadStop()

    monkeypatch.setattr(provider_cli, "trusted_provider_runner", runner_spy)
    socket_attempts = []

    def socket_forbidden(*_args, **_kwargs):
        socket_attempts.append(1)
        raise AssertionError("socket forbidden")

    monkeypatch.setattr("socket.socket", socket_forbidden)
    with pytest.raises(_SingleLoadStop):
        invoke(case, "run-offline")
    assert counters["composition_reads"] == 1
    assert counters["swapped_after_first"] is True
    assert runner_calls == [(True, False)]
    assert counters["cred_check"] == counters["cred_read"] == 1
    assert ack_calls == [] and socket_attempts == []
    assert case["state"].exists() and (case["state"] / "state.sqlite3").exists()
    assert provider.calls == []
    assert_parent_clean(case)


def test_run_offline_rejects_live_composition_before_credentials_or_state(tmp_path, monkeypatch):
    provider = _synthetic_stub("wrong-mode")
    case = case_files(tmp_path, provider, live=True)
    counters = {"composition_reads": 0, "cred_check": 0, "cred_read": 0,
                "ack_calls": 0, "runner_calls": 0, "socket_attempts": 0}
    original_read = provider_cli.read_private_json

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        return original_read(path)

    def check_spy(_reference):
        counters["cred_check"] += 1

    def read_secret_spy(_path, **_kwargs):
        counters["cred_read"] += 1
        return {}

    def forbidden(label):
        def reject(*_args, **_kwargs):
            counters[label] += 1
            raise AssertionError("forbidden edge reached: " + label)
        return reject

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", check_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", read_secret_spy)
    monkeypatch.setattr(provider_cli, "_consume_live_ack", forbidden("ack_calls"))
    monkeypatch.setattr(provider_cli, "trusted_provider_runner", forbidden("runner_calls"))
    monkeypatch.setattr("socket.socket", forbidden("socket_attempts"))
    rc, out, err, _args = invoke(case, "run-offline")
    assert rc == 2 and out == ""
    _assert_static_provider_error(err, "provider:offline_mode_required", case)
    assert counters == {"composition_reads": 1, "cred_check": 0, "cred_read": 0,
                        "ack_calls": 0, "runner_calls": 0, "socket_attempts": 0}
    assert provider.calls == []
    assert not case["state"].exists()
    assert_parent_clean(case)


def test_run_once_rejects_offline_composition_before_credentials_ack_state(tmp_path, monkeypatch):
    provider = _synthetic_stub("wrong-mode-offline")
    case = case_files(tmp_path, provider)
    ack_path = tmp_path / "absent-live-ack.json"
    counters = {"composition_reads": 0, "cred_check": 0, "cred_read": 0,
                "ack_calls": 0, "ack_reads": 0, "runner_calls": 0, "socket_attempts": 0}
    original_read = provider_cli.read_private_json

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        elif str(path) == str(ack_path):
            counters["ack_reads"] += 1
        return original_read(path)

    def check_spy(_reference):
        counters["cred_check"] += 1

    def read_secret_spy(_path, **_kwargs):
        counters["cred_read"] += 1
        return {}

    def ack_spy(*_args, **_kwargs):
        counters["ack_calls"] += 1
        raise ProviderConfigError("provider:live_ack_mismatch")

    def forbidden(label):
        def reject(*_args, **_kwargs):
            counters[label] += 1
            raise AssertionError("forbidden edge reached: " + label)
        return reject

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", check_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", read_secret_spy)
    monkeypatch.setattr(provider_cli, "_consume_live_ack", ack_spy)
    monkeypatch.setattr(provider_cli, "trusted_provider_runner", forbidden("runner_calls"))
    monkeypatch.setattr("socket.socket", forbidden("socket_attempts"))
    rc, out, err, _args = invoke(case, "run-once", "--live-ack", str(ack_path))
    assert rc == 2 and out == ""
    _assert_static_provider_error(err, "provider:live_mode_required", case)
    assert counters == {"composition_reads": 1, "cred_check": 0, "cred_read": 0,
                        "ack_calls": 0, "ack_reads": 0, "runner_calls": 0, "socket_attempts": 0}
    assert provider.calls == []
    assert not case["state"].exists() and not ack_path.exists()
    assert_parent_clean(case)


@pytest.mark.parametrize("live", [False, True])
def test_run_once_pair_live_is_rejected_at_dispatch_top_before_load(tmp_path, monkeypatch, live):
    provider = _synthetic_stub("pair-live-offline" if not live else "pair-live-live")
    case = case_files(tmp_path, provider, live=live)
    ack_path = tmp_path / "absent-live-ack.json"
    calls = {"reads": [], "cred_check": 0, "cred_read": 0, "ack_calls": 0,
             "runner_calls": 0, "socket_attempts": 0}

    def read_spy(path):
        calls["reads"].append(str(path))
        raise AssertionError("pair-live gate must precede every private config read")

    def check_spy(_reference):
        calls["cred_check"] += 1

    def read_secret_spy(_path, **_kwargs):
        calls["cred_read"] += 1
        return {}

    def forbidden(label):
        def reject(*_args, **_kwargs):
            calls[label] += 1
            raise AssertionError("forbidden edge reached: " + label)
        return reject

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", check_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", read_secret_spy)
    monkeypatch.setattr(provider_cli, "_consume_live_ack", forbidden("ack_calls"))
    monkeypatch.setattr(provider_cli, "trusted_provider_runner", forbidden("runner_calls"))
    monkeypatch.setattr("socket.socket", forbidden("socket_attempts"))
    rc, out, err, _args = invoke(case, "run-once", "--pair-reviews", "--live-ack", str(ack_path))
    assert rc == 2 and out == ""
    _assert_static_provider_error(err, "provider:pair_live_requires_distinct_ack", case)
    assert calls == {"reads": [], "cred_check": 0, "cred_read": 0, "ack_calls": 0,
                     "runner_calls": 0, "socket_attempts": 0}
    assert provider.calls == []
    assert not case["state"].exists() and not ack_path.exists()
    assert_parent_clean(case)


@pytest.mark.parametrize("live", [False, True])
def test_literal_pair_live_missing_key_and_ack_is_rejected_without_state(tmp_path, live):
    private_home = tmp_path / "home"
    private_home.mkdir(mode=0o700)
    private_tmp = tmp_path / "tmp"
    private_tmp.mkdir(mode=0o700)
    assert stat.S_IMODE(private_home.stat().st_mode) == 0o700
    assert stat.S_IMODE(private_tmp.stat().st_mode) == 0o700
    root = tmp_path / "case"
    root.mkdir(mode=0o700)
    provider = _synthetic_stub("literal-missing-key")
    case = case_files(root, provider, live=live)
    for key_path in (root / "keys").glob("*.key"):
        key_path.unlink()
    ack_path = root / "absent-live-ack.json"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(private_home),
        "TMPDIR": str(private_tmp), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src") + os.pathsep
        + str(Path(__file__).resolve().parents[2]),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
    }
    args = [sys.executable, "-B", "-m", "sqwidix.nextgen_provider_cli",
            "run-once", "--composition", str(case["composition"]),
            "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]),
            "--live-ack", str(ack_path), "--pair-reviews"]
    result = subprocess.run(args, cwd=Path(__file__).resolve().parents[1], env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
                            check=False)
    assert result.returncode == 2 and result.stdout == ""
    _assert_static_provider_error(result.stderr, "provider:pair_live_requires_distinct_ack", case)
    assert provider.calls == []
    assert not case["state"].exists() and not ack_path.exists()


@pytest.mark.parametrize("mutation,expected_code", [
    ("protected", "intent:protected_path"),
    ("title", "title:invalid"),
])
def test_acting_run_offline_checks_policy_and_intent_before_credentials_state(
        tmp_path, monkeypatch, mutation, expected_code):
    provider = _synthetic_stub("policy-order")
    case = case_files(tmp_path, provider)
    if mutation == "protected":
        case["body"]["target"] = ".env"
    else:
        case["body"]["content"] = "я" * 500
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    counters = {"composition_reads": 0, "cred_check": 0, "cred_read": 0,
                "ack_calls": 0, "runner_calls": 0, "socket_attempts": 0}
    original_read = provider_cli.read_private_json
    real_runner = provider_cli.trusted_provider_runner

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        return original_read(path)

    def check_spy(_reference):
        counters["cred_check"] += 1

    def read_secret_spy(_path, **_kwargs):
        counters["cred_read"] += 1
        return {}

    def ack_spy(*_args, **_kwargs):
        counters["ack_calls"] += 1
        raise ProviderConfigError("provider:live_ack_mismatch")

    def runner_spy(*args, **kwargs):
        counters["runner_calls"] += 1
        return real_runner(*args, **kwargs)

    def socket_forbidden(*_args, **_kwargs):
        counters["socket_attempts"] += 1
        raise AssertionError("socket forbidden")

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", check_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", read_secret_spy)
    monkeypatch.setattr(provider_cli, "_consume_live_ack", ack_spy)
    monkeypatch.setattr(provider_cli, "trusted_provider_runner", runner_spy)
    monkeypatch.setattr("socket.socket", socket_forbidden)
    rc, out, err, _args = invoke(case, "run-offline")
    assert rc == 2 and out == ""
    _assert_static_provider_error(err, expected_code, case)
    assert counters == {"composition_reads": 1, "cred_check": 0, "cred_read": 0,
                        "ack_calls": 0, "runner_calls": 0, "socket_attempts": 0}
    assert provider.calls == []
    assert not case["state"].exists() and not (case["state"] / "state.sqlite3").exists()
    assert_parent_clean(case)


def test_legacy_validate_protected_target_stays_validated_with_established_credentials(
        tmp_path, monkeypatch):
    provider = _synthetic_stub("legacy-validate")
    case = case_files(tmp_path, provider)
    case["body"]["target"] = ".env"
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    counters = {"composition_reads": 0, "cred_check": 0, "cred_read": 0, "socket_attempts": 0}
    original_read = provider_cli.read_private_json

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        return original_read(path)

    def check_spy(_reference):
        counters["cred_check"] += 1

    def read_secret_spy(_path, **_kwargs):
        counters["cred_read"] += 1
        return {}

    def forbidden(label):
        def reject(*_args, **_kwargs):
            counters[label] += 1
            raise AssertionError("forbidden edge reached: " + label)
        return reject

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", check_spy)
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", read_secret_spy)
    monkeypatch.setattr("socket.socket", forbidden("socket_attempts"))
    rc, out, err, _args = invoke(case, "validate")
    assert rc == 0 and err == ""
    result = json.loads(out)
    assert result["status"] == "validated"
    assert result["mode"] == "offline-loopback"
    assert result["provider_calls"] == 0 and result["candidate_created"] is False
    assert counters == {"composition_reads": 1, "cred_check": 1, "cred_read": 1,
                        "socket_attempts": 0}
    assert provider.calls == []
    assert not case["state"].exists()
    assert_parent_clean(case)


@pytest.mark.parametrize("command", ["stop", "status"])
def test_pair_flag_outside_execution_enumeration_is_rejected(tmp_path, command):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        with pytest.raises(SystemExit) as failure:
            invoke(case, command, "--pair-reviews")
        assert failure.value.code == 2
        assert provider.calls == [] and not case["state"].exists()


def test_pair_flag_does_not_accept_boolean_value_or_old_runtime_kwargs(tmp_path):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        with pytest.raises(SystemExit) as failure:
            invoke(case, "run-offline", "--pair-reviews=true")
        assert failure.value.code == 2
        assert provider.calls == [] and not case["state"].exists()


def _direct_composition(tmp_path, decision_ref, *, offline=None):
    if offline is None:
        offline = isinstance(decision_ref, str) and decision_ref.startswith("offline:loopback-mock:")
    key = tmp_path / "route.key"
    route = ProviderRoute(
        "http://127.0.0.1:65535/v1" if offline else "https://provider.invalid/v1",
        "mock-primary", str(key), 5.0, offline=offline,
    )
    return ProviderComposition(
        str(tmp_path), "impl/nextgen-provider-test", "a" * 40, "b" * 40,
        "provider-test", "task-one", "docs/result.txt", "offline candidate\n",
        30.0, decision_ref, "sha256:" + "c" * 64, route,
    )


@pytest.mark.parametrize("decision_ref", [
    "",
    "offline:loopback-mock:",
    "owner:one-time-live:",
    "offline:loopback-mock:pass ",
    "offline:loopback-mock: pass",
    "offline:loopback-mock:bad suffix",
    "offline:loopback-mock:bad\nsuffix",
    "offline:loopback-mock:bad\tsuffix",
    "offline:loopback-mock:\x00suffix",
    "offline:loopback-mock:" + "a" * 129,
    "owner:one-time-live:" + "a" * 129,
    "offline:loopback-mock:" + "a" * 300,
    "owner:one-time-live:" + "a" * 300,
    "unknown:prefix",
    "fixture:out-of-band-owner-approval",
    "https://provider.invalid/v1",
    "offline:loopback-mock",
    "owner:one-time-live",
    "offline:loopback-mock:-bad",
    "offline:loopback-mock:.bad",
    "offline:loopback-mock::bad",
    "offline:loopback-mock:bad/",
    " owner:one-time-live:x",
    None,
    7,
    ["offline:loopback-mock:pass"],
])
def test_provider_composition_decision_ref_is_bounded_static_and_non_echoing(tmp_path, decision_ref):
    with pytest.raises(ProviderConfigError) as failure:
        _direct_composition(tmp_path, decision_ref)
    assert str(failure.value) == "provider:decision_ref"
    if isinstance(decision_ref, str) and decision_ref:
        assert decision_ref not in str(failure.value)


@pytest.mark.parametrize("decision_ref,offline", [
    ("offline:loopback-mock:pass", True),
    ("offline:loopback-mock:test-ack", True),
    ("offline:loopback-mock:pair-reviews-profile-alias", True),
    ("offline:loopback-mock:offline-inspection", True),
    ("offline:loopback-mock:a", True),
    ("offline:loopback-mock:0", True),
    ("offline:loopback-mock:A_b.c:d-e", True),
    ("offline:loopback-mock:" + "A" * 128, True),
    ("owner:one-time-live:offline-ack", False),
    ("owner:one-time-live:test-ack", False),
    ("owner:one-time-live:inspection-not-consumed", False),
    ("owner:one-time-live:a", False),
    ("owner:one-time-live:" + "z" * 128, False),
])
def test_provider_composition_decision_ref_valid_grammar_preserved(tmp_path, decision_ref, offline):
    value = _direct_composition(tmp_path, decision_ref, offline=offline)
    assert value.decision_ref == decision_ref and value.offline is offline


@pytest.mark.parametrize("command", [
    "validate", "inspect-once", "run-offline", "run-once", "stop", "status", "integrate-once",
])
def test_cli_malformed_decision_ref_rejected_before_harness_key_ack_state_model(
        tmp_path, monkeypatch, command):
    provider = _synthetic_stub("malformed-decision-ref")
    case = case_files(tmp_path, provider)
    invalid_ref = "owner:one-time-live:bad suffix https://provider.invalid/v1 ack-canary"
    case["body"]["decision_ref"] = invalid_ref
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    ack_path = tmp_path / "absent-live-ack.json"
    counters = {
        "composition_reads": 0, "harness_reads": 0, "ack_reads": 0, "other_reads": 0,
        "route_loads": 0, "cred_check": 0, "cred_read": 0, "ack_consume": 0,
        "match_ack": 0, "runner_calls": 0, "socket_attempts": 0,
    }
    original_read = provider_cli.read_private_json
    original_bytes = provider_runtime._read_private_bytes

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        elif str(path) == str(ack_path):
            counters["ack_reads"] += 1
        else:
            counters["other_reads"] += 1
        return original_read(path)

    def bytes_spy(path, **kwargs):
        if str(path) == str(case["composition"]):
            return original_bytes(path, **kwargs)
        counters["harness_reads"] += 1
        raise AssertionError("harness or key read before decision ref validation")

    def forbidden(label):
        def reject(*_args, **_kwargs):
            counters[label] += 1
            raise AssertionError("forbidden edge reached before decision ref validation: " + label)
        return reject

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr(provider_runtime, "_read_private_bytes", bytes_spy)
    monkeypatch.setattr(provider_cli, "load_provider_routes", forbidden("route_loads"))
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", forbidden("cred_check"))
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", forbidden("cred_read"))
    monkeypatch.setattr(provider_cli, "_consume_live_ack", forbidden("ack_consume"))
    monkeypatch.setattr(provider_cli, "_matches_live_ack", forbidden("match_ack"))
    monkeypatch.setattr(provider_cli, "trusted_provider_runner", forbidden("runner_calls"))
    monkeypatch.setattr("socket.socket", forbidden("socket_attempts"))
    extra = ()
    if command == "run-once":
        extra = ("--live-ack", str(ack_path))
    elif command == "integrate-once":
        extra = ("--destination", str(case["source"]), "--branch", case["body"]["branch"])
    rc, out, err, _args = invoke(case, command, *extra)
    assert rc == 2 and out == ""
    assert err == canonical({"error": "provider:decision_ref"}).decode("utf-8") + "\n"
    for forbidden_text in (invalid_ref, "provider.invalid", "ack-canary", "bad suffix",
                           str(case["composition"]), str(case["harness"]), str(case["state"])):
        assert forbidden_text not in err
    assert counters == {
        "composition_reads": 1, "harness_reads": 0, "ack_reads": 0, "other_reads": 0,
        "route_loads": 0, "cred_check": 0, "cred_read": 0, "ack_consume": 0,
        "match_ack": 0, "runner_calls": 0, "socket_attempts": 0,
    }
    assert provider.calls == []
    assert not case["state"].exists() and not (case["state"] / "live-acks").exists()
    assert not ack_path.exists()
    assert_parent_clean(case)


@pytest.mark.parametrize("decision_ref,expected_mode", [
    ("offline:loopback-mock:pass", "offline-loopback"),
    ("offline:loopback-mock:test-ack", "offline-loopback"),
    ("offline:loopback-mock:pair-reviews-profile-alias", "offline-loopback"),
    ("offline:loopback-mock:offline-inspection", "offline-loopback"),
    ("offline:loopback-mock:A_b.c:d-e", "offline-loopback"),
    ("offline:loopback-mock:" + "a" * 128, "offline-loopback"),
    ("owner:one-time-live:offline-ack", "live-ack-required"),
    ("owner:one-time-live:test-ack", "live-ack-required"),
    ("owner:one-time-live:inspection-not-consumed", "live-ack-required"),
    ("owner:one-time-live:" + "z" * 128, "live-ack-required"),
])
def test_valid_decision_ref_cli_validation_behavior_unchanged(tmp_path, decision_ref, expected_mode):
    provider = _synthetic_stub("valid-decision-ref")
    case = case_files(tmp_path, provider)
    case["body"]["decision_ref"] = decision_ref
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    if expected_mode == "live-ack-required":
        case["harness"].write_text(case["harness"].read_text().replace(
            'base_url = "' + provider.url + '"', 'base_url = "https://provider.invalid/v1"'))
        case["harness"].chmod(0o600)
    rc, out, err, _args = invoke(case, "validate")
    assert rc == 0 and err == ""
    result = json.loads(out)
    assert result["status"] == "validated" and result["mode"] == expected_mode
    assert result["provider_calls"] == 0 and result["candidate_created"] is False
    composition = _composition(str(case["composition"]), str(case["harness"]))
    assert composition.decision_ref == decision_ref
    assert composition.offline is (expected_mode == "offline-loopback")
    assert composition.config_digest == result["config_digest"]
    assert composition.route_digest == result["route_sha256"]
    assert provider.calls == []
    assert not case["state"].exists()
    assert_parent_clean(case)


@pytest.mark.parametrize("invalid_ref", [
    "unknown:prefix",
    "fixture:out-of-band-owner-approval",
    "offline:loopback-mock:",
    "owner:one-time-live:",
    "offline:loopback-mock:" + "a" * 129,
    "owner:one-time-live:" + "a" * 129,
    "offline:loopback-mock:bad suffix",
    "offline:loopback-mock:bad\nsuffix",
    "offline:loopback-mock:\x00suffix",
    "https://provider.invalid/v1",
])
def test_cli_malformed_decision_ref_classes_rejected_raw_before_route_or_state(
        tmp_path, monkeypatch, invalid_ref):
    provider = _synthetic_stub("malformed-ref-class")
    case = case_files(tmp_path, provider)
    case["body"]["decision_ref"] = invalid_ref
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    counters = {"composition_reads": 0, "other_reads": 0, "route_loads": 0}
    original_read = provider_cli.read_private_json

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        else:
            counters["other_reads"] += 1
        return original_read(path)

    def route_forbidden(*_args, **_kwargs):
        counters["route_loads"] += 1
        raise AssertionError("route load before decision ref validation")

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr(provider_cli, "load_provider_routes", route_forbidden)
    rc, out, err, _args = invoke(case, "validate")
    assert rc == 2 and out == ""
    assert err == canonical({"error": "provider:decision_ref"}).decode("utf-8") + "\n"
    assert counters == {"composition_reads": 1, "other_reads": 0, "route_loads": 0}
    assert invalid_ref not in err and str(case["composition"]) not in err
    assert str(case["harness"]) not in err and str(case["state"]) not in err
    assert provider.calls == [] and not case["state"].exists()
    assert_parent_clean(case)


def test_live_ack_matching_uses_same_bounded_ack_id_grammar(tmp_path):
    provider = _synthetic_stub("ack-grammar")
    case = case_files(tmp_path, provider, live=True)
    ack_id = "A" + "b" * 127
    case["body"]["decision_ref"] = "owner:one-time-live:" + ack_id
    case["composition"].write_bytes(canonical(case["body"]))
    case["composition"].chmod(0o600)
    composition = _composition(str(case["composition"]), str(case["harness"]))
    command = ["run-once", "--composition", str(case["composition"])]
    raw = {
        "format": provider_cli.ACK_FORMAT,
        "ack_id": ack_id,
        "one_time": True,
        **provider_cli._live_ack_values(composition, command),
    }
    assert provider_cli._matches_live_ack(raw, composition, command) is True
    raw["ack_id"] = "A" + "b" * 128
    assert provider_cli._matches_live_ack(raw, composition, command) is False
    raw["ack_id"] = ack_id
    raw["one_time"] = 1
    assert provider_cli._matches_live_ack(raw, composition, command) is False
