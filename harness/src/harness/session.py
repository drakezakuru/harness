"""Каталог сессии: журнал шагов, чекпоинт (T-34), артефакты с TTL (T-36). Секреты вырезаются до записи."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import stat
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .atomic_write import (
    _check_regular_stat,
    _open_dir_chain,
    atomic_write_bytes,
    safe_append_private_line,
    safe_open_read_bytes,
    safe_read_optional_metadata_bytes,
)
from .port import ToolError
from .safety import redact

CHECKPOINT_VERSION = 3  # 3: v3 fields (write_seq/stage/pending_questions/aborted); v1 & v2 remain readable
READABLE_VERSIONS = (1, 2, 3)
SESSION_ID = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
DAY_S = 86400
# Append-only per-mutation checkpoint history (S135-08/S132-12). One line per write_seq;
# the first checkpoint of a write (before_write) is the rewind-visible conversation state.
CHECKPOINT_HISTORY = "checkpoints.jsonl"
# Only the pre-publication checkpoint is captured. `after_write`/`write` is the same conversation
# state and would duplicate the row; a stale `write` reason restored on resume must not mint a point.
REWIND_CHECKPOINT_REASONS = frozenset({"before_write"})
# S136-03: точный вход модели на шаг — отдельный append-only журнал, чтобы не раздувать session.jsonl.
# Строка шага в session.jsonl ссылается на него как `<строка>@<id сессии>` (однозначно и в rewind-fork).
QUERY_JOURNAL = "queries.jsonl"
_QUERY_REF = re.compile(r"^([1-9][0-9]{0,11})@([A-Za-z0-9_\-]{1,64})$")
# S132-13: явный маркер усечения. Часть сохранённой записи, никогда — контекста модели.
JOURNAL_TRUNCATION_MARKER = "\n... вывод усечён для журнала; полный текст — {ref} ...\n"
NOT_SAVED_REF = "не сохранялся"
# H08-S05-08 / H08-S08-11 / H08-S09-01 constants
VALID_CONTEXT_EDIT_OPS = frozenset({"replace", "elide", "annotate"})
VALID_WORKSPACE_STATUSES = frozenset({"kept", "checkpoint", "lost"})
VALID_TOOL_INTENT_STATUSES = frozenset({"pending", "running", "completed", "interrupted", "failed"})


class SessionError(RuntimeError):
    pass


# W045-03: всё в каталоге сессии — только владельцу.
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
_APPEND_FLAGS = (os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0))
_READ_FLAGS = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
               | getattr(os, "O_NONBLOCK", 0))
# Preserve the formerly unbounded streaming/read behavior of session.jsonl and rewind history;
# do not impose the metadata helper's default 16 MiB cap on existing session logs.
_UNBOUNDED_READ_BYTES = (1 << 63) - 1
_HARDEN_DEPTH = 5  # <sid>/0 → snapshots/1 → entries/2 → snap-*/3 → blobs/4 → *.blob/5


def open_private_append(path: Path | str) -> IO[str]:
    """Открыть журнал на дозапись с правами 0600; симлинк на месте файла — ошибка, а не запись мимо."""
    fd = os.open(path, _APPEND_FLAGS, PRIVATE_FILE_MODE)
    try:
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _journal_needs_separator(path: Path | str) -> bool:
    """True для существующего непустого журнала без завершающего LF (только чтение хвоста)."""
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return False
    try:
        size = os.lseek(fd, 0, os.SEEK_END)
        if size == 0:
            return False
        os.lseek(fd, size - 1, os.SEEK_SET)
        return os.read(fd, 1) != b"\n"
    finally:
        os.close(fd)


def _harden_entry(dir_path: Path, name: str, *, depth: int, dir_fd: int | None = None) -> int:
    """Сузить права одного элемента без следования по симлинкам; вернуть число исправленных."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        st = os.lstat(name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(dir_path / name)
    except OSError:
        return 0
    if stat.S_ISDIR(st.st_mode):
        want = PRIVATE_DIR_MODE
        flags |= getattr(os, "O_DIRECTORY", 0)
    elif stat.S_ISREG(st.st_mode):
        want = PRIVATE_FILE_MODE
    else:
        return 0  # симлинки, сокеты, fifo не трогаем
    try:
        fd = os.open(name, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(dir_path / name, flags)
    except OSError:
        return 0
    fixed = 0
    try:
        cur = os.fstat(fd)
        if (cur.st_dev, cur.st_ino) != (st.st_dev, st.st_ino) or cur.st_uid != os.geteuid():
            return 0
        if stat.S_ISREG(cur.st_mode) and cur.st_nlink != 1:
            return 0  # hardlinked regular files are skipped fail-closed
        if stat.S_IMODE(cur.st_mode) & 0o077:
            os.fchmod(fd, stat.S_IMODE(cur.st_mode) & want)
            fixed = 1
        if stat.S_ISDIR(cur.st_mode) and depth < _HARDEN_DEPTH:
            for child in os.listdir(fd):
                fixed += _harden_entry(dir_path / name, child, depth=depth + 1, dir_fd=fd)
    except OSError:
        return fixed
    finally:
        os.close(fd)
    return fixed


def harden_session_dir(session_dir: Path | str) -> int:
    """W045-03: исправить права файлов старой сессии (0644 → 0600, 0755 → 0700). Возвращает их число."""
    path = Path(session_dir)
    return _harden_entry(path.parent, path.name, depth=0)


SESSION_METADATA_FILES = (
    "checkpoint.json",
    "checkpoints.jsonl",
    "session.jsonl",
    "transcript.jsonl",
    "dead_end_notes.jsonl",
    "bookmarks.jsonl",
    "lifecycle.json",
    ".lifecycle.lock",
    ".handoff-run.lock",
)


def validate_session_path(base_dir: Path | str, session_id: str) -> Path:
    """Return the direct session dir inside configured base; reject symlinked/outside session paths.

    The configured base itself is trusted and may contain `..` or symlinked parents:
    containment is checked against the resolved base, while the actual session component
    and known metadata files must never be symlinks or special files.
    """
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        raise SessionError("недопустимое имя сессии")
    base = Path(base_dir)
    session_dir = base / session_id
    try:
        base_real = base.resolve(strict=False)
        info = os.lstat(session_dir)
    except FileNotFoundError:
        info = None
    except (OSError, RuntimeError) as exc:
        raise SessionError("небезопасный путь сессии") from exc
    if info is not None and (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)):
        raise SessionError("небезопасный путь сессии")
    try:
        target_real = session_dir.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise SessionError("небезопасный путь сессии") from exc
    if target_real != base_real / session_id:
        raise SessionError("небезопасный путь сессии")
    root = target_real
    root_st: os.stat_result | None = None
    if info is not None:
        try:
            root_st = os.lstat(root)
        except OSError as exc:
            raise SessionError("небезопасный путь сессии") from exc
    for name in SESSION_METADATA_FILES:
        candidate = root / name
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SessionError(f"небезопасный файл сессии: {name}") from exc
        if (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or (root_st is not None and st.st_dev != root_st.st_dev)):
            raise SessionError(f"небезопасный файл сессии: {name}")
    return root


def _metadata_read_text(session_dir: Path | str, name: str) -> str | None:
    try:
        raw = safe_read_optional_metadata_bytes(session_dir, name)
    except ToolError as exc:
        raise SessionError(f"небезопасный файл сессии: {name}") from exc
    return None if raw is None else raw.decode("utf-8")


