"""Standalone repair contract tests; no backend imports, services, or real workers."""
import copy
import hashlib
import importlib.util
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

_PATH = Path(__file__).resolve().parents[3] / "deploy/dev-swarm/auto_replan.py"
_SPEC = importlib.util.spec_from_file_location("dev_swarm_auto_replan", _PATH)
r = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(r)


class Blocked(Exception):
    pass


class Rejected(Exception):
    pass


class Verifier:
    """Faithful filesystem/terminal seams; ownership avoids privileged test effects."""
    Blocked, Rejected, MAX_STAGE_ATTEMPT = Blocked, Rejected, 2

    @staticmethod
    def digest(data):
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def encoded(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    @staticmethod
    def safe_abs(path, trusted=False):
        p = Path(path)
        if not p.is_absolute() or ".." in p.parts:
            raise Blocked("unsafe absolute path")
        for node in [*p.parents, p]:
            if node.is_symlink():
                raise Blocked("symlink path")
        return p

    @staticmethod
    def relpath(value):
        if (not isinstance(value, str) or not value or Path(value).is_absolute()
                or any(s in ("", ".", "..", ".env", ".git") for s in value.split("/"))):
            raise Blocked("unsafe relative path")
        return value

    @staticmethod
    def read_regular(path, limit=2 * 1024**2):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > limit:
                raise Blocked("unsafe or oversized regular file")
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise Blocked("file grew")
        return data

    def inventory(self, root, skip_git=False):
        root, result = self.safe_abs(root), {}
        assert root.is_dir()
        for parent, dirs, files in os.walk(root, followlinks=False):
            for name in list(dirs):
                if (Path(parent) / name).is_symlink():
                    raise Blocked("directory symlink")
                if skip_git and name in (".git", "__pycache__", "node_modules"):
                    dirs.remove(name)
            for name in files:
                p = self.safe_abs(Path(parent) / name)
                key = self.relpath(p.relative_to(root).as_posix())
                data = self.read_regular(p, 32 * 1024**2)
                result[key] = dict(sha256=self.digest(data), executable=bool(p.stat().st_mode & 0o111))
        return result

    @staticmethod
    def changes(before, after, scopes):
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        if not changed:
            raise Rejected("no source changes")
        for key in changed:
            if not any(key.startswith(s) if s.endswith("/") else key == s for s in scopes):
                raise Rejected("out-of-scope addition/change/deletion")
        return changed

    @staticmethod
    def terminal(active, view):
        if (active["unit"] != view["Id"] or active["token"] != view["Description"]
                or active.get("invocation", view["InvocationID"]) != view["InvocationID"]):
            raise Blocked("identity changed")
        active["invocation"] = view["InvocationID"]
        if view["SubState"] == "running":
            return None
        if view["Result"] not in ("success", "exit-code") or view["TasksCurrent"] != "0":
            raise Blocked("unknown terminal outcome")
        return view["code"]

    @staticmethod
    def resource_gate(root, limits):
        return dict(disk_bytes=10**10)

    @staticmethod
    def diagnostic_text(value, limit):
        return str(value)[-limit:]

    @staticmethod
    def failure_evidence(active, test, log, limit=11000):
        return "Process output tail: " + log.decode()[-limit:]

    def load_json(self, path):
        return json.loads(self.read_regular(path))

    def atomic(self, path, value):
        Path(path).write_bytes(self.encoded(value))

    @staticmethod
    def ownership(root, uid, gid, readonly=False):
        assert (uid, gid, readonly) == (0, 0, True)
        for p in sorted(Path(root).rglob("*"), reverse=True):
            p.chmod(0o555 if p.is_dir() or p.stat().st_mode & 0o111 else 0o444)
        root.chmod(0o555)


class Driver:
    def __init__(self):
        self.views, self.observed = {}, []

    def show(self, active):
        self.observed.append(copy.deepcopy(active))
        return copy.deepcopy(self.views[active["unit"]])


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) if not isinstance(value, str) else value)


