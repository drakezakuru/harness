"""0.1.4.5 Z1-CLI-CONFIG: единый резолвер конфига (W045-01), --approval/--phase (W045-04),
порядок вывода doctor и разовое предупреждение JEV (W045-13, CLI-часть)."""

from __future__ import annotations

import io
import json
import shlex
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act
from sqwidix import cli
from sqwidix.cli import _build_parser, _resolve_cli_config, main
from sqwidix.config import Config
from sqwidix.loop import Deps
from sqwidix.modes import MODE_DEPRECATION_WARNING, ModeFlagConflict, resolve_cli_flags
from sqwidix.project import choose_config, discover_project_dir

APPROVALS = frozenset({"careful", "smart", "ultra", "always", "never"})


def _project(root: Path, *, name: str = "harness.toml") -> Path:
    """Проект с относительными путями: после выбора конфига они считаются от папки проекта."""
    (root / ".git").mkdir(parents=True)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[model]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "proj-model"\n'
                    '[workspace]\nroot = "work"\n[session]\ndir = "state/sessions"\n', encoding="utf-8")
    (root / "work").mkdir()
    return path


# --- W045-01: резолвер -----------------------------------------------------------

SUBCOMMANDS = [
    ["run", "x"],
    ["chat"],
    ["sessions", "list"],
    ["sessions", "card", "sid"],
    ["status"],
    ["cancel", "--last"],
    ["doctor"],
    ["plan", "split"],
    ["review", "session"],
    ["compare", "--task-file", "t.md"],
    ["config", "dump"],
    ["recipe", "run", "r.yaml"],
]


@pytest.mark.parametrize("argv", SUBCOMMANDS, ids=lambda a: "-".join(a[:2]))
@pytest.mark.parametrize("where", ["root", "subdir"])
def test_every_subcommand_discovers_project_config_from_cwd(tmp_path, monkeypatch, argv, where):
    _project(tmp_path)
    cwd = tmp_path if where == "root" else tmp_path / "work" / "deep"
    cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(cwd)
    args = _build_parser().parse_args(argv)
    cfg = _resolve_cli_config(args)
    assert cfg.model.model == "proj-model"
    assert Path(cfg.session.dir) == tmp_path.resolve() / "state" / "sessions"
    assert Path(cfg.workspace.root) == tmp_path.resolve() / "work"
    assert args.config_choice.source == "discovered"


def test_harness_dir_config_is_discovered_too(tmp_path, monkeypatch):
    _project(tmp_path, name=".harness/config.toml")
    monkeypatch.chdir(tmp_path / "work")
    cfg, choice = choose_config(None, None)
    assert cfg.model.model == "proj-model" and choice.path == tmp_path.resolve() / ".harness" / "config.toml"


def test_search_stops_at_git_root(tmp_path, monkeypatch):
    _project(tmp_path)
    inner = tmp_path / "vendor" / "lib"
    (inner / ".git").mkdir(parents=True)
    monkeypatch.chdir(inner)
    assert discover_project_dir() is None
    cfg, choice = choose_config(None, None)
    assert choice.source == "default" and cfg.model.model == Config().model.model


