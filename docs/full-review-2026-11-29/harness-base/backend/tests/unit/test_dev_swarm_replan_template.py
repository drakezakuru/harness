"""Standalone fresh-controller integration fragment; no units or live services."""
import hashlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SOURCE = Path(__file__).resolve().parents[3] / "deploy/dev-swarm/replan_template.py"


def load(path):
    spec = importlib.util.spec_from_file_location("isolated_replan_template", path)
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


@pytest.fixture
def template():
    return load(SOURCE)


@pytest.mark.parametrize("state,default,expected", [
    ({"stage": 2}, 4, 4), ({"stage": 2}, 2, 2),
    ({"stage": 2, "automatic_repair_epoch_start": 6, "automatic_repair_epoch_stage": 2}, 2, 8),
    ({"stage": 2, "automatic_repair_epoch_start": 6, "automatic_repair_epoch_stage": 1}, 2, 2),
    ({"stage": 0, "automatic_repair_epoch_start": 6}, 4, 8),
    ({"stage": 2, "automatic_repair_epoch_start": 6}, 4, 4),
    ({"stage": 2, "automatic_repair_epoch_start": 6, "automatic_repair_epoch_stage": 2,
      "automatic_repair_epoch_limit": 9}, 2, 9),
])
def test_stage_budget(template, state, default, expected):
    assert template.repair_attempt_limit(state, default) == expected


@pytest.mark.parametrize("fields", [
    {"automatic_repair_epoch_start": True}, {"automatic_repair_epoch_start": -1},
    {"automatic_repair_epoch_stage": "0"}, {"automatic_repair_epoch_limit": False},
    {"automatic_repair_epoch_start": 6, "automatic_repair_epoch_limit": 5},
])
def test_invalid_epoch(template, fields):
    with pytest.raises(ValueError):
        template.repair_attempt_limit({"stage": 0, **fields}, 2)


def test_acceptance_reset_does_not_leak_budget(template):
    state = {"stage": 0, "automatic_repair_epoch_start": 6,
             "automatic_repair_epoch_stage": 0, "automatic_repair_epoch_limit": 8}
    state.update(stage=1, **template.accepted_epoch_reset(1))
    assert template.repair_attempt_limit(state, 2) == 2


def test_fresh_runtime_contains_content_pinned_helper_and_template(template, tmp_path):
    destination = tmp_path / "closure"
    pins = template.pin_runtime(destination)
    assert set(pins) == {"auto_replan.py", "replan_template.py"}
    assert destination.stat().st_mode & 0o777 == 0o700
    for name, sha in pins.items():
        assert hashlib.sha256((destination / name).read_bytes()).hexdigest() == sha
        assert (destination / name).stat().st_mode & 0o777 == 0o444
    copied = load(destination / "replan_template.py")
    checks = []
    verifier = SimpleNamespace(safe_abs=lambda p, trusted=False: checks.append((p, trusted)) or p,
                               read_regular=lambda p: p.read_bytes())
    helper = copied._load_helper(verifier)
    assert helper.eligible("invalid builder report")
    assert checks == [(destination / "auto_replan.py", True)]
    assert not (destination / "__pycache__").exists()
    with pytest.raises(FileExistsError):
        template.pin_runtime(destination)


def test_absolute_helper_delegation_and_alias_restore(template, tmp_path, monkeypatch):
    helper = tmp_path / "auto_replan.py"
    helper.write_text("def replan(obj, stage, reason, *, trusted, max_repairs=2):\n"
                      "    return (obj, stage, reason, trusted, max_repairs)\n")
    monkeypatch.setattr(template, "__file__", str(tmp_path / "replan_template.py"))
    alias = "_dev_swarm_auto_replan_" + hashlib.sha256(str(helper).encode()).hexdigest()[:16]
    prior = ModuleType(alias)
    monkeypatch.setitem(sys.modules, alias, prior)
    verifier = SimpleNamespace(safe_abs=lambda p, trusted=False: p, read_regular=lambda p: p.read_bytes())
    obj, stage = object(), {"id": "test"}
    assert template.replan_exhausted(obj, stage, "failure", trusted=verifier) == (
        obj, stage, "failure", verifier, 2)
    assert sys.modules[alias] is prior


def test_helper_path_protection_error_propagates(template):
    def unsafe(*a, **kw):
        raise OSError("unprotected closure")
    with pytest.raises(OSError, match="unprotected closure"):
        template.replan_exhausted(object(), {}, "failure", trusted=SimpleNamespace(safe_abs=unsafe))
