"""Overlay-каталоги агентов роя (L8-ROY-OVERLAY): монтирование, уборка, реапер, фолбэк.

Две части:
- юнит-тесты с подменёнными runner/proc — без реальных монтирований;
- интеграционные тесты с настоящим `mount -t overlay` (пропускаются, если ядро/права
  не позволяют): размер верхнего слоя равен размеру правки, база не меняется,
  уборка не оставляет мусорных монтирований.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmdeck.services import roy_copies, roy_overlay, roy_worker
from swarmdeck.services.roy_overlay import OverlayError, OverlayLayout
from swarmdeck.services.roy_worker import ActiveJob, Worker, WorkerConfig, WorkerError

ROOT = Path(__file__).resolve().parents[3]


class FakeRunner:
    """Подмена subprocess.run: очередь кодов возврата/исключений, журнал вызовов."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        item = self.results.pop(0) if self.results else 0
        if isinstance(item, Exception):
            raise item
        code = item if isinstance(item, int) else 0
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="mount: ошибка" if code else "")


def write_mountinfo(proc: Path, entries: list[tuple[str, str, str]]) -> None:
    lines = [
        f"{100 + i} 99 0:{50 + i} / {point} rw,relatime - {fstype} {fstype} {options}"
        for i, (point, fstype, options) in enumerate(entries)
    ]
    (proc / "self").mkdir(parents=True, exist_ok=True)
    (proc / "self" / "mountinfo").write_text("\n".join(lines) + "\n", encoding="utf-8")


def overlay_options(layout: OverlayLayout) -> str:
    return f"rw,lowerdir={layout.lower},upperdir={layout.upper},workdir={layout.work}"


def make_layout(tmp_path: Path, name: str = "roy-agent") -> OverlayLayout:
    base = tmp_path / "roy-base"
    base.mkdir(exist_ok=True)
    (base / "tracked.txt").write_text("base\n", encoding="utf-8")
    return roy_overlay.layout_for(tmp_path / name, base)


def config(tmp_path: Path, **kw) -> WorkerConfig:
    base = dict(
        api_base="http://127.0.0.1:8000",
        node_name="chi1",
        node_id=None,
        token_file=None,
        zones=("swarmdeck",),
        work_root=str(tmp_path),
        base_dir=str(tmp_path / "roy-base"),
        dirprefix=str(tmp_path / "roy-"),
        roy_bin=str(tmp_path / "roy"),
        use_cgroups=False,
    )
    base.update(kw)
    return WorkerConfig(**base)


def active_job(directory: Path, **kw) -> ActiveJob:
    base = dict(
        job_id="abcd1234",
        title="смоук",
        zone="swarmdeck",
        model=None,
        role="",
        original_prompt="x",
        agent_name=directory.name,
        agent_dir=directory,
        prompt_file=directory / "p.prompt",
        log_file=directory / "agent.log",
        report_file=directory / "REPORT.md",
        pid_file=directory / "roy.pid",
    )
    base.update(kw)
    return ActiveJob(**base)


# --- флаг и раскладка ---------------------------------------------------------


def test_enabled_canonical_env_overrides_alias():
    assert roy_overlay.enabled({"ROY_OVERLAY": "1"})
    assert roy_overlay.enabled({"SWARMDECK_ROY_OVERLAY": "yes"})
    for raw in ("true", "ON", "1"):
        assert roy_overlay.enabled({"ROY_OVERLAY": raw})
    for raw in ("0", "false", "off", ""):
        assert not roy_overlay.enabled({"ROY_OVERLAY": raw})
    assert not roy_overlay.enabled({"SWARMDECK_ROY_OVERLAY": "0", "ROY_OVERLAY": "1"})
    assert roy_overlay.enabled({"SWARMDECK_ROY_OVERLAY": "1", "ROY_OVERLAY": "0"})


def test_layout_for_uses_layer_root_and_agent_name(tmp_path):
    layout = make_layout(tmp_path, "roy-x")
    assert layout.lower == tmp_path / "roy-base"
    assert layout.merged == tmp_path / "roy-x"
    assert layout.layer == tmp_path / ".roy-overlays" / "roy-x"
    assert layout.upper == layout.layer / "upper"
    assert layout.work == layout.layer / "work"
    custom = roy_overlay.layout_for(tmp_path / "roy-x", layout.lower, layer_root=tmp_path / "layers")
    assert custom.layer == tmp_path / "layers" / "roy-x"
    assert roy_overlay.layer_for(layout.merged) == layout.layer


def test_option_value_unescapes_octal_and_backslash():
    assert roy_overlay.option_value("rw,upperdir=/a\\040b", "upperdir") == "/a b"
    assert roy_overlay.option_value("rw,upperdir=/x\\,y", "upperdir") == "/x,y"
    assert roy_overlay.option_value("rw,lowerdir=/base", "upperdir") is None
    assert roy_overlay.option_value("rw,upperdir=/a\\040b,workdir=/w", "workdir") == "/w"


def test_worker_config_reads_overlay_env(tmp_path):
    env = {
        "SWARMDECK_ROY_WORK_ROOT": str(tmp_path),
        "SWARMDECK_ROY_BASE": str(tmp_path / "roy-base"),
        "SWARMDECK_ROY_DIRPREFIX": str(tmp_path / "roy-"),
        "SWARMDECK_ROY_BIN": str(tmp_path / "roy"),
        "ROY_OVERLAY": "1",
        "ROY_OVERLAY_ROOT": str(tmp_path / "layers"),
    }
    cfg = WorkerConfig.from_env(env, require_token=False)
    assert cfg.overlay is True and cfg.overlay_root == str(tmp_path / "layers")
    assert roy_worker.overlay_layer_root(cfg) == tmp_path / "layers"
    cfg = WorkerConfig.from_env({**env, "SWARMDECK_ROY_OVERLAY": "0"}, require_token=False)
    assert cfg.overlay is False
    cfg = WorkerConfig.from_env({k: v for k, v in env.items() if "OVERLAY" not in k}, require_token=False)
    assert cfg.overlay is False
    assert roy_worker.overlay_layer_root(cfg) == tmp_path / ".roy-overlays"
    with pytest.raises(WorkerError):
        WorkerConfig.from_env({**env, "SWARMDECK_ROY_OVERLAY_ROOT": "relative"}, require_token=False)