def test_priority_flag_over_workdir_over_discovery(tmp_path, monkeypatch):
    _project(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (other / "harness.toml").write_text('[model]\nmodel = "workdir-model"\n', encoding="utf-8")
    flag = tmp_path / "flag.toml"
    flag.write_text('[model]\nmodel = "flag-model"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert choose_config(str(other), str(flag))[0].model.model == "flag-model"
    assert choose_config(None, str(flag))[1].source == "flag"
    cfg, choice = choose_config(str(other), None)
    assert cfg.model.model == "workdir-model" and choice.source == "workdir"
    assert choose_config(None, None)[1].source == "discovered"


@pytest.mark.parametrize("argv", [["init"], ["plugins", "list"], ["recipe", "validate", "r.yaml"]])
def test_init_plugins_and_recipe_validate_keep_builtin_config(tmp_path, monkeypatch, argv):
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit:
        pytest.skip(f"подкоманда {argv[0]} недоступна в этой сборке")
    assert _resolve_cli_config(args) == Config()


def test_sessions_list_and_status_agree_from_project_subdir(tmp_path, monkeypatch):
    _project(tmp_path)
    out, err = io.StringIO(), io.StringIO()
    model = FakeModel([act("finish", summary="готово")])
    assert main(["run", "--offline", "--workdir", str(tmp_path), "--approval", "ultra", "сделай"],
                deps=Deps(model, FakeBridge()), stdout=out, stderr=err) == 0
    sid = next((tmp_path / "state" / "sessions").iterdir()).name
    monkeypatch.chdir(tmp_path / "work")
    listed = io.StringIO()
    assert main(["sessions", "list", "--offline"], stdout=listed, stderr=io.StringIO()) == 0
    assert sid in listed.getvalue()
    status = io.StringIO()
    assert main(["status", "--all", "--json"], stdout=status, stderr=io.StringIO()) == 0
    assert sid in status.getvalue()


def test_chat_uses_discovered_config(tmp_path, monkeypatch):
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake_repl(cfg, deps, **kw):
        seen.update(cfg=cfg, **kw)
        return 0

    monkeypatch.setattr(cli, "run_chat_repl", fake_repl)
    assert main(["chat", "--offline"], deps=Deps(FakeModel([]), FakeBridge()),
                stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert seen["cfg"].model.model == "proj-model"
    assert seen["approval_mode"] == "careful" and seen["phase"] is None


# --- W045-01 + W045-13: doctor ---------------------------------------------------

def test_doctor_prints_config_source_and_verdict_last(tmp_path, monkeypatch):
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    main(["doctor", "--offline"], stdout=out, stderr=io.StringIO())
    lines = out.getvalue().rstrip("\n").splitlines()
    assert lines[0] == "=== harness doctor ==="
    assert lines[1].startswith("конфиг: ") and "источник: discovered" in lines[1]
    assert str(tmp_path.resolve() / "harness.toml") in lines[1]
    assert lines[-1].startswith("итог: ")
    assert sum(line.startswith("итог: ") for line in lines) == 1
    endpoints = next(i for i, line in enumerate(lines) if line.startswith("Эндпоинты"))
    keymap = next(i for i, line in enumerate(lines) if line.startswith("keymap"))
    assert keymap < endpoints < len(lines) - 1


def test_doctor_json_reports_source(tmp_path, monkeypatch):
    flag = tmp_path / "flag.toml"
    flag.write_text('[model]\nbase_url = "http://127.0.0.1:1/v1"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    main(["doctor", "--offline", "--json", "--config", str(flag)], stdout=out, stderr=io.StringIO())
    payload = json.loads(out.getvalue())
    assert payload["config_source"]["source"] == "flag"
    assert payload["config_source"]["path"] == str(flag)


# --- W045-04: --approval / --phase / --mode --------------------------------------

@pytest.mark.parametrize(("kw", "expected"), [
    ({"mode": "plan"}, ("plan", None)),
    ({"mode": "architect"}, ("plan", None)),
    ({"mode": "build"}, ("build", None)),
    ({"mode": "ultra"}, (None, "ultra")),
    ({"approval": "smart"}, (None, "smart")),
    ({"phase": "act"}, ("build", None)),
    ({"approval": "ultra", "phase": "architect"}, ("plan", "ultra")),
    ({}, (None, None)),
])
def test_resolve_cli_flags(kw, expected):
    args = {"mode": None, "approval": None, "phase": None, **kw}
    assert resolve_cli_flags(**args, approval_modes=APPROVALS) == expected


@pytest.mark.parametrize("extra", [{"approval": "ultra"}, {"phase": "build"}])
def test_mode_with_new_flags_conflicts(extra):
    args = {"mode": "ultra", "approval": None, "phase": None, **extra}
    with pytest.raises(ModeFlagConflict):
        resolve_cli_flags(**args, approval_modes=APPROVALS)


def test_run_and_chat_share_flag_choices():
    parser = _build_parser()
    for cmd in ("run", "chat"):
        # `never` is a test-only mode for `run --unsafe-auto`; chat does not offer it at all.
        approvals = ("careful", "smart", "ultra", "always") + (("never",) if cmd == "run" else ())
        for value in approvals:
            assert parser.parse_args([cmd, "--approval", value]).approval == value
        for value in ("plan", "build", "architect", "act"):
            assert parser.parse_args([cmd, "--phase", value]).phase == value


@pytest.mark.parametrize("cmd", [["run", "--offline", "x"], ["chat", "--offline"]])
@pytest.mark.parametrize("flag", [["--approval", "ultra"], ["--phase", "build"]])
def test_mode_conflict_is_usage_error(tmp_path, cmd, flag):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path}/w"\n[session]\ndir = "{tmp_path}/s"\n', encoding="utf-8")
    err = io.StringIO()
    code = main([*cmd, "--config", str(cfg), "--mode", "ultra", *flag],
                deps=Deps(FakeModel([]), FakeBridge()), stdout=io.StringIO(), stderr=err)
    assert code == 2 and "несовместим" in err.getvalue()


def test_never_requires_unsafe_auto(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path}/w"\n[session]\ndir = "{tmp_path}/s"\n', encoding="utf-8")
    err = io.StringIO()
    assert main(["run", "--offline", "x", "--config", str(cfg), "--approval", "never"],
                deps=Deps(FakeModel([]), FakeBridge()), stdout=io.StringIO(), stderr=err) == 2
    assert "never" in err.getvalue()
    # chat rejects `never` already in the parser (usage error, exit 2).
    with pytest.raises(SystemExit) as exc:
        main(["chat", "--offline", "--config", str(cfg), "--approval", "never"],
             deps=Deps(FakeModel([]), FakeBridge()), stdout=io.StringIO(), stderr=io.StringIO())
    assert exc.value.code == 2


@pytest.mark.parametrize(("argv", "approval", "phase", "warned"), [
    (["--mode", "plan"], "careful", "plan", True),
    (["--mode", "ultra"], "ultra", None, True),
    (["--approval", "smart", "--phase", "architect"], "smart", "plan", False),
])
def test_chat_receives_split_values_and_one_deprecation_warning(tmp_path, monkeypatch, argv, approval, phase, warned):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path}/w"\n[session]\ndir = "{tmp_path}/s"\n', encoding="utf-8")
    seen = {}
    monkeypatch.setattr(cli, "run_chat_repl", lambda cfg, deps, **kw: seen.update(kw) or 0)
    err = io.StringIO()
    assert main(["chat", "--offline", "--config", str(cfg), *argv], deps=Deps(FakeModel([]), FakeBridge()),
                stdout=io.StringIO(), stderr=err) == 0
    assert seen["approval_mode"] == approval and seen["phase"] == phase
    assert err.getvalue().count(MODE_DEPRECATION_WARNING) == (1 if warned else 0)


# --- W045-04: подсказка permission_required -------------------------------------

def _run(tmp_path, model, args, *, json_mode=True):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path / "work"}"\n[session]\ndir = "{tmp_path / "sessions"}"\n',
                   encoding="utf-8")
    (tmp_path / "work").mkdir(exist_ok=True)
    out, err = io.StringIO(), io.StringIO()
    code = main(["run", "--offline", *(["--json"] if json_mode else []), "--config", str(cfg), *args],
                deps=Deps(model, FakeBridge()), stdout=out, stderr=err,
                input_fn=lambda _p: pytest.fail("non-interactive run prompted"))
    return code, out.getvalue(), err.getvalue()


