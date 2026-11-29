"""applier: применение diff из REPORT в отдельную ветку и проверка импорта до рестарта."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarmdeck.services import applier

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "backend"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "applier@example.invalid")
    _git(repo, "config", "user.name", "applier test")
    (repo / "app.py").write_text("old\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "base")
    return repo


def _report(diff: str, language: str = "diff") -> str:
    return (
        "# REPORT — demo\n\n"
        "## Патч\n\n"
        f"```{language}\n"
        f"{diff}"
        + ("" if diff.endswith("\n") else "\n")
        + "```\n\n"
        "## Тесты\n\n- не запускались\n"
    )


PATCH = (
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
)


def test_applier_applies_a_report_patch_to_a_separate_branch(tmp_path):
    repo = _repo(tmp_path)

    result = applier.apply_report(
        _report(PATCH), repo=repo, branch="applier/report-1", base_ref="main"
    )

    assert result.branch == "applier/report-1"
    assert result.base_ref == "main"
    assert result.files == ("app.py",)
    assert result.blocks == 1 and result.bytes > 0
    assert len(result.commit_sha) == 40
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "applier/report-1"
    assert (repo / "app.py").read_text(encoding="utf-8") == "new\n"
    assert _git(repo, "show", "main:app.py") == "old\n"  # база не изменилась
    assert _git(repo, "show", "applier/report-1:app.py") == "new\n"  # патч в коммите ветки
    assert _git(repo, "diff", "--cached", "--name-only").strip() == ""  # индекс чист после коммита
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_applier_accepts_patch_language_and_apply_report_file(tmp_path):
    repo = _repo(tmp_path)
    report_path = tmp_path / "REPORT.md"
    report_path.write_text(_report(PATCH, language="patch"), encoding="utf-8")

    result = applier.apply_report_file(
        report_path, repo=repo, branch="applier/from-file", base_ref="main"
    )

    assert result.files == ("app.py",)
    assert (repo / "app.py").read_text(encoding="utf-8") == "new\n"


@pytest.mark.parametrize(
    "path",
    ("../outside.py", ".env", "dontdo/guards/patches.py"),
)
def test_applier_rejects_unsafe_or_protected_paths(tmp_path, path):
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n+y\n"

    with pytest.raises(applier.ApplierError) as caught:
        applier.apply_report(_report(diff), repo=_repo(tmp_path), branch="applier/unsafe")

    assert caught.value.code == "unsafe_patch"


def test_applier_rejects_a_report_without_diff_blocks(tmp_path):
    with pytest.raises(applier.ApplierError) as caught:
        applier.apply_report("# REPORT\n\nтекст без патча\n", repo=_repo(tmp_path), branch="applier/empty")

    assert caught.value.code == "no_patch"


def test_applier_does_not_touch_a_dirty_worktree(tmp_path):
    repo = _repo(tmp_path)
    (repo / "app.py").write_text("user change\n", encoding="utf-8")

    with pytest.raises(applier.ApplierError) as caught:
        applier.apply_report(_report(PATCH), repo=repo, branch="applier/dirty", base_ref="main")

    assert caught.value.code == "dirty_worktree"
    assert (repo / "app.py").read_text(encoding="utf-8") == "user change\n"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"


def test_applier_rejects_an_oversized_report_file_before_reading_it(tmp_path):
    report_path = tmp_path / "REPORT.md"
    report_path.write_text("x" * (applier.MAX_REPORT_BYTES + 1), encoding="utf-8")

    with pytest.raises(applier.ApplierError) as caught:
        applier.apply_report_file(report_path, repo=_repo(tmp_path), branch="applier/big")

    assert caught.value.code == "report_too_large"


def test_cli_applies_a_report_and_prints_a_redacted_result(tmp_path, capsys):
    repo = _repo(tmp_path)
    report_path = tmp_path / "REPORT.md"
    report_path.write_text(_report(PATCH), encoding="utf-8")

    code = applier.main(
        [str(report_path), "--repo", str(repo), "--branch", "applier/cli", "--base", "main"]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["branch"] == "applier/cli" and payload["files"] == ["app.py"]
    assert len(payload["commit_sha"]) == 40
    assert (repo / "app.py").read_text(encoding="utf-8") == "new\n"


def test_cli_returns_2_and_a_code_for_a_report_without_a_patch(tmp_path, capsys):
    report_path = tmp_path / "REPORT.md"
    report_path.write_text("# REPORT\n\nбез патча\n", encoding="utf-8")

    code = applier.main(
        [str(report_path), "--repo", str(_repo(tmp_path)), "--branch", "applier/none", "--base", "main"]
    )

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": False, "code": "no_patch", "message": "в отчёте нет блока ```diff или ```patch"}


def test_applier_refuses_to_apply_into_the_production_tree(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr(applier, "FORBIDDEN_REPO_ROOTS", (str(repo),))

    with pytest.raises(applier.ApplierError) as caught:
        applier.apply_report(_report(PATCH), repo=repo, branch="applier/prod", base_ref="main")

    assert caught.value.code == "prod_forbidden"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert (repo / "app.py").read_text(encoding="utf-8") == "old\n"


def _backend(tmp_path: Path, source: str) -> Path:
    backend = tmp_path / "backend"
    package = backend / "synthetic"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "serve.py").write_text(source, encoding="utf-8")
    return backend


def test_import_preflight_passes_for_a_clean_import(tmp_path):
    check = applier.import_preflight(
        python=sys.executable,
        backend_dir=_backend(tmp_path, "VALUE = 1\n"),
        module="synthetic.serve",
    )

    assert check.ok and check.exit_code == 0 and check.timed_out is False
    assert check.detail == ""


def test_import_preflight_catches_a_broken_import_and_hides_secret_text(tmp_path):
    backend = _backend(
        tmp_path,
        "raise RuntimeError('broken import token sk-' + 'a' * 32)\n",
    )

    check = applier.import_preflight(
        python=sys.executable, backend_dir=backend, module="synthetic.serve"
    )

    assert check.ok is False and check.exit_code == 1
    assert "broken import" in check.detail
    assert "sk-" + "a" * 32 not in check.detail  # redaction


def test_a_broken_import_never_reaches_restart(tmp_path):
    backend = _backend(tmp_path, "raise RuntimeError('boom')\n")
    restarts: list[str] = []

    result = applier.guarded_restart(
        python=sys.executable,
        backend_dir=backend,
        module="synthetic.serve",
        restart=lambda: restarts.append("restarted"),
    )

    assert result.restarted is False and result.check.ok is False
    assert restarts == []


def test_a_clean_import_reaches_restart_exactly_once(tmp_path):
    restarts: list[str] = []

    result = applier.guarded_restart(
        python=sys.executable,
        backend_dir=_backend(tmp_path, "VALUE = 1\n"),
        module="synthetic.serve",
        restart=lambda: restarts.append("restarted"),
    )

    assert result.restarted is True and result.check.ok is True
    assert restarts == ["restarted"]


def test_deploy_checks_import_before_the_restart_command():
    update = (ROOT / "deploy" / "update-server.sh").read_text(encoding="utf-8")
    service = (ROOT / "deploy" / "swarmdeck.service").read_text(encoding="utf-8")

    assert update.index("import-preflight.sh") < update.index("systemctl restart swarmdeck")
    preflight = service.index("ExecStartPre=/srv/swarmdeck/current/app/backend/.venv/bin/python -c")
    assert preflight < service.index("ExecStart=/srv/swarmdeck/current/app/backend/.venv/bin/python")
    assert 'import swarmdeck.serve' in service[preflight : preflight + 200]


def test_import_preflight_script_exit_code_follows_the_import(tmp_path):
    app = tmp_path / "app"
    backend = _backend(app, "VALUE = 1\n")
    env = {
        "PATH": "/usr/bin:/bin",
        "SWARMDECK_APP_ROOT": str(app),
        "SWARMDECK_PYTHON": sys.executable,
        "SWARMDECK_IMPORT_MODULE": "synthetic.serve",
    }
    script = ROOT / "deploy" / "import-preflight.sh"

    good = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    assert good.returncode == 0, good.stderr

    (backend / "synthetic" / "serve.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    broken = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    assert broken.returncode != 0 and "boom" in broken.stderr


def test_applier_role_has_no_network_secrets_or_deploy_rights():
    assert applier.ROLE == "applier"
    assert applier.SUBROLES == frozenset()
    assert {"task.control", "artifact.read", "artifact.write", "journal.read", "sandbox.exec"} <= set(
        applier.ROLE_CAPABILITIES
    )
    assert "patch.propose" not in applier.ROLE_CAPABILITIES
    assert not {
        cap
        for cap in applier.ROLE_CAPABILITIES
        if cap.startswith(("tools.", "browser.", "feeds.")) or cap in {"deploy", "secrets.read"}
    }