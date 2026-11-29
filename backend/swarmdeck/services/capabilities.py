"""AGENT-02 / C19: какие capabilities выдаёт сервер по роли (deny-by-default) и какие подроли известны.

Матрица — «что можно выдать в пределах задачи», а не «выдать всё»: пересечение с потолком родителя и политикой владельца
делает сервер при spawn (`dontdo.guards.spawn`). Промпт права не расширяет и не сужает формально. Роли `claim` и `verify`
сюда не входят: их задачи создаёт только доверенный сервис (deny-by-default).

F-07 (ревью 2026-10-17): `browser.act` не входит в матрицу роли browser — действия в браузере (клик/ввод/скачивание)
выдаются не роли, а доверенному источнику задачи: claim-конвейер помечает свои задачи (`claim_finding_id` /
`allow_browser_act`), всё остальное получает только `browser.read` (см. `browser_act_trusted`). Потолок родителя
при spawn срезает `browser.act` в любом случае: ни одна роль с `children.spawn` его не имеет.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from dontdo.guards.spawn import validate_spawn
from swarmdeck.wire.errors import ErrorCode, SwarmError

BASE = ("task.control", "artifact.read", "artifact.write", "journal.read", "children.spawn")
_FREE = ("llm.free",)
ROLE_CAPABILITIES: dict[str, frozenset[str]] = {
    "researcher": frozenset({*BASE, *_FREE, "tools.search", "tools.fetch", "tools.call", "feeds.read", "finding.draft", "report.template"}),
    "finder": frozenset({*BASE, *_FREE, "tools.search", "tools.fetch", "tools.call", "feeds.read", "finding.draft", "report.template"}),
    # браузер — листовая роль: сам подзадач не порождает (иначе читал страницы руками «дочерних» браузеров без конца);
    # `browser.act` сюда НЕ входит (F-07): действия выдаются через `allow_browser_act` по доверенному источнику задачи
    "browser": frozenset({*(c for c in BASE if c != "children.spawn"), *_FREE, "tools.search", "tools.fetch", "browser.read"}),
    # `credential.store` выдаётся не роли, а доверенной claim-задаче (см. browser_act_trusted):
    # сохранение добытого ключа — отдельное право, чтение ключей им не открывается.
    "coder": frozenset({*BASE, *_FREE, "sandbox.exec", "patch.propose", "files.read", "files.write", "shell.exec"}),
    # ревьюер только читает: ни spawn, ни поиска, ни браузера, ни claim; fetch — лишь по ссылкам из проверяемого отчёта
    # рекрутер сам не ищет: цикл скрывает эти действия (`RECRUITER_DELEGATED_ONLY`), а права нужны как потолок детям
    # (ребёнок получает «матрица роли ∩ права родителя»); шире потолка исследователя рекрутер ничего не получает
    "recruiter": frozenset({*BASE, *_FREE, "tools.search", "tools.fetch", "tools.call", "feeds.read", "finding.draft", "report.template"}),
    "reviewer": frozenset({"task.control", "artifact.read", "journal.read", *_FREE, "tools.fetch", "review.template"}),
    # дизайнер — листовая роль: читает заготовку и пишет макеты в артефакты; без сети (tools/browser) и без песочницы,
    # подзадач не порождает; платных инструментов у него нет вовсе (`llm.paid` добавляет только флаг важности владельца)
    "designer": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "files.read", "files.write", "shell.exec"}),
    # сборщик: читает артефакты и журнал, пишет ведомости сборки, гоняет проверки в своей копии;
    # patch.propose не нужен — применяет очередь через services/integrator_queue.py; без deploy и без секретов
    "integrator": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "sandbox.exec", "files.read", "files.write", "shell.exec"}),
    # гонщик тестов — листовая роль: только запуск прогонов в песочнице и ведомости в артефактах;
    # patch.propose НЕТ (классифицирует, не чинит — граница с coder), секретов прода нет
    "qa-runner": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "sandbox.exec", "files.read", "shell.exec"}),
    # librarian — память роя: читает журнал и артефакты; запись файла памяти делает сервис;
    # листовая роль: без spawn и без платных вызовов
    "librarian": frozenset({"task.control", "artifact.read", "journal.read", *_FREE}),
    # чистый кодер — те же права, что у coder (песочница + патчи), но работает без брифинга
    "coder-clean": frozenset({*BASE, *_FREE, "sandbox.exec", "patch.propose", "files.read", "files.write", "shell.exec"}),
    # хозяин стенда тестов: реестр карантина, свежесть PG-шаблона, ведомость; тестов не пишет
    "harness-keeper": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "sandbox.exec"}),
    # ведущий роя: оркестрация цепочек волн (механика), читает отчёты и ведомости
    "roy-master": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "sandbox.exec"}),
    # хозяин арсенала Рамзеса: корпус, бенчмарки, дефолты; секретов не видит (только masked)
    "ramzes-keeper": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "sandbox.exec"}),
    # сторож гигиены: читает логи/диффы/артефакты/черновики, алертит через почтальона;
    # секретов не читает, ничего не меняет
    "sentinel": frozenset({"task.control", "artifact.read", "journal.read", *_FREE}),
    # --- домен геймдев: листовые роли, работают с артефактами ---
    "gd-writer": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    "gd-sound": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    "gd-balancer": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "sandbox.exec"}),
    # --- домен контент ---
    "translator": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    "editor": frozenset({"task.control", "artifact.read", "journal.read", *_FREE}),
    "channel-analyst": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # лекарь: управляет процессами агентов (перезапуск/сужение/смена модели), код не правит
    "fixer": frozenset({"task.control", "artifact.read", "journal.read", *_FREE, "files.read", "files.write", "shell.exec"}),
    # проверяющий ключей: пробы провайдеров (генерация на 1 токен), записи статусов;
    # секретов не читает целиком (только masked/отпечатки), без spawn
    "key-validator": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # хозяин расходников claim: читает пулы/журнал, пишет ведомость; алерты через почтальона
    "pool-keeper": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # приёмщик деплоя: accept-live по чек-листу, отчёт владельцу
    "acceptance": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # документалист: доки по диффам, битые ссылки, дрейф
    "documentalist": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # контентер: черновики постов с гейтами sentinel+reviewer
    "contenter": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # scout — разведчик claim-целей: без finding.draft (не дублирует finder), spawn нет
    "scout": frozenset({*(c for c in BASE if c != "children.spawn"), *_FREE, "tools.search", "tools.fetch", "tools.call", "feeds.read"}),
    # хранитель добытых ключей: читает реестр/журнал, пишет ведомость и пометки статусов;
    # значений секретов не видит (только masked через сервис), без spawn и без сети
    "vault-keeper": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # деплоер: только по одобрению владельца; применяет артефакты сборки, код не пишет
    "deployer": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # хранитель бэкапов: проверка восстановления в изоляции, без доступа к прод-БД
    "backup-keeper": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
    # Находки, три этапа (решение владельца 2026-10-20).
    # researcher — только читает: сеть для сверки первоисточника, без браузера и без регистрации.
    "finding-researcher": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "tools.search", "tools.fetch"}),
    # claimer — идёт и забирает: браузер (формы), сеть, артефакты для скриншотов/выписок.
    "finding-claimer": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "tools.search", "tools.fetch", "browser.act"}),
    # auditor — проверяет результат: тоже браузер (вход и проверка баланса), без права менять.
    "finding-auditor": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE, "tools.fetch", "browser.act"}),
    # Судья действий (решение владельца 2026-10-20): сам ничего не исполняет и не порождает подзадач —
    # читает описание действия и выносит вердикт. Без сети, песочницы и записи: судья не должен
    # оказаться способом обойти тот гейт, который он же и проверяет.
    "action-judge": frozenset({"task.control", "artifact.read", "journal.read", *_FREE}),
    # Аудитор решений: разбирает уже принятые решения (журнал, отчёты, вердикты судьи) и пишет ведомость
    # расхождений. Читает журнал и артефакты, пишет только свой вывод; действий не исполняет.
    "decision-auditor": frozenset({"task.control", "artifact.read", "artifact.write", "journal.read", *_FREE}),
}
SUBROLES: dict[str, frozenset[str]] = {
    "pool-keeper": frozenset(),
    "acceptance": frozenset(),
    "documentalist": frozenset(),
    "contenter": frozenset(),
    "researcher": frozenset({"source-review", "comparison", "verification-services-research"}),
    "finder": frozenset({"source-collector", "offer-parser", "evidence-reviewer", "catalog-curator"}),
    "browser": frozenset({"page-reader", "form-assistant"}),
    "coder": frozenset({"implementation", "test-runner", "patch-author"}),
    "reviewer": frozenset(),
    "recruiter": frozenset(),
    "designer": frozenset({"panel-layout", "mockup", "styling"}),
    "integrator": frozenset(),
    "qa-runner": frozenset(),
    "librarian": frozenset(),
    "scout": frozenset(),
    "vault-keeper": frozenset(),
    "deployer": frozenset(),
    "backup-keeper": frozenset(),
    "coder-clean": frozenset(),
    "harness-keeper": frozenset(),
    "roy-master": frozenset(),
    "ramzes-keeper": frozenset(),
    "sentinel": frozenset(),
    "gd-writer": frozenset(),
    "gd-sound": frozenset(),
    "gd-balancer": frozenset(),
    "translator": frozenset(),
    "editor": frozenset(),
    "channel-analyst": frozenset(),
    "fixer": frozenset(),
    "key-validator": frozenset(),
    "applier": frozenset(),
    "finding-researcher": frozenset(),
    "finding-claimer": frozenset(),
    "finding-auditor": frozenset(),
    "action-judge": frozenset(),
    "decision-auditor": frozenset(),
}
# F-07: действие в браузере — отдельное право вне матрицы ролей; выдаётся только через `browser_act_trusted`
BROWSER_ACT = "browser.act"
CREDENTIAL_STORE = "credential.store"  # сохранить добытый ключ (только claim)
KNOWN_CAPABILITIES = frozenset().union(*ROLE_CAPABILITIES.values()) | {"llm.paid", BROWSER_ACT, CREDENTIAL_STORE}


def browser_act_trusted(params: Mapping[str, Any] | None) -> bool:
    """Доверен ли источник задачи для `browser.act` (F-07).

    Доверие — не текст промпта, а серверная пометка при создании задачи: claim-конвейер ставит
    `claim_finding_id` (и явный `allow_browser_act`), владелец может поставить `allow_browser_act: true` вручную.
    Дети spawn таких params не получают (их params — только `capability_ceiling`), а у ролей с `children.spawn`
    `browser.act` в потолке нет — через подзадачу право не протащить. Retry копирует params исходной задачи,
    поэтому повтор claim-задачи доверие сохраняет.
    """
    data = params or {}
    return bool(data.get("claim_finding_id")) or data.get("allow_browser_act") is True


def resolve_role(role: str) -> str:
    """`auto` пока означает исследователя: безопасная роль без песочницы (предложено; роутер ролей — отдельно)."""
    return "researcher" if role == "auto" else role


def check_subrole(role: str, subrole: str | None) -> None:
    if subrole is not None and subrole not in SUBROLES.get(role, frozenset()):
        raise SwarmError(ErrorCode.validation_error)  # неизвестная подроль отвергается, права не меняются


def grant_for(
    role: str,
    *,
    subrole: str | None = None,
    important: bool = False,
    parent_capabilities: Collection[str] | None = None,
    allow_browser_act: bool = False,
) -> tuple[str, ...]:
    """Capabilities запуска. `llm.paid` — только для «важной» задачи (подсказка допустимости; бюджет и резерв — отдельные гейты,
    → п. B31). Ребёнок получает пересечение с родителем и никогда не расширяет его (→ п. B37).
    `allow_browser_act` — решение планировщика по `browser_act_trusted(params)` задачи (F-07), не по тексту промпта."""
    role = resolve_role(role)
    if role not in ROLE_CAPABILITIES:
        raise SwarmError(ErrorCode.forbidden)
    check_subrole(role, subrole)
    caps = set(ROLE_CAPABILITIES[role])
    if allow_browser_act and role == "browser":
        caps.add(BROWSER_ACT)
        # Тот же доверенный источник, что у browser.act: только claim-задача может
        # положить добытый ключ в хранилище. Чтение ключей право не открывает.
        caps.add(CREDENTIAL_STORE)
    if important:
        caps.add("llm.paid")
    if parent_capabilities is not None:
        caps &= set(parent_capabilities)
        from dontdo.guards.base import GuardViolation
        from swarmdeck.wire.errors import error_from_guard

        try:
            validate_spawn(role=role, parent_capabilities=set(parent_capabilities), child_capabilities=caps)
        except GuardViolation as exc:
            raise error_from_guard(exc) from exc
    return tuple(sorted(caps))