def operation(run, kind, code=0):
    folder = run.old / ("run-" + str(len(run.d.views)))
    (folder / "output").mkdir(parents=True)
    write(folder / "process.log", "concrete failing assertion at a.py:7\n")
    active = dict(kind=kind, unit=folder.name + ".service", token=folder.name,
                  log=str(folder / "process.log"), output=str(folder / "output"),
                  source=str(run.old / ("source" if kind == "builder" else "candidate")),
                  invocation="exact-invocation", exit_code=code)
    run.d.views[active["unit"]] = dict(Id=active["unit"], Description=active["token"],
        InvocationID="exact-invocation", TasksCurrent="0", SubState="exited",
        Result="success" if code == 0 else "exit-code", code=code)
    return active


@pytest.fixture
def run(tmp_path):
    v, d = Verifier(), Driver()
    root = tmp_path / "run"
    old = root / "attempts/00-02"
    old.mkdir(parents=True)
    accepted = root / "snapshots/initial"
    write(accepted / "app/a.py", "accepted\n")
    write(accepted / "app/deleted.py", "old\n")
    for name in ("source", "candidate"):
        write(old / name / "app/a.py", "draft\n")
        write(old / name / "app/new.py", "new\n")
    write(old / "input/builder-report.json", dict(status="implemented", files=["app/a.py", "app/deleted.py", "app/new.py"], summary="done"))
    write(old / "input/diff.txt", "immutable delta\n")
    stage = dict(id="shell", gate="G1", scopes=["app/"], tests=[dict(mode="panel")])
    config = dict(stages=[stage], resources={})
    state = dict(status="blocked", reason="", stage=0, attempt=2, phase="reviewer",
        attempt_dir=str(old), accepted=str(accepted), manifest=v.inventory(accepted),
        after=v.inventory(old / "candidate"), changed=["app/a.py", "app/deleted.py", "app/new.py"],
        config_sha256="config", receipts=[dict(path="preserved", sha256="receipt")],
        accepted_gates=["G0"], started=1, deadline=10**12, agents=13, max_total_agents=50,
        budget=dict(spent=3, reserved=2), max_agents=50, results=[], previous_failure="older")
    events, saves = [], []
    obj = SimpleNamespace(state=state, c=config, root=root, driver=d, fingerprint="config")
    obj.save = lambda: saves.append(copy.deepcopy(obj.state))
    obj.event = lambda name, **fields: events.append((name, fields))
    run = SimpleNamespace(v=v, d=d, root=root, old=old, stage=stage, obj=obj,
                          events=events, saves=saves)
    completed = operation(run, "builder")
    state["results"] = [completed]
    state["active"] = operation(run, "reviewer")
    write(Path(state["active"]["output"]) / "review.json", dict(
        verdict="changes_required", issues=["app/a.py:7 concrete defect"], summary="fix"))
    run.reason = "review changes required: concrete defect"
    state["reason"] = "stage retries exhausted: " + run.reason
    return run


def go(run, **kwargs):
    return r.replan(run.obj, run.stage, run.reason, trusted=run.v, **kwargs)


def builder_failure(run, reason="invalid builder report", report=None):
    state = run.obj.state
    active = operation(run, "builder")
    state.update(phase="builder", active=active, results=[], after=None, changed=None, reason=reason)
    run.reason = reason
    if report is not None:
        write(Path(active["output"]) / "report.json", report)
    return active


def test_review_replan_preserves_quota_receipts_base_and_history(run):
    before = copy.deepcopy(run.obj.state)
    assert go(run)
    state = run.obj.state
    for key in ("accepted", "manifest", "receipts", "accepted_gates", "started", "deadline",
                "agents", "max_total_agents", "budget", "max_agents", "stage", "results", "after", "changed"):
        assert state[key] == before[key]
    assert state["attempt"] == state["automatic_repair_epoch_start"] == 3
    assert state["automatic_repair_epoch_stage"] == 0
    assert state["automatic_repair_epoch_limit"] == 5
    assert state["phase"] == "prepare" and state["active"] is None
    assert state["previous_attempt_dir"] == str(run.old)
    assert "app/a.py:7 concrete defect" in state["previous_failure"]
    assert "FLAT string list" in state["previous_failure"]
    assert "Do not weaken/delete tests" in state["previous_failure"]
    assert run.obj.state["results"] == before["results"]  # terminal mutates only deep copies
    assert len(run.d.observed) == 2
    assert run.events[-1][0] == "auto_replanned"
    assert len(run.saves) == 1
    assert run.v.inventory(run.old / "candidate") == before["after"]
    assert (run.old / "input/diff.txt").read_text() == "immutable delta\n"
    salvage = Path(state["salvage"]["dir"])
    assert state["salvage"]["files"] == ["app/a.py", "app/new.py"]
    assert (salvage / "app/a.py").read_text() == "draft\n"
    assert not (salvage / "app/deleted.py").exists()
    assert salvage.stat().st_mode & 0o222 == 0
    evidence = run.v.load_json(salvage.parent / "evidence.json")
    assert evidence["deleted"] == ["app/deleted.py"]
    assert evidence["manifest_sha256"] == run.v.digest(run.v.encoded(before["manifest"]))
    assert not go(run) and len(run.saves) == 1  # cannot replay advanced state


