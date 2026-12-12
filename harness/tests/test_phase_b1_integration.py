"""B1-I: интеграция F-01/S133-10/S134-02 в действия, цикл, конфиг и CLI.

Проверяет: plan_split/plan_run только у корня в build-фазе и никогда у детей; plan_split
пишет только <session>/zones/; волновой runner мержит зоны; строгий [plan_split] без
токен-бюджетов и с round-trip config dump; finish блокируется открытыми критериями;
steer/reviewer повышают ревизию; spawn принимает S134-02-параметры; правило с `paths:`
не инжектится дважды при включённых инструкциях; `contains:<маркер>` требует маркер.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix import config_dump, modes
from sqwidix.actions import ACTIONS, ProtocolError, validate
from sqwidix.children import ROLES, ChildManager, ChildReport
from sqwidix.cli import main
from sqwidix.cli_parser import _build_parser
from sqwidix.config import ConfigError, parse
from sqwidix.loop import Deps, _build, resume_task, run_task, SteerItem
from sqwidix.limits import Limits
from sqwidix.session import Session
from sqwidix.zone_run import PlanSplitConfig

DOC = Path(__file__).resolve().parents[2] / "docs" / "harness" / "РАСШИРЕНИЯ.md"
FIXTURES = Path(__file__).with_name("fixtures")

WORK_PLAN = """## Задача
- [ ] **S100-01** · core · risk low · license MIT · source test
      files: a.py
- [ ] **S100-02** · core · risk low · license MIT · source test
      files: b.py
"""

ACCEPTANCE_PLAN = """## Задача
- [ ] **S100-01** · core · risk low · license MIT · source test
      files: a.py
      acceptance: tool:read, manual:owner
"""


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ("git", "-C", str(repo))
    assert subprocess.run([*git, "init", "-q"], check=False).returncode == 0
    assert subprocess.run(
        [*git, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "--allow-empty", "-qm", "base"],
        check=False,
    ).returncode == 0
    return repo


def _journal(cfg, sid: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- действия и документация ----------------------------------------------------------------------------
def test_plan_actions_exist_in_actions_and_docs():
    for name in ("plan_split", "plan_run"):
        assert name in ACTIONS and ACTIONS[name].handler == "loop"
    text = DOC.read_text(encoding="utf-8")
    assert "| `plan_split` | цикл |" in text
    assert "| `plan_run` | цикл |" in text
    assert "plan split" in text and "plan run" in text


def test_plan_actions_are_root_build_only(tmp_path):
    (tmp_path / "work").mkdir()
    cfg_off = make_config(tmp_path)
    cfg_on = make_config(tmp_path, plan_split={"enabled": True})
    deps = Deps(model=FakeModel([]), approval_mode="ultra", out=lambda _: None)

    def allowed(config, **kw):
        session = Session(Path(config.session.dir), "s1").create()
        loop = _build(config, Deps(model=deps.model, approval_mode="ultra", out=lambda _: None, **kw), session)
        return loop.allowed

    assert "plan_split" not in allowed(cfg_off)
    assert {"plan_split", "plan_run"} <= allowed(cfg_on)
    # CLI `plan run` opts in explicitly for one run when the config key is false.
    assert {"plan_split", "plan_run"} <= allowed(cfg_off, plan_split_enabled=True)
    # Plan phase: the only write there is plan_write.
    assert "plan_split" not in allowed(cfg_on, phase="plan")
    # read-only session never gets plan_run.
    assert "plan_run" not in allowed(cfg_on, permission_mode="read_only")


def test_plan_actions_are_not_available_to_children(tmp_path):
    (tmp_path / "work").mkdir()
    cfg = make_config(tmp_path, plan_split={"enabled": True})
    session = Session(Path(cfg.session.dir), "s1").create()
    root = _build(cfg, Deps(model=FakeModel([]), approval_mode="ultra", out=lambda _: None), session)
    rights = frozenset({"read", "write", "edit", "finish", "plan_split", "plan_run"})
    from sqwidix.loop import AgentLoop

    child = AgentLoop(root.s, agent_id="root.1", role="researcher", goal="read", depth=1, allowed=rights)
    assert "plan_split" not in child.allowed and "plan_run" not in child.allowed


# --- CLI ------------------------------------------------------------------------------------------------
def test_cli_plan_split_and_run_parsers():
    parser = _build_parser()
    split = parser.parse_args(["plan", "split", "--session", "s1", "--run-id", "zr-x", "--json"])
    assert (split.plan_cmd, split.session, split.run_id, split.json) == ("split", "s1", "zr-x", True)
    run = parser.parse_args(["plan", "run", "--session", "s1", "--run-id", "zr-x"])
    assert (run.plan_cmd, run.session, run.run_id) == ("run", "s1", "zr-x")


def test_cli_plan_split_writes_zones(tmp_path, capsys):
    repo = _repo(tmp_path)
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "plan").mkdir(parents=True)
    (session_dir / "plan" / "plan-1.md").write_text((FIXTURES / "zone-plan-worklike.md").read_text(encoding="utf-8"),
                                                    encoding="utf-8")
    config = tmp_path / "harness.toml"
    config.write_text(
        f"""[workspace]
