"""Надзиратель (deploy/overseer.py) и лекарь (deploy/fixer-run) видят и лечат автопилот харнесса, а старых агентов не тревожат.

Скрипты грузятся по пути (deploy/ не пакет); каталоги, сторож и сеть подменены, прод-файлы не трогаются.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def load(name: str, filename: str):
    path = ROOT / "deploy" / filename
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


overseer = load("roy_overseer", "overseer.py")
fixer_run = load("roy_fixer_run", "fixer-run")


def agent(**over):
    base = {"name": "roy-x", "done": False, "alive": False, "log_age_s": 60, "log_size": 10, "bridge_conn": 0,
            "changed_files": 0, "tail": "", "mission": ""}
    base.update(over)
    return base


# ---------- честная проверка «жив ли агент» ----------

def test_a_process_mentioning_the_folder_in_its_arguments_is_not_the_agent(tmp_path):
    folder = tmp_path / "roy-ghost"
    folder.mkdir()
    # то, что раньше находил grep: чужой процесс, в чьей строке запуска есть и «opencode run», и путь к папке
    import subprocess

    holder = subprocess.Popen(["sleep", "30"], cwd=tmp_path)  # cwd не папка агента
    try:
        assert overseer.agent_alive(str(folder)) is False
    finally:
        holder.kill()
        holder.wait()


def test_a_process_whose_comm_and_cwd_match_is_alive(tmp_path, monkeypatch):
    folder = tmp_path / "roy-live"
    folder.mkdir()
    real = {"comm": "opencode.exe", "cwd": str(folder)}
    pid = str(os.getpid())

    original_open, original_readlink = open, os.readlink

    def fake_open(path, *args, **kwargs):
        if str(path) == f"/proc/{pid}/comm":
            import io
            return io.StringIO(real["comm"] + "\n")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(overseer.os, "listdir", lambda p: [pid] if p == "/proc" else [])
    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(overseer.os, "readlink", lambda p: real["cwd"] if p == f"/proc/{pid}/cwd" else original_readlink(p))
    assert overseer.agent_alive(str(folder)) is True
    real["cwd"] = str(tmp_path / "elsewhere")
    assert overseer.agent_alive(str(folder)) is False


# ---------- давно брошенные не превращаются в «dead» ----------

def test_a_long_abandoned_agent_is_not_sick_but_a_fresh_death_is():
    assert overseer.heuristic(agent(log_age_s=overseer.ABANDONED_AFTER + 1), {}) == "abandoned"
    assert overseer.heuristic(agent(log_age_s=-1), {}) == "abandoned"
    assert overseer.heuristic(agent(log_age_s=600), {}) == "dead"
    assert overseer.heuristic(agent(done=True), {}) == "done"
    assert "abandoned" not in fixer_run.SICK  # лекарь таких не поднимает


def test_the_fixer_never_touches_rows_that_are_not_agent_folders():
    sick = [("harness-autopilot", "dead"), ("fixer", "silent"), ("roy-a", "dead")]
    handled = [n for n, v in sick if v in fixer_run.SICK and fixer_run.re.match(r"^(roy|game)-", n)]
    assert handled == ["roy-a"]


# ---------- строка автопилота ----------

def patch_watchdog(monkeypatch, tmp_path, row):
    source = tmp_path / "watchdog.py"
    source.write_text("class Watchdog:\n    def __init__(self, root, notify=None):\n        pass\n"
                      f"    def observe(self):\n        return {row!r}\n")
    monkeypatch.setattr(overseer, "WATCHDOG_PY", str(source))
    monkeypatch.setattr(overseer, "FIXER_LOG", str(tmp_path / "fixer.log"))
    (tmp_path / "fixer.log").write_text("fixer: все здоровы\n")


@pytest.fixture(autouse=True)
def isolated_panel_root(monkeypatch, tmp_path):
    monkeypatch.delenv("PANEL_WATCHDOG_ROOT", raising=False)
    monkeypatch.delenv("PANEL_WATCHDOG_ENABLED", raising=False)
    monkeypatch.setattr(overseer, "PANEL_DIR", str(tmp_path / "no-panel-root"))


def row(**over):
    base = {"name": "harness-autopilot", "state": "ok", "note": "этап 3/12", "alive": True, "log_age_s": 30, "changed_files": 0,
            "done": False, "guard_age_s": 60}
    base.update(over)
    return base


def test_the_autopilot_row_is_added_and_a_silent_guard_is_called_out(monkeypatch, tmp_path):
    patch_watchdog(monkeypatch, tmp_path, row())
    rows = overseer.system_rows()
    assert [r["name"] for r in rows] == ["harness-autopilot"]
    assert rows[0]["state"] == "ok"
    patch_watchdog(monkeypatch, tmp_path, row(guard_age_s=overseer.GUARD_SILENT_AFTER + 60))
    silent = overseer.system_rows()[0]
    assert silent["state"] == "silent" and "сторож автопилота молчит" in silent["note"]


def test_a_completed_run_is_never_reported_as_a_silent_guard(monkeypatch, tmp_path):
    patch_watchdog(monkeypatch, tmp_path, row(state="done", done=True, guard_age_s=99999))
    assert overseer.system_rows()[0]["state"] == "done"


def test_a_missing_or_broken_watchdog_never_breaks_the_overseer(monkeypatch, tmp_path):
    monkeypatch.setattr(overseer, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(overseer, "LOG", str(tmp_path / "state" / "overseer.log"))
    monkeypatch.setattr(overseer, "WATCHDOG_PY", str(tmp_path / "нет.py"))
    monkeypatch.setattr(overseer, "FIXER_LOG", str(tmp_path / "fixer.log"))
    (tmp_path / "fixer.log").write_text("x")
    assert overseer.system_rows() == []


def test_a_silent_fixer_is_reported(monkeypatch, tmp_path):
    patch_watchdog(monkeypatch, tmp_path, row())
    old = time.time() - overseer.FIXER_SILENT_AFTER - 600
    os.utime(tmp_path / "fixer.log", (old, old))
    names = {r["name"]: r for r in overseer.system_rows()}
    assert names["fixer"]["state"] == "silent" and "не отчитывался" in names["fixer"]["note"]


# ---------- полный цикл надзирателя на подмене каталогов ----------

def run_cycle(monkeypatch, tmp_path, rows, agents=()):
    monkeypatch.setattr(overseer, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(overseer, "STATUS_MD", str(tmp_path / "state" / "status.md"))
    monkeypatch.setattr(overseer, "STATUS_JSON", str(tmp_path / "state" / "status.json"))
    monkeypatch.setattr(overseer, "PREV", str(tmp_path / "state" / "prev.json"))
    monkeypatch.setattr(overseer, "LOG", str(tmp_path / "state" / "overseer.log"))
    monkeypatch.setattr(overseer, "agent_dirs", lambda: iter(agents))
    monkeypatch.setattr(overseer, "collect", lambda d: dict(d))
    monkeypatch.setattr(overseer, "system_rows", lambda: rows)
    monkeypatch.setattr(overseer, "llm_verdicts", lambda items: {})
    sent: list[str] = []
    monkeypatch.setattr(overseer, "tg", sent.append)
    overseer.main()
    return sent, (tmp_path / "state" / "status.md").read_text(encoding="utf-8")


def test_status_md_keeps_the_format_the_fixer_and_supervisor_parse(monkeypatch, tmp_path):
    sent, text = run_cycle(monkeypatch, tmp_path, [row()], agents=[agent(name="roy-a", done=True)])
    assert "- **roy-a**: done" in text
    assert "- **harness-autopilot**: ok" in text
    import re

    parsed = [(m.group(1), m.group(2)) for line in text.splitlines()
              if (m := re.match(r"- \*\*((?:roy|game)-[a-z0-9\-]+)\*\*: (\w+)", line.strip()))]
    assert parsed == [("roy-a", "done")]  # лекарь видит только папки агентов
    assert sent == []


def test_autopilot_trouble_is_left_to_its_own_guard_but_a_silent_guard_is_alerted(monkeypatch, tmp_path):
    sent, _ = run_cycle(monkeypatch, tmp_path, [row(state="blocked", note="причина")])
    assert sent == []  # блокировку автопилота оповещает и лечит сторож, дублей в чат нет
    sent, _ = run_cycle(monkeypatch, tmp_path / "second", [row(state="silent", note="сторож автопилота молчит 50 мин")])
    assert len(sent) == 1 and "harness-autopilot" in sent[0] and "silent" in sent[0]


def test_abandoned_agents_neither_alert_nor_reach_the_fixer(monkeypatch, tmp_path):
    old = agent(name="roy-old", log_age_s=overseer.ABANDONED_AFTER + 10)
    sent, text = run_cycle(monkeypatch, tmp_path, [], agents=[old])
    assert "- **roy-old**: abandoned" in text and sent == []


# ---------- лекарь: автопилот лечится первым и изолированно ----------

def test_the_fixer_heals_the_autopilot_first_and_a_broken_guard_does_not_stop_it(monkeypatch, tmp_path, capsys):
    guard = tmp_path / "watchdog.py"
    guard.write_text("def run_guarded(root, notify=None):\n    return {'action': 'retry', 'why': 'agent left no report.json'}\n"
                     "def telegram(text):\n    return True\n")
    monkeypatch.setattr(fixer_run, "WATCHDOG_PY", str(guard))
    monkeypatch.setattr(fixer_run, "LOG", str(tmp_path / "fixer.log"))
    assert fixer_run.heal_autopilot()["action"] == "retry"
    assert "автопилот харнесса" in (tmp_path / "fixer.log").read_text()
    guard.write_text("raise RuntimeError('сломан')\n")
    assert fixer_run.heal_autopilot() == {"action": "error"}  # исключение не вылетает наружу


def test_the_overseer_model_uses_a_bridge_that_accepts_its_key():
    assert overseer.MODEL_URL.startswith("http://127.0.0.1:12057/") and overseer.MODEL_KEY == "zbrain2api"
    assert "12044" not in overseer.MODEL_URL


# ---------- лекарь перезапускает на мосту own и сам кладёт конфиг ----------

REGISTRY = {"version": 1, "default": "zb/sonnet-5.5", "providers": {
    "own": {"npm": "@ai-sdk/openai-compatible", "name": "own", "baseURL": "http://127.0.0.1:12046/v1", "apiKey": "own",
            "models": {"deepseek-v4.1-flash-1017": {"name": "deepseek-v4.1-flash-1017"}, "deepseek-v4.1-flash": {"name": "deepseek-v4.1-flash"}}},
    "zb": {"npm": "@ai-sdk/openai-compatible", "name": "zbrain", "baseURL": "http://127.0.0.1:12057/v1", "apiKey": "zbrain2api",
           "models": {"sonnet-5.5": {"name": "claude-sonnet-5.5"}}}}}


@pytest.fixture
def healer(tmp_path, monkeypatch):
    registry = tmp_path / "models.json"
    registry.write_text(json.dumps(REGISTRY))
    monkeypatch.setenv("ROY_MODELS_FILE", str(registry))
    monkeypatch.setattr(fixer_run, "MODELS_BIN", str(ROOT / "deploy" / "roy-models"))
    monkeypatch.setattr(fixer_run, "LOG", str(tmp_path / "fixer.log"))
    monkeypatch.setattr(fixer_run, "PREAMBLE", str(tmp_path / "нет-преамбулы.txt"))
    folder = tmp_path / "roy-old"
    folder.mkdir()
    (folder / "PROMPT.txt").write_text("задание")
    (folder / "opencode.json").write_text(json.dumps({"provider": {"ds": {}}}))  # как у 86 старых агентов: только ds
    launched = []
    real_popen = fixer_run.subprocess.Popen

    class Spy:
        """Перехватывает argv запуска scratch; roy-models идёт как есть."""

        def __new__(cls, argv, **kw):
            if isinstance(argv, list) and argv[:2] == ["bash", "-c"] and "--operation" in argv:
                launched.append(argv)
                return object()
            return real_popen(argv, **kw)

    monkeypatch.setattr(fixer_run, "scratch_bin", lambda: "/stub/swarm-scratch")
    monkeypatch.setattr(fixer_run, "scratch_ready", lambda *args: 12345)
    monkeypatch.setattr(fixer_run.subprocess, "Popen", Spy)
    return folder, registry, launched


def test_the_fixer_uses_the_own_bridge_for_both_ladder_steps():
    assert fixer_run.HEAL_MODEL.startswith("own/") and fixer_run.FALLBACK_MODEL.startswith("own/")
    assert fixer_run.HEAL_MODEL != fixer_run.FALLBACK_MODEL  # remodel меняет модель, а не повторяет ту же
    assert "ds/" not in fixer_run.HEAL_MODEL + fixer_run.FALLBACK_MODEL
    source = (ROOT / "deploy" / "fixer-run").read_text()
    assert '"ds/' not in source  # в лекаре не осталось ни одного жёсткого ds/...


def test_launch_rewrites_the_old_agent_config_from_the_registry_before_starting(healer):
    folder, _registry, launched = healer
    assert fixer_run.launch(str(folder), "продолжи", model=fixer_run.FALLBACK_MODEL) is True
    config = json.loads((folder / "opencode.json").read_text())
    assert set(config["provider"]) == {"own", "zb"}  # у агента появился провайдер own, которого раньше не было
    assert config["provider"]["own"]["options"]["baseURL"] == "http://127.0.0.1:12046/v1"
    assert not (folder / "opencode.json.new").exists()
    assert len(launched) == 1
    assert launched[0][launched[0].index("--model") + 1] == "own/deepseek-v4.1-flash"
    assert launched[0][launched[0].index("--operation") + 1] == "fixer"


def test_a_model_missing_from_the_registry_cancels_the_restart_and_keeps_the_old_config(healer):
    folder, _registry, launched = healer
    before = (folder / "opencode.json").read_text()
    assert fixer_run.launch(str(folder), "x", model="own/нет-такой") is False
    assert launched == [] and (folder / "opencode.json").read_text() == before
    assert "перезапуск отменён" in Path(fixer_run.LOG).read_text()


def test_a_missing_registry_cancels_the_restart_instead_of_launching_a_broken_agent(healer, tmp_path, monkeypatch):
    folder, _registry, launched = healer
    monkeypatch.setenv("ROY_MODELS_FILE", str(tmp_path / "нет.json"))
    assert fixer_run.launch(str(folder), "x") is False
    assert launched == [] and json.loads((folder / "opencode.json").read_text()) == {"provider": {"ds": {}}}


# ---------- панель: независимый installed watchdog, без модели ----------

def fake_panel(monkeypatch, *, observation=None, runner=None):
    import types

    import swarmdeck.services

    module = types.ModuleType("swarmdeck.services.panel_watchdog")

    class PanelWatchdog:
        def __init__(self, root):
            self.root = root

        def observe(self):
            return dict(observation)

    module.PanelWatchdog = PanelWatchdog
    module.run_guarded = runner
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(swarmdeck.services, "panel_watchdog", module, raising=False)
    return module


def test_panel_row_observes_installed_module_and_detects_silent_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(overseer, "PANEL_DIR", str(tmp_path))
    observation = row(name="panel-redesign", log_size=42)
    fake_panel(monkeypatch, observation=observation)
    patch_watchdog(monkeypatch, tmp_path, row())
    rows = overseer.system_rows()
    assert [item["name"] for item in rows] == ["panel-redesign", "harness-autopilot"]
    assert rows[0]["log_size"] == 42
    observation["guard_age_s"] = 301
    assert overseer.panel_row()["state"] == "silent"
    observation.update(state="done", done=True)
    assert overseer.panel_row()["state"] == "done"


def test_panel_disabled_or_missing_root_skips_import(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "swarmdeck.services.panel_watchdog", None)
    assert overseer.panel_row() is None
    monkeypatch.setattr(overseer, "PANEL_DIR", str(tmp_path))
    monkeypatch.setenv("PANEL_WATCHDOG_ENABLED", "0")
    assert overseer.panel_row() is None
    monkeypatch.setenv("PANEL_WATCHDOG_ROOT", str(tmp_path / "absent"))
    assert fixer_run.heal_panel() == {"action": "skip", "why": "disabled"}
    monkeypatch.delenv("PANEL_WATCHDOG_ENABLED")
    assert fixer_run.heal_panel() == {"action": "skip", "why": "root missing"}
    assert not (tmp_path / "absent").exists()


def test_panel_import_failure_is_visible_in_overseer(monkeypatch, tmp_path):
    monkeypatch.setattr(overseer, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(overseer, "PANEL_DIR", str(tmp_path))
    monkeypatch.setattr(overseer, "LOG", str(tmp_path / "overseer.log"))
    monkeypatch.setitem(sys.modules, "swarmdeck.services.panel_watchdog", None)
    assert overseer.panel_row()["state"] == "error"


@pytest.mark.parametrize("state", ["dead", "blocked", "stale", "unknown", "error", "notification_error", "silent"])
def test_panel_failures_are_not_abandoned_suppressed_or_sent_to_model(monkeypatch, tmp_path, state):
    observation = row(name="panel-redesign", state=state, alive=False, log_age_s=-1)
    sent, text = run_cycle(monkeypatch, tmp_path, [observation])
    assert f"**panel-redesign**: {state}" in text
    assert len(sent) == 1
    monkeypatch.setattr(overseer, "llm_verdicts", lambda _: pytest.fail("panel must not call model"))
    overseer.main()


def test_fixer_imports_installed_panel_and_passes_shared_notifier(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("PANEL_WATCHDOG_ROOT", str(tmp_path))
    fake_panel(monkeypatch, runner=lambda **kwargs: calls.append(kwargs) or {"action": "restart_service"})
    monkeypatch.setattr(fixer_run, "LOG", str(tmp_path / "fixer.log"))
    assert fixer_run.heal_panel()["action"] == "restart_service"
    assert calls[0]["root"] == str(tmp_path)
    assert calls[0]["notify"].__name__ == "notify"
    assert "панель: сторож" in (tmp_path / "fixer.log").read_text()


def test_fixer_panel_notification_failure_is_visible_and_harness_still_runs(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("PANEL_WATCHDOG_ROOT", str(tmp_path))
    fake_panel(monkeypatch, runner=lambda **_: {"action": "notification_error", "notification_error": True})
    monkeypatch.setattr(fixer_run, "LOG", str(tmp_path / "fixer.log"))
    monkeypatch.setattr(fixer_run, "STATE_DIR", str(tmp_path / "fixer"))
    monkeypatch.setattr(fixer_run, "read_status", lambda: [])
    monkeypatch.setattr(fixer_run, "heal_autopilot", lambda: calls.append("harness"))
    fixer_run.main()
    assert calls == ["harness"]
    assert "notification_error" in (tmp_path / "fixer.log").read_text()


def test_fixer_dispatches_panel_before_broken_harness_and_keeps_generic_cycle(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("PANEL_WATCHDOG_ROOT", str(tmp_path))
    fake_panel(monkeypatch, runner=lambda **_: calls.append("panel") or {"action": "none"})
    guard = tmp_path / "broken-watchdog.py"
    guard.write_text("raise RuntimeError('broken harness')\n")
    monkeypatch.setattr(fixer_run, "WATCHDOG_PY", str(guard))
    monkeypatch.setattr(fixer_run, "LOG", str(tmp_path / "fixer.log"))
    monkeypatch.setattr(fixer_run, "STATE_DIR", str(tmp_path / "fixer"))
    monkeypatch.setattr(fixer_run, "read_status", lambda: calls.append("generic") or [])
    fixer_run.main()
    assert calls == ["panel", "generic"]
    assert "автопилот харнесса: сторож недоступен" in (tmp_path / "fixer.log").read_text()