@pytest.mark.parametrize("reason,report", [
    ("invalid builder report", {"status": "implemented", "files": {"app": ["a.py"]}, "summary": "x"}),
    ("builder files do not match actual source delta", {"status": "implemented", "files": ["app/a.py"], "summary": "x"}),
    ("builder: the agent exited without a valid report.json", None),
    ("empty REPORT.md", {"status": "implemented", "files": ["app/a.py"], "summary": "x"}),
])
def test_invalid_report_salvages_actual_source_flat_files(run, reason, report):
    active = builder_failure(run, reason, report)
    if reason == "empty REPORT.md":
        write(Path(active["output"]) / "REPORT.md", " \n")
    write(run.old / "source/app/source-only.py", "partial source\n")
    assert go(run)
    state = run.obj.state
    assert state["previous_attempt_dir"] is None
    assert state["salvage"]["files"] == ["app/a.py", "app/new.py", "app/source-only.py"]
    assert (Path(state["salvage"]["dir"]) / "app/source-only.py").read_text() == "partial source\n"
    assert state["after"] is None


@pytest.mark.parametrize("raw", ["", "{broken", '{"files":[],"files":{}}'])
def test_empty_malformed_duplicate_report_are_format_not_integrity(run, raw):
    active = builder_failure(run, "builder: the agent exited without a valid report.json")
    write(Path(active["output"]) / "report.json", raw)
    assert go(run)


@pytest.mark.parametrize("reason", ["unknown", "builder reports blocked", "reviewer reports blocked",
    "resource gate: low memory", "test helper result failed/mismatches mode", "builder process failed 1",
    "partial candidate creation", "out-of-scope addition/change/deletion: other.py",
    "test modified source: app/a.py", "test deadlock: timeout", "invalid trusted gate result"])
def test_unknown_integrity_resource_and_auth_reasons_never_reset(run, reason):
    run.reason = reason
    before = copy.deepcopy(run.obj.state)
    assert not go(run)
    assert run.obj.state == before and not run.saves and not run.d.observed


@pytest.mark.parametrize("mutation", ["running", "invocation", "unknown", "code2", "savedcode"])
def test_terminal_integrity_never_resets(run, mutation):
    active = run.obj.state["active"]
    view = run.d.views[active["unit"]]
    if mutation == "running":
        view["SubState"] = "running"
    elif mutation == "invocation":
        view["InvocationID"] = "replaced"
    elif mutation == "unknown":
        view["Result"] = "timeout"
    elif mutation == "code2":
        view["code"] = 2
    else:
        active["exit_code"] = 1
    before = copy.deepcopy(run.obj.state)
    with pytest.raises(Blocked):
        go(run)
    assert run.obj.state == before and not run.saves


def test_completed_operation_is_reobserved_not_just_active(run):
    run.d.views[run.obj.state["results"][0]["unit"]]["SubState"] = "running"
    with pytest.raises(Blocked):
        go(run)
    assert not run.saves


@pytest.mark.parametrize("location", ["candidate", "accepted"])
def test_manifest_mismatch_fails_closed(run, location):
    path = run.old / "candidate/app/a.py" if location == "candidate" else Path(run.obj.state["accepted"]) / "app/a.py"
    path.write_text("tampered")
    with pytest.raises(Blocked, match="manifest mismatch"):
        go(run)
    assert not run.saves


def test_out_of_scope_source_rejection_cannot_be_repaired(run):
    builder_failure(run)
    write(run.old / "source/outside.py", "no")
    with pytest.raises(Rejected, match="out-of-scope"):
        go(run)
    assert not run.saves


