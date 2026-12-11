"""Серверный рантайм харнесса: одна задача в изменяемом рабочем каталоге + публикация результата.

Бэкенд передаёт синхронный `chat` (мост к шлюзу модели с учётом денег на сервере), копию неизменяемого входного
снимка в качестве `workdir` и каталог сессии. Рантайм запускает `harness.loop.run_task` с ролью coder/researcher
(никогда не lead). Если передан `children` (`ChildTransport`), корню даются spawn/wait_children, а дети — настоящие
серверные задачи; локальных потоков-детей в серверном режиме нет. С `resume=True` задача продолжается с чекпоинта
каталога сессии (`loop.resume_task`). Затем `compute_result` собирает
изменённые/добавленные файлы и список удалённых путей. Все обходы деревьев fail-closed: симлинк, жёсткая ссылка
и специальный файл — ошибка `unsafe_entry`, а не молчаливый пропуск.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from dontdo.guards.harness_tools import HarnessToolDenied, WorkspaceTools
from harness.config import Config, ModelConfig, SessionConfig, WorkspaceConfig
from harness.limits import Limits, finite_limit
from harness.loop import Deps, SteerTransport, resume_task, run_task
from harness.server_children import ChildTransport, ServerChildren
from harness.server_model import ServerChatReply, ServerModel
from harness.server_tools import ServerToolPort
from harness.session import SessionError
from harness.subagent_registry import SubagentRegistry, default_registry
from harness.workspace_manifest import (
    ManifestEntry,
    ManifestError,
    canonical_bytes,
    digest_of_bytes,
    make_entry,
    parse_entries,
)

SERVER_ROLES = SubagentRegistry.server_roles()
_CHUNK = 1 << 16
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class ServerRuntimeError(RuntimeError):
    """Сообщение — короткий код, без путей и содержимого."""


@dataclass(frozen=True)
class ServerRunReport:
    summary: str
    partial: bool
    stop_reason: str
    steps: int
    limitations: str
    model_calls: int
    unknown_usage_calls: int
    session: str
    tokens_in: int = 0
    tokens_out: int = 0
    elapsed_s: float = 0.0
    model_profile: str | None = None


@dataclass(frozen=True)
class ResultSet:
    files: tuple[ManifestEntry, ...]
    deleted: tuple[str, ...]
    digest: str
    total_bytes: int


# --- безопасный обход дерева -------------------------------------------------------------------------

def _read_chunk(fd: int, size: int) -> bytes:
    """Единственная точка чтения байтов файлов (подменяется в тестах для гонок «изменился при копировании»)."""
    return os.read(fd, size)


def _before_copy(path: Path) -> None:
    """Хук между сканированием и копированием файла результата (в тестах имитирует параллельную запись)."""


def _unsafe() -> ServerRuntimeError:
    return ServerRuntimeError("unsafe_entry")


def _real_dir(path: Path) -> None:
    try:
        info = os.lstat(path)
    except OSError:
        raise ServerRuntimeError("not_a_directory") from None
    if stat.S_ISLNK(info.st_mode):
        raise _unsafe()
    if not stat.S_ISDIR(info.st_mode):
        raise ServerRuntimeError("not_a_directory")


def _walk(root: Path) -> Iterator[tuple[str, Path, os.stat_result]]:
    """Обычные файлы дерева в порядке путей: (относительный POSIX-путь, путь, lstat). Всё прочее — ошибка."""
    _real_dir(root)

    def visit(directory: Path, prefix: str) -> Iterator[tuple[str, Path, os.stat_result]]:
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            raise ServerRuntimeError("scan_failed") from None
        for name in names:
            path = directory / name
            rel = prefix + name
            try:
                info = os.lstat(path)
            except OSError:
                raise ServerRuntimeError("scan_failed") from None
            if stat.S_ISLNK(info.st_mode):
                raise _unsafe()
            if stat.S_ISDIR(info.st_mode):
                yield from visit(path, rel + "/")
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise _unsafe()
                yield rel, path, info
            else:
                raise _unsafe()

    yield from visit(root, "")


def _open_regular(path: Path, expected: os.stat_result) -> int:
    """Открыть без следования по симлинку и убедиться, что это тот же обычный файл, что видел lstat."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise _unsafe() from None
        raise ServerRuntimeError("read_failed") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _unsafe()
        if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
            raise ServerRuntimeError("changed_during_scan")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _entry(rel: str, size: int, sha256: str, mode: int) -> ManifestEntry:
    try:
        return make_entry(rel, size, sha256, mode)
    except ManifestError:
        raise ServerRuntimeError("invalid_path") from None


def _hash_regular(rel: str, path: Path, info: os.stat_result) -> ManifestEntry:
    fd = _open_regular(path, info)
    try:
        digest, size = hashlib.sha256(), 0
        while chunk := _read_chunk(fd, _CHUNK):
            digest.update(chunk)
            size += len(chunk)
        end = os.fstat(fd)
    except OSError:
        raise ServerRuntimeError("read_failed") from None
    finally:
        os.close(fd)
    if size != end.st_size:
        raise ServerRuntimeError("changed_during_scan")
    return _entry(rel, size, digest.hexdigest(), stat.S_IMODE(end.st_mode) & 0o777)


