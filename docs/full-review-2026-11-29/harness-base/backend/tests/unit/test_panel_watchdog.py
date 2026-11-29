"""Engineering recovery regressions; all effects stay in pytest's temporary run."""
import copy
import fcntl
import hashlib
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmdeck.services import panel_watchdog as w


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class Blocked(Exception):
    pass


class Supervisor:
    Blocked = Blocked
    resource_ok = True

    @staticmethod
    def encoded(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    @staticmethod
    def digest(value):
        return hashlib.sha256(value).hexdigest()

    @staticmethod
    def load_json(path):
        return json.loads(Path(path).read_bytes())

    @staticmethod
    def read_regular(path, limit=8 * 1024**2):
        data = Path(path).read_bytes()
        assert len(data) <= limit
        return data

    @staticmethod
    def safe_abs(path, trusted=False):
        path = Path(path)
        assert path.is_absolute()
        return path

    @staticmethod
    def relpath(path):
        assert not Path(path).is_absolute() and ".." not in Path(path).parts
        return path

    @classmethod
    def inventory(cls, root):
        assert Path(root).is_dir(), "a missing snapshot must not look empty"
        return {p.relative_to(root).as_posix():
                {"sha256": cls.digest(p.read_bytes()), "executable": bool(p.stat().st_mode & 0o111)}
                for p in sorted(Path(root).rglob("*")) if p.is_file()}

    @staticmethod
    def terminal(active, view):
        if (view.get("Id") != active["unit"] or view.get("Description") != active["token"] or
                view.get("User") != "nobody" or view.get("LoadState") != "loaded"):
            raise Blocked("replaced identity")
        if active.get("invocation") and active["invocation"] != view.get("InvocationID"):
            raise Blocked("replaced invocation")
        active["invocation"] = view["InvocationID"]  # pinned helper mutates its argument
        if view["SubState"] == "running":
            return None
        if view.get("TasksCurrent") != "0" or view.get("ExecMainCode") != "1":
            raise Blocked("unknown exit")
        return int(view["ExecMainStatus"])

    @staticmethod
    def junit_check(path, no_skips):
        root = ET.fromstring(Path(path).read_bytes())
        cases = list(root.iter("testcase"))
        if not cases or list(root.iter("failure")) or list(root.iter("skipped")):
            raise Blocked("invalid JUnit")
        return {"cases": len(cases)}

    def resource_gate(self, root, limits):
        assert limits["min_mem_available_bytes"] in (0, 2560 * 1024**2)
        if not self.resource_ok:
            raise Blocked("resource gate")
        return {"disk_bytes": 10**10}


class Driver:
    def __init__(self):
        self.main = "inactive"
        self.aux = "active"
        self.started = []
        self.view = {}

    def service_state(self, unit):
        assert unit in (w.SERVICE, w.AUX_SERVICE)
        return self.main if unit == w.SERVICE else self.aux

    def start_service(self, unit):
        assert unit == w.SERVICE
        self.started.append(unit)
        self.main = "active"

    def show(self, active):
        assert active["unit"].startswith("panel-rd-")
        return copy.deepcopy(self.view)


@pytest.fixture
def run(tmp_path):
    v = Supervisor()
    root = tmp_path / "panel"
    root.mkdir()
    initial = root / "snapshots/initial"
    initial.mkdir(parents=True)
    (initial / "a.py").write_text("original\n")
    manifest = v.inventory(initial)
    config = {"root": str(root), "manifest": str(root / "manifest.json"),
              "stages": [{"id": "shell", "gate": "G1", "tests": [{"mode": "panel", "junit_cases_min": 1}]}]}
    control = SimpleNamespace(v=v, trusted_config=lambda path: copy.deepcopy(config),
                              manifest=lambda path: copy.deepcopy(manifest))
    state = {"status": "running", "stage": 0, "attempt": 7, "phase": "prepare", "active": None,
             "accepted": str(initial), "manifest": manifest, "receipts": [], "accepted_gates": ["G0"],
             "config_sha256": v.digest(v.encoded(config)), "quotas": None, "model_sessions": 9}
    write(root / "state.json", state)
    write(root / "control/sidecars/schedule.json", {"status": "waiting-for-accepted-shell"})
    driver = Driver()
    now = [10000.0]
    notifications = []
    watchdog = w.PanelWatchdog(root, driver=driver, clock=lambda: now[0], control=control,
                               notify=lambda text: notifications.append(text))
    return SimpleNamespace(root=root, state=state, config=config, c=control, v=v, d=driver,
                           now=now, messages=notifications, dog=watchdog)


def save(run):
    write(run.root / "state.json", run.state)


def gate(run, terminal=True):
    attempt = run.root / "attempts/00-07"
    candidate = attempt / "candidate"
    candidate.mkdir(parents=True)
    (candidate / "a.py").write_text("candidate\n")
    folder = attempt / "run-identity"
    for name in ("output", "input", "home", "source"):
        (folder / name).mkdir(parents=True)
    (folder / "source/a.py").write_text("candidate\n")
    (folder / "process.log").write_text("gate log\n")
    write(folder / "output/result.json", {"success": True, "returncode": 0, "mode": "panel"})
    (folder / "output/junit.xml").write_text('<testsuite><testcase name="real"/></testsuite>')
    ident = "a" * 32
    active = {"unit": f"panel-rd-{ident}.service", "token": f"panel-rd-{ident}",
              "kind": "test:0", "launcher_exit": 0, "invocation": "saved-invocation",
              "log": str(folder / "process.log"), "output": str(folder / "output"),
              "inputs": str(folder / "input"), "home": str(folder / "home"), "source": str(folder / "source")}
    run.state.update(phase="test:0", attempt_dir=str(attempt), after=run.v.inventory(candidate),
                     changed=["a.py"], active=active)
    run.d.view = {"Id": active["unit"], "Description": active["token"], "LoadState": "loaded",
                  "User": "nobody", "InvocationID": "saved-invocation", "TasksCurrent": "0" if terminal else "1",
                  "SubState": "exited" if terminal else "running", "ActiveState": "active",
                  "ExecMainCode": "1", "ExecMainStatus": "0"}
    save(run)
    return active


def test_missing_root_observe_and_run_do_not_create(tmp_path):
    dog = w.PanelWatchdog(tmp_path / "missing", driver=Driver())
    assert dog.run_once() == {"action": "skip", "why": "root unavailable"}
    row = dog.observe()
    assert row["state"] == "unknown" and row["done"] is False
    assert row["log_size"] == 0 and row["guard_age_s"] is None
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("reason", ["unknown failure", "stage retries exhausted: changes requested",
                                    "builder reports blocked", "trusted config/task/manifest changed since start"])
def test_unknown_block_reason_preserves_state_and_deduplicates(run, reason):
    run.state.update(status="blocked", reason=reason)
    save(run)
    before = (run.root / "state.json").read_bytes()
    assert run.dog.run_once()["action"] == "human"
    assert run.dog.run_once()["action"] == "human"
    assert len(run.messages) == 1
    assert (run.root / "state.json").read_bytes() == before
    assert run.d.started == []


def test_running_active_controller_never_restarts(run):
    gate(run, terminal=False)
    run.d.main = "active"
    before = (run.root / "state.json").read_bytes()
    assert run.dog.run_once()["action"] == "none"
    assert run.d.started == [] and (run.root / "state.json").read_bytes() == before


def test_dead_controller_keeps_live_worker_and_saved_identity(run):
    active = gate(run, terminal=False)
    before = copy.deepcopy(active)
    state_before = (run.root / "state.json").read_bytes()
    assert run.dog.run_once()["action"] == "restart_service"
    assert run.d.started == [w.SERVICE]
    assert (run.root / "state.json").read_bytes() == state_before
    assert run.state["active"] == before
    assert run.d.view["SubState"] == "running"


@pytest.mark.parametrize("damage", ["fingerprint", "unit", "invocation", "accepted", "candidate"])
def test_evidence_mismatch_never_resets_or_restarts(run, damage):
    gate(run, terminal=False)
    if damage == "fingerprint":
        run.state["config_sha256"] = "different"
    elif damage == "unit":
        run.d.view["Description"] = "replaced"
    elif damage == "invocation":
        run.d.view["InvocationID"] = "replaced"
    elif damage == "accepted":
        (Path(run.state["accepted"]) / "a.py").write_text("changed")
    else:
        (Path(run.state["attempt_dir"]) / "candidate/a.py").write_text("changed")
    save(run)
    before = (run.root / "state.json").read_bytes()
    assert run.dog.run_once()["action"] == "human"
    assert run.d.started == []
    assert (run.root / "state.json").read_bytes() == before


def test_resource_gate_wait_then_same_phase_resume(run):
    run.state.update(status="blocked", reason="resource gate: low memory")
    save(run)
    run.v.resource_ok = False
    assert run.dog.run_once() == {"action": "wait", "why": "resources still low"}
    assert not run.messages and not run.d.started
    run.v.resource_ok = True
    assert run.dog.run_once()["action"] == "resume_resources"
    saved = json.loads((run.root / "state.json").read_bytes())
    expected = {**run.state, "status": "running", "reason": ""}
    assert saved == expected
    assert run.d.started == [w.SERVICE]


@pytest.mark.parametrize("reason", ["MainPID disappeared", "[Errno 2] No such file or directory: '/proc/338/status'"])
def test_mainpid_terminal_gate_resume_reuses_unit_without_incidental_mutation(run, reason):
    gate(run)
    run.state.update(status="blocked", reason=reason)
    # terminal() may set invocation; the watchdog must pass a copy.
    run.state["active"].pop("invocation")
    save(run)
    active = copy.deepcopy(run.state["active"])
    assert run.dog.run_once()["action"] == "resume_terminal_gate"
    saved = json.loads((run.root / "state.json").read_bytes())
    assert saved["active"] == active
    assert saved["phase"] == "test:0" and saved["attempt"] == 7
    assert saved["model_sessions"] == 9 and saved["quotas"] is None
    assert saved["status"] == "running" and run.d.started == [w.SERVICE]


@pytest.mark.parametrize("failure", ["exit", "result", "mode", "junit", "source", "active"])
def test_mainpid_gate_failure_is_not_resumed(run, failure):
    active = gate(run)
    run.state.update(status="blocked", reason="MainPID repeatedly missing without terminal proof")
    if failure == "exit":
        run.d.view["ExecMainStatus"] = "1"
    elif failure in ("result", "mode"):
        write(Path(active["output"]) / "result.json", {"success": failure != "result", "returncode": 0,
                                                       "mode": "wrong" if failure == "mode" else "panel"})
    elif failure == "junit":
        (Path(active["output"]) / "junit.xml").write_text("<testsuite/>")
    elif failure == "source":
        (Path(active["source"]) / "a.py").write_text("mutated")
    else:
        run.d.view["SubState"] = "running"
    save(run)
    before = (run.root / "state.json").read_bytes()
    assert run.dog.run_once()["action"] == "human"
    assert run.d.started == [] and (run.root / "state.json").read_bytes() == before


def test_recovery_limit_persists_across_instances(run):
    for _ in range(w.MAX_SERVICE_RESTARTS_PER_HOUR):
        run.d.main = "inactive"
        assert run.dog.run_once()["action"] == "restart_service"
    run.d.main = "inactive"
    dog = w.PanelWatchdog(run.root, driver=run.d, clock=lambda: run.now[0], control=run.c,
                         notify=lambda text: run.messages.append(text))
    result = dog.run_once()
    assert result["action"] == "human" and result["why"] == "recovery limit"
    assert len(run.d.started) == w.MAX_SERVICE_RESTARTS_PER_HOUR
    assert len(json.loads(dog.path.read_bytes())["recoveries"]) == w.MAX_SERVICE_RESTARTS_PER_HOUR


def test_notification_failure_is_visible_and_retried_without_cooldown(run):
    run.state.update(status="blocked", reason="unknown reason")
    save(run)
    calls = []
    def failed(text):
        calls.append(text)
        return False
    run.dog.notify = failed
    assert run.dog.run_once()["notification_error"] == "callback returned false"
    assert run.dog.run_once()["notification_error"] == "callback returned false"
    assert len(calls) == 2
    assert json.loads(run.dog.path.read_bytes())["alerts"] == {}
    run.dog.notify = lambda text: True
    assert "notification_error" not in run.dog.run_once()
    assert json.loads(run.dog.path.read_bytes())["alerts"]


def test_notify_exception_only_exposes_type(run):
    run.state.update(status="blocked", reason="unknown")
    save(run)
    def failed(text):
        raise RuntimeError("sensitive callback detail")
    run.dog.notify = failed
    result = run.dog.run_once()
    assert result["notification_error"] == "RuntimeError"
    assert "sensitive" not in json.dumps(result)


def test_observe_is_read_only_and_aux_g2_wait_is_healthy(run):
    run.d.main = "active"
    before = sorted(str(p.relative_to(run.root)) for p in run.root.rglob("*"))
    run.c.trusted_config = lambda path: pytest.fail("observe loaded config")
    row = run.dog.observe()
    assert row["state"] == "ok" and row["aux"]["state"] == "waiting"
    assert row["name"] == "panel-redesign" and row["changed_files"] == 0
    assert row["worker_alive"] is False and row["controller_alive"] is True
    assert row["done"] is False and run.messages == [] and run.d.started == []
    assert sorted(str(p.relative_to(run.root)) for p in run.root.rglob("*")) == before


@pytest.mark.parametrize("aux_status", ["blocked", "waiting-for-accepted-shell"])
def test_aux_blocked_or_dead_waiting_is_reported_and_not_repaired(run, aux_status):
    run.d.main = "active"
    run.d.aux = "failed" if aux_status != "blocked" else "active"
    write(run.root / "control/sidecars/schedule.json", {"status": aux_status, "reason": "unknown"})
    expected = "blocked" if aux_status == "blocked" else "dead"
    assert run.dog.observe()["aux"]["state"] == expected
    assert run.dog.run_once()["aux"]["action"] == "human"
    assert run.d.started == [] and len(run.messages) == 1


def test_stale_worker_only_notifies_and_preserves_operation(run):
    active = gate(run, terminal=False)
    run.d.main = "active"
    os.utime(active["log"], (1, 1))
    before = (run.root / "state.json").read_bytes()
    row = run.dog.observe()
    assert row["state"] == "stale" and row["worker_alive"] is True
    assert run.dog.run_once()["action"] == "human"
    assert run.d.started == [] and (run.root / "state.json").read_bytes() == before


def test_controller_lock_and_independent_guard_lock_are_respected(run):
    for path, action in ((run.root / "controller.lock", "wait"), (run.root / "watchdog.lock", "skip")):
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert run.dog.run_once()["action"] == action
    assert run.d.started == []


def test_deadline_is_human_only(run):
    run.state["deadline"] = run.now[0] - 1
    save(run)
    assert run.dog.run_once()["why"] == "deadline exhausted"
    assert run.d.started == []


def test_bad_ledger_does_not_reset_recovery_limits(run):
    write(run.dog.path, {"recoveries": "corrupt", "alerts": {}})
    before = run.dog.path.read_bytes()
    assert run.dog.run_once()["why"] == "watchdog ledger unreadable"
    assert run.dog.path.read_bytes() == before and not run.d.started


def test_run_guarded_and_heartbeat_contract(run):
    result = w.run_guarded(run.root, notify=lambda text: True, control=run.c, driver=run.d,
                           clock=lambda: run.now[0])
    assert result["action"] == "restart_service"
    data = json.loads(run.dog.path.read_bytes())
    assert data["last_run"] == run.now[0] and data["result"] == result
    run.now[0] += 17
    assert run.dog.observe()["guard_age_s"] == 17
    events = [json.loads(line) for line in (run.root / "watchdog/events.jsonl").read_bytes().splitlines()]
    assert len(events) == 2 and events[0]["action"] == "recovery_intent"


def test_worker_owned_paths_are_not_checked_as_root_owned(run):
    active = gate(run, terminal=False)
    worker_owned = {Path(active[name]) for name in ("source", "output", "home")}
    checked = []
    def safe(path, trusted=False):
        path = Path(path)
        checked.append((path, trusted))
        if path in worker_owned and trusted:
            raise Blocked("not root-owned/protected")
        return path
    run.v.safe_abs = safe
    assert run.dog.run_once()["action"] == "restart_service"
    assert all((path, False) in checked for path in worker_owned)
    assert (Path(run.state["accepted"]), True) in checked


def test_real_driver_terminal_observation_uses_trusted_quiescence_helper(run, monkeypatch):
    active = gate(run)
    run.state.update(status="blocked", reason="MainPID repeatedly missing without terminal proof")
    save(run)
    observed = []
    class TrustedSystemd:
        def show(self, saved):
            observed.append(saved["unit"])
            return copy.deepcopy(run.d.view)
    run.v.Systemd = TrustedSystemd
    real = w.RealDriver()
    monkeypatch.setattr(real, "service_state", run.d.service_state)
    monkeypatch.setattr(real, "start_service", run.d.start_service)
    monkeypatch.setattr(real, "show", lambda saved: pytest.fail("raw view cannot prove terminal quiescence"))
    run.dog.driver = real
    assert run.dog.run_once()["action"] == "resume_terminal_gate"
    assert observed == [active["unit"]]


def test_observe_terminal_unit_with_live_controller_is_waiting(run):
    gate(run)
    run.d.main = "active"
    row = run.dog.observe()
    assert row["state"] == "waiting" and row["controller_alive"]
    assert row["worker_alive"] is False


def test_loader_registers_postponed_dataclasses_and_restores_modules(tmp_path, monkeypatch):
    root = tmp_path / "trusted"
    control = root / "control"
    control.mkdir(parents=True)
    (control / "verified_supervisor.py").write_text(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n"
        "@dataclass\nclass Proof:\n    count: int = 1\n")
    (control / "controller.py").write_text(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n"
        "import verified_supervisor as v\n"
        f"ROOT = {str(root)!r}\n"
        "@dataclass\nclass Config:\n    proof: v.Proof\n")
    original = Path.lstat
    def protected(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        # Source trust is separately enforced in production; simulate a protected test root.
        return SimpleNamespace(st_mode=info.st_mode & ~0o022, st_uid=0)
    monkeypatch.setattr(Path, "lstat", protected)
    before = dict(sys.modules)
    module = w.load_controller(root)
    assert module.Config(module.v.Proof()).proof.count == 1
    assert dict(sys.modules).get("verified_supervisor") is before.get("verified_supervisor")
    assert module.__name__ not in sys.modules and module.v.__name__ not in sys.modules
    assert not list(control.rglob("*.pyc"))


def test_running_unknown_worker_identity_alerts_without_mutation(run):
    gate(run, terminal=False)
    run.d.main = "active"
    run.d.view["InvocationID"] = "replaced"
    before = (run.root / "state.json").read_bytes()
    result = run.dog.run_once()
    assert result["action"] == "human" and result["why"] == "worker identity/outcome unknown"
    assert len(run.messages) == 1 and not run.d.started
    assert (run.root / "state.json").read_bytes() == before


def test_dead_controller_active_worker_requires_no_new_worker_memory(run):
    gate(run, terminal=False)
    def resources(root, limits):
        assert limits["min_mem_available_bytes"] == 0
        return {"mem_available_bytes": 100 * 1024**2}
    run.v.resource_gate = resources
    assert run.dog.run_once()["action"] == "restart_service"
    assert run.d.started == [w.SERVICE]


def test_bad_ledger_notifies_without_overwriting_ledger(run):
    write(run.dog.path, {"recoveries": "corrupt", "alerts": {}})
    before = run.dog.path.read_bytes()
    assert run.dog.run_once()["why"] == "watchdog ledger unreadable"
    assert len(run.messages) == 1 and run.dog.path.read_bytes() == before
