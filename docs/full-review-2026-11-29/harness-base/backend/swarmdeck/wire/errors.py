"""C0: закрытый набор кодов ошибок, Error DTO и исключение сервисов."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from dontdo.guards.base import GuardViolation
from swarmdeck.wire.types import ID, Count, Revision


class ErrorCode(StrEnum):
    unauthenticated = "unauthenticated"
    forbidden = "forbidden"
    approval_required = "approval_required"
    not_found = "not_found"
    stale_revision = "stale_revision"
    stale_run = "stale_run"
    idempotency_conflict = "idempotency_conflict"
    operation_unknown = "operation_unknown"
    state_conflict = "state_conflict"
    cursor_expired = "cursor_expired"
    payload_too_large = "payload_too_large"
    validation_error = "validation_error"
    unsupported_schema = "unsupported_schema"
    unsupported_feature = "unsupported_feature"
    system_paused = "system_paused"
    budget_unknown = "budget_unknown"
    budget_exceeded = "budget_exceeded"
    resource_wait = "resource_wait"
    rate_limited = "rate_limited"
    authority_unavailable = "authority_unavailable"
    network_not_ready = "network_not_ready"
    dependency_unavailable = "dependency_unavailable"


HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.unauthenticated: 401,
    ErrorCode.forbidden: 403,
    ErrorCode.approval_required: 403,
    ErrorCode.not_found: 404,
    ErrorCode.stale_revision: 409,
    ErrorCode.stale_run: 409,
    ErrorCode.idempotency_conflict: 409,
    ErrorCode.operation_unknown: 409,
    ErrorCode.state_conflict: 409,
    ErrorCode.cursor_expired: 410,
    ErrorCode.payload_too_large: 413,
    ErrorCode.validation_error: 422,
    ErrorCode.unsupported_schema: 422,
    ErrorCode.unsupported_feature: 422,
    ErrorCode.system_paused: 423,
    ErrorCode.budget_unknown: 423,
    ErrorCode.budget_exceeded: 423,
    ErrorCode.resource_wait: 423,
    ErrorCode.rate_limited: 429,
    ErrorCode.authority_unavailable: 503,
    ErrorCode.network_not_ready: 503,
    ErrorCode.dependency_unavailable: 503,
}

# Сообщения общие: без эха значений, секретов, путей и тел upstream.
_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.unauthenticated: "Требуется вход.",
    ErrorCode.forbidden: "Действие не разрешено.",
    ErrorCode.approval_required: "Нужно подтверждение владельца.",
    ErrorCode.not_found: "Объект не найден.",
    ErrorCode.stale_revision: "Объект изменился: перечитайте его и повторите решение.",
    ErrorCode.stale_run: "Запуск устарел и больше не владеет задачей.",
    ErrorCode.idempotency_conflict: "Этот идентификатор команды уже использован с другим содержимым.",
    ErrorCode.operation_unknown: "Исход внешнего действия неизвестен: нужна сверка.",
    ErrorCode.state_conflict: "Состояние не допускает это действие.",
    ErrorCode.cursor_expired: "Курсор устарел: загрузите свежий снимок.",
    ErrorCode.payload_too_large: "Вход слишком большой.",
    ErrorCode.validation_error: "Некорректные данные.",
    ErrorCode.unsupported_schema: "Версия схемы не поддерживается.",
    ErrorCode.unsupported_feature: "Возможность не поддерживается.",
    ErrorCode.system_paused: "Система на паузе.",
    ErrorCode.budget_unknown: "Стоимость не определена: платное действие заблокировано.",
    ErrorCode.budget_exceeded: "Лимит расходов исчерпан.",
    ErrorCode.resource_wait: "Ресурс занят: ожидайте.",
    ErrorCode.rate_limited: "Слишком много запросов.",
    ErrorCode.authority_unavailable: "Источник полномочий недоступен: новые эффекты запрещены.",
    ErrorCode.network_not_ready: "Сеть не готова: новые эффекты запрещены.",
    ErrorCode.dependency_unavailable: "Зависимость недоступна.",
}

_RETRYABLE = frozenset(
    {
        ErrorCode.rate_limited,
        ErrorCode.authority_unavailable,
        ErrorCode.network_not_ready,
        ErrorCode.dependency_unavailable,
        ErrorCode.resource_wait,
        ErrorCode.system_paused,
    }
)


class FieldError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    code: str


class ErrorDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: ErrorCode
    message: str
    retryable: StrictBool
    correlation_id: ID
    current_revision: Revision | None = None
    retry_after_ms: Count | None = None
    operation_id: ID | None = None
    field_errors: list[FieldError] = []


class SwarmError(Exception):
    """Ошибка прикладного уровня с кодом Wire. `retryable` не разрешает слепой повтор мутации."""

    def __init__(
        self,
        code: ErrorCode,
        message: str | None = None,
        *,
        retryable: bool | None = None,
        current_revision: str | None = None,
        retry_after_ms: int | None = None,
        operation_id: str | None = None,
        field_errors: list[FieldError] | None = None,
    ) -> None:
        self.code = code
        self.message = message or _MESSAGES[code]
        self.retryable = code in _RETRYABLE if retryable is None else retryable
        self.current_revision = current_revision
        self.retry_after_ms = retry_after_ms
        self.operation_id = operation_id
        self.field_errors = field_errors or []
        super().__init__(f"{code.value}: {self.message}")

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.code]

    def to_dto(self, correlation_id: str) -> ErrorDTO:
        return ErrorDTO(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            correlation_id=correlation_id,
            current_revision=self.current_revision,
            retry_after_ms=self.retry_after_ms,
            operation_id=self.operation_id,
            field_errors=self.field_errors,
        )


def error_from_guard(violation: GuardViolation) -> SwarmError:
    """Нарушение границы → код Wire; неизвестный код не расширяет набор, а даёт `forbidden`."""
    try:
        code = ErrorCode(violation.code)
    except ValueError:
        code = ErrorCode.forbidden
    return SwarmError(code, violation.message)


def error_from_validation(exc: ValidationError) -> SwarmError:
    """Ошибки pydantic → `validation_error` без эха входных значений."""
    errors = exc.errors(include_input=False, include_url=False)
    fields = []
    too_long = False
    for e in errors:
        code = e["type"]
        if "text_too_long" in str(e.get("ctx", {}).get("error", "")):
            code, too_long = "text_too_long", True
        fields.append(FieldError(field=".".join(str(p) for p in e["loc"]) or "$", code=code))
    return SwarmError(
        ErrorCode.payload_too_large if too_long else ErrorCode.validation_error, field_errors=fields
    )
