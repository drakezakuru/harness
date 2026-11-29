"""Обработчик обновлений бота: доступ → разбор кнопки → команда бэкенда → ответ. Транспорт Telegram здесь не нужен:
на вход — `Incoming` и текст/`callback_data`, на выход — `Reply` (текст в HTML, кнопки, что показать).

Простыми словами для владельца: бот показывает меню, создаёт задачу из вашего сообщения, ставит её на паузу/возобновляет/
отменяет и умеет «СТОП ВСЁ» — только с одним коротким подтверждением. Чужие в личке не получают ответа вовсе; в группе — один короткий отказ.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

from dontdo.guards.secrets import find_in_text
from swarmdeck.bot import callbacks as cb
from swarmdeck.bot.access import BotSettings, Incoming, StrangerLedger, Verdict, authorize
from swarmdeck.bot.backend import Backend, BackendError
from swarmdeck.bot.cards import finding_text
from swarmdeck.bot.render import APPROVAL_KIND_RU, Button, chunk, esc

BUTTON_TTL_MIN = 24 * 60
CONFIRM_TTL_MIN = 2  # подтверждение СТОП живёт две минуты: старая кнопка «Да» не должна сработать завтра
GOAL_LIMIT = 3500  # набранный текст (у Telegram свой предел 4096)
FILE_GOAL_LIMIT = 16 * 1024  # текст из файла .txt/.md; в API цель — до 32 КиБ
STALE = ""  # устаревшая кнопка не пишет отдельного сообщения: экран просто заменяется актуальным
REFUSAL = "Здесь команды не принимаются. Напишите мне в личные сообщения."

_HEALTH_RU = {
    "healthy": "работает", "unverified": "не проверен", "transient": "временные сбои", "exhausted": "лимит исчерпан", "dead": "не принят провайдером",
}
_HEALTH_ORDER = ("dead", "exhausted", "transient", "unverified", "healthy")  # от худшего к лучшему
_SOURCE_STATUS_RU = {
    "active": "читается", "session_missing": "нет сессии читателя", "session_revoked": "сессия отозвана", "disabled": "выключен",
}
_JOB_RU = {
    "backup": "Резервная копия", "retention": "Очистка по сроку", "restore_test": "Проверка восстановления",
    "key_expiry_reminder": "Напоминание о ключах",
}
_KEYSCAN_ICON = {"live": "✅", "live-limited": "⚠️", "dead": "❌", "no-funds": "💰", "live-unprobed": "🔑", "unknown": "❔"}
_KEYSCAN_STATUS_RU = {
    "live": "работает", "live-limited": "жив, лимит", "no-funds": "жив, нет средств",
    "live-unprobed": "валиден, проба не та", "dead": "мёртв", "unknown": "не проверен",
}
# порядок показа рабочих: сначала подтверждённо живые (их единицы), потом требующие внимания, в конце ограниченные
_KEYSCAN_USABLE_ORDER = {"live": 0, "live-unprobed": 1, "no-funds": 2, "live-limited": 3}
_STATE_RU = {
    "queued": "в очереди", "starting": "запускается", "running": "работает", "waiting": "ждёт", "paused": "на паузе",
    "done": "готово", "failed": "не удалась", "cancelled": "отменена",
}
_TERMINAL = {"done", "failed", "cancelled"}


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _parsers_state(revision: int) -> tuple[int, int]:
    """Состояние экрана находок из подписанного `revision`: (offset, номер источника). 0 — все источники."""
    return revision & _PARSERS_OFFSET_MASK, revision >> _PARSERS_SOURCE_SHIFT


def _parsers_revision(offset: int, source_index: int) -> int:
    return (max(0, source_index) << _PARSERS_SOURCE_SHIFT) | max(0, offset)


def _parsers_sources(summary: dict) -> list[tuple[str, int]]:
    """Top-3 источника по числу находок (и почты, если их нет в тройке) — подписи кнопок фильтра."""
    raw = summary.get("by_source")
    counts: list[tuple[str, int]] = []
    if isinstance(raw, dict):
        counts = [
            (str(name), count) for name, count in raw.items()
            if isinstance(count, int) and not isinstance(count, bool)
        ]
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("count"), int):
                name = item.get("source", item.get("source_type"))
                if isinstance(name, str):
                    counts.append((name, int(item["count"])))
    counts = [(name, count) for name, count in counts if name]
    counts.sort(key=lambda pair: (-pair[1], pair[0]))
    top = counts[:3]
    if any(name == "mail" for name, _ in top):
        return top
    mail = next((pair for pair in counts if pair[0] == "mail"), None)
    return top + ([mail] if mail else [])


_TASK_ANSWERS = (cb.Action.task_answer_0, cb.Action.task_answer_1, cb.Action.task_answer_2, cb.Action.task_answer_3)
_ANSWER_ACTIONS = frozenset({*_TASK_ANSWERS, cb.Action.task_answer_text, cb.Action.official_add, cb.Action.official_confirm})  # кнопки уведомлений: не привязаны к экрану
_APPROVAL_ACTIONS = frozenset({cb.Action.approval_approve, cb.Action.approval_reject})  # кнопки согласования из уведомления (menu=0)
_MUTATING = frozenset({
    cb.Action.task_pause, cb.Action.task_resume, cb.Action.task_cancel, cb.Action.task_cancel_branch, cb.Action.task_retry,
    cb.Action.system_stop_confirm, cb.Action.system_resume,
    cb.Action.finding_taken, cb.Action.finding_skip, cb.Action.finding_later, cb.Action.finding_favorite,
    cb.Action.profile_run, cb.Action.key_toggle,
    cb.Action.budget_confirm, cb.Action.task_launch,
    cb.Action.claim_trust_confirm, cb.Action.patch_accept_confirm, cb.Action.patch_reject,
    cb.Action.task_answer_0, cb.Action.task_answer_1, cb.Action.task_answer_2, cb.Action.task_answer_3, cb.Action.official_add, cb.Action.official_confirm,
    cb.Action.bridge_create, cb.Action.bridge_enable_confirm, cb.Action.notifications_digest,
    cb.Action.telegram_cancel, cb.Action.telegram_revoke,
    cb.Action.approval_approve, cb.Action.approval_reject,
})
_PATCH_ACTIONS = frozenset({cb.Action.patch_open, cb.Action.patch_accept_ask, cb.Action.patch_accept_confirm, cb.Action.patch_reject})
_FINDING_DECISION = {cb.Action.finding_taken: "taken", cb.Action.finding_skip: "skip", cb.Action.finding_later: "later"}
_FINDING_ACTIONS = frozenset({*_FINDING_DECISION, cb.Action.finding_favorite, cb.Action.finding_open})
LIST_LIMIT = 8
PARSERS_PAGE = LIST_LIMIT  # страница «Находок парсеров»: 8 записей на экран
_PARSERS_SOURCE_SHIFT = 20  # revision подписанной кнопки: младшие 20 бит — offset, старшие — номер источника
_PARSERS_OFFSET_MASK = (1 << _PARSERS_SOURCE_SHIFT) - 1
_PARSERS_VALUE_RU = {"high": "высокая", "medium": "средняя", "low": "низкая"}
_FINDING_DONE = {"taken": "Отмечено: беру сам.", "skip": "Пропущено.", "later": "Отложено."}


@dataclass
class Reply:
    text: str = ""
    rows: list[list[Button]] = field(default_factory=list)
    silent: bool = False  # ничего не отправлять
    toast: str | None = None  # короткое всплывающее уведомление на нажатие кнопки
    delete_input: bool = False

    @property
    def parts(self) -> list[str]:
        return chunk(self.text)


@dataclass
class BotApp:
    settings: BotSettings
    key: bytes
    backend: Backend
    strangers: StrangerLedger = field(default_factory=StrangerLedger)
    active_menu: dict[int, int] = field(default_factory=dict)  # чат → активный экран (устаревшие кнопки не работают)
    _menu_seq: int = 0
    _executed: dict[uuid.UUID, Reply] = field(default_factory=dict)  # выполненные команды → их ответ (повтор нажатия)
    drafts: dict[int, dict] = field(default_factory=dict)  # одна активная редактируемая форма на чат
    _hosts: dict[int, str] = field(default_factory=dict)  # номер кнопки «официальный сайт» → хост (в токен не помещается)
    _host_seq: int = 0

    # ---- вход ---------------------------------------------------------------------------------------

    async def handle(
        self, update: Incoming, *, text: str | None = None, data: str | None = None, today=None, from_file: bool = False
    ) -> Reply:
        verdict = authorize(update, self.settings)
        if verdict is Verdict.silent:
            if today is not None:
                self.strangers.record(today)
            return Reply(silent=True)
        if verdict is Verdict.refuse:
            return Reply(text=esc(REFUSAL))
        assert update.chat_id is not None
        if data is not None:
            return await self._callback(update, data)
        return await self._message(update, text or "", from_file=from_file)

    # ---- экраны -------------------------------------------------------------------------------------

    def _new_menu(self, chat_id: int) -> int:
        self._menu_seq += 1
        self.active_menu[chat_id] = self._menu_seq
        return self._menu_seq

    def _button(self, chat_id: int, label: str, action: cb.Action, *, menu: int, target: uuid.UUID | None = None,
                revision: int = 0, ttl: int = BUTTON_TTL_MIN) -> Button:
        token = cb.encode(
            cb.Callback(action, menu, revision, cb.expiry(ttl), target), key=self.key, chat_id=chat_id
        )
        return Button(label, callback_data=token)

    def main_menu(self, chat_id: int, *, prefix: str = "") -> Reply:
        self.drafts.pop(chat_id, None)
        menu = self._new_menu(chat_id)
        text = (esc(prefix) + "\n\n" if prefix else "") + "<b>swarmdeck</b>\nНапишите задачу текстом — я её поставлю. Роль и важность — через «➕ Новая задача»."
        return Reply(
            text=text,
            rows=[
                [self._button(chat_id, "➕ Новая задача", cb.Action.task_new, menu=menu)],
                [self._button(chat_id, "📋 Задачи", cb.Action.tasks_list, menu=menu),
                 self._button(chat_id, "🎁 Находки", cb.Action.findings_list, menu=menu)],
                [self._button(chat_id, "🔎 Обходы", cb.Action.profiles_list, menu=menu),
                 self._button(chat_id, "💰 Расход", cb.Action.usage_view, menu=menu)],
                [self._button(chat_id, "🔑 Ключи", cb.Action.keys_list, menu=menu),
                 self._button(chat_id, "⚙ Настройка", cb.Action.setup_view, menu=menu)],
                [self._button(chat_id, "💬 Сессии", cb.Action.sessions_list, menu=menu),
                 self._button(chat_id, "✅ Разрешения", cb.Action.approvals_list, menu=menu)],
                [self._button(chat_id, "Система", cb.Action.refresh, menu=menu)],
                [self._button(chat_id, "🛑 СТОП ВСЁ", cb.Action.system_stop_ask, menu=menu)],
            ],
        )

    def _list_screen(self, chat_id: int, title: str, empty: str, entries: list[tuple[str, cb.Action, uuid.UUID, int]]) -> Reply:
        menu = self._new_menu(chat_id)
        rows = [
            [self._button(chat_id, label[:60], action, menu=0 if action is cb.Action.finding_open else menu, target=target, revision=revision)]
            for label, action, target, revision in entries
        ]
        rows.append([self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        return Reply(text=f"<b>{esc(title)}</b>" + ("" if entries else f"\n{esc(empty)}"), rows=rows)

    async def telegram_screen(self, chat_id: int, section: str = "status") -> Reply:
        data = await self.backend.telegram()
        menu = self._new_menu(chat_id)
        lines = ["<b>Telegram / редакция</b>"]
        rows = []
        status = data["status"]
        lines.append("Внешняя отправка: " + ("включена" if status["external_sending"] else "ВЫКЛЮЧЕНА"))
        lines.append("Настройка реестра, маршрутов, персон и media — в панели → Telegram. Согласия — C05.")
        if section == "registry":
            for r in data["registry"][:20]:
                lines.append(esc(f"{r['kind']} · {r['label']} · {'включён' if r['enabled'] else 'выключен'} · {r['id']}"))
        elif section == "drafts":
            for d in data["drafts"][:8]:
                lines.append(esc(f"{d['id']} · v{d['revision']} · {d['status']}\n{d['version']['body'][:500]}"))
        elif section == "queue":
            for q in data["queue"][:12]:
                lines.append(esc(f"{q['id']} · {q['kind']} · {q['state']} · {q['scheduled_at']}"))
                if q["state"] in {"preview", "queued"}:
                    rows.append([self._button(chat_id, "Отменить " + q["id"][:8], cb.Action.telegram_cancel, menu=menu, target=uuid.UUID(q["id"]), revision=q["revision"])])
        elif section == "sources":
            sources = data.get("source_health") or []
            lines.append(f"Каналов-источников: {len(sources)}" if sources else "Источников пока нет: их заводит владелец в панели → Telegram.")
            for item in sources[:20]:
                state = "выключен" if not item["enabled"] else _SOURCE_STATUS_RU.get(item["cursor_status"] or "active", str(item["cursor_status"]))
                parts = [item["label"], state, f"постов {item['posts']}", "последний пост: " + (item["last_observed"] or "нет")[:16].replace("T", " ")]
                if item.get("filtered_share") is not None:
                    parts.append(f"отброшено фильтром {round(item['filtered_share'] * 100)} %")
                if item["paused_until"]:
                    parts.append("пауза до " + item["paused_until"][:16].replace("T", " "))
                if item["last_run_status"] and item["last_run_status"] != "task_created":
                    parts.append("последний обход: " + item["last_run_status"])
                lines.append(esc(" · ".join(parts)))
        elif section == "assignments":
            for a in data["assignments"][:12]:
                lines.append(esc(f"{a['task_id']} · {', '.join(a['actions'])} · {'отозвано' if a['revoked'] else 'активно'}"))
                if not a["revoked"]:
                    rows.append([self._button(chat_id, "Отозвать " + a["id"][:8], cb.Action.telegram_revoke, menu=menu, target=uuid.UUID(a["id"]), revision=a["revision"])])
        else:
            lines.append(esc(f"Реестр: {len(data['registry'])}; черновики: {len(data['drafts'])}; очередь: {len(data['queue'])}; медиа: {len(data['media'])}"))
        rows.extend([[self._button(chat_id, "Реестр", cb.Action.telegram_registry, menu=menu), self._button(chat_id, "Назначения", cb.Action.telegram_assignments, menu=menu)],
                     [self._button(chat_id, "Источники", cb.Action.telegram_sources, menu=menu)],
                     [self._button(chat_id, "Черновики", cb.Action.telegram_drafts, menu=menu), self._button(chat_id, "Очередь", cb.Action.telegram_queue, menu=menu)],
                     [self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]])
        return Reply(text="\n\n".join(lines), rows=rows)

    async def tasks_screen(self, chat_id: int) -> Reply:
        # подзадачи и задачи ревью — внутренняя кухня: в списке только поручения владельца и их доработки (запрашиваем с запасом)
        items = [t for t in await self.backend.tasks(LIST_LIMIT * 4) if t.get("parent_task_id") is None and t["role"] != "reviewer"][:LIST_LIMIT]
        entries = [
            (
                f"{_STATE_RU.get(t['state'], t['state'])} · {(t.get('agent_name') + ' · ' if t.get('agent_name') else '')}{(t.get('goal_preview') or t['role'])[:36]} · {t['task_id'][:8]}",
                cb.Action.task_open, uuid.UUID(t["task_id"]), int(t["revision"]),
            )
            for t in items
        ]
        return self._list_screen(chat_id, "Задачи", "Задач пока нет.", entries)

    async def profiles_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        items = await self.backend.profiles()
        menu = self._new_menu(chat_id)
        rows = [
            [self._button(chat_id, f"▶ {p['name']}"[:60], cb.Action.profile_run, menu=menu, target=uuid.UUID(p["profile_id"]), revision=int(p["revision"]))]
            for p in items if p["enabled"]
        ]
        rows.append([self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        lines = ([esc(prefix)] if prefix else []) + ["<b>Обходы</b>"]
        if not items:
            lines.append("Профилей нет: создайте в панели → Обходы.")
        elif not rows[:-1]:
            lines.append("Все профили выключены.")
        else:
            lines.append("Нажмите на профиль — обход встанет в очередь сейчас.")
        return Reply(text="\n".join(lines), rows=rows)

    async def findings_screen(self, chat_id: int) -> Reply:
        items = await self.backend.findings("new", LIST_LIMIT)
        entries = [
            (f["terms"]["service_name"], cb.Action.finding_open, uuid.UUID(f["finding_id"]), int(f["revision"])) for f in items
        ]
        return self._list_screen(chat_id, "Новые находки", "Новых находок нет.", entries)

    async def usage_screen(self, chat_id: int) -> Reply:
        self.drafts.pop(chat_id, None)
        day, week = await self.backend.usage("24h"), await self.backend.usage("7d")
        menu = self._new_menu(chat_id)
        lines = ["<b>Расход</b>"]
        for title, report in (("За сутки", day), ("За 7 дней", week)):
            totals = report["totals"]
            unknown = int(totals["unknown_cost_count"])
            line = f"{title}: запросов {int(totals['llm_requests'])}, известная стоимость ${esc(str(totals['known_cost_usd']))}"
            lines.append(line + (f", неизвестная стоимость у {unknown}" if unknown else ""))
            if totals.get("tokens_in") is not None:
                lines.append(f"  токены: {int(totals['tokens_in'])} → {int(totals.get('tokens_out') or 0)}")
        top = sorted(week.get("by_model", []), key=lambda m: (-int(m["totals"]["llm_requests"]), str(m["model"])))[:5]
        if top:
            lines.append("<b>Модели за 7 дней</b>")
            lines += [
                f"{esc(str(m['model'] or 'без имени'))}: {int(m['totals']['llm_requests'])} зап., ${esc(str(m['totals']['known_cost_usd']))}" for m in top
            ]
        keys = sorted(
            (a for a in week.get("by_account", []) if a.get("account_ref")),  # расход без подписи ключа в разрез не входит
            key=lambda a: (-int(a["totals"]["llm_requests"]), str(a["account_ref"])),
        )[:5]
        if keys:
            lines.append("<b>Ключи за 7 дней</b>")
            lines += [f"{esc(str(a['account_ref']))}: {int(a['totals']['llm_requests'])} зап., ${esc(str(a['totals']['known_cost_usd']))}" for a in keys]
        if not int(day["totals"]["unknown_cost_count"]) and not int(week["totals"]["unknown_cost_count"]):
            lines.append("Неизвестной стоимости нет.")
        return Reply(text="\n".join(lines), rows=[[self._button(chat_id, "Обновить", cb.Action.usage_view, menu=menu),
                                                     self._button(chat_id, "Лимит", cb.Action.budget_view, menu=menu)],
                                                    [self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]])

    async def budget_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        overview = await self.backend.budget()
        entry = next((s for s in overview.get("scopes", []) if s.get("policy", {}).get("scope") == "paid_global"), None)
        if entry is None:
            self.drafts.pop(chat_id, None)
            return Reply(text=esc(prefix + "Лимит недоступен."), rows=[[self._button(chat_id, "Назад", cb.Action.usage_view, menu=self._new_menu(chat_id)), self._button(chat_id, "Меню", cb.Action.open_menu, menu=self.active_menu[chat_id])]])
        policy = entry["policy"]
        draft = {
            "kind": "budget", "step": "screen", "limit_usd": policy.get("limit"),
            "enabled": bool(policy["enabled"]), "revision": str(policy["revision"]),
        }
        self.drafts[chat_id] = draft
        menu = self._new_menu(chat_id)
        limit = "не задан" if draft["limit_usd"] is None else f"${esc(str(draft['limit_usd']))} USD"
        state = "включён" if draft["enabled"] else "выключен"
        lines = ([esc(prefix)] if prefix else []) + ["<b>Лимит расходов</b>", f"paid_global: {limit}, {state}"]
        rows = [[self._button(chat_id, "Изменить сумму", cb.Action.budget_amount, menu=menu, revision=int(draft["revision"]))]]
        toggle = cb.Action.budget_disable if draft["enabled"] else cb.Action.budget_enable
        rows.append([self._button(chat_id, "Выключить" if draft["enabled"] else "Включить", toggle, menu=menu, revision=int(draft["revision"]))])
        rows.extend([
            [self._button(chat_id, "Назад", cb.Action.usage_view, menu=menu), self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)],
        ])
        return Reply(text="\n".join(lines), rows=rows)

    def _budget_prompt(self, chat_id: int, *, error: str = "") -> Reply:
        draft = self.drafts[chat_id]
        draft["confirm_origin"] = "amount"
        draft["step"] = "amount"
        menu = self._new_menu(chat_id)
        current = "не задан" if draft["limit_usd"] is None else f"${esc(str(draft['limit_usd']))} USD"
        text = (esc(error) + "\n" if error else "") + f"Сейчас: {current}. Введите лимит в USD (например, 25 или 12.50)."
        return Reply(text=text, rows=[[self._button(chat_id, "Назад", cb.Action.budget_view, menu=menu, revision=int(draft["revision"])),
                                      self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]])

    def _budget_confirmation(self, chat_id: int) -> Reply:
        draft = self.drafts[chat_id]
        draft["step"] = "confirm"
        menu = self._new_menu(chat_id)
        limit = "не задан" if draft["limit_usd"] is None else f"${esc(draft['limit_usd'])} USD"
        state = "включён" if draft["enabled"] else "выключен"
        rows = [[self._button(chat_id, "Подтвердить", cb.Action.budget_confirm, menu=menu, revision=int(draft["revision"]))],
                [self._button(chat_id, "Изменить сумму", cb.Action.budget_amount, menu=menu, revision=int(draft["revision"]))],
                [self._button(chat_id, "Включить" if not draft["enabled"] else "Выключить", cb.Action.budget_toggle, menu=menu, revision=int(draft["revision"]))],
                [self._button(chat_id, "Назад", cb.Action.budget_back, menu=menu, revision=int(draft["revision"])),
                 self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]]
        return Reply(text=f"<b>Подтвердите лимит</b>\nСумма: {limit}\nСостояние: {state}", rows=rows)

    def _task_goal_prompt(self, chat_id: int, prefix: str = "") -> Reply:
        draft = self.drafts.get(chat_id)
        if draft is None or draft.get("kind") != "task":
            self.drafts[chat_id] = {"kind": "task", "step": "goal"}
        else:
            draft["step"] = "goal"
        menu = self._new_menu(chat_id)
        return Reply(text=prefix + "Пришлите цель задачи текстом или файлом .txt/.md.", rows=[[self._button(chat_id, "Назад", cb.Action.open_menu, menu=menu),
                                                                                     self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]])

    def _task_roles(self, chat_id: int) -> Reply:
        draft = self.drafts[chat_id]
        draft["step"] = "role"
        menu = self._new_menu(chat_id)
        roles = (("Исследователь (по умолчанию)", cb.Action.task_role_researcher), ("Искатель", cb.Action.task_role_finder),
                 ("Браузерщик", cb.Action.task_role_browser), ("Кодер", cb.Action.task_role_coder),
                 ("Рекрутер (раздаст до 6)", cb.Action.task_role_recruiter))
        rows = [[self._button(chat_id, label, action, menu=menu) for label, action in roles[:2]],
                [self._button(chat_id, label, action, menu=menu) for label, action in roles[2:4]],
                [self._button(chat_id, label, action, menu=menu) for label, action in roles[4:]],
                [self._button(chat_id, "Назад", cb.Action.task_back, menu=menu), self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]]
        return Reply(text=f"<b>Выберите роль</b>\nЦель: {esc(draft['goal'][:500])}", rows=rows)

    def _task_importance(self, chat_id: int) -> Reply:
        draft = self.drafts[chat_id]
        draft["step"] = "important"
        menu = self._new_menu(chat_id)
        return Reply(text="Важная задача? Это влияет на выбор модели.", rows=[
            [self._button(chat_id, "Да", cb.Action.task_important_yes, menu=menu), self._button(chat_id, "Нет", cb.Action.task_important_no, menu=menu)],
            [self._button(chat_id, "Назад", cb.Action.task_back, menu=menu), self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    def _task_preview(self, chat_id: int) -> Reply:
        draft = self.drafts[chat_id]
        draft["step"] = "preview"
        menu = self._new_menu(chat_id)
        role = {"researcher": "исследователь", "finder": "искатель", "browser": "браузерщик", "coder": "кодер", "recruiter": "рекрутер"}[draft["role"]]
        rows = [[self._button(chat_id, "Запустить", cb.Action.task_launch, menu=menu)],
                [self._button(chat_id, "Изменить цель", cb.Action.task_edit_goal, menu=menu),
                 self._button(chat_id, "Изменить роль", cb.Action.task_edit_role, menu=menu)],
                [self._button(chat_id, "Важность", cb.Action.task_edit_important, menu=menu),
                 self._button(chat_id, "Назад", cb.Action.task_back, menu=menu)],
                [self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]]
        return Reply(text=f"<b>Предпросмотр задачи</b>\nЦель: {esc(draft['goal'])}\nРоль: {role}\nВажная: {'да' if draft['important'] else 'нет'}", rows=rows)

    async def keys_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        """Ключи провайдеров: только маски и состояние (секрет бот не видит и не принимает). Кнопка включает или выключает ключ."""
        keys = (await self.backend.credentials())[:LIST_LIMIT]
        by_id = {s["source_id"]: s for s in await self.backend.sources()}
        menu = self._new_menu(chat_id)
        lines = ([esc(prefix)] if prefix else []) + ["<b>Ключи</b>"]
        rows: list[list[Button]] = []
        for key in keys:
            states = [key["technical_health"], *(by_id[i]["technical_health"] for i in key["source_ids"] if i in by_id)]
            worst = min(states, key=lambda h: _HEALTH_ORDER.index(h) if h in _HEALTH_ORDER else 0)
            icon = "⏸" if not key["manual_enabled"] else {"healthy": "✅", "dead": "❌"}.get(worst, "⚠")
            line = f"{icon} {esc(key['provider'])} …{esc(key['mask'])} — {'включён' if key['manual_enabled'] else 'выключен'}, {_HEALTH_RU.get(worst, worst)}"
            if key.get("expires_at"):
                line += f", до {esc(key['expires_at'][:10])}"
            lines.append(line)
            verb = "Выключить" if key["manual_enabled"] else "Включить"
            rows.append([self._button(chat_id, f"{verb} {key['provider']} …{key['mask']}"[:60], cb.Action.key_toggle, menu=menu, target=uuid.UUID(key["credential_id"]), revision=int(key["revision"]))])
        if not keys:
            lines.append("Ключей нет. Добавьте ключ в панели → Ключи (секрет в чат не отправляйте).")
        else:
            lines.append("Добавлять и менять ключи — в панели: секрет в Telegram не передаётся.")
        rows.append([self._button(chat_id, "➕ Мост", cb.Action.bridge_new, menu=menu)])
        rows.append([self._button(chat_id, "🗝 Сканер ключей", cb.Action.keyscan_view, menu=menu)])
        rows.append([self._button(chat_id, "🎁 Находки парсеров", cb.Action.parsers_view, menu=menu)])
        rows.append([self._button(chat_id, "Обновить", cb.Action.keys_list, menu=menu), self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        return Reply(text="\n".join(lines), rows=rows)

    @staticmethod
    def _keyscan_source(source: str) -> str:
        """Источник находки коротко: репозиторий без URL целиком (как в сообщении почтальона keyscan)."""
        short = source.split("/blob/")[0]
        for prefix in ("github:", "grep.app:", "https://", "http://"):
            short = short.replace(prefix, "")
        return short.strip().removeprefix("github.com/") or "источник не указан"

    async def keyscan_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        """Находки сканера ключей: последние живые (маска, статус, источник) и свежие находки.

        Сырых ключей здесь нет и быть не может (B6): журнал keyscan хранит только маски;
        полные ключи — в файлах keys-found на сервере/Desktop владельца.
        """
        data = await self.backend.keyscan_findings(LIST_LIMIT * 4)
        menu = self._new_menu(chat_id)
        lines = ([esc(prefix)] if prefix else []) + ["<b>Сканер ключей</b>"]
        if not data.get("configured"):
            lines.append("Журнал keyscan на сервере не найден: сканер ещё не запускался.")
        else:
            totals = data.get("totals") or {}
            if totals:
                summary = " · ".join(
                    f"{_KEYSCAN_ICON.get(status, '❔')} {_KEYSCAN_STATUS_RU.get(status, status)}: {count}"
                    for status, count in sorted(totals.items(), key=lambda kv: -kv[1])
                )
                lines.append(f"В журнале: {summary}")
            usable = sorted(data.get("usable") or [], key=lambda r: r["ts"], reverse=True)  # свежие первыми
            usable.sort(key=lambda r: _KEYSCAN_USABLE_ORDER.get(r["valid"], 9))  # стабильно: живые выше ограниченных
            if usable:
                lines.append("<b>Рабочие ключи (последние):</b>")
                for row in usable[:12]:
                    when = esc(row["ts"][:16].replace("T", " "))
                    lines.append(
                        f"{_KEYSCAN_ICON.get(row['valid'], '❔')} {esc(row['provider'])} <code>{esc(row['masked'])}</code>"
                        f" — {esc(_KEYSCAN_STATUS_RU.get(row['valid'], row['valid']))}, {when} · {esc(self._keyscan_source(row['source']))}"
                    )
            else:
                lines.append("Рабочих ключей пока нет.")
            recent = (data.get("items") or [])[:8]
            if recent:
                lines.append("<b>Последние находки:</b>")
                for row in recent:
                    when = esc(row["ts"][:16].replace("T", " "))
                    lines.append(
                        f"{_KEYSCAN_ICON.get(row['valid'], '❔')} {esc(row['provider'])} <code>{esc(row['masked'])}</code>"
                        f" — {esc(_KEYSCAN_STATUS_RU.get(row['valid'], row['valid']))}, {when}"
                    )
            lines.append("Полные ключи в Telegram не передаются: они в файлах keys-found (сервер/Desktop).")
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat_id, "Обновить", cb.Action.keyscan_view, menu=menu),
             self._button(chat_id, "🎁 Находки", cb.Action.findings_list, menu=menu)],
            [self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    @staticmethod
    def _parsers_line(item: dict) -> str:
        """Одна находка: маска, ценность и SMTP-вердикт при наличии; excerpt с секретами не печатаем (B6)."""
        title = esc(str(item.get("title") or "без названия")[:120])
        source = esc(str(item.get("source_type") or "?"))
        when = esc(str(item.get("found_at") or "")[:10])
        parts = [f"{source}, {when}"]
        gate = str(item.get("gate") or "")
        if gate:
            parts.append(esc(gate))
        value = str(item.get("value_guess") or "")
        if value:
            parts.append("ценность: " + esc(_PARSERS_VALUE_RU.get(value, value)))
        smtp = str(item.get("smtp") or "")
        if smtp:
            parts.append("SMTP: " + esc(smtp))
        mark = " · 🔑 в посте" if item.get("credentials_in_post") else ""
        return f"• {title} — " + " · ".join(parts) + mark

    async def _parsers_summary(self) -> dict:
        """Сводка нужна только для подписей фильтра: её отсутствие не должно ломать экран находок."""
        reader = getattr(self.backend, "parsers_summary", None)
        if reader is None:
            return {}
        try:
            data = await reader()
        except BackendError:
            return {}
        return data if isinstance(data, dict) else {}

    async def parsers_screen(self, chat_id: int, *, prefix: str = "", offset: int = 0,
                             source_index: int = 0) -> Reply:
        """Находки парсеров предложений постранично (8 на экран), с фильтром по источнику и без excerpt (B6).

        Страница и фильтр едут в подписанном поле `revision` кнопки: `offset | (номер источника << 20)`.
        Кнопки со старым revision=0 открывают первую страницу без фильтра, поэтому прежние сообщения работают.
        """
        summary = await self._parsers_summary()
        sources = _parsers_sources(summary)
        offset = max(0, offset)
        if not 0 <= source_index <= len(sources):
            offset, source_index = 0, 0
        source = sources[source_index - 1][0] if source_index else None
        data = await self.backend.parsers_finds(PARSERS_PAGE, offset=offset, source=source)
        menu = self._new_menu(chat_id)
        heading = "<b>Находки парсеров</b>" + (f" · источник: {esc(source)}" if source else "")
        lines = ([esc(prefix)] if prefix else []) + [heading]
        total = int(data.get("total") or 0) if data.get("configured") else 0
        if not data.get("configured"):
            lines.append("Файл находок парсеров не найден.")
        else:
            items = (data.get("items") or [])[:PARSERS_PAGE]
            shown = f" · показано {offset + 1}–{offset + len(items)}" if items else ""
            lines.append(f"Всего: {total}{shown}")
            for item in items:
                lines.append(self._parsers_line(item))
            if not items:
                lines.append("На этой странице пусто." if offset else "Находок пока нет.")
        rows: list[list[Button]] = []
        nav = []
        if offset > 0:
            nav.append(self._button(chat_id, "⬅ Назад", cb.Action.parsers_view, menu=menu,
                                    revision=_parsers_revision(offset - PARSERS_PAGE, source_index)))
        if data.get("configured") and offset + PARSERS_PAGE < total:
            nav.append(self._button(chat_id, "Ещё ➡", cb.Action.parsers_view, menu=menu,
                                    revision=_parsers_revision(offset + PARSERS_PAGE, source_index)))
        if nav:
            rows.append(nav)
        if sources:
            choices = [("Все источники", 0)]
            choices += [(f"{name} · {count}", index) for index, (name, count) in enumerate(sources, 1)]
            buttons = [self._button(chat_id, ("✓ " if source_index == index else "") + _clip(label, 28),
                                    cb.Action.parsers_view, menu=menu, revision=_parsers_revision(0, index))
                       for label, index in choices]
            rows.append(buttons[:2])
            if len(buttons) > 2:
                rows.append(buttons[2:])
        rows.append([self._button(chat_id, "Обновить", cb.Action.parsers_view, menu=menu,
                                  revision=_parsers_revision(offset, source_index)),
                     self._button(chat_id, "🗝 Сканер ключей", cb.Action.keyscan_view, menu=menu)])
        rows.append([self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        return Reply(text="\n".join(lines), rows=rows)

    async def _bridge_addresses(self, chat: int, *, prefix: str = "") -> Reply:
        urls = await self.backend.bridge_urls()
        menu = self._new_menu(chat)
        rows = [[self._button(chat, url, cb.Action.bridge_address, menu=menu, revision=index)] for index, url in enumerate(urls)]
        rows.append([self._button(chat, "Назад", cb.Action.keys_list, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)])
        lines = ([esc(prefix)] if prefix else []) + ["<b>Подключить мост</b>"]
        lines.append("Выберите разрешённый loopback-адрес:" if urls else "В SWARMDECK_BRIDGE_URLS нет разрешённых адресов моста.")
        return Reply(text="\n".join(lines), rows=rows)

    def _bridge_form(self, chat: int) -> Reply:
        step = self.drafts.get(chat, {}).get("step")
        if step == "label":
            return self._bridge_label_prompt(chat)
        if step == "aliases":
            return self._bridge_alias_prompt(chat)
        if step == "placeholder":
            return self._bridge_placeholder_prompt(chat)
        if step == "preview":
            return self._bridge_preview(chat)
        return self.main_menu(chat, prefix=STALE)

    def _bridge_label_prompt(self, chat: int) -> Reply:
        menu = self._new_menu(chat)
        return Reply(text="<b>Подключить мост</b>\nВведите метку (до 80 символов).", rows=[
            [self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]])

    def _bridge_alias_prompt(self, chat: int) -> Reply:
        menu = self._new_menu(chat)
        return Reply(text="Введите алиасы моделей через запятую (например: fast,reasoning).", rows=[
            [self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]])

    def _bridge_placeholder_prompt(self, chat: int) -> Reply:
        menu = self._new_menu(chat)
        return Reply(text="<b>Ключ-заглушка</b>\nНе отправляйте настоящий ключ. Введите только слово «ЗАГЛУШКА»; сообщение будет удалено.", rows=[
            [self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]])

    def _bridge_preview(self, chat: int, *, delete_input: bool = False) -> Reply:
        draft = self.drafts[chat]
        draft["step"] = "preview"
        menu = self._new_menu(chat)
        rows = [[self._button(chat, "Создать выключенным", cb.Action.bridge_create, menu=menu)],
                [self._button(chat, "Назад", cb.Action.keys_list, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]]
        text = ("Заглушка принята; это не действующий ключ.\n" if delete_input else "")
        text += f"<b>Предпросмотр моста</b>\nАдрес: <code>{esc(draft['base_url'])}</code>\nМетка: {esc(draft['label'])}\nАлиасы: {esc(', '.join(draft['aliases']))}\nКлюч: заглушка (секреты не принимаются)"
        return Reply(text=text, rows=rows, delete_input=delete_input)

    async def _bridge_created(self, chat: int, *, prefix: str = "") -> Reply:
        draft = self.drafts.get(chat, {})
        menu = self._new_menu(chat)
        lines = ([esc(prefix)] if prefix else []) + ["<b>Мост создан и выключен.</b>",
            f"Адрес: <code>{esc(draft.get('base_url', ''))}</code>",
            "Проверка до включения не выполнена; заглушка не заменяет настоящий ключ.",
            "Замените заглушку в панели → Ключи, затем подтвердите включение."]
        rows = [[self._button(chat, "Включить…", cb.Action.bridge_enable_ask, menu=menu)],
                [self._button(chat, "Ключи", cb.Action.keys_list, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]]
        return Reply(text="\n".join(lines), rows=rows)

    @staticmethod
    def _minute_local(utc_minute: int, offset: int) -> str:
        minute = (int(utc_minute) + offset) % 1440
        return f"{minute // 60:02d}:{minute % 60:02d}"

    async def services_screen(self, chat: int, *, prefix: str = "") -> Reply:
        """Службы и мосты сервера: только чтение (состояние и счётчики пула; идентификаторов ключей бэкенд не отдаёт)."""
        data = await self.backend.services()
        menu = self._new_menu(chat)
        icons = {"ok": "✅", "degraded": "⚠", "down": "❌"}
        lines = ([esc(prefix)] if prefix else []) + ["<b>Службы и мосты</b>"]
        if not data.get("configured"):
            lines.append("Список служб на сервере не настроен.")
        for item in data.get("items", [])[:30]:
            details = item.get("details") or {}
            extra = f" — ключей {details['alive']} из {details['total']}" if "alive" in details and "total" in details else ""
            lines.append(f"{icons.get(item['state'], '❌')} {esc(item['title'])}{esc(extra)}")
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat, "Обновить", cb.Action.services_view, menu=menu)],
            [self._button(chat, "Назад", cb.Action.refresh, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    async def patches_screen(self, chat: int, *, prefix: str = "") -> Reply:
        """Патчи агентов (B9): список и принятие. Принятие патча не применяет его и не выкладывает (→ п. B41)."""
        items = (await self.backend.patches())[:LIST_LIMIT]
        menu = self._new_menu(chat)
        icon = {"proposed": "🟡", "accepted": "✅", "rejected": "✖"}
        lines = ([esc(prefix)] if prefix else []) + ["<b>Патчи агентов</b>"]
        rows: list[list[Button]] = []
        for item in items:
            lines.append(f"{icon.get(item['state'], '•')} {esc(_clip(item['summary'], 80))} (+{item['additions']}/−{item['deletions']}, файлов {len(item['files'])})")
            rows.append([self._button(chat, _clip(f"{icon.get(item['state'], '•')} {item['summary']}", 50), cb.Action.patch_open, menu=menu,
                                      target=uuid.UUID(item["patch_id"]), revision=int(item["revision"]))])
        if not items:
            lines.append("Патчей нет.")
        rows.append([self._button(chat, "Обновить", cb.Action.patches_view, menu=menu),
                     self._button(chat, "Назад", cb.Action.refresh, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)])
        return Reply(text="\n".join(lines), rows=rows)

    def _patch_lines(self, patch: dict) -> list[str]:
        state = {"proposed": "ждёт решения", "accepted": "принят", "rejected": "отклонён"}.get(patch["state"], esc(str(patch["state"])))
        lines = [f"<b>{esc(_clip(patch['summary'], 200))}</b>", f"Состояние: {state}", f"База: {esc(patch['base_label'])}",
                 f"Контрольная сумма: <code>{esc(patch['digest'][:23])}…</code>", f"Изменений: +{patch['additions']} / −{patch['deletions']}"]
        check = (patch.get("base_check") or {}).get("state")
        if check:
            lines.append({"applies": "Ложится на текущую базу: да", "conflict": "Ложится на текущую базу: НЕТ — база изменилась, нужен свежий патч"}.get(check, "Ложится на текущую базу: не проверено"))
        for file in patch["files"][:10]:
            lines.append(f"  {esc(file['path'])} (+{file['additions']}/−{file['deletions']})")
        if len(patch["files"]) > 10:
            lines.append(f"  …и ещё {len(patch['files']) - 10} файл(ов)")
        return lines

    def patch_screen(self, chat: int, patch: dict, *, prefix: str = "") -> Reply:
        menu = self._new_menu(chat)
        target, revision = uuid.UUID(patch["patch_id"]), int(patch["revision"])
        lines = ([esc(prefix)] if prefix else []) + self._patch_lines(patch) + ["Принять патч — не значит выложить его: выкладка требует отдельного согласия."]
        rows: list[list[Button]] = []
        if patch["state"] == "proposed":
            rows.append([self._button(chat, "Принять…", cb.Action.patch_accept_ask, menu=menu, target=target, revision=revision),
                         self._button(chat, "Отклонить", cb.Action.patch_reject, menu=menu, target=target, revision=revision)])
        rows.append([self._button(chat, "К списку", cb.Action.patches_view, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)])
        return Reply(text="\n".join(lines), rows=rows)

    def _patch_confirmation(self, chat: int, patch: dict) -> Reply:
        menu = self._new_menu(chat)
        target, revision = uuid.UUID(patch["patch_id"]), int(patch["revision"])
        lines = ["<b>Принять этот патч?</b>", *self._patch_lines(patch), "Будет принят ровно этот набор изменений. Патч не применяется и не выкладывается."]
        rows = [[self._button(chat, "Да, принять", cb.Action.patch_accept_confirm, menu=menu, target=target, revision=revision)],
                [self._button(chat, "Назад", cb.Action.patch_open, menu=menu, target=target, revision=revision)]]
        return Reply(text="\n".join(lines), rows=rows)

    async def verify_screen(self, chat: int, *, prefix: str = "") -> Reply:
        """Сверка моделей (C11): только чтение. Запускает и меняет маршруты владелец в панели; результат — приблизительный сигнал."""
        requests = (await self.backend.verify_requests())[:3]
        menu = self._new_menu(chat)
        state_ru = {"queued": "в очереди", "running": "идёт", "completed": "завершена", "failed": "не удалась"}
        verdict_ru = {"resembles": "похоже", "discrepancies": "есть расхождения", "insufficient_evidence": "недостаточно данных"}
        lines = ([esc(prefix)] if prefix else []) + ["<b>Сверка моделей</b>", "Приблизительный сигнал, не доказательство. Запуск и решения — в панели → Проверка."]
        if not requests:
            lines.append("Сверок ещё не было.")
        for item in requests:
            lines.append(f"{esc(str(item['created_at'])[:16].replace('T', ' '))} UTC — {state_ru.get(item['state'], esc(str(item['state'])))}")
            for check in ((item.get("report") or {}).get("per_source") or [])[:6]:
                reported = f", ответил: {esc(str(check['reported_model']))}" if check.get("reported_model") else ""
                lines.append(f"  {esc(str(check['alias']))}: {verdict_ru.get(check['verdict'], esc(str(check['verdict'])))}{reported}")
            if item.get("error"):
                lines.append(f"  ошибка: {esc(str(item['error']))}")
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat, "Обновить", cb.Action.verify_view, menu=menu)],
            [self._button(chat, "Назад", cb.Action.refresh, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    async def notifications_screen(self, chat: int, *, prefix: str = "") -> Reply:
        settings = await self.backend.notifications()
        start, end = settings["quiet_start_utc_minute"], settings["quiet_end_utc_minute"]
        offset = int(settings["owner_utc_offset_minutes"])
        zone = f"UTC{'+' if offset >= 0 else '-'}{abs(offset) // 60:02d}:{abs(offset) % 60:02d}"
        quiet = "выключены" if start is None else f"{self._minute_local(start, offset)}–{self._minute_local(end, offset)} {zone}"
        menu = self._new_menu(chat)
        lines = ([esc(prefix)] if prefix else []) + ["<b>Уведомления</b>", f"Тихие часы: {esc(quiet)} (хранятся в UTC).",
            f"Дайджест обычных событий: {'включён' if settings['digest_enabled'] else 'выключен'} (интервал 15 минут).",
            "Срочные согласования, пауза системы и подтверждённые находки с оценкой ≥ 7 приходят сразу."]
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat, "Настроить тихие часы", cb.Action.notifications_quiet, menu=menu, revision=int(settings["revision"]))],
            [self._button(chat, "Переключить дайджест", cb.Action.notifications_digest, menu=menu, revision=int(settings["revision"]))],
            [self._button(chat, "Назад", cb.Action.refresh, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    async def _save_quiet_hours(self, chat: int, value: str) -> Reply:
        settings = await self.backend.notifications()
        offset = int(settings["owner_utc_offset_minutes"])
        if value.casefold() == "off":
            start = end = None
        else:
            match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})(?:\s+UTC([+-])(\d{1,2})(?::(\d{2}))?)?", value, re.IGNORECASE)
            if match is None:
                return Reply(text="Введите HH:MM-HH:MM UTC+3 (или UTC+03:00); чтобы отключить — off.")
            sh, sm, eh, em = (int(match.group(i)) for i in range(1, 5))
            if sh > 23 or eh > 23 or sm > 59 or em > 59:
                return Reply(text="Время должно быть в формате 00:00–23:59.")
            if match.group(5):
                hours, minutes = int(match.group(6)), int(match.group(7) or 0)
                if hours > 14 or minutes > 59 or (hours == 14 and minutes != 0):
                    return Reply(text="Смещение UTC должно быть от −12:00 до +14:00.")
                offset = (1 if match.group(5) == "+" else -1) * (hours * 60 + minutes)
            start, end = (sh * 60 + sm - offset) % 1440, (eh * 60 + em - offset) % 1440
            if start == end:
                return Reply(text="Начало и конец тихих часов должны различаться.")
        try:
            await self.backend.notifications_patch(values={"quiet_start_utc_minute": start, "quiet_end_utc_minute": end,
                "owner_utc_offset_minutes": offset, "digest_enabled": settings["digest_enabled"]},
                revision=str(settings["revision"]), command_id=uuid.uuid4())
        except BackendError as error:
            return await self.notifications_screen(chat, prefix=self._error_text(error))
        self.drafts.pop(chat, None)
        return await self.notifications_screen(chat, prefix="Тихие часы сохранены.")

    async def setup_screen(self, chat_id: int) -> Reply:
        """Чек-лист первого запуска: что уже настроено и что осталось. Только показывает, ничего не включает."""
        items = await self.backend.setup()
        menu = self._new_menu(chat_id)
        left = [i for i in items if not i["done"]]
        lines = ["<b>Настройка</b>", "Всё настроено." if not left else f"Осталось: {len(left)} из {len(items)}."]
        for item in items:
            lines.append(f"{'✅' if item['done'] else '⬜'} {esc(item['title'])}")
            if not item["done"]:
                lines.append(f"    {esc(item['hint'])}")
        if left:
            lines.append("Подключать ключи, источники и сайты удобнее в панели.")
        return Reply(text="\n".join(lines), rows=[[self._button(chat_id, "Обновить", cb.Action.setup_view, menu=menu),
                                                     self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)]])

    async def system_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        snapshot = await self.backend.system()
        menu = self._new_menu(chat_id)
        barrier = snapshot.get("stop_barrier")
        lines = [esc(prefix)] if prefix else []
        if barrier is None:
            lines.append("Система работает." if not snapshot["paused"] else "Система на паузе.")
            rows = [[self._button(chat_id, "🛑 СТОП ВСЁ", cb.Action.system_stop_ask, menu=menu)]]
        else:
            state = {"requested": "остановка запрошена", "in_progress": "останавливается", "stopped": "всё остановлено",
                     "degraded": "остановка не подтверждена полностью"}[barrier["state"]]
            lines.append(f"<b>СТОП:</b> {esc(state)}.")
            rows = []
            if barrier["state"] == "stopped":
                rows.append([self._button(chat_id, "Снять СТОП", cb.Action.system_resume, menu=menu,
                                          target=uuid.UUID(barrier["barrier_id"]), revision=int(snapshot["revision"]))])
        lines += await self._jobs_lines()
        rows.append([self._button(chat_id, "Доверие к claim", cb.Action.claim_trust_view, menu=menu),
                     self._button(chat_id, "Модели", cb.Action.models_view, menu=menu)])
        rows.append([self._button(chat_id, "Уведомления", cb.Action.notifications_view, menu=menu),
                     self._button(chat_id, "Службы", cb.Action.services_view, menu=menu)])
        rows.append([self._button(chat_id, "Сверка моделей", cb.Action.verify_view, menu=menu),
                     self._button(chat_id, "Патчи агентов", cb.Action.patches_view, menu=menu)])
        rows.append([self._button(chat_id, "Telegram / редакция", cb.Action.telegram_view, menu=menu)])
        rows.append([self._button(chat_id, "Обновить", cb.Action.refresh, menu=menu)])
        return Reply(text="\n".join(lines), rows=rows)

    async def claim_trust_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        self.drafts.pop(chat_id, None)
        setting = await self.backend.claim_trust()
        mode, revision = setting["mode"], str(setting["revision"])
        menu = self._new_menu(chat_id)
        lines = ([esc(prefix)] if prefix else []) + ["<b>Доверие к claim</b>"]
        lines.append(f"Режим: <b>{'авто' if mode == 'auto' else 'подтверждение'}</b>.")
        if mode == "auto":
            lines.append("Авто — claim выполняется автоматически, включая офферы с картой и капчей (канон 2026-10-15).")
        target_mode = "confirm" if mode == "auto" else "auto"
        action = cb.Action.claim_trust_choose_confirm if target_mode == "confirm" else cb.Action.claim_trust_choose_auto
        label = "Включить подтверждение" if target_mode == "confirm" else "Включить авто"
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat_id, label, action, menu=menu, revision=int(revision))],
            [self._button(chat_id, "Система", cb.Action.refresh, menu=menu),
             self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    def _claim_trust_confirmation(self, chat_id: int, mode: str, revision: str) -> Reply:
        self.drafts[chat_id] = {"kind": "claim_trust", "step": "confirm", "mode": mode, "revision": revision}
        menu = self._new_menu(chat_id)
        label = "авто" if mode == "auto" else "подтверждение"
        lines = [f"<b>Подтвердите смену режима claim на «{label}»</b>"]
        if mode == "auto":
            lines.append("Claim автоматический, включая карту и капчу (канон 2026-10-15).")
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat_id, "Подтвердить", cb.Action.claim_trust_confirm, menu=menu, revision=int(revision))],
            [self._button(chat_id, "Назад", cb.Action.claim_trust_back, menu=menu, revision=int(revision))],
        ])

    async def models_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        self.drafts.pop(chat_id, None)
        credentials = await self.backend.credentials()
        sources = await self.backend.sources()
        credential_by_source = {
            source_id: credential
            for credential in credentials
            for source_id in credential.get("source_ids", [])
        }
        lines = ([esc(prefix)] if prefix else []) + ["<b>Модели шлюза</b>"]
        entries: list[tuple[str, str, str]] = []
        for source in sources:
            source_id = str(source.get("source_id", ""))
            credential = credential_by_source.get(source_id)
            source_health = str(source.get("technical_health", "unverified"))
            credential_health = str(credential.get("technical_health", "unverified")) if credential else "unverified"
            breaker = source.get("breaker", "unknown")
            available = (
                bool(source.get("manual_enabled")) and bool(credential and credential.get("manual_enabled"))
                and credential_health == "healthy" and source_health in {"healthy", "transient"}
                and breaker in {"closed", "probe_ready"}
            )
            source_label = source_id[:8] or "неизвестно"
            state = (
                f"источник {_HEALTH_RU.get(source_health, source_health)}, "
                f"ключ {_HEALTH_RU.get(credential_health, credential_health)}"
                f"; {'доступен' if available else 'не доступен'}"
            )
            entries.extend((str(alias), source_label, state) for alias in source.get("model_aliases", []))
        if not entries:
            lines.append("Алиасов моделей нет.")
        else:
            for alias, source_label, state in sorted(entries):
                lines.append(f"<code>{esc(alias)}</code> — источник {esc(source_label)}: {esc(state)}.")
        menu = self._new_menu(chat_id)
        return Reply(text="\n".join(lines), rows=[
            [self._button(chat_id, "Обновить", cb.Action.models_view, menu=menu)],
            [self._button(chat_id, "Система", cb.Action.refresh, menu=menu),
             self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)],
        ])

    async def _jobs_lines(self) -> list[str]:
        """Итог последних запусков фоновых задач: бэкап, очистка, проверка восстановления. Побочный блок: сбой чтения экран не ломает."""
        try:
            jobs = await self.backend.jobs()
        except Exception:  # noqa: BLE001
            return []
        lines: list[str] = []
        for job in jobs:
            if job["name"] == "source_sweep" or not job["enabled"]:
                continue
            run = job["last_run"]
            mark, word = ("⏳", "ещё не запускалась") if run is None else {
                "succeeded": ("✅", "успешно"), "claimed": ("⏳", "выполняется"), "failed": ("⚠", "сбой"),
            }.get(run["status"], ("⚠", "результат неизвестен"))
            lines.append(f"{mark} {esc(_JOB_RU.get(job['name'], job['name']))}: {word}")
        failed_sweeps = sum(1 for j in jobs if j["name"] == "source_sweep" and j["enabled"] and j["last_run"] and j["last_run"]["status"] == "failed")
        if failed_sweeps:
            lines.append(f"⚠ Обходы, закончившиеся сбоем: {failed_sweeps}")
        return ["<b>Фоновые задачи</b>", *lines] if lines else []

    def task_card(self, chat_id: int, snapshot: dict, *, prefix: str = "") -> Reply:
        menu = self._new_menu(chat_id)
        task_id, state = uuid.UUID(snapshot["task_id"]), snapshot["state"]
        revision = int(snapshot["revision"])
        lines = [esc(prefix)] if prefix else []
        agent = f"{snapshot['agent_name']} · " if snapshot.get("agent_name") else ""
        lines.append(f"<b>Задача</b> {esc(snapshot['task_id'][:8])} · {esc(agent)}{esc(snapshot['role'])}")
        if snapshot.get("goal_preview"):
            lines.append(f"Цель: {esc(snapshot['goal_preview'])}")
        lines.append(f"Состояние: {esc(_STATE_RU.get(state, state))}" + (" (завис?)" if snapshot["watchdog"] == "hung" else ""))
        row: list[Button] = []
        if state not in _TERMINAL:
            if state == "paused":
                row.append(self._button(chat_id, "▶ Возобновить", cb.Action.task_resume, menu=menu, target=task_id, revision=revision))
            else:
                row.append(self._button(chat_id, "⏸ Пауза", cb.Action.task_pause, menu=menu, target=task_id, revision=revision))
            row.append(self._button(chat_id, "✖ Отменить", cb.Action.task_cancel, menu=menu, target=task_id, revision=revision))
        elif state in {"failed", "cancelled"}:
            row.append(self._button(chat_id, "↻ Повторить", cb.Action.task_retry, menu=menu, target=task_id, revision=revision))
        rows = [row] if row else []
        rows.append([self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        return Reply(text="\n".join(lines), rows=rows)

    async def task_card_with_result(self, chat_id: int, snapshot: dict, *, prefix: str = "") -> Reply:
        """Карточка задачи; у завершённой — ещё и итог (краткое резюме, ограничения, число файлов). Сбой чтения итога карточку не ломает."""
        reply = self.task_card(chat_id, snapshot, prefix=prefix)
        if snapshot["state"] == "waiting" and (snapshot.get("wait") or {}).get("reason") == "owner":
            return await self._question_card(chat_id, snapshot, reply)
        if snapshot["state"] not in _TERMINAL:
            return reply
        try:
            result = await self.backend.task_result(uuid.UUID(snapshot["task_id"]))
        except BackendError:
            return reply
        if not result:
            return reply
        lines = [f"<b>Итог:</b> {esc(_clip(str(result.get('summary', '')), 2800))}"]
        if result.get("reason"):
            lines.append(f"Причина: {esc(_clip(str(result['reason']), 300))}")
        for item in list(result.get("limitations") or [])[:3]:
            lines.append(f"• {esc(_clip(str(item), 250))}")
        if result.get("artifact_ids"):
            lines.append(f"Файлов: {len(result['artifact_ids'])} (скачать — в панели → Файлы).")
        return Reply(text=reply.text + "\n\n" + "\n".join(lines), rows=reply.rows)

    async def _question_card(self, chat_id: int, snapshot: dict, base: Reply) -> Reply:
        """Задача ждёт ответа владельца: вопрос агента, кнопки с вариантами и «ответить текстом»."""
        try:
            question = await self.backend.task_question(uuid.UUID(snapshot["task_id"]))
        except BackendError:
            return base
        if not question:
            return base
        text = base.text + f"\n\n<b>Вопрос агента:</b> {esc(_clip(question['question'], 1500))}"
        rows = self.question_rows(chat_id, uuid.UUID(snapshot["task_id"]), int(snapshot["revision"]), question, menu=self.active_menu[chat_id])
        return Reply(text=text, rows=[*rows, *base.rows])

    def official_rows(self, chat_id: int, hosts: list[str]) -> list[list[Button]]:
        """Кнопки «считать официальным» под карточкой находки. Хост в токен не помещается: он хранится в памяти процесса (после перезапуска кнопка устареет)."""
        rows = []
        for host in hosts[:2]:
            self._host_seq += 1
            self._hosts[self._host_seq] = host
            while len(self._hosts) > 200:
                self._hosts.pop(next(iter(self._hosts)))
            rows.append([self._button(chat_id, f"✔ Официальный сайт: {host}"[:60], cb.Action.official_add, menu=0, revision=self._host_seq)])
        return rows

    def question_rows(self, chat_id: int, task_id: uuid.UUID, revision: int, question: dict, *, menu: int = 0) -> list[list[Button]]:
        """Кнопки ответа на вопрос агента. В уведомлении (menu=0) они не привязаны к экрану; устаревшую ревизию отсекает сервер."""
        rows = [[self._button(chat_id, _clip(choice["label"], 40), action, menu=menu, target=task_id, revision=revision)]
                for choice, action in zip(question["choices"][:4], _TASK_ANSWERS, strict=False)]
        rows.append([self._button(chat_id, "✍ Ответить текстом", cb.Action.task_answer_text, menu=menu, target=task_id, revision=revision)])
        return rows

    async def _submit_answer(self, chat: int, task_id: uuid.UUID, revision: int, command: uuid.UUID, *, index: int | None, text: str | None) -> Reply:
        question = await self.backend.task_question(task_id)
        if not question:
            return await self.task_card_with_result(chat, await self.backend.task(task_id), prefix="Вопрос уже закрыт.")
        choice_id = None
        if index is not None:
            if index >= len(question["choices"]):
                return await self.task_card_with_result(chat, await self.backend.task(task_id), prefix=STALE)
            choice_id = question["choices"][index]["choice_id"]
        payload = {"question_id": question["question_id"], "choice_id": choice_id, "text": None if index is not None else text}
        await self.backend.task_action(task_id, "answer", revision=str(revision), command_id=command, payload=payload)
        return await self.task_card_with_result(chat, await self.backend.task(task_id), prefix="Ответ отправлен.")

    def finding_rows(self, chat_id: int, finding_id: uuid.UUID, revision: int, *, status: str, favorite: bool) -> list[list[Button]]:
        """Кнопки карточки находки. Карточка не привязана к экрану (menu=0): новое меню её кнопки не гасит, а устаревшую ревизию
        отсекает сервер. «Беру сам» — отметка владельца; claim при этом автоматический (канон 2026-10-15)."""
        def make(label: str, action: cb.Action) -> Button:
            return self._button(chat_id, label, action, menu=0, target=finding_id, revision=revision)

        rows: list[list[Button]] = []
        if status in ("new", "later"):
            rows.append([make("✋ Беру сам", cb.Action.finding_taken), make("✖ Пропустить", cb.Action.finding_skip)])
            if status == "new":
                rows.append([make("⏳ Позже", cb.Action.finding_later)])
        rows.append([make("☆ Из избранного" if favorite else "★ В избранное", cb.Action.finding_favorite)])
        return rows

    def finding_card(self, chat_id: int, card: dict, *, prefix: str = "") -> Reply:
        rows = self.finding_rows(
            chat_id, uuid.UUID(card["finding_id"]), int(card["revision"]), status=card["status"], favorite=bool(card["favorite"])
        )
        return Reply(text=finding_text(card, prefix=prefix), rows=rows)

    # ---- сессии и согласования (шаг 2b) ---------------------------------------------------------------

    def approval_rows(self, chat_id: int, approval: dict, *, menu: int = 0) -> list[list[Button]]:
        """«Разрешить/Запретить» под карточкой согласования.

        В уведомлении `menu=0`: кнопка не привязана к экрану и живёт после
        смены меню, а устаревшую ревизию отсекает сервер (`stale_revision`).
        """
        approval_id = uuid.UUID(str(approval["approval_id"]))
        revision = int(str(approval.get("revision") or "0"))
        short = str(approval_id)[-4:]  # два согласования подряд не должны сливаться в одинаковые кнопки
        return [[
            self._button(chat_id, f"✅ Разрешить · {short}", cb.Action.approval_approve, menu=menu, target=approval_id, revision=revision),
            self._button(chat_id, f"🚫 Запретить · {short}", cb.Action.approval_reject, menu=menu, target=approval_id, revision=revision),
        ]]

    async def approvals_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        items = await self.backend.approvals("pending", LIST_LIMIT)
        menu = self._new_menu(chat_id)
        lines = ["<b>Ожидают согласия</b>"]
        rows: list[list[Button]] = []
        for item in items[:LIST_LIMIT]:
            kind = APPROVAL_KIND_RU.get(str(item.get("action_kind")), str(item.get("action_kind") or "?"))
            target = item.get("target_ref") or {}
            short = str(target.get("id") or "")[:8]
            expires = str(item.get("expires_at") or "")[5:16].replace("T", " ")
            lines.append(f"• {esc(kind)} · <code>{esc(short)}</code> · до {esc(expires)}")
            rows.extend(self.approval_rows(chat_id, item, menu=menu))
        if not items:
            lines.append("Ничего не ждёт решения.")
        rows.append([self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        text = (esc(prefix) + "\n\n" if prefix else "") + "\n".join(lines)
        return Reply(text=text, rows=rows)

    async def sessions_screen(self, chat_id: int, *, prefix: str = "") -> Reply:
        items = await self.backend.sessions(LIST_LIMIT, archive="all")
        try:
            current = await self.backend.current_session()
        except BackendError:
            current = None  # выбор — подсказка, а не условие экрана
        menu = self._new_menu(chat_id)
        lines = ["<b>Сессии</b>"]
        rows: list[list[Button]] = []
        # Подписи кнопок должны различаться: у владельца четыре сессии с одной
        # и той же первой фразой (08.11.2026), и «Разговор» ×4 — не выбор.
        labels: list[str] = []
        for item in items[:LIST_LIMIT]:
            title = _clip(self._session_label(item), 30)
            when = str(item.get("latest_activity_at") or item.get("created_at") or "")[5:16].replace("T", " ")
            labels.append(f"{title} · {when}" if when else title)
        seen: dict[str, int] = {}
        for label in labels:
            seen[label] = seen.get(label, 0) + 1
        for item, label in zip(items[:LIST_LIMIT], labels, strict=False):
            session_id = uuid.UUID(str(item["session_id"]))
            mark = "✅ " if current == session_id else ""
            if seen[label] > 1:  # одна минута на два разговора — добавляем короткий id
                label = f"{label} · {str(session_id)[-4:]}"
            lines.append(f"{mark}{esc(label)}")
            rows.append([self._button(chat_id, f"{mark}{label}"[:60], cb.Action.session_open, menu=menu, target=session_id)])
        if not items:
            lines.append("Сессий пока нет — создайте её в панели → Чат.")
        rows.append([self._button(chat_id, "✅ Разрешения", cb.Action.approvals_list, menu=menu)])
        rows.append([self._button(chat_id, "Меню", cb.Action.open_menu, menu=menu)])
        text = (esc(prefix) + "\n\n" if prefix else "") + "\n".join(lines)
        return Reply(text=text, rows=rows)

    async def session_screen(self, chat_id: int, session_id: uuid.UUID, *, prefix: str = "") -> Reply:
        """Карточка сессии: последние сообщения и кнопки. Открытие запоминает выбор для панели."""
        try:
            await self.backend.set_current_session(session_id)
        except BackendError:
            pass  # выбор сессии — удобство; из-за него карточку не ломаем
        title = await self._session_title(session_id)
        page = await self.backend.session_messages(session_id, 8)
        messages = list(page.get("messages") or [])
        menu = self._new_menu(chat_id)
        lines = [f"<b>{esc(title)}</b>"]
        for message in messages:
            author = {"owner": "Вы", "conductor": "Агент", "system": "Система"}.get(str(message.get("author")), "?")
            when = str(message.get("created_at") or "")[5:16].replace("T", " ")
            body = _clip(str(message.get("content") or "").replace("\n", " "), 300)
            lines.append(f"<b>{esc(author)}</b> · {esc(when)}\n{esc(body)}")
        if not messages:
            lines.append("Сообщений пока нет.")
        rows = [
            [self._button(chat_id, "✍ Написать", cb.Action.session_write, menu=menu, target=session_id),
             self._button(chat_id, "🔄 Обновить", cb.Action.session_refresh, menu=menu, target=session_id)],
            [self._button(chat_id, "К списку", cb.Action.sessions_list, menu=menu)],
        ]
        text = (esc(prefix) + "\n\n" if prefix else "") + "\n\n".join(lines)
        return Reply(text=text, rows=rows)

    @staticmethod
    def _session_label(item: dict) -> str:
        """Название или понятная замена: у старых сессий название пустое («Без названия» ×8, 08.11.2026)."""
        title = str(item.get("title") or "").strip()
        return title or "Сессия"

    async def _session_title(self, session_id: uuid.UUID) -> str:
        """У API нет чтения одной сессии: название ищем в списке (50 последних со всеми архивными)."""
        try:
            items = await self.backend.sessions(50, archive="all")
        except BackendError:
            return "Сессия"
        for item in items:
            if str(item.get("session_id")) == str(session_id):
                return self._session_label(item)
        return "Сессия"

    def _session_write_prompt(self, chat_id: int, session_id: uuid.UUID) -> Reply:
        menu = self._new_menu(chat_id)
        return Reply(
            text="<b>Сообщение в сессию</b>\nНапишите текст одним сообщением. Ответ агента появится позже — «🔄 Обновить».",
            rows=[[self._button(chat_id, "Отмена", cb.Action.session_open, menu=menu, target=session_id)]],
        )

    # ---- сообщения ----------------------------------------------------------------------------------

    async def _message(self, update: Incoming, text: str, *, from_file: bool = False) -> Reply:
        chat = update.chat_id
        assert chat is not None
        stripped = text.strip()
        if stripped in {"/start", "/menu"}:
            return self.main_menu(chat)
        if stripped == "/keys":
            return await self.keyscan_screen(chat)
        if stripped == "/recruit":
            self.drafts[chat] = {"kind": "task", "step": "goal", "role": "recruiter"}
            return self._task_goal_prompt(chat, prefix="Рекрутер раздаст задачу до 6 исполнителям и отдаст сводку на ревью.\n")
        draft = self.drafts.get(chat)
        if not stripped:
            if draft and draft.get("kind") == "session_message":
                return self._session_write_prompt(chat, uuid.UUID(str(draft["session_id"])))
            if draft and draft.get("kind") == "budget" and draft.get("step") == "amount":
                return self._budget_prompt(chat, error="Введите сумму числом в USD.")
            return self.main_menu(chat)
        limit = FILE_GOAL_LIMIT if from_file else GOAL_LIMIT
        if len(stripped) > limit:
            return Reply(text=esc(f"Слишком длинное описание: сократите до {limit} символов."))
        if not (draft and draft.get("kind") == "bridge") and find_in_text(stripped):  # у формы моста своё сообщение ниже
            return Reply(text="Похоже на ключ. Ключи через бота не принимаются. Сообщение удалено, задача не создана; уберите ключ и отправьте снова.", delete_input=True)
        if draft and draft.get("kind") == "answer":
            self.drafts.pop(chat, None)
            if from_file or len(stripped) > 1000:
                return Reply(text="Ответ слишком длинный: сократите до 1000 символов.")
            try:
                return await self._submit_answer(chat, draft["task"], int(draft["revision"]), cb.update_command_id(update.update_id), index=None, text=stripped)
            except BackendError as error:
                if error.code in {"stale_revision", "state_conflict", "not_found"}:
                    return await self.task_card_with_result(chat, await self.backend.task(draft["task"]), prefix=STALE)
                return Reply(text=esc(self._error_text(error)))
        if draft and draft.get("kind") == "budget":
            if draft.get("step") != "amount":
                return self._budget_confirmation(chat) if draft.get("step") == "confirm" else await self.budget_screen(chat)
            if from_file or re.fullmatch(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?", stripped) is None:
                return self._budget_prompt(chat, error="Введите неотрицательную сумму USD числом, например 25 или 12.50.")
            draft["limit_usd"] = stripped
            return self._budget_confirmation(chat)
        if draft and draft.get("kind") == "notifications":
            if draft.get("step") == "quiet":
                return await self._save_quiet_hours(chat, stripped)
            return await self.notifications_screen(chat)
        if draft and draft.get("kind") == "bridge":
            if find_in_text(stripped):  # ключ вставили не на том шаге: сообщение удаляется, в черновик оно не попадает
                return Reply(text="Похоже на ключ. Реальные ключи через бота не принимаются. Сообщение удалено; замените ключ в панели. Продолжайте без ключа.", delete_input=True)
            if draft.get("step") == "label":
                if len(stripped) > 80:
                    return Reply(text="Метка слишком длинная (максимум 80 символов).")
                draft.update(label=stripped, step="aliases")
                return self._bridge_alias_prompt(chat)
            if draft.get("step") == "aliases":
                aliases = [item.strip() for item in stripped.split(",")]
                if not 1 <= len(aliases) <= 20 or any(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", item) is None for item in aliases) or len(set(aliases)) != len(aliases):
                    return Reply(text="Введите от 1 до 20 разных алиасов через запятую (латиница, цифры, точка, подчёркивание, двоеточие или дефис).")
                draft.update(aliases=aliases, step="placeholder")
                return self._bridge_placeholder_prompt(chat)
            if draft.get("step") == "placeholder":
                if stripped.casefold() not in {"заглушка", "placeholder", "dummy"}:
                    return Reply(text="Реальные ключи через бота не принимаются. Сообщение удалено; замените ключ в панели. Для продолжения введите только слово «ЗАГЛУШКА».", delete_input=True)
                draft.update(step="preview", placeholder_confirmed=True)
                return self._bridge_preview(chat, delete_input=True)
            return self._bridge_form(chat)
        if draft and draft.get("kind") == "session_message":
            self.drafts.pop(chat, None)
            session_id = uuid.UUID(str(draft["session_id"]))
            if from_file or len(stripped) > 4000:
                return await self.session_screen(chat, session_id, prefix="Сообщение слишком длинное: до 4000 символов.")
            try:
                await self.backend.session_send(session_id, stripped, cb.update_command_id(update.update_id))
            except BackendError as error:
                if error.code in {"stale_revision", "state_conflict", "not_found"}:
                    return await self.session_screen(chat, session_id, prefix=STALE)
                return Reply(text=esc(self._error_text(error)))
            return await self.session_screen(chat, session_id, prefix="Отправлено. Ответ агента появится позже — «🔄 Обновить».")
        if draft is None or draft.get("kind") != "task":
            # Просто текст вне формы — быстрая постановка (исследователь, обычная); роль и важность — через «➕ Новая задача».
            try:
                snapshot = await self.backend.create_task(stripped, cb.update_command_id(update.update_id), role="researcher", important=False)
            except BackendError as error:
                return Reply(text=esc(self._error_text(error)))
            return self.task_card(chat, snapshot, prefix=f"Принято: {stripped[:120]}")
        if draft.get("step") != "goal":
            return self._task_form_for_step(chat, draft)
        draft.update(goal=stripped, role=draft.get("role", "researcher"), important=draft.get("important", False))
        if draft["role"] == "recruiter":  # `/recruit` роль уже выбрал
            return self._task_importance(chat)
        return self._task_roles(chat)

    def _task_form_for_step(self, chat: int, draft: dict) -> Reply:
        if draft["step"] == "goal":
            return self._task_goal_prompt(chat)
        if draft["step"] == "role":
            return self._task_roles(chat)
        if draft["step"] == "important":
            return self._task_importance(chat)
        return self._task_preview(chat)

    # ---- кнопки -------------------------------------------------------------------------------------

    async def _callback(self, update: Incoming, data: str) -> Reply:
        chat = update.chat_id
        assert chat is not None
        try:
            pressed = cb.decode(data, key=self.key, chat_id=chat)
        except cb.CallbackRejected as rejected:
            if rejected.reason in (cb.Rejection.bad_signature, cb.Rejection.malformed):
                return Reply(silent=True)  # подделка или чужая кнопка — ничего не отвечаем
            return self.main_menu(chat, prefix=STALE)
        command = cb.command_id(chat, data)
        if command in self._executed:
            return self._executed[command]  # двойное нажатие: прежний результат, второго эффекта и обращения к бэкенду нет
        independent = (pressed.action in _FINDING_ACTIONS or pressed.action in _ANSWER_ACTIONS
                       or pressed.action in _APPROVAL_ACTIONS) and pressed.menu_id == 0
        if not independent and not cb.is_current(pressed, active_menu_id=self.active_menu.get(chat, -1)):
            return self.main_menu(chat, prefix=STALE)  # старый экран не перезаписывает более свежий и ничего не исполняет
        try:
            reply = await self._dispatch(chat, pressed, command)
            if pressed.action in _MUTATING:
                self._remember(command, reply)
            return reply
        except BackendError as error:
            if error.code in {"stale_revision", "state_conflict", "not_found"}:
                return await self._refresh(chat, pressed, STALE)
            return Reply(text=esc(self._error_text(error)), toast=self._error_text(error))

    def _remember(self, command: uuid.UUID, reply: Reply) -> None:
        self._executed[command] = reply
        while len(self._executed) > 1000:
            self._executed.pop(next(iter(self._executed)))

    async def _refresh(self, chat: int, pressed: cb.Callback, prefix: str) -> Reply:
        if pressed.action in {cb.Action.sessions_list, cb.Action.approvals_list}:
            return (await self.sessions_screen(chat, prefix=prefix) if pressed.action is cb.Action.sessions_list
                    else await self.approvals_screen(chat, prefix=prefix))
        if pressed.target is not None and pressed.action in {cb.Action.session_open, cb.Action.session_refresh, cb.Action.session_write}:
            return await self.session_screen(chat, pressed.target, prefix=prefix)
        if pressed.action in _APPROVAL_ACTIONS:
            return await self.approvals_screen(chat, prefix=prefix)
        if pressed.action in {cb.Action.notifications_view, cb.Action.notifications_quiet, cb.Action.notifications_digest}:
            return await self.notifications_screen(chat, prefix=prefix)
        if pressed.action is cb.Action.services_view:
            return await self.services_screen(chat, prefix=prefix)
        if pressed.action is cb.Action.verify_view:
            return await self.verify_screen(chat, prefix=prefix)
        if pressed.action is cb.Action.keyscan_view:
            return await self.keyscan_screen(chat, prefix=prefix)
        if pressed.action is cb.Action.parsers_view:
            offset, source_index = _parsers_state(pressed.revision)
            return await self.parsers_screen(chat, prefix=prefix, offset=offset, source_index=source_index)
        if pressed.action is cb.Action.patches_view:
            return await self.patches_screen(chat, prefix=prefix)
        if pressed.action.name.startswith("patch_") and pressed.target is not None:
            return self.patch_screen(chat, await self.backend.patch(pressed.target), prefix=prefix)
        if pressed.action in {cb.Action.bridge_new, cb.Action.bridge_address}:
            return await self._bridge_addresses(chat, prefix=prefix)
        if pressed.action in {cb.Action.bridge_create, cb.Action.bridge_enable_ask, cb.Action.bridge_enable_confirm}:
            draft = self.drafts.get(chat)
            if draft and draft.get("kind") == "bridge" and draft.get("step") == "created":
                return await self._bridge_created(chat, prefix=prefix)
            return await self.keys_screen(chat, prefix=prefix)
        if pressed.action in {cb.Action.claim_trust_view, cb.Action.claim_trust_choose_auto,
                              cb.Action.claim_trust_choose_confirm, cb.Action.claim_trust_confirm,
                              cb.Action.claim_trust_back}:
            return await self.claim_trust_screen(chat, prefix=prefix)
        if pressed.action is cb.Action.models_view:
            return await self.models_screen(chat, prefix=prefix)
        if pressed.action in {cb.Action.budget_view, cb.Action.budget_amount, cb.Action.budget_enable,
                              cb.Action.budget_disable, cb.Action.budget_toggle, cb.Action.budget_confirm}:
            return await self.budget_screen(chat, prefix=prefix)
        if pressed.target is not None and pressed.action in _FINDING_ACTIONS:
            return self.finding_card(chat, await self.backend.finding(pressed.target), prefix=prefix)
        if pressed.action is cb.Action.profile_run:
            return await self.profiles_screen(chat, prefix=prefix)
        if pressed.action is cb.Action.key_toggle:
            return await self.keys_screen(chat, prefix=prefix)
        if pressed.target is not None and pressed.action.name.startswith("task_"):
            return self.task_card(chat, await self.backend.task(pressed.target), prefix=prefix)
        return self.main_menu(chat, prefix=prefix)

    async def _dispatch(self, chat: int, pressed: cb.Callback, command: uuid.UUID) -> Reply:
        action, target, revision = pressed.action, pressed.target, str(pressed.revision)
        # Черновик сообщения в сессию живёт только пока его экран активен: любая
        # другая кнопка (в том числе «Отмена») его закрывает, иначе следующий
        # текст ушёл бы в сессию вместо постановки задачи.
        if action is not cb.Action.session_write:
            draft = self.drafts.get(chat)
            if draft and draft.get("kind") == "session_message":
                self.drafts.pop(chat, None)
        sections = {cb.Action.telegram_view: "status", cb.Action.telegram_registry: "registry", cb.Action.telegram_drafts: "drafts", cb.Action.telegram_queue: "queue", cb.Action.telegram_assignments: "assignments", cb.Action.telegram_sources: "sources"}
        if action in sections:
            return await self.telegram_screen(chat, sections[action])
        if action in {cb.Action.telegram_cancel, cb.Action.telegram_revoke} and target is not None:
            path = f"queue/{target}/cancel" if action is cb.Action.telegram_cancel else f"assignments/{target}/revoke"
            await self.backend.telegram_action(path, {"expected_revision": pressed.revision})
            return await self.telegram_screen(chat, "queue" if action is cb.Action.telegram_cancel else "assignments")
        if action in (cb.Action.open_menu, cb.Action.back, cb.Action.noop):
            return self.main_menu(chat)
        if action is cb.Action.sessions_list:
            return await self.sessions_screen(chat)
        if action is cb.Action.approvals_list:
            return await self.approvals_screen(chat)
        if action in {cb.Action.session_open, cb.Action.session_refresh} and target is not None:
            return await self.session_screen(chat, target)
        if action is cb.Action.session_write and target is not None:
            self.drafts[chat] = {"kind": "session_message", "session_id": str(target)}
            return self._session_write_prompt(chat, target)
        if action in _APPROVAL_ACTIONS and target is not None:
            decision = "approve" if action is cb.Action.approval_approve else "reject"
            await self.backend.approval_decide(target, decision=decision, revision=revision, command_id=command)
            return await self.approvals_screen(chat, prefix="Разрешено." if decision == "approve" else "Отказано.")
        if action is cb.Action.claim_trust_view:
            return await self.claim_trust_screen(chat)
        if action is cb.Action.notifications_view:
            return await self.notifications_screen(chat)
        if action is cb.Action.services_view:
            return await self.services_screen(chat)
        if action is cb.Action.verify_view:
            return await self.verify_screen(chat)
        if action is cb.Action.patches_view:
            return await self.patches_screen(chat)
        if action in _PATCH_ACTIONS and target is not None:
            patch = await self.backend.patch(target)
            if str(patch["revision"]) != revision or patch["state"] != "proposed" and action is not cb.Action.patch_open:
                return self.patch_screen(chat, patch, prefix=STALE)
            if action is cb.Action.patch_open:
                return self.patch_screen(chat, patch)
            if action is cb.Action.patch_accept_ask:
                return self._patch_confirmation(chat, patch)
            done = await self.backend.patch_decide(target, accept=action is cb.Action.patch_accept_confirm, revision=revision, command_id=command)
            return self.patch_screen(chat, await self.backend.patch(target), prefix="Патч принят." if done["state"] == "accepted" else "Патч отклонён.")
        if action is cb.Action.notifications_quiet:
            settings = await self.backend.notifications()
            if str(settings["revision"]) != revision:
                return await self.notifications_screen(chat, prefix=STALE)
            self.drafts[chat] = {"kind": "notifications", "step": "quiet"}
            menu = self._new_menu(chat)
            return Reply(text="Введите тихие часы в часовом поясе владельца: HH:MM-HH:MM UTC+3 (или UTC+03:00). Для отключения введите off.",
                         rows=[[self._button(chat, "Назад", cb.Action.notifications_view, menu=menu),
                                self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]])
        if action is cb.Action.notifications_digest:
            settings = await self.backend.notifications()
            if str(settings["revision"]) != revision:
                return await self.notifications_screen(chat, prefix=STALE)
            values = {key: settings[key] for key in ("quiet_start_utc_minute", "quiet_end_utc_minute", "owner_utc_offset_minutes")}
            values["digest_enabled"] = not settings["digest_enabled"]
            await self.backend.notifications_patch(values=values, revision=revision, command_id=command)
            return await self.notifications_screen(chat, prefix="Настройки сохранены.")
        if action is cb.Action.bridge_new:
            return await self._bridge_addresses(chat)
        if action is cb.Action.bridge_address:
            urls = await self.backend.bridge_urls()
            if pressed.revision >= len(urls):
                return await self._bridge_addresses(chat, prefix=STALE)
            self.drafts[chat] = {"kind": "bridge", "step": "label", "base_url": urls[pressed.revision]}
            return self._bridge_label_prompt(chat)
        if action is cb.Action.bridge_create:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "bridge" or draft.get("step") != "preview" or not draft.get("placeholder_confirmed"):
                return await self._bridge_addresses(chat, prefix=STALE)
            policy_id = uuid.uuid4()
            placeholder = "swarmdeck-placeholder-" + uuid.uuid4().hex
            credential = await self.backend.create_credential(provider="bridge", label=draft["label"], secret=placeholder,
                                                               endpoint_policy_id=policy_id, command_id=command)
            sources = await self.backend.sources()
            source = next((item for item in sources if item.get("credential_id") == credential["credential_id"]
                           and item.get("base_url") == draft["base_url"] and item.get("model_aliases") == draft["aliases"]), None)
            if source is None:
                source = await self.backend.create_source(credential_id=uuid.UUID(credential["credential_id"]),
                    base_url=draft["base_url"], endpoint_policy_id=policy_id, aliases=draft["aliases"])
            draft.update(step="created", credential_id=credential["credential_id"], source_id=source["source_id"],
                         placeholder_mask=credential["mask"])
            try:
                await self.backend.source_check(uuid.UUID(source["source_id"]))
            except BackendError:
                pass  # выключенный источник не проходит liveness guard; проверка доступна при подтверждённом включении
            return await self._bridge_created(chat)
        if action is cb.Action.bridge_enable_ask:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "bridge" or draft.get("step") != "created":
                return await self.keys_screen(chat, prefix=STALE)
            menu = self._new_menu(chat)
            return Reply(text="Заглушка сама по себе не является ключом. Сначала замените её в панели → Ключи. После замены подтвердите включение ключа и источника; затем бот проверит живость.",
                rows=[[self._button(chat, "Подтвердить включение", cb.Action.bridge_enable_confirm, menu=menu,
                                    target=uuid.UUID(draft["source_id"]))],
                      [self._button(chat, "Отмена", cb.Action.keys_list, menu=menu), self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]])
        if action is cb.Action.bridge_enable_confirm:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "bridge" or draft.get("step") != "created" or str(target) != draft.get("source_id"):
                return await self.keys_screen(chat, prefix=STALE)
            keys = await self.backend.credentials()
            sources = await self.backend.sources()
            credential = next((item for item in keys if item.get("credential_id") == draft["credential_id"]), None)
            source = next((item for item in sources if item.get("source_id") == draft["source_id"]), None)
            if credential is None or source is None:
                return await self.keys_screen(chat, prefix="Источник или ключ уже удалён.")
            if credential.get("mask") == draft.get("placeholder_mask"):
                return await self._bridge_created(chat, prefix="Включение отклонено: сначала замените ключ-заглушку в панели.")
            if not credential.get("manual_enabled"):
                await self.backend.credential_enable(uuid.UUID(credential["credential_id"]), revision=str(credential["revision"]), enabled=True)
            if not source.get("manual_enabled"):
                await self.backend.source_enable(uuid.UUID(source["source_id"]), revision=str(source["revision"]), enabled=True)
            checked = await self.backend.source_check(uuid.UUID(source["source_id"]))
            self.drafts.pop(chat, None)
            result = checked.get("availability", "unknown")
            return await self.keys_screen(chat, prefix=f"Источник включён; проверка живости: {result}.")
        if action is cb.Action.models_view:
            return await self.models_screen(chat)
        if action in (cb.Action.claim_trust_choose_auto, cb.Action.claim_trust_choose_confirm):
            current = await self.backend.claim_trust()
            if str(current["revision"]) != revision:
                return await self.claim_trust_screen(chat, prefix=STALE)
            mode = "auto" if action is cb.Action.claim_trust_choose_auto else "confirm"
            if current["mode"] == mode:
                return await self.claim_trust_screen(chat)
            return self._claim_trust_confirmation(chat, mode, revision)
        if action is cb.Action.claim_trust_back:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "claim_trust" or draft.get("step") != "confirm" or draft.get("revision") != revision:
                return await self.claim_trust_screen(chat, prefix=STALE)
            self.drafts.pop(chat, None)
            return await self.claim_trust_screen(chat)
        if action is cb.Action.claim_trust_confirm:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "claim_trust" or draft.get("step") != "confirm" or draft.get("revision") != revision:
                return await self.claim_trust_screen(chat, prefix=STALE)
            await self.backend.claim_trust_patch(mode=draft["mode"], revision=revision, command_id=command)
            self.drafts.pop(chat, None)
            return await self.claim_trust_screen(chat, prefix="Режим сохранён.")
        if action is cb.Action.task_new:
            return self._task_goal_prompt(chat)
        if action is cb.Action.budget_view:
            return await self.budget_screen(chat)
        if action is cb.Action.budget_amount:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "budget" or draft.get("revision") != revision:
                return await self.budget_screen(chat, prefix=STALE)
            return self._budget_prompt(chat)
        if action is cb.Action.budget_back:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "budget" or draft.get("step") != "confirm" or draft.get("revision") != revision:
                return await self.budget_screen(chat, prefix=STALE)
            if draft.get("confirm_origin") == "amount":
                return self._budget_prompt(chat)
            return await self.budget_screen(chat)
        if action in (cb.Action.budget_enable, cb.Action.budget_disable):
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "budget" or draft.get("step") != "screen" or draft.get("revision") != revision:
                return await self.budget_screen(chat, prefix=STALE)
            draft["enabled"] = action is cb.Action.budget_enable
            draft["confirm_origin"] = "screen"
            return self._budget_confirmation(chat)
        if action is cb.Action.budget_toggle:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "budget" or draft.get("step") != "confirm" or draft.get("revision") != revision:
                return await self.budget_screen(chat, prefix=STALE)
            draft["enabled"] = not draft["enabled"]
            return self._budget_confirmation(chat)
        if action is cb.Action.budget_confirm:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "budget" or draft.get("step") != "confirm" or draft.get("revision") != revision:
                return await self.budget_screen(chat, prefix=STALE)
            result = await self.backend.budget_patch(
                limit_usd=draft["limit_usd"], enabled=draft["enabled"], revision=revision, command_id=command
            )
            self.drafts.pop(chat, None)
            return await self.budget_screen(chat, prefix=f"Лимит сохранён (ревизия {esc(str(result.get('revision', revision)))}).")
        if action in (cb.Action.task_role_researcher, cb.Action.task_role_finder,
                      cb.Action.task_role_browser, cb.Action.task_role_coder, cb.Action.task_role_recruiter):
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "task" or draft.get("step") != "role":
                return self.main_menu(chat, prefix=STALE)
            draft["role"] = {
                cb.Action.task_role_researcher: "researcher", cb.Action.task_role_finder: "finder",
                cb.Action.task_role_browser: "browser", cb.Action.task_role_coder: "coder",
                cb.Action.task_role_recruiter: "recruiter",
            }[action]
            return self._task_importance(chat)
        if action in (cb.Action.task_important_yes, cb.Action.task_important_no):
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "task" or draft.get("step") != "important":
                return self.main_menu(chat, prefix=STALE)
            draft["important"] = action is cb.Action.task_important_yes
            return self._task_preview(chat)
        if action in (cb.Action.task_edit_goal, cb.Action.task_edit_role, cb.Action.task_edit_important, cb.Action.task_back):
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "task":
                return self.main_menu(chat, prefix=STALE)
            if action is cb.Action.task_edit_goal or (action is cb.Action.task_back and draft["step"] == "role"):
                return self._task_goal_prompt(chat)
            if action is cb.Action.task_edit_role or (action is cb.Action.task_back and draft["step"] == "important"):
                return self._task_roles(chat)
            return self._task_importance(chat)
        if action is cb.Action.task_launch:
            draft = self.drafts.get(chat)
            if not draft or draft.get("kind") != "task" or draft.get("step") != "preview":
                return self.main_menu(chat, prefix=STALE)
            result = await self.backend.create_task(
                draft["goal"], command, role=draft["role"], important=draft["important"]
            )
            self.drafts.pop(chat, None)
            task_id = str(result.get("task_id", "неизвестно"))
            state = str(result.get("state", "неизвестен"))
            agent = result.get("agent_name")
            role = result.get("role")
            label = f" ({agent} · {role})" if agent and role else ""
            return Reply(text=f"Принято, №{esc(task_id[:8])}{esc(label)}, статус: {esc(_STATE_RU.get(state, state))}.",
                         rows=[[self._button(chat, "Меню", cb.Action.open_menu, menu=self._new_menu(chat))]])
        if action is cb.Action.refresh:
            return await self.system_screen(chat)
        if action is cb.Action.tasks_list:
            return await self.tasks_screen(chat)
        if action is cb.Action.findings_list:
            return await self.findings_screen(chat)
        if action is cb.Action.profiles_list:
            return await self.profiles_screen(chat)
        if action is cb.Action.keys_list:
            return await self.keys_screen(chat)
        if action is cb.Action.keyscan_view:
            return await self.keyscan_screen(chat)
        if action is cb.Action.parsers_view:
            offset, source_index = _parsers_state(pressed.revision)
            return await self.parsers_screen(chat, offset=offset, source_index=source_index)
        if action is cb.Action.setup_view:
            return await self.setup_screen(chat)
        if action is cb.Action.usage_view:
            return await self.usage_screen(chat)
        if action is cb.Action.system_stop_ask:
            menu = self._new_menu(chat)
            return Reply(
                text="<b>Остановить всё?</b>\nВсе задачи встанут на паузу, новые не запустятся.",
                rows=[[self._button(chat, "Да, остановить всё", cb.Action.system_stop_confirm, menu=menu, ttl=CONFIRM_TTL_MIN),
                       self._button(chat, "Нет", cb.Action.open_menu, menu=menu)]],
            )
        if action is cb.Action.system_stop_confirm:
            await self.backend.stop(command)
            return await self.system_screen(chat, prefix="Остановка запрошена.")
        if action is cb.Action.system_resume and target is not None:
            await self.backend.resume(str(target), revision=revision, command_id=command)
            return await self.system_screen(chat, prefix="СТОП снят.")
        if action in (cb.Action.official_add, cb.Action.official_confirm):
            host = self._hosts.get(pressed.revision)
            if host is None:
                return self.main_menu(chat, prefix="Кнопка устарела (бот перезапускался): добавьте сайт в панели → Обходы.")
            if action is cb.Action.official_add:  # название сайта предложил агент: до добавления — явное подтверждение с полным адресом
                return Reply(
                    text=(f"Сайт <b>{esc(host)}</b> предложен агентом как официальный. Если добавить его, условия, прочитанные с этого "
                          "сайта, получат статус «подтверждены». Проверьте адрес целиком (буква в букву) — подтверждает владелец, а не агент."),
                    rows=[[self._button(chat, "✔ Да, добавить", cb.Action.official_confirm, menu=0, revision=pressed.revision)]],
                )
            self._hosts.pop(pressed.revision, None)
            await self.backend.official_domain_add(host, command)
            return Reply(text=f"Добавлено в официальные: {esc(host)}. Условия новых находок с этого сайта смогут получить подтверждение.")
        if target is None:
            return self.main_menu(chat, prefix=STALE)
        if action is cb.Action.key_toggle:
            current = next((k for k in await self.backend.credentials() if k["credential_id"] == str(target)), None)
            if current is None:
                raise BackendError("not_found", 404)
            await self.backend.credential_enable(target, revision=revision, enabled=not current["manual_enabled"])
            return await self.keys_screen(chat, prefix="Ключ выключен." if current["manual_enabled"] else "Ключ включён.")
        if action is cb.Action.profile_run:
            result = await self.backend.profile_run(target, revision=revision, command_id=command)
            return self.task_card(chat, result["task"], prefix="Обход поставлен в очередь.")
        if action is cb.Action.finding_open:
            return self.finding_card(chat, await self.backend.finding(target))
        if action in _FINDING_ACTIONS:
            if action is cb.Action.finding_favorite:
                current = await self.backend.finding(target)
                patch = {"favorite": not current["favorite"]}
                done = "Убрано из избранного." if current["favorite"] else "Добавлено в избранное."
            else:
                patch, done = {"decision": _FINDING_DECISION[action]}, _FINDING_DONE[_FINDING_DECISION[action]]
            card = await self.backend.finding_patch(target, revision=revision, command_id=command, payload=patch)
            return self.finding_card(chat, card, prefix=done)
        if action is cb.Action.task_open:
            if (self.drafts.get(chat) or {}).get("kind") == "answer":
                self.drafts.pop(chat, None)  # «Отмена» у ввода ответа: следующее сообщение не должно уйти ответом
            return await self.task_card_with_result(chat, await self.backend.task(target))
        if action in _TASK_ANSWERS:
            return await self._submit_answer(chat, target, pressed.revision, command, index=_TASK_ANSWERS.index(action), text=None)
        if action is cb.Action.task_answer_text:
            question = await self.backend.task_question(target)
            if not question:
                return await self.task_card_with_result(chat, await self.backend.task(target), prefix="Вопрос уже закрыт.")
            self.drafts[chat] = {"kind": "answer", "task": target, "revision": pressed.revision}
            menu = self._new_menu(chat)
            return Reply(text=f"<b>Вопрос агента:</b> {esc(_clip(question['question'], 1500))}\n\nНапишите ответ одним сообщением.",
                         rows=[[self._button(chat, "Отмена", cb.Action.task_open, menu=menu, target=target, revision=pressed.revision),
                                self._button(chat, "Меню", cb.Action.open_menu, menu=menu)]])
        if action is cb.Action.task_pause:
            result = await self.backend.task_action(target, "pause", revision=revision, command_id=command, payload={"reason": "по кнопке в боте"})
            return self.task_card(chat, result["task"], prefix="Поставлено на паузу.")
        if action is cb.Action.task_resume:
            snapshot = await self.backend.task(target)
            owner_holds = [h for h in snapshot["holds"] if h["kind"] == "owner"]
            if not owner_holds:
                return self.task_card(chat, snapshot, prefix="Пауза поставлена не вами — снять её отсюда нельзя.")
            resumed = await self.backend.task_action(target, "resume", revision=revision, command_id=command, payload={"hold_id": owner_holds[0]["hold_id"]})
            return self.task_card(chat, resumed, prefix="Возобновлено.")
        if action is cb.Action.task_cancel:
            return self.task_card(chat, await self.backend.task_action(target, "cancel", revision=revision, command_id=command), prefix="Отменено.")
        if action is cb.Action.task_retry:
            return self.task_card(chat, await self.backend.task_action(target, "retry", revision=revision, command_id=command), prefix="Создана новая задача.")
        return self.main_menu(chat, prefix=STALE)

    @staticmethod
    def _error_text(error: BackendError) -> str:
        return {
            "system_paused": "Система на паузе: новые задачи не принимаются.",
            "forbidden": "Это действие недоступно.",
            "validation_error": "Не получилось: проверьте текст.",
            "network_not_ready": "Сеть не готова: действие отложено.",
        }.get(error.code, "Сервис временно недоступен. Попробуйте позже.")


__all__ = ["BotApp", "Reply", "STALE", "REFUSAL"]
