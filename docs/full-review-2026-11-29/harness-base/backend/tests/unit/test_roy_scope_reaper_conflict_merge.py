"""Регрессии адресного слияния 027b1905: сторона LIVE (безопасный detach) + L8-REAPER.

Монтирование другой задачи не должно сниматься реапером/ретеншном; это та же
граница, что «реапер не трогает живые задачи и чужие scope».
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from swarmdeck.services import roy_copies, roy_overlay, roy_worker

OVERLAY_ROOT_ENV = "SWARMDECK_ROY_OVERLAY_ROOT"


def write_mountinfo(proc: Path, entries: list[tuple[str, str, str]]) -> None:
    lines = [
        f"{100 + i} 99 0:{50 + i} / {point} rw,relatime - {fstype} {fstype} {options}"
        for i, (point, fstype, options) in enumerate(entries)
    ]
    (proc / "self").mkdir(parents=True, exist_ok=True)
    (proc / "self" / "mountinfo").write_text("\n".join(lines) + "\n", encoding="utf-8")


def layout(tmp_path: Path, name: str = "roy-agent") -> roy_overlay.OverlayLayout:
    base = tmp_path / "roy-base"
    base.mkdir(exist_ok=True)
    return roy_overlay.layout_for(tmp_path / name, base)


def options(lay: roy_overlay.OverlayLayout) -> str:
    return f"rw,lowerdir={lay.lower},upperdir={lay.upper},workdir={lay.work}"


def test_configured_layer_root_honours_env(tmp_path, monkeypatch):
    monkeypatch.setenv(OVERLAY_ROOT_ENV, str(tmp_path / "custom-layers"))
    assert roy_overlay.configured_layer_root(tmp_path) == tmp_path / "custom-layers"
    monkeypatch.delenv(OVERLAY_ROOT_ENV)
    assert roy_overlay.configured_layer_root(tmp_path) == roy_overlay.layer_root_for(tmp_path)


def test_detach_refuses_foreign_mount_at_target(tmp_path):
    lay = layout(tmp_path)
    proc = tmp_path / "proc-foreign"
    write_mountinfo(proc, [(str(lay.merged), "ext4", "rw")])
    called: list[list[str]] = []

    def runner(argv, **_kw):
        called.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(roy_overlay.OverlayError, match="чужим монтированием"):
        roy_overlay.detach_workspace(lay.merged, proc_root=str(proc), runner=runner)
    assert called == [], "чужой mount не должен сниматься"


def test_detach_refuses_foreign_mount_using_our_layer(tmp_path):
    lay = layout(tmp_path)
    proc = tmp_path / "proc-layer"
    other = tmp_path / "other-mount"
    write_mountinfo(proc, [(str(other), "overlay", options(lay))])
    with pytest.raises(roy_overlay.OverlayError, match="слой занят другим монтированием"):
        roy_overlay.detach_workspace(lay.merged, proc_root=str(proc))


def test_detach_detaches_only_own_mount(tmp_path):
    lay = layout(tmp_path)
    proc = tmp_path / "proc-own"
    write_mountinfo(proc, [(str(lay.merged), "overlay", options(lay))])

    def runner(argv, **_kw):
        if list(argv)[0] == "umount":
            write_mountinfo(proc, [])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    result = roy_overlay.detach_workspace(lay.merged, proc_root=str(proc), runner=runner)
    assert result == "unmounted"
    assert not roy_overlay.is_mounted(lay.merged, proc_root=str(proc))


def test_cleanup_expired_keeps_dir_with_foreign_mount(tmp_path, monkeypatch):
    old = tmp_path / "roy-old"
    old.mkdir()
    roy_worker.mark_finished(old, at=1.0)
    foreign = roy_overlay.MountEntry(str(old), "ext4", "rw")
    monkeypatch.setattr(roy_overlay, "mount_entries", lambda *_a, **_kw: [foreign])
    removed = roy_worker.cleanup_expired(
        work_root=str(tmp_path),
        dirprefix=str(tmp_path / "roy-"),
        base_dir=str(tmp_path / "roy-base"),
        retention_days=7,
        now=8 * 86400 + 10,
    )
    assert removed == [] and old.exists()


def test_delete_copy_refuses_foreign_mount_and_keeps_data(tmp_path, monkeypatch):
    work = tmp_path / "work"
    target = work / "a14-run-1"
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("данные", encoding="utf-8")
    foreign = roy_overlay.MountEntry(str(target), "tmpfs", "rw")
    monkeypatch.setattr(roy_overlay, "mount_entries", lambda *_a, **_kw: [foreign])
    with pytest.raises(roy_copies.CopyError) as exc:
        roy_copies.delete_copy(
            "a14-run-1", "a14-run-1", work, proc=tmp_path / "noproc"
        )
    assert exc.value.code == "unmount_failed"
    assert (target / "keep.txt").read_text(encoding="utf-8") == "данные"
