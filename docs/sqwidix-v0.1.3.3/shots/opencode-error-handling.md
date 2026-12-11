<!-- Источник: клон https://github.com/sst/opencode, commit dc5307426a86a0949beb8d55f6e8d5a5b9ebf59e.
     Лицензия репозитория: MIT. Это конспект фактов с ссылками на файлы, не копия кода. -->

# opencode v2.5.1: обработка ошибок (конспект по коду)

Проверено 2026-12-11 в клоне `/home/deck/.cache/harness-research-2026-12/opencode`.

## Ретраи провайдера

Файл `packages/core/src/model-retry.ts`:

- Общий график: экспонента от 2 с, но не больше 10 с на паузу, 10 повторов; с джиттером
  суммарно около 84 с ожидания (67–101 с).
- `Retry-After` от провайдера учитывается, но ограничен 15 минутами
  (`RETRY_AFTER_MAX = Duration.toMillis("15 minutes")`).
- Отдельный бюджет для «машина не имеет сетевого пути к провайдеру»
  (`ENOTFOUND`, `EAI_AGAIN`, `ENETUNREACH`, `EHOSTUNREACH`, `ENETDOWN`):
  экспонента до 30 с, окно до 1 часа (`UNREACHABLE_WINDOW`).
- Ошибки сертификата не ретраятся: другой попыткой не исправить.
- Таймауты ограничены 3 повторами (`MAX_TIMEOUT_RETRIES`), чтобы мёртвый провайдер не держал
  вызов почти час.
- Одноразовые вызовы (текст, картинки, решения) ретраятся только если провайдер явно не
  запускал запрос: rate limit, 503/529, `not-sent`, `ECONNREFUSED`/`ENOTFOUND`/`EAI_AGAIN`;
  не больше 3 повторов (`ONE_SHOT_RETRIES`).

## Лимит шагов

Файл `packages/core/src/session/runner/llm.ts`:

- `loaded.agent.info.steps` — положительное число шагов у агента.
- На последнем шаге инструменты не исполняются, в запрос добавляется сообщение
  `MAX_STEPS_PROMPT`: «This is your last step: tools won't run. Reply with what you did,
  what's left, and what to do next.»
- Если включён Code Mode с финальным инструментом, текст другой: «This is your last step:
  only <tool> will run. Call <tool> now with your result.»

## Обрыв по лимиту вывода

Файл `packages/core/src/session/runner/llm.ts`:

- `CONTINUE_AFTER_OUTPUT_LIMIT`: при `stop reason: length` модель просят не извиняться и не
  повторяться, а разбить оставшуюся работу на меньшие куски.

## Прерывание

Файл `packages/core/src/tool/plugin/session-interrupt.ts`:

- Инструмент `interrupt` останавливает сессию, её фоновые команды и детей рекурсивно.
- Сессия не может прервать себя или сессию выше себя.

## Пустые ответы

В просмотренном ядре отдельного счётчика «пустой ответ модели» или ошибки протокола не
найдено. Пустой текстовый ответ не является ошибкой протокола: ответ может состоять из
вызова инструмента или быть пустым текстом. Это отличие от нашего `parse_action`, где
пустой финальный контент — `empty_final` и ошибка протокола.
