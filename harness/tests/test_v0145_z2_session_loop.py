"""0.1.4.5 Z2-SESSION-LOOP: приватные файлы сессии, отказы пола в non-interactive,
факты summary card, единый источник предупреждения о повторах, дефолт skills.root."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.config import Config, ConfigError, SkillsConfig
from sqwidix.jev import JevLog
from sqwidix.limits import Limits, child_limits
from sqwidix.loop import run_task
from sqwidix.session import Session, harden_session_dir


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _rows(cfg, sid: str, kind: str | None = None) -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return rows if kind is None else [row for row in rows if row.get("kind") == kind]


def _workspace(cfg) -> Path:
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _seen(model: FakeModel, needle: str) -> int:
    """Сколько раз текст попал в контекст модели как отдельное сообщение (по последнему вызову)."""
    if not model.calls:
        return 0
    return sum(needle in str(m.get("content", "")) for m in model.calls[-1])


# --- W045-03: права файлов и каталогов сессии ------------------------------------------------

def test_new_session_files_are_0600_and_dirs_0700(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="hello.py", content="def add(a, b):\n    return a - b\n"),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "fix add", "perm")
    assert report.stop_reason == "finish"
    sdir = Path(cfg.session.dir) / "perm"
    assert _mode(Path(cfg.session.dir)) == 0o700
    seen_files = set()
    for root, _dirs, files in os.walk(sdir):
        assert _mode(Path(root)) == 0o700, root
        for name in files:
            path = Path(root) / name
            if path.is_symlink():
                continue
            seen_files.add(path.relative_to(sdir).as_posix())
            assert _mode(path) == 0o600, (path, oct(_mode(path)))
    assert {"session.jsonl", "transcript.jsonl", "writes.jsonl", "summary-card.json"} <= seen_files
    assert (sdir / "versions").is_dir() and (sdir / "artifacts").is_dir()


def test_jev_log_is_created_0600_and_refuses_symlink(tmp_path):
    path = tmp_path / "s" / "jev.log"
    log = JevLog(path)
    log.write({"event": "x"})
    assert _mode(path) == 0o600 and _mode(path.parent) == 0o700
    target = tmp_path / "victim.txt"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "s" / "link.log"
    link.symlink_to(target)
    with pytest.raises(OSError):
        JevLog(link).write({"event": "y"})
    assert target.read_text(encoding="utf-8") == "keep"


def test_session_journal_append_does_not_follow_symlink(tmp_path):
    session = Session(tmp_path / "sessions", "s1").create()
    target = tmp_path / "victim.txt"
    target.write_text("keep", encoding="utf-8")
    (session.dir / "transcript.jsonl").symlink_to(target)
    with pytest.raises(OSError):
        session.append_transcript({"role": "x", "content": "y"})
    assert target.read_text(encoding="utf-8") == "keep"


def _private_journal_fixture(tmp_path: Path, sid: str, initial: bytes | None):
    base = tmp_path / "sessions"
    base.mkdir(mode=0o700)
    os.chmod(base, 0o700)
    sdir = base / sid
    sdir.mkdir(mode=0o700)
    os.chmod(sdir, 0o700)
    journal = sdir / "session.jsonl"
    if initial is not None:
        journal.write_bytes(initial)
        os.chmod(journal, 0o600)
    return base, sdir, journal


def test_session_journal_append_separates_valid_no_lf_tail_and_keeps_seq(tmp_path):
    first = b'{"kind":"start","task":"old"}'
    base, sdir, journal = _private_journal_fixture(tmp_path, "tail-valid", first)
    transcript = sdir / "transcript.jsonl"
    transcript.write_bytes(b'{"role":"user","content":"old"}')
    os.chmod(transcript, 0o600)

    session = Session(base, "tail-valid")
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read", "note": "next"})
    raw = journal.read_bytes()
    assert raw.startswith(first + b"\n")
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) == 3
    assert json.loads(lines[0].decode("utf-8")) == {"kind": "start", "task": "old"}
    assert json.loads(lines[1].decode("utf-8"))["note"] == "next"
    assert seen == [2]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700

    session.append_transcript({"role": "assistant", "content": "reply"})
    tlines = transcript.read_bytes().split(b"\n")
    assert tlines[-1] == b"" and len(tlines) == 3
    assert json.loads(tlines[0].decode("utf-8")) == {"role": "user", "content": "old"}
    assert json.loads(tlines[1].decode("utf-8")) == {"role": "assistant", "content": "reply"}
    assert _mode(transcript) == 0o600


def test_session_journal_append_keeps_torn_corrupt_tail_and_separates_new_row(tmp_path):
    before = b'{"kind":"start","task":"safe"}\n{"kind":"step","task":"TORN_TAIL'
    base, sdir, journal = _private_journal_fixture(tmp_path, "torn-tail", before)
    synth_key = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    session = Session(base, "torn-tail")
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1,
                         "note": "Authorization: Bearer " + synth_key})
    raw = journal.read_bytes()
    assert raw.startswith(before + b"\n") and raw[:len(before)] == before
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) == 4
    assert lines[0] == b'{"kind":"start","task":"safe"}'
    assert lines[1] == b'{"kind":"step","task":"TORN_TAIL'
    with pytest.raises(ValueError):
        json.loads(lines[1].decode("utf-8"))
    row = json.loads(lines[2].decode("utf-8"))
    assert row["kind"] == "step" and row["note"].endswith("[секрет вырезан]")
    assert synth_key not in raw.decode("utf-8")
    assert seen == [3]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700


@pytest.mark.parametrize("initial", [None, b"", b'{"kind":"start","task":"ok"}\n'])
def test_session_journal_append_does_not_prepend_lf_when_missing_empty_or_terminated(tmp_path, initial):
    base, sdir, journal = _private_journal_fixture(tmp_path, "plain", initial)
    session = Session(base, "plain")
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read"})
    raw = journal.read_bytes()
    assert not raw.startswith(b"\n")
    if initial:
        assert raw.startswith(initial)
    old_lines = 0 if not initial else initial.count(b"\n") + (0 if initial.endswith(b"\n") else 1)
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) - 1 == old_lines + 1 and b"" not in lines[:-1]
    assert json.loads(lines[-2].decode("utf-8"))["kind"] == "step"
    assert seen == [old_lines + 1]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700


def test_resume_hardens_old_session_and_journals_one_event(tmp_path):
    base = tmp_path / "sessions"
    sdir = base / "old"
    (sdir / "artifacts").mkdir(parents=True)
    (sdir / "versions").mkdir()
    for d in (sdir, sdir / "artifacts", sdir / "versions"):
        os.chmod(d, 0o755)
    (sdir / "session.jsonl").write_text(json.dumps({"kind": "start", "task": "t"}) + "\n", encoding="utf-8")
    (sdir / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    (sdir / "jev.log").write_text("{}\n", encoding="utf-8")
    (sdir / "artifacts" / "a.txt").write_text("a", encoding="utf-8")
    for f in ("session.jsonl", "transcript.jsonl", "jev.log", "artifacts/a.txt"):
        os.chmod(sdir / f, 0o644)
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    os.chmod(outside, 0o644)
    (sdir / "link.txt").symlink_to(outside)

    Session(base, "old").create()

    for d in (sdir, sdir / "artifacts", sdir / "versions"):
        assert _mode(d) == 0o700
    for f in ("session.jsonl", "transcript.jsonl", "jev.log", "artifacts/a.txt"):
        assert _mode(sdir / f) == 0o600, f
    assert _mode(outside) == 0o644  # симлинк не разыменовывается
    rows = [json.loads(line) for line in (sdir / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    fixed = [row for row in rows if row.get("kind") == "permissions_fixed"]
    assert len(fixed) == 1 and fixed[0]["count"] == 7

    Session(base, "old").create()  # второй resume: исправлять нечего, событие не дублируется
    rows = [json.loads(line) for line in (sdir / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len([row for row in rows if row.get("kind") == "permissions_fixed"]) == 1
    assert harden_session_dir(sdir) == 0


def test_init_local_creates_private_sessions_dir(tmp_path):
    from sqwidix.local_mode import init_local

    sessions = tmp_path / "proj" / ".harness" / "sessions"
    init_local(config_path=tmp_path / "proj" / "harness.toml", workspace=str(tmp_path / "proj" / "work"),
               sessions=str(sessions))
    assert _mode(sessions) == 0o700
    os.chmod(sessions, 0o755)
    init_local(config_path=tmp_path / "proj" / "harness.toml", workspace=str(tmp_path / "proj" / "work"),
               sessions=str(sessions))
    assert _mode(sessions) == 0o700


# --- W045-05: отказ пола в --non-interactive -------------------------------------------------

def test_non_interactive_floor_denial_is_an_observation_not_a_stop(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    model = FakeModel([
        act("write", path="../escape.txt", content="x"),
        act("write", path="ok.txt", content="inside"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny1")
    assert report.stop_reason == "finish"
    assert not (tmp_path / "escape.txt").exists()  # отказанное действие не исполнено
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "inside"
    observation = model.calls[1][-1]["content"]
    assert observation.startswith("denied: ") and "вне рабочей папки" in observation
    denied = _rows(cfg, "deny1", "floor_denied")
    assert [(r["step"], r["count"], r["limit"]) for r in denied] == [(1, 1, 2)]


def test_non_interactive_stops_after_denied_in_row(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="../a.txt", content="x"),
        act("edit", path="../b.txt", search="a", replace="b"),
        act("finish", summary="не должен дойти"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny2")
    assert report.stop_reason == "permission_required" and report.steps == 2
    assert len(model.calls) == 2
    assert not (tmp_path / "a.txt").exists() and not (tmp_path / "b.txt").exists()


def test_denied_in_row_one_keeps_the_old_immediate_stop(tmp_path):
    cfg = make_config(tmp_path, limits={"denied_in_row": 1})
    _workspace(cfg)
    model = FakeModel([act("edit", path="../a.txt", search="a", replace="b"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny3")
    assert report.stop_reason == "permission_required" and report.steps == 1


def test_a_successful_step_resets_the_denial_streak(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="../a.txt", content="x"),
        act("write", path="in.txt", content="1"),
        act("write", path="../b.txt", content="y"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny4")
    assert report.stop_reason == "finish"
    assert [r["count"] for r in _rows(cfg, "deny4", "floor_denied")] == [1, 1]


def test_secret_floor_denial_is_observed_and_secret_reason_kept_on_stop(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    model = FakeModel([act("read", path=".env"), act("read", path=".env.local"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny5")
    assert model.calls[1][-1]["content"].startswith("denied: ")
    assert "TOKEN=x" not in json.dumps(model.calls)
    assert report.stop_reason == "secret_required" and report.steps == 2


def test_non_interactive_careful_question_still_stops(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    model = FakeModel([act("write", path="in.txt", content="1"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True, approval_mode="careful")
    report = run_task(cfg, deps, "t", "careful")
    assert report.stop_reason == "permission_required" and report.steps == 1
    assert not (ws / "in.txt").exists()
    assert _rows(cfg, "careful", "floor_denied") == []


def test_interactive_floor_refusal_is_unchanged(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    asked: list[str] = []
    model = FakeModel([act("write", path="../a.txt", content="x"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), confirm=lambda label, reason: asked.append(reason) or False)
    report = run_task(cfg, deps, "t", "inter")
    assert report.stop_reason == "finish" and asked
    assert "Владелец не разрешил" in model.calls[1][-1]["content"]
    assert _rows(cfg, "inter", "floor_denied") == []


@pytest.mark.parametrize("bad", [0, 11, "2", True, 1.5])
def test_denied_in_row_is_validated(tmp_path, bad):
    with pytest.raises(ConfigError, match="denied_in_row"):
        make_config(tmp_path, limits={"denied_in_row": bad})


def test_denied_in_row_default_and_child_minimum(tmp_path):
    assert make_config(tmp_path).limits.denied_in_row == 2 == Limits().denied_in_row
    assert child_limits(Limits(denied_in_row=3), Limits(denied_in_row=1)).denied_in_row == 1


# --- W045-06: summary card из журнала записей -----------------------------------------------

def test_summary_card_changes_and_evidence_come_from_the_session(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="hello.py", content="def add(a, b):\n    return a - b\n"),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("read", path="hello.py"),
        act("finish", summary="fixed add()"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "fix", "card").stop_reason == "finish"
    card = json.loads((Path(cfg.session.dir) / "card" / "summary-card.json").read_text(encoding="utf-8"))
    assert card["version"] == 1
    assert card["changes"] == ["hello.py: create (+2 -0)"]
    assert len(card["evidence"]) == 1 and "read" in card["evidence"][0] and "hello.py" in card["evidence"][0]


def test_summary_card_counts_edit_lines_against_the_pre_session_version(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    model = FakeModel([
        act("edit", path="a.txt", search="two", replace="TWO\nTWO-B"),
        act("finish", summary="done", report={"changes": ["подправил a.txt"]}),
    ])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "t", "card2").stop_reason == "finish"
    card = json.loads((Path(cfg.session.dir) / "card2" / "summary-card.json").read_text(encoding="utf-8"))
    assert card["changes"] == ["a.txt: edit (+2 -1)", "подправил a.txt"]
    assert card["evidence"]  # записи были — пустой список недопустим


def test_summary_card_without_writes_keeps_empty_lists(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "a.txt").write_text("x", encoding="utf-8")
    model = FakeModel([act("read", path="a.txt"), act("finish", summary="только чтение")])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "t", "card3").stop_reason == "finish"
    card = json.loads((Path(cfg.session.dir) / "card3" / "summary-card.json").read_text(encoding="utf-8"))
    assert card["changes"] == [] and card["evidence"] == []


def test_changes_from_a_broken_journal_are_empty(tmp_path):
    from sqwidix.summary_cards import changes_from_write_journal

    (tmp_path / "writes.jsonl").write_text("{not json\n", encoding="utf-8")
    assert changes_from_write_journal(tmp_path) == []
    assert changes_from_write_journal(tmp_path / "missing") == []


# --- W045-07: один источник предупреждения и точный шаг остановки ---------------------------

WARN = "Повтор одного и того же действия read"
GUARD = "Обнаружен повтор действий без прогресса"


@pytest.mark.parametrize("n", [2, 3, 5])
def test_nth_identical_action_warns_once_and_next_one_stops_before_running(tmp_path, n):
    cfg = make_config(tmp_path, limits={"repeated_actions": n, "no_progress_steps": 40})
    ws = _workspace(cfg)
    (ws / "a.txt").write_text("same", encoding="utf-8")
    model = FakeModel([act("read", path="a.txt")] * (n + 3))
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", f"rep{n}")
    assert report.stop_reason == "repeat_guard"
    assert report.steps == n + 1  # N+1-е одинаковое действие — остановка
    assert len(model.calls) == n + 1
    executed = [r for r in _rows(cfg, f"rep{n}") if r.get("action") == "read" and "note" in r]
    assert len(executed) == n  # N+1-е не исполнено
    assert _seen(model, WARN) == 1 and _seen(model, GUARD) == 0
    warn_rows = [r for r in _rows(cfg, f"rep{n}", "repeated_action") if not r.get("stop")]
    stop_rows = [r for r in _rows(cfg, f"rep{n}", "repeated_action") if r.get("stop")]
    assert [(r["step"], r["count"]) for r in warn_rows] == [(n, n)]
    assert [(r["step"], r["count"]) for r in stop_rows] == [(n + 1, n + 1)]


def test_run3_scenario_reads_stop_at_the_fourth_repeat(tmp_path):
    """USAGE-LOG шаг 7: write → read → edit → 4×read при repeated_actions=3."""
    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    _workspace(cfg)
    model = FakeModel([
        act("write", path="hello.py", content="def add(a, b):\n    return a - b\n"),
        act("read", path="hello.py"),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("read", path="hello.py"), act("read", path="hello.py"),
        act("read", path="hello.py"), act("read", path="hello.py"),
        act("finish", summary="fixed"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "run3")
    assert report.stop_reason == "repeat_guard" and report.steps == 7
    assert _seen(model, WARN) == 1 and _seen(model, GUARD) == 0


def test_wait_children_polling_is_not_stopped_by_the_identical_counter(tmp_path):
    from sqwidix.loop import REPEAT_STOP, REPEAT_STOP_EXEMPT

    assert "wait_children" in REPEAT_STOP_EXEMPT and REPEAT_STOP


# --- W045-14: дефолт skills.root -------------------------------------------------------------

def test_default_skills_root_is_empty_and_dump_has_no_owner_paths():
    from sqwidix.config_dump import dump_json, dump_toml
    from sqwidix.skills_kb import SKILLDEX_DEFAULT

    assert SkillsConfig().root == "" == SKILLDEX_DEFAULT and SkillsConfig().enabled is False
    for text in (dump_toml(Config()), dump_json(Config())):
        assert "/home/ubuntu" not in text and "skilldex-all-skills" not in text


def test_empty_skills_root_is_disabled_and_never_indexed(tmp_path):
    from sqwidix.skills_kb import SkillIndex, SkillIndexError, attach_skills

    cfg = make_config(tmp_path, skills={"enabled": True, "root": ""})
    assert cfg.skills.enabled is False
    assert SkillsConfig(enabled=True, root="  ").enabled is False
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    forced = replace(cfg, skills=replace(cfg.skills, root=""))
    assert attach_skills(msgs, forced, "task") == msgs
    with pytest.raises(SkillIndexError):
        SkillIndex.build("")
    report_cfg = make_config(tmp_path, skills={"enabled": True, "root": str(tmp_path / "skills")})
    assert report_cfg.skills.enabled is True