root = "{repo}"
[session]
dir = "{tmp_path / 'sessions'}"
[plan_split]
enabled = true
[verification.allowlist]
pytest_planner = ["true"]
pytest_merge = ["true"]
pytest_acceptance = ["true"]
pytest_cli = ["true"]
pytest_store = ["true"]
pytest_wire = ["true"]
check_docs = ["true"]
guards = ["true"]
""",
        encoding="utf-8",
    )
    code = main(["plan", "split", "--session", "s1", "--config", str(config),
                 "--zone-map", str(FIXTURES / "zone-map.toml"), "--json"], environ={})
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["type"] == "plan.split.ready" and len(payload["zones"]) >= 6
    run_dir = session_dir / "zones" / payload["run_id"]
    assert (run_dir / "zones.json").is_file() and (run_dir / "PLAN.md").is_file()
    assert all((run_dir / zone["id"] / "BRIEF.md").is_file() for zone in payload["zones"])


# --- конфиг ---------------------------------------------------------------------------------------------
def test_plan_split_config_dump_round_trip_and_strict_keys(tmp_path):
    cfg = parse({
        "workspace": {"root": str(tmp_path / "w")},
        "session": {"dir": str(tmp_path / "s")},
        "plan_split": {"enabled": True, "parallel": 2, "max_zones": 4, "zone_steps": "off",
                       "zone_seconds": 120.0, "check_timeout_s": 60, "keep_worktrees": True,
                       "guard_checks": ["guards", "check_docs"], "base_clean_required": False},
    })
    dumped = config_dump.config_to_dict(cfg)
    assert dumped["plan_split"]["parallel"] == 2
    assert dumped["plan_split"]["guard_checks"] == ["guards", "check_docs"]
    again = parse(dumped)
    assert again.plan_split == cfg.plan_split
    toml_data = tomllib.loads(config_dump.dump_toml(cfg))
    assert toml_data["plan_split"]["zone_steps"] == "off"
    assert parse(toml_data).plan_split == cfg.plan_split

    for bad in ({"tokens": 10}, {"max_kb": 5}, {"context_kb": 5}, {"parallel": 4}, {"unknown": 1}):
        with pytest.raises(ConfigError, match="plan_split"):
            parse({"plan_split": bad})


# --- S133-10: finish-гейт и ревизии ---------------------------------------------------------------------
def _plan_phase(cfg, plan_text: str) -> None:
    deps = Deps(model=FakeModel([act("plan_write", plan=plan_text, summary="p")]), bridge=FakeBridge(),
                approval_mode="ultra", out=lambda _: None, phase="plan")
    first = run_task(cfg, deps, "план", "s1")
    assert first.stop_reason == "waiting_plan" and first.partial


def test_finish_is_blocked_by_open_criteria(tmp_path):
    (Path(tmp_path) / "work").mkdir()
    cfg = make_config(tmp_path, limits={"steps": 2})
    (Path(cfg.workspace.root) / "a.py").write_text("hello", encoding="utf-8")
    _plan_phase(cfg, ACCEPTANCE_PLAN)
    model = FakeModel([act("read", path="a.py"), act("finish", summary="done"), act("finish", summary="done2")])
    deps = Deps(model=model, bridge=FakeBridge(), approval_mode="ultra", out=lambda _: None, phase="build")

    report = resume_task(cfg, deps, "s1")

    assert report.partial and report.stop_reason == "steps"
    assert report.acceptance is not None
    assert report.acceptance["open"] == 1 and report.acceptance["blocked"] == 0
    blocked = [row for row in _journal(cfg) if row.get("kind") == "acceptance.finish_blocked"]
    assert blocked and blocked[0]["blockers"]
    assert "manual" in {row.get("criterion_kind") for row in _journal(cfg)
                        if row.get("kind") == "acceptance.opened"}


class _Steer:
    def __init__(self) -> None:
        self._sent = False

    def fetch(self):
        if self._sent:
            return []
        self._sent = True
        return [SteerItem("o-1", "steer", "перепроверь результат")]

    def applied(self, override_ids) -> None:
        return None


def test_steer_bumps_revision_and_requeues_criteria(tmp_path):
    (Path(tmp_path) / "work").mkdir()
    cfg = make_config(tmp_path, limits={"steps": 4})
    (Path(cfg.workspace.root) / "a.py").write_text("hello", encoding="utf-8")
    plan = """## Задача
