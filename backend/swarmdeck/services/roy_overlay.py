"""Overlay-рабочие каталоги агентов роя (L8-ROY-OVERLAY).

Рабочий каталог агента — overlay-монтирование поверх общей базы: lower — база
(только чтение), upper/work — слой агента, merged — каталог агента. Правки живут
в верхнем слое (copy-up только изменённых файлов), база не меняется, диск на
агента ≈ размер его правок, а не копии репозитория.

Правила:
- монтирование идемпотентно: уже смонтированный свой overlay переиспользуется;
- поверх непустого каталога (готовая копия) и поверх чужого монтирования не
  монтируем — воркер в этом случае уходит на копию базы и пишет это в лог;
- любое удаление каталога агента сначала снимает монтирование: иначе rmtree
  пробил бы whiteout'ы в upper против базы, а точка монтирования осталась бы;
- реапер (`reap_garbage_mounts`) трогает только свои монтирования: fstype
  overlay, точка — прямой потомок work_root с префиксом агентов, upperdir —
  внутри корня слоёв; живые задачи и задачи на ретеншне не трогаются.

Контракт лаунчера: при `ROY_OVERLAY=1` каталог агента уже подготовлен воркером
(смонтирован overlay), `cp -a` базы выполнять не нужно. Пути слоёв передаются
в `ROY_OVERLAY_LOWER/UPPER/WORK/MERGED`.

CLI: `python -m swarmdeck.services.roy_overlay {mount,umount,remove,status,gc}`
(обёртка — `deploy/roy-overlay`).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("swarmdeck.roy_overlay")

OVERLAY_ENV = "SWARMDECK_ROY_OVERLAY"
OVERLAY_ENV_ALIAS = "ROY_OVERLAY"
OVERLAY_ROOT_ENV = "SWARMDECK_ROY_OVERLAY_ROOT"
OVERLAY_ROOT_ENV_ALIAS = "ROY_OVERLAY_ROOT"
LAYERS_DIRNAME = ".roy-overlays"
LAYER_META = "overlay.json"
MOUNT_TIMEOUT_SEC = 30.0
JOB_MANIFEST = ".roy-job.json"
FINISH_MARKER = ".roy-finished"
OVERLAY_PATH_ENV = (
    "ROY_OVERLAY_LOWER",
    "ROY_OVERLAY_UPPER",
    "ROY_OVERLAY_WORK",
    "ROY_OVERLAY_MERGED",
)

Runner = Callable[..., subprocess.CompletedProcess[str]]
_OCTAL = re.compile(r"\\([0-7]{3})")


class OverlayError(Exception):
    """Сбой монтирования/размонтирования; сообщение без секретов."""


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """`ROY_OVERLAY=1` (канон `SWARMDECK_ROY_OVERLAY` приоритетнее алиаса)."""
    values = os.environ if env is None else env
    raw = (values.get(OVERLAY_ENV, "").strip() or values.get(OVERLAY_ENV_ALIAS, "").strip()).lower()
    return raw in ("1", "true", "yes", "on")


def clear_env(env: MutableMapping[str, str]) -> None:
    """Убрать унаследованные variable overlay из окружения агента.

    Воркер наследует `os.environ`: если флаг или пути слоя пришли извне, фолбэк на
    копию оставил бы их в окружении лаунчера, и он мог бы решить, что каталог уже
    смонтирован. Канонический флаг важнее алиаса, поэтому при успешном
    монтировании выставляются оба, а в остальных случаях удаляются оба.
    """
    for key in (OVERLAY_ENV, OVERLAY_ENV_ALIAS, *OVERLAY_PATH_ENV):
        env.pop(key, None)


def layer_root_for(work_root: str | os.PathLike[str]) -> Path:
    return Path(work_root) / LAYERS_DIRNAME


def configured_layer_root(work_root: str | os.PathLike[str]) -> Path:
    """Корень слоёв с учётом явного конфига (L8-ROY-OVERLAY, сторона LIVE).

    Сторона L8-REAPER использует `layer_root_for`; это потребление env-оверрайда
    добавлено поверх, не меняя поведения вызовов без оверрайда.
    """
    override = os.environ.get(OVERLAY_ROOT_ENV) or os.environ.get(OVERLAY_ROOT_ENV_ALIAS)
    return Path(override) if override else layer_root_for(work_root)


@dataclass(frozen=True)
class OverlayLayout:
    lower: Path
    merged: Path
    layer: Path

    @property
    def upper(self) -> Path:
        return self.layer / "upper"

    @property
    def work(self) -> Path:
        return self.layer / "work"

    def as_dict(self) -> dict[str, str]:
        return {
            "lower": str(self.lower),
            "merged": str(self.merged),
            "layer": str(self.layer),
            "upper": str(self.upper),
            "work": str(self.work),
        }


def layout_for(
    agent_dir: str | os.PathLike[str],
    base_dir: str | os.PathLike[str],
    *,
    layer_root: str | os.PathLike[str] | None = None,
) -> OverlayLayout:
    merged = Path(agent_dir)
    root = Path(layer_root) if layer_root is not None else layer_root_for(merged.parent)
    return OverlayLayout(lower=Path(base_dir), merged=merged, layer=root / merged.name)


@dataclass(frozen=True)
class MountEntry:
    mount_point: str
    fstype: str
    super_options: str


def _unescape_octal(value: str) -> str:
    return _OCTAL.sub(lambda match: chr(int(match.group(1), 8)), value)


def _unescape_option(value: str) -> str:
    result: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            index += 1
            result.append(value[index])
        else:
            result.append(char)
        index += 1
    return "".join(result)


def mount_entries(proc_root: str = "/proc") -> list[MountEntry]:
    """Записи /proc/self/mountinfo; недоступный proc — пустой список."""
    try:
        raw = Path(proc_root, "self", "mountinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[MountEntry] = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 7 or "-" not in parts:
            continue
        separator = parts.index("-")
        if separator + 1 >= len(parts):
            continue
        fstype = parts[separator + 1]
        super_options = parts[separator + 3] if separator + 3 < len(parts) else ""
        entries.append(
            MountEntry(
                mount_point=_unescape_octal(parts[4]),
                fstype=fstype,
                super_options=super_options,
            )
        )
    return entries


def find_mount(path: str | os.PathLike[str], *, proc_root: str = "/proc") -> MountEntry | None:
    """Верхнее монтирование в точке `path` (последняя запись mountinfo)."""
    target = os.path.realpath(str(path))
    found: MountEntry | None = None
    for entry in mount_entries(proc_root):
        if entry.mount_point == target:
            found = entry
    return found


def is_mounted(path: str | os.PathLike[str], *, proc_root: str = "/proc") -> bool:
    return find_mount(path, proc_root=proc_root) is not None


def _owns_mount(entry: MountEntry, upper: Path) -> bool:
    """Монтирование принадлежит нашему upperdir (защита от чужих mount, сторона LIVE)."""
    actual = option_value(entry.super_options, "upperdir")
    return entry.fstype == "overlay" and actual is not None and os.path.realpath(actual) == os.path.realpath(upper)


def _option_path(path: Path) -> str:
    """Эскейпинг пути для `mount -o`: ядро снимает обратный слэш, но не понимает восьмеричный."""
    value = str(path)
    value = value.replace("\\", "\\\\").replace(",", "\\,").replace(":", "\\:")
    return value.replace(" ", "\\ ")


def _split_options(options: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(options):
        char = options[index]
        if char == "\\" and index + 1 < len(options):
            current.append(char)
            current.append(options[index + 1])
            index += 2
            continue
        if char == ",":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    parts.append("".join(current))
    return parts


def option_value(options: str, key: str) -> str | None:
    """Значение ключа из super-опций mountinfo (двойной эскейпинг: octal + слэш)."""
    for part in _split_options(options):
        name, separator, value = part.partition("=")
        if separator and name == key:
            return _unescape_option(_unescape_octal(value))
    return None


def _run(argv: Sequence[str], *, timeout_sec: float, runner: Runner | None) -> subprocess.CompletedProcess[str]:
    call = runner if runner is not None else subprocess.run
    try:
        return call(argv, capture_output=True, text=True, timeout=timeout_sec, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OverlayError(f"таймаут {timeout_sec:g} с: {' '.join(argv[:2])}") from exc
    except OSError as exc:
        raise OverlayError(f"не удалось выполнить {' '.join(argv[:2])}: {exc}") from exc


def _write_meta(layout: OverlayLayout) -> None:
    payload = json.dumps(layout.as_dict(), ensure_ascii=False)
    path = layout.layer / LAYER_META
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload + "\n")


def mount_overlay(
    layout: OverlayLayout,
    *,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
) -> OverlayLayout:
    """Смонтировать overlay идемпотентно; сбой — `OverlayError` без мусорных каталогов."""
    if not layout.lower.is_dir():
        raise OverlayError(f"база не существует: {layout.lower}")
    existing = find_mount(layout.merged, proc_root=proc_root)
    if existing is not None:
        if _owns_mount(existing, layout.upper):
            return layout
        raise OverlayError(f"каталог занят чужим монтированием ({existing.fstype}): {layout.merged}")
    if layout.merged.exists() and any(layout.merged.iterdir()):
        raise OverlayError(f"каталог не пуст (копия?) — overlay поверх не монтируется: {layout.merged}")
    created: list[Path] = []
    mounted = False
    try:
        for path in (layout.layer, layout.upper, layout.work, layout.merged):
            if not path.exists():
                path.mkdir(parents=True, mode=0o700)
                created.append(path)
        options = (
            f"lowerdir={_option_path(layout.lower)},"
            f"upperdir={_option_path(layout.upper)},"
            f"workdir={_option_path(layout.work)}"
        )
        completed = _run(
            ["mount", "-t", "overlay", "overlay", "-o", options, str(layout.merged)],
            timeout_sec=timeout_sec,
            runner=runner,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip().splitlines()
            raise OverlayError(f"mount вернул {completed.returncode}: {detail[-1] if detail else 'без вывода'}")
        mounted = True
        _write_meta(layout)
    except BaseException:
        cleanup_ok = True
        if mounted or find_mount(layout.merged, proc_root=proc_root) is not None:
            # Точка монтирования не удаляется rmdir — сначала снимаем монтирование,
            # иначе сбой после mount (например, запись overlay.json) оставил бы мусор.
            try:
                detach_workspace(
                    layout.merged, layer_root=layout.layer.parent,
                    timeout_sec=timeout_sec, runner=runner, proc_root=proc_root,
                )
            except (OverlayError, OSError) as exc:
                log.warning("не удалось снять overlay %s при откате: %s", layout.merged, exc)
                cleanup_ok = False
        if cleanup_ok:
            # `created` содержит только каталоги, которых не было до вызова: rmtree
            # убирает и служебные файлы, которые overlayfs оставляет в work/.
            # Если снять монтирование не вышло — точку монтирования НЕ трогаем.
            for path in reversed(created):
                try:
                    if path == layout.merged:
                        path.rmdir()
                    else:
                        shutil.rmtree(path)
                except OSError as exc:
                    log.warning("не удалось убрать %s при откате: %s", path, exc)
        raise
    log.info("overlay смонтирован: %s (upper=%s)", layout.merged, layout.upper)
    return layout


def prepare(
    layout: OverlayLayout,
    *,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
) -> OverlayLayout | None:
    """Монтирование с фолбэком: сбой — warning в лог и `None` (вызывающий делает копию)."""
    try:
        return mount_overlay(layout, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root)
    except (OverlayError, OSError) as exc:
        log.warning("overlay %s не смонтирован: %s", layout.merged, exc)
        return None


def unmount(
    path: str | os.PathLike[str],
    *,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
    lazy: bool = True,
) -> str:
    """Снять монтирование идемпотентно: not_mounted | unmounted | lazy_unmounted."""
    target = str(path)
    if find_mount(target, proc_root=proc_root) is None:
        return "not_mounted"
    completed = _run(["umount", target], timeout_sec=timeout_sec, runner=runner)
    if completed.returncode == 0:
        return "unmounted"
    if not lazy:
        detail = (completed.stderr or "").strip().splitlines()
        raise OverlayError(f"umount вернул {completed.returncode}: {detail[-1] if detail else 'без вывода'}")
    completed = _run(["umount", "-l", target], timeout_sec=timeout_sec, runner=runner)
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        raise OverlayError(f"umount -l вернул {completed.returncode}: {detail[-1] if detail else 'без вывода'}")
    log.warning("overlay %s снят лениво (был занят): %s", target, (completed.stderr or "").strip()[:200])
    return "lazy_unmounted"


def remove_workspace(
    agent_dir: str | os.PathLike[str],
    *,
    layer_root: str | os.PathLike[str] | None = None,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
) -> bool:
    """Уборка: umount, затем удаление каталога агента и его слоя. Идемпотентно.

    Порядок важен: rmtree смонтированного merged пробил бы whiteout'ы против
    базы и оставил бы точку монтирования. Несмонтированный каталог-копию этот
    вызов не отличает от overlay — вызывающий сам решает, что удалять.
    """
    merged = Path(agent_dir)
    layout = layout_for(merged, merged.parent, layer_root=layer_root)
    detach_workspace(merged, layer_root=layer_root, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root)
    removed = False
    if merged.exists():
        shutil.rmtree(merged)
        removed = True
    if layout.layer.exists():
        shutil.rmtree(layout.layer)
        removed = True
    return removed


def layer_for(agent_dir: str | os.PathLike[str], *, layer_root: str | os.PathLike[str] | None = None) -> Path:
    merged = Path(agent_dir)
    root = Path(layer_root) if layer_root is not None else layer_root_for(merged.parent)
    return root / merged.name


def detach_workspace(
    agent_dir: str | os.PathLike[str],
    *,
    layer_root: str | os.PathLike[str] | None = None,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
) -> str:
    """Отсоединить только свой overlay; отказать, если затронут чужой mount (сторона LIVE).

    Реапер снимает cgroup и слой только своей задачи; этот метод не даёт rmtree
    пробить whiteout'ы против общей базы или снять монтирование другого агента.
    """
    merged = Path(agent_dir)
    layer = layer_for(merged, layer_root=layer_root)
    if merged.is_symlink() or layer.is_symlink() or (layer / "upper").is_symlink():
        raise OverlayError(f"симлинк вместо каталога overlay: {merged}")
    target = os.path.realpath(merged)
    layer_path = os.path.realpath(layer)
    own = []
    for entry in mount_entries(proc_root):
        point = entry.mount_point
        if point == target and _owns_mount(entry, layer / "upper"):
            own.append(entry)
        elif point == target or point.startswith(target + os.sep) or (
            point == layer_path or point.startswith(layer_path + os.sep)
        ):
            raise OverlayError(f"каталог занят чужим монтированием: {point}")
        elif _owns_mount(entry, layer / "upper"):
            raise OverlayError(f"слой занят другим монтированием: {point}")
    if not own:
        return "not_mounted"
    if len(own) != 1:
        raise OverlayError(f"несколько монтирований в {target}")
    result = unmount(merged, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root)
    if is_mounted(merged, proc_root=proc_root):
        raise OverlayError(f"монтирование осталось после umount: {target}")
    return result


def discard_if_overlay(
    agent_dir: str | os.PathLike[str],
    *,
    layer_root: str | os.PathLike[str] | None = None,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
) -> bool:
    """Убрать overlay-каталог агента; обычную копию не трогать. True — уборка выполнена."""
    merged = Path(agent_dir)
    layer = layer_for(merged, layer_root=layer_root)
    if not is_mounted(merged, proc_root=proc_root) and not (layer / LAYER_META).exists():
        return False
    remove_workspace(merged, layer_root=layer_root, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root)
    return True


def discard_stale_layer(
    agent_dir: str | os.PathLike[str],
    *,
    layer_root: str | os.PathLike[str] | None = None,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
    runner: Runner | None = None,
    proc_root: str = "/proc",
) -> bool:
    """Убрать слой от прошлого монтирования, если сейчас монтирования нет.

    Без этой проверки `mount_overlay` наткнулся бы на пустую точку монтирования
    и переиспользовал бы старый upper: агент получил бы правки предыдущей
    задачи вместе с базой. Живое монтирование (повторный вызов launch) и
    обычную копию без метаданных слоя не трогаем. True — слой удалён.
    """
    merged = Path(agent_dir)
    if is_mounted(merged, proc_root=proc_root):
        return False
    layer = layer_for(merged, layer_root=layer_root)
    if not (layer / LAYER_META).exists():
        return False
    remove_workspace(
        merged, layer_root=layer_root, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root
    )
    log.warning("overlay %s: слой от прошлого запуска удалён", merged)
    return True


def directory_size(path: Path) -> int:
    """Сумма размеров обычных файлов; симлинки не раскрываются (как roy_worker.directory_size)."""
    total = 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return 0
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            total += directory_size(Path(entry.path))
        else:
            total += info.st_size
    return total


def upper_bytes(agent_dir: str | os.PathLike[str], *, layer_root: str | os.PathLike[str] | None = None) -> int:
    return directory_size(layer_for(agent_dir, layer_root=layer_root) / "upper")


def _live_inside(directory: Path, proc_root: str) -> bool:
    target = os.path.realpath(directory)
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            cwd = os.readlink(Path(proc_root, entry, "cwd"))
        except OSError:
            continue
        if cwd == target or cwd.startswith(target + os.sep):
            return True
    return False


def reap_garbage_mounts(
    *,
    work_root: str | os.PathLike[str],
    dirprefix: str | os.PathLike[str],
    layer_root: str | os.PathLike[str] | None = None,
    active: Iterable[str | os.PathLike[str]] = (),
    proc_root: str = "/proc",
    runner: Runner | None = None,
    live: Callable[[Path], bool] | None = None,
    timeout_sec: float = MOUNT_TIMEOUT_SEC,
) -> list[str]:
    """Реапер мусорных монтирований: снять overlay мёртвых сирот и удалить их слой.

    Своим считается монтирование fstype=overlay в прямом потомке work_root с
    префиксом `dirprefix`, у которого upperdir лежит внутри корня слоёв.
    Пропускаются: активные задачи воркера, каталоги с живым процессом внутри,
    каталоги с манифестом задачи или маркером завершения (их убирает ретеншн).
    Дополнительно: слои без каталога агента (остались после ручной уборки).
    """
    root = Path(work_root)
    root_real = os.path.realpath(root)
    prefix = Path(dirprefix).name
    layers = Path(layer_root) if layer_root is not None else layer_root_for(root)
    layers_real = os.path.realpath(layers)
    active_real = {os.path.realpath(str(path)) for path in active}
    check_live = live if live is not None else (lambda path: _live_inside(path, proc_root))
    reaped: list[str] = []
    for entry in mount_entries(proc_root):
        if entry.fstype != "overlay":
            continue
        merged = Path(entry.mount_point)
        if os.path.realpath(merged.parent) != root_real or not merged.name.startswith(prefix):
            continue
        layer = layers / merged.name
        if layer.is_symlink() or not _owns_mount(entry, layer / "upper"):
            continue
        upper = option_value(entry.super_options, "upperdir")
        if upper is None:
            continue
        upper_path = Path(upper)
        upper_real = os.path.realpath(upper)
        # Слой — строго `<корень слоёв>/<имя агента>/upper`: иначе rmtree(layer)
        # задел бы сам корень слоёв или чужой каталог.
        if not upper_real.startswith(layers_real + os.sep):
            continue
        if upper_path.name != "upper" or os.path.realpath(upper_path.parent.parent) != layers_real:
            continue
        if os.path.realpath(merged) in active_real:
            continue
        if (merged / JOB_MANIFEST).exists() or (merged / FINISH_MARKER).exists():
            continue
        if check_live(merged):
            continue
        try:
            remove_workspace(merged, layer_root=layers, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root)
            if is_mounted(merged, proc_root=proc_root):
                raise OverlayError("под нашим overlay осталось чужое монтирование")
        except (OSError, OverlayError) as exc:
            log.warning("реапер не убрал монтирование %s: %s", merged, exc)
            continue
        log.info("реапер снял мусорный overlay %s", merged)
        reaped.append(merged.name)
    if layers.is_dir():
        for layer in sorted(layers.iterdir()):
            if not layer.is_dir() or layer.is_symlink():
                continue
            merged = root / layer.name
            if not merged.name.startswith(prefix) or merged.exists() or merged.is_symlink() or (
                os.path.realpath(merged) in active_real
            ) or is_mounted(merged, proc_root=proc_root):
                continue
            try:
                remove_workspace(merged, layer_root=layers, timeout_sec=timeout_sec, runner=runner, proc_root=proc_root)
            except (OSError, OverlayError) as exc:
                log.warning("реапер не удалил слой %s: %s", layer, exc)
                continue
            reaped.append(layer.name)
    return reaped


def _layout_from_args(args: argparse.Namespace) -> OverlayLayout:
    return layout_for(args.agent_dir, getattr(args, "base", None) or "/", layer_root=args.layer_root)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="overlay-каталоги агентов роя (L8-ROY-OVERLAY)")
    sub = parser.add_subparsers(dest="action", required=True)

    mount_parser = sub.add_parser("mount", help="смонтировать overlay агента (идемпотентно)")
    mount_parser.add_argument("--base", required=True)
    mount_parser.add_argument("--agent-dir", required=True)
    mount_parser.add_argument("--layer-root", default=None)

    umount_parser = sub.add_parser("umount", help="снять монтирование каталога агента")
    umount_parser.add_argument("--agent-dir", required=True)

    remove_parser = sub.add_parser("remove", help="umount + удалить каталог агента и слой")
    remove_parser.add_argument("--agent-dir", required=True)
    remove_parser.add_argument("--layer-root", default=None)

    status_parser = sub.add_parser("status", help="состояние overlay каталога агента")
    status_parser.add_argument("--agent-dir", required=True)
    status_parser.add_argument("--layer-root", default=None)

    gc_parser = sub.add_parser("gc", help="реапер: снять мусорные монтирования и удалить слои")
    gc_parser.add_argument("--work-root", required=True)
    gc_parser.add_argument("--dirprefix", required=True)
    gc_parser.add_argument("--layer-root", default=None)
    gc_parser.add_argument("--active", action="append", default=[])

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        if args.action == "mount":
            layout = mount_overlay(layout_for(args.agent_dir, args.base, layer_root=args.layer_root))
            print(json.dumps(layout.as_dict(), ensure_ascii=False))
        elif args.action == "umount":
            outcome = unmount(args.agent_dir)
            print(json.dumps({"outcome": outcome}, ensure_ascii=False))
        elif args.action == "remove":
            removed = remove_workspace(args.agent_dir, layer_root=args.layer_root)
            print(json.dumps({"removed": removed}, ensure_ascii=False))
        elif args.action == "status":
            layout = _layout_from_args(args)
            entry = find_mount(args.agent_dir)
            print(
                json.dumps(
                    {
                        "mounted": entry is not None,
                        "fstype": entry.fstype if entry else None,
                        "layer": str(layout.layer),
                        "layer_exists": layout.layer.exists(),
                        "upper_bytes": upper_bytes(args.agent_dir, layer_root=args.layer_root),
                    },
                    ensure_ascii=False,
                )
            )
        else:
            reaped = reap_garbage_mounts(
                work_root=args.work_root,
                dirprefix=args.dirprefix,
                layer_root=args.layer_root,
                active=args.active,
            )
            print(json.dumps({"reaped": reaped}, ensure_ascii=False))
    except (OverlayError, OSError) as exc:
        print(f"roy-overlay: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
