"""Root-only FIFO question store (`ENG-01`: `ask_user`, `questions.jsonl`, `PROTOCOL.md §7`)."""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from harness.safety import redact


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
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class QuestionError(ValueError):
    """Invalid or forbidden question / answer operation."""


class QuestionStore:
    """Durable FIFO `questions.jsonl` queue preserving non-terminal `waiting_user` state."""

    def __init__(self, store_dir: Path) -> None:
        self.store_dir = Path(store_dir)
        self.path = self.store_dir / "questions.jsonl"
        self._lock = threading.RLock()
        self._ordered: list[Question] = []
        self._by_id: dict[str, Question] = {}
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
                    text=str(obj.get("text") or ""),
                    step=int(obj.get("step") or 0),
                    branch=str(obj.get("branch") or "main"),
                    source=str(obj.get("source") or "root"),
                    stage_id=obj.get("stage_id"),
                    options=list(obj.get("options") or []),
                    default=obj.get("default"),
                    why=obj.get("why"),
                    status="pending",
                )
                self._ordered.append(q)
                self._by_id[qid] = q

    def _append_raw(self, obj: dict[str, Any]) -> None:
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
    ) -> Question:
        """Enqueue a root-only owner question on a safe boundary."""
        if depth > 0 or source != "root":
            raise PermissionError("ask_user is root-only (subagents cannot prompt owner directly)")
        clean_text = redact(text).strip()
        if not clean_text:
            raise QuestionError("question text must be non-empty")
        qid = question_id or f"q-{uuid.uuid4().hex[:10]}"
        with self._lock:
            if qid in self._by_id:
                return self._by_id[qid]
            q = Question(
                question_id=qid,
                text=clean_text,
                step=int(step),
                branch=branch,
                source="root",
                stage_id=stage_id,
                options=list(options or []),
                default=default,
                why=redact(why).strip() if why else None,
                status="pending",
            )
            self._ordered.append(q)
            self._by_id[qid] = q
            self._append_raw({"kind": "ask", **q.to_dict()})
            return q

    def pending(self) -> list[Question]:
        with self._lock:
            return [q for q in self._ordered if q.status == "pending"]

    def head(self) -> Question | None:
        with self._lock:
            for q in self._ordered:
                if q.status == "pending":
                    return q
            return None

    def get(self, question_id: str) -> Question | None:
        with self._lock:
            return self._by_id.get(question_id)

    def cancel(self, question_id: str) -> None:
        with self._lock:
            q = self._by_id.get(question_id)
            if q is not None and q.status == "pending":
                self._append_raw({"kind": "cancel", "question_id": question_id})
                q.status = "cancelled"

    def answer(self, question_id: str, *, option_id: str | None = None, text: str | None = None) -> Question:
        """Resolve a pending question idempotently; enforces XOR(`option_id`, `text`)."""
        has_opt = bool(option_id is not None and str(option_id).strip())
        has_txt = bool(text is not None and str(text).strip())
        if has_opt == has_txt:
            raise QuestionError("provide exactly one of option_id or text")
        with self._lock:
            q = self._by_id.get(question_id)
            if q is None:
                raise QuestionError(f"unknown question_id: {question_id!r}")
            if q.status == "cancelled":
                raise QuestionError("question is no longer pending")
            if q.status == "answered":
                if q.answer_option_id == option_id and q.answer_text == (text.strip() if text else None):
                    return q
                raise QuestionError(f"question {question_id!r} already answered differently")
            clean_opt = str(option_id).strip() if has_opt else None
            if clean_opt and q.options and not any(o.get("id") == clean_opt for o in q.options):
                raise QuestionError(f"unknown option_id {clean_opt!r} for question {question_id!r}")
            clean_txt = redact(str(text)).strip() if has_txt else None
            self._append_raw({"kind": "answer", "question_id": q.question_id, "option_id": clean_opt, "text": clean_txt})
            q.status = "answered"
            q.answer_option_id = clean_opt
            q.answer_text = clean_txt
            return q
