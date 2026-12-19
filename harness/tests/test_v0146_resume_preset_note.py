"""0.1.4.6 tail (HANDOFF): a session started from a preset is not an interrupted run.

`--resume` on such a session told the model «Запуск был прерван и возобновлён», which is inaccurate: the run
was never interrupted, its context was restored from a preset. The checkpoint keeps the preset it was
created from, and the resume note says so.
"""

from __future__ import annotations

from pathlib import Path

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.loop import PHASE_PLAN, resume_task, run_task
from sqwidix.session import Session
from sqwidix.trust import TRUST_STORE_ENV, TrustStore

from sqwidix import session_presets as sp

INTERRUPTED = "Запуск был прерван и возобновлён с чекпоинта"
FROM_PRESET = "Контекст этой сессии восстановлен из пресета"


def _project(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(sp.PRESETS_DIR_ENV, raising=False)
    store = TrustStore(tmp_path / "trust" / "trusted.toml")
    monkeypatch.setenv(TRUST_STORE_ENV, str(store.path))
    root = tmp_path / "proj"
    work = root / "work"
    work.mkdir(parents=True)
    cfg = make_config(root, workspace={"root": str(work)}, session={"dir": str(root / "sessions")})
    return root, work, cfg, store


def _first_call(model: FakeModel) -> list[str]:
    return [str(m.get("content")) for m in model.calls[0]]


def test_resume_of_an_interrupted_run_keeps_the_interruption_note(tmp_path: Path, monkeypatch) -> None:
    _root, _work, cfg, _store = _project(tmp_path, monkeypatch)
    # Paused on the owner's plan review: a real interruption of the run, resumable by design.
    model = FakeModel([act("plan_write", plan="# Plan\n- step 1", summary="plan")])
    deps, _ = make_deps(model, phase=PHASE_PLAN)
    first = run_task(cfg, deps, "задача", "s-interrupted")
    assert first.stop_reason == "waiting_plan" and first.partial is True

    again = FakeModel([act("finish", summary="resumed")])
    deps2, _ = make_deps(again, phase=PHASE_PLAN)
    assert resume_task(cfg, deps2, "s-interrupted").stop_reason == "finish"
    contents = _first_call(again)
    assert any(INTERRUPTED in c for c in contents)
    assert not any(FROM_PRESET in c for c in contents)


def test_resume_of_a_preset_session_says_the_context_came_from_the_preset(tmp_path: Path, monkeypatch) -> None:
    root, work, cfg, store = _project(tmp_path, monkeypatch)
    source = FakeModel([act("finish", summary="source done")])
    deps, _ = make_deps(source)
    assert run_task(cfg, deps, "исходная задача", "s-source").stop_reason == "finish"
    presets = home_presets(root)
    sp.save_preset(sp.SaveRequest(name="base", session_dir=Path(cfg.session.dir) / "s-source", cfg=cfg,
                                  workspace=work), root=presets)

    target = root / "target"
    target.mkdir()
    store.trust(target)
    result = sp.apply_preset("base", target, sessions_dir=Path(cfg.session.dir), root=presets,
                             trust_store=store, task="продолжи отсюда")

    again = FakeModel([act("finish", summary="resumed")])
    deps2, _ = make_deps(again)
    assert resume_task(cfg, deps2, result.session_id).stop_reason == "finish"
    contents = _first_call(again)
    assert any(FROM_PRESET in c and "base" in c for c in contents)
    assert not any(INTERRUPTED in c for c in contents)
    # The marker survives the run's own checkpoints, so a later resume says the same.
    cp = Session(Path(cfg.session.dir), result.session_id).read_checkpoint()
    assert (cp.get("preset") or {}).get("slug") == "base"


def home_presets(root: Path) -> Path:
    """Presets directory of the test HOME (`~/.sqwidix/presets`)."""
    return root.parent / "home" / ".sqwidix" / "presets"