def tree_manifest(root: Path) -> tuple[ManifestEntry, ...]:
    """Манифест обычных файлов дерева (пустые каталоги не представлены), отсортирован по пути."""
    entries = [_hash_regular(rel, path, info) for rel, path, info in _walk(Path(root))]
    try:
        return parse_entries(entries)
    except ManifestError:
        raise ServerRuntimeError("invalid_path") from None


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdirs(base: Path, rel_parent: str, made: set[str]) -> Path:
    """Создать цепочку каталогов под `base` (0o700); `rel_parent` уже проверен как путь манифеста."""
    current, acc = base, ""
    for part in rel_parent.split("/") if rel_parent else []:
        acc = f"{acc}/{part}" if acc else part
        current = current / part
        if acc not in made:
            os.mkdir(current, 0o700)
            made.add(acc)
    return current


def _copy_one(src: Path, info: os.stat_result, dst: Path, mode: int) -> tuple[int, str]:
    """Потоково скопировать байты, сохранить права, fsync. Возвращает (размер, sha256) фактически прочитанного."""
    sfd = _open_regular(src, info)
    try:
        dfd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            digest, size = hashlib.sha256(), 0
            while chunk := _read_chunk(sfd, _CHUNK):
                digest.update(chunk)
                size += len(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dfd, view):]
            end = os.fstat(sfd)
            if size != end.st_size or stat.S_IMODE(end.st_mode) != mode:
                raise ServerRuntimeError("changed_during_copy")
            os.fchmod(dfd, mode)
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        raise ServerRuntimeError("copy_failed") from None
    finally:
        os.close(sfd)
    return size, digest.hexdigest()


def _copy_files(items: Sequence[tuple[str, Path, os.stat_result, int]], dst: Path) -> list[tuple[str, int, str]]:
    """Скопировать файлы в новый каталог `dst`; при любой ошибке убрать частичный результат."""
    try:
        os.makedirs(dst.parent, exist_ok=True)
        os.mkdir(dst, 0o700)
    except FileExistsError:
        raise ServerRuntimeError("destination_exists") from None
    except OSError:
        raise ServerRuntimeError("copy_failed") from None
    made: set[str] = set()
    done: list[tuple[str, int, str]] = []
    try:
        for rel, src, info, mode in items:
            _before_copy(src)
            parent = _mkdirs(dst, rel.rpartition("/")[0], made)
            size, sha = _copy_one(src, info, parent / rel.rpartition("/")[2], mode)
            done.append((rel, size, sha))
        for sub in sorted(made | {""}, key=len, reverse=True):
            _fsync_dir(dst / sub if sub else dst)
        _fsync_dir(dst.parent)
    except OSError:
        shutil.rmtree(dst, ignore_errors=True)
        raise ServerRuntimeError("copy_failed") from None
    except BaseException:
        shutil.rmtree(dst, ignore_errors=True)
        raise
    return done


def copy_tree(src: Path, dst: Path) -> None:
    """Копия дерева обычных файлов (байты и биты прав). `dst` не должен существовать."""
    src, dst = Path(src), Path(dst)
    if os.path.lexists(dst):
        raise ServerRuntimeError("destination_exists")
    items = []
    for rel, path, info in _walk(src):
        try:
            make_entry(rel, 0, "0" * 64, 0)
        except ManifestError:
            raise ServerRuntimeError("invalid_path") from None
        items.append((rel, path, info, stat.S_IMODE(info.st_mode) & 0o777))
    _copy_files(items, dst)


def _result_set(entries: Sequence[ManifestEntry], deleted: Sequence[str]) -> ResultSet:
    ordered = parse_entries(entries)
    return ResultSet(ordered, tuple(sorted(deleted)), digest_of_bytes(canonical_bytes(ordered)),
                     sum(e.size for e in ordered))


def compute_result(before: Sequence[ManifestEntry], after_root: Path, out_dir: Path) -> ResultSet:
    """Сравнить входной манифест `before` с рабочим каталогом и опубликовать изменённые/новые файлы в `out_dir`.

    Файл попадает в результат, если он новый, либо отличается sha256, либо отличается режим. Манифест результата
    строится по уже СКОПИРОВАННЫМ байтам `out_dir`, так что он описывает ровно то, что опубликовано.
    """
    after_root, out_dir = Path(after_root), Path(out_dir)
    try:
        known = {e.path: e for e in parse_entries(before)}
    except ManifestError:
        raise ServerRuntimeError("invalid_before_manifest") from None
    if os.path.lexists(out_dir):
        raise ServerRuntimeError("destination_exists")
    scanned: dict[str, ManifestEntry] = {}
    items = []
    for rel, path, info in _walk(after_root):
        entry = _hash_regular(rel, path, info)
        scanned[rel] = entry
        old = known.get(rel)
        if old is None or old.sha256 != entry.sha256 or old.mode != entry.mode or old.size != entry.size:
            items.append((rel, path, info, entry.mode))
    deleted = sorted(set(known) - set(scanned))
    if not items:
        # Пустой результат допустим: каталог создаётся (пустой), чтобы потребителю было что скачивать.
        _copy_files([], out_dir)
        return _result_set((), deleted)
    copied = _copy_files(items, out_dir)
    try:
        for rel, size, sha in copied:
            want = scanned[rel]
            if (size, sha) != (want.size, want.sha256):
                raise ServerRuntimeError("changed_during_copy")
        published = tree_manifest(out_dir)
        expected = parse_entries(scanned[rel] for rel, _, _, _ in items)
        if published != expected:
            raise ServerRuntimeError("changed_during_copy")
        return _result_set(published, deleted)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise


