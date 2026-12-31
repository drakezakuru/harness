"""A06: instrument the real S write and reopen without replaying it."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.crash_recovery import recover_interrupted_session
from sqwidix.loop import resume_task, run_task
from sqwidix.session import MemorySession, Session
from sqwidix.write_journal import WriteJournal


@pytest.fixture
def project(tmp_path):
    cfg = make_config(tmp_path)
    data = json.loads((Path(__file__).resolve().parents[2] / "checks/fixtures/direct-s.json").read_text())
    target = Path(cfg.workspace.root) / "calc.py"
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(data["before"])
    model = FakeModel([act("write", path="calc.py", content=data["after"]), act("finish", summary="ok")])
    return cfg, data, target, model


def _rows(session):
    return [json.loads(line) for line in (session.dir / "session.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("fail_at", ["request", "running", "completed", "failed"])
def test_journal_refusal_never_reaches_model_finish(project, monkeypatch, fail_at):
    cfg, data, target, model = project
    if fail_at == "failed":
        model = FakeModel([act("edit", path="calc.py", search="absent", replace="x"), act("finish", summary="ok")])
    append = Session._append_jsonl
    refused = []

    def refuse(self, name, record):
        if (record.get("kind") == "tool_request" and fail_at == "request") or (
                record.get("kind") == "tool_intent" and record["status"] == fail_at):
            refused.append(fail_at)
            raise OSError("synthetic journal refusal")
        return append(self, name, record)

    monkeypatch.setattr(Session, "_append_jsonl", refuse)
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, data["goal"], "s-refusal")
    assert refused == [fail_at]
    assert report.partial and report.stop_reason != "finish"
    assert len(model.calls) == 1
    assert target.read_text() == data["after" if fail_at == "completed" else "before"]
    session = Session(Path(cfg.session.dir), "s-refusal")
    assert [r["status"] for r in session.read_tool_intents()] == (
        ["running"] if fail_at in {"completed", "failed"} else [])


@pytest.mark.parametrize("phase", ["before", "after", "result", "sync", "versions", "binding"])
def test_write_journal_failure_stops_attempt(project, monkeypatch, phase):
    cfg, data, target, model = project
    session = Session(Path(cfg.session.dir), "s-disk")
    original, append, sync = WriteJournal._append, Session._append_jsonl, os.fsync
    refused = []

    def fail():
        refused.append(phase)
        raise OSError("synthetic disk refusal")

    def journal(self, entry):
        if entry.phase == phase:
            fail()
        return original(self, entry)

    def result(self, name, row):
        if phase == "binding" and row.get("kind") == "tool_write_binding":
            fail()
        if phase == "result" and row.get("tool") == "write" and row.get("ok"):
            fail()
        return append(self, name, row)

    def barrier(fd):
        path = session.dir / "session.jsonl"
        if phase == "sync" and path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            if _rows(session)[-1].get("status") == "running":
                fail()
        return sync(fd)

    if phase == "versions":
        monkeypatch.setattr(WriteJournal, "_save_versions", lambda *_: fail())
    monkeypatch.setattr(WriteJournal, "_append", journal)
    monkeypatch.setattr(Session, "_append_jsonl", result)
    monkeypatch.setattr(os, "fsync", barrier)
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, data["goal"], session.id)
    assert refused == [phase]
    assert report.partial and len(model.calls) == 1
    assert target.read_text() == data["after" if phase in {"after", "result"} else "before"]
    assert all(r["status"] != "completed" for r in session.read_tool_intents())


def test_second_intent_uses_shared_journal_revision(project):
    cfg, data, target, _ = project
    session = Session(Path(cfg.session.dir), "s-pair")
    revisions = []
    model = FakeModel([act("write", path="calc.py", content=data["after"]),
                       act("write", path="test_calc.py", content=data["test"] + data["boundaries"]),
                       act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), before_write=lambda _: revisions.append(WriteJournal(session.dir).revision))
    assert run_task(cfg, deps, data["goal"], session.id).stop_reason == "finish"
    first, done, second, end = session.read_tool_intents()
    assert first["intent_id"] == done["intent_id"] != second["intent_id"] == end["intent_id"]
    assert first["attempt_id"] == second["attempt_id"]
    assert revisions[0] is None and revisions[1]
    assert second["working_revision"] == end["working_revision"] == revisions[1]
    assert (target.parent / "test_calc.py").read_text() == data["test"] + data["boundaries"]
    assert (session.dir / "session.jsonl").stat().st_mode & 0o777 == 0o600


def test_ephemeral_and_legacy_intents(tmp_path):
    session = MemorySession(tmp_path, "s-memory")
    args = dict(intent_id="one", tool="intent:write", status="running")
    assert "attempt_id" not in session.record_tool_intent(**args)
    with pytest.raises(ValueError):
        session.record_tool_intent(**args, attempt_id="attempt")
    session.record_tool_intent(**args, attempt_id="attempt", working_revision="initial")
    assert session.read_tool_intents()[-1]["working_revision"] == "initial"
    assert not session.dir.exists()


@pytest.mark.parametrize("cut", ["before", "after", "confirmed"])
def test_s_intent_at_effect_and_two_reopens(project, monkeypatch, cut):
    cfg, data, target, model = project
    base = Path(cfg.session.dir)
    observed, writes = [], []
    record = Session.record_tool_intent

    def before(rel):
        observed.extend(_rows(Session(base, "s-cut")))
        assert target.read_text() == data["before"]
        if cut == "before":
            raise SystemExit("before")

    def after(rel):
        writes.append(rel)
        if cut == "after":
            raise SystemExit("after")

    def confirmed(self, **kwargs):
        row = record(self, **kwargs)
        if cut == "confirmed" and kwargs["status"] == "completed":
            raise SystemExit("confirmed")
        return row

    monkeypatch.setattr(Session, "record_tool_intent", confirmed)
    deps, _ = make_deps(model, FakeBridge(), before_write=before, write_observer=after)
    with pytest.raises(SystemExit, match=cut):
        run_task(cfg, deps, data["goal"], "s-cut")
    request, running = [r for r in observed if r.get("kind") in {"tool_request", "tool_intent"}]
    assert request["kind"] == "tool_request" and running["status"] == "running"
    attempt = next(r["attempt_id"] for r in observed if r.get("kind") == "agent_started")
    original = hashlib.sha256(data["before"].encode()).hexdigest()
    for row in (request, *Session(base, "s-cut").read_tool_intents()):
        assert row["intent_id"] == running["intent_id"] and row["attempt_id"] == attempt
        assert row["working_revision"] == "initial" and row["file_evidence"]["sha256"] == original
        assert "def price" not in json.dumps(row)
    expected = data["before" if cut == "before" else "after"]
    identity = target.stat()
    for _ in range(2):
        reopened = Session(base, "s-cut")
        recovery = recover_interrupted_session(reopened)
        assert not recovery.auto_replayed
        assert reopened.read_tool_intents()[-1]["attempt_id"] == attempt
        assert bool(recovery.injected_markers) == (cut != "confirmed")
        assert [r["status"] for r in reopened.read_tool_intents()] == [
            "running", "completed" if cut == "confirmed" else "interrupted"]
    reader = FakeModel([act("read", path="calc.py"), act("finish", summary="inspected")])
    resumed, _ = make_deps(reader, FakeBridge(), write_observer=after)
    assert resume_task(cfg, resumed, "s-cut").stop_reason == "finish"
    assert len(reader.calls) == 2
    assert writes == ([] if cut == "before" else ["calc.py"])
    assert target.read_text() == expected
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (identity.st_ino, identity.st_mtime_ns)


@pytest.mark.parametrize("case", [
    "write", "edit", "created", "changed", "missing", "before_only", "wrong_attempt", "duplicate", "shared_seq", "symlink",
])
def test_resume_checks_bound_receipt_and_refuses_uncertain_replay(project, case, monkeypatch):
    cfg, data, target, model = project
    session = Session(Path(cfg.session.dir), "s-reconcile")
    if case == "edit":
        model = FakeModel([act("edit", path="calc.py", search=data["before"], replace=data["after"])])
    if case == "created":
        target.unlink()

    def stop(*_):
        raise SystemExit("cut")

    if case == "before_only":
        original = WriteJournal._append

        def cut_before_receipt(self, row):
            if row.phase == "after":
                stop()
            original(self, row)

        monkeypatch.setattr(WriteJournal, "_append", cut_before_receipt)
    deps, _ = make_deps(model, FakeBridge(), write_observer=stop)
    with pytest.raises(SystemExit, match="cut"):
        run_task(cfg, deps, data["goal"], session.id)
    assert target.read_text() == data["after"]
    if case == "changed":
        target.write_text("# changed outside the session\n")
    if case == "missing":
        target.unlink()
    if case == "symlink":
        outside = target.parent.parent / "outside.py"
        target.rename(outside)
        target.symlink_to(outside)
    if case in {"wrong_attempt", "duplicate", "shared_seq"}:
        rows = _rows(session)
        binding = next(r for r in rows if r.get("kind") == "tool_write_binding")
        if case == "duplicate":
            rows.append(binding)
        elif case == "shared_seq":
            rows.append({**binding, "intent_id": "other"})
        else:
            binding["attempt_id"] = "different"
        (session.dir / "session.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    confirmed = case in {"write", "edit", "created"}
    identity = target.stat() if target.exists() else None
    actions = [act("read", path="calc.py")]
    if not confirmed:
        actions.append(act("write", path="calc.py", content="blind replay"))
    actions.append(act("finish", summary="inspected"))
    reader = FakeModel(actions)
    resumed, _ = make_deps(reader, FakeBridge())
    report = resume_task(cfg, resumed, session.id)
    assert report.stop_reason == "finish" and report.partial == (not confirmed)
    marker = "reconciled_write" if confirmed else "unknown_outcome"
    assert marker in json.dumps(reader.calls[0])
    if not confirmed:
        assert "ручная сверка" in report.limitations
        assert len(reader.calls) == 3
    for _ in range(2):
        reopened = Session(Path(cfg.session.dir), session.id)
        recovery = recover_interrupted_session(reopened, workspace=target.parent, journal=WriteJournal(reopened.dir))
        assert not recovery.auto_replayed and bool(recovery.injected_markers) == (not confirmed)
        start, last = reopened.read_tool_intents()
        assert last["intent_id"] == start["intent_id"]
        assert last["status"] == ("completed" if confirmed else "interrupted")
        assert last["outcome"] == marker
    if identity is None:
        assert not target.exists()
    else:
        assert (target.stat().st_ino, target.stat().st_mtime_ns) == (identity.st_ino, identity.st_mtime_ns)