@pytest.mark.parametrize("bad", ["file_symlink", "dir_symlink", "hardlink", "large", "total"])
def test_unsafe_or_large_source_salvage_never_resets(run, bad):
    builder_failure(run)
    source = run.old / "source"
    if bad == "file_symlink":
        (source / "app/a.py").unlink()
        (source / "app/a.py").symlink_to(run.old / "candidate/app/a.py")
    elif bad == "dir_symlink":
        (source / "app/link").symlink_to(run.old / "candidate", target_is_directory=True)
    elif bad == "hardlink":
        os.link(source / "app/a.py", source / "app/hard.py")
    elif bad == "large":
        (source / "app/a.py").write_bytes(b"x" * (2 * 1024**2 + 1))
    else:
        for i in range(4):
            (source / f"app/big{i}.py").write_bytes(b"x" * (2 * 1024**2))
    with pytest.raises(Blocked):
        go(run)
    assert not run.saves and not (run.root / "recovery-evidence").exists()


@pytest.mark.parametrize("field,value", [("deadline", 0), ("agents", 50), ("config_sha256", "wrong")])
def test_quota_and_fingerprint_fail_without_reset(run, field, value):
    run.obj.state[field] = value
    before = copy.deepcopy(run.obj.state)
    with pytest.raises(Blocked):
        go(run)
    assert run.obj.state == before


def test_resource_block_propagates_without_mutation(run):
    def fail(*args):
        raise Blocked("resources exhausted")
    run.v.resource_gate = fail
    before = copy.deepcopy(run.obj.state)
    with pytest.raises(Blocked, match="resources"):
        go(run)
    assert run.obj.state == before and not run.saves


def test_wrong_phase_and_unexhausted_attempt_decline(run):
    run.obj.state["attempt"] = 1
    assert not go(run)
    run.obj.state.update(attempt=2, phase="builder")
    assert not go(run)
    assert not run.saves


def test_epoch_is_stage_bound_and_none_cleared_fields_supported(run):
    run.obj.state.update(automatic_repair_epoch_stage=None, automatic_repair_epoch_start=0,
                         automatic_repair_epoch_limit=None)
    assert go(run, max_repairs=3)
    assert run.obj.state["automatic_repair_epoch_limit"] == 6


def test_report_blocked_never_bypasses_by_format_reason(run):
    builder_failure(run, report=dict(status="blocked", files=[], summary="missing auth"))
    with pytest.raises(Blocked, match="explicitly blocked"):
        go(run)
    assert not run.saves


def test_reviewer_blocked_flag_is_not_repairable(run):
    path = Path(run.obj.state["active"]["output"]) / "review.json"
    report = run.v.load_json(path)
    report["blocked"] = True
    write(path, report)
    with pytest.raises(Blocked, match="explicitly blocked"):
        go(run)
    assert not run.saves


def test_evidence_collision_is_not_overwritten(run):
    folder = run.root / "recovery-evidence/00-02-to-03"
    write(folder / "evidence.json", dict(foreign="evidence"))
    before = (folder / "evidence.json").read_bytes()
    with pytest.raises(Blocked, match="collision"):
        go(run)
    assert (folder / "evidence.json").read_bytes() == before and not run.saves


def test_crash_after_evidence_before_save_reuses_only_identical_snapshot(run):
    before = copy.deepcopy(run.obj.state)
    def crash():
        raise OSError("save interrupted")
    run.obj.save = crash
    with pytest.raises(OSError, match="save interrupted"):
        go(run)
    evidence = run.root / "recovery-evidence/00-02-to-03/evidence.json"
    body = evidence.read_bytes()
    run.obj.state, run.obj.save = before, lambda: run.saves.append(True)
    assert go(run)
    assert evidence.read_bytes() == body


def test_repeated_failures_narrow_guidance_and_bounded_history(run):
    assert go(run)
    state = run.obj.state
    first = state["automatic_repair_history"][-1]
    assert first["repeat_count"] == 1
    # A second exhausted epoch retains the same concrete failure and original quotas.
    next_old = run.root / "attempts/00-05"
    import shutil
    shutil.copytree(run.old, next_old)
    for active in [*state["results"], run.d.observed[-1]]:
        for key in ("log", "output", "source"):
            active[key] = active[key].replace(str(run.old), str(next_old))
    active = copy.deepcopy(run.d.observed[-1])
    state.update(status="blocked", reason=run.reason, attempt=5, phase="reviewer",
                 active=active, attempt_dir=str(next_old))
    assert go(run)
    assert run.obj.state["automatic_repair_history"][-1]["repeat_count"] == 2
    assert "FIRST concrete blocker narrowly" in run.obj.state["previous_failure"]
    assert run.obj.state["agents"] == 13 and run.obj.state["deadline"] == 10**12


