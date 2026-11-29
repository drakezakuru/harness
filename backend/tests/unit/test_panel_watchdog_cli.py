"""Deployment wrapper tests: no systemd mutations, model calls, or actual messages."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def cli(monkeypatch, tmp_path):
    path = ROOT / "deploy" / "panel-redesign-watchdog"
    loader = importlib.machinery.SourceFileLoader("test_panel_watchdog_wrapper", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    monkeypatch.setattr(module, "POSTMAN_INBOX", tmp_path / "inbox")
    monkeypatch.delenv("PANEL_WATCHDOG_ENABLED", raising=False)
    return module


def inject_core(monkeypatch, **attrs):
    module = types.ModuleType("swarmdeck.services.panel_watchdog")
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, module.__name__, module)


def test_missing_and_disabled_runs_skip_without_import_or_writes(cli, monkeypatch, tmp_path, capsys):
    monkeypatch.setitem(sys.modules, "swarmdeck.services.panel_watchdog", None)
    missing = tmp_path / "absent"
    assert cli.main(["--root", str(missing)]) == 0
    assert json.loads(capsys.readouterr().out) == {"action": "skip", "why": "root missing"}
    assert not missing.exists()
    monkeypatch.setenv("PANEL_WATCHDOG_ENABLED", "false")
    assert cli.run(tmp_path) == {"action": "skip", "why": "disabled"}


@pytest.mark.parametrize("flag", ["--observe", "--status", "status", "observe"])
def test_observation_only_calls_observe_without_notifications(cli, monkeypatch, tmp_path, capsys, flag):
    class Observer:
        def __init__(self, root):
            assert root == str(tmp_path)

        def observe(self):
            return {"name": "panel-redesign", "state": "blocked"}

    inject_core(monkeypatch, PanelWatchdog=Observer,
                run_guarded=lambda **_: pytest.fail("read-only probe tried recovery"))
    monkeypatch.setattr(cli, "notify", lambda _: pytest.fail("probe tried notification"))
    before = list(tmp_path.iterdir())
    assert cli.main([flag, "--root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "blocked"
    assert list(tmp_path.iterdir()) == before


def test_run_passes_shared_callback_and_failure_is_nonzero(cli, monkeypatch, tmp_path, capsys):
    def run_guarded(root, notify):
        assert root == str(tmp_path)
        assert notify is cli.notify
        return {"action": "notification_error", "notification_error": "RuntimeError"}

    inject_core(monkeypatch, run_guarded=run_guarded)
    assert cli.main(["--root", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["action"] == "notification_error"


def test_errors_print_safe_type_only(cli, monkeypatch, tmp_path, capsys):
    def broken(**kwargs):
        raise RuntimeError("sensitive exception detail must not be printed")

    inject_core(monkeypatch, run_guarded=broken)
    assert cli.main(["--root", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out) == {"action": "error", "error": "RuntimeError"}


def test_notification_queues_atomic_canonical_event_before_delivery(cli, monkeypatch):
    cli.POSTMAN_INBOX.mkdir()
    observed = []

    def delivered(text):
        files = list(cli.POSTMAN_INBOX.glob("*.json"))
        assert len(files) == 1
        observed.append(json.loads(files[0].read_text()))
        return True

    monkeypatch.setattr(cli, "telegram", delivered)
    assert cli.notify("Test title\nTest body") is True
    assert observed[0] == {
        "ts": observed[0]["ts"], "source": "panel-redesign-watchdog", "severity": "warn",
        "kind": "panel-redesign", "subject": "panel-redesign", "dedup_key": observed[0]["dedup_key"],
        "title": "Test title", "body": "Test body",
    }
    assert list(cli.POSTMAN_INBOX.glob(".panel*")) == []
    assert next(cli.POSTMAN_INBOX.glob("*.json")).stat().st_mode & 0o777 == 0o600


def test_atomic_publish_failure_leaves_no_partial_json(cli, monkeypatch):
    cli.POSTMAN_INBOX.mkdir()

    def fail(*args):
        raise OSError("disk")

    monkeypatch.setattr(cli.os, "replace", fail)
    with pytest.raises(OSError):
        cli.queue_notification("test")
    assert list(cli.POSTMAN_INBOX.iterdir()) == []


def test_queue_alone_is_not_delivery(cli, monkeypatch):
    cli.POSTMAN_INBOX.mkdir()
    monkeypatch.setattr(cli, "telegram", lambda _: False)
    with pytest.raises(RuntimeError, match="delivery not confirmed"):
        cli.notify("test")
    assert len(list(cli.POSTMAN_INBOX.glob("*.json"))) == 1


def test_notification_disk_failure_still_attempts_delivery_and_is_visible(cli, monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "telegram", lambda text: sent.append(text) or True)
    with pytest.raises(RuntimeError, match="queue failed"):
        cli.notify("test")
    assert sent == ["test"]
    assert not cli.POSTMAN_INBOX.exists()


def test_existing_harness_notifier_is_reused_without_reading_credentials(cli, monkeypatch, tmp_path):
    source = tmp_path / "harness_watchdog.py"
    source.write_text("def telegram(text):\n    return text == 'synthetic'\n")
    monkeypatch.setattr(cli, "HARNESS_WATCHDOG", str(source))
    assert cli.telegram("synthetic") is True
    assert cli.telegram("other") is False


@pytest.mark.parametrize("preexisting", [False, True])
def test_harness_dataclass_notifier_loads_and_module_registry_is_restored(cli, monkeypatch, tmp_path, preexisting):
    name = "panel_watchdog_harness_notifier"
    previous = types.ModuleType(name)
    if preexisting:
        monkeypatch.setitem(sys.modules, name, previous)
    else:
        monkeypatch.delitem(sys.modules, name, raising=False)
    source = tmp_path / "dataclass_notifier.py"
    source.write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class Message:\n"
        "    text: str\n"
        "def telegram(text):\n"
        "    return Message(text).text == 'synthetic'\n"
    )
    monkeypatch.setattr(cli, "HARNESS_WATCHDOG", str(source))
    assert cli.telegram("synthetic") is True
    if preexisting:
        assert sys.modules[name] is previous
    else:
        assert name not in sys.modules


@pytest.mark.parametrize("preexisting", [False, True])
def test_harness_module_registry_is_restored_on_import_failure(cli, monkeypatch, tmp_path, preexisting):
    name = "panel_watchdog_harness_notifier"
    previous = types.ModuleType(name)
    if preexisting:
        monkeypatch.setitem(sys.modules, name, previous)
    else:
        monkeypatch.delitem(sys.modules, name, raising=False)
    source = tmp_path / "broken_notifier.py"
    source.write_text("raise ValueError('broken import')\n")
    monkeypatch.setattr(cli, "HARNESS_WATCHDOG", str(source))
    with pytest.raises(ValueError):
        cli.telegram("synthetic")
    if preexisting:
        assert sys.modules[name] is previous
    else:
        assert name not in sys.modules


def test_delivery_exceptions_do_not_leak_details(cli, monkeypatch):
    cli.POSTMAN_INBOX.mkdir()

    def failed(_):
        raise ValueError("sensitive URL")

    monkeypatch.setattr(cli, "telegram", failed)
    with pytest.raises(RuntimeError, match=r"delivery failed \(ValueError\)") as exc:
        cli.notify("test")
    assert "sensitive" not in str(exc.value)


def test_explicit_notification_self_test_is_fixed_and_never_runs_recovery(cli, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "notify", lambda text: sent.append(text) or True)
    monkeypatch.setattr(cli, "run", lambda _: pytest.fail("notification self-test tried recovery"))
    assert cli.main(["--self-test-notification"]) == 0
    assert sent == [cli.NOTIFICATION_TEST_TEXT]
    assert json.loads(capsys.readouterr().out)["delivered"] is True
    with pytest.raises(SystemExit):
        cli.main(["--observe", "--self-test-notification"])


def test_service_and_timer_are_bounded_and_independent():
    service = (ROOT / "deploy" / "panel-redesign-watchdog.service").read_text()
    timer = (ROOT / "deploy" / "panel-redesign-watchdog.timer").read_text()
    assert "Type=oneshot" in service
    assert "ExecStart=/usr/bin/python3 /usr/local/bin/panel-redesign-watchdog" in service
    assert "TimeoutStartSec=120" in service
    assert "NoNewPrivileges=true" in service
    assert "OnBootSec=1min" in timer and "OnUnitActiveSec=1min" in timer
    assert "WantedBy=timers.target" in timer


def test_controller_unit_survives_transient_collection_without_unbounded_restarts():
    service = (ROOT / "deploy" / "panel-redesign-20261023-controller.service").read_text()
    assert "Type=exec" in service and "Restart=no" in service
    assert "Restart=on-failure" not in service
    assert "RestartSec=" not in service
    assert "RestartPreventExitStatus=2" in service
    assert "ConditionPathExists=/srv/work/panel-redesign-20261023-1630/config.json" in service
    assert "ConditionPathExists=/srv/work/panel-redesign-20261023-1630/state.json" in service
    assert "ExecStart=/usr/bin/python3 /srv/work/panel-redesign-20261023-1630/control/launch.py" in service
