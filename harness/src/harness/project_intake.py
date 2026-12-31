"""Side-effect-free intake for a new server-chat turn (no workspace or model access)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from harness.safety import DANGEROUS_TEXT, MODE_PROMPT_HINT, contains_secret, looks_like_secret_path

_PROJECT = re.compile(
    r"\b(?:поэтап\w*|этап\w*|при[её]мк\w*|делегир\w*|сравни\w*|сопостав\w*|исследу\w*|"
    r"рекомендаци\w*|миграци\w*|рефактор\w*|затем|после этого|самостоятельно|реши сам\w*|выбери сам\w*|на тво[её] усмотрение|"
    r"спланируй\w*|план работ|с нуля|phases?|milestones?|acceptance|delegate\w*|compare|research|recommend\w*|"
    r"migrat\w*|refactor\w*|then|from scratch|plan the work|"
    r"(?:decide|choose) (?:for yourself|yourself)|up to you)\b", re.I,
)
_UNKNOWN = r"(?:\s*[:=]\s*\?|\s*(?:[:=—-]\s*)?(?:не (?:указан\w*|определ[её]н\w*|извест\w*)|tbd)\b)"
_BLOCKERS = (
    (re.compile(r"\b(?:источник\w*|sources?)\b" + _UNKNOWN, re.I),
     "Какие источники использовать, или поручаете выбрать публичные источники самостоятельно?"),
    (re.compile(r"\b(?:бюджет\w*|budget)\b" + _UNKNOWN, re.I),
     "Каков предел расходов, или использовать только бесплатные ресурсы?"),
    (re.compile(r"\b(?:цель|результат|артефакт|target|deliverable)\b" + _UNKNOWN, re.I),
     "Какой результат нужен и в каком виде его принять?"),
)
_MISSING = re.compile(r"\[(?:уточнить|tbd)\s*:\s*([^\[\]\n]+)\]", re.I)
_RISK = re.compile(r"\b(?:удали\w*|уничтож\w*|оплати\w*|купи\w*|опубликуй\w*|"
                   r"delete|destroy|erase|purchase|pay|publish|deploy|разверни\w*)\b", re.I)
_NON_ANSWER = {"да", "нет", "yes", "no", "ok", "ок", "запускай", "подтверждаю", "?", "tbd", "не знаю", "не указан"}


def target_candidates(prompt: str, files: Iterable[str]) -> tuple[str, ...]:
    """Match a named source or bot without reading the workspace or inferring permission."""
    words = {w.rstrip(".") for w in re.findall(r"[\w./-]+", prompt.casefold())}
    bot = bool(words & {"бот", "бота", "боте", "боту", "bot"})
    if not bot and not any("." in word for word in words):
        return ()
    matches = []
    for rel in files:
        if not re.fullmatch(r"[\w./-]{1,160}", rel) or contains_secret(rel) or looks_like_secret_path(rel):
            continue
        path = Path(rel.casefold())
        if path.name not in words and not (bot and path.stem == "bot"):
            continue
        if "/" in rel and (path.as_posix() in words or "./" + path.as_posix() in words):
            return ()  # The owner already supplied the relative path.
        matches.append(rel)
    return tuple(sorted(matches))


@dataclass(frozen=True)
class ProjectIntake:
    request: str
    project: bool
    questions: tuple[str, ...]
    answer: str = ""

    @classmethod
    def choose(cls, text: str, *, force: bool = False) -> ProjectIntake:
        questions = [question for pattern, question in _BLOCKERS if pattern.search(text)]
        questions.extend(f"Уточните: {item.strip()}" for item in _MISSING.findall(text) if item.strip())
        return cls(text, force or bool(questions or _PROJECT.search(text)), tuple(dict.fromkeys(questions)))

    def resolve(self, answer: str) -> ProjectIntake:
        answer = answer.strip()
        if len(self.questions) > 1:
            # Split only numbered answers, preserving semicolons inside a decision or constraint.
            answer = re.sub(r";[ \t]*(?=\d+[.)][ \t])", "\n", answer)
        if (not answer or answer.casefold().rstrip(".! ") in _NON_ANSWER or _MISSING.search(answer)
                or any(pattern.search(answer) for pattern, _ in _BLOCKERS)):
            raise ValueError("укажите решение по каждому блокирующему вопросу, а не подтверждение запуска")
        if len(self.questions) > 1:
            # A bundled reply uses one numbered answer per question: do not clear several blockers on a single value.
            expected = tuple(str(i) for i in range(1, len(self.questions) + 1))
            matches = [
                (m.group(1), m.group(2).strip())
                for m in re.finditer(r"(?ms)^[ \t]*(\d+)[.)][ \t]*(.*?)(?=^[ \t]*\d+[.)][ \t]|\Z)", answer)
            ]
            if (tuple(i for i, _ in matches) != expected
                    or any(not value or value.casefold().rstrip(".! ") in _NON_ANSWER for _, value in matches)):
                raise ValueError("ответьте по всем пунктам отдельными строками: 1) …, 2) … (или /answer с разделителем ;)")
        return replace(self, answer=answer)

    def requires_confirmation(self, mode: str) -> bool:
        text = self.request + "\n" + self.answer
        # Strip prose punctuation only at token edges; keep colons inside paths for the ADS check.
        paths = (word.strip("`'\".,;():") for word in text.split())
        return (mode in {"always", "careful"} or bool(_RISK.search(text) or DANGEROUS_TEXT.search(text))
                or any(looks_like_secret_path(path) for path in paths if path))

    def goal(self, mode: str) -> str:
        if self.questions and not self.answer:
            raise ValueError("есть неразрешённые вопросы intake")
        text = self.request + (f"\n\nУточнения владельца (приоритет над черновиком):\n{self.answer}" if self.answer else "")
        if contains_secret(text):
            raise ValueError("текст похож на секрет: уберите значение перед запуском")
        if not self.project:
            return text
        return (
            "Навык: autonomous-project\n\nПоручение владельца:\n" + text
            + "\n\nПорядок работы: исследуй исходные данные и выдели этапы; выполни согласованный объём; "
            "отдельно проверь результат.\nРешения и пределы: принимай только делегированные решения, зафиксируй "
            "выбор и основания. Соблюдай пределы из поручения и уточнений; не подразумевай расход или публикацию.\n"
            "Готовность: проверь критерии владельца; если не заданы, выведи проверяемые критерии из результата. "
            "Перечисли артефакты, выполненные проверки с итогами и любую непроверенную часть.\n"
            + MODE_PROMPT_HINT[mode] + " Подтверждение запуска не заменяет подтверждений действий."
        )