# --- монтирование (подменённый runner) ----------------------------------------


def test_mount_overlay_builds_options_and_meta(tmp_path):
    layout = make_layout(tmp_path)
    runner = FakeRunner(0)
    result = roy_overlay.mount_overlay(layout, runner=runner, proc_root=str(tmp_path / "proc"))
    assert result is layout
    argv, kw = runner.calls[0]
    assert argv[:4] == ["mount", "-t", "overlay", "overlay"]
    assert argv[4] == "-o" and argv[5] == overlay_options(layout).removeprefix("rw,")
    assert argv[6] == str(layout.merged)
    assert kw["timeout"] == roy_overlay.MOUNT_TIMEOUT_SEC
    for path in (layout.layer, layout.upper, layout.work, layout.merged):
        assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700
    meta = json.loads((layout.layer / "overlay.json").read_text(encoding="utf-8"))
    assert meta == layout.as_dict()
    assert (layout.layer / "overlay.json").stat().st_mode & 0o777 == 0o600


def test_mount_overlay_is_idempotent_for_own_mount(tmp_path):
    layout = make_layout(tmp_path)
    proc = tmp_path / "proc"
    write_mountinfo(proc, [(str(layout.merged), "overlay", overlay_options(layout))])
    runner = FakeRunner(0)
    assert roy_overlay.mount_overlay(layout, runner=runner, proc_root=str(proc)) is layout
    assert runner.calls == []


def test_mount_overlay_refuses_foreign_mount(tmp_path):
    layout = make_layout(tmp_path)
    proc = tmp_path / "proc"
    for fstype, options in (
        ("ext4", "rw"),
        ("overlay", "rw,lowerdir=/other,upperdir=/other/upper,workdir=/other/work"),
    ):
        write_mountinfo(proc, [(str(layout.merged), fstype, options)])
        runner = FakeRunner(0)
        with pytest.raises(OverlayError, match="чужим монтированием"):
            roy_overlay.mount_overlay(layout, runner=runner, proc_root=str(proc))
        assert runner.calls == []


def test_mount_overlay_refuses_nonempty_directory(tmp_path):
    layout = make_layout(tmp_path)
    layout.merged.mkdir(parents=True)
    (layout.merged / "copy.txt").write_text("копия", encoding="utf-8")
    runner = FakeRunner(0)
    with pytest.raises(OverlayError, match="не пуст"):
        roy_overlay.mount_overlay(layout, runner=runner, proc_root=str(tmp_path / "proc"))
    assert runner.calls == []
    assert (layout.merged / "copy.txt").exists()


def test_mount_overlay_failure_removes_created_dirs(tmp_path):
    layout = make_layout(tmp_path)
    with pytest.raises(OverlayError, match="mount вернул 32"):
        roy_overlay.mount_overlay(layout, runner=FakeRunner(32), proc_root=str(tmp_path / "proc"))
    for path in (layout.layer, layout.upper, layout.work, layout.merged):
        assert not path.exists()


def test_mount_overlay_requires_existing_base(tmp_path):
    layout = make_layout(tmp_path)
    with pytest.raises(OverlayError, match="база не существует"):
        roy_overlay.mount_overlay(
            roy_overlay.layout_for(layout.merged, tmp_path / "missing"),
            runner=FakeRunner(0),
            proc_root=str(tmp_path / "proc"),
        )


def test_mount_overlay_timeout_is_overlay_error(tmp_path):
    layout = make_layout(tmp_path)
    runner = FakeRunner(subprocess.TimeoutExpired("mount", 30))
    with pytest.raises(OverlayError, match="таймаут"):
        roy_overlay.mount_overlay(layout, runner=runner, proc_root=str(tmp_path / "proc"))
    assert not layout.merged.exists()


def test_prepare_falls_back_with_log(tmp_path, caplog):
    layout = make_layout(tmp_path)
    with caplog.at_level("WARNING", logger="swarmdeck.roy_overlay"):
        assert roy_overlay.prepare(layout, runner=FakeRunner(32), proc_root=str(tmp_path / "proc")) is None
    assert any("не смонтирован" in record.message for record in caplog.records)


# --- размонтирование и уборка (подменённый runner) -----------------------------


def test_unmount_outcomes(tmp_path):
    layout = make_layout(tmp_path)
    proc = tmp_path / "proc"
    write_mountinfo(proc, [(str(layout.merged), "overlay", overlay_options(layout))])
    runner = FakeRunner(0)
    assert roy_overlay.unmount(layout.merged, runner=runner, proc_root=str(proc)) == "unmounted"
    assert runner.calls[0][0] == ["umount", str(layout.merged)]
    runner = FakeRunner(32, 0)
    assert roy_overlay.unmount(layout.merged, runner=runner, proc_root=str(proc)) == "lazy_unmounted"
    assert runner.calls[1][0] == ["umount", "-l", str(layout.merged)]
    with pytest.raises(OverlayError):
        roy_overlay.unmount(layout.merged, runner=FakeRunner(32, 32), proc_root=str(proc))
    with pytest.raises(OverlayError):
        roy_overlay.unmount(layout.merged, runner=FakeRunner(32), proc_root=str(proc), lazy=False)
    runner = FakeRunner(0)
    empty = tmp_path / "proc-empty"
    assert roy_overlay.unmount(layout.merged, runner=runner, proc_root=str(empty)) == "not_mounted"
    assert runner.calls == []


def test_discard_if_overlay_leaves_plain_copy(tmp_path):
    layout = make_layout(tmp_path)
    layout.merged.mkdir(parents=True)
    (layout.merged / "work.txt").write_text("работа", encoding="utf-8")
    runner = FakeRunner(0)
    assert not roy_overlay.discard_if_overlay(layout.merged, runner=runner, proc_root=str(tmp_path / "proc"))
    assert (layout.merged / "work.txt").exists()
    assert runner.calls == []