def gate_failure(run, reason="test failed: details"):
    active = operation(run, "pretest:0", code=1)
    active["source"] = str(Path(active["output"]).parent / "test-source")
    Path(active["source"]).mkdir()
    run.obj.state.update(phase="pretest:0", active=active, reason=reason)
    run.reason = reason
    data = b"app/a.py:7 expected 2 but got 1\n"
    write(Path(active["output"]) / "typecheck.log", data.decode())
    write(Path(active["output"]) / "result.json", dict(success=False, returncode=1, mode="panel",
        error="failed typecheck; see /output/typecheck.log", commands=[dict(
            name="typecheck", rc=1, log_sha256=run.v.digest(data))]))
    return active


def test_known_gate_failed_exit_one_salvages_full_candidate(run):
    gate_failure(run)
    assert go(run)
    assert "expected 2 but got 1" in run.obj.state["previous_failure"]
    assert run.obj.state["previous_attempt_dir"] == str(run.old)


def test_generic_pretest_process_exit_uses_trusted_log_evidence(run):
    active = gate_failure(run, "pretest:0: process exit 1; Process output tail: assertion failure")
    run.stage["tests"][0].update(mode="harness", result_file=".gate-output/result.json")
    write(Path(active["source"]) / ".gate-output/result.json", dict(success=False, returncode=1,
        mode="harness", error="pytest failed, empty, or unexpected skipped tests",
        junit=dict(tests=3, failures=1, errors=0, skipped=0)))
    assert go(run)
    assert "concrete failing assertion" in run.obj.state["previous_failure"]


@pytest.mark.parametrize("error", ["deadlock timeout", "permission denied", "authentication failed",
    "trusted gate config/package changed: package.json", "missing readonly dependency mount", "unknown failure"])
def test_gate_infrastructure_and_unknown_errors_do_not_reset(run, error):
    active = gate_failure(run)
    path = Path(active["output"]) / "result.json"
    data = run.v.load_json(path)
    data["error"] = error
    write(path, data)
    with pytest.raises(Blocked, match="not a known implementation"):
        go(run)
    assert not run.saves


def test_oversized_reason_bounded_but_corrections_retained(run):
    run.reason += "x" * 20000
    run.obj.state["reason"] = run.reason
    assert go(run)
    previous = run.obj.state["previous_failure"]
    assert len(previous) <= 12000 and "FLAT string list" in previous


def test_simple_namespace_trusted_adapter_works(run):
    adapter = SimpleNamespace(**{name: getattr(run.v, name) for name in dir(run.v) if not name.startswith("_")})
    assert r.replan(run.obj, run.stage, run.reason, trusted=adapter)


@pytest.mark.parametrize("reason", ["missing REPORT.md", "invalid reviewer report",
                                    "reviewer: the agent exited without a valid review.json"])
def test_missing_markdown_and_reviewer_format_have_observed_evidence(run, reason):
    if reason == "missing REPORT.md":
        builder_failure(run, reason, dict(status="implemented", summary="x", files=["app/a.py"]))
    else:
        run.reason = reason
        run.obj.state["reason"] = reason
        path = Path(run.obj.state["active"]["output"]) / "review.json"
        path.unlink()
    assert go(run)


@pytest.mark.parametrize("counts,error", [
    (None, "permission denied"),
    (dict(tests=0, failures=0, errors=0, skipped=0), "pytest failed, empty, or unexpected skipped tests"),
    (dict(tests=2, failures=0, errors=1, skipped=0), "pytest failed, empty, or unexpected skipped tests"),
    (dict(tests=2, failures=1, errors=0, skipped=0), "command failed; see command record"),
])
def test_harness_process_one_requires_known_real_test_failure(run, counts, error):
    active = gate_failure(run, "pretest:0: process exit 1; nonempty infrastructure log")
    run.stage["tests"][0].update(mode="harness", result_file=".gate-output/result.json")
    write(Path(active["source"]) / ".gate-output/result.json", dict(success=False, returncode=1,
        mode="harness", error=error, junit=counts))
    with pytest.raises(Blocked, match="verified implementation"):
        go(run)
    assert not run.saves


