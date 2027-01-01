"""Root-only FIFO question store (`ENG-01`: `ask_user`, `questions.jsonl`, `PROTOCOL.md §7`).

S133-08 extends the contract: one `ask_user` action may carry up to six
structured questions (`text`, `header`, `options`, `multiple`, `custom`,
`background`). S139-01 adds an option `preview` (markdown snippet/mockup) and
owner `notes`; the TUI renders them side by side.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from harness.safety import redact
from .session import read_session_lifecycle, session_lifecycle_lock

MAX_QUESTIONS = 6
MAX_OPTIONS = 4
MAX_TEXT = 2000
MAX_HEADER = 24
MAX_LABEL = 200
MAX_PREVIEW = 4000
MAX_NOTES = 1000

_BOOLS = ("multiple", "custom", "background")
_QUESTION_KEYS = frozenset({"text", "header", "options", "multiple", "custom", "background", "default", "notes", "why"})
_OPTION_KEYS = frozenset({"id", "label", "preview", "notes"})


@dataclass
class Question:
    question_id: str
    text: str
    step: int
    branch: str = "main"
    source: str = "root"
    stage_id: str | None = None
    options: list[dict[str, str]] = field(default_factory=list)
    default: str | None = None
    why: str | None = None
    status: str = "pending"  # pending | answered
    answer_option_id: str | None = None
    answer_text: str | None = None
    # S133-08 structured question.
    header: str = ""
    multiple: bool = False
    custom: bool = True
    background: bool = False
    notes: str | None = None
    questions: list[dict[str, Any]] = field(default_factory=list)
    generation: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "text": self.text,
            "options": list(self.options),
            "default": self.default,
            "why": self.why,
            "step": self.step,
            "stage_id": self.stage_id,
            "branch": self.branch,
            "source": self.source,
            "header": self.header,
            "multiple": self.multiple,
            "custom": self.custom,
            "background": self.background,
            "notes": self.notes,
            "questions": [dict(item) for item in self.questions],
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class QuestionError(ValueError):
    """Invalid or forbidden question / answer operation."""


def _clean_text(value: Any, limit: int, field_name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise QuestionError(f"{field_name} must be a string")
    text = redact(value).strip()
    if not text and not allow_empty:
        raise QuestionError(f"{field_name} must be non-empty")
    if len(text) > limit:
        raise QuestionError(f"{field_name} exceeds {limit} characters")
    return text


def _clean_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise QuestionError(f"{field_name} must be true or false")
    return value


def normalize_options(raw: Any) -> list[dict[str, str]]:
    """Validate 2..4 option objects; each carries id/label and optional preview/notes."""
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list) or not (2 <= len(raw) <= MAX_OPTIONS):
        raise QuestionError(f"options must be 2..{MAX_OPTIONS} objects")
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) - _OPTION_KEYS:
            raise QuestionError("option must be {id,label} with optional preview/notes")
        option_id = _clean_text(item.get("id"), MAX_LABEL, "option.id")
        if option_id in seen:
            raise QuestionError(f"duplicate option id {option_id!r}")
        seen.add(option_id)
        clean = {"id": option_id, "label": _clean_text(item.get("label"), MAX_LABEL, "option.label")}
        if item.get("preview") is not None:
            clean["preview"] = _clean_text(item["preview"], MAX_PREVIEW, "option.preview")
        if item.get("notes") is not None:
            clean["notes"] = _clean_text(item["notes"], MAX_NOTES, "option.notes")
        options.append(clean)
    return options


def normalize_questions(raw: Any) -> list[dict[str, Any]]:
    """Normalize a structured `questions` list (1..6); answers remain untrusted data."""
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_QUESTIONS):
        raise QuestionError(f"questions must be 1..{MAX_QUESTIONS} objects")
    questions: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or set(item) - _QUESTION_KEYS:
            raise QuestionError(f"questions[{index}]: unexpected keys")
        options = normalize_options(item.get("options"))
        default = item.get("default")
        if default is not None:
            if not isinstance(default, str) or default not in {option["id"] for option in options}:
                raise QuestionError(f"questions[{index}].default must match one of option ids")
        clean: dict[str, Any] = {
            "text": _clean_text(item.get("text"), MAX_TEXT, f"questions[{index}].text"),
            "header": _clean_text(item.get("header", ""), MAX_HEADER, f"questions[{index}].header", allow_empty=True),
            "options": options,
            "multiple": _clean_bool(item.get("multiple", False), f"questions[{index}].multiple"),
            "custom": _clean_bool(item.get("custom", True), f"questions[{index}].custom"),
            "background": _clean_bool(item.get("background", False), f"questions[{index}].background"),
        }
        if default is not None:
            clean["default"] = default
        if item.get("notes") is not None:
            clean["notes"] = _clean_text(item["notes"], MAX_NOTES, f"questions[{index}].notes")
        if item.get("why") is not None:
            clean["why"] = _clean_text(item["why"], MAX_NOTES, f"questions[{index}].why")
        questions.append(clean)
    return questions


class QuestionStore:
    """Durable FIFO `questions.jsonl` queue preserving non-terminal `waiting_user` state."""

    def __init__(self, store_dir: Path, *, durable: bool = True) -> None:
        self.store_dir = Path(store_dir)
        self.path = self.store_dir / "questions.jsonl"
        self.durable = durable
        self._lock = threading.RLock()
        self._ordered: list[Question] = []
        self._by_id: dict[str, Question] = {}
        if durable:
            self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        for raw_line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(obj, dict) or "question_id" not in obj:
                continue
            qid = str(obj["question_id"])
            if obj.get("kind") in ("answer", "cancel") and qid in self._by_id:
                q = self._by_id[qid]
                q.status = "answered" if obj["kind"] == "answer" else "cancelled"
                q.answer_option_id = obj.get("option_id")
                q.answer_text = obj.get("text")
            elif obj.get("kind", "ask") == "ask" and qid not in self._by_id:
                q = Question(
                    question_id=qid,
                    generation=str(obj.get("generation") or ""),
                    text=str(obj.get("text") or ""),
                    step=int(obj.get("step") or 0),
                    branch=str(obj.get("branch") or "main"),
                    source=str(obj.get("source") or "root"),
                    stage_id=obj.get("stage_id"),
                    options=list(obj.get("options") or []),
                    default=obj.get("default"),
                    why=obj.get("why"),
                    status="pending",
                    header=str(obj.get("header") or ""),
                    multiple=bool(obj.get("multiple", False)),
                    custom=bool(obj.get("custom", True)),
                    background=bool(obj.get("background", False)),
                    notes=obj.get("notes"),
                    questions=list(obj.get("questions") or []),
                )
                self._ordered.append(q)
                self._by_id[qid] = q

    @contextmanager
    def _lifecycle(self):
        if not self.durable:
            yield {"archived": False, "generation": ""}
            return
        self.store_dir.mkdir(parents=True, exist_ok=True)
        with session_lifecycle_lock(self.store_dir):
            state = read_session_lifecycle(self.store_dir)
            if state["archived"]:
                raise QuestionError("session archived; ask a new question after unarchive")
            self._load()
            yield state

    def _expire_stale(self) -> None:
        if self.durable:
            if not self.store_dir.exists():
                return
            with session_lifecycle_lock(self.store_dir):
                self._load()
                state = read_session_lifecycle(self.store_dir)
            for question in self._ordered:
                if question.status in ("pending", "answered") and (state["archived"] or question.generation != state["generation"]):
                    question.status = "cancelled"

    def reissue_stale(self, question: Question) -> Question:
        state = read_session_lifecycle(self.store_dir) if self.durable else {"generation": ""}
        if question.generation == state["generation"]:
            return question
        # Stable within this generation: a crash before the checkpoint cannot
        # create a second pending replacement for the same historical question.
        qid = "q-" + uuid.uuid5(uuid.NAMESPACE_URL, question.question_id + state["generation"]).hex[:10]
        return self.ask(
            text=question.text, step=question.step, branch=question.branch, stage_id=question.stage_id,
            options=question.options, default=question.default, why=question.why, question_id=qid,
            header=question.header, multiple=question.multiple, custom=question.custom,
            background=question.background, notes=question.notes, questions=question.questions,
        )

    def _append_raw(self, obj: dict[str, Any]) -> None:
        if not self.durable:
            return
        self.store_dir.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def ask(
        self,
        *,
        text: str,
        step: int,
        depth: int = 0,
        source: str = "root",
        branch: str = "main",
        stage_id: str | None = None,
        options: list[dict[str, str]] | None = None,
        default: str | None = None,
        why: str | None = None,
        question_id: str | None = None,
        header: str = "",
        multiple: bool = False,
        custom: bool = True,
        background: bool = False,
        notes: str | None = None,
        questions: list[dict[str, Any]] | None = None,
    ) -> Question:
        """Enqueue a root-only owner question on a safe boundary.

        `background` questions do not block the turn (S133-08): the loop records
        them and keeps working; answers are picked up later from the queue.
        """
        if depth > 0 or source != "root":
            raise PermissionError("ask_user is root-only (subagents cannot prompt owner directly)")
        clean_text = _clean_text(text, MAX_TEXT, "question text")
        clean_questions = normalize_questions(questions) if questions else []
        clean_options = normalize_options(options)
        if default is not None and default not in {option["id"] for option in clean_options}:
            raise QuestionError("question default must match one of option ids")
        if clean_questions and (clean_options or default is not None):
            raise QuestionError("batch questions cannot also carry top-level options/default")
        qid = question_id or f"q-{uuid.uuid4().hex[:10]}"
        with self._lock, self._lifecycle() as state:
            if qid in self._by_id:
                if self._by_id[qid].generation != state["generation"]:
                    raise QuestionError("stale question; ask a new question")
                return self._by_id[qid]
            q = Question(
                question_id=qid,
                generation=state["generation"],
                text=clean_text,
                step=int(step),
                branch=branch,
                source="root",
                stage_id=stage_id,
                options=clean_options,
                default=default,
                why=_clean_text(why, MAX_NOTES, "question why") if why else None,
                status="pending",
                header=_clean_text(header, MAX_HEADER, "question header", allow_empty=True),
                multiple=_clean_bool(multiple, "multiple"),
                custom=_clean_bool(custom, "custom"),
                background=_clean_bool(background, "background"),
                notes=_clean_text(notes, MAX_NOTES, "question notes") if notes else None,
                questions=clean_questions,
            )
            self._ordered.append(q)
            self._by_id[qid] = q
            self._append_raw({"kind": "ask", **q.to_dict()})
            return q

    def pending(self) -> list[Question]:
        with self._lock:
            self._expire_stale()
            return [q for q in self._ordered if q.status == "pending"]

    def answered_background(self) -> list[Question]:
        """Answered background questions not yet observed by the loop (S133-08)."""
        with self._lock:
            self._expire_stale()
            return [q for q in self._ordered if q.background and q.status == "answered"]

    def head(self) -> Question | None:
        with self._lock:
            self._expire_stale()
            for q in self._ordered:
                if q.status == "pending":
                    return q
            return None

    def get(self, question_id: str) -> Question | None:
        with self._lock:
            self._expire_stale()
            return self._by_id.get(question_id)

    def cancel(self, question_id: str) -> None:
        with self._lock, self._lifecycle():
            q = self._by_id.get(question_id)
            if q is not None and q.status == "pending":
                self._append_raw({"kind": "cancel", "question_id": question_id})
                q.status = "cancelled"

    def _resolve_option_id(self, q: Question, raw: str) -> str:
        ids = [part.strip() for part in raw.split(",") if part.strip()]
        if not q.multiple and len(ids) != 1:
            raise QuestionError("only one option_id is allowed for a single-choice question")
        known = {option.get("id") for option in q.options}
        if not ids or any(option_id not in known for option_id in ids):
            raise QuestionError(f"unknown option_id {raw!r} for question {q.question_id!r}")
        if len(set(ids)) != len(ids):
            raise QuestionError("duplicate option_id in answer")
        return ",".join(ids)

    def answer(self, question_id: str, *, option_id: str | None = None, text: str | None = None) -> Question:
        """Resolve a pending question idempotently; enforces XOR(`option_id`, `text`)."""
        has_opt = bool(option_id is not None and str(option_id).strip())
        has_txt = bool(text is not None and str(text).strip())
        if has_opt == has_txt:
            raise QuestionError("provide exactly one of option_id or text")
        with self._lock, self._lifecycle() as state:
            q = self._by_id.get(question_id)
            if q is None:
                raise QuestionError(f"unknown question_id: {question_id!r}")
            if q.generation != state["generation"]:
                raise QuestionError("stale question; ask a new question")
            if q.status == "cancelled":
                raise QuestionError("question is no longer pending")
            if q.status == "answered":
                if q.answer_option_id == option_id and q.answer_text == (text.strip() if text else None):
                    return q
                raise QuestionError(f"question {question_id!r} already answered differently")
            clean_opt = self._resolve_option_id(q, str(option_id).strip()) if has_opt else None
            if has_txt and q.options and not q.custom:
                raise QuestionError(f"question {question_id!r} does not allow a custom answer")
            clean_txt = redact(str(text)).strip() if has_txt else None
            if clean_txt is not None and len(clean_txt) > MAX_PREVIEW:
                raise QuestionError(f"answer exceeds {MAX_PREVIEW} characters")
            self._append_raw({"kind": "answer", "question_id": q.question_id, "option_id": clean_opt, "text": clean_txt})
            q.status = "answered"
            q.answer_option_id = clean_opt
            q.answer_text = clean_txt
            return q