def test_discard_if_overlay_removes_layer_and_merged(tmp_path):
    layout = make_layout(tmp_path)
    layout.upper.mkdir(parents=True)
    (layout.upper / "edit.txt").write_text("правка", encoding="utf-8")
    (layout.layer / "overlay.json").write_text("{}", encoding="utf-8")
    layout.merged.mkdir()
    assert roy_overlay.discard_if_overlay(layout.merged, proc_root=str(tmp_path / "proc"))
    assert not layout.merged.exists() and not layout.layer.exists()


def test_discard_if_overlay_unmounts_first(tmp_path):
    layout = make_layout(tmp_path)
    layout.upper.mkdir(parents=True)
    layout.merged.mkdir()
    proc = tmp_path / "proc"
    write_mountinfo(proc, [(str(layout.merged), "overlay", overlay_options(layout))])
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        assert layout.merged.exists() and layout.layer.exists()
        write_mountinfo(proc, [])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    assert roy_overlay.discard_if_overlay(layout.merged, runner=runner, proc_root=str(proc))
    assert calls == [["umount", str(layout.merged)]]
    assert not layout.merged.exists() and not layout.layer.exists()


@pytest.mark.parametrize("target", ["foreign", "nested", "other-layer", "stacked", "unchanged"])
def test_remove_refuses_if_mount_is_not_safely_detached(tmp_path, target):
    layout = make_layout(tmp_path)
    layout.upper.mkdir(parents=True)
    layout.merged.mkdir()
    edit = layout.merged / "external.txt"
    edit.write_text("preserve me", encoding="utf-8")
    proc = tmp_path / "proc"
    point = str(layout.merged)
    own = (point, "overlay", overlay_options(layout))
    entries = {
        "foreign": [(point, "ext4", "rw")],
        "nested": [(point + "/nested", "tmpfs", "rw")],
        "other-layer": [(point, "overlay", f"rw,upperdir={layout.layer.parent}/roy-other/upper")],
        "stacked": [(point, "tmpfs", "rw"), own],
        "unchanged": [own],
    }[target]
    write_mountinfo(proc, entries)
    runner = FakeRunner()

    with pytest.raises(OverlayError, match="монтирование"):
        roy_overlay.remove_workspace(layout.merged, runner=runner, proc_root=str(proc))
    assert len(runner.calls) == int(target == "unchanged")
    assert edit.read_text(encoding="utf-8") == "preserve me"
    assert layout.upper.exists()


def test_mount_timeout_after_kernel_mount_rolls_back(tmp_path):
    layout = make_layout(tmp_path)
    proc = tmp_path / "proc"
    calls = []

    def runner(argv, **kw):
        calls.append(argv[0])
        if argv[0] == "mount":
            write_mountinfo(proc, [(str(layout.merged), "overlay", overlay_options(layout))])
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        write_mountinfo(proc, [])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(OverlayError, match="таймаут"):
        roy_overlay.mount_overlay(layout, runner=runner, proc_root=str(proc))
    assert calls == ["mount", "umount"]
    assert not layout.merged.exists() and not layout.layer.exists()


def test_upper_bytes_counts_regular_files_only(tmp_path):
    layout = make_layout(tmp_path)
    (layout.upper / "sub").mkdir(parents=True)
    (layout.upper / "a.txt").write_bytes(b"x" * 10)
    (layout.upper / "sub" / "b.txt").write_bytes(b"y" * 5)
    (layout.upper / "link").symlink_to(layout.lower / "tracked.txt")
    assert roy_overlay.upper_bytes(layout.merged) == 15
    assert roy_overlay.upper_bytes(tmp_path / "roy-absent") == 0


# --- реапер (подменённый proc) -------------------------------------------------


def test_reap_garbage_mounts_only_touches_own_dead_orphans(tmp_path):
    root = tmp_path
    layers = root / ".roy-overlays"
    prefix = str(root / "roy-")
    garbage = make_layout(root, "roy-garbage")
    garbage.upper.mkdir(parents=True)
    garbage.merged.mkdir()
    (garbage.upper / "edit.txt").write_text("правка", encoding="utf-8")
    entries = [(str(garbage.merged), "overlay", overlay_options(garbage))]
    kept = {}
    for name, fstype, options in (
        ("roy-active", "overlay", None),
        ("roy-manifest", "overlay", None),
        ("roy-finished", "overlay", None),
        ("roy-live", "overlay", None),
        ("roy-ext4", "ext4", "rw"),
        ("roy-foreign", "overlay", "rw,upperdir=/elsewhere/upper"),
        ("roy-rootupper", "overlay", f"rw,upperdir={layers}"),
        ("roy-deep", "overlay", f"rw,upperdir={layers}/roy-deep/nested/upper"),
        ("roy-wrong-owner", "overlay", f"rw,upperdir={layers}/roy-active/upper"),
    ):
        layout = make_layout(root, name)
        layout.upper.mkdir(parents=True, exist_ok=True)
        layout.merged.mkdir(exist_ok=True)
        kept[name] = layout
        entries.append((str(layout.merged), fstype, options or overlay_options(layout)))
    other = root / "other" / "roy-elsewhere"
    other.mkdir(parents=True)
    entries.append((str(other), "overlay", f"rw,upperdir={layers}/roy-elsewhere/upper"))
    notroy = root / "notroy-x"
    notroy.mkdir()
    entries.append((str(notroy), "overlay", f"rw,upperdir={layers}/notroy-x/upper"))
    (kept["roy-manifest"].merged / roy_overlay.JOB_MANIFEST).write_text("{}", encoding="utf-8")
    (kept["roy-finished"].merged / roy_overlay.FINISH_MARKER).write_text("stamp", encoding="utf-8")
    proc = root / "proc"
    write_mountinfo(proc, entries)
    calls: list[list[str]] = []

    def runner(argv, **kw):
        calls.append(list(argv))
        if argv[0] == "umount":
            write_mountinfo(proc, [e for e in entries if e[0] != argv[-1]])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    reaped = roy_overlay.reap_garbage_mounts(
        work_root=root,
        dirprefix=prefix,
        active=[kept["roy-active"].merged],
        proc_root=str(proc),
        runner=runner,
        live=lambda path: path.name == "roy-live",
    )
    assert reaped == ["roy-garbage"]
    assert not garbage.merged.exists() and not garbage.layer.exists()
    for name, layout in kept.items():
        assert layout.merged.exists(), name
        assert layout.layer.exists(), name
    assert layers.exists()
    assert calls[0] == ["umount", str(garbage.merged)]


