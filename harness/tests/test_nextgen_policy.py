"""Safety tests for the explicit NextGen root/grant boundary."""
import dataclasses
import hashlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from sqwidix.nextgen_policy import (FIXTURE_MARKER, FIXTURE_MODE, NextGenPolicy,
    PolicyError, bind_fixture_root, inspect_git_root, load_fixture_config,
    prebind_root, safe_rooted_path)
from sqwidix.nextgen_work import (AttemptBudget, OwnerGrant, RetryPolicy,
    StopSemantics, WorkIntent, canonical_json, digest_json)


class Fixture:
    """An entirely temporary Git fixture; never a production worktree."""
    def __init__(self, test, path=None, prefix="fixture", program_id="fixture-test"):
        self.temp = TemporaryDirectory(prefix="nextgen-policy-")
        test.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.base = root / "base"
        self.base.mkdir()
        self.git(self.base, "init", "-q", "-b", "main")
        (self.base / "README").write_text("isolated fixture\n")
        self.git(self.base, "add", "README")
        self.git(self.base, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-q", "-m", "base")
        self.head = self.git(self.base, "rev-parse", "HEAD")
        self.root = root / (prefix + " worktree")
        self.branch = "impl/nextgen-fixture-" + prefix
        self.git(self.base, "worktree", "add", "-q", "-b", self.branch, str(self.root))
        self.program_id = program_id
        self.marker = self.root / FIXTURE_MARKER
        self.marker.write_text(canonical_json({"schema_version": 1, "program_id": self.program_id,
                                               "root": str(self.root), "fixture": True}))
        self.binding = bind_fixture_root(self.root)
        self.grant = OwnerGrant(self.program_id, "fixture-grant", 1,
            "fixture:out-of-band-owner-approval",
            ("fixture.process",), ("deterministic-fixture",), ("docs/**", "fixtures/**"))
        self.policy = NextGenPolicy(self.grant, max_pending_candidates=1)
        self.tasks = []

    @staticmethod
    def git(cwd, *args):
        env = {"PATH": os.environ["PATH"], "HOME": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        result = subprocess.run(["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def add(self, task_id="task-one", *, owner="human:one", path="docs/one.txt",
            content="verified fixture result\n", outcomes=(), operation="replace",
            seconds=5, steps=3, cycles=3, max_attempts=2, priority=0):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        command = {"target": path, "content": content, "outcomes": list(outcomes), "op": operation}
        intent = WorkIntent(program_id=self.program_id, task_id=task_id, stable_task_key=task_id,
            title="Deterministic fixture", source_ref="fixture:typed-input", parent_id=None, parent_attempt_id=None,
            owner_id=owner, branch=self.branch, worktree=".", parent_base_sha=self.head,
            grant=self.grant, owned_paths=(path,), session_id="fixture-session",
            selected_action="fixture.process", selected_input_json=canonical_json(command),
            stop=StopSemantics(), budget=AttemptBudget(seconds=seconds, steps=steps, cycles=cycles),
            retry=RetryPolicy(max_attempts=max_attempts, backoff_seconds=0.02), tools=("deterministic-fixture",),
            evidence_paths=(path,), accepted_intent=True, fixture=True, priority=priority)
        self.tasks.append(intent)
        return intent

    def save(self):
        (self.root / "fixtures").mkdir(exist_ok=True)
        path = (self.root / "fixtures" / "config.json").resolve()
        path.write_text(canonical_json({"schema_version": 1, "mode": FIXTURE_MODE,
            "fixture": True, "program_id": self.program_id, "grant": self.grant.to_dict(),
            "tasks": [task.to_dict() for task in self.tasks]}))
        self.binding = bind_fixture_root(self.root)
        path.chmod(0o600)
        return path, load_fixture_config(path, self.binding)


class RootPolicyTest(unittest.TestCase):
    def test_fixture_binding_paths_and_config(self):
        fixture = Fixture(self)
        fixture.add()
        path, config = fixture.save()
        self.assertEqual(config.binding.root, str(fixture.root))
        self.assertEqual(config.tasks[0].grant, config.policy.grant)
        with self.assertRaisesRegex(PolicyError, "root:must_be_canonical"):
            inspect_git_root(str(fixture.root) + "/.")
        (fixture.root / "out").symlink_to("/tmp")
        with self.assertRaisesRegex(PolicyError, "path:symlink_or_owner"):
            safe_rooted_path(fixture.binding, "out/file")
        (fixture.root / "link").symlink_to(path)
        with self.assertRaisesRegex(PolicyError, "fixture:config_outside_root|path:symlink"):
            load_fixture_config(fixture.root / "link", fixture.binding)

    def test_no_root_flag_is_authority_and_marker_is_fenced(self):
        fixture = Fixture(self, prefix="other")
        fixture.add()
        path, _ = fixture.save()
        raw = {"schema_version": 1, "mode": FIXTURE_MODE, "fixture": True,
               "program_id": fixture.program_id, "grant": fixture.grant.to_dict(),
               "tasks": [dataclasses.asdict(task) for task in fixture.tasks]}
        raw["tasks"][0]["owner_id"] = "agent:unknown"
        path.write_text(json.dumps(raw))
        with self.assertRaisesRegex(PolicyError, "fixture:task_owner"):
            load_fixture_config(path, fixture.binding)
        fixture.marker.write_text("{}")
        with self.assertRaisesRegex(PolicyError, "marker:record"):
            bind_fixture_root(fixture.root)

    def test_foreign_or_shared_root_is_not_a_fixture_grant(self):
        fixture = Fixture(self, prefix="branch-check")
        binding = fixture.binding
        fixture.git(fixture.root, "checkout", "-q", "-b", "implementation/not-fixture")
        with self.assertRaisesRegex(PolicyError, "root:branch_not_dedicated"):
            bind_fixture_root(fixture.root)
        (fixture.base / ".nextgen-prebound-root.json").write_text(json.dumps({"schema_version": 1,
            "program_id": "not-authorized", "root": str(fixture.base), "fixture": False}))
        with self.assertRaisesRegex(PolicyError, "root:branch_not_dedicated"):
            prebind_root(fixture.base, program_id="not-authorized", branch="main")

    def test_non_fixture_config_and_disallowed_action_fail_closed(self):
        fixture = Fixture(self)
        fixture.add()
        path, config = fixture.save()
        raw = json.loads(path.read_text())
        raw["tasks"][0]["accepted_intent"] = False
        raw["tasks"][0]["selected_action"] = "implement.try(tool_call)"
        path.write_text(json.dumps(raw))
        with self.assertRaisesRegex(PolicyError, "intent:owner_acceptance_required|unknown_action"):
            load_fixture_config(path, fixture.binding)
        self.assertFalse(config.policy.admits_candidate(1))
        self.assertTrue(config.policy.admits_candidate(0))


if __name__ == "__main__":
    unittest.main()
