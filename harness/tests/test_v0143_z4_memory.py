from __future__ import annotations

import os
import stat

import pytest

from sqwidix.memory import MemoryDB
from sqwidix.memory_inbox import (
    AgentInbox,
    InboxDisabled,
    InboxError,
    MemoryInbox,
    handle_memory_inbox_command,
)
from sqwidix.memory_mirror import MANUAL_END, MANUAL_START, MemoryMirror, MemorySearch
from sqwidix.memory_runtime import MemoryRuntime

SECRET = "sk-" + "abcdefghijklmnopqrstuvwxyz0123456789"


@pytest.fixture
def db(tmp_path):
    d = MemoryDB(tmp_path / "m.sqlite3")
    yield d
    d.close()


def _inbox(tmp_path, db, enabled=True):
    return MemoryInbox(tmp_path / "inbox", db, skills_dir=tmp_path / "skills", enabled=enabled)


def test_off_by_default(tmp_path, db):
    inbox = MemoryInbox(tmp_path / "inbox", db)
    assert inbox.enabled is False
    with pytest.raises(InboxDisabled):
        inbox.agent_api().propose("x y")
    assert not (tmp_path / "inbox").exists()
    rt = MemoryRuntime(db_path=tmp_path / "rt.sqlite3")
    assert rt.inbox.enabled is False
    rt.close()


def test_agent_api_is_propose_only(tmp_path, db):
    api = _inbox(tmp_path, db).agent_api()
    assert isinstance(api, AgentInbox)
    public = {n for n in dir(api) if not n.startswith("_")}
    assert public == {"propose", "propose_skill"}
    pid = api.propose("uses pytest")
    assert db.facts("default") == ()
    assert pid


def test_permissions_and_redaction(tmp_path, db):
    inbox = _inbox(tmp_path, db)
    pid = inbox.agent_api().propose(f"key is {SECRET}", reason="r")
    sid = inbox.agent_api().propose_skill("my-skill", "desc", f"token {SECRET}")
    assert stat.S_IMODE(os.stat(inbox.root).st_mode) == 0o700
    patch = inbox.root / f"{pid}.patch"
    skill = inbox.root / sid / "SKILL.md"
    for f in (patch, skill):
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
        assert SECRET not in f.read_text()
    assert stat.S_IMODE(os.stat(inbox.root / sid).st_mode) == 0o700


def test_dry_run_approve_reject_fact(tmp_path, db):
    inbox = _inbox(tmp_path, db)
    a, b = (inbox.agent_api().propose(t) for t in ("uses ruff", "likes tabs"))
    dr = inbox.dry_run(a)
    assert dr.would_change and db.facts("default") == ()
    assert len(inbox.list()) == 2
    inbox.approve(a)
    assert [f.text for f in db.facts("default")] == ["uses ruff"]
    inbox.reject(b)
    assert inbox.list() == []
    assert len(db.facts("default")) == 1
    with pytest.raises(InboxError):
        inbox.approve(a)
    assert not inbox.dry_run(inbox.agent_api().propose("uses ruff")).would_change


def test_skill_flow(tmp_path, db):
    inbox = _inbox(tmp_path, db)
    sid = inbox.agent_api().propose_skill("deploy", "how to deploy", "steps")
    assert inbox.dry_run(sid).would_change
    assert not (tmp_path / "skills").exists()
    inbox.approve(sid)
    assert "steps" in (tmp_path / "skills" / "deploy" / "SKILL.md").read_text()
    with pytest.raises(InboxError):
        inbox.agent_api().propose_skill("../evil", "d", "b")


def test_command_handler(tmp_path, db):
    inbox = _inbox(tmp_path, db)
    pid = inbox.agent_api().propose("fact one")
    assert pid in handle_memory_inbox_command(inbox, "list")
    assert "would add" in handle_memory_inbox_command(inbox, f"dry-run {pid}")
    assert handle_memory_inbox_command(inbox, f"approve {pid}").startswith("added")
    assert handle_memory_inbox_command(inbox, "list") == "inbox is empty"
    assert handle_memory_inbox_command(inbox, "show ../x").startswith("error")


