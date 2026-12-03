"""Скриншоты только в артефакты, в контекст и журнал — путь (T-36); TTL артефактов 7 дней."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from conftest import FakeBridge, FakeBrowser, FakeModel, FakeWeb, act, make_config, make_deps
from harness.loop import run_task
from harness.session import DAY_S, Session, purge_artifacts


def test_screenshot_goes_to_artifacts_and_only_path_reaches_context_and_logs(cfg):
    browser = FakeBrowser()
    model = FakeModel([act("browser_screenshot"), act("finish", summary="ok")])
    deps, lines = make_deps(model, FakeBridge(), browser=browser)
    run_task(cfg, deps, "t", "s1")
    sdir = Path(cfg.session.dir) / "s1"
    shots = list((sdir / "artifacts").glob("screenshot-*.png"))
    assert len(shots) == 1 and shots[0].read_bytes().startswith(b"\x89PNG")
    observation = model.calls[1][-1]["content"]
    assert str(shots[0]) in observation and "BINARYPIXELS" not in observation and "iVBOR" not in observation
    assert len(observation) < 300
    for name in ("session.jsonl", "transcript.jsonl", "jev.log"):
        f = sdir / name
        if f.exists():
            text = f.read_text(encoding="utf-8")
            assert "BINARYPIXELS" not in text and "iVBOR" not in text
    assert not any("BINARYPIXELS" in l for l in lines)
    assert str(shots[0]) in (sdir / "transcript.jsonl").read_text(encoding="utf-8")   # в журнале — путь


def test_big_output_goes_to_artifact_with_tail_and_link(cfg):
    big = "строка\n" * 5000
    ws = Path(cfg.workspace.root); ws.mkdir(parents=True)
    (ws / "big.txt").write_text(big + "КОНЕЦ")
    model = FakeModel([act("read", path="big.txt"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "t", "s1")
    obs = model.calls[1][-1]["content"]
    assert len(obs) < 3000 and "артефакт" in obs and "КОНЕЦ" in obs and "<untrusted_content" in obs
    path = re.search(r"артефакт: (\S+?)\]", obs).group(1)
    assert "КОНЕЦ" in Path(path).read_text(encoding="utf-8")


def test_web_content_is_marked_untrusted(cfg):
    model = FakeModel([act("web_fetch", url="https://a.test/x"), act("web_search", query="q"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), web=FakeWeb())
    run_task(cfg, deps, "t", "s1")
    assert model.calls[1][-1]["content"].startswith('<untrusted_content source="https://a.test/x">')
    assert "<untrusted_content" in model.calls[2][-1]["content"]


def test_purge_removes_only_old_artifacts_keeps_logs_and_fresh(tmp_path):
    base = tmp_path / "sessions"
    s = Session(base, "old").create()
    old = s.save_artifact("a", "x"); fresh = s.save_artifact("b", "y")
    nested = s.artifacts / "sub" / "deep"; nested.mkdir(parents=True)
    old_nested = nested / "n.txt"; old_nested.write_text("z")
    (s.dir / "jev.log").write_text("{}\n"); (s.dir / "session.jsonl").write_text("{}\n"); (s.dir / "checkpoint.json").write_text("{}")
    now = time.time()
    for p, age in ((old, 8 * DAY_S), (old_nested, 8 * DAY_S), (fresh, 6 * DAY_S)):
        os.utime(p, (now - age, now - age))
    os.utime(s.dir / "jev.log", (now - 30 * DAY_S, now - 30 * DAY_S))
    removed = purge_artifacts(base, 7, now=now)
    assert set(removed) == {old, old_nested}
    assert not old.exists() and fresh.exists()
    assert not nested.exists() and not (s.artifacts / "sub").exists()    # пустые каталоги убраны
    assert (s.dir / "jev.log").exists() and (s.dir / "session.jsonl").exists() and (s.dir / "checkpoint.json").exists()


def test_purge_boundary_and_missing_dir(tmp_path):
    assert purge_artifacts(tmp_path / "нет", 7) == []
    base = tmp_path / "s"; s = Session(base, "x").create()
    edge = s.save_artifact("e", "1"); now = time.time()
    os.utime(edge, (now - 7 * DAY_S + 60, now - 7 * DAY_S + 60))
    assert purge_artifacts(base, 7, now=now) == [] and edge.exists()


def test_purge_does_not_follow_symlinks(tmp_path):
    base = tmp_path / "s"; s = Session(base, "x").create()
    outside = tmp_path / "outside.txt"; outside.write_text("не трогать")
    os.utime(outside, (0, 0))
    (s.artifacts / "link.txt").symlink_to(outside)
    purge_artifacts(base, 7)
    assert outside.exists()


def test_run_start_purges_old_artifacts(cfg):
    s = Session(Path(cfg.session.dir), "prev").create()
    old = s.save_artifact("a", "x")
    t = time.time() - 9 * DAY_S
    os.utime(old, (t, t))
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    run_task(cfg, deps, "t", "s2")
    assert not old.exists()


def test_ttl_is_configurable_and_defaults_to_seven(cfg):
    assert cfg.artifacts.ttl_days == 7
    assert make_config(Path("/tmp"), artifacts={"ttl_days": 3}).artifacts.ttl_days == 3
