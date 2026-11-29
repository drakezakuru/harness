"""«Что нужно от владельца»: очередь ручных действий, собранная из находок и ожиданий задач.

Агент упирается в то, что физически не может сделать сам: карта, доступ к ящику, вход в Slack/Teams,
чужой аккаунт. Такие случаи уже лежат в `claim_attempts.state='waiting_owner'` и `task_waits(reason='owner')`,
но владелец их не видит списком. Этот модуль собирает их в один читаемый список: что за сервис, что сделать
по шагам, куда нажать и какая находка/задача к этому относится. Ничего не пишет.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.core import Task, TaskWait
from swarmdeck.core.models.findings import FindingRow, OfferRevisionRow

# Насколько срочно: меньше — важнее. Деньги и карта — первое, что разблокирует больше всего находок.
KIND_PRIORITY = {
    "card": 10,
    "account": 20,
    "email": 30,
    "workspace": 35,
    "captcha": 40,
    "unknown": 90,
}

KIND_TITLE = {
    "card": "Нужна карта",
    "account": "Нужен вход в аккаунт",
    "email": "Нужен доступ к почте",
    "workspace": "Нужен Slack/Teams",
    "captcha": "Нужен человек на капче",
    "unknown": "Нужна проверка вручную",
}


@dataclass(frozen=True)
class OwnerAction:
    action_id: str
    kind: str
    kind_title: str
    priority: int
    service_name: str
    title: str
    steps: list[str]
    url: str
    finding_id: str | None
    task_id: str | None
    state: str
    age_hours: float
    why_blocked: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "kind": self.kind,
            "kind_title": self.kind_title,
            "priority": self.priority,
            "service_name": self.service_name,
            "title": self.title,
            "steps": self.steps,
            "url": self.url,
            "finding_id": self.finding_id,
            "task_id": self.task_id,
            "state": self.state,
            "age_hours": self.age_hours,
            "why_blocked": self.why_blocked,
        }


def classify(text: str) -> str:
    low = (text or "").casefold()
    if any(word in low for word in ("карт", "card", "оплат", "платёж", "платеж", "биллинг", "billing")):
        return "card"
    if any(word in low for word in ("slack", "teams", "workspace", "рабочее пространство")):
        return "workspace"
    if any(word in low for word in ("почт", "email", "письм", "magic link", "код из письма", "ящик")):
        return "email"
    if any(word in low for word in ("капч", "captcha", "slider", "cloudflare", "robot")):
        return "captcha"
    if any(word in low for word in ("аккаунт", "account", "логин", "login", "пароль", "2fa", "oauth", "google", "github")):
        return "account"
    return "unknown"


def _card_steps(service: str, url: str) -> list[str]:
    return [
        f"Откройте {service}: {url or 'официальный сайт сервиса'}.",
        "Зарегистрируйтесь или войдите в аккаунт, который дадите рою.",
        "Привяжите карту: раздел Billing / Payment methods → Add card. Обычно списывают $0–$1 и возвращают.",
        "Вернитесь в панель → Находки → «Требуется от владельца» → нажмите «Разблокировать».",
        "Рой сам повторит получение промо и заберёт ключ.",
    ]


def _account_steps(service: str, url: str) -> list[str]:
    return [
        f"Откройте {service}: {url or 'сайт сервиса'}.",
        "Войдите в аккаунт (или создайте его) — рой не может пройти чужой вход.",
        "Если нужен код из письма или 2FA — подтвердите.",
        "Вернитесь в панель и нажмите «Разблокировать» у этой строки.",
    ]


def _email_steps(service: str) -> list[str]:
    return [
        f"Откройте ящик, который выдан агенту для {service}.",
        "Найдите письмо подтверждения (проверьте «Спам»).",
        "Перейдите по ссылке из письма или введите код на сайте.",
        "Вернитесь в панель и нажмите «Разблокировать».",
    ]


def _workspace_steps(service: str) -> list[str]:
    return [
        f"Войдите в рабочий Slack или Microsoft Teams, куда ставится {service}.",
        "Установите приложение из каталога приложений workspace'а.",
        "Выдайте ему доступ к каналу, который не жалко.",
        "Вернитесь в панель и нажмите «Разблокировать».",
    ]


def _captcha_steps(service: str, url: str) -> list[str]:
    return [
        f"Откройте {service}: {url or 'сайт сервиса'}.",
        "Пройдите проверку вручную (капча/слайдер) — рой это делать не должен.",
        "Вернитесь в панель и нажмите «Разблокировать».",
    ]


def _unknown_steps(service: str, url: str) -> list[str]:
    return [
        f"Откройте {service}: {url or 'сайт сервиса'}.",
        "Проверьте вручную: аккаунт создан, промо активно, ключ виден.",
        "Если всё готово — отметьте находку как «взято»; если нет — нажмите «Разблокировать», рой повторит.",
    ]


STEPS = {
    "card": _card_steps,
    "account": _account_steps,
    "workspace": _workspace_steps,
    "captcha": _captcha_steps,
    "unknown": _unknown_steps,
}


def build_steps(kind: str, service: str, url: str) -> list[str]:
    if kind == "email":
        return _email_steps(service)
    factory = STEPS.get(kind, _unknown_steps)
    return factory(service, url)


async def collect(session: AsyncSession, *, owner_id: uuid.UUID, limit: int = 100) -> list[OwnerAction]:
    now_rows = (
        await session.execute(
            select(ClaimAttempt, FindingRow, OfferRevisionRow)
            .join(FindingRow, FindingRow.finding_id == ClaimAttempt.finding_id)
            .join(OfferRevisionRow, OfferRevisionRow.offer_revision_id == FindingRow.offer_revision_id)
            .where(ClaimAttempt.owner_id == owner_id, ClaimAttempt.state == "waiting_owner")
            .order_by(ClaimAttempt.updated_at)
            .limit(limit)
        )
    ).all()
    actions: list[OwnerAction] = []
    now = None
    for attempt, finding, revision in now_rows:
        terms = dict(revision.terms or {})
        service = str(terms.get("service_name") or terms.get("service_id") or "сервис")
        url = str(terms.get("canonical_url") or "")
        note = attempt.note or ""
        card = str(terms.get("card_requirement") or "unknown")
        kind = "card" if card not in {"none", "unknown"} else classify(note or str(terms.get("description") or ""))
        if now is None:
            from swarmdeck.services.common import db_now

            now = await db_now(session)
        age = max((now - attempt.created_at).total_seconds() / 3600.0, 0.0)
        actions.append(
            OwnerAction(
                action_id=f"claim:{attempt.claim_id}",
                kind=kind,
                kind_title=KIND_TITLE[kind],
                priority=KIND_PRIORITY[kind],
                service_name=service,
                title=f"{service}: {KIND_TITLE[kind].lower()}",
                steps=build_steps(kind, service, url),
                url=url,
                finding_id=str(finding.finding_id),
                task_id=None if attempt.task_id is None else str(attempt.task_id),
                state=attempt.state,
                age_hours=round(age, 1),
                why_blocked=note or "агент не может пройти этот шаг сам",
            )
        )
    wait_rows = (
        await session.execute(
            select(TaskWait, Task)
            .join(Task, Task.id == TaskWait.task_id)
            .where(
                Task.created_by == owner_id,
                TaskWait.reason == "owner",
                TaskWait.satisfied.is_(False),
                Task.state == "waiting",
            )
            .order_by(TaskWait.created_at)
            .limit(limit)
        )
    ).all()
    for wait_row, task in wait_rows:
        question = wait_row.question or "задача ждёт решения"
        kind = classify(question)
        if now is None:
            from swarmdeck.services.common import db_now

            now = await db_now(session)
        age = max((now - wait_row.created_at).total_seconds() / 3600.0, 0.0)
        service = (task.goal or "")[:80] or "задача агента"
        actions.append(
            OwnerAction(
                action_id=f"wait:{wait_row.wait_id}",
                kind=kind,
                kind_title=KIND_TITLE[kind],
                priority=KIND_PRIORITY[kind],
                service_name=service,
                title=f"Задача ждёт ответа: {question[:90]}",
                steps=list(wait_row.choices and [
                    f"Вариант: {choice.get('label')}" for choice in wait_row.choices if isinstance(choice, dict)
                ]) or ["Откройте задачу в панели и ответьте на вопрос."],
                url="",
                finding_id=None,
                task_id=str(task.id),
                state="waiting_owner",
                age_hours=round(age, 1),
                why_blocked=question,
            )
        )
    actions.sort(key=lambda item: (item.priority, -item.age_hours))
    return actions


def summary(actions: list[OwnerAction]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    for action in actions:
        by_kind[action.kind_title] = by_kind.get(action.kind_title, 0) + 1
    return {
        "total": len(actions),
        "by_kind": dict(sorted(by_kind.items(), key=lambda pair: -pair[1])),
        "oldest_hours": round(max((action.age_hours for action in actions), default=0.0), 1),
    }