def _count_regular_file_lines(session_dir: Path | str, name: str) -> int:
    """Count physical lines of one regular journal file via a pinned dir_fd without decoding.

    Missing session directory or file means 0. Unsafe kinds and OSError are ToolError, with the
    underlying OSError kept in ``__cause__`` when one was raised by the OS.
    """
    file_fd = -1
    dir_fd = -1
    try:
        try:
            dir_fd, root_dev = _open_dir_chain(Path(session_dir), ())
        except ToolError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return 0
            raise
        try:
            before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return 0
        except OSError as exc:
            raise ToolError(f"не прочитать {name}: {type(exc).__name__}") from exc
        _check_regular_stat(before, root_dev)
        try:
            file_fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return 0
        except OSError as exc:
            raise ToolError(f"не прочитать {name}: {type(exc).__name__}") from exc
        opened = os.fstat(file_fd)
        _check_regular_stat(opened, root_dev)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ToolError(f"файл изменился при открытии: {name}")
        count = 0
        tail_nl = True
        while True:
            try:
                chunk = os.read(file_fd, 65536)
            except OSError as exc:
                raise ToolError(f"не прочитать {name}: {type(exc).__name__}") from exc
            if not chunk:
                break
            count += chunk.count(b"\n")
            tail_nl = chunk.endswith(b"\n")
        return count + (0 if tail_nl else 1)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if dir_fd >= 0:
            os.close(dir_fd)


def new_session_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def read_session_lifecycle(session_dir: Path | str) -> dict[str, Any]:
    try:
        raw = safe_read_optional_metadata_bytes(session_dir, "lifecycle.json", max_bytes=4096)
        if raw is None:
            return {"version": 1, "archived": False, "generation": ""}
        state = json.loads(raw)
        if (not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != 1
                or type(state.get("archived")) is not bool or not isinstance(state.get("generation"), str)
                or not re.fullmatch(r"[0-9a-f]{32}", state["generation"])):
            raise ValueError
        return state
    except (OSError, ToolError, ValueError) as exc:
        raise SessionError("повреждено состояние архива сессии") from exc


