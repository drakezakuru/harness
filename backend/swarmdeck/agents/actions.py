"""Протокол действий цикла: модель отвечает ОДНИМ JSON-объектом; всё остальное — отказ разбора, а не догадка."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from swarmdeck.services.patch_text import DEFAULT_STRATEGY, MATCH_STRATEGIES, normalize_strategy

MAX_ACTION_BYTES = 32_768
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
_ACI_FIELDS = frozenset({"max_result_size_chars", "execution_timeout"})


class ActionError(ValueError):
    """Ответ модели не соответствует протоколу (текст ошибки безопасен для возврата модели)."""


@dataclass(frozen=True)
class Fetch:
    url: str
    max_chars: int = 4000


@dataclass(frozen=True)
class Search:
    query: str
    language: str | None = None
    limit: int = 5


@dataclass(frozen=True)
class ToolCall:
    """Вызов инструмента из реестра владельца (поиск Parallel, веб-агент, X): платный, только с известной ценой."""

    tool: str
    query: str
    limit: int = 5
    url: str | None = None


@dataclass(frozen=True)
class BrowserNavigate:
    url: str


@dataclass(frozen=True)
class BrowserClick:
    locator: dict[str, str]


@dataclass(frozen=True)
class BrowserType:
    locator: dict[str, str]
    text: str


@dataclass(frozen=True)
class BrowserExtract:
    max_chars: int = 20_000


@dataclass(frozen=True)
class BrowserScreenshot:
    pass


@dataclass(frozen=True)
class BrowserDownload:
    locator: dict[str, str]


@dataclass(frozen=True)
class Spawn:
    role: Literal["researcher", "finder", "browser", "coder"]
    goal: str


@dataclass(frozen=True)
class DraftFinding:
    terms: dict[str, Any]
    evidence_ids: tuple[str, ...] = ()
    expires_text: str | None = None
    credentials_in_post: bool = False
    is_referral: bool = False


@dataclass(frozen=True)
class SaveKey:
    """Сохранение полученного ключа в хранилище.

    `service` — идентификатор сервиса (он же связывает ключ с находкой), `secret` —
    сам ключ, `login` — логин или почта аккаунта, если заводился. Секрет уходит
    только в хранилище: в наблюдении агенту возвращается маска.
    """

    service: str
    secret: str
    label: str = ""
    login: str | None = None
    endpoint: str | None = None


@dataclass(frozen=True)
class ReportUpdate:
    """UPD-пост («закончилось», «пофиксили»): пометка существующей карточки, а не новый оффер."""

    service_id: str
    offer_kind: Literal["llm", "hosting", "proxy", "other"]
    kind: Literal["expired", "changed_terms"]
    note: str
    evidence_ids: tuple[str, ...]
    plan_ref: str | None = None
    campaign_ref: str | None = None


@dataclass(frozen=True)
class WaitChildren:
    pass


@dataclass(frozen=True)
class Ask:
    question: str
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class JevAsk:
    """Вопрос решателю JEV от самого агента: без `criteria` — вероятность «да» (noul), с `criteria` — выбор варианта."""

    instructions: str
    criteria: dict[str, str] | None = None


@dataclass(frozen=True)
class Finish:
    outcome: Literal["completed", "partial", "failed"]
    summary: str
    limitations: tuple[str, ...] = ()
    artifact_ids: tuple[str, ...] = field(default=())
    report: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    self_check: dict[str, Any] | None = None  # шаг verify: критерии задачи, что сделано/чем проверено/что не вышло/следующий шаг


@dataclass(frozen=True)
class FeedRead:
    """Чтение собранного из «Источников информации»: подсказки, где искать; цитировать можно только открытые fetch страницы."""

    platform: str | None = None
    feed_id: str | None = None
    query: str | None = None
    limit: int = 10


@dataclass(frozen=True)
class TelegramAction:
    kind: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class ReadFile:
    """Чтение файла в рабочем каталоге агента (пути вне каталога отвергает порт).

    `offset` — байтовый сдвиг страницы; `next_offset` в наблюдении ведёт к следующей.
    Два поля ACI (предел результата и таймаут) переопределяют контракт действия,
    но не могут выйти за жёсткие границы контракта.
    """

    path: str
    max_chars: int = 20000
    offset: int = 0
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0


@dataclass(frozen=True)
class WriteFile:
    """Запись файла целиком; каталог создаётся, выход за workspace запрещён."""

    path: str
    content: str


@dataclass(frozen=True)
class EditFile:
    """Точная замена первого вхождения `old` на `new`: файл не переписывается целиком."""

    path: str
    old: str
    new: str


@dataclass(frozen=True)
class Bash:
    """Команда в workspace агента: таймаут ограничен, вывод усечён."""

    command: str
    timeout: int = 120
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0


@dataclass(frozen=True)
class ListDir:
    """Список каталога в workspace: имена и размеры, без рекурсии."""

    path: str = "."
    max_entries: int = 200
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0


@dataclass(frozen=True)
class SearchFiles:
    """Поиск подстроки (без учёта регистра) по файлам workspace: путь, строка, фрагмент."""

    pattern: str
    path: str = "."
    max_results: int = 50
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0


@dataclass(frozen=True)
class Patch:
    """Несколько замен в одном файле за один ход: стратегии exact/ignore_indent/normalized_ws и replace_all."""

    path: str
    hunks: tuple[dict[str, Any], ...]
    strategy: str = DEFAULT_STRATEGY
    replace_all: bool = False


@dataclass(frozen=True)
class MemoryNote:
    """Заметка агента в его MEMORY.md: факты о задаче, которые переживают сжатие истории."""

    note: str


@dataclass(frozen=True)
class SkillsView:
    """Полный текст скилла из ./skills агента (в системный промпт попадает только индекс)."""

    name: str
    max_chars: int = 20000
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0


@dataclass(frozen=True)
class Code:
    """Code-as-action: один Python-блок вместо цикла инструментов; исполняется с лимитами и без сети."""

    code: str
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0
    memory_mb: int = 0


@dataclass(frozen=True)
class RepoMapView:
    """Карта репозитория: список файлов с символами и размерами либо поиск по имени символа."""

    query: str = ""
    path_prefix: str = ""
    max_chars: int = 20_000
    max_result_size_chars: int = 0
    execution_timeout: float = 0.0


Action = TelegramAction | Fetch | Search | ToolCall | FeedRead | BrowserNavigate | BrowserClick | BrowserType | BrowserExtract | BrowserScreenshot | BrowserDownload | Spawn | WaitChildren | Ask | JevAsk | Finish | DraftFinding | ReportUpdate | ReadFile | WriteFile | EditFile | Bash | ListDir | SearchFiles | Patch | SkillsView | MemoryNote | Code | RepoMapView | ListDir | SearchFiles | SkillsView


def _str(data: dict[str, Any], key: str, *, limit: int, required: bool = True) -> str | None:
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ActionError(f"поле «{key}» должно быть непустой строкой до {limit} символов")
    return value


def _int(data: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ActionError(f"поле «{key}» должно быть целым от {lo} до {hi}")
    return value


def _float(data: dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ActionError(f"поле «{key}» должно быть числом от {lo} до {hi}")
    return float(value)


def parse_action(text: str) -> Action:
    raw = text.strip()
    if len(raw.encode("utf-8")) > MAX_ACTION_BYTES:
        raise ActionError("ответ слишком длинный")
    if (match := _FENCE.match(raw)) is not None:
        raw = match.group(1)
    if _CONTROL.search(raw):
        raise ActionError("в ответе недопустимые управляющие символы (разрешены только перевод строки и табуляция)")
    try:
        data = json.loads(raw, strict=False)  # переводы строк и табы внутри строк — частая ошибка моделей в длинных отчётах: принимаются
    except json.JSONDecodeError as exc:
        around = raw[max(0, exc.pos - 40): exc.pos + 40].replace("\n", "\\n")
        raise ActionError(f"ответ должен быть одним JSON-объектом без текста вокруг ({exc.msg}, строка {exc.lineno}, столбец {exc.colno}, рядом: …{around}…)") from None
    except (ValueError, RecursionError):  # глубокая вложенность в пределах лимита байтов — тоже ошибка формата, а не сбой запуска
        raise ActionError("ответ должен быть одним JSON-объектом") from None
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        raise ActionError("нужен объект с полем «action»")
    kind = data["action"]
    if kind in {"telegram_draft", "telegram_media", "telegram_chat_context", "telegram_status", "telegram_sources"}:
        if set(data) != {"action", "payload"} or not isinstance(data["payload"], dict):
            raise ActionError("Telegram действие требует объект payload")
        return TelegramAction(kind, data["payload"])
    allowed: dict[str, set[str]] = {
        "fetch": {"action", "url", "max_chars"}, "search": {"action", "query", "language", "limit"},
        "tool": {"action", "tool", "query", "limit", "url"},
        "feed_read": {"action", "platform", "feed_id", "query", "limit"},
        "browser_navigate": {"action", "url"}, "browser_click": {"action", "locator"},
        "browser_type": {"action", "locator", "text"}, "browser_extract": {"action", "max_chars"},
        "browser_screenshot": {"action"}, "browser_download": {"action", "locator"},
        "read_file": {"action", "path", "max_chars", "offset"} | _ACI_FIELDS, "write_file": {"action", "path", "content"},
        "edit_file": {"action", "path", "old", "new"}, "bash": {"action", "command", "timeout"} | _ACI_FIELDS,
        "list_dir": {"action", "path", "max_entries"} | _ACI_FIELDS,
        "search_files": {"action", "pattern", "path", "max_results"} | _ACI_FIELDS,
        "patch": {"action", "path", "hunks", "strategy", "replace_all"}, "skills_view": {"action", "name", "max_chars"} | _ACI_FIELDS,
        "code": {"action", "code", "memory_mb"} | _ACI_FIELDS,
        "repo_map": {"action", "query", "path_prefix", "max_chars"} | _ACI_FIELDS,
        "memory_note": {"action", "note"},
        "spawn": {"action", "role", "goal"}, "wait_children": {"action"}, "ask": {"action", "question", "choices"},
        "jev.ask": {"action", "instructions", "criteria"},
        "finish": {"action", "outcome", "summary", "limitations", "artifact_ids", "report", "review", "self_check"},
        "draft_finding": {"action", "terms", "evidence_ids", "expires_text", "credentials_in_post", "is_referral"},
        "save_key": {"action", "service", "secret", "label", "login", "endpoint"},
        "report_update": {"action", "service_id", "offer_kind", "plan_ref", "campaign_ref", "kind", "note", "evidence_ids"},
    }
    if kind not in allowed:
        raise ActionError("неизвестное действие")
    extra = set(data) - allowed[kind]
    if extra:
        raise ActionError("лишние поля в действии")
    if kind == "fetch":
        return Fetch(_str(data, "url", limit=2048) or "", _int(data, "max_chars", 4000, 1, 20000))
    if kind == "search":
        language = _str(data, "language", limit=16, required=False)
        return Search(_str(data, "query", limit=512) or "", language, _int(data, "limit", 5, 1, 20))
    if kind == "feed_read":
        return FeedRead(
            _str(data, "platform", limit=16, required=False), _str(data, "feed_id", limit=64, required=False),
            _str(data, "query", limit=100, required=False), _int(data, "limit", 10, 1, 30),
        )
    if kind == "tool":
        return ToolCall(
            _str(data, "tool", limit=40) or "", _str(data, "query", limit=512) or "", _int(data, "limit", 5, 1, 50),
            _str(data, "url", limit=2048, required=False),
        )
    if kind == "browser_navigate":
        return BrowserNavigate(_str(data, "url", limit=2048) or "")
    if kind in ("browser_click", "browser_type", "browser_download"):
        locator = data.get("locator")
        if not isinstance(locator, dict) or set(locator) != {"kind", "value"}:
            raise ActionError("поле «locator» должно содержать kind и value")
        if locator.get("kind") not in ("css", "role", "text"):
            raise ActionError("locator.kind: css, role или text")
        parsed_locator = {
            "kind": _str(locator, "kind", limit=16) or "",
            "value": _str(locator, "value", limit=2048) or "",
        }
        if kind == "browser_click":
            return BrowserClick(parsed_locator)
        if kind == "browser_download":
            return BrowserDownload(parsed_locator)
        return BrowserType(parsed_locator, _str(data, "text", limit=4096) or "")
    if kind == "browser_extract":
        return BrowserExtract(_int(data, "max_chars", 20_000, 1, 100_000))
    if kind == "browser_screenshot":
        return BrowserScreenshot()
    if kind == "read_file":
        return ReadFile(
            _str(data, "path", limit=512) or "", _int(data, "max_chars", 20_000, 1, 200_000),
            _int(data, "offset", 0, 0, 2**40),
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
        )
    if kind == "write_file":
        return WriteFile(_str(data, "path", limit=512) or "", _str(data, "content", limit=200_000) or "")
    if kind == "edit_file":
        return EditFile(
            _str(data, "path", limit=512) or "", _str(data, "old", limit=20_000) or "",
            _str(data, "new", limit=200_000, required=False) or "",
        )
    if kind == "bash":
        return Bash(
            _str(data, "command", limit=8192) or "", _int(data, "timeout", 120, 1, 600),
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
        )
    if kind == "list_dir":
        return ListDir(
            _str(data, "path", limit=512, required=False) or ".", _int(data, "max_entries", 200, 1, 1000),
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
        )
    if kind == "search_files":
        return SearchFiles(
            _str(data, "pattern", limit=512) or "", _str(data, "path", limit=512, required=False) or ".",
            _int(data, "max_results", 50, 1, 500),
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
        )
    if kind == "patch":
        strategy = normalize_strategy(data.get("strategy", DEFAULT_STRATEGY))
        if strategy not in MATCH_STRATEGIES:
            raise ActionError("strategy: exact, ignore_indent или normalized_ws")
        replace_all = data.get("replace_all", False)
        if not isinstance(replace_all, bool):
            raise ActionError("replace_all: true или false")
        raw_hunks = data.get("hunks")
        if not isinstance(raw_hunks, list) or not 1 <= len(raw_hunks) <= 20:
            raise ActionError("hunks: список из 1–20 замен")
        hunks = []
        for item in raw_hunks:
            if not isinstance(item, dict) or not {"old", "new"} <= set(item) or set(item) - {"old", "new", "strategy", "replace_all"}:
                raise ActionError("каждый hunk: объект с old и new (плюс strategy/replace_all)")
            hunk_strategy = normalize_strategy(item.get("strategy", strategy))
            if hunk_strategy not in MATCH_STRATEGIES:
                raise ActionError("hunk.strategy: exact, ignore_indent или normalized_ws")
            hunk_replace_all = item.get("replace_all", replace_all)
            if not isinstance(hunk_replace_all, bool):
                raise ActionError("hunk.replace_all: true или false")
            hunks.append({
                "old": _str(item, "old", limit=20_000) or "",
                "new": _str(item, "new", limit=200_000, required=False) or "",
                "strategy": hunk_strategy,
                "replace_all": hunk_replace_all,
            })
        return Patch(_str(data, "path", limit=512) or "", tuple(hunks), strategy, replace_all)
    if kind == "skills_view":
        return SkillsView(
            _str(data, "name", limit=200) or "", _int(data, "max_chars", 20_000, 1, 200_000),
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
        )
    if kind == "code":
        return Code(
            _str(data, "code", limit=30_000) or "",
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
            _int(data, "memory_mb", 0, 0, 2048),
        )
    if kind == "repo_map":
        return RepoMapView(
            _str(data, "query", limit=200, required=False) or "",
            _str(data, "path_prefix", limit=512, required=False) or "",
            _int(data, "max_chars", 20_000, 128, 200_000),
            _int(data, "max_result_size_chars", 0, 0, 200_000),
            _float(data, "execution_timeout", 0.0, 0.0, 660.0),
        )
    if kind == "memory_note":
        return MemoryNote(_str(data, "note", limit=4000) or "")
    if kind == "spawn":
        role = data.get("role")
        if role not in ("researcher", "finder", "browser", "coder"):
            raise ActionError("роль подзадачи: researcher, finder, browser или coder")
        return Spawn(role, _str(data, "goal", limit=4096) or "")
    if kind == "draft_finding":
        terms, evidence = data.get("terms"), data.get("evidence_ids", [])
        if not isinstance(terms, dict) or not terms:
            raise ActionError("поле «terms» должно быть объектом с условиями предложения")
        if not isinstance(evidence, list) or len(evidence) > 10 or not all(isinstance(v, str) and len(v) <= 64 for v in evidence):
            raise ActionError("evidence_ids: до десяти id из результатов fetch")
        flags = [data.get(name, False) for name in ("credentials_in_post", "is_referral")]
        if not all(isinstance(flag, bool) for flag in flags):
            raise ActionError("credentials_in_post и is_referral: true или false")
        return DraftFinding(terms, tuple(evidence), _str(data, "expires_text", limit=300, required=False), flags[0], flags[1])
    if kind == "save_key":
        service = _str(data, "service", limit=128)
        secret = _str(data, "secret", limit=4096)
        if not service or not secret:
            raise ActionError("save_key: нужны поля service и secret")
        if len(secret) < 8:
            raise ActionError("save_key: secret слишком короткий — похоже, это не ключ")
        return SaveKey(
            service,
            secret,
            _str(data, "label", limit=200, required=False) or "",
            _str(data, "login", limit=200, required=False),
            _str(data, "endpoint", limit=500, required=False),
        )
    if kind == "report_update":
        evidence = data.get("evidence_ids")
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 10 or not all(isinstance(v, str) and len(v) <= 64 for v in evidence):
            raise ActionError("evidence_ids: от одного до десяти id из результатов fetch (откуда взята пометка)")
        if data.get("offer_kind") not in ("llm", "hosting", "proxy", "other") or data.get("kind") not in ("expired", "changed_terms"):
            raise ActionError("offer_kind: llm|hosting|proxy|other; kind: expired|changed_terms")
        return ReportUpdate(
            _str(data, "service_id", limit=128) or "", data["offer_kind"], data["kind"], _str(data, "note", limit=300) or "",
            tuple(evidence), _str(data, "plan_ref", limit=128, required=False), _str(data, "campaign_ref", limit=128, required=False),
        )
    if kind == "wait_children":
        return WaitChildren()
    if kind == "ask":
        choices = data.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 4 or not all(isinstance(c, str) and c.strip() and len(c) <= 200 for c in choices):
            raise ActionError("варианты ответа: до четырёх непустых строк")
        return Ask(_str(data, "question", limit=2000) or "", tuple(choices))
    if kind == "jev.ask":
        criteria = data.get("criteria")
        if criteria is not None and (
            not isinstance(criteria, dict) or not 2 <= len(criteria) <= 24
            or not all(isinstance(k, str) and 0 < len(k) <= 64 and isinstance(v, str) and 0 < len(v) <= 200 for k, v in criteria.items())
        ):
            raise ActionError("criteria: от 2 до 24 вариантов «имя: смысл» (имя до 64 знаков, смысл до 200)")
        return JevAsk(_str(data, "instructions", limit=2000) or "", criteria)
    outcome = data.get("outcome")
    if outcome not in ("completed", "partial", "failed"):
        raise ActionError("итог: completed, partial или failed")
    limitations = data.get("limitations", [])
    artifacts = data.get("artifact_ids", [])
    if not isinstance(limitations, list) or not all(isinstance(v, str) and len(v) <= 500 for v in limitations) or len(limitations) > 20:
        raise ActionError("ограничения: список строк")
    if not isinstance(artifacts, list) or not all(isinstance(v, str) for v in artifacts) or len(artifacts) > 50:
        raise ActionError("артефакты: список id")
    report = data.get("report")
    if report is not None and not isinstance(report, dict):
        raise ActionError("report: объект")
    review = data.get("review")
    if review is not None and not isinstance(review, dict):
        raise ActionError("review: объект")
    self_check = data.get("self_check")
    if self_check is not None and not isinstance(self_check, dict):
        raise ActionError("self_check: объект")
    return Finish(outcome, _str(data, "summary", limit=4000) or "", tuple(limitations), tuple(artifacts), report, review, self_check)
