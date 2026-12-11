"""Каталог сессии: журнал шагов, чекпоинт (T-34), артефакты с TTL (T-36). Секреты вырезаются до записи."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_bytes
from harness.safety import redact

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


class SessionError(RuntimeError):
    pass


def new_session_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


class Session:
    def __init__(self, base_dir: Path, session_id: str) -> None:
        if not SESSION_ID.match(session_id):
            raise SessionError(f"недопустимое имя сессии: {session_id!r}")
        self.id = session_id
        self.dir = Path(base_dir) / session_id
        self.artifacts = self.dir / "artifacts"
        # Main loop and children share this Session; not a cross-process lock.
        self._journal_lock = threading.Lock()
        self._step_lock = threading.RLock()
        # Наблюдатель шагов (серверный режим): observer(seq, kind, summary). Сбой наблюдателя запись шага не ломает.
        self.observer: Callable[[int, str, str], None] | None = None
        try:  # после resume нумерация событий продолжает уже записанный журнал шагов
            with open(self.dir / "session.jsonl", "rb") as fh:
                self._observed_seq = sum(1 for _ in fh)
        except OSError:
            self._observed_seq = 0
        self._rewind_seqs = read_rewind_seqs(self.dir)
        # S136-03: нумерация строк queries.jsonl считается лениво, при первой записи (resume продолжает её).
        self._query_seq: int | None = None

    def create(self) -> "Session":
        self.artifacts.mkdir(parents=True, exist_ok=True)
        return self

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
            with open(self.dir / name, "a", encoding="utf-8") as fh:
                fh.write(line)
            if name == "session.jsonl":
                self._observed_seq += 1
            return self._observed_seq

    def append_step(self, record: dict[str, Any]) -> None:
        # Serialize observer calls as well as writes, so a background heartbeat
        # cannot overtake a foreground step carrying an earlier cursor.
        with self._step_lock:
            seq = self._append_jsonl("session.jsonl", record)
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
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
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
        data = _clean({"version": CHECKPOINT_VERSION, **state})
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        atomic_write_bytes(self.checkpoint_path, payload, mode=0o600, create_parents=True)
        try:
            self._remember_rewind_point(data)
        except (OSError, TypeError, ValueError):
            # Rewind history is additive evidence; a full disk or a bad state must not cost the checkpoint itself.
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
            fd = os.open(self.dir / CHECKPOINT_HISTORY, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            self._rewind_seqs.add(write_seq)

    def read_checkpoint(self) -> dict[str, Any]:
        try:
            data = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SessionError(f"у сессии {self.id} нет чекпоинта: возобновлять нечего") from exc
        except (ValueError, OSError) as exc:
            raise SessionError(f"чекпоинт сессии {self.id} повреждён: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") not in READABLE_VERSIONS:
            raise SessionError(f"чекпоинт сессии {self.id} неизвестной версии")
        return data

    def save_artifact(self, name: str, data: bytes | str, suffix: str = ".txt") -> Path:
        safe = re.sub(r"[^A-Za-z0-9_\-]", "_", name)[:40] or "artifact"
        path = self.artifacts / f"{safe}-{uuid.uuid4().hex[:8]}{suffix}"
        self.artifacts.mkdir(parents=True, exist_ok=True)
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
    path = Path(session_dir) / CHECKPOINT_HISTORY
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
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
        if art.is_symlink() or not art.is_dir():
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
