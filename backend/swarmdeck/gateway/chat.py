"""OpenAI-совместимый chat completions: строгий разбор запроса, тело для источника, usage из ответа.

Неподдержанное поле — явный 422 `unsupported_feature`, а не тихая потеря. Тело запроса и ответа в журналы
и ошибки не попадает.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError

from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_validation

log = logging.getLogger("swarmdeck.gateway.chat")
MAX_BODY_BYTES = 8 * 1024 * 1024  # Wire: тело модельного запроса до 8 MiB

# Поля, которые шлюз умеет проводить без потерь (tools — сквозная передача для CLI-кодеров). Всё прочее (response_format, vision, …) требует
# согласованной матрицы возможностей и до неё отвергается.
SUPPORTED_FIELDS = frozenset(
    {
        "model", "messages", "temperature", "top_p", "stop",
        "stream", "n", "presence_penalty", "frequency_penalty", "seed",
        "tools", "tool_choice", "parallel_tool_calls", "stream_options",
    }
)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["system", "user", "assistant", "tool"]
    content: StrictStr | None = None
    tool_calls: list[dict[str, Any]] | None = Field(default=None, max_length=128)
    tool_call_id: StrictStr | None = Field(default=None, max_length=200)
    name: StrictStr | None = Field(default=None, max_length=200)
    reasoning_content: StrictStr | None = None  # рассуждения «думающих» моделей возвращаются CLI обратно в историю


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    model: StrictStr = Field(min_length=1, max_length=200)
    messages: list[Message] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    stop: StrictStr | list[StrictStr] | None = None
    stream: StrictBool = False
    n: StrictInt = 1
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    seed: StrictInt | None = None
    tools: list[dict[str, Any]] | None = Field(default=None, max_length=128)
    tool_choice: StrictStr | dict[str, Any] | None = None
    parallel_tool_calls: StrictBool | None = None
    stream_options: dict[str, Any] | None = None

    @property
    def user_request_count(self) -> int:
        """Пользовательские запросы для оценки расхода квоты: tool-attachments и служебные
        сообщения не считаются (L8-QUOTA-CLASS)."""
        from swarmdeck.services import provider_errors

        return provider_errors.count_user_requests(m.model_dump(exclude_none=True) for m in self.messages)


_LEGACY_TOKEN_KEYS = frozenset({"maxtokens", "maxcompletiontokens", "maxoutputtokens"})


def _legacy_token_paths(value: Any, *, path: str = "") -> list[str]:
    """Return every legacy cap location before a schema can ignore or translate it away."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            sub = f"{path}.{name}" if path else name
            if isinstance(key, str) and key.casefold().replace("_", "").replace("-", "") in _LEGACY_TOKEN_KEYS:
                found.append(sub)
            found.extend(_legacy_token_paths(item, path=sub))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found.extend(_legacy_token_paths(item, path=f"{path}[{index}]"))
    return found


def reject_legacy_token_limits(value: Any) -> None:
    """Reject legacy caps by presence, including null and case/separator/camel aliases."""
    legacy = sorted(_legacy_token_paths(value))
    if legacy:
        raise SwarmError(
            ErrorCode.unsupported_feature,
            "A20: token budgets are removed. Omit max_tokens/max_output_tokens/max_completion_tokens "
            "and use seconds/steps/cycles budgets.",
            field_errors=[FieldError(field=name, code="a20_unsupported_budget") for name in legacy],
        )


def parse_chat_request(raw: bytes) -> ChatRequest:
    if len(raw) > MAX_BODY_BYTES:
        raise SwarmError(ErrorCode.payload_too_large)
    try:
        data = strict_json_loads(raw)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.validation_error)
    reject_legacy_token_limits(data)
    unsupported = sorted(set(data) - SUPPORTED_FIELDS)
    if unsupported:
        log.info("неподдержанные поля запроса: %s", ",".join(name[:40] for name in unsupported[:20]))  # только имена, не значения
        raise SwarmError(
            ErrorCode.unsupported_feature,
            field_errors=[FieldError(field=name, code="unsupported_field") for name in unsupported[:20]],
        )
    try:
        request = ChatRequest.model_validate(data)
    except ValidationError as exc:
        log.info("запрос отклонён: %s", "; ".join(f"{'.'.join(map(str, e['loc']))[:60]}:{e['type']}" for e in exc.errors()[:8]))  # места и типы, не значения
        raise error_from_validation(exc) from exc
    if request.n != 1:
        raise SwarmError(
            ErrorCode.unsupported_feature, field_errors=[FieldError(field="n", code="only_one_choice")]
        )
    return request


def upstream_payload(request: ChatRequest, *, upstream_model: str) -> dict[str, Any]:
    """Тело для источника: модель и контент без token budget; usage включается только в потоке."""
    body: dict[str, Any] = request.model_dump(exclude_none=True)
    body["model"] = upstream_model
    body.pop("stream_options", None)  # учёт расхода нужен шлюзу: клиентская настройка потока не принимается
    if request.stream:
        body["stream_options"] = {"include_usage": True}
    return body