def _final(stdout: str) -> dict:
    events = [json.loads(line) for line in stdout.splitlines()]
    return next(e["item"] for e in events if e.get("item", {}).get("id") == "final")


def test_careful_write_inside_workspace_suggests_approval_ultra(tmp_path):
    model = FakeModel([act("write", path="hello.py", content="x = 1\n")])
    code, out, _ = _run(tmp_path, model, ["--non-interactive", "fix hello"])
    final = _final(out)
    assert code == 1 and final["stop_reason"] == "permission_required"
    assert final["permission_hint"]["cause"] == "approval_mode"
    resume = shlex.split(final["resume_command"])
    assert resume[-3:] == ["--non-interactive", "--approval", "ultra"]
    assert "--mode" not in resume


def test_resume_hint_actually_unblocks_the_write(tmp_path):
    first = FakeModel([act("write", path="hello.py", content="x = 1\n")])
    _, out, _ = _run(tmp_path, first, ["--non-interactive", "fix hello"])
    resume = shlex.split(_final(out)["resume_command"])
    second = FakeModel([act("write", path="hello.py", content="x = 1\n"), act("finish", summary="ok")])
    out2, err2 = io.StringIO(), io.StringIO()
    assert main(resume[1:], deps=Deps(second, FakeBridge()), stdout=out2, stderr=err2) == 0
    assert (tmp_path / "work" / "hello.py").read_text(encoding="utf-8") == "x = 1\n"


def test_write_outside_workspace_names_hard_floor_without_flag(tmp_path):
    model = FakeModel([act("write", path="../escape.txt", content="pwned")] * 2)  # W045-05: stop after limits.denied_in_row=2
    code, out, _ = _run(tmp_path, model, ["--non-interactive", "--approval", "ultra", "escape"], json_mode=False)
    assert code == 1 and not (tmp_path / "escape.txt").exists()
    hint = next(line for line in out.splitlines() if line.startswith("подсказка: "))
    assert "жёсткий пол" in hint and "флага, который его снимает, нет" in hint
    resume = next(line for line in out.splitlines() if line.startswith("продолжить: "))
    assert "--mode" not in resume and "--non-interactive" not in resume


def test_secret_write_is_floor_too(tmp_path):
    model = FakeModel([act("write", path=".env", content="K=V")] * 2)  # W045-05: stop after limits.denied_in_row=2
    code, out, _ = _run(tmp_path, model, ["--non-interactive", "--approval", "ultra", "env"])
    final = _final(out)
    assert final["stop_reason"] == "secret_required" and final["permission_hint"]["approval"] is None
    assert "--non-interactive" not in shlex.split(final["resume_command"])