def test_reap_removes_orphan_layers_without_agent_dir(tmp_path):
    root = tmp_path
    layers = root / ".roy-overlays"
    ghost = layers / "roy-ghost" / "upper"
    ghost.mkdir(parents=True)
    present = make_layout(root, "roy-present")
    present.upper.mkdir(parents=True)
    present.merged.mkdir(parents=True)
    (layers / "roy-linked").symlink_to(root / "roy-base", target_is_directory=True)
    (layers / "notroy-layer").mkdir()
    reaped = roy_overlay.reap_garbage_mounts(
        work_root=root, dirprefix=str(root / "roy-"), proc_root=str(root / "proc")
    )
    assert reaped == ["roy-ghost"]
    assert not (layers / "roy-ghost").exists()
    assert (layers / "roy-present").exists()
    assert (layers / "roy-linked").is_symlink()
    assert (layers / "notroy-layer").exists()


# --- интеграция с воркером (подменённое монтирование) --------------------------


def test_prepare_overlay_sets_env_and_workspace(tmp_path, monkeypatch):
    layout = make_layout(tmp_path)
    cfg = config(tmp_path, overlay=True)
    worker = Worker(cfg, api=None)
    job = active_job(layout.merged)
    monkeypatch.setattr(roy_overlay, "prepare", lambda got, **kw: layout)
    env: dict[str, str] = {}
    worker._prepare_overlay(job, env)
    assert job.workspace == "overlay"
    assert env["ROY_OVERLAY"] == "1"
    assert env["ROY_OVERLAY_LOWER"] == str(layout.lower)
    assert env["ROY_OVERLAY_UPPER"] == str(layout.upper)
    assert env["ROY_OVERLAY_WORK"] == str(layout.work)
    assert env["ROY_OVERLAY_MERGED"] == str(layout.merged)


def test_prepare_overlay_failure_falls_back_to_copy(tmp_path, monkeypatch, caplog):
    layout = make_layout(tmp_path)
    layout.merged.mkdir(parents=True)  # пустой остаток после сбоя монтирования
    cfg = config(tmp_path, overlay=True)
    worker = Worker(cfg, api=None)
    job = active_job(layout.merged)
    monkeypatch.setattr(roy_overlay, "prepare", lambda got, **kw: None)
    env: dict[str, str] = {}
    with caplog.at_level("WARNING", logger="swarmdeck.roy_worker"):
        worker._prepare_overlay(job, env)
    assert job.workspace == "copy"
    assert "ROY_OVERLAY" not in env
    assert not layout.merged.exists()  # лаунчер сделает cp -a базы
    assert any("фолбэк на копию" in record.message for record in caplog.records)


def test_prepare_overlay_failure_keeps_existing_copy(tmp_path, monkeypatch):
    layout = make_layout(tmp_path)
    layout.merged.mkdir(parents=True)
    (layout.merged / "code.txt").write_text("копия", encoding="utf-8")
    cfg = config(tmp_path, overlay=True)
    worker = Worker(cfg, api=None)
    job = active_job(layout.merged)
    monkeypatch.setattr(roy_overlay, "prepare", lambda got, **kw: None)
    worker._prepare_overlay(job, {})
    assert job.workspace == "copy"
    assert (layout.merged / "code.txt").exists()


def test_prepare_overlay_failure_discards_stale_layer_before_copy(tmp_path, monkeypatch, caplog):
    # Сбой монтирования оставил неразмонтированный слой с правками прежнего агента.
    # Фолбэк должен убрать каталог, иначе roy увидит готовый каталог и не скопирует
    # базу — агент получит только старые правки upper.
    layout = make_layout(tmp_path)
    layout.upper.mkdir(parents=True)
    (layout.upper / "tracked.txt").write_text("старый upper\n", encoding="utf-8")
    (layout.layer / roy_overlay.LAYER_META).write_text("stale\n", encoding="utf-8")
    layout.merged.mkdir(parents=True)
    (layout.merged / "tracked.txt").write_text("старый upper\n", encoding="utf-8")

    def fail_mount(got, **kw):
        got.merged.mkdir(parents=True, exist_ok=True)
        (got.merged / "tracked.txt").write_text("старый upper\n", encoding="utf-8")
        got.upper.mkdir(parents=True, exist_ok=True)
        (got.layer / roy_overlay.LAYER_META).write_text("stale\n", encoding="utf-8")
        raise OverlayError("mount: тестовый сбой")

    monkeypatch.setattr(roy_overlay, "mount_overlay", fail_mount)
    cfg = config(tmp_path, overlay=True)
    worker = Worker(cfg, api=None)
    job = active_job(layout.merged)
    env: dict[str, str] = {}
    with caplog.at_level("WARNING", logger="swarmdeck.roy_worker"):
        worker._prepare_overlay(job, env)
    assert job.workspace == "copy"
    assert "ROY_OVERLAY" not in env
    assert not layout.merged.exists()  # лаунчер сделает cp -a базы
    assert not layout.layer.exists()
    assert any("фолбэк на копию" in record.message for record in caplog.records)


def test_discard_overlay_only_for_overlay_workspace(tmp_path, monkeypatch):
    cfg = config(tmp_path, overlay=True)
    worker = Worker(cfg, api=None)
    seen = []
    monkeypatch.setattr(
        roy_overlay, "discard_if_overlay", lambda path, **kw: seen.append((path, kw)) or True
    )
    copy_job = active_job(tmp_path / "roy-copy", workspace="copy")
    worker._discard_overlay(copy_job)
    assert seen == []
    overlay_job = active_job(tmp_path / "roy-ovl", workspace="overlay")
    worker._discard_overlay(overlay_job)
    assert seen and seen[0][0] == overlay_job.agent_dir
    assert seen[0][1]["layer_root"] == tmp_path / ".roy-overlays"