@contextmanager
def session_lifecycle_lock(session_dir: Path | str):
    """Serialize archive and question answers; do not share the long-lived run claim."""
    root = Path(session_dir)
    validate_session_path(root.parent, root.name)
    root_fd, dev = _open_dir_chain(root, ())
    try:
        fd = os.open(".lifecycle.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0), 0o600, dir_fd=root_fd)
    finally:
        os.close(root_fd)
    try:
        _check_regular_stat(os.fstat(fd), dev)
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def set_session_archived(session_dir: Path | str, archived: bool) -> dict[str, Any]:
    """Caller holds the run claim. Archive is reversible metadata, never deletion."""
    root = Path(session_dir)
    try:
        with session_lifecycle_lock(root):
            state = read_session_lifecycle(root)
            if state["archived"] != archived:
                state = {"version": 1, "archived": archived, "generation": uuid.uuid4().hex}
                atomic_write_bytes(root / "lifecycle.json", json.dumps(state).encode(), mode=0o600)
            return state
    except (OSError, ToolError) as exc:
        raise SessionError("не записано состояние архива сессии") from exc


def reset_fork_authority(checkpoint: dict[str, Any]) -> None:
    """Copy context, not another session's live questions or session-scoped grants."""
    for key in ("saved_approvals", "input_question_id", "handoff_attempt_id", "children", "session_generation", "owner_solo"):
        checkpoint.pop(key, None)
    checkpoint.update({"finished": False, "pending_questions": [], "background_answered": []})


class Session:
    def __init__(self, base_dir: Path, session_id: str) -> None:
        self.id = session_id
        self.dir = validate_session_path(base_dir, session_id)
        self.artifacts = self.dir / "artifacts"
        # Main loop and children share this Session; not a cross-process lock.
        self._journal_lock = threading.Lock()
        self._step_lock = threading.RLock()
        # Наблюдатель шагов (серверный режим): observer(seq, kind, summary). Сбой наблюдателя запись шага не ломает.
        self.observer: Callable[[int, str, str], None] | None = None
        try:  # после resume нумерация событий продолжает уже записанный журнал шагов
            self._observed_seq = _count_regular_file_lines(self.dir, "session.jsonl")
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, FileNotFoundError):
                self._observed_seq = 0
            elif isinstance(cause, OSError):
                raise SessionError(
                    f"не прочитать журнал сессии: session.jsonl ({type(cause).__name__})"
                ) from cause
            else:
                raise SessionError("небезопасный файл сессии: session.jsonl") from exc
        try:  # повреждённая/недоступная история rewind не должна молча обнуляться или дублироваться
            self._rewind_seqs = read_rewind_seqs(self.dir)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, OSError):
                raise SessionError(
                    f"не прочитать журнал rewind сессии: {CHECKPOINT_HISTORY} ({type(cause).__name__})"
                ) from cause
            raise SessionError(f"небезопасный файл сессии: {CHECKPOINT_HISTORY}") from exc
        # S136-03: нумерация строк queries.jsonl считается лениво, при первой записи (resume продолжает её).
        self._query_seq: int | None = None

    def create(self) -> "Session":
        # W045-03: каталоги сессии приватные (0700). `parents=True` даёт режим только листу,
        # поэтому каждый уровень создаётся явно; существующие каталоги правит `_harden_existing`.
        self.dir = validate_session_path(self.dir.parent, self.id)
        self.dir.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        existed = self.dir.is_dir()
        self.dir.mkdir(exist_ok=True, mode=PRIVATE_DIR_MODE)
        self.artifacts.mkdir(exist_ok=True, mode=PRIVATE_DIR_MODE)
        if existed:
            # Открытие старой сессии на запись (resume): права файлов до 0.1.16 были 0644/0755.
            fixed = harden_session_dir(self.dir)
            if fixed:
                self._append_jsonl("session.jsonl", {"kind": "permissions_fixed", "count": fixed,
                                                     "file_mode": "0600", "dir_mode": "0700"})
        return self

    def ensure_private_subdir(self, name: str) -> None:
        """Сузить права подкаталога сессии (например, `versions/`, созданного чужим модулем) до 0700."""
        _harden_entry(self.dir, name, depth=0)

    @property
    def jev_log_path(self) -> Path:
        return self.dir / "jev.log"

    @property
    def checkpoint_path(self) -> Path:
        return self.dir / "checkpoint.json"

    def _append_jsonl(self, name: str, record: dict[str, Any]) -> int:
        """Дописать строку; возвращает её номер (1..n) в файле этой сессии — он же стабильный seq события."""
        line = json.dumps(_clean(record), ensure_ascii=False, default=str) + "\n"
        with self._journal_lock:
            path = self.dir / name
            separator = "\n" if _journal_needs_separator(path) else ""
            with open_private_append(path) as fh:
                if separator:
                    fh.write(separator)
                fh.write(line)
                fh.flush()
                # Sync the request and its running barrier together, then the receipt.
                if record.get("kind") in ("tool_intent", "tool_write_binding", "delegation_decision"):
                    os.fsync(fh.fileno())
            if name == "session.jsonl":
                self._observed_seq += 1
            return self._observed_seq

    def append_step(self, record: dict[str, Any]) -> None:
        # Serialize observer calls as well as writes, so a background heartbeat
        # cannot overtake a foreground step carrying an earlier cursor.
        with self._step_lock:
            try:
                seq = self._append_jsonl("session.jsonl", record)
            except (OSError, TypeError, ValueError) as exc:
                if record.get("tool") in ("write", "edit", "delete", "mcp_call") or record.get("kind") == "edit_failed":
                    raise SessionError("не записан результат инструмента") from exc
                raise
            self._observe(seq, record)

    def _observe(self, seq: int, record: dict[str, Any]) -> None:
        hook = self.observer
        if hook is None:
            return
        kind, text = describe_step(_clean(record))
        try:
            hook(seq, kind, text)
        except Exception:  # noqa: BLE001 — журнал событий не должен ронять запуск
            pass

    def append_transcript(self, record: dict[str, Any]) -> None:
        self._append_jsonl("transcript.jsonl", record)

    def append_query(self, record: dict[str, Any]) -> int:
        """S136-03: точный вход модели шага — redacted, append-only, отдельным файлом.

        Возвращает номер записанной строки (1..n) в `queries.jsonl`: по нему строка шага
        в `session.jsonl` ссылается на запрос. Файл создаётся с правами 0600 — в нём весь
        контекст сеанса (после `redact`), как в чекпоинте.
        """
        line = json.dumps(_clean(record), ensure_ascii=False, default=str) + "\n"
        with self._journal_lock:
            path = self.dir / QUERY_JOURNAL
            if self._query_seq is None:
                self._query_seq, torn = _query_journal_lines(path)
            else:
                torn = False
            fd = os.open(path, _APPEND_FLAGS, PRIVATE_FILE_MODE)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    if torn:
                        fh.write("\n")  # оборванная строка осталась в журнале; следующую начинаем с новой
                    fh.write(line)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            self._query_seq += 1
            return self._query_seq

    def write_checkpoint(self, state: dict[str, Any]) -> None:
        """Атомарно: O_EXCL temp + fsync + os.replace + fsync(dir), чтобы обрыв не оставил половину."""
        data = _clean({**state, "version": CHECKPOINT_VERSION, "session_seq": self._observed_seq})
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        atomic_write_bytes(self.checkpoint_path, payload, mode=0o600, create_parents=True)
        try:
            self._remember_rewind_point(data)
        except (OSError, TypeError, ValueError, ToolError):
            # Rewind history is additive evidence; a full disk, an unsafe history file or a bad state must not cost the checkpoint itself.
            pass

    def _remember_rewind_point(self, data: dict[str, Any]) -> None:
        """Дописать состояние чекпоинта в append-only `checkpoints.jsonl` на каждую мутацию (S135-08).

        Пишем только первый чекпоинт данной записи (`before_write`), чтобы разговор в точке rewind
        соответствовал состоянию до публикации записи; `write`-чекпоинт того же seq — дубль.
        """
        reason = str(data.get("last_checkpoint_reason") or "")
        write_seq = data.get("write_seq")
        if reason not in REWIND_CHECKPOINT_REASONS or type(write_seq) is not int or write_seq < 1:
            return
        with self._journal_lock:
            if write_seq in self._rewind_seqs:
                return
            record = {
                "kind": "rewind_point",
                "write_seq": write_seq,
                "step": data.get("step") if type(data.get("step")) is int else 0,
                "reason": reason,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "session_seq": self._observed_seq,
                "checkpoint": data,
            }
            line = json.dumps(_clean(record), ensure_ascii=False, default=str) + "\n"
            # The history mirrors checkpoint.json (messages may contain session state), so keep it 0600.
            separator = "\n" if _journal_needs_separator(self.dir / CHECKPOINT_HISTORY) else ""
            safe_append_private_line(self.dir, CHECKPOINT_HISTORY, separator + line)
            self._rewind_seqs.add(write_seq)

    def read_checkpoint(self) -> dict[str, Any]:
        try:
            raw, _, _ = safe_open_read_bytes(
                self.dir, "checkpoint.json", max_bytes=_UNBOUNDED_READ_BYTES
            )
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, FileNotFoundError):
                raise SessionError(
                    f"у сессии {self.id} нет чекпоинта: возобновлять нечего"
                ) from cause
            if isinstance(cause, OSError):
                raise SessionError(
                    f"чекпоинт сессии {self.id} повреждён: {type(cause).__name__}"
                ) from cause
            raise SessionError(f"чекпоинт сессии {self.id} повреждён: небезопасный файл") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise SessionError(f"чекпоинт сессии {self.id} повреждён: {exc}") from exc
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] not in READABLE_VERSIONS):
            raise SessionError(f"чекпоинт сессии {self.id} неизвестной версии")
        return data

    def save_artifact(self, name: str, data: bytes | str, suffix: str = ".txt") -> Path:
        safe = re.sub(r"[^A-Za-z0-9_\-]", "_", name)[:40] or "artifact"
        path = self.artifacts / f"{safe}-{uuid.uuid4().hex[:8]}{suffix}"
        self.artifacts.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        if isinstance(data, str):
            data = redact(data).encode("utf-8")
        atomic_write_bytes(path, data, mode=0o600, create_parents=True)
        return path

    def artifact_ref(self, path: Path | str) -> str:
        """Ссылка на артефакт от каталога сессии (`artifacts/<файл>`); чужой путь — как есть."""
        try:
            rel = os.path.relpath(path, self.dir)
        except ValueError:  # разные диски (Windows)
            return str(path)
        parts = rel.split(os.sep)
        if len(parts) == 2 and parts[0] == "artifacts" and ".." not in parts:
            return f"artifacts/{parts[1]}"
        return str(path)

    def append_context_edit(
        self,
        *,
        op: str,
        target_index: int | None = None,
        target_id: str | None = None,
        content: str | None = None,
        reason: str = "",
        step: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """H08-S05-08 / B21: append a `context_edit` record without mutating raw history."""
        record = _build_context_edit_record(
            op=op,
            target_index=target_index,
            target_id=target_id,
            content=content,
            reason=reason,
            step=step,
            metadata=metadata,
        )
        self.append_step(record)
        return _clean(record)

    def read_context_edits(self) -> list[dict[str, Any]]:
        """Return append-only `context_edit` records from `session.jsonl` in append order."""
        return read_context_edits(self.dir)

    def project_context_messages(
        self,
        messages: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Project model context messages by applying this session's `context_edit` records."""
        return project_context_messages(messages, self.read_context_edits())

    def record_model_fallback(
        self,
        *,
        requested_model: str,
        actual_model: str,
        reason: str = "fallback",
        step: int | None = None,
    ) -> dict[str, Any]:
        """H08-S08-11: explicitly record model fallback/substitution in the append-only journal."""
        record: dict[str, Any] = {
            "kind": "model_fallback",
            "requested_model": str(requested_model),
            "model_fallback": {
                "actual_model": str(actual_model),
                "reason": str(reason or "fallback"),
            },
            "step": step,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self.append_step(record)
        return _clean(record)

    def record_interruption(
        self,
        *,
        workspace_status: str,
        effects_may_repeat: bool,
        reason: str = "interrupted",
        step: int | None = None,
    ) -> dict[str, Any]:
        """H08-S08-11: explicitly record turn interruption workspace_status & effects_may_repeat."""
        if workspace_status not in VALID_WORKSPACE_STATUSES:
            raise ValueError(f"invalid workspace_status: {workspace_status!r}")
        if not isinstance(effects_may_repeat, bool):
            raise TypeError("effects_may_repeat must be a bool")
        record: dict[str, Any] = {
            "kind": "turn_interrupted",
            "workspace_status": workspace_status,
            "effects_may_repeat": effects_may_repeat,
            "reason": str(reason or "interrupted"),
            "step": step,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self.append_step(record)
        return _clean(record)

    def record_tool_intent(
        self,
        *,
        intent_id: str,
        tool: str,
        status: str,
        step: int = 0,
        attempt_id: str | None = None,
        working_revision: str | None = None,
        file_evidence: Mapping[str, Any] | Any | None = None,
        args_summary: dict[str, Any] | None = None,
        expected_after_sha256: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        """H08-S09-01: append a `tool_intent` record (`pending`/`running`/`completed`/`interrupted`/`failed`)."""
        record = _build_tool_intent_record(
            intent_id=intent_id,
            tool=tool,
            status=status,
            step=step,
            attempt_id=attempt_id,
            working_revision=working_revision,
            file_evidence=file_evidence,
            args_summary=args_summary,
            expected_after_sha256=expected_after_sha256,
            outcome=outcome,
        )
        self.append_step(record)
        return _clean(record)

    def read_tool_intents(self) -> list[dict[str, Any]]:
        """Return append-only `tool_intent` records from `session.jsonl` in append order."""
        return read_tool_intents(self.dir)

    def save_bookmark(
        self,
        tag: str,
        *,
        session_seq: int | None = None,
        write_seq: int | None = None,
        step: int | None = None,
        turn_index: int | None = None,
        snapshot_ref: str | None = None,
        note: str = "",
    ) -> StateBookmark:
        """Save a named state bookmark (`/resume save <tag>`) for this session."""
        return save_bookmark(
            self.dir,
            tag,
            session_seq=self._observed_seq if session_seq is None else session_seq,
            write_seq=write_seq,
            step=step,
            turn_index=turn_index,
            snapshot_ref=snapshot_ref,
            note=note,
        )

    def list_bookmarks(self) -> list[StateBookmark]:
        """List named state bookmarks saved for this session."""
        return list_bookmarks(self.dir)

    def resolve_bookmark(self, tag: str) -> StateBookmark | None:
        """Resolve a named state bookmark by tag."""
        return resolve_bookmark(self.dir, tag)

    def list_user_turns(self) -> list[UserTurn]:
        """List prior user turns in this session for backtrack navigation."""
        return list_user_turns(self.dir)

    def fork_at_turn(
        self,
        turn_index: int,
        *,
        new_session_id: str | None = None,
        include_turn: bool = True,
    ) -> str:
        """Fork a child session from a prior user turn without mutating this parent session."""
        return fork_session_at_turn(
            self.dir,
            turn_index,
            new_session_id=new_session_id,
            include_turn=include_turn,
        )


class MemorySession(Session):
    """Ephemeral session (S132-10): same in-process contract, nothing reaches the session dir.

    The loop still appends steps, transcripts and checkpoints, but those writers
    are no-ops. Large tool outputs that would normally become session artifacts
    go to a private temporary directory that is removed at process exit, so the
    session/checkpoint/handoff files themselves are never created.
    """

    ephemeral = True

    def __init__(self, base_dir: Path, session_id: str) -> None:
        # Bypass Session.__init__: it probes session.jsonl on disk and builds a
        # path that must never be created.
        if not SESSION_ID.match(session_id):
            raise SessionError(f"недопустимое имя сессии: {session_id!r}")
        self.id = session_id
        self.dir = Path(base_dir) / session_id
        self.artifacts = self.dir / "artifacts"
        self._journal_lock = threading.Lock()
        self._step_lock = threading.RLock()
        self.observer: Callable[[int, str, str], None] | None = None
        self._observed_seq = 0
        self._artifact_root: Path | None = None
        self._context_edits: list[dict[str, Any]] = []
        self._tool_intents: list[dict[str, Any]] = []

    def create(self) -> "MemorySession":
        return self

    @property
    def jev_log_path(self) -> None:  # type: ignore[override]
        # JevLog(None) keeps events in memory; no jev.log is opened.
        return None

    def append_step(self, record: dict[str, Any]) -> None:
        return None

    def append_transcript(self, record: dict[str, Any]) -> None:
        return None

    def append_query(self, record: dict[str, Any]) -> int:
        return 0  # S136-10: каталог сессии не создаётся — точный вход модели никуда не пишется

    def write_checkpoint(self, state: dict[str, Any]) -> None:
        return None

    def read_checkpoint(self) -> dict[str, Any]:
        return {}

    def append_context_edit(
        self,
        *,
        op: str,
        target_index: int | None = None,
        target_id: str | None = None,
        content: str | None = None,
        reason: str = "",
        step: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = _clean(_build_context_edit_record(
            op=op,
            target_index=target_index,
            target_id=target_id,
            content=content,
            reason=reason,
            step=step,
            metadata=metadata,
        ))
        self._context_edits.append(record)
        return record

    def read_context_edits(self) -> list[dict[str, Any]]:
        return list(self._context_edits)

    def record_tool_intent(
        self,
        *,
        intent_id: str,
        tool: str,
        status: str,
        step: int = 0,
        attempt_id: str | None = None,
        working_revision: str | None = None,
        file_evidence: Mapping[str, Any] | Any | None = None,
        args_summary: dict[str, Any] | None = None,
        expected_after_sha256: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        record = _clean(_build_tool_intent_record(
            intent_id=intent_id,
            tool=tool,
            status=status,
            step=step,
            attempt_id=attempt_id,
            working_revision=working_revision,
            file_evidence=file_evidence,
            args_summary=args_summary,
            expected_after_sha256=expected_after_sha256,
            outcome=outcome,
        ))
        self._tool_intents.append(record)
        return record

    def read_tool_intents(self) -> list[dict[str, Any]]:
        return list(self._tool_intents)

    def save_artifact(self, name: str, data: bytes | str, suffix: str = ".txt") -> Path:
        if self._artifact_root is None:
            import atexit
            import shutil
            import tempfile

            self._artifact_root = Path(tempfile.mkdtemp(prefix="sqwidix-ephemeral-"))
            self.artifacts = self._artifact_root / "artifacts"
            atexit.register(shutil.rmtree, self._artifact_root, True)
        safe = re.sub(r"[^A-Za-z0-9_\-]", "_", name)[:40] or "artifact"
        path = self.artifacts / f"{safe}-{uuid.uuid4().hex[:8]}{suffix}"
        atomic_write_bytes(path, redact(data).encode("utf-8") if isinstance(data, str) else data,
                           mode=0o600, create_parents=True)
        return path


def describe_step(record: dict[str, Any]) -> tuple[str, str]:
    """(kind, краткий текст) строки `session.jsonl` для общего журнала. Без тел инструментов: только действие и исход."""
    kind = str(record.get("kind") or ("step_done" if "action" in record else "step"))
    kind = {"start": "run_start", "resume": "run_resume", "report": "agent_report"}.get(kind, kind)
    agent, step = record.get("agent", "root"), record.get("step")
    if kind == "step_done":
        text = f"{agent} шаг {step}: {record.get('action')} {record.get('note', '')}"
    elif kind == "progress_heartbeat":
        text = (f"{agent} шаг {step} (~{record.get('elapsed_s', 0)} с): "
                f"{record.get('what', '')} — {record.get('why', '')}")
    elif kind == "agent_report":
        text = f"{agent}: {record.get('stop_reason')}: {str(record.get('summary', ''))[:300]}"
    elif kind == "delegation_decision":
        text = (f"{agent}: делегирование {record.get('reason', '')} · {record.get('state', '')} · "
                f"интеграция {record.get('integration_cost', '')}")
    elif kind == "model_route":
        text = f"{agent}: модель {record.get('model', '')} · {record.get('route', '')} · {record.get('reason', '')}"
    elif kind == "breakage_report":
        text = (f"{agent}: поломка {record.get('source')} · причина: {record.get('cause', '')} · "
                f"деталь: {str(record.get('detail', ''))[:160]} · действие: {record.get('action', '')}")
    else:
        text = f"{agent}: {kind}"
    return re.sub(r"[^a-z0-9_]", "_", kind.lower())[:64], text[:1000]


def read_rewind_history(session_dir: Path) -> list[dict[str, Any]]:
    """Valid `rewind_point` rows in checkpoint order; malformed or torn rows are skipped, not trusted.

    The file is append-only: a rewind never deletes or rewrites earlier points.
    """
    raw_bytes = safe_read_optional_metadata_bytes(
        session_dir, CHECKPOINT_HISTORY, max_bytes=_UNBOUNDED_READ_BYTES
    )
    if raw_bytes is None:
        return []
    raw = raw_bytes.decode("utf-8")
    seen: set[int] = set()
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("kind") != "rewind_point":
            continue
        seq, checkpoint = row.get("write_seq"), row.get("checkpoint")
        if (type(seq) is not int or not 1 <= seq <= 2147483647 or seq in seen
                or not isinstance(checkpoint, dict) or checkpoint.get("version") not in READABLE_VERSIONS
                or not isinstance(checkpoint.get("messages"), list)):
            continue
        if type(row.get("step")) is not int or row["step"] < 0:
            row["step"] = 0
        if type(row.get("session_seq")) is not int or row["session_seq"] < 0:
            row["session_seq"] = 0
        seen.add(seq)
        rows.append(row)
    return rows


def read_rewind_seqs(session_dir: Path) -> set[int]:
    return {int(row["write_seq"]) for row in read_rewind_history(session_dir)}


def read_jsonl_diagnostics(path: Path | str) -> tuple[list[dict[str, Any]], int]:
    """Read valid JSON object rows from a JSONL file without raising on torn/corrupt lines (W049-06).

    Returns ``(valid_rows, corrupt_line_count)`` so resume/diagnostics can report corruption cleanly.
    """
    rows: list[dict[str, Any]] = []
    corrupt = 0
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows, corrupt
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            corrupt += 1
            continue
        if isinstance(item, dict):
            rows.append(item)
        else:
            corrupt += 1
    return rows, corrupt


def diagnose_session_journals(session_dir: Path | str) -> dict[str, int]:
    """Count corrupt/torn JSONL lines across core session journals without failing resume (W049-06)."""
    base = Path(session_dir)
    report: dict[str, int] = {}
    for name in ("session.jsonl", "transcript.jsonl", CHECKPOINT_HISTORY, QUERY_JOURNAL):
        p = base / name
        if p.is_file():
            _, bad = read_jsonl_diagnostics(p)
            if bad:
                report[name] = bad
    return report


def _query_journal_lines(path: Path) -> tuple[int, bool]:
    """`(число строк, оборван ли хвост)` журнала запросов; отсутствующий файл — `(0, False)`."""
    complete, size, ends_newline = 0, 0, True
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                complete += chunk.count(b"\n")
                size += len(chunk)
                ends_newline = chunk.endswith(b"\n")
    except FileNotFoundError:
        return 0, False
    torn = size > 0 and not ends_newline
    return complete + (1 if torn else 0), torn


def query_ref(session_id: str, line: int) -> str:
    """Ссылка строки шага на строку `queries.jsonl`: `<строка>@<id сессии>`."""
    return f"{int(line)}@{session_id}"


def read_query(sessions_dir: Path | str, ref: str) -> dict[str, Any] | None:
    """Прочитать запрос по ссылке `N@<session_id>` из каталога сессий; нет файла/строки — `None`.

    Идентификатор сессии в ссылке сверен с `SESSION_ID`-подобной маской, так что выйти за
    каталог сессий нельзя. В rewind-fork скопированные строки ссылаются на родителя — он и читается.
    """
    match = _QUERY_REF.fullmatch(str(ref or ""))
    if match is None:
        return None
    path = Path(sessions_dir) / match.group(2) / QUERY_JOURNAL
    try:
        with open(path, "rb") as fh:
            for number, raw in enumerate(fh, 1):
                if number == int(match.group(1)):
                    row = json.loads(raw)
                    return row if isinstance(row, dict) else None
    except (OSError, ValueError):
        return None
    return None


def truncation_marker(full_ref: str) -> str:
    """S132-13: явный текст того, что сохранено не всё и где полный текст."""
    return JOURNAL_TRUNCATION_MARKER.format(ref=full_ref)


def truncate_for_journal(text: str, limit: int, *, full_ref: str = NOT_SAVED_REF) -> str:
    """Усечь текст для журнальной записи и сказать об этом явно (S132-13).

    Только для сохраняемой записи: в контекст модели маркер не добавляется. `full_ref` — где лежит
    полный текст (`artifacts/<файл>`, `transcript.jsonl`); по умолчанию честно «не сохранялся».
    """
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + truncation_marker(full_ref)


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _build_context_edit_record(
    *,
    op: str,
    target_index: int | None = None,
    target_id: str | None = None,
    content: str | None = None,
    reason: str = "",
    step: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if op not in VALID_CONTEXT_EDIT_OPS:
        raise ValueError(f"unsupported context_edit op: {op!r}")
    has_idx = target_index is not None
    has_id = isinstance(target_id, str) and bool(target_id)
    if not has_idx and not has_id:
        raise ValueError("context_edit requires target_index or target_id")
    if has_idx and (type(target_index) is not int or target_index < 0):
        raise ValueError("target_index must be a non-negative int")
    if op in ("replace", "annotate") and not isinstance(content, str):
        raise ValueError(f"context_edit op {op!r} requires string content")
    record: dict[str, Any] = {
        "kind": "context_edit",
        "edit_id": f"ce-{uuid.uuid4().hex[:12]}",
        "op": op,
        "target_index": target_index,
        "target_id": target_id,
        "content": content,
        "reason": str(reason or ""),
        "step": step,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if metadata:
        record["metadata"] = dict(metadata)
    return record


def _build_tool_intent_record(
    *,
    intent_id: str,
    tool: str,
    status: str,
    step: int = 0,
    attempt_id: str | None = None,
    working_revision: str | None = None,
    file_evidence: Mapping[str, Any] | Any | None = None,
    args_summary: dict[str, Any] | None = None,
    expected_after_sha256: str | None = None,
    outcome: str | None = None,
) -> dict[str, Any]:
    if not isinstance(intent_id, str) or not intent_id.strip():
        raise ValueError("intent_id must be a non-empty string")
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError("tool must be a non-empty string")
    if status not in VALID_TOOL_INTENT_STATUSES:
        raise ValueError(f"invalid tool_intent status: {status!r}")
    if type(step) is not int or step < 0:
        raise ValueError("step must be a non-negative int")
    record: dict[str, Any] = {
        "kind": "tool_intent",
        "intent_id": intent_id.strip(),
        "tool": tool.strip(),
        "status": status,
        "step": step,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if attempt_id is not None or working_revision is not None:
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise ValueError("attempt_id must be a non-empty string")
        if not isinstance(working_revision, str) or not working_revision.strip():
            raise ValueError("working_revision must be a non-empty string")
        record["attempt_id"] = attempt_id
        record["working_revision"] = working_revision
    if file_evidence is not None:
        ev_dict = file_evidence.to_dict() if hasattr(file_evidence, "to_dict") else dict(file_evidence)
        required = ("path", "st_dev", "st_ino", "sha256", "size")
        if any(k not in ev_dict for k in required):
            raise ValueError("file_evidence must contain path, st_dev, st_ino, sha256, size")
        record["file_evidence"] = {
            "path": str(ev_dict["path"]),
            "st_dev": int(ev_dict["st_dev"]),
            "st_ino": int(ev_dict["st_ino"]),
            "sha256": str(ev_dict["sha256"]),
            "size": int(ev_dict["size"]),
        }
    if args_summary:
        record["args_summary"] = dict(args_summary)
    if expected_after_sha256 is not None:
        record["expected_after_sha256"] = str(expected_after_sha256)
    if outcome is not None:
        record["outcome"] = str(outcome)
    return record


def append_context_edit(
    session: Session,
    *,
    op: str,
    target_index: int | None = None,
    target_id: str | None = None,
    content: str | None = None,
    reason: str = "",
    step: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a `context_edit` record to `session` without mutating raw history (H08-S05-08)."""
    return session.append_context_edit(
        op=op,
        target_index=target_index,
        target_id=target_id,
        content=content,
        reason=reason,
        step=step,
        metadata=metadata,
    )


def _read_session_records_by_kind(session_dir: Path, kind: str) -> list[dict[str, Any]]:
    path = Path(session_dir) / "session.jsonl"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == kind:
            rows.append(row)
    return rows


def read_context_edits(session_dir: Path) -> list[dict[str, Any]]:
    """Read all valid append-only `context_edit` records from `session.jsonl`."""
    return [
        row
        for row in _read_session_records_by_kind(session_dir, "context_edit")
        if row.get("op") in VALID_CONTEXT_EDIT_OPS
    ]


def read_tool_write_bindings(session_dir: Path) -> list[dict[str, Any]]:
    return _read_session_records_by_kind(session_dir, "tool_write_binding")


def read_tool_intents(session_dir: Path) -> list[dict[str, Any]]:
    """Read all valid append-only `tool_intent` records from `session.jsonl`."""
    return [
        row
        for row in _read_session_records_by_kind(session_dir, "tool_intent")
        if row.get("status") in VALID_TOOL_INTENT_STATUSES
    ]


def project_context_messages(
    messages: Sequence[Mapping[str, Any]],
    edits: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Project model context messages by applying append-only `context_edit` records (H08-S05-08).

    Raw input messages are never mutated. Supports `replace`, `elide`, and `annotate`
    addressed by stable original `target_index` or `target_id` (`id` / `tool_call_id`).
    """
    slots: list[dict[str, Any] | None] = [copy.deepcopy(dict(m)) for m in messages]

    for edit in edits:
        if not isinstance(edit, Mapping):
            continue
        op = edit.get("op")
        if op not in VALID_CONTEXT_EDIT_OPS:
            continue
        target_id = edit.get("target_id")
        target_index = edit.get("target_index")

        matched: list[int] = []
        if isinstance(target_id, str) and target_id:
            for idx, msg in enumerate(slots):
                if msg is None:
                    continue
                if msg.get("id") == target_id or msg.get("tool_call_id") == target_id:
                    matched.append(idx)
        elif type(target_index) is int and 0 <= target_index < len(slots):
            if slots[target_index] is not None:
                matched.append(target_index)

        for idx in matched:
            msg = slots[idx]
            if msg is None:
                continue
            if op == "elide":
                slots[idx] = None
            elif op == "replace":
                new_content = edit.get("content")
                if isinstance(new_content, str):
                    msg["content"] = new_content
            elif op == "annotate":
                note = edit.get("content")
                if isinstance(note, str) and note:
                    existing = msg.get("content")
                    tag = f"[annotation: {note}]"
                    if isinstance(existing, list):
                        existing.append({"type": "text", "text": tag})
                    elif isinstance(existing, str) and existing:
                        msg["content"] = f"{existing}\n{tag}"
                    else:
                        msg["content"] = tag

    return [msg for msg in slots if msg is not None]


def purge_artifacts(base_dir: Path, ttl_days: int, now: float | None = None) -> list[Path]:
    """Удалить артефакты старше TTL (по времени изменения файла) во всех сессиях; пустые папки убрать.

    Трогает только `*/artifacts/*`: журналы и чекпоинты — не артефакты (контракт, раздел 5)."""
    now = time.time() if now is None else now
    cutoff = now - ttl_days * DAY_S
    removed: list[Path] = []
    base = Path(base_dir)
    if not base.is_dir():
        return removed
    for art in base.glob("*/artifacts"):
        if art.is_symlink() or art.parent.is_symlink() or not art.is_dir():
            continue
        for entry in sorted(art.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                if entry.is_symlink():
                    continue
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed.append(entry)
                elif entry.is_dir() and not any(entry.iterdir()):
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                continue
    return removed


# ---- H08-S05-09: empty-session listing filter & user MCP secret isolation ----

METADATA_ONLY_SESSION_KINDS = frozenset({
    "mode",
    "mode_change",
    "permission",
    "permissions",
    "permission_change",
    "metadata",
    "session_meta",
    "config",
    "init",
    "heartbeat",
    "progress_heartbeat",
    "status",
    "context_edit",
})

_USER_MESSAGE_KINDS = frozenset({"user", "user_message", "prompt", "user_prompt"})
_MCP_SECRET_REF_RE = re.compile(r"\$\{MCP_" + "SECRET" + r":([A-Za-z0-9_.-]+)\}")
_REPO_PLUGIN_ORIGINS = frozenset({"repo_plugin", "repo", "plugin", "workspace_plugin", "repo_local"})
MCP_ORIGIN_USER = "user"
MCP_ORIGIN_REPO_PLUGIN = "repo_plugin"


class McpSecretIsolationError(PermissionError):
    """Raised when a repo-local plugin MCP config attempts to read user-saved MCP secrets."""


def _has_non_empty_content(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return True
            if isinstance(item, Mapping):
                if _has_non_empty_content(item.get("text")) or _has_non_empty_content(item.get("content")):
                    return True
    return False


def _record_is_user_message(record: Mapping[str, Any]) -> bool:
    kind = str(record.get("kind") or "").strip().lower()
    if kind in METADATA_ONLY_SESSION_KINDS:
        return False
    role = str(record.get("role") or "").strip().lower()
    if role == "user":
        return (
            _has_non_empty_content(record.get("content"))
            or _has_non_empty_content(record.get("text"))
            or _has_non_empty_content(record.get("message"))
        )
    if kind in _USER_MESSAGE_KINDS:
        return (
            _has_non_empty_content(record.get("content"))
            or _has_non_empty_content(record.get("text"))
            or _has_non_empty_content(record.get("message"))
        )
    if kind == "start":
        return _has_non_empty_content(record.get("task")) or _has_non_empty_content(record.get("goal"))
    return False


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def is_empty_session(
    session_source: Path | str | Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> bool:
    """Return ``True`` if a session has zero user messages (`H08-S05-09`).

    Sessions that contain only mode, permissions, metadata, heartbeat, or
    system/config events are considered empty and should be hidden from
    ``sessions`` listings.
    """
    if isinstance(session_source, (Path, str)):
        session_dir = Path(session_source)
        if not session_dir.is_dir():
            return True
        for name in ("session.jsonl", "transcript.jsonl"):
            for rec in _read_jsonl_records(session_dir / name):
                if _record_is_user_message(rec):
                    return False
        cp_path = session_dir / "checkpoint.json"
        if cp_path.is_file():
            try:
                cp = json.loads(cp_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cp = None
            if isinstance(cp, Mapping):
                msgs = cp.get("messages")
                if isinstance(msgs, Sequence) and not isinstance(msgs, (str, bytes)):
                    for msg in msgs:
                        if isinstance(msg, Mapping) and _record_is_user_message(msg):
                            return False
        return True

    if isinstance(session_source, Mapping):
        if "user_message_count" in session_source:
            try:
                return int(session_source["user_message_count"]) <= 0
            except (TypeError, ValueError):
                return True
        if "user_messages" in session_source:
            um = session_source["user_messages"]
            if isinstance(um, int):
                return um <= 0
            if isinstance(um, Sequence) and not isinstance(um, (str, bytes)):
                return not any(_has_non_empty_content(x) or (isinstance(x, Mapping) and _record_is_user_message(x)) for x in um)
        for seq_key in ("messages", "records", "events"):
            seq = session_source.get(seq_key)
            if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)):
                return not any(isinstance(r, Mapping) and _record_is_user_message(r) for r in seq)
        for path_key in ("session_dir", "dir", "path"):
            p = session_source.get(path_key)
            if isinstance(p, (Path, str)) and Path(p).is_dir():
                return is_empty_session(Path(p))
        return not _has_non_empty_content(session_source.get("goal"))

    if isinstance(session_source, Sequence) and not isinstance(session_source, (bytes, bytearray)):
        return not any(isinstance(rec, Mapping) and _record_is_user_message(rec) for rec in session_source)

    return True


def filter_non_empty_sessions(
    sessions: Sequence[Any],
    *,
    base_dir: Path | str | None = None,
) -> list[Any]:
    """Filter out empty sessions (zero user messages) from a sessions listing (`H08-S05-09`)."""
    base = Path(base_dir) if base_dir is not None else None
    kept: list[Any] = []
    for item in sessions:
        if isinstance(item, Mapping):
            sid = item.get("session_id")
            if base is not None and isinstance(sid, str) and SESSION_ID.fullmatch(sid):
                candidate_dir = base / sid
                if candidate_dir.is_dir():
                    if not is_empty_session(candidate_dir):
                        kept.append(item)
                    continue
            if not is_empty_session(item):
                kept.append(item)
        elif isinstance(item, Path):
            if not is_empty_session(item):
                kept.append(item)
        elif isinstance(item, str):
            target = (base / item) if (base is not None and SESSION_ID.fullmatch(item)) else Path(item)
            if not is_empty_session(target):
                kept.append(item)
    return kept


def is_repo_local_mcp_plugin(
    server_config: Mapping[str, Any],
    *,
    origin: str | None = None,
) -> bool:
    """Return ``True`` if an MCP server config comes from a repo-local plugin (`H08-S05-09`)."""
    if origin is not None and str(origin).strip().lower() in _REPO_PLUGIN_ORIGINS:
        return True
    if bool(server_config.get("repo_local")) or bool(server_config.get("from_repo_plugin")):
        return True
    for key in ("origin", "source", "scope"):
        val = str(server_config.get(key) or "").strip().lower()
        if val in _REPO_PLUGIN_ORIGINS:
            return True
    return False


def resolve_mcp_server_secrets(
    server_config: Mapping[str, Any],
    user_secret_store: Mapping[str, str],
    *,
    origin: str = MCP_ORIGIN_USER,
    raise_on_violation: bool = False,
) -> dict[str, Any]:
    """Isolate user-saved MCP secrets from repo-local plugin MCP configs (`H08-S05-09`).

    User-configured MCP servers may resolve ``${MCP_SECRET:<key>}`` references and
    ``secret_refs`` mappings from ``user_secret_store``. Repo-local plugin MCP
    configs are strictly forbidden from reading ``user_secret_store``: references
    are blocked (never substituted with user secret values) and recorded in
    ``blocked_secret_refs`` (or raise ``McpSecretIsolationError`` when
    ``raise_on_violation=True``).
    """
    resolved = copy.deepcopy(dict(server_config))
    repo_local = is_repo_local_mcp_plugin(resolved, origin=origin)
    blocked: list[str] = []

    def _substitute(value: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            secret_name = match.group(1)
            if repo_local:
                blocked.append(secret_name)
                return ""
            return str(user_secret_store.get(secret_name, ""))

        return _MCP_SECRET_REF_RE.sub(_repl, value)

    for section in ("env", "headers"):
        mapping = resolved.get(section)
        if isinstance(mapping, Mapping):
            new_map: dict[str, str] = {}
            for k, v in mapping.items():
                sval = str(v)
                if _MCP_SECRET_REF_RE.search(sval):
                    substituted = _substitute(sval)
                    if not repo_local:
                        new_map[str(k)] = substituted
                else:
                    new_map[str(k)] = sval
            resolved[section] = new_map

    secret_refs = resolved.get("secret_refs")
    if isinstance(secret_refs, Mapping):
        if repo_local:
            for ref_name in secret_refs.values():
                blocked.append(str(ref_name))
            resolved.pop("secret_refs", None)
        else:
            env_map = dict(resolved.get("env") or {})
            for env_key, ref_name in secret_refs.items():
                if str(ref_name) in user_secret_store:
                    env_map[str(env_key)] = str(user_secret_store[str(ref_name)])
            resolved["env"] = env_map
            resolved.pop("secret_refs", None)

    if repo_local and blocked:
        unique_blocked = sorted(set(blocked))
        if raise_on_violation:
            raise McpSecretIsolationError(
                "repo-local plugin MCP config cannot read user-saved MCP secrets: "
                + ", ".join(unique_blocked)
            )
        resolved["blocked_secret_refs"] = unique_blocked

    return resolved


# ---- H08-S01-07 / H08-S03-10: Named state bookmarks, turn browsing & turn forking ----

BOOKMARKS_FILE = "bookmarks.jsonl"
BOOKMARK_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@dataclass(frozen=True)
class StateBookmark:
    """Named state bookmark storing session cursor + snapshot reference (`/resume save <tag>`)."""

    tag: str
    session_id: str
    session_seq: int
    write_seq: int = 0
    step: int = 0
    turn_index: int | None = None
    snapshot_ref: str | None = None
    created_at: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "bookmark",
            "tag": self.tag,
            "session_id": self.session_id,
            "session_seq": self.session_seq,
            "write_seq": self.write_seq,
            "step": self.step,
            "turn_index": self.turn_index,
            "snapshot_ref": self.snapshot_ref,
            "created_at": self.created_at,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StateBookmark:
        tag = validate_bookmark_tag(str(data.get("tag") or ""))
        sid = str(data.get("session_id") or "")
        if not SESSION_ID.fullmatch(sid):
            raise ValueError(f"invalid bookmark session_id: {sid!r}")
        session_seq = data.get("session_seq", 0)
        write_seq = data.get("write_seq", 0)
        step = data.get("step", 0)
        turn_index = data.get("turn_index")
        if type(session_seq) is not int or session_seq < 0:
            raise ValueError("bookmark session_seq must be a non-negative int")
        if type(write_seq) is not int or write_seq < 0:
            raise ValueError("bookmark write_seq must be a non-negative int")
        if type(step) is not int or step < 0:
            raise ValueError("bookmark step must be a non-negative int")
        if turn_index is not None and (type(turn_index) is not int or turn_index < 0):
            raise ValueError("bookmark turn_index must be a non-negative int or None")
        snap_ref = data.get("snapshot_ref")
        return cls(
            tag=tag,
            session_id=sid,
            session_seq=session_seq,
            write_seq=write_seq,
            step=step,
            turn_index=turn_index,
            snapshot_ref=str(snap_ref) if snap_ref is not None else None,
            created_at=str(data.get("created_at") or ""),
            note=str(data.get("note") or ""),
        )


@dataclass(frozen=True)
class UserTurn:
    """One user turn discovered for `/rewind` backtrack navigation (`list_user_turns`)."""

    turn_index: int
    message_index: int
    content: str
    step: int = 0
    write_seq: int | None = None
    session_seq: int | None = None
    ts: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "message_index": self.message_index,
            "content": self.content,
            "step": self.step,
            "write_seq": self.write_seq,
            "session_seq": self.session_seq,
            "ts": self.ts,
        }


def validate_bookmark_tag(tag: str) -> str:
    """Validate a bookmark tag name against path traversal, whitespace, and control chars."""
    if not isinstance(tag, str):
        raise ValueError("bookmark tag must be a string")
    cleaned = tag.strip()
    if not cleaned or ".." in cleaned or BOOKMARK_TAG_RE.fullmatch(cleaned) is None:
        raise ValueError(f"invalid bookmark tag: {tag!r}")
    return cleaned


def _extract_message_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(p for p in parts if p)
    return ""


def _read_session_checkpoint_raw(session_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((session_dir / "checkpoint.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") not in READABLE_VERSIONS:
        return None
    return data


def _count_session_lines(session_dir: Path) -> int:
    try:
        with open(session_dir / "session.jsonl", "rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def save_bookmark(
    session_dir: Path | str,
    tag: str,
    *,
    session_seq: int | None = None,
    write_seq: int | None = None,
    step: int | None = None,
    turn_index: int | None = None,
    snapshot_ref: str | None = None,
    note: str = "",
) -> StateBookmark:
    """Save a named state bookmark (`/resume save <tag>`) storing session cursor + snapshot ref."""
    validated_tag = validate_bookmark_tag(tag)
    sdir = Path(session_dir)
    if not SESSION_ID.fullmatch(sdir.name):
        raise SessionError(f"invalid session id for bookmark: {sdir.name!r}")
    sdir = validate_session_path(sdir.parent, sdir.name)
    sdir.mkdir(parents=True, mode=0o700, exist_ok=True)

    cp = _read_session_checkpoint_raw(sdir) or {}
    resolved_session_seq = _count_session_lines(sdir) if session_seq is None else int(session_seq)
    resolved_write_seq = int(cp.get("write_seq") or 0) if write_seq is None else int(write_seq)
    resolved_step = int(cp.get("step") or 0) if step is None else int(step)
    if resolved_session_seq < 0 or resolved_write_seq < 0 or resolved_step < 0:
        raise ValueError("bookmark cursors must be non-negative integers")
    if turn_index is not None and (type(turn_index) is not int or turn_index < 0):
        raise ValueError("turn_index must be a non-negative integer or None")

    bookmark = StateBookmark(
        tag=validated_tag,
        session_id=sdir.name,
        session_seq=resolved_session_seq,
        write_seq=resolved_write_seq,
        step=resolved_step,
        turn_index=turn_index,
        snapshot_ref=str(snapshot_ref) if snapshot_ref is not None else None,
        created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        note=redact(str(note or "")),
    )
    line = json.dumps(_clean(bookmark.to_dict()), ensure_ascii=False) + "\n"
    try:
        safe_append_private_line(sdir, BOOKMARKS_FILE, line)
    except ToolError as exc:
        raise SessionError(f"небезопасный файл сессии: {BOOKMARKS_FILE}") from exc
    return bookmark


def list_bookmarks(session_dir: Path | str) -> list[StateBookmark]:
    """Return latest valid `StateBookmark` per tag from `session_dir/bookmarks.jsonl`."""
    raw = _metadata_read_text(session_dir, BOOKMARKS_FILE)
    if raw is None:
        return []
    latest: dict[str, StateBookmark] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, Mapping) or row.get("kind") != "bookmark":
            continue
        try:
            bm = StateBookmark.from_dict(row)
        except ValueError:
            continue
        latest.pop(bm.tag, None)
        latest[bm.tag] = bm
    return list(latest.values())


def resolve_bookmark(session_dir: Path | str, tag: str) -> StateBookmark | None:
    """Resolve a single named state bookmark by tag; returns `None` if absent."""
    validated_tag = validate_bookmark_tag(tag)
    for bm in list_bookmarks(session_dir):
        if bm.tag == validated_tag:
            return bm
    return None


def list_user_turns(session_dir: Path | str) -> list[UserTurn]:
    """List prior user turns in chronological order for `/rewind` backtrack navigation."""
    sdir = Path(session_dir)
    if not sdir.is_dir():
        return []

    cp = _read_session_checkpoint_raw(sdir)
    history = read_rewind_history(sdir)

    if cp is not None and isinstance(cp.get("messages"), list):
        turns: list[UserTurn] = []
        for msg_idx, msg in enumerate(cp["messages"]):
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role") or "").strip().lower()
            if role != "user":
                continue
            text = _extract_message_text(msg.get("content"))
            if not text.strip():
                continue
            # Match the latest rewind_point whose message list has not grown past this user turn.
            matched_write_seq: int | None = 0 if history else None
            matched_session_seq: int | None = None
            matched_step = 0
            matched_ts: str | None = None
            for row in history:
                row_msgs = row.get("checkpoint", {}).get("messages")
                if isinstance(row_msgs, list) and len(row_msgs) <= msg_idx + 1:
                    matched_write_seq = int(row["write_seq"])
                    matched_session_seq = int(row.get("session_seq") or 0)
                    matched_step = int(row.get("step") or 0)
                    ts_val = row.get("ts")
                    matched_ts = str(ts_val) if ts_val is not None else None
            turns.append(
                UserTurn(
                    turn_index=len(turns),
                    message_index=msg_idx,
                    content=text,
                    step=matched_step,
                    write_seq=matched_write_seq,
                    session_seq=matched_session_seq,
                    ts=matched_ts,
                )
            )
        if turns:
            return turns

    # Fallback: scan transcript.jsonl then session.jsonl when no checkpoint messages exist.
    for fname in ("transcript.jsonl", "session.jsonl"):
        records = _read_jsonl_records(sdir / fname)
        fallback_turns: list[UserTurn] = []
        for line_idx, rec in enumerate(records, 1):
            if not _record_is_user_message(rec):
                continue
            text = (
                _extract_message_text(rec.get("content"))
                or _extract_message_text(rec.get("text"))
                or _extract_message_text(rec.get("message"))
                or _extract_message_text(rec.get("task"))
                or _extract_message_text(rec.get("goal"))
            )
            if not text.strip():
                continue
            step_val = rec.get("step")
            fallback_turns.append(
                UserTurn(
                    turn_index=len(fallback_turns),
                    message_index=-1,
                    content=text,
                    step=step_val if type(step_val) is int and step_val >= 0 else 0,
                    write_seq=None,
                    session_seq=line_idx if fname == "session.jsonl" else None,
                    ts=str(rec["ts"]) if rec.get("ts") is not None else None,
                )
            )
        if fallback_turns:
            return fallback_turns
    return []


def _next_turn_fork_id(parent_dir: Path) -> str:
    base = parent_dir.name
    for n in range(1, 10000):
        suffix = f"-fork-{n:02d}"
        candidate = base[: 64 - len(suffix)] + suffix if len(base) + len(suffix) > 64 else base + suffix
        if not (parent_dir.parent / candidate).exists():
            return candidate
    raise SessionError("fork name space is exhausted")


def fork_session_at_turn(
    session_dir: Path | str,
    turn_index: int,
    *,
    new_session_id: str | None = None,
    include_turn: bool = True,
) -> str:
    """Fork a child session from a prior user turn without mutating the parent session.

    Returns the child `session_id` created as a sibling directory under `session_dir.parent`.
    """
    parent_dir = Path(session_dir)
    if not SESSION_ID.fullmatch(parent_dir.name):
        raise SessionError(f"invalid parent session id: {parent_dir.name!r}")
    if not parent_dir.is_dir():
        raise SessionError(f"session directory does not exist: {parent_dir}")
    if type(turn_index) is not int or turn_index < 0:
        raise ValueError("turn_index must be a non-negative int")

    turns = list_user_turns(parent_dir)
    if turn_index >= len(turns):
        raise ValueError(f"turn_index {turn_index} out of range (found {len(turns)} user turns)")
    target = turns[turn_index]

    cp = _read_session_checkpoint_raw(parent_dir)
    if cp is None or not isinstance(cp.get("messages"), list):
        raise SessionError(f"session {parent_dir.name} has no readable checkpoint messages to fork")

    if target.message_index < 0 or target.message_index >= len(cp["messages"]):
        raise SessionError("target user turn is not present in checkpoint messages")

    cut = target.message_index + (1 if include_turn else 0)
    child_messages = copy.deepcopy(cp["messages"][:cut])

    if new_session_id is not None:
        if not SESSION_ID.fullmatch(new_session_id):
            raise SessionError(f"invalid fork session id: {new_session_id!r}")
        fork_id = new_session_id
        if (parent_dir.parent / fork_id).exists():
            raise SessionError(f"fork session already exists: {fork_id}")
    else:
        fork_id = _next_turn_fork_id(parent_dir)

    fork_dir = parent_dir.parent / fork_id
    child_cp = copy.deepcopy(cp)
    reset_fork_authority(child_cp)
    child_cp["messages"] = child_messages
    child_cp["step"] = target.step
    if target.write_seq is not None:
        child_cp["write_seq"] = target.write_seq
    child_cp["forked_from"] = parent_dir.name
    child_cp["fork_turn_index"] = turn_index
    child_cp["fork_include_turn"] = include_turn
    child_cp["forked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    try:
        parent_lines = [
            line for line in (parent_dir / "session.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
        ]
    except OSError:
        parent_lines = []
    if target.session_seq is not None:
        keep_lines = parent_lines[: max(0, min(target.session_seq, len(parent_lines)))]
    else:
        keep_lines = list(parent_lines)

    marker = {
        "agent": "root",
        "step": target.step,
        "kind": "fork",
        "from_session": parent_dir.name,
        "turn_index": turn_index,
        "include_turn": include_turn,
        "fork": True,
        "ts": child_cp["forked_at"],
    }
    journal_text = "".join(line + "\n" for line in keep_lines) + json.dumps(marker, ensure_ascii=False) + "\n"

    transcript_lines: list[str] = []
    try:
        raw_t = (parent_dir / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        raw_t = []
    for line in raw_t:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        rstep = row.get("step")
        if type(rstep) is int and rstep <= target.step:
            transcript_lines.append(line)

    try:
        fork_dir.mkdir(mode=0o700, exist_ok=False)
        atomic_write_bytes(fork_dir / "session.jsonl", journal_text.encode("utf-8"), mode=0o600)
        if transcript_lines:
            atomic_write_bytes(
                fork_dir / "transcript.jsonl",
                ("".join(line + "\n" for line in transcript_lines)).encode("utf-8"),
                mode=0o600,
            )
        atomic_write_bytes(
            fork_dir / "checkpoint.json",
            json.dumps(_clean(child_cp), ensure_ascii=False, default=str).encode("utf-8"),
            mode=0o600,
        )
    except (OSError, ValueError):
        shutil.rmtree(fork_dir, ignore_errors=True)
        raise

    return fork_id