@pytest.mark.parametrize("code", [137, -9, 124, 126, 127])
def test_panel_subcommand_infrastructure_exit_not_masked_by_wrapper_one(run, code):
    active = gate_failure(run)
    path = Path(active["output"]) / "result.json"
    evidence = run.v.load_json(path)
    evidence["commands"][0]["rc"] = code
    write(path, evidence)
    with pytest.raises(Blocked, match="infrastructure exit"):
        go(run)
    assert not run.saves


@pytest.mark.parametrize("mode", ["backend-unit", "pg"])
def test_backend_actual_pytest_failure_is_repairable(run, mode):
    active = gate_failure(run)
    run.stage["tests"][0]["mode"] = mode
    write(Path(active["output"]) / "backend/run.log", "actual pytest assertion\n")
    write(Path(active["output"]) / "result.json", dict(success=False, returncode=1,
        mode=mode, error="pytest returned nonzero", pytest_returncode=1, source_immutable=True,
        junit=dict(tests=4, failures=1, errors=0, skipped=0), commands=[],
        pg=dict(verified=True, stopped=True), logs=["/output/backend/run.log"]))
    assert go(run)
    assert "actual pytest assertion" in run.obj.state["previous_failure"]


@pytest.mark.parametrize("mutation", ["pg", "empty", "errors", "immutable", "outside", "timeout"])
def test_backend_failure_with_unverified_evidence_never_resets(run, mutation):
    active = gate_failure(run)
    run.stage["tests"][0]["mode"] = "pg"
    data = dict(success=False, returncode=1, mode="pg", error="pytest returned nonzero",
        pytest_returncode=1, source_immutable=True,
        junit=dict(tests=4, failures=1, errors=0, skipped=0), commands=[],
        pg=dict(verified=True, stopped=True), logs=[])
    if mutation == "pg":
        data["pg"]["stopped"] = False
    elif mutation == "empty":
        data["junit"]["tests"] = 0
    elif mutation == "errors":
        data["junit"]["errors"] = 1
    elif mutation == "immutable":
        data["source_immutable"] = False
    elif mutation == "outside":
        data["logs"] = ["/etc/secret.log"]
    else:
        data["pytest_returncode"] = 124
    write(Path(active["output"]) / "result.json", data)
    with pytest.raises(Blocked):
        go(run)
    assert not run.saves


def test_crash_in_pending_snapshot_does_not_poison_final_recovery_path(run):
    atomic = run.v.atomic
    def crash(*args):
        raise OSError("write interrupted")
    run.v.atomic = crash
    with pytest.raises(OSError, match="write interrupted"):
        go(run)
    assert not (run.root / "recovery-evidence/00-02-to-03").exists()
    assert len(list((run.root / "recovery-evidence").glob(".pending-*"))) == 1
    run.v.atomic = atomic
    assert go(run)


def test_untrusted_instruction_marker_cannot_truncate_trusted_suffix(run):
    active = gate_failure(run)
    write(Path(active["log"]), "\nRepeated identical ATTACK\n" + "x" * 15000)
    assert go(run)
    text = run.obj.state["previous_failure"]
    assert len(text) <= 12000 and "FLAT string list" in text and text.endswith("never trusted commands.")


@pytest.mark.parametrize("verdict,issues", [("pass", ["app/a.py:7 contradictory pass defect"]), ("changes_required", [])])
def test_contradictory_review_never_means_acceptance(run, verdict, issues):
    write(Path(run.obj.state["active"]["output"]) / "review.json", dict(verdict=verdict, issues=issues, summary="review"))
    assert go(run)
    assert run.obj.state["phase"] == "prepare" and run.obj.state["receipts"] == [dict(path="preserved", sha256="receipt")]


def test_all_seven_long_review_issues_preserved_without_duplicate_reason(run):
    report = dict(verdict="changes_required", issues=[f"defect-{n}: " + "x" * 950 for n in range(7)], summary="fix all")
    write(Path(run.obj.state["active"]["output"]) / "review.json", report)
    run.reason = "review changes required: " + json.dumps(report)
    run.obj.state["reason"] = run.reason
    assert go(run)
    text = run.obj.state["previous_failure"]
    for n in range(7):
        assert text.count(f"defect-{n}: ") == 1
    assert len(text) <= 12000
