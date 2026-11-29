"""Typed owner-action catalog for the D4 core/server/finance parity (CLI + desktop share this one table).

Every action is a fixed (method, path template, parameter list) row of the owner API the panel already uses. There is no raw
HTTP passthrough: the path comes only from the catalog, every value is validated by its declared type, command bodies are built
here (Wire envelope with `command_id` + `expected_revision`, plain JSON, or the credential-style versioned body). Mutations are
never sent without an explicit confirmation (`--yes` in the CLI), existing objects need an explicit `--revision` so a stale view is a
conflict (exit 3) and never an overwrite. Money is carried as decimal strings; an unknown price is `null`/"unknown", never 0.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from harness.owner_client import HttpSwarmdeckClient, OwnerClientError

CATALOG_VERSION = 1
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MONEY = re.compile(r"^(0|[1-9]\d{0,11})(\.\d{1,12})?$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_ACTION_ID = re.compile(r"^[a-z][a-z0-9_.]{1,63}$")
MAX_JSON = 32 * 1024


class ParityError(ValueError):
    """Argument problem: nothing was sent (CLI exit 2)."""


@dataclass(frozen=True)
class P:
    name: str
    type: str = "text"          # uuid name text enum int intnull bool money moneynull revision digest json
    required: bool = True
    where: str = "payload"      # path | query | payload
    enum: tuple[str, ...] = ()
    max: int = 4000
    lo: int = 0
    hi: int = 1_000_000
    key: str = ""               # wire name when it differs from the CLI name
    send_null: bool = False     # the wire model requires the key: an unset optional value is sent as an explicit null
    allow_empty: bool = False   # only parameters whose production DTO permits intentional empty text

    def wire(self) -> str:
        return self.key or self.name

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "type": self.type, "required": self.required, "where": self.where}
        if self.enum:
            out["enum"] = list(self.enum)
        if self.type == "text":
            out["max"] = self.max
            if self.allow_empty:
                out["allow_empty"] = True
        if self.type in ("int", "intnull"):
            out.update(lo=self.lo, hi=self.hi)
        return out


@dataclass(frozen=True)
class Action:
    id: str
    area: str                   # chat plans tasks asks approvals servers copies rollback models keys tools finance findings feed feeds
    title: str
    method: str
    path: str
    params: tuple[P, ...] = ()
    style: str = "read"         # read | command | plain | versioned | none | composite
    rev: str = "none"           # none | null (create) | required (existing object)
    confirm: bool = False       # destructive/paid: the UI shows an explicit confirmation dialog
    clients: tuple[str, ...] = ("desktop", "web", "cli")

    @property
    def mutation(self) -> bool:
        return self.style not in ("read", "composite")

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "area": self.area, "title": self.title, "kind": "mutation" if self.mutation else "read",
                "method": self.method, "path": self.path, "style": self.style, "needs_revision": self.rev == "required",
                "confirm": self.confirm, "clients": list(self.clients), "params": [p.describe() for p in self.params]}


def _id(name: str, where: str = "path") -> P:
    return P(name, "uuid", where=where)


def _limit(hi: int = 200) -> P:
    return P("limit", "int", required=False, where="query", lo=1, hi=hi)


_ROLES = ("researcher", "finder", "browser", "coder", "designer", "integrator", "qa-runner", "librarian", "editor", "fixer")
_TASK = "/api/tasks/{task_id}"
_ROYAL = "/api/v1/royal"
_SRC = "/api/sources/{source_id}"


def _read(id_: str, area: str, title: str, path: str, *params: P) -> Action:
    return Action(id_, area, title, "GET", path, params)


def _cmd(id_: str, area: str, title: str, path: str, *params: P, rev: str = "required", confirm: bool = False,
         method: str = "POST", style: str = "command") -> Action:
    return Action(id_, area, title, method, path, params, style=style, rev=rev, confirm=confirm)


_T = (_id("task_id"),)
CATALOG: tuple[Action, ...] = (
    # Stop is durable intent; participant acknowledgements in system.get prove physical completion.
    _read("system.get", "system", "Состояние системы и барьера", "/api/system"),
    _cmd("system.stop", "system", "Запросить СТОП ВСЁ", "/api/system/stop", rev="null", confirm=True),
    _cmd("system.resume", "system", "Снять СТОП ВСЁ", "/api/system/resume", _id("barrier_id", "payload"), confirm=True),
    _cmd("system.restore_resume", "system", "Снять карантин восстановления", "/api/system/restore/resume",
         _id("restore_id", "payload"), confirm=True),
    # Feature switches: the owner disables search/browser/sandboxes; applying needs a separate service restart (not this action).
    _read("features.get", "features", "Переключатели возможностей", "/api/settings/features"),
    _cmd("features.set", "features", "Выключить/включить возможности", "/api/settings/features", P("disabled", "json"),
         method="PATCH", confirm=True),
    # chat / chief / plans
    _cmd("chat.session.new", "chat", "Новая чат-сессия", _ROYAL + "/sessions", P("title", required=False, max=200), rev="none", style="plain"),
    _read("chat.messages", "chat", "Сообщения сессии", _ROYAL + "/sessions/{session_id}/messages", _id("session_id")),
    _cmd("chat.send", "chat", "Сообщение главному", _ROYAL + "/sessions/{session_id}/messages", _id("session_id"), P("text", max=8000),
         P("confirm_mode", "enum", required=False, enum=("always", "never", "smart")), rev="none", style="plain"),
    _read("chat.policy", "chat", "Политика подтверждения плана", _ROYAL + "/chat/policy"),
    _cmd("chat.policy.set", "chat", "Сменить политику подтверждения", _ROYAL + "/chat/policy", P("mode", "enum", enum=("always", "never", "smart")),
         rev="none", method="PUT", style="plain"),
    _read("chief.conductor", "chat", "Модель главного (conductor)", _ROYAL + "/conductor"),
    _cmd("plan.dry_run", "plans", "Прогон плана без запуска", _ROYAL + "/plans/{plan_id}/dry-run", _id("plan_id"), rev="none", style="none"),
    _cmd("plan.launch", "plans", "Запустить план", _ROYAL + "/plans/{plan_id}/launch", _id("plan_id"), rev="none", style="none", confirm=True),
    _cmd("plan.reject", "plans", "Отклонить план", _ROYAL + "/plans/{plan_id}/reject", _id("plan_id"), rev="none", style="none"),
    # tasks
    _read("task.list", "tasks", "Задачи владельца", "/api/tasks", P("state", "enum", required=False, where="query",
          enum=("queued", "starting", "running", "waiting", "paused", "done", "failed", "cancelled")),
          P("root_task_id", "uuid", required=False, where="query"), _limit(), P("cursor", required=False, where="query", max=200)),
    _read("task.get", "tasks", "Задача", _TASK, *_T),
    _read("task.result", "tasks", "Итог задачи", _TASK + "/result", *_T),
    _read("task.question", "tasks", "Вопрос агента", _TASK + "/question", *_T),
    _read("task.tree", "tasks", "Корень и дети", _ROYAL + "/tasks/{task_id}/tree", *_T),
    _read("task.control", "tasks", "Логическое и физическое состояние", _ROYAL + "/tasks/{task_id}/control", *_T),
    _read("task.events", "tasks", "Журнал событий", _ROYAL + "/tasks/{task_id}/events", *_T, P("cursor", "revision", required=False, where="query"), _limit(500)),
    _cmd("task.pause", "tasks", "Пауза", _TASK + "/pause", *_T, P("reason", max=4096)),
    _cmd("task.resume", "tasks", "Снять паузу", _TASK + "/resume", *_T, _id("hold_id", "payload")),
    _cmd("task.cancel", "tasks", "Отменить", _TASK + "/cancel", *_T, P("subtree", "bool", required=False), confirm=True),
    _cmd("task.retry", "tasks", "Повторить", _TASK + "/retry", *_T),
    _cmd("task.run_now", "tasks", "Запустить сейчас", _TASK + "/run-now", *_T),
    _cmd("task.answer", "tasks", "Ответить агенту", _TASK + "/answer", *_T, _id("question_id", "payload"),
         P("choice_id", "uuid", required=False, send_null=True), P("text", required=False, max=4096, send_null=True)),
    _cmd("task.steer", "tasks", "Указание агенту", _ROYAL + "/tasks/{task_id}/steer", *_T, P("text", max=4000),
         P("kind", "enum", required=False, enum=("steer", "goal")), P("override_id", "uuid", required=False), rev="none", style="plain"),
    _read("asks.list", "asks", "Вопросы владельцу", "/api/tasks/asks"),
    # approvals
    _read("approvals.list", "approvals", "Согласования", "/api/approvals", P("status", "enum", required=False, where="query",
          enum=("pending", "approved", "rejected", "expired", "revoked", "consumed")), _limit()),
    _read("approvals.get", "approvals", "Согласование", "/api/approvals/{approval_id}", _id("approval_id")),
    _cmd("approvals.decide", "approvals", "Решение по согласованию", "/api/approvals/{approval_id}/decision", _id("approval_id"),
         P("decision", "enum", enum=("approve", "reject")), confirm=True),
    _cmd("approvals.revoke", "approvals", "Отозвать согласование", "/api/approvals/{approval_id}/revoke", _id("approval_id"), confirm=True),
    # servers / worker / checks / copies / rollback
    _read("nodes.list", "servers", "Серверы роя", "/api/roy/nodes"),
    _read("node.get", "servers", "Сервер", "/api/roy/nodes/{node_id}", _id("node_id")),
    _read("node.operations", "servers", "Воркер и проверки сервера", "/api/harness/servers/{server_id}/operations", _id("server_id")),
    _cmd("node.worker", "servers", "Воркер: start/stop/restart", "/api/harness/servers/{server_id}/worker", _id("server_id"),
         P("action", "enum", enum=("start", "stop", "restart")), rev="null", confirm=True),
    _cmd("node.check", "servers", "Пресет проверки", "/api/harness/servers/{server_id}/checks", _id("server_id"),
         P("preset", "enum", enum=("pytest", "typecheck", "test", "build", "git-status", "git-diff")),
         P("workspace_revision", required=False, max=128), P("run_id", "uuid", required=False),
         P("deadline_s", "int", required=False, lo=1, hi=600), rev="null"),
    _cmd("node.cleanup.preview", "servers", "Очистка: что будет удалено", "/api/harness/servers/{server_id}/cleanup/preview", _id("server_id"),
         P("keep", "int", required=False, lo=0, hi=100), rev="null"),
    _cmd("node.cleanup.execute", "servers", "Очистка: исполнить показанный preview", "/api/harness/operations/{operation_id}/cleanup",
         _id("operation_id"), P("preview_digest", "digest"), confirm=True),
    _read("operation.get", "servers", "Операция сервера", "/api/harness/operations/{operation_id}", _id("operation_id")),
    _read("copies.list", "copies", "Копии роя", "/api/roy/copies"),
    _cmd("copies.delete", "copies", "Удалить копию", "/api/roy/copies/{name}", P("name", "name", where="path"),
         P("confirm_name", "name", key="confirm"), rev="none", method="DELETE", style="plain", confirm=True),
    _read("rollback.points", "rollback", "Точки отката", "/api/rollback/points", P("task_id", "uuid", required=False, where="query"), _limit()),
    _read("rollback.preview", "rollback", "Что изменит откат", "/api/rollback/points/{point_id}/preview", _id("point_id"),
          P("expected_revision", "revision", where="query")),
    _read("rollback.receipt", "rollback", "Итог отката", "/api/rollback/reverts/{revert_id}", _id("revert_id")),
    _cmd("rollback.capture", "rollback", "Создать точку отката", "/api/rollback/points", P("reason", max=500),
         P("domains", "json"), rev="null"),
    _cmd("rollback.revert", "rollback", "Откатить к точке", "/api/rollback/revert", _id("rollback_point_id", "payload"),
         P("mode", "enum", required=False, enum=("safe", "full")), P("approval_id", "uuid", required=False),
         P("confirmed", "bool", required=False), confirm=True),
    # models / aliases / keys / tools
    _read("models.get", "models", "Модели по ролям", "/api/settings/models"),
    _cmd("models.set", "models", "Сменить модели ролей", "/api/settings/models", P("models", "json"), method="PATCH"),
    _cmd("models.check", "models", "Проверить мост моделей", "/api/settings/models/check", P("bridge", max=300),
         P("model_id", required=False, max=200), rev="none", style="plain"),
    _read("aliases.get", "models", "Алиасы моделей", "/api/settings/model-aliases"),
    _read("credentials.list", "keys", "Ключи (только маски)", "/api/credentials"),
    _read("sources.list", "keys", "Источники моделей", "/api/sources"),
    _cmd("credential.enable", "keys", "Включить/выключить ключ", "/api/credentials/{credential_id}", _id("credential_id"),
         P("manual_enabled", "bool"), method="PATCH", style="versioned", confirm=True),
    _cmd("credential.clear_secret", "keys", "Стереть секрет ключа", "/api/credentials/{credential_id}/secret", _id("credential_id"),
         method="DELETE", style="versioned", confirm=True),
    _cmd("source.enable", "keys", "Включить/выключить источник", _SRC, _id("source_id"), P("manual_enabled", "bool"),
         method="PATCH", style="versioned", confirm=True),
    _cmd("source.model.put", "keys", "Модель источника", _SRC + "/models/{alias}", _id("source_id"), P("alias", "name", where="path"),
         P("upstream_model", max=200), P("max_output_cap", "int", lo=1, hi=1_000_000), P("default_max_output", "int", lo=1, hi=1_000_000),
         P("paid", "bool", required=False), P("free_confirmed", "bool", required=False), method="PUT", style="versioned"),
    _cmd("source.check", "keys", "Проверить источник", _SRC + "/check", _id("source_id"), rev="none", style="none"),
    _read("tools.list", "tools", "Инструменты", "/api/tools"),
    _cmd("tool.update", "tools", "Изменить инструмент", "/api/tools/{tool_id}", _id("tool_id"), P("enabled", "bool", required=False),
         P("price_per_call_usd", "moneynull", required=False), P("base_url", required=False, max=300), method="PATCH"),
    _cmd("tool.check", "tools", "Проверить инструмент (без трат)", "/api/tools/{tool_id}/check", _id("tool_id"), rev="null"),
    # finance
    _read("budget.get", "finance", "Бюджет", "/api/budget"),
    Action("budget.view", "finance", "Бюджет: известно / неизвестно / риск", "GET", "/api/budget",
           (P("range", "enum", required=False, where="query", enum=("1h", "24h", "7d", "30d", "all")),), style="composite"),
    _cmd("budget.set", "finance", "Лимит бюджета", "/api/budget/{scope}", P("scope", "enum", where="path", enum=("paid_global", "consumables")),
         P("limit_usd", "moneynull"), P("enabled", "bool"), method="PATCH", confirm=True),
    _cmd("budget.settle", "finance", "Учесть неопределённый расход", "/api/budget/settle", _id("operation_id", "payload"),
         P("actual_cost_usd", "money"), P("note", required=False, max=500), rev="null", confirm=True),
    _cmd("budget.unblock", "finance", "Снять блокировку бюджета", "/api/budget/unblock", P("scopes", "json"), rev="null", confirm=True),
    _read("usage.get", "finance", "Расход", "/api/usage", P("range", "enum", required=False, where="query", enum=("1h", "24h", "7d", "30d", "all")),
          P("bucket", "enum", required=False, where="query", enum=("hour", "day", "month"))),
    _read("usage.raw", "finance", "Расход: сырые события", "/api/usage/raw", P("tail", "int", required=False, where="query", lo=1, hi=500)),
    _read("tokens.get", "finance", "Токены", _ROYAL + "/tokens", P("days", "int", required=False, where="query", lo=1, hi=90),
          P("hours", "int", required=False, where="query", lo=1, hi=168)),
    _read("limits.get", "finance", "Лимиты агента", "/api/settings/agent-limits"),
    _cmd("limits.set", "finance", "Сменить лимиты агента (null = значение окружения)", "/api/settings/agent-limits",
         P("max_steps", "intnull", lo=10, hi=5000), P("max_tokens", "intnull", lo=256, hi=32768), method="PATCH"),
    # Posts use integer CAS in a plain body, not Wire command receipts. Never retry a create automatically.
    _read("posts.list", "posts", "Черновики постов", "/api/posts", P("status", "enum", required=False, where="query",
          enum=("draft", "approved", "rejected", "sent", "failed"))),
    _read("posts.get", "posts", "Пост", "/api/posts/{post_id}", _id("post_id")),
    _cmd("posts.validate", "posts", "Проверить Telegram HTML", "/api/posts/validate", P("html", max=20000),
         P("caption", "bool", required=False), rev="none", style="plain"),
    _cmd("posts.create", "posts", "Создать черновик", "/api/posts", P("html", max=20000), P("title", required=False, max=200, allow_empty=True),
         P("channel_ref", "uuid", required=False), rev="none", style="plain", confirm=True),
    _cmd("posts.edit", "posts", "Изменить пост", "/api/posts/{post_id}", _id("post_id"), P("html", max=20000),
         P("title", required=False, max=200, allow_empty=True), method="PATCH", style="plain_revision", confirm=True),
    _cmd("posts.approve", "posts", "Одобрить пост", "/api/posts/{post_id}/approve", _id("post_id"), style="plain_revision", confirm=True),
    _cmd("posts.reject", "posts", "Отклонить пост", "/api/posts/{post_id}/reject", _id("post_id"),
         P("reason", required=False, max=500), style="plain_revision", confirm=True),
    _read("notifications.get", "notifications", "Настройки уведомлений", "/api/settings/notifications"),
    _cmd("notifications.set", "notifications", "Изменить уведомления", "/api/settings/notifications",
         P("quiet_start_utc_minute", "intnull", lo=0, hi=1439), P("quiet_end_utc_minute", "intnull", lo=0, hi=1439),
         P("owner_utc_offset_minutes", "int", lo=-720, hi=840), P("digest_enabled", "bool"), method="PATCH", confirm=True),
    # reconnaissance: findings / feed / feeds — read-only rows of the SAME owner routes the panel reads; no mutation here.
    _read("findings.list", "findings", "Находки", "/api/findings",
          P("status", "enum", required=False, where="query", enum=("new", "later", "taken", "skip")),
          P("only_no_card", "bool", required=False, where="query"), P("verified_only", "bool", required=False, where="query"),
          P("hide_expired", "bool", required=False, where="query"), P("geo_country", required=False, where="query", max=64),
          P("limit", "int", required=False, where="query", lo=1, hi=200)),
    _read("findings.owner_actions", "findings", "Что ждёт владельца", "/api/findings/owner-actions",
          P("limit", "int", required=False, where="query", lo=1, hi=300)),
    _read("feed.get", "feed", "Лента событий", "/api/feed",
          P("cursor", required=False, where="query", max=200), P("task_id", "uuid", required=False, where="query"),
          P("run_id", "uuid", required=False, where="query"), P("limit", "int", required=False, where="query", lo=1, hi=200)),
    _read("feeds.list", "feeds", "Источники ленты", "/api/feeds",
          P("platform", required=False, where="query", max=50), P("language", required=False, where="query", max=16),
          P("country", required=False, where="query", max=8), P("size_class", required=False, where="query", max=32),
          P("enabled", "bool", required=False, where="query"), P("q", required=False, where="query", max=100)),
    _read("feeds.items", "feeds", "Последние записи источников", "/api/feeds/items",
          P("since", required=False, where="query", max=40), P("limit", "int", required=False, where="query", lo=1, hi=200)),
    _read("feeds.feed_items", "feeds", "Записи одного источника", "/api/feeds/{feed_id}/items", _id("feed_id"),
          P("limit", "int", required=False, where="query", lo=1, hi=200)),
)
BY_ID: dict[str, Action] = {a.id: a for a in CATALOG}
assert len(BY_ID) == len(CATALOG) and all(_ACTION_ID.match(i) for i in BY_ID)


def catalog_frame() -> dict[str, Any]:
    return {"type": "parity.catalog", "version": CATALOG_VERSION, "actions": [a.describe() for a in CATALOG]}


# ---- validation -------------------------------------------------------------------------------------------------------------

def _fail(p: P, why: str) -> ParityError:
    return ParityError(f"{p.name}: {why}")


def _uuid(value: Any, p: P) -> str:
    try:
        text = str(value)
        if str(uuid.UUID(text)) != text:
            raise ValueError
        return text
    except ValueError:
        raise _fail(p, "нужен UUID в нижнем регистре") from None


def _bool(value: Any, p: P) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise _fail(p, "нужно true или false")


def _int(value: Any, p: P) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _fail(p, "нужно целое число")
    try:
        number = int(value)
    except ValueError:
        raise _fail(p, "нужно целое число") from None
    if not p.lo <= number <= p.hi:
        raise _fail(p, f"вне диапазона {p.lo}..{p.hi}")
    return number


def _money(value: Any, p: P) -> str:
    if not isinstance(value, str) or not _MONEY.match(value):
        raise _fail(p, "нужна десятичная строка без знака, до 12 знаков до и после точки")
    return value


def _json(value: Any, p: P) -> Any:
    try:
        data = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        raise _fail(p, "нужен JSON") from None
    if not isinstance(data, (list, dict)) or len(json.dumps(data)) > MAX_JSON:
        raise _fail(p, "нужен JSON-массив или объект до 32 КиБ")
    return data


def coerce(p: P, value: Any) -> Any:
    """One parameter value -> its wire value; raises ParityError. `null` is accepted only by the *null types."""
    if p.type in ("intnull", "moneynull") and (value is None or value == "null"):
        return None
    if p.type == "uuid":
        return _uuid(value, p)
    if p.type == "name":
        if not isinstance(value, str) or not _NAME.match(value):
            raise _fail(p, "нужен идентификатор [A-Za-z0-9._:-]")
        return value
    if p.type == "enum":
        if value not in p.enum:
            raise _fail(p, "допустимо: " + ", ".join(p.enum))
        return value
    if p.type in ("int", "intnull"):
        return _int(value, p)
    if p.type == "bool":
        return _bool(value, p)
    if p.type in ("money", "moneynull"):
        return _money(value, p)
    if p.type == "revision":
        if not isinstance(value, str) or not value.isdigit() or len(value) > 18:
            raise _fail(p, "нужна ревизия — десятичная строка")
        return value
    if p.type == "digest":
        if not isinstance(value, str) or not _DIGEST.match(value):
            raise _fail(p, "нужен sha256 (64 hex)")
        return value
    if p.type == "json":
        return _json(value, p)
    if not isinstance(value, str) or (not p.allow_empty and not value.strip()) or len(value) > p.max or "\0" in value:
        raise _fail(p, f"нужен {'текст' if p.allow_empty else 'непустой текст'} до {p.max} знаков")
    return value


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    body: dict[str, Any] | None
    command_id: str | None
    action: Action


def build_request(action_id: str, params: dict[str, Any] | None = None, *, revision: str | None = None,
                  command_id: str | None = None, confirmed: bool = False) -> Request:
    """Fixed catalog row + validated values -> one HTTP request. Nothing outside the row can be addressed."""
    action = BY_ID.get(action_id) if isinstance(action_id, str) else None
    if action is None:
        raise ParityError("неизвестное действие")
    given = dict(params or {})
    known = {p.name for p in action.params}
    extra = sorted(set(given) - known)
    if extra:
        raise ParityError("неизвестные параметры: " + ", ".join(extra))
    values: dict[str, Any] = {}
    for p in action.params:
        raw = given.get(p.name)
        if p.name not in given or (raw is None and p.type not in ("intnull", "moneynull")):
            if p.required:
                raise _fail(p, "обязательный параметр")
            continue
        values[p.name] = coerce(p, raw)
    if action.mutation and action.confirm and not confirmed:
        raise ParityError("confirmation_required: действие меняет состояние; подтвердите явно (--yes)")
    expected: str | None = None
    if action.rev == "required":
        if revision is None:
            raise ParityError("revision: нужна ревизия объекта из чтения (--revision), иначе перезапись вслепую")
        expected = coerce(P("revision", "revision"), revision)
    elif revision is not None:
        raise ParityError("revision: у этого действия ревизии нет")
    if action.style == "plain_revision" and (expected is None or int(expected) < 1):
        raise ParityError("revision: нужна положительная ревизия поста")
    if command_id is not None and action.style != "command":
        raise ParityError("command_id: у этого действия идентификатора команды нет")
    if action.id == "notifications.set" and ((values["quiet_start_utc_minute"] is None) != (values["quiet_end_utc_minute"] is None)):
        raise ParityError("quiet_start_utc_minute/quiet_end_utc_minute: задайте оба значения или оба null")
    path = action.path
    for p in action.params:
        if p.where == "path":
            path = path.replace("{" + p.name + "}", urllib.parse.quote(str(values[p.name]), safe=""))
    query = [(p.wire(), _qs(values[p.name])) for p in action.params if p.where == "query" and p.name in values]
    if query:
        path += "?" + urllib.parse.urlencode(query)
    fields = {p.wire(): values.get(p.name) for p in action.params if p.where == "payload" and (p.name in values or p.send_null)}
    if action.id == "task.answer" and fields.get("choice_id") is None and fields.get("text") is None:
        raise ParityError("choice_id/text: нужен выбор или текст ответа")
    body: dict[str, Any] | None = None
    cid: str | None = None
    if action.style == "command":
        cid = command_id if command_id is not None else str(uuid.uuid4())
        body = {"schema_version": "0.2", "command_id": _uuid(cid, P("command_id", "uuid")),
                "expected_revision": expected, "payload": fields}
    elif action.style == "plain":
        body = fields
    elif action.style == "plain_revision":
        body = {"expected_revision": int(expected), **fields}
    elif action.style == "versioned":
        body = {"schema_version": "0.2", **({"expected_revision": expected} if action.rev == "required" else {}), **fields}
    elif command_id is not None:
        raise ParityError("command_id: у этого действия идентификатора команды нет")
    return Request(action.method, path, body, cid, action)


def _qs(value: Any) -> str:
    return "true" if value is True else "false" if value is False else str(value)


def execute(client: HttpSwarmdeckClient, req: Request) -> dict[str, Any]:
    """Send ONE request through the owner client (cookie + CSRF, no redirects, no POST retry)."""
    payload = client._req(req.method, req.path, req.body)  # noqa: SLF001 - same package, the one HTTP boundary
    frame: dict[str, Any] = {"type": "parity.result", "action": req.action.id, "mutation": req.action.mutation, "data": payload}
    if req.command_id:
        frame["command_id"] = req.command_id
    return frame


# ---- finance: known / unknown / exposure are separate numbers, an unknown price is never a zero --------------------------

def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


TOKENS_TOP_AGENTS = 50  # backend token_stats.TOP_AGENTS: the by_agent list is cut at this many rows


def finance_view(budget: dict[str, Any], usage: dict[str, Any], tokens: dict[str, Any]) -> dict[str, Any]:
    """Join /api/budget, /api/usage and /tokens without inventing numbers.

    known     - settled amounts only (`known_cost_usd`); never includes unknown-price calls.
    unknown   - calls with an unknown price: their count, coverage and the uncertain operations; the total is None, not 0.
    exposure  - upper bounds of dispatched/uncertain/held reservations (can still become cost; not spent yet).
    limit     - the owner's policy limit per scope (None while unconfigured); remaining comes from the server.
    credits   - non-USD credits per (service, unit): known amount and unknown count, never merged into USD or into each other.
    other     - requests that are not LLM calls (registrations, captcha, other) and calls that were never sent.
    children  - token usage per task of each root (root + children); cost is NOT attributed: JEV calls are not recorded as usage.
                The server cuts the list at TOKENS_TOP_AGENTS and to a window: both are reported (`children_partial`, `tokens_window`).
    """
    totals = usage.get("totals") if isinstance(usage.get("totals"), dict) else {}
    unknown_count = totals.get("unknown_cost_count")
    scopes = []
    for scope in budget.get("scopes") or []:
        policy = scope.get("policy") or {}
        scopes.append({
            "scope": policy.get("scope"), "revision": policy.get("revision"), "enabled": policy.get("enabled"),
            "configured": policy.get("configured"), "limit_usd": policy.get("limit"), "known_usd": scope.get("known_cost_usd"),
            "exposure_usd": _sum(scope.get("unsettled_bounds_usd"), scope.get("held_bounds_usd")),
            "unsettled_usd": scope.get("unsettled_bounds_usd"), "held_usd": scope.get("held_bounds_usd"),
            "remaining_usd": scope.get("remaining_usd"), "blocked": scope.get("blocked")})
    by_root: dict[str, list[dict[str, Any]]] = {}
    agents = [r for r in tokens.get("by_agent") or [] if isinstance(r, dict)]
    credits = [{"service": c.get("service"), "unit": c.get("unit"), "known_amount": c.get("known_amount"),
                "unknown_count": c.get("unknown_count")} for c in totals.get("credits_by_unit") or [] if isinstance(c, dict)]
    other = {k: totals.get(k) for k in ("registrations", "captcha_solves", "other_requests", "not_sent_count")}
    for row in agents:
        by_root.setdefault(str(row.get("root_id")), []).append({
            "task_id": row.get("task_id"), "role": row.get("role"), "depth": row.get("depth"), "state": row.get("state"),
            "tokens_in": row.get("tokens_in"), "tokens_out": row.get("tokens_out"), "calls": row.get("calls")})
    return {
        "type": "parity.finance", "scopes": scopes,
        "known_usd": totals.get("known_cost_usd"),
        "unknown": {"count": unknown_count, "total_usd": None if unknown_count else totals.get("cost_usd"),
                    "is_unknown": bool(unknown_count), "coverage": totals.get("coverage"),
                    "uncertain": budget.get("uncertain") or []},
        "exposure_usd": totals.get("reserved_upper_bound_usd"), "uncertain_count": totals.get("uncertain_count"),
        "children": [{"root_id": root, "agents": rows} for root, rows in by_root.items()],
        "credits_by_unit": credits, "other_components": other,
        "attribution": {"jev": "not_recorded", "children": "tokens_only", "children_partial": len(agents) >= TOKENS_TOP_AGENTS,
                        "tokens_window": {"days": tokens.get("days"), "hours": tokens.get("hours")}},
    }


def _sum(*values: Any) -> str | None:
    parts = [_dec(v) for v in values]
    if any(v is None for v in parts):
        return None
    total = sum((v for v in parts if v is not None), Decimal(0))
    return format(total.normalize(), "f") if total else "0"


# the token report is a day window (max 90): the nearest window that covers the usage range
_RANGE_DAYS = {"1h": 1, "24h": 1, "7d": 7, "30d": 30, "all": 90}


def run_composite(client: HttpSwarmdeckClient, action_id: str, params: dict[str, Any]) -> dict[str, Any]:
    if action_id != "budget.view":
        raise ParityError("неизвестное действие")
    rng = params.get("range") or "24h"
    if rng not in _RANGE_DAYS:
        raise ParityError("range: допустимо: " + ", ".join(_RANGE_DAYS))
    extra = sorted(set(params) - {"range"})
    if extra:
        raise ParityError("неизвестные параметры: " + ", ".join(extra))
    budget = execute(client, build_request("budget.get", {}))["data"]
    usage = execute(client, build_request("usage.get", {"range": rng}))["data"]
    tokens = execute(client, build_request("tokens.get", {"days": _RANGE_DAYS[rng]}))["data"]
    return finance_view(budget, usage, tokens)


def run_action(client: HttpSwarmdeckClient, action_id: str, params: dict[str, Any] | None = None, *, revision: str | None = None,
               command_id: str | None = None, confirmed: bool = False) -> dict[str, Any]:
    action = BY_ID.get(action_id)
    if action is not None and action.style == "composite":
        if revision is not None or command_id is not None:
            raise ParityError("revision/command_id: у чтения ревизии и идентификатора команды нет")
        return run_composite(client, action_id, dict(params or {}))
    return execute(client, build_request(action_id, params, revision=revision, command_id=command_id, confirmed=confirmed))


__all__ = ["ParityError", "OwnerClientError", "CATALOG", "BY_ID", "build_request", "execute", "run_action", "catalog_frame", "finance_view"]