def test_manifest_and_result_carry_workspace(tmp_path):
    directory = tmp_path / "roy-ws"
    directory.mkdir()
    job = active_job(directory, workspace="overlay", pid=os.getpid(), started_at=time.time())
    path = roy_worker.write_job_manifest(job)
    assert json.loads(path.read_text(encoding="utf-8"))["workspace"] == "overlay"
    assert job.result()["workspace"] == "overlay"


def test_stop_orphans_discards_stopped_overlay(tmp_path):
    own = tmp_path / "roy-own"
    own.mkdir()
    (own / "roy.pid").write_text(str(os.getpid()), encoding="ascii")
    discarded = []
    stopped = roy_worker.stop_orphans(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(tmp_path / "roy-base"),
        stopper=lambda pid: "terminated",
        alive=lambda pid: True,
        matches=lambda pid, directory, **kw: True,
        discard=lambda path: discarded.append(path) or True,
    )
    assert stopped == ["roy-own"]
    assert discarded == [own]


def test_cleanup_expired_detaches_before_remove(tmp_path):
    old = tmp_path / "roy-old"
    old.mkdir()
    roy_worker.mark_finished(old, at=time.time() - 8 * 86400)
    order = []
    removed = roy_worker.cleanup_expired(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(tmp_path / "roy-base"),
        retention_days=7,
        remove=lambda path: order.append(("remove", path)),
        unmount=lambda path: order.append(("unmount", path)) or "unmounted",
    )
    assert removed == ["roy-old"]
    assert order == [("unmount", old), ("remove", old)]


def test_cleanup_expired_keeps_dir_when_unmount_fails(tmp_path):
    old = tmp_path / "roy-old"
    old.mkdir()
    roy_worker.mark_finished(old, at=time.time() - 8 * 86400)

    def busy(path):
        raise OverlayError("занят")

    removed = roy_worker.cleanup_expired(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(tmp_path / "roy-base"),
        retention_days=7,
        unmount=busy,
    )
    assert removed == []
    assert old.exists()  # rmtree смонтированного каталога пробил бы whiteout'ы против базы


# --- настоящие монтирования ----------------------------------------------------