def encode(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def with_request_nonce(messages: list[dict[str, Any]], nonce: str) -> list[dict[str, Any]]:
    """Помечает запрос уникальным nonce, не меняя смысла реплик агента.

    Точный мост ведёт журнал по sha256 тела и отвечает 409 `client_unknown_hold` на повтор ТОГО ЖЕ
    тела после неполного (unknown) исхода. Повтор с тем же телом не даст ответа модели — нужен
    именно новый запрос. Метка добавляется в последнее сообщение пользователя (как в живой пробе
    моста), исходное содержимое сохраняется; при отсутствии user-сообщения добавляется новое.
    """
    if not nonce or any(c in nonce for c in "\r\n"):
        raise ValueError("invalid request nonce")
    out: list[dict[str, Any]] = [dict(m) for m in messages]
    for index in range(len(out) - 1, -1, -1):
        if out[index].get("role") == "user":
            content = out[index].get("content")
            out[index] = {**out[index], "content": f"{content if isinstance(content, str) else ''} [req:{nonce}]".strip()}
            break
    else:
        out.append({"role": "user", "content": f"[req:{nonce}]"})
    return out


def request_hash(payload: dict[str, Any], *, adapter: str, source_id: str, source_revision: int, alias: str) -> str:
    """Хэш для идемпотентности: адаптер + источник + выбранная модель + нормализованное тело (без токенов)."""
    canonical = json.dumps(
        {"adapter": adapter, "source": source_id, "source_revision": source_revision, "alias": alias, "body": payload},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Правдоподобный предел токенов одного запроса (контекст самых больших моделей — единицы миллионов). Больше — это не измерение,
# а сбой или обман источника: такой счётчик не принимается как число (иначе он падал бы на границе контракта до расчёта).
SANE_TOKENS = 100_000_000


@dataclass
class UsageReport:
    tokens_in: int | None = None
    tokens_out: int | None = None
    reported_model: str | None = None
    anomalous: bool = False  # источник прислал счётчик вне правдоподобных пределов: стоимость неизвестна, резерв остаётся границей

    @property
    def complete(self) -> bool:
        return self.tokens_in is not None and self.tokens_out is not None


def _usage_from(obj: Any) -> UsageReport:
    report = UsageReport()
    if isinstance(obj, dict):
        model = obj.get("model")
        report.reported_model = model if isinstance(model, str) else None
        usage = obj.get("usage")
        if isinstance(usage, dict):
            tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if isinstance(tin, int) and not isinstance(tin, bool) and tin >= 0:
                if tin > SANE_TOKENS:
                    report.anomalous = True
                else:
                    report.tokens_in = tin
            if isinstance(tout, int) and not isinstance(tout, bool) and tout >= 0:
                if tout > SANE_TOKENS:
                    report.anomalous = True
                else:
                    report.tokens_out = tout
    return report


def parse_usage(body: bytes) -> UsageReport:
    """usage из JSON-ответа без потока. Не JSON-объект — `ValueError` (исход тогда неизвестен); нет usage — пустой отчёт."""
    data = json.loads(body)  # json.JSONDecodeError и UnicodeDecodeError — подклассы ValueError
    if not isinstance(data, dict):
        raise ValueError("response is not a JSON object")
    return _usage_from(data)


class SseUsageScanner:
    """Ищет usage в потоке SSE по мере прохождения байт, не копируя поток целиком (строка ≤ 1 MiB)."""

    MAX_LINE = 1024 * 1024

    def __init__(self) -> None:
        self._buffer = b""
        self._dropping = False
        self.report = UsageReport()
        self.done = False

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                if len(self._buffer) > self.MAX_LINE:
                    self._buffer, self._dropping = b"", True
                return
            line, self._buffer = self._buffer[:newline].rstrip(b"\r"), self._buffer[newline + 1 :]
            if self._dropping:
                self._dropping = False
                continue
            if len(line) > self.MAX_LINE:  # сверхдлинная строка, пришедшая вместе с переводом строки: тоже не разбирается
                continue
            self._line(line)

    def _line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if data == b"[DONE]":
            self.done = True
            return
        try:
            parsed = _usage_from(json.loads(data))
        except (ValueError, UnicodeDecodeError):
            return
        if parsed.reported_model and not self.report.reported_model:
            self.report.reported_model = parsed.reported_model
        if parsed.anomalous:
            self.report.anomalous = True
            self.report.tokens_in = self.report.tokens_out = None  # принятые ранее счётчики недействительны: стоимость неизвестна
        if parsed.complete and not self.report.anomalous:
            self.report.tokens_in, self.report.tokens_out = parsed.tokens_in, parsed.tokens_out
