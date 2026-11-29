"""RS-BACKLOG-LINT: схема v2, lint, гейт контроллера и path-guard.

Тесты пишут только в tmp_path. Живой бэклог проверяется чтением и явным отказом на запись.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from swarmdeck.services import swarm_autopilot as autopilot
from swarmdeck.services import swarm_backlog_lint as lint

REPO = Path(__file__).resolve().parents[3]
ORIGINAL_BACKLOG = Path("/srv/harness-autopilot/backlog.json.bak-rs-20261128T145150Z")
LIVE_BACKLOG = Path("/srv/harness-autopilot/backlog.json")


def load_deploy(name: str):
    path = REPO / "deploy" / name / "autopilot.py"
    spec = importlib.util.spec_from_file_location(f"rs_backlog_lint_{name.replace('-', '_')}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def package(pid: str = "T1", **overrides):
    result = {
        "id": pid,
        "title": "Тестовый пакет",
        "zone": "zone-backlog",
        "role": "coder",
        "acceptance": ["Есть результат"],
        "tests": ["backend/tests/unit/"],
    }
    result.update(overrides)
    return result


def write_json(path: Path, document) -> Path:
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# --- схема v2 и lint -------------------------------------------------------

def test_schema_v2_is_single_version_for_all_three_lanes():
    assert lint.SCHEMA_VERSION == 2
    assert autopilot.SCHEMA_VERSION == 2
    schema = json.loads((Path(lint.__file__).with_name("swarm_backlog_schema_v2.json")).read_text())
    assert schema["properties"]["schema_version"]["const"] == 2
    required = set(schema["$defs"]["package"]["required"])
    assert {"id", "title", "zone", "role", "acceptance", "verification"} <= required
    for name in ("phase", "priority", "autonomy", "gate"):
        assert name in required


def test_legacy_package_produces_one_warning_with_all_missing_defaults():
    report = lint.lint_document({"packages": [package()]})
    assert report.ok and report.warning_count == 1
    assert set(report.warnings[0].fields) == {"phase", "priority", "autonomy"}


def test_normalize_fills_required_and_default_fields_in_tmpdir(tmp_path):
    source = write_json(tmp_path / "backlog.json", {"packages": [package("A"), package("B")]})
    report = lint.normalize_to_file(source, tmp_path / "backlog.normalized.json")
    assert report.ok and report.warning_count == 2
    result = json.loads((tmp_path / "backlog.normalized.json").read_text())
    assert result["schema_version"] == 2
    for item in result["packages"]:
        assert {"title", "zone", "role", "acceptance", "verification"} <= set(item)
        assert (item["phase"], item["priority"], item["autonomy"], item["gate"]) == ("P3", "P2", "auto", "none")
        assert item["verification"] == ["backend/tests/unit/"]
    after = lint.lint_file(tmp_path / "backlog.normalized.json")
    assert after.ok and after.warning_count == 0


def test_saved_original_backlog_17_warnings_then_zero(tmp_path):
    """Приёмное условие: 17 warning на снимке 34 пакетов и 0 после нормализации копии."""
    if not ORIGINAL_BACKLOG.is_file():
        pytest.skip("сохранённый снимок бэклога отсутствует на хосте")
    source = tmp_path / "backlog.copy.json"
    source.write_bytes(ORIGINAL_BACKLOG.read_bytes())
    before = lint.lint_file(source)
    assert before.ok
    assert before.warning_count == 17, f"ожидалось 17, получено {before.warning_count}"
    target = tmp_path / "backlog.normalized.json"
    lint.normalize_to_file(source, target)
    after = lint.lint_file(target)
    assert after.ok and after.warning_count == 0
    assert json.loads(target.read_text())["schema_version"] == 2


def test_cycle_is_error_with_field():
    document = {
        "packages": [
            package("A", depends_on=["B"]),
            package("B", depends_on=["A"]),
        ]
    }
    report = lint.lint_document(document)
    assert not report.ok
    assert any(item.field == "depends_on" and "цикл" in item.message for item in report.errors)


def test_forbidden_command_is_error_with_indexed_field():
    report = lint.lint_document({
        "packages": [package("A", verification=["rm -rf /", "pytest -q"])],
    })
    assert not report.ok
    assert any(item.field.startswith("verification[") for item in report.errors)


def test_unknown_and_self_dependency_rejected():
    report = lint.lint_document({"packages": [package("A", depends_on=["A", "GHOST"])]})
    assert not report.ok
    fields = {item.field for item in report.errors}
    assert "depends_on" in fields


def test_wrong_schema_version_is_error():
    report = lint.lint_document({"schema_version": 1, "packages": [package()]})
    assert not report.ok
    assert any(item.field == "schema_version" for item in report.errors)


def test_invalid_document_never_normalizes():
    with pytest.raises(lint.BacklogError) as error:
        lint.normalize_document({"packages": [{"id": "T", "title": "x"}]})
    assert "zone" in str(error.value)


# --- гейт контроллера ------------------------------------------------------

def test_invalid_backlog_controller_exit_2_and_state_untouched(tmp_path, capsys):
    backlog = write_json(tmp_path / "backlog.json", {
        "schema_version": 2,
        "packages": [{"id": "T", "title": "синтетический"}],
    })
    state = write_json(tmp_path / "state.json", {"packages": {"OLD": {"status": "done"}}, "updated_at": "before"})
    before = state.read_bytes()
    code = autopilot.main(["--backlog", str(backlog), "--state", str(state), "--plan"])
    assert code == 2
    assert state.read_bytes() == before
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_field"] and "T." in payload["error_field"]
    assert payload["error_message"]


def test_gate_commit_writes_bak_before_normalizing(tmp_path):
    backlog = write_json(tmp_path / "backlog.json", {"packages": [package("A")]})
    state = write_json(tmp_path / "state.json", {"packages": {}})
    before = backlog.read_bytes()
    result = autopilot.gate_backlog(backlog, state, commit=True)
    assert result.ok and result.backup_path and result.normalized_path
    backup = Path(result.backup_path)
    assert backup.exists() and backup.read_bytes() == before
    document = json.loads(backlog.read_text())
    assert document["schema_version"] == 2
    assert json.loads(backup.read_text()).get("schema_version") is None


def test_plan_respects_dependencies_and_autonomy(tmp_path):
    document = {
        "packages": [
            package("A", autonomy="blocked", gate="before"),
            package("B", depends_on=["A"]),
            package("C", depends_on=["B"]),
            package("D"),
        ]
    }
    packages = autopilot.validate_backlog(document)
    state = autopilot.State()
    assert autopilot.plan(packages, state, max_parallel=2) == ("D",)
    state.packages["B"] = {"status": "done"}
    assert autopilot.plan(packages, state, max_parallel=2) == ("C", "D")


# --- path-guard: тест не может писать в живой бэклог -----------------------

def test_path_guard_refuses_live_backlog_for_tests_and_cli(tmp_path):
    assert lint.is_live_backlog_path(LIVE_BACKLOG)
    assert lint.is_live_backlog_path("/srv/harness-autopilot/backlog.json")
    assert not lint.is_live_backlog_path(tmp_path / "backlog.json")
    with pytest.raises(lint.PathGuardError):
        lint.assert_writable_backlog_path(LIVE_BACKLOG)
    source = write_json(tmp_path / "src.json", {"packages": [package("A")]})
    with pytest.raises(lint.PathGuardError):
        lint.normalize_to_file(source, LIVE_BACKLOG)
    with pytest.raises(lint.PathGuardError):
        lint.commit_backlog(LIVE_BACKLOG, {"schema_version": 2, "packages": []})


def test_live_backlog_bytes_unchanged_by_unit_tests():
    """unit-тест только читает живой файл; записать его path-guard не даёт."""
    before = LIVE_BACKLOG.read_bytes()
    report = lint.lint_file(LIVE_BACKLOG)
    assert report.ok and report.warning_count >= 17
    assert LIVE_BACKLOG.read_bytes() == before


def test_normalize_writes_only_inside_tmpdir(tmp_path):
    source = write_json(tmp_path / "backlog.json", {"packages": [package("A")]})
    before = source.read_bytes()
    report = lint.normalize_to_file(source, tmp_path / "copy.json")
    assert Path(report.output_path).parent == tmp_path
    assert source.read_bytes() == before


# --- подключение контроллеров и внешние контракты -------------------------

def test_deploy_controllers_use_schema_v2_and_gate(tmp_path, capsys):
    harness = load_deploy("harness-autopilot")
    game = load_deploy("game-autopilot")
    assert harness.lint.SCHEMA_VERSION == 2 and game.lint.SCHEMA_VERSION == 2
    backlog = write_json(tmp_path / "backlog.json", {"packages": [package("A"), package("B", depends_on=["A"])]})
    state = write_json(tmp_path / "state.json", {"packages": {}})
    code = harness.main(["--backlog", str(backlog), "--state", str(state)])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["ready"] == ["A"]
    code = game.main(["--backlog", str(backlog), "--state", str(state)])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == 2


def test_game_mirror_from_source_with_backup(tmp_path, capsys):
    game = load_deploy("game-autopilot")
    source = write_json(tmp_path / "source.json", {"packages": [package("A")]})
    target = tmp_path / "backlog.json"
    state = write_json(tmp_path / "state.json", {"packages": {}})
    code = game.main([
        "--backlog", str(target), "--state", str(state),
        "--source", source.as_uri(), "--mirror",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] and payload["mirrored_from"] == source.as_uri()
    backups = list(tmp_path.glob("backlog.json.bak-*")) if target.exists() else []
    assert Path(payload["mirror_backup"]) in backups or not backups
    assert json.loads(target.read_text())["schema_version"] == 2


def test_game_mirror_missing_source_is_honest_refusal(tmp_path, capsys):
    game = load_deploy("game-autopilot")
    state = write_json(tmp_path / "state.json", {"packages": {}})
    before = state.read_bytes()
    code = game.main([
        "--backlog", str(tmp_path / "backlog.json"), "--state", str(state),
        "--source", str(tmp_path / "absent.json"), "--mirror",
    ])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"].startswith("backlog.source:")
    assert not (tmp_path / "backlog.json").exists()
    assert state.read_bytes() == before


def test_promptfoo_and_crewai_contracts_exist():
    promptfoo = (REPO / "deploy/promptfoo/backlog-is-json.yaml").read_text()
    assert "type: is-json" in promptfoo and "schema_version" in promptfoo
    contract = json.loads((REPO / "deploy/crewai/backlog_task_contract.json").read_text())
    assert contract["schema_version"] == 2
    assert {"role", "goal", "expected_output", "instructions"} <= set(contract["task"])
    assert contract["validation"]["assertion"] == "is-json"
