"""S137-31: workspace trust gate для автономных режимов (goal/auto/spawn)."""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.cli import main as cli_main
from sqwidix.loop import run_task
from sqwidix.trust import (
    PERMISSION_REQUIRED,
    TRUST_STORE_ENV,
    TrustStore,
    evaluate_workspace_trust,
)


def _clean_store(tmp_path, monkeypatch) -> TrustStore:
    store = TrustStore(tmp_path / "trusted.toml")
    monkeypatch.setenv(TRUST_STORE_ENV, str(store.path))
    return store


def test_trust_store_roundtrip_is_0600_and_inherits_to_children(tmp_path):
    store = TrustStore(tmp_path / "state" / "trusted.toml")
    workspace = tmp_path / "repo"
    workspace.mkdir()
    store.trust(workspace)

    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert store.is_trusted(workspace) and store.is_trusted(workspace / "sub" / "dir")
    assert not store.is_trusted(tmp_path / "other")
    assert store.untrust(workspace) and not store.is_trusted(workspace)
    assert not store.untrust(workspace)


def test_trust_store_fails_closed_on_bad_permissions_toml_and_symlink(tmp_path):
    store = TrustStore(tmp_path / "trusted.toml")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store.trust(workspace)
    os.chmod(store.path, 0o644)
    assert not store.is_trusted(workspace) and "шире 0600" in store.status(workspace).reason

    store.path.write_text("version = 1\ntrusted = [", encoding="utf-8")
    os.chmod(store.path, 0o600)
    status = store.status(workspace)
    assert not status.trusted and "повреждено" in status.reason

    real = tmp_path / "real.toml"
    real.write_text('version = 1\ntrusted = ["%s"]\n' % workspace, encoding="utf-8")
    os.chmod(real, 0o600)
    link = tmp_path / "link.toml"
    link.symlink_to(real)
    linked = TrustStore(link)
    assert not linked.is_trusted(workspace) and "не обычный файл" in linked.status(workspace).reason


def test_evaluate_workspace_trust_non_interactive_is_permission_required(tmp_path, monkeypatch):
    store = _clean_store(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    decision = evaluate_workspace_trust(workspace, interactive=False, confirm=None, store=store)
    assert not decision.allowed and decision.reason.startswith(PERMISSION_REQUIRED)
    assert not store.is_trusted(workspace)


def test_evaluate_workspace_trust_interactive_confirmation_persists(tmp_path, monkeypatch):
    store = _clean_store(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    prompts: list[str] = []

    def deny(question: str) -> bool:
        prompts.append(question)
        return False

    denied = evaluate_workspace_trust(workspace, interactive=True, confirm=deny, store=store)
    assert not denied.allowed and "не подтвердил" in denied.reason and prompts
    approved = evaluate_workspace_trust(workspace, interactive=True, confirm=lambda _q: True, store=store)
    assert approved.allowed and approved.newly_trusted and store.is_trusted(workspace)


def test_cli_goal_in_non_interactive_untrusted_stops_with_permission_required(tmp_path, monkeypatch):
    store = _clean_store(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    model = FakeModel([])
    err = io.StringIO()
    code = cli_main(["run", "--offline", "--non-interactive", "--workdir", str(workspace),
                     "--goal", "objective", "--goal-check", "contains:ok", "task"],
                    deps=make_deps(model)[0], stdin=io.StringIO(""), stdout=io.StringIO(), stderr=err)
    assert code == 1
    assert model.calls == []
    assert PERMISSION_REQUIRED in err.getvalue()
    assert not store.is_trusted(workspace)


def test_cli_auto_mode_untrusted_non_tty_stops(tmp_path, monkeypatch):
    _clean_store(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    model = FakeModel([])
    err = io.StringIO()
    code = cli_main(["run", "--offline", "--auto-mode", "--workdir", str(workspace), "task"],
                    deps=make_deps(model)[0], stdin=io.StringIO("ограничения: нет\n"), stdout=io.StringIO(),
                    stderr=err)
    assert code == 1 and model.calls == []
    assert PERMISSION_REQUIRED in err.getvalue()


def test_cli_ultra_without_goal_is_not_gated(tmp_path, monkeypatch):
    """Решение: ultra — политика подтверждений, а не автономная цель; gate её не ломает."""
    _clean_store(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    model = FakeModel([act("finish", summary="ok")])
    code = cli_main(["run", "--offline", "--non-interactive", "--mode", "ultra", "--workdir", str(workspace), "task"],
                    deps=make_deps(model)[0], stdin=io.StringIO(""), stdout=io.StringIO(), stderr=io.StringIO())
    assert code == 0 and len(model.calls) == 1


def test_cli_trust_allow_list_deny_roundtrip(tmp_path, monkeypatch):
    store = _clean_store(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    out = io.StringIO()
    assert cli_main(["trust", "allow", str(workspace), "--json", "--approve"], stdout=out) == 0
    assert json.loads(out.getvalue())["result"] == "allowed"
    assert store.is_trusted(workspace)

    out = io.StringIO()
    assert cli_main(["trust", "list", "--json"], stdout=out) == 0
    payload = json.loads(out.getvalue())
    assert payload["store"] == str(store.path) and str(workspace.resolve()) in payload["trusted"]

    out = io.StringIO()
    assert cli_main(["trust", "deny", str(workspace), "--json"], stdout=out) == 0
    assert json.loads(out.getvalue())["result"] == "removed" and not store.is_trusted(workspace)


def test_loop_gate_blocks_autonomous_session_before_model_and_spawn(tmp_path):
    cfg = make_config(tmp_path)
    model = FakeModel([])
    deps, _lines = make_deps(model, autonomous=True, workspace_trusted=False)
    report = run_task(cfg, deps, "автономная цель", "s-trust")
    assert report.stop_reason == PERMISSION_REQUIRED and report.partial
    assert model.calls == []
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "s-trust" / "session.jsonl").read_text().splitlines()]
    assert any(row.get("kind") == "workspace_trust_required" for row in rows)


def test_loop_gate_lets_trusted_autonomous_session_run(tmp_path):
    cfg = make_config(tmp_path)
    model = FakeModel([act("finish", summary="ok")])
    deps, _lines = make_deps(model, autonomous=True, workspace_trusted=True)
    report = run_task(cfg, deps, "автономная цель", "s-trust-ok")
    assert report.stop_reason == "finish" and len(model.calls) == 1