def _overlay_probe() -> bool:
    probe = Path("/tmp") / f"roy-overlay-probe-{os.getpid()}"
    try:
        for name in ("lower", "upper", "work", "merged"):
            (probe / name).mkdir(parents=True, exist_ok=True)
        done = subprocess.run(
            [
                "mount", "-t", "overlay", "overlay", "-o",
                f"lowerdir={probe}/lower,upperdir={probe}/upper,workdir={probe}/work",
                str(probe / "merged"),
            ],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if done.returncode != 0:
            return False
        subprocess.run(["umount", str(probe / "merged")], capture_output=True, timeout=30, check=False)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        subprocess.run(["umount", "-l", str(probe / "merged")], capture_output=True, timeout=30, check=False)
        for path in sorted(probe.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
        if probe.exists():
            probe.rmdir()


_OVERLAY_SUPPORTED: bool | None = None


def overlay_supported() -> bool:
    global _OVERLAY_SUPPORTED
    if _OVERLAY_SUPPORTED is None:
        _OVERLAY_SUPPORTED = _overlay_probe()
    return _OVERLAY_SUPPORTED


@pytest.fixture
def real_overlay(tmp_path):
    if not overlay_supported():
        pytest.skip("overlayfs недоступен: нет прав mount или поддержки ядра")
    base = tmp_path / "roy-base"
    base.mkdir()
    for i in range(40):
        (base / f"file-{i:02d}.bin").write_bytes(b"b" * 8192)
    (base / "tracked.txt").write_text("base\n", encoding="utf-8")
    base_bytes = roy_copies.dir_size(base)

    def make(name: str) -> OverlayLayout:
        layout = roy_overlay.layout_for(tmp_path / name, base)
        roy_overlay.mount_overlay(layout)
        return layout

    yield SimpleNamespace(root=tmp_path, base=base, base_bytes=base_bytes, make=make)
    for entry in roy_overlay.mount_entries():
        point = entry.mount_point
        if point == str(tmp_path) or point.startswith(str(tmp_path) + os.sep):
            subprocess.run(["umount", "-l", point], capture_output=True, timeout=30, check=False)


def test_real_upper_layer_equals_edited_file_size(real_overlay):
    env = real_overlay
    layout = env.make("roy-edit")
    assert roy_overlay.is_mounted(layout.merged)
    assert (layout.merged / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert len(list(layout.merged.iterdir())) == 41
    edit = "правка агента\n"
    with (layout.merged / "tracked.txt").open("a", encoding="utf-8") as fh:
        fh.write(edit)
    expected = (env.base / "tracked.txt").stat().st_size + len(edit.encode("utf-8"))
    assert roy_overlay.upper_bytes(layout.merged) == expected
    assert expected < env.base_bytes // 10  # не копия репозитория
    assert (env.base / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert roy_copies.dir_size(env.base) == env.base_bytes
    assert roy_overlay.remove_workspace(layout.merged)
    assert not roy_overlay.is_mounted(layout.merged)
    assert not layout.merged.exists() and not layout.layer.exists()
    assert roy_copies.dir_size(env.base) == env.base_bytes


def test_real_mount_failure_after_mount_leaves_no_garbage(real_overlay, monkeypatch):
    # Сбой после успешного `mount -t overlay` (например, нет места для overlay.json)
    # не должен оставить смонтированную точку и каталоги слоя: rmdir не снимает
    # монтирование, поэтому откат обязан сначала вызвать unmount.
    env = real_overlay
    layout = roy_overlay.layout_for(env.root / "roy-meta-fail", env.base)

    def fail_meta(_layout):
        raise OSError("нет места для метаданных")

    monkeypatch.setattr(roy_overlay, "_write_meta", fail_meta)
    with pytest.raises(OSError, match="нет места"):
        roy_overlay.mount_overlay(layout)
    assert not roy_overlay.is_mounted(layout.merged)
    assert not layout.merged.exists()
    assert not layout.layer.exists()
    assert roy_copies.dir_size(env.base) == env.base_bytes


def test_real_prepare_keeps_live_mount_and_edits(real_overlay):
    env = real_overlay
    layout = env.make("roy-live")
    (layout.merged / "edit.txt").write_text("правка живого агента\n", encoding="utf-8")
    worker = Worker(config(env.root, overlay=True), api=None)
    job = active_job(layout.merged)
    worker._prepare_overlay(job, {})
    assert job.workspace == "overlay"
    assert roy_overlay.is_mounted(layout.merged)
    assert (layout.merged / "edit.txt").read_text(encoding="utf-8") == "правка живого агента\n"
    roy_overlay.remove_workspace(layout.merged)


def test_real_stale_layer_fallback_gets_fresh_copy(real_overlay):
    env = real_overlay
    layout = env.make("roy-stale")
    (layout.merged / "tracked.txt").write_text("старый upper\n", encoding="utf-8")
    roy_overlay.unmount(layout.merged)  # сбой: каталог и слой остались без монтирования
    assert layout.merged.exists() and roy_overlay.layer_for(layout.merged).exists()
    worker = Worker(config(env.root, overlay=True), api=None)
    job = active_job(layout.merged)
    worker._prepare_overlay(job, {})
    assert job.workspace == "overlay"  # фолбэка нет: слой заменён свежим
    assert roy_overlay.is_mounted(layout.merged)
    assert (layout.merged / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert not (layout.upper / "tracked.txt").exists()  # старый upper не переиспользован
    assert (env.base / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert roy_copies.dir_size(env.base) == env.base_bytes
    roy_overlay.remove_workspace(layout.merged)


def test_real_whiteout_does_not_delete_base_file(real_overlay):
    env = real_overlay
    layout = env.make("roy-whiteout")
    (layout.merged / "tracked.txt").unlink()
    assert not (layout.merged / "tracked.txt").exists()
    assert (env.base / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert roy_overlay.upper_bytes(layout.merged) == 0  # whiteout — не обычный файл
    roy_overlay.remove_workspace(layout.merged)
    assert (env.base / "tracked.txt").exists()
    assert roy_copies.dir_size(env.base) == env.base_bytes


def test_real_reaper_cleans_garbage_mount_after_crash(real_overlay):
    env = real_overlay
    garbage = env.make("roy-garbage")
    (garbage.merged / "edit.txt").write_text("правка", encoding="utf-8")
    guarded = env.make("roy-guarded")
    (guarded.merged / roy_overlay.FINISH_MARKER).write_text("stamp", encoding="utf-8")
    active = env.make("roy-active")
    ghost = env.root / ".roy-overlays" / "roy-ghost" / "upper"
    ghost.mkdir(parents=True)
    reaped = roy_overlay.reap_garbage_mounts(
        work_root=env.root,
        dirprefix=str(env.root / "roy-"),
        active=[active.merged],
    )
    assert sorted(reaped) == ["roy-garbage", "roy-ghost"]
    assert not roy_overlay.is_mounted(garbage.merged)
    assert not garbage.merged.exists() and not garbage.layer.exists()
    assert roy_overlay.is_mounted(guarded.merged)
    assert roy_overlay.is_mounted(active.merged)
    assert roy_copies.dir_size(env.base) == env.base_bytes


def test_real_delete_copy_unmounts_and_removes_layer(real_overlay):
    env = real_overlay
    layout = env.make("roy-del")
    (layout.merged / "tracked.txt").write_text("новая версия\n", encoding="utf-8")
    layer_bytes = roy_copies.dir_size(layout.layer)
    freed = roy_copies.delete_copy("roy-del", "roy-del", root=env.root, proc=env.root / "noproc")
    assert freed == layer_bytes
    assert not roy_overlay.is_mounted(layout.merged)
    assert not layout.merged.exists() and not layout.layer.exists()
    assert (env.base / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert roy_copies.dir_size(env.base) == env.base_bytes


def test_real_cleanup_expired_unmounts_before_removal(real_overlay):
    env = real_overlay
    old = env.make("roy-old")
    (old.merged / "edit.txt").write_text("правка", encoding="utf-8")
    roy_worker.mark_finished(old.merged, at=time.time() - 8 * 86400)
    fresh = env.make("roy-fresh")
    roy_worker.mark_finished(fresh.merged, at=time.time() - 2 * 86400)
    removed = roy_worker.cleanup_expired(
        work_root=str(env.root),
        dirprefix=str(env.root / "roy-"),
        base_dir=str(env.base),
        retention_days=7,
    )
    assert removed == ["roy-old"]
    assert not roy_overlay.is_mounted(old.merged)
    assert not old.merged.exists() and not old.layer.exists()
    assert roy_overlay.is_mounted(fresh.merged)
    assert roy_copies.dir_size(env.base) == env.base_bytes


def test_real_stop_orphans_stops_agent_and_removes_overlay(real_overlay):
    env = real_overlay
    layout = env.make("roy-orphan")
    # Сирота как в проде: bash завершается, sleep переходит к init (своя группа,
    # иначе killpg задел бы сам pytest); pid пишет в roy.pid сам «лаунчер».
    launcher = subprocess.Popen(
        ["bash", "-c", 'sleep 30 & printf "%s\\n" "$!" > roy.pid'],
        cwd=layout.merged, start_new_session=True,
    )
    launcher.wait(timeout=10)
    pid = int((layout.merged / "roy.pid").read_text(encoding="ascii").strip())
    try:
        stopped = roy_worker.stop_orphans(
            work_root=str(env.root),
            dirprefix=str(env.root / "roy-"),
            base_dir=str(env.base),
        )
        assert stopped == ["roy-orphan"]
        assert not roy_worker.pid_alive(pid)
        assert not roy_overlay.is_mounted(layout.merged)
        assert not layout.merged.exists() and not layout.layer.exists()
        assert roy_copies.dir_size(env.base) == env.base_bytes
    finally:
        if roy_worker.pid_alive(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


ROY_STUB = """#!/bin/bash
set -eu
d=$(dirname "$ROY_PID_FILE")
if [ "${ROY_OVERLAY:-0}" = "1" ]; then
  grep -q " $d " /proc/self/mountinfo || { echo "каталог не смонтирован" >&2; exit 9; }
  [ -n "${ROY_OVERLAY_UPPER:-}" ] || { echo "нет ROY_OVERLAY_UPPER" >&2; exit 9; }
else
  [ -d "$d" ] || cp -a "$ROY_BASE" "$d"
fi
cd "$d"
printf 'agent edit\\n' >> tracked.txt
printf '# REPORT\\n' > REPORT.md
sleep 30 >/dev/null 2>&1 &
printf '%s\\n' "$!" > "$ROY_PID_FILE"
"""


def test_real_launch_smoke_with_overlay_and_stop(real_overlay, monkeypatch):
    env = real_overlay
    roy = env.root / "roy"
    roy.write_text(ROY_STUB, encoding="utf-8")
    roy.chmod(0o755)
    monkeypatch.setenv("ROY_BASE", str(env.base))
    cfg = config(env.root, roy_bin=str(roy), overlay=True)
    directory = env.root / "roy-smoke"
    prompt = env.root / "p.prompt"
    prompt.write_text("смоук: отредактируй tracked.txt", encoding="utf-8")
    job = active_job(directory, prompt_file=prompt)
    worker = Worker(cfg, api=None)
    pid, cgroup = worker._launch(job)
    try:
        assert pid is not None and cgroup is False
        job.pid = pid
        assert job.workspace == "overlay"
        assert roy_worker.pid_matches(pid, directory)
        assert roy_overlay.is_mounted(directory)
        expected = (env.base / "tracked.txt").stat().st_size + len(b"agent edit\n")
        # В верхнем слое только правка агента и созданные им файлы, не копия базы.
        upper_files = expected + (directory / "REPORT.md").stat().st_size + (directory / "roy.pid").stat().st_size
        assert roy_overlay.upper_bytes(directory) == upper_files
        assert upper_files < env.base_bytes // 10
        assert (env.base / "tracked.txt").read_text(encoding="utf-8") == "base\n"
        assert (directory / "REPORT.md").exists()
        assert roy_copies.dir_size(env.base) == env.base_bytes
        manifest = json.loads(roy_worker.write_job_manifest(job).read_text(encoding="utf-8"))
        assert manifest["workspace"] == "overlay"
        worker.active[job.job_id] = job
        asyncio.run(worker._stop_cancelled(job, "smoke-stop"))
        assert not roy_overlay.is_mounted(directory)
        assert not directory.exists()
        assert not roy_overlay.layer_for(directory).exists()
        assert worker.active == {}
        assert roy_copies.dir_size(env.base) == env.base_bytes
    finally:
        if pid is not None and roy_worker.pid_alive(pid):
            roy_worker.stop_process_group(pid, timeout_sec=5)
        if roy_overlay.is_mounted(directory):
            roy_overlay.unmount(directory)


def test_real_launch_falls_back_to_copy_when_mount_fails(real_overlay, monkeypatch, caplog):
    env = real_overlay
    roy = env.root / "roy"
    roy.write_text(ROY_STUB, encoding="utf-8")
    roy.chmod(0o755)
    monkeypatch.setenv("ROY_BASE", str(env.base))
    cfg = config(env.root, roy_bin=str(roy), overlay=True, base_dir=str(env.root / "missing-base"))
    directory = env.root / "roy-fallback"
    prompt = env.root / "p.prompt"
    prompt.write_text("смоук", encoding="utf-8")
    job = active_job(directory, prompt_file=prompt)
    worker = Worker(cfg, api=None)
    with caplog.at_level("WARNING", logger="swarmdeck.roy_worker"):
        pid, _cgroup = worker._launch(job)
    try:
        assert pid is not None
        assert job.workspace == "copy"
        assert any("фолбэк на копию" in record.message for record in caplog.records)
        assert not roy_overlay.is_mounted(directory)
        assert not roy_overlay.layer_for(directory).exists()
        assert (directory / "tracked.txt").read_text(encoding="utf-8") == "base\nagent edit\n"
        assert roy_copies.dir_size(env.base) == env.base_bytes
    finally:
        if pid is not None and roy_worker.pid_alive(pid):
            roy_worker.stop_process_group(pid, timeout_sec=5)


def test_real_launch_without_overlay_removes_stale_mount(real_overlay, monkeypatch):
    """ROY_OVERLAY выключен: чужой слой от прошлой задачи снимается до `cp -a` базы."""
    env = real_overlay
    roy = env.root / "roy"
    roy.write_text(ROY_STUB, encoding="utf-8")
    roy.chmod(0o755)
    monkeypatch.setenv("ROY_BASE", str(env.base))
    stale = env.make("roy-stale-copy")
    (stale.merged / "tracked.txt").write_text("чужой upper\n", encoding="utf-8")
    assert roy_overlay.is_mounted(stale.merged)
    cfg = config(env.root, roy_bin=str(roy), overlay=False)
    prompt = env.root / "p.prompt"
    prompt.write_text("смоук", encoding="utf-8")
    job = active_job(stale.merged, prompt_file=prompt)
    worker = Worker(cfg, api=None)
    pid, _cgroup = worker._launch(job)
    try:
        assert pid is not None
        assert job.workspace != "overlay"
        assert not roy_overlay.is_mounted(stale.merged)
        assert not roy_overlay.layer_for(stale.merged).exists()
        assert (stale.merged / "tracked.txt").read_text(encoding="utf-8") == "base\nagent edit\n"
        assert roy_copies.dir_size(env.base) == env.base_bytes
    finally:
        if pid is not None and roy_worker.pid_alive(pid):
            roy_worker.stop_process_group(pid, timeout_sec=5)


def test_real_cli_wrapper_mount_status_umount_remove(real_overlay):
    env = real_overlay
    wrapper = ROOT / "deploy" / "roy-overlay"
    assert wrapper.exists()
    agent = env.root / "roy-cli"

    def run(*args):
        return subprocess.run(
            ["bash", str(wrapper), *args],
            capture_output=True, text=True, timeout=60, check=False,
            env={**os.environ, "SWARMDECK_PYTHON": sys.executable},
        )
    done = run("mount", "--base", str(env.base), "--agent-dir", str(agent))
    assert done.returncode == 0, done.stderr
    layout = roy_overlay.layout_for(agent, env.base)
    assert json.loads(done.stdout) == layout.as_dict()
    assert roy_overlay.is_mounted(agent)
    (agent / "tracked.txt").write_text("правка через CLI\n", encoding="utf-8")
    status = run("status", "--agent-dir", str(agent))
    assert status.returncode == 0, status.stderr
    payload = json.loads(status.stdout)
    assert payload["mounted"] is True and payload["fstype"] == "overlay"
    assert payload["upper_bytes"] == (agent / "tracked.txt").stat().st_size
    again = run("mount", "--base", str(env.base), "--agent-dir", str(agent))
    assert again.returncode == 0  # идемпотентно
    done = run("remove", "--agent-dir", str(agent))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"removed": True}
    assert not roy_overlay.is_mounted(agent)
    assert not agent.exists() and not layout.layer.exists()
    assert (env.base / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    status = run("status", "--agent-dir", str(agent))
    assert json.loads(status.stdout)["mounted"] is False


# --- наследуемое окружение лаунчера (адресный ремонт 2026-11-26) --------------


def test_clear_env_removes_canonical_alias_and_paths():
    env = {
        "ROY_OVERLAY": "1",
        "SWARMDECK_ROY_OVERLAY": "0",
        "ROY_OVERLAY_LOWER": "/foreign/base",
        "ROY_OVERLAY_UPPER": "/foreign/upper",
        "ROY_OVERLAY_WORK": "/foreign/work",
        "ROY_OVERLAY_MERGED": "/foreign/merged",
        "ROY_TASK": "сохранить",
    }
    roy_overlay.clear_env(env)
    assert env == {"ROY_TASK": "сохранить"}


def test_prepare_overlay_success_overrides_conflicting_canonical_flag(tmp_path, monkeypatch):
    layout = make_layout(tmp_path)
    monkeypatch.setattr(roy_overlay, "prepare", lambda got, **kw: layout)
    env = {
        roy_overlay.OVERLAY_ENV: "0",  # канон важнее алиаса — иначе лаунчер не увидит монтирование
        roy_overlay.OVERLAY_ENV_ALIAS: "1",
        "ROY_OVERLAY_UPPER": "/foreign/upper",
    }
    worker = Worker(config(tmp_path, overlay=True), api=None)
    job = active_job(layout.merged)
    worker._prepare_overlay(job, env)
    assert job.workspace == "overlay"
    assert env[roy_overlay.OVERLAY_ENV] == "1"
    assert env[roy_overlay.OVERLAY_ENV_ALIAS] == "1"
    assert env["ROY_OVERLAY_UPPER"] == str(layout.upper)
    assert roy_overlay.enabled(env)


def test_prepare_overlay_failure_clears_inherited_env(tmp_path, monkeypatch):
    layout = make_layout(tmp_path)
    monkeypatch.setattr(roy_overlay, "prepare", lambda got, **kw: None)
    env = {
        roy_overlay.OVERLAY_ENV: "1",
        roy_overlay.OVERLAY_ENV_ALIAS: "1",
        roy_overlay.OVERLAY_PATH_ENV[0]: "/foreign/base",
        roy_overlay.OVERLAY_PATH_ENV[3]: "/foreign/merged",
    }
    worker = Worker(config(tmp_path, overlay=True), api=None)
    job = active_job(layout.merged)
    worker._prepare_overlay(job, env)
    assert job.workspace == "copy"
    assert not roy_overlay.enabled(env)
    assert all(key not in env for key in roy_overlay.OVERLAY_PATH_ENV)


def test_launch_without_overlay_clears_inherited_env(tmp_path, monkeypatch):
    base = tmp_path / "roy-base"
    base.mkdir()
    (base / "tracked.txt").write_text("base\n", encoding="utf-8")
    dump = tmp_path / "env-dump.txt"
    stub = tmp_path / "roy"
    stub.write_text(
        "#!/bin/bash\nset -eu\n"
        'printf "%s\\n" "${ROY_OVERLAY-}" > "$ROY_ENV_DUMP"\n'
        'printf "%s\\n" "${ROY_OVERLAY_UPPER-}" >> "$ROY_ENV_DUMP"\n'
        'd=$(dirname "$ROY_PID_FILE")\n'
        '[ -d "$d" ] || cp -a "$ROY_BASE" "$d"\n'
        'cd "$d"\n'
        'sleep 30 >/dev/null 2>&1 &\n'
        'printf "%s\\n" "$!" > "$ROY_PID_FILE"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("ROY_BASE", str(base))
    monkeypatch.setenv("ROY_ENV_DUMP", str(dump))
    monkeypatch.setenv("ROY_OVERLAY", "1")
    monkeypatch.setenv("SWARMDECK_ROY_OVERLAY", "1")
    monkeypatch.setenv("ROY_OVERLAY_UPPER", "/foreign/upper")
    cfg = config(tmp_path, roy_bin=str(stub), overlay=False)
    directory = tmp_path / "roy-copy"
    prompt = tmp_path / "p.prompt"
    prompt.write_text("смоук", encoding="utf-8")
    job = active_job(directory, prompt_file=prompt)
    worker = Worker(cfg, api=None)
    pid, _cgroup = worker._launch(job)
    try:
        assert pid is not None
        assert job.workspace != "overlay"
        assert dump.read_text(encoding="utf-8") == "\n\n"
        assert (directory / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    finally:
        if pid is not None and roy_worker.pid_alive(pid):
            roy_worker.stop_process_group(pid, timeout_sec=5)