def test_mirror_round_trip_and_manual_preserved(tmp_path, db):
    db.add_fact("default", "uses ruff")
    path = tmp_path / "MEMORY.md"
    m = MemoryMirror(db, "default", path)
    text = m.export()
    assert "- uses ruff" in text and MANUAL_START in text
    manual = f"{MANUAL_START}\n- never delete prod\n{MANUAL_END}"
    path.write_text(text.replace(f"{MANUAL_START}\n{MANUAL_END}", manual))
    # user edits managed block by hand, plus new fact in db
    path.write_text(path.read_text().replace("- uses ruff", "- uses ruff\n- likes tabs"))
    db.add_fact("default", "uses uv")
    res = m.import_additive()
    assert res.added == 1 and res.skipped == 1
    m.export()
    out = path.read_text()
    assert manual in out
    assert "- likes tabs" in out and "- uses uv" in out
    # additive import never removes: delete line from file, db keeps it
    path.write_text(out.replace("- uses uv\n", ""))
    m.import_additive()
    assert "uses uv" in {f.text for f in db.facts("default")}
    # manual rules not imported into the DB
    assert "never delete prod" not in {f.text for f in db.facts("default")}


def test_mirror_preserves_text_outside_markers_and_redacts(tmp_path, db):
    db.add_fact("default", f"token {SECRET}")
    path = tmp_path / "MEMORY.md"
    path.write_text("# My notes\nhand written\n")
    MemoryMirror(db, "default", path).export()
    out = path.read_text()
    assert "hand written" in out and SECRET not in out
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_search_fts_and_like_fallback(tmp_path, db):
    for t in ("uses ruff for lint", "likes tabs", "deploys with docker"):
        db.add_fact("default", t)
    db.add_fact("other", "ruff other user")
    for force in (False, True):
        s = MemorySearch(db, "default", force_like=force)
        assert [f.text for f in s.search("ruff")] == ["uses ruff for lint"]
        assert [f.text for f in s.search("docker deploys")] == ["deploys with docker"]
        assert s.search("") == ()
        assert s.search("nothing") == ()
        assert s.search('ruff" OR "tabs') == ()
        with pytest.raises(ValueError):
            s.search("ruff", limit=0)


def test_inbox_archive_status_and_normalized_dry_run(tmp_path, db):
    inbox = _inbox(tmp_path, db)
    p1 = inbox.agent_api().propose("uses ruff", reason=f"because {SECRET}")
    assert SECRET not in (inbox.root / f"{p1}.patch").read_text(encoding="utf-8")
    p2 = inbox.agent_api().propose("likes tabs")
    inbox.approve(p1)
    inbox.reject(p2)
    assert inbox.list() == []
    assert [p.id for p in inbox.list(status="approved")] == [p1]
    assert [p.id for p in inbox.list(status="rejected")] == [p2]
    # Normalized duplicate check in dry_run
    p3 = inbox.agent_api().propose("Uses RUFF!")
    assert not inbox.dry_run(p3).would_change


def test_skill_duplicate_and_empty_body(tmp_path, db):
    inbox = _inbox(tmp_path, db)
    with pytest.raises(InboxError):
        inbox.agent_api().propose_skill("empty-skill", "desc", "   ")
    s1 = inbox.agent_api().propose_skill("lint", f"desc {SECRET}", "run ruff")
    assert SECRET not in (inbox.root / s1 / "SKILL.md").read_text(encoding="utf-8")
    inbox.approve(s1)
    s2 = inbox.agent_api().propose_skill("lint", "desc2", "run ruff again")
    assert not inbox.dry_run(s2).would_change
    with pytest.raises(InboxError):
        inbox.approve(s2)


def test_mirror_edge_cases_and_runtime_integration(tmp_path):
    rt = MemoryRuntime(
        db_path=tmp_path / "rt.sqlite3",
        inbox_enabled=True,
        inbox_dir=tmp_path / "inbox",
        skills_dir=tmp_path / "skills",
    )
    try:
        mirror = rt.mirror(tmp_path / "MEMORY.md")
        res0 = mirror.import_additive()
        assert res0.added == 0 and res0.skipped == 0
        pid = rt.inbox.agent_api().propose("uses python stdlib")
        rt.inbox.approve(pid)
        mirror.export()
        # Hand-edit managed block with a synthetic secret; import_additive must redact it
        path = tmp_path / "MEMORY.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "- uses python stdlib",
                f"- uses python stdlib\n- api key {SECRET}",
            ),
            encoding="utf-8",
        )
        res = mirror.import_additive()
        assert res.added == 1 and res.skipped == 1
        all_texts = [f.text for f in rt.db.facts("default")]
        assert all(SECRET not in t for t in all_texts)
        found = rt.search.search("python stdlib")
        assert [f.text for f in found] == ["uses python stdlib"]
    finally:
        rt.close()