# --- запуск задачи ------------------------------------------------------------------------------------

def _inside(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def run_server_task(
    *, goal: str, role: str, workdir: Path, session_dir: Path, session_id: str,
    chat: Callable[[list[dict[str, str]]], ServerChatReply],
    should_stop: Callable[[], bool] = lambda: False,
    max_steps: int | None = None, max_minutes: float | None = None,
    max_tokens: int | None = None, max_seconds: float | None = None, max_cycles: int | None = None,
    children: ChildTransport | None = None, resume: bool = False,
    steer: SteerTransport | None = None, observer: Callable[[int, str, str], None] | None = None,
    allow_write: bool = False,
    approval_mode: str = "careful",
    confirm: Callable[[str, str], bool] | None = None,
    bounded_chat: Callable[[list[dict[str, str]], float], ServerChatReply] | None = None,
) -> ServerRunReport:
    """Выполнить одну задачу в `workdir` ролью coder/researcher. Деньги считает сервер (limits.usd/hard_usd выключены)."""
    if approval_mode not in ("careful", "ultra"):
        raise ServerRuntimeError("bad_approval_mode")
    if allow_write and confirm is None:
        raise ServerRuntimeError("write_requires_approval_channel")
    if role not in SERVER_ROLES or not default_registry().has(role):
        raise ServerRuntimeError("role_not_allowed")
    if not isinstance(goal, str) or not goal.strip():
        raise ServerRuntimeError("empty_goal")
    workdir, session_dir = Path(os.path.abspath(workdir)), Path(os.path.abspath(session_dir))
    if _inside(workdir, session_dir) or _inside(session_dir, workdir):
        raise ServerRuntimeError("session_overlaps_workdir")
    try:
        _real_dir(workdir)
    except ServerRuntimeError:
        raise ServerRuntimeError("bad_workdir") from None
    for name, value in (("max_steps", max_steps), ("max_minutes", max_minutes), ("max_tokens", max_tokens),
                        ("max_seconds", max_seconds), ("max_cycles", max_cycles)):
        # nan/inf проходили проверку `value <= 0` и превращали лимит в «никогда не исчерпан»
        # (max_minutes=nan молча разрешал вызов модели). Отказ здесь — до вызова, с кодом.
        if value is not None and (not finite_limit(value) or value <= 0):
            raise ServerRuntimeError(f"bad_{name}")
    try:
        minutes = None if max_minutes is None else float(max_minutes)
    except OverflowError:
        raise ServerRuntimeError("bad_max_minutes") from None
    try:
        seconds = None if max_seconds is None else float(max_seconds)
    except OverflowError:
        raise ServerRuntimeError("bad_max_seconds") from None
    cfg = Config(
        model=ModelConfig(),  # цен нет: локально деньги не считаются
        limits=Limits(steps=max_steps, minutes=minutes, usd=None, hard_usd=None,
                      tokens=max_tokens, seconds=seconds, cycles=max_cycles),
        workspace=WorkspaceConfig(str(workdir)), session=SessionConfig(str(session_dir)),
    )
    model = ServerModel(chat, bounded_chat=bounded_chat)
    started_at = time.monotonic()
    try:
        with WorkspaceTools(workdir) as workspace:
            deps = Deps(model=model, bridge=None, notifier=None, out=lambda _line: None,
                        should_stop=should_stop, children=children, children_factory=ServerChildren,
                        steer=steer, observer=observer,
                        approval_mode=approval_mode, confirm=confirm,
                        port_factory=lambda child_strategy: ServerToolPort(workspace, child_strategy, allow_write=allow_write))
            if resume:
                report = resume_task(cfg, deps, session_id)
            else:
                report = run_task(cfg, deps, goal, session_id, role=role)
    except HarnessToolDenied:
        raise ServerRuntimeError("bad_workdir") from None
    except SessionError:
        raise ServerRuntimeError("bad_session") from None
    return ServerRunReport(
        summary=report.summary, partial=report.partial, stop_reason=report.stop_reason, steps=report.steps,
        limitations=report.limitations, model_calls=model.calls, unknown_usage_calls=model.unknown_usage_calls,
        session=report.session, tokens_in=model.tokens_in_total, tokens_out=model.tokens_out_total,
        elapsed_s=round(max(0.0, time.monotonic() - started_at), 3),
    )
