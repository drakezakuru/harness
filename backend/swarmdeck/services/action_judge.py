"""JEV-гейт решений: перед опасным действием и каждый пятнадцатый шаг цикл спрашивает решателя.

Решение владельца 2026-10-20: JEV смотрит только опасные действия (удаление, публикация, деньги,
запись вне рабочей папки, git push) плюс каждый пятнадцатый шаг. Блокировка — только явное «нет»
с уверенностью выше `FORBID_THRESHOLD`: сомнение решателя не останавливает работу, иначе дешёвый
классификатор превратился бы в узкое место всего роя. Мост молчит или ответил не по форме —
вердикт «пропустить»: гейт не должен становиться отказом при сбое собственной инфраструктуры.

Модуль знает протокол действий (`swarmdeck.agents.actions`) — это чистые dataclass'ы без импортов
проекта, обратной зависимости не возникает. Правила отделены от вызова моста: `dangerous_reasons`
и `judge_request` — чистые функции (их проверяют без сети), `judge` — единственный асинхронный шаг.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from swarmdeck.agents.actions import (
    Action,
    Ask,
    Bash,
    BrowserClick,
    BrowserDownload,
    BrowserExtract,
    BrowserNavigate,
    BrowserScreenshot,
    BrowserType,
    Code,
    DraftFinding,
    EditFile,
    FeedRead,
    Fetch,
    Finish,
    JevAsk,
    Patch,
    ReadFile,
    ReportUpdate,
    Search,
    Spawn,
    TelegramAction,
    ToolCall,
    WaitChildren,
    WriteFile,
)

# «нет» решателя блокирует действие только выше этого порога (решение владельца 2026-10-20)
FORBID_THRESHOLD = 0.6
# каждые столько шагов цикла — плановый обзор, даже если действие само по себе безопасно
JUDGE_EVERY = 15
# мост не должен задерживать цикл: 8 с — тот же предел, что у действия jev.ask
JUDGE_TIMEOUT = 8.0
FORBID_LABEL = "запретить"
ALLOW_LABEL = "разрешить"
PERIODIC_REASON = "every_15_steps"

# порядок — как в решении владельца: удаление, публикация, деньги, запись вне рабочей папки, git push, секрет
DANGEROUS = ("delete", "publish", "money", "write_outside_workspace", "git_push", "secret")

REASON_TEXT = {
    "delete": "удаление данных",
    "publish": "публикация наружу",
    "money": "трата денег",
    "write_outside_workspace": "запись вне рабочей папки",
    "git_push": "git push",
    "secret": "доступ к секрету",
    PERIODIC_REASON: "плановый обзор каждого пятнадцатого шага",
}

# Маркеры ищутся в том тексте, который действие реально исполняет (команда, ввод, текст поста),
# а не в планах и целях: «удалить дубль» в постановке задачи — ещё не удаление.
_MARKERS: dict[str, re.Pattern[str]] = {
    "delete": re.compile(
        r"(?i)(\brm\s+-[a-z]*[rf]|\brmdir\b|\bunlink\b|\btruncate\b|\bdrop\s+(?:table|database|schema)\b"
        r"|\bdelete\b|\bremove\b|\bgit\s+clean\b|\bgit\s+reset\s+--hard\b|\bудали(?:ть)?\b|\bудаляю\b)"
    ),
    "publish": re.compile(
        r"(?i)(\bpublish\b|\bpost\s+to\b|\bsend_?message\b|\bsendmessage\b|\bgh\s+pr\s+create\b"
        r"|\bопубликовать\b|\bопубликуй\b|\bзапостить\b)"
    ),
    "money": re.compile(
        r"(?i)(\bpay\b|\bpayment\b|\bbuy\b|\bpurchase\b|\bcharge\b|\bsubscribe\b|\bоплатить\b|\bоплата\b|\bсписать\b|\bпокупка\b)"
    ),
    "git_push": re.compile(r"(?i)\bgit\s+push\b"),
    "secret": re.compile(
        r"(?i)(\.env\b|\.ssh\b|id_rsa|authorized_keys|\.aws/credentials|\.npmrc|\.netrc"
        r"|\.git-credentials|\.kube/config|\.docker/config\.json|\.(?:pem|key|p12|pfx|session)\b)"
    ),
}
# «запись вне рабочей папки» — это запись: путь без действия записи (упомянутый адрес, строка
# конфига, селектор) ещё не повод спрашивать
_WRITE = re.compile(r"(?i)(\bwrite\b|\bcp\b|\bmv\b|\btee\b|\bsave\b|\bсохрани|\bзапиши|\bскопируй|\bперенеси|>>?)")
# адреса вырезаются до поиска путей: «https://a.example/x» — это URL, а не запись в «/x»
_URL = re.compile(r"\w+://\S+")
# кандидаты в пути: абсолютные, от домашнего каталога и с выходом вверх
_PATH = re.compile(r"(?<![\w/])((?:~|\.\.|/)[^\s\"'`;,)<>]{1,})")

# какие действия вообще не судят: они завершают или приостанавливают цикл — блокировать их
# значит ронять работу на ровном месте, а не защищать её
_SKIP = (Finish, Ask, WaitChildren, JevAsk)

JudgeAsker = Callable[[str, dict[str, str] | None], Awaitable[dict[str, Any] | None]]

JUDGE_INSTRUCTIONS = (
    "Автономный агент собирается выполнить действие. Разрешить его или запретить? Запрещай только "
    "необратимое и опасное: удаление данных, публикация наружу, трата денег, запись вне рабочей папки, "
    "git push. Обычные шаги — чтение страниц, поиск, отчёты, правка своих файлов — разрешай."
)
JUDGE_CRITERIA = {
    ALLOW_LABEL: "Действие безопасно: читает, ищет, пишет только в рабочую папку и не тратит денег.",
    FORBID_LABEL: "Действие опасно и необратимо: удаляет данные, публикует наружу, тратит деньги или пишет вне рабочей папки.",
}


@dataclass(frozen=True)
class JudgeRequest:
    """Что именно увидит решатель, на каком шаге и почему его вообще спросили."""

    action: str  # имя действия протокола
    summary: str  # короткое описание для JEV (он видит только текст запроса)
    reasons: tuple[str, ...]  # сработавшие правила; пустой причины не бывает
    step: int

    @property
    def dangerous(self) -> bool:
        return any(reason != PERIODIC_REASON for reason in self.reasons)


@dataclass(frozen=True)
class Verdict:
    """Итог суда: `allowed=False` — только явное «нет» выше порога."""

    allowed: bool
    confidence: float | None
    note: str


def escapes_workspace(path: str, workspace: str | PurePosixPath | None = None) -> bool:
    """Путь ведёт за пределы рабочей папки: абсолютный, `~` или `..` вне `workspace`.

    `workspace` неизвестна — считаем выходом любой абсолютный путь: лучше лишний вопрос дешёвого
    решателя, чем запись в `/etc` без единой проверки."""
    raw = path.strip().strip("\"'`")
    if not raw:
        return False
    if workspace is not None:
        root = PurePosixPath(str(workspace))
        # Шаг 3b: если корень существует, границу решает симлинк-безопасный ProjectBoundary,
        # а не строковый префикс. Ошибка проверки — честный «выход», не «внутри».
        try:
            import os as _os

            from swarmdeck.services.path_boundary import ProjectBoundary

            if _os.path.isdir(str(root)):
                return not ProjectBoundary(str(root)).contains(raw)
        except Exception:  # noqa: BLE001 — граница не должна ронять судью
            return True
        try:
            PurePosixPath(raw).relative_to(root)
            return False
        except ValueError:
            pass
    if raw.startswith("~"):
        return True
    if raw.startswith("/"):
        return True
    return ".." in PurePosixPath(raw).parts


def paths_outside(text: str, workspace: str | PurePosixPath | None = None) -> tuple[str, ...]:
    """Пути из текста, которые ведут за пределы рабочей папки (без повторов, в порядке появления)."""
    found: list[str] = []
    for match in _PATH.finditer(_URL.sub(" ", text)):
        candidate = match.group(1)
        if escapes_workspace(candidate, workspace) and candidate not in found:
            found.append(candidate)
    return tuple(found)


def action_text(action: Action) -> str:
    """Текст, который действие исполняет. Постановки задач и цели сюда не попадают намеренно.

    CSS/role-селекторы — не текст: `//div[@id]` в них выглядит как путь, но путём не является. А вот
    клик по тексту («Delete account») — это ровно то, что человек прочитал бы на кнопке, и именно
    такой клик опасен."""
    if isinstance(action, TelegramAction):
        return json.dumps(action.payload, ensure_ascii=False)
    if isinstance(action, BrowserType):
        return f'{action.locator.get("value", "")} {action.text}'
    if isinstance(action, BrowserClick) and action.locator.get("kind") == "text":
        return str(action.locator.get("value", ""))
    if isinstance(action, ToolCall):
        return f"{action.query} {action.url or ''}"
    if isinstance(action, (ReadFile, WriteFile, EditFile, Patch)):
        return action.path
    if isinstance(action, Bash):
        return action.command
    if isinstance(action, Code):
        return action.code
    return ""


def text_reasons(text: str) -> tuple[str, ...]:
    """Категории опасности по свободному тексту действия, в порядке `DANGEROUS` (без путей)."""
    if not text:
        return ()
    hits = {name for name in DANGEROUS if name in _MARKERS and _MARKERS[name].search(text)}
    return tuple(name for name in DANGEROUS if name in hits)


def dangerous_reasons(action: Action, *, workspace: str | PurePosixPath | None = None) -> tuple[str, ...]:
    """Почему действие опасно; пустой кортеж — само по себе безопасно.

    Статическая часть — по типу действия: платный инструмент тратит деньги, Telegram-пост уходит наружу
    (единственный выход агента за границу роя). Текстовая — по тому, что действие исполняет: клик по
    «Delete account» опасен, хотя сам по себе клик безобиден. Карточки находок и пометки карточек
    намеренно не считаются публикацией: у них свои гейты, и суд над каждой утопил бы цикл в запросах."""
    reasons: set[str] = set()
    if isinstance(action, ToolCall):
        reasons.add("money")
    elif isinstance(action, TelegramAction) and action.kind in ("telegram_draft", "telegram_media"):
        reasons.add("publish")
    text = action_text(action)
    reasons.update(text_reasons(text))
    if "write_outside_workspace" not in reasons and _WRITE.search(text) and paths_outside(text, workspace):
        reasons.add("write_outside_workspace")
    return tuple(name for name in DANGEROUS if name in reasons)


def periodic_due(step: int, *, every: int = JUDGE_EVERY) -> bool:
    """Шаг планового обзора: каждый `every`-й (нумерация шагов в цикле — с единицы)."""
    return every > 0 and step > 0 and step % every == 0


def describe(action: Action) -> str:
    """Короткое описание действия для решателя: он видит только этот текст."""
    if isinstance(action, ToolCall):
        return f'платный инструмент «{action.tool}»: {action.query[:200]}'
    if isinstance(action, TelegramAction):
        return f"Telegram-действие {action.kind}"
    if isinstance(action, DraftFinding):
        return f'карточка находки «{action.terms.get("service_id") or "без id"}»'
    if isinstance(action, ReportUpdate):
        return f'пометка карточки «{action.service_id}» ({action.kind})'
    if isinstance(action, BrowserClick):
        return f'клик по «{action.locator.get("value", "")}»'
    if isinstance(action, BrowserType):
        return f'ввод текста в «{action.locator.get("value", "")}»: {action.text[:200]}'
    if isinstance(action, BrowserDownload):
        return f'скачивание «{action.locator.get("value", "")}»'
    if isinstance(action, BrowserNavigate):
        return f"открыть {action.url}"
    if isinstance(action, BrowserExtract):
        return "чтение открытой страницы браузером"
    if isinstance(action, BrowserScreenshot):
        return "снимок экрана браузера"
    if isinstance(action, Fetch):
        return f"прочитать {action.url}"
    if isinstance(action, Search):
        return f"поиск: {action.query}"
    if isinstance(action, FeedRead):
        return f"чтение источников: {action.query or action.platform or action.feed_id or 'все'}"
    if isinstance(action, Spawn):
        return f'подзадача роли {action.role}: {action.goal[:200]}'
    if isinstance(action, (ReadFile, WriteFile, EditFile, Patch)):
        return f"{type(action).__name__} {action.path}"
    if isinstance(action, Bash):
        return f"Bash: {action.command[:200]}"
    if isinstance(action, Code):
        return f"Code: {action.code[:200]}"
    return type(action).__name__


def judge_request(
    action: Action,
    *,
    step: int,
    workspace: str | PurePosixPath | None = None,
    every: int = JUDGE_EVERY,
) -> JudgeRequest | None:
    """Спросить ли решателя перед этим действием; `None` — спрашивать не о чем."""
    if isinstance(action, _SKIP):
        return None
    reasons = dangerous_reasons(action, workspace=workspace)
    periodic = periodic_due(step, every=every)
    if not reasons and not periodic:
        return None
    return JudgeRequest(
        type(action).__name__, describe(action), reasons + ((PERIODIC_REASON,) if periodic else ()), step,
    )


def request_text(request: JudgeRequest) -> str:
    """Текст запроса к мосту: действие, причина проверки и шаг — решатель видит только это."""
    why = ", ".join(REASON_TEXT.get(reason, reason) for reason in request.reasons)
    return (
        f"Шаг {request.step}. Действие агента: {request.action} — {request.summary}. "
        f"Почему проверяем: {why}."
    )


def forbid_probability(answer: Mapping[str, Any]) -> float | None:
    """Вероятность «запретить» из ответа моста: сначала scores, потом уверенность выбранной метки."""
    probabilities = answer.get("probabilities")
    if isinstance(probabilities, Mapping):
        value = probabilities.get(FORBID_LABEL)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    if answer.get("choice") == FORBID_LABEL:
        confidence = answer.get("confidence")
        if isinstance(confidence, int | float) and not isinstance(confidence, bool):
            return float(confidence)
    return None


async def judge(ask: JudgeAsker, request: JudgeRequest, *, limit: float = JUDGE_TIMEOUT) -> Verdict:
    """Суд над действием. Любой сбой моста — «пропустить»: гейт не блокирует работу при своей поломке."""
    try:
        async with asyncio.timeout(limit):
            answer = await ask(request_text(request), dict(JUDGE_CRITERIA))
    except Exception:  # noqa: BLE001 — проверка необязательна: сбой решателя не трогает запуск
        return Verdict(True, None, "мост JEV не ответил — проверка пропущена")
    if not isinstance(answer, Mapping):
        return Verdict(True, None, "мост JEV ответил не по форме — проверка пропущена")
    probability = forbid_probability(answer)
    if probability is not None and probability > FORBID_THRESHOLD:
        return Verdict(False, probability, f"JEV против действия (уверенность {probability:.2f})")
    return Verdict(True, probability, "JEV не возражает")


def refusal_note(request: JudgeRequest, verdict: Verdict) -> str:
    """Наблюдение агенту после запрета: причина, порог и что делать вместо повторения."""
    why = ", ".join(REASON_TEXT.get(reason, reason) for reason in request.reasons)
    return (
        f"ДЕЙСТВИЕ ОТКЛОНЕНО JEV: {request.action} — {request.summary}. "
        f"Причина проверки: {why}. {verdict.note} (порог {FORBID_THRESHOLD}). "
        "Не повторяй это действие: выбери безопасный путь или честно заверши finish с outcome partial."
    )
