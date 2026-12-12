"""S137-05/S137-06: `sqwidix compare` — изоляция прогонов, diff, метрики и ручной pick."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from sqwidix import compare
from sqwidix.cli import main
from sqwidix.config import parse

BASE_TEXT = "alpha\nbeta\n"
RUN_TEXT = "alpha\nbeta\ngamma\n"
TASK_TEXT = "почини app.txt\n"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    (repo / "app.txt").write_text(BASE_TEXT, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _plain(tmp_path: Path) -> Path:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "app.txt").write_text(BASE_TEXT, encoding="utf-8")
    return plain


def _config(tmp_path: Path, root: Path, profiles: tuple[str, ...] = ("a", "b")):
    data = {
        "workspace": {"root": str(root)},
        "session": {"dir": str(tmp_path / "sessions")},
        "limits": {"steps": 5, "seconds": 30},
        "profiles": {
            name: {"base_url": "http://127.0.0.1:9/v1", "model": f"model-{name}"}
            for name in profiles
        },
    }
    return parse(data)


def _task(tmp_path: Path) -> Path:
    path = tmp_path / "TASK.md"
    path.write_text(TASK_TEXT, encoding="utf-8")
    return path


def _write_session(ctx: compare.RunContext, *, steps: int = 3, tool_calls: int = 2) -> None:
    session = ctx.session_dir / ctx.session_id
    session.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = [{"kind": "start", "task": "test"}]
    for step in range(1, steps + 1):
        row: dict[str, object] = {"agent": "root", "step": step}
        if step <= tool_calls:
            row.update({"action": "write", "note": "ok"})
        else:
            row.update({"kind": "noop"})
        rows.append(row)
    (session / "session.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )


def _fake_executor(*, seen: list[compare.RunContext] | None = None, fail_second: bool = False,
                   counter: dict[str, int] | None = None):
    def run(ctx: compare.RunContext) -> int | compare.RunOutcome:
        if seen is not None:
            seen.append(ctx)
            # Каждый прогон видит исходное дерево, а не изменения других прогонов.
            assert (ctx.workdir / "app.txt").read_text(encoding="utf-8") == BASE_TEXT
        (ctx.workdir / "app.txt").write_text(RUN_TEXT, encoding="utf-8")
        if ctx.profile == "b":
            (ctx.workdir / f"note-{ctx.run_id}.txt").write_text("line\n", encoding="utf-8")
        _write_session(ctx)
        if counter is not None:
            counter["n"] += 1
            if fail_second and counter["n"] == 2:
                raise RuntimeError("смоделированный провал")
            if fail_second and counter["n"] == 3:
                return compare.RunOutcome(exit_code=2, error="exit:2")
        return 0

    return run


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def test_two_profiles_two_runs_isolated_workdirs(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    cfg = _config(tmp_path, repo)
    task = _task(tmp_path)
    out = tmp_path / "out"
    seen: list[compare.RunContext] = []

    report = compare.run_compare(
        cfg, task, ["a", "b"], runs=2, out=out, executor=_fake_executor(seen=seen),
    )

    assert len(seen) == 4
    assert len({str(item.workdir) for item in seen}) == 4
    for ctx in seen:
        assert ctx.workdir.resolve().is_relative_to(out.resolve())
        assert ctx.isolation == "worktree"
        assert ctx.isolation_note.startswith("git worktree от ")
        assert ctx.task == TASK_TEXT
        assert ctx.workdir != repo

    assert set(report) == {"schema", "task_sha256", "base_sha", "runs", "winner"}
    assert report["schema"] == "sqwidix.compare.v1"
    assert report["base_sha"] == _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert report["winner"] is None
    assert len(report["runs"]) == 4
    assert sorted(run["profile"] for run in report["runs"]) == ["a", "a", "b", "b"]

    for run in report["runs"]:
        assert run["model"] == f"model-{run['profile']}"
        assert run["isolation"] == "worktree"
        assert run["ephemeral"] is True
        assert run["status"] == "ok"
        assert run["exit_code"] == 0
        assert run["steps"] == 3
        assert run["tool_calls"] == 2
        assert run["seconds"] >= 0
        assert run["session_id"]
        assert run["diff_method"] == "git"
        assert run["error"] is None
        app = next(item for item in run["files"] if item["path"] == "app.txt")
        assert app == {"path": "app.txt", "additions": 1, "deletions": 0}
        assert run["total_deletions"] == 0
        if run["profile"] == "b":
            note = next(item for item in run["files"] if item["path"].startswith("note-"))
            assert note["additions"] == 1
            assert run["total_additions"] == 2
        else:
            assert run["total_additions"] == 1
        assert not (out / "runs" / run["run_id"] / "worktree").exists()

    # Основная папка не изменилась: ни tracked, ни untracked, ни новых worktree.
    assert (repo / "app.txt").read_text(encoding="utf-8") == BASE_TEXT
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert [path.name for path in repo.iterdir() if path.name != ".git"] == ["app.txt"]
    assert len([line for line in _git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
                if line.startswith("worktree ")]) == 1

    payload = json.loads((out / "compare.json").read_text(encoding="utf-8"))
    assert payload == report
    markdown = (out / "compare.md").read_text(encoding="utf-8")
    assert "| run | профиль | модель |" in markdown
    assert "Не выбран" in markdown


def test_main_folder_is_not_modified(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _snapshot(repo)
    cfg = _config(tmp_path, repo, profiles=("a",))
    report = compare.run_compare(
        cfg, _task(tmp_path), ["a"], runs=1, out=tmp_path / "out",
        executor=_fake_executor(),
    )
    assert [run["status"] for run in report["runs"]] == ["ok"]
    assert _snapshot(repo) == before


def test_failed_run_does_not_cancel_others(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    cfg = _config(tmp_path, repo)
    out = tmp_path / "out"
    counter = {"n": 0}
    report = compare.run_compare(
        cfg, _task(tmp_path), ["a", "b"], runs=2, out=out,
        executor=_fake_executor(counter=counter, fail_second=True),
    )

    assert len(report["runs"]) == 4
    assert [run["status"] for run in report["runs"]] == ["ok", "failed", "failed", "ok"]
    assert report["runs"][1]["error"].startswith("RuntimeError:")
    assert report["runs"][2]["error"] == "exit:2"
    assert report["runs"][0]["error"] is None
    assert (out / "compare.json").is_file()
    assert json.loads((out / "compare.json").read_text(encoding="utf-8"))["winner"] is None


def test_metrics_come_from_session_jsonl(tmp_path: Path) -> None:
    base = tmp_path / "sessions"
    session = base / "20261212-000000-abcdef"
    session.mkdir(parents=True)
    rows = [
        {"kind": "start", "task": "t"},
        {"agent": "root", "step": 1, "action": "write", "note": "ok"},
        {"agent": "root.1", "step": 9, "action": "write", "note": "чужой агент"},
        {"agent": "root", "kind": "report", "steps": 4, "stop_reason": "finish"},
    ]
    (session / "session.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8",
    )
    metrics = compare._session_metrics(base, "другой-id")
    assert metrics == {"steps": 4, "tool_calls": 1, "session_id": "20261212-000000-abcdef"}


def test_pick_writes_winner(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    cfg = _config(tmp_path, repo, profiles=("a",))
    out = tmp_path / "out"
    report = compare.run_compare(
        cfg, _task(tmp_path), ["a"], runs=1, out=out, keep=True,
        executor=_fake_executor(),
    )
    run_id = report["runs"][0]["run_id"]
    assert (out / "runs" / run_id / "worktree").is_dir()
    assert report["winner"] is None

    receipt = compare.pick_winner(out, run_id)
    assert receipt["winner"] == run_id
    assert json.loads((out / "compare.json").read_text(encoding="utf-8"))["winner"] == run_id
    assert f"Выбран вручную: `{run_id}`" in (out / "compare.md").read_text(encoding="utf-8")

    with pytest.raises(compare.CompareError):
        compare.pick_winner(out, "нет-такого-прогона")


def test_compare_json_schema(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    cfg = _config(tmp_path, repo, profiles=("a",))
    out = tmp_path / "out"
    compare.run_compare(cfg, _task(tmp_path), ["a"], runs=1, out=out, executor=_fake_executor())
    payload = json.loads((out / "compare.json").read_text(encoding="utf-8"))

    assert set(payload) == {"schema", "task_sha256", "base_sha", "runs", "winner"}
    assert payload["schema"] == "sqwidix.compare.v1"
    assert re.fullmatch(r"[0-9a-f]{64}", payload["task_sha256"])
    assert re.fullmatch(r"[0-9a-f]{40,64}", payload["base_sha"])
    assert payload["winner"] is None
    required = {
        "run_id", "profile", "model", "isolation", "status", "exit_code", "steps", "seconds",
        "tool_calls", "files", "total_additions", "total_deletions", "session_id", "error",
    }
    for run in payload["runs"]:
        assert required <= set(run)
        assert isinstance(run["run_id"], str) and run["run_id"]
        assert isinstance(run["profile"], str) and run["profile"]
        assert isinstance(run["model"], str) and run["model"]
        assert run["isolation"] in {"worktree", "copy"}
        assert run["status"] in {"ok", "failed"}
        assert type(run["exit_code"]) is int
        assert type(run["steps"]) is int
        assert type(run["tool_calls"]) is int
        assert isinstance(run["seconds"], int | float) and not isinstance(run["seconds"], bool)
        assert isinstance(run["files"], list)
        for item in run["files"]:
            assert set(item) == {"path", "additions", "deletions"}
            assert type(item["additions"]) is int and type(item["deletions"]) is int
        assert type(run["total_additions"]) is int
        assert type(run["total_deletions"]) is int
        assert isinstance(run["session_id"], str) and run["session_id"]
        assert run["error"] is None or isinstance(run["error"], str)


def test_non_git_without_allow_copy_errors(tmp_path: Path) -> None:
    plain = _plain(tmp_path)
    cfg = _config(tmp_path, plain, profiles=("a",))
    out = tmp_path / "out"
    with pytest.raises(compare.CompareError) as excinfo:
        compare.run_compare(cfg, _task(tmp_path), ["a"], out=out, executor=_fake_executor())
    assert "--allow-copy" in str(excinfo.value)
    assert not out.exists()


def test_non_git_copy_uses_difflib(tmp_path: Path) -> None:
    plain = _plain(tmp_path)
    cfg = _config(tmp_path, plain, profiles=("a",))

    def executor(ctx: compare.RunContext) -> int:
        (ctx.workdir / "app.txt").write_text(RUN_TEXT, encoding="utf-8")
        (ctx.workdir / "new.txt").write_text("bee\n", encoding="utf-8")
        _write_session(ctx, steps=1, tool_calls=1)
        return 0

    report = compare.run_compare(
        cfg, _task(tmp_path), ["a"], out=tmp_path / "out", allow_copy=True, executor=executor,
    )
    run = report["runs"][0]
    assert run["isolation"] == "copy"
    assert run["diff_method"] == "copy"
    assert "method=copy" in run["isolation_note"]
    assert run["total_additions"] == 2
    assert run["total_deletions"] == 0
    assert {item["path"] for item in run["files"]} == {"app.txt", "new.txt"}
    assert (plain / "app.txt").read_text(encoding="utf-8") == BASE_TEXT
    assert sorted(path.name for path in plain.iterdir()) == ["app.txt"]


def test_cli_compare_and_pick(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _repo(tmp_path)
    cfg_path = tmp_path / "compare.toml"
    cfg_path.write_text(
        f'[workspace]\nroot = "{repo}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
        '[limits]\nsteps = 5\nseconds = 30\n'
        '[profiles.a]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "model-a"\n',
        encoding="utf-8",
    )
    task = _task(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setattr(compare, "_execute_subprocess", lambda ctx, profile: _fake_executor()(ctx))

    assert main(["compare", "--task-file", str(task), "--profile", "a", "--runs", "1",
                 "--out", str(out), "--config", str(cfg_path)]) == 0
    payload = json.loads((out / "compare.json").read_text(encoding="utf-8"))
    run_id = payload["runs"][0]["run_id"]

    assert main(["compare", "pick", run_id, "--out", str(out), "--json"]) == 0
    assert json.loads((out / "compare.json").read_text(encoding="utf-8"))["winner"] == run_id
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["winner"] == run_id


def test_cli_unknown_profile_and_non_git_error(tmp_path: Path, capsys) -> None:
    repo = _repo(tmp_path)
    cfg_path = tmp_path / "compare.toml"
    cfg_path.write_text(
        f'[workspace]\nroot = "{repo}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
        '[profiles.a]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "model-a"\n',
        encoding="utf-8",
    )
    task = _task(tmp_path)
    out = tmp_path / "out"

    assert main(["compare", "--task-file", str(task), "--profile", "nope",
                 "--out", str(out), "--config", str(cfg_path)]) == 2
    assert "неизвестный профиль" in capsys.readouterr().err
    assert not out.exists()

    plain = _plain(tmp_path)
    plain_cfg = tmp_path / "plain.toml"
    plain_cfg.write_text(
        f'[workspace]\nroot = "{plain}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
        '[profiles.a]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "model-a"\n',
        encoding="utf-8",
    )
    assert main(["compare", "--task-file", str(task), "--profile", "a",
                 "--out", str(tmp_path / "out2"), "--config", str(plain_cfg)]) == 2
    assert "--allow-copy" in capsys.readouterr().err
