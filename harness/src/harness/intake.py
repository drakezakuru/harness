"""Intake skill careful-режима: глубокий опрос → feature-идеи на одобрение → реализация.

Паттерн room-1: research → spec → implement. ULTRA — counterpart без вопросов: ответы владельца
не выдумываются (W045-02) — в spec попадает только исходная задача, неотвеченные поля помечаются
`unknown`, а feature-идеи строятся только из того, что действительно сказано.
Внешние взаимодействия идут только через переданные колбэки; состояние пишется атомарно.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
APPROVE_WORDS = frozenset({"y", "yes", "д", "да"})


class IntakeError(ValueError):
    """Нарушение порядка intake-потока или повреждённое состояние."""


class Phase(str, Enum):
    RESEARCH = "research"
    SPEC = "spec"
    IMPLEMENT = "implement"


class IntakeMode(str, Enum):
    CAREFUL = "careful"
    ULTRA = "ultra"


INTAKE_MODES: frozenset[str] = frozenset(mode.value for mode in IntakeMode)


def is_approve(text: str) -> bool:
    return text.strip().lower() in APPROVE_WORDS


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    why: str
    options: tuple[str, ...] = ()
    default: str = ""
    required: bool = True

    def __post_init__(self) -> None:
        if not ID_RE.match(self.id):
            raise IntakeError(f"недопустимый id вопроса: {self.id!r}")
        if not self.text.strip():
            raise IntakeError(f"вопрос {self.id}: пустой текст")
        if not self.why.strip():
            raise IntakeError(f"вопрос {self.id}: пустое обоснование")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "text": self.text, "why": self.why, "options": list(self.options),
                "default": self.default, "required": self.required}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Question:
        expected = {"id", "text", "why", "options", "default", "required"}
        if set(raw) != expected:
            raise IntakeError(f"вопрос: ожидаются поля {sorted(expected)}")
        options = raw["options"]
        if not isinstance(options, list) or not all(isinstance(x, str) for x in options):
            raise IntakeError(f"вопрос {raw['id']!r}: options должен быть списком строк")
        return cls(str(raw["id"]), str(raw["text"]), str(raw["why"]), tuple(options),
                   str(raw["default"]), bool(raw["required"]))


@dataclass(frozen=True)
class DirectRequest:
    objective: str
    target: str
    acceptance: str
    read_only: bool = False


def direct_request(prompt: str) -> DirectRequest | None:
    """Split explicit instructions only. The target is descriptive, never a permission or command."""
    text = prompt.strip()
    explain = re.match(r"(?:только\s+объясни|объясни\s+только|only\s+explain|explain\s+only)\b", text, re.I)
    if explain:
        target = text[explain.end():].strip(" :,.!?")
        return DirectRequest(text, target, "дать объяснение без изменения файлов", read_only=True)
    fix = re.match(r"(?:исправь|почини|fix)\s+", text, re.I)
    if not fix:
        return None
    parts = re.split(r"(?:[,;]\s*|(?<!\s)\s+(?:и|and)\s+)"
                     r"(?=(?:проверь|добавь\s+(?:[\w-]+\s+)?тесты|test|verify|add\s+tests)\b)",
                     text, maxsplit=1, flags=re.I)
    if len(parts) != 2 or not parts[0][fix.end():].strip():
        return None
    subject = parts[0][fix.end():].strip()
    path = re.search(r"(?:^|\s)`?([\w./-]+\.\w+)`?(?=\s|$)", subject)
    return DirectRequest(parts[0].strip(), path.group(1) if path else subject, parts[1].strip())


def assess_prompt_completeness(
    prompt: str,
    project: str | None = None,
    *,
    explicit_project: bool = True,
) -> tuple[bool, list[Question]]:
    """Determine if a free-form prompt needs blocking clarification questions (P2-2)."""
    clean = " ".join(prompt.split())
    low = clean.lower()
    questions: list[Question] = []
    if len(clean) < 25 or not any(tok in low for tok in ("тест", "провер", "test", "accept", "критер", "фай", "file", "cli", "игр", "game")):
        questions.append(
            Question(
                id="acceptance",
                text="Какие критерии готовности и проверки подтвердят выполнение задачи?",
                why="без критериев приёмки нельзя проверить результат",
                default="автотесты зелёные",
            )
        )
    if (len(clean) < 25 or questions) and not any(tok in low for tok in ("огранич", "constraint", "нельзя", "без ", "scope", "limit", "только")):
        questions.append(
            Question(
                id="constraints",
                text="Какие ограничения и запреты нужно соблюсти при выполнении задачи?",
                why="ограничения фиксируются в контракте задачи и предотвращают лишние правки",
                default="без лишних зависимостей, секретов и обхода проверок",
            )
        )
    if (not project or not explicit_project) and len(clean) < 25:
        questions.append(
            Question(
                id="project",
                text="Какой проект/каталог является целевым?",
                why="нужно привязать изменения к конкретному проекту",
                default=project or ".",
            )
        )
    return (len(questions) == 0), questions


@dataclass(frozen=True)
class FeatureIdea:
    id: str
    title: str
    why: str
    scope: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not ID_RE.match(self.id):
            raise IntakeError(f"недопустимый id идеи: {self.id!r}")
        if not self.title.strip() or not self.why.strip():
            raise IntakeError(f"идея {self.id}: пустой заголовок или обоснование")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "why": self.why, "scope": list(self.scope)}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FeatureIdea:
        expected = {"id", "title", "why", "scope"}
        if set(raw) != expected:
            raise IntakeError(f"идея: ожидаются поля {sorted(expected)}")
        scope = raw["scope"]
        if not isinstance(scope, list) or not all(isinstance(x, str) for x in scope):
            raise IntakeError(f"идея {raw['id']!r}: scope должен быть списком строк")
        return cls(str(raw["id"]), str(raw["title"]), str(raw["why"]), tuple(scope))


@dataclass(frozen=True)
class Decision:
    idea_id: str
    approved: bool
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"idea_id": self.idea_id, "approved": self.approved, "note": self.note}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Decision:
        expected = {"idea_id", "approved", "note"}
        if set(raw) != expected:
            raise IntakeError(f"решение: ожидаются поля {sorted(expected)}")
        return cls(str(raw["idea_id"]), bool(raw["approved"]), str(raw["note"]))


_DEEP_QUESTIONS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("objective", "Что именно должно измениться в «{goal}» и какой результат считать готовым?",
     "Одна широкая формулировка цели превращается в проверяемый критерий готовности.",
     ("конкретный результат", "измеримый критерий", "список артефактов")),
    ("motivation", "Зачем эта задача сейчас: какую боль она снимает и что будет, если её не делать?",
     "Без мотивации легко построить правильное, но ненужное.",
     ("экономия времени", "снижение риска", "новые возможности")),
    ("users", "Кто будет пользоваться результатом и в каком сценарии?",
     "Разные пользователи диктуют разные интерфейсы и ограничения.",
     ("разработчик", "владелец продукта", "внешний пользователь")),
    ("scope", "Что входит в границы задачи, а что явно остаётся вне их?",
     "Неявный скоуп — главный источник лишней работы.",
     ("только ядро", "ядро + тесты", "ядро + тесты + интеграция")),
    ("acceptance", "Как именно мы поймём, что задача выполнена: какие проверки и тесты должны пройти?",
     "Критерии приёмки фиксируются до написания кода, а не после.",
     ("pytest", "типизация", "ручная проверка")),
    ("constraints", "Какие ограничения обязательны: срок, стек, совместимость, бюджет, запреты?",
     "Ограничения сужают пространство решений и объясняют компромиссы.",
     ("без новых зависимостей", "совместимость с API", "жёсткий дедлайн")),
    ("data", "Какие входные данные и форматы нужно поддержать, что делать с невалидными?",
     "Ошибки формы данных всплывают позже всего и дороже всего.",
     ("JSON", "существующий формат", "только валидные данные")),
    ("risks", "Что может сломаться или чего нельзя трогать ни при каких условиях?",
     "Явные риски превращаются в тесты-регрессии и точки отката.",
     ("существующий API", "данные пользователя", "производственный контур")),
    ("autonomy", "Какие решения агент вправе принять сам, а какие обязательно спрашивать?",
     "Careful-режим живёт именно на этой границе доверия.",
     ("решать самому", "спрашивать перед записью", "спрашивать всё")),
    ("delivery", "Куда положить результат: файлы, отчёт, миграции, документация?",
     "Готовность без способа передачи результата не считается готовностью.",
     ("код + тесты", "код + тесты + REPORT.md", "только отчёт")),
)


def build_questions(goal: str) -> list[Question]:
    """Десять глубоких вопросов Hermes-стиля; детерминированы, чтобы поток был проверяем без модели."""
    return [
        Question(qid, text.format(goal=goal), why, options)
        for qid, text, why, options in _DEEP_QUESTIONS
    ]


def build_feature_ideas(goal: str, answers: Mapping[str, str]) -> list[FeatureIdea]:
    """Предложения фич на одобрение; идея появляется только из реального ответа владельца.

    W045-02: без ответа на ``acceptance``/``constraints``/``risks``/``users`` соответствующая
    идея не строится — иначе в spec попадают выдуманные требования («критерий готовности: pytest»).
    """
    def said(key: str) -> str:
        return str(answers.get(key) or "").strip()

    ideas = [FeatureIdea("mvp", f"Рабочее ядро: {goal}",
                         "Даёт минимальный проверяемый результат первым шагом.", ("реализация",))]
    acceptance = said("acceptance")
    if acceptance:
        ideas.append(FeatureIdea("verification", "Автоматические проверки и регрессионные тесты",
                                 f"Подтверждает критерий готовности: {acceptance}.", ("тесты",)))
    limits = "; ".join(part for part in (said("constraints"), said("risks")) if part)
    if limits:
        ideas.append(FeatureIdea("safety", "Защита существующего контура и план отката",
                                 f"Учитывает ограничения и риски: {limits}.", ("откат", "границы")))
    users = said("users")
    if users:
        ideas.append(FeatureIdea("adoption", f"Короткая инструкция для пользователей ({users})",
                                 "Снижает стоимость ввода результата в работу.", ("документация",)))
    return ideas


@dataclass
class IntakeSkill:
    """Конечный автомат intake-потока: research → spec → implement (careful либо ultra)."""

    session_id: str
    goal: str
    mode: IntakeMode = IntakeMode.CAREFUL
    phase: Phase = Phase.RESEARCH
    questions: list[Question] = field(default_factory=list)
    answers: dict[str, str] = field(default_factory=dict)
    ideas: list[FeatureIdea] = field(default_factory=list)
    decisions: dict[str, Decision] = field(default_factory=dict)
    spec: str = ""
    history: list[dict[str, str]] = field(default_factory=list)
    revision: int = 0

    def __post_init__(self) -> None:
        if not ID_RE.match(self.session_id):
            raise IntakeError(f"недопустимый id сессии: {self.session_id!r}")
        self.goal = self.goal.strip()
        if not self.goal:
            raise IntakeError("пустая цель intake")
        try:
            self.mode = self.mode if isinstance(self.mode, IntakeMode) else IntakeMode(str(self.mode))
            self.phase = self.phase if isinstance(self.phase, Phase) else Phase(str(self.phase))
        except ValueError as exc:
            raise IntakeError(f"неизвестный режим или фаза: {exc}") from exc
        self.questions = list(self.questions or [])
        self.ideas = list(self.ideas or [])
        self.answers = dict(self.answers or {})
        self.decisions = dict(self.decisions or {})
        self.history = list(self.history or [])
        self.spec = self.spec or ""
        self.revision = int(self.revision or 0)
        if not self.questions:
            self.questions = build_questions(self.goal)
        ids = [q.id for q in self.questions]
        if len(ids) != len(set(ids)):
            raise IntakeError("повторяющиеся id вопросов")
        if set(self.answers) - set(ids):
            raise IntakeError("ответ на неизвестный вопрос")
        if set(self.decisions) - {i.id for i in self.ideas}:
            raise IntakeError("решение по неизвестной идее")
        if self.mode is IntakeMode.ULTRA and self.phase is Phase.RESEARCH:
            # W045-02: ultra не подставляет дефолты и первые варианты вместо владельца.
            self.ideas = self.ideas or build_feature_ideas(self.goal, self.answers)
            self.decisions = {i.id: Decision(i.id, True, "ultra: авто-одобрение") for i in self.ideas}
            self.spec = self._render_spec()
            self.phase = Phase.IMPLEMENT
            self._log("ultra_autopilot")

    def _log(self, kind: str, detail: str = "") -> None:
        self.history.append({"kind": kind, "phase": self.phase.value, "detail": detail})
        self.revision += 1

    def _set_phase(self, phase: Phase) -> None:
        if phase is self.phase:
            return
        previous = self.phase
        self.phase = phase
        self._log(f"{previous.value}_to_{phase.value}")

    def _question(self, question_id: str) -> Question:
        for question in self.questions:
            if question.id == question_id:
                return question
        raise IntakeError(f"неизвестный вопрос: {question_id!r}")

    def _idea(self, idea_id: str) -> FeatureIdea:
        for idea in self.ideas:
            if idea.id == idea_id:
                return idea
        raise IntakeError(f"неизвестная идея: {idea_id!r}")

    def next_question(self) -> Question | None:
        """Сначала обязательные вопросы, затем необязательные; повтор не задаётся."""
        pending = [q for q in self.questions if q.id not in self.answers]
        return next((q for q in pending if q.required), pending[0] if pending else None)

    def answer(self, question_id: str, text: str) -> str:
        self._question(question_id)
        value = text.strip()
        if not value:
            raise IntakeError(f"вопрос {question_id}: пустой ответ")
        previous = self.answers.get(question_id)
        if previous is not None:
            if previous != value:
                raise IntakeError(f"вопрос {question_id}: ответ уже зафиксирован")
            return previous
        if self.phase is not Phase.RESEARCH:
            raise IntakeError(f"ответы закрыты на фазе {self.phase.value}")
        self.answers[question_id] = value
        self._log("answer", question_id)
        return value

    def to_spec(self) -> list[FeatureIdea]:
        """Закрыть research: все обязательные вопросы отвечены, идеи вынесены на одобрение."""
        if self.mode is IntakeMode.ULTRA:
            return list(self.ideas)
        if self.phase is Phase.RESEARCH:
            missing = [q.id for q in self.questions if q.required and q.id not in self.answers]
            if missing:
                raise IntakeError("не отвечены обязательные вопросы: " + ", ".join(missing))
            self._set_phase(Phase.SPEC)
        if self.phase is not Phase.SPEC:
            raise IntakeError(f"переход в spec невозможен с фазы {self.phase.value}")
        if not self.ideas:
            self.propose()
        return list(self.ideas)

    def propose(self, ideas: Sequence[FeatureIdea] | None = None) -> list[FeatureIdea]:
        """Модель предлагает feature-идеи; повтор того же набора идемпотентен."""
        if self.mode is IntakeMode.ULTRA:
            return list(self.ideas)
        if self.phase is not Phase.SPEC:
            raise IntakeError(f"идеи предлагаются только на фазе spec (сейчас {self.phase.value})")
        incoming = list(ideas) if ideas is not None else build_feature_ideas(self.goal, self.answers)
        for idea in incoming:
            existing = next((item for item in self.ideas if item.id == idea.id), None)
            if existing is None:
                self.ideas.append(idea)
                self._log("propose", idea.id)
            elif existing != idea:
                raise IntakeError(f"идея {idea.id} уже есть с другим содержанием")
        return list(self.ideas)

    def decide(self, idea_id: str, approved: bool, note: str = "") -> Decision:
        idea = self._idea(idea_id)
        decision = Decision(idea.id, bool(approved), note.strip())
        previous = self.decisions.get(idea.id)
        if previous is not None:
            if previous == decision:
                return decision
            if self.phase is Phase.IMPLEMENT or self.mode is IntakeMode.ULTRA:
                raise IntakeError(f"решение по идее {idea_id} уже зафиксировано в spec")
        if self.phase is not Phase.SPEC:
            raise IntakeError(f"одобрения принимаются только на фазе spec (сейчас {self.phase.value})")
        self.decisions[idea.id] = decision
        self._log("approve" if decision.approved else "reject", idea.id)
        return decision

    def spec_ready(self) -> bool:
        return (bool(self.ideas)
                and all(idea.id in self.decisions for idea in self.ideas)
                and any(self.decisions[idea.id].approved for idea in self.ideas))

    def confirm_spec(self) -> str:
        """Единственный переход к implement: все идеи решены, хотя бы одна одобрена."""
        if self.mode is IntakeMode.ULTRA:
            return self.spec
        if self.phase is Phase.IMPLEMENT:
            return self.spec
        if self.phase is not Phase.SPEC:
            raise IntakeError(f"spec подтверждается только на фазе spec (сейчас {self.phase.value})")
        if not self.spec_ready():
            raise IntakeError("нужны решения по всем идеям и хотя бы одно одобрение")
        self.spec = self._render_spec()
        self._set_phase(Phase.IMPLEMENT)
        return self.spec

    def handoff(self) -> str:
        """Задание для агента: доступно только после одобрения spec."""
        if self.phase is not Phase.IMPLEMENT:
            raise IntakeError(f"реализация до одобрения spec запрещена (фаза {self.phase.value})")
        return self.spec or self._render_spec()

    def _render_spec(self) -> str:
        lines = [f"# Spec: {self.goal}", "", "## Задача владельца (дословно)", self.goal, "",
                 "## Исследование (room-1: research)"]
        for question in self.questions:
            if question.id in self.answers:
                lines.append(f"- {question.id}: {self.answers[question.id]}")
        unknown = [q.id for q in self.questions if q.id not in self.answers]
        if unknown:
            lines.append(f"- не уточнено владельцем (unknown, не додумывать): {', '.join(unknown)}")
        lines += ["", "## Одобренные feature-идеи (room-1: spec)"]
        approved = [i for i in self.ideas if self.decisions.get(i.id, Decision(i.id, False)).approved]
        rejected = [i for i in self.ideas if i not in approved]
        for idea in approved:
            lines.append(f"- {idea.id}: {idea.title} — {idea.why}")
        if rejected:
            lines += ["", "## Отклонённые идеи (не реализовывать)"]
            for idea in rejected:
                lines.append(f"- {idea.id}: {idea.title}")
        lines += ["", "## Реализация (room-1: implement)", f"Режим: {self.mode.value}. Сессия: {self.session_id}."]
        return "\n".join(lines) + "\n"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "session_id": self.session_id,
            "goal": self.goal,
            "mode": self.mode.value,
            "phase": self.phase.value,
            "questions": [q.to_dict() for q in self.questions],
            "answers": dict(self.answers),
            "ideas": [i.to_dict() for i in self.ideas],
            "decisions": {key: value.to_dict() for key, value in self.decisions.items()},
            "spec": self.spec,
            "history": [dict(item) for item in self.history],
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> IntakeSkill:
        expected = {"version", "session_id", "goal", "mode", "phase", "questions", "answers", "ideas",
                    "decisions", "spec", "history", "revision"}
        if not isinstance(raw, Mapping) or set(raw) != expected:
            raise IntakeError("состояние intake: неверный набор полей")
        if raw["version"] != SCHEMA_VERSION:
            raise IntakeError(f"состояние intake: неизвестная версия {raw['version']!r}")
        try:
            questions = [Question.from_dict(item) for item in raw["questions"]]
            ideas = [FeatureIdea.from_dict(item) for item in raw["ideas"]]
            decisions = {str(key): Decision.from_dict(value) for key, value in raw["decisions"].items()}
            answers = {str(key): str(value) for key, value in raw["answers"].items()}
            history = [dict(item) for item in raw["history"]]
            skill = cls(session_id=str(raw["session_id"]), goal=str(raw["goal"]), mode=str(raw["mode"]),
                        phase=str(raw["phase"]), questions=questions, answers=answers, ideas=ideas,
                        decisions=decisions, spec=str(raw["spec"]), history=history, revision=int(raw["revision"]))
        except (TypeError, ValueError, AttributeError) as exc:
            raise IntakeError(f"состояние intake повреждено: {exc}") from exc
        if any(not isinstance(item.get("kind"), str) for item in skill.history):
            raise IntakeError("состояние intake: неверная история")
        return skill

    def save(self, path: str | os.PathLike[str]) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        return target

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> IntakeSkill:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IntakeError(f"не удалось прочитать состояние intake: {exc}") from exc
        return cls.from_dict(data)


def conduct(
    goal: str,
    *,
    ask: Callable[[Question], str],
    approve: Callable[[FeatureIdea], bool],
    mode: IntakeMode | str = IntakeMode.CAREFUL,
    session_id: str = "",
    store: str | os.PathLike[str] | None = None,
    questions: Sequence[Question] | None = None,
    ideas: Sequence[FeatureIdea] | None = None,
) -> IntakeSkill:
    """Провести intake до implement. При наличии store продолжает незавершённую сессию."""
    from harness.session import new_session_id

    requested = mode if isinstance(mode, IntakeMode) else IntakeMode(str(mode))
    path = Path(store) if store is not None else None
    if path is not None and path.exists():
        skill = IntakeSkill.load(path)
        if skill.goal != goal.strip() or skill.mode is not requested:
            raise IntakeError("сохранённый intake относится к другой цели или режиму")
        if skill.phase is Phase.IMPLEMENT:
            return skill
    else:
        skill = IntakeSkill(session_id=session_id or new_session_id(), goal=goal, mode=requested,
                            questions=questions, ideas=ideas)
        if path is not None:
            skill.save(path)
    if skill.mode is IntakeMode.ULTRA:
        if path is not None:
            skill.save(path)
        return skill
    while (question := skill.next_question()) is not None:
        value = ask(question)
        if not isinstance(value, str):
            raise IntakeError(f"ответ на вопрос {question.id} должен быть строкой")
        skill.answer(question.id, value)
        if path is not None:
            skill.save(path)
    skill.to_spec()
    if path is not None:
        skill.save(path)
    for idea in skill.ideas:
        if idea.id in skill.decisions:
            continue
        decision = approve(idea)
        if not isinstance(decision, bool):
            raise IntakeError(f"решение по идее {idea.id} должно быть bool")
        skill.decide(idea.id, decision)
        if path is not None:
            skill.save(path)
    skill.confirm_spec()
    if path is not None:
        skill.save(path)
    return skill