- [ ] **S100-01** · core · risk low · license MIT · source test
      files: a.py
      acceptance: tool:read
"""
    _plan_phase(cfg, plan)
    model = FakeModel([act("read", path="a.py"), act("finish", summary="done")])
    deps = Deps(model=model, bridge=FakeBridge(), approval_mode="ultra", out=lambda _: None,
                phase="build", steer=_Steer())

    report = resume_task(cfg, deps, "s1")

    assert report.stop_reason == "finish" and not report.partial
    assert report.acceptance["revision"] >= 1
    checkpoint = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["acceptance"]["revision"] == report.acceptance["revision"]
    revisions = [row for row in _journal(cfg) if row.get("kind") == "acceptance.revision"]
    assert revisions and revisions[0]["reason"] == "steer"


def test_reviewer_verdict_bumps_revision_and_reopens_non_manual(tmp_path):
    (tmp_path / "work").mkdir()
    cfg = make_config(tmp_path)
    session = Session(Path(cfg.session.dir), "s1").create()
    loop = _build(cfg, Deps(model=FakeModel([]), approval_mode="ultra", out=lambda _: None), session)
    board = modes.build_acceptance_board(ACCEPTANCE_PLAN)
    assert board is not None
    loop._install_acceptance(board)
    assert board.record_tool_result("S100-01/1", ok=True, step=1, action="read", evidence="read a.py")

    assert loop._apply_reviewer(ChildReport("root.1", "reviewer", "нет теста", False, "finish",
                                            report={"verdict": "fail", "findings": [{"text": "нет теста"}]}))
    assert board.revision == 1 and board.get("S100-01/1").status == "open"
    assert board.get("S100-01/2").status == "open"  # manual stays open, never cited by a reviewer
    assert loop._apply_reviewer(ChildReport("root.2", "reviewer", "ok", False, "finish",
                                            report={"verdict": "pass", "findings": []})) is False
    assert board.revision == 1


# --- F-01: plan_split / plan_run ------------------------------------------------------------------------
def test_plan_split_action_writes_only_session_zones(tmp_path):
    repo = _repo(tmp_path)
    cfg = make_config(tmp_path, plan_split={"enabled": True})
    # make_config points the workspace at tmp/work; use the git repo for a real base SHA.
    cfg = parse({"workspace": {"root": str(repo)}, "session": {"dir": str(tmp_path / "sessions")},
                 "plan_split": {"enabled": True}})
    model = FakeModel([act("plan_split", plan=WORK_PLAN), act("finish", summary="ok")])
    deps = Deps(model=model, bridge=FakeBridge(), approval_mode="ultra", out=lambda _: None)

    report = run_task(cfg, deps, "разбей план", "s1")

    assert report.stop_reason == "finish"
    run_dirs = list((Path(cfg.session.dir) / "s1" / "zones").iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    payload = json.loads((run_dir / "zones.json").read_text(encoding="utf-8"))
    assert payload["status"] == "planned" and len(payload["zones"]) == 2
    assert (run_dir / "PLAN.md").is_file()
    assert all((run_dir / zone["id"] / "BRIEF.md").is_file() for zone in payload["zones"])
    assert not (repo / "zones").exists()  # nothing is written to the workspace


def test_plan_run_runs_waves_and_merges(tmp_path):
    repo = _repo(tmp_path)
    session_dir = tmp_path / "sessions" / "s1"
    session_dir.mkdir(parents=True)
    allow = {"guards": (sys.executable, "-c", "raise SystemExit(0)")}
    config = PlanSplitConfig(parallel=2)
    report = modes.split_plan_zones(WORK_PLAN, session_dir=session_dir, workspace=repo,
                                    config=config, allowlist=allow, run_id="zr-test-01")
    assert len(report["zones"]) == 2 and len(report["waves"]) == 1

    def runner(child_id, role, goal, depth, rights, **params):
        zone = params["zone"]
        (Path(zone.worktree) / zone.files[0]).write_text(f"{zone.zone_id}\n", encoding="utf-8")
        return ChildReport(child_id, role, "zone ok", False, "finish",
                           report={"acceptance": [{"id": "S100-01/1", "status": "met"}]})

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], owner="root")
    result = modes.run_split_zones(manager, session_dir=session_dir, workspace=repo, config=config,
                                   allowlist=allow, run_id="zr-test-01")

    assert result.status == "completed"
    assert result.report["totals"] == {"merged": 2, "failed": 0, "rejected": 0, "skipped": 0}
    final = json.loads((session_dir / "zones" / "zr-test-01" / "zones.json").read_text(encoding="utf-8"))
    assert final["status"] == "completed"
    assert all(zone["status"] == "merged" for zone in final["zones"])


# --- S134-02: параметры spawn ---------------------------------------------------------------------------
def test_spawn_accepts_s134_02_parameters():
    action = validate("spawn", {
        "role": "researcher", "goal": "найди", "target": "local", "isolation": "worktree",
        "brief": {"objective": "найди API", "files": ["src/a.py"], "done_when": ["ответ"],
                  "checks": ["grep"]},
        "isolation_note": "worktree недоступен", "parent_conversation_id": "s-1",
    })
    assert action.params["target"] == "local" and action.params["isolation"] == "worktree"
    for bad in ({"target": "remote"}, {"isolation": "docker"},
                {"brief": {"objective": "x", "done_when": ["ok"], "files": ["/etc/passwd"]}},
                {"parent_conversation_id": "bad id"}):
        with pytest.raises(ProtocolError):
            validate("spawn", {"role": "researcher", "goal": "x", **bad})


def test_spawn_parameters_reach_children(tmp_path):
    (tmp_path / "work").mkdir()
    cfg = make_config(tmp_path)
    model = FakeModel([act("spawn", role="researcher", goal="найди", target="cloud"),
                       act("spawn", role="researcher", goal="найди", isolation="worktree"),
                       act("finish", summary="ok")])
    deps, lines = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "делегируй", "s1")

    assert report.stop_reason == "finish"
    context = "\n".join(m["content"] for m in model.calls[-1])
    assert "target_unavailable" in context
    assert "brief обязателен при isolation=worktree" in context


# --- path-triggered rules -------------------------------------------------------------------------------
def test_path_rule_is_not_injected_twice_with_instructions_enabled(tmp_path):
    cfg = make_config(tmp_path)  # [instructions] enabled by default
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True)
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    rules = ws / ".harness" / "rules"
    rules.mkdir(parents=True)
    (rules / "api.md").write_text('---\npaths: ["src/**/*.py"]\n---\nAPI RULE\n', encoding="utf-8")
    model = FakeModel([act("read", path="src/a.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача без пути", "s1")

    all_text = "\n".join(message["content"] for call in model.calls for message in call)
    assert all_text.count("API RULE") == 1  # only the path_rule channel, not the instruction loader
    assert "<path_rule>" in all_text
    assert "instruction: project:rule:.harness/rules/api.md" not in all_text


# --- contains:<маркер> ----------------------------------------------------------------------------------
def test_contains_criterion_needs_the_marker_in_the_output():
    assert modes.acceptance_contains_marker("contains:BUILD OK") == "BUILD OK"
    assert modes.acceptance_contains_marker("check:pytest") is None
    assert modes.check_output_closes("contains:BUILD OK", passed=False, output="BUILD OK") is False
    assert modes.check_output_closes("contains:BUILD OK", passed=True, output="no marker") is False
    assert modes.check_output_closes("contains:BUILD OK", passed=True, output="all: BUILD OK") is True

    plan = """## Задача
- [ ] **S100-09** · core · risk low · license MIT · source test
      files: out.txt
      acceptance: contains:BUILD OK
"""
    board = modes.build_acceptance_board(plan)
    assert board is not None
    assert board.record_check("S100-09/1", passed=modes.check_output_closes("contains:BUILD OK",
                                                                            passed=True, output="nothing"),
                              check_id=None, evidence="nothing") is False
    assert board.get("S100-09/1").status == "open"
    assert board.record_check("S100-09/1", passed=modes.check_output_closes("contains:BUILD OK",
                                                                            passed=True, output="BUILD OK!"),
                              check_id=None, evidence="BUILD OK!") is True
    assert board.get("S100-09/1").status == "met"