def test_waiting_plan_resume_uses_phase_build(tmp_path):
    model = FakeModel([act("plan_write", plan="# Plan\n- build d.txt")])
    code, out, err = _run(tmp_path, model, ["--phase", "plan", "составь план"], json_mode=False)
    assert code == 1 and "waiting_plan" in out
    resume = next(line for line in out.splitlines() if line.startswith("продолжить: "))
    assert resume.endswith("--phase build") and "--mode" not in resume
    assert MODE_DEPRECATION_WARNING not in err


def test_legacy_mode_still_works_and_warns_once(tmp_path):
    model = FakeModel([act("write", path="a.txt", content="a"), act("finish", summary="ok")])
    code, _, err = _run(tmp_path, model, ["--non-interactive", "--mode", "ultra", "write a"])
    assert code == 0 and err.count(MODE_DEPRECATION_WARNING) == 1
    assert (tmp_path / "work" / "a.txt").read_text(encoding="utf-8") == "a"


# --- W045-13: JEV-предупреждение один раз за запуск -------------------------------

def test_jev_off_warning_once_per_invocation(tmp_path):
    model = FakeModel([act("finish", summary="ok")])
    code, out, err = _run(tmp_path, model, ["--approval", "ultra", "noop"], json_mode=False)
    assert code == 0 and (out + err).count("JEV выключен") == 1


def test_notice_once_is_shared_by_copied_env():
    from copy import copy

    env = cli._Env(Config(), None, None, None, None, None, None, None, None, None, None, None, None, None)
    child = copy(env)
    assert env.notice_once("jev_off") is True
    assert child.notice_once("jev_off") is False


# --- стыки с Z2 (W045-03, W045-05) ---------------------------------------------------

def test_init_creates_and_narrows_sessions_dir_0700(tmp_path):
    import stat

    from sqwidix.project import init_project

    sessions = tmp_path / ".harness" / "sessions"
    sessions.mkdir(parents=True, mode=0o755)
    sessions.chmod(0o755)
    init_project(tmp_path)
    assert stat.S_IMODE(sessions.stat().st_mode) == 0o700
    fresh = tmp_path / "fresh"
    init_project(fresh)
    assert stat.S_IMODE((fresh / ".harness" / "sessions").stat().st_mode) == 0o700


def test_init_does_not_follow_symlinked_sessions_dir(tmp_path):
    import stat

    from sqwidix.project import init_project

    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    (tmp_path / "proj" / ".harness").mkdir(parents=True)
    (tmp_path / "proj" / ".harness" / "sessions").symlink_to(target)
    init_project(tmp_path / "proj")
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_sessions_list_hardens_each_session_when_available(tmp_path, monkeypatch):
    from sqwidix import session as session_module

    _project(tmp_path)
    assert main(["run", "--offline", "--workdir", str(tmp_path), "--approval", "ultra", "x"],
                deps=Deps(FakeModel([act("finish", summary="ok")]), FakeBridge()),
                stdout=io.StringIO(), stderr=io.StringIO()) == 0
    seen: list[Path] = []
    monkeypatch.setattr(session_module, "harden_session_dir", seen.append, raising=False)
    monkeypatch.chdir(tmp_path)
    assert main(["sessions", "list", "--offline"], stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert [p.parent for p in seen] == [tmp_path.resolve() / "state" / "sessions"]


def test_doctor_prints_denied_in_row_when_config_has_it(tmp_path, monkeypatch):
    from sqwidix.limits import Limits

    if not hasattr(Limits(), "denied_in_row"):
        pytest.skip("Limits.denied_in_row появится после слияния Z2")
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    main(["doctor", "--offline"], stdout=out, stderr=io.StringIO())
    assert "limits.denied_in_row" in out.getvalue()


@pytest.mark.parametrize(("argv", "intake"), [
    (["--approval", "ultra"], "off"),
    (["--mode", "ultra"], "off"),
    (["--intake", "ultra"], "ultra"),
    (["--intake", "careful", "--approval", "smart"], "careful"),
])
def test_chat_intake_flag_is_independent_of_approval(tmp_path, monkeypatch, argv, intake):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path}/w"\n[session]\ndir = "{tmp_path}/s"\n', encoding="utf-8")
    seen = {}

    def fake_repl(cfg, deps, *, intake_mode="off", **kw):
        seen.update(intake_mode=intake_mode, **kw)
        return 0

    monkeypatch.setattr(cli, "run_chat_repl", fake_repl)
    assert main(["chat", "--offline", "--config", str(cfg), *argv], deps=Deps(FakeModel([]), FakeBridge()),
                stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert seen["intake_mode"] == intake and "interactive" not in seen
