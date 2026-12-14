"""Каталог сессии: журнал шагов, чекпоинт (T-34), артефакты с TTL (T-36). Секреты вырезаются до записи."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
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
# H08-S05-08 / H08-S08-11 / H08-S09-01 constants
VALID_CONTEXT_EDIT_OPS = frozenset({"replace", "elide", "annotate"})
VALID_WORKSPACE_STATUSES = frozenset({"kept", "checkpoint", "lost"})
VALID_TOOL_INTENT_STATUSES = frozenset({"pending", "running", "completed", "interrupted"})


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
        file_evidence: Mapping[str, Any] | Any | None = None,
        args_summary: dict[str, Any] | None = None,
        expected_after_sha256: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        """H08-S09-01: append a `tool_intent` record (`pending`/`running`/`completed`/`interrupted`)."""
        record = _build_tool_intent_record(
            intent_id=intent_id,
            tool=tool,
            status=status,
            step=step,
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
_MCP_SECRET_REF_RE = re.compile(r"\$\{MCP_" + r"SECRET:([A-Za-z0-9_.-]+)\}")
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
