# Sqwidix v0.1.4.0.5 (`0.1.9`) — декомпозиция по зонам

Основа: [PLAN.md](./PLAN.md), вершина ветки `v0.1.4.0-work` после закрытия `0.1.4.0.4`.
Заготовка для сверки (не сливать вслепую): `origin/preview/v0.1.4.0.5-s134-15-conversation-tabs`.

## Волны и непересекающиеся зоны

| Волна | Зона | Пункты | Владение файлами | Зависимости |
|---|---|---|---|---|
| W1 (∥) | `U1-CONVERSATION-TABS` | `S134-15` | `harness-app/` (`src/renderer/**`, `tests/ui/**`, при необходимости E2E) | — |
| W1 (∥) | `W1-WEB-AUTH` | `S138-06` | `harness-remote/src/harness_remote/web_auth.py`, `harness/tests/test_web_auth.py` | — |
| W1 (∥) | `W2-WEB-STREAM` | `S138-05` | `harness-remote/src/harness_remote/web_stream.py`, `harness/tests/test_web_stream.py` | — |
| W2 | `I1-WEB-GATEWAY` | `S138-05`, `S138-06` | `harness-remote/src/harness_remote/web_gateway.py`, `harness-remote/src/harness_remote/cli_plugins.py`, `harness/tests/test_web_gateway.py` | W1 |
| W3 | `D1` | — | Манифесты `0.1.9`, `CHANGELOG.md`, `scripts/check-docs`, docs `0.1.4.0.5`, тег `v0.1.4.0.5`, Draft Release | W2 |

## Требования к зонам

- **`U1-CONVERSATION-TABS` (`S134-15`)**:
  - 8 вкладок осмотра разговора (`files`, `commits`, `planner`, `terminal`, `browser`, `usage`, `project`, `tasklist`, read-only) и управляемый split-разделитель (`30%`–`65%`, pointer и клавиатура), без поломки существующих вкладок (`diff`/`swarm`/`nodes`/`plan`) и узких вьюпортов (`320×568`, `360×640`, `390×800`).
- **`W1-WEB-AUTH` (`S138-06`)**:
  - Отказ от wildcard-bind (`0.0.0.0`, `::`, `*`, пустой хост) по умолчанию; разрешение только loopback или явных не-wildcard адресов.
  - Одноразовый токен в стартовом URL → обмен на HMAC-подписанную `HttpOnly`, `SameSite=Lax` cookie (`Secure` при HTTPS / доверенном `X-Forwarded-Proto: https`, `Cache-Control: no-store`).
  - `PairingStore` (0600-опциональное хранилище, короткий одноразовый pairing-код для второго браузера, ограничение попыток/блокировка перебора).
  - Строгий `Host`/`Origin` fence (отказ для `Origin: null` и чужих `Origin`/`Host`).
- **`W2-WEB-STREAM` (`S138-05`)**:
  - Ограниченное replay-кольцо событий с курсором `(epoch, seq)` и `truncation_watermark`; при промахе по `epoch` или `seq < truncated_before_seq` отдача явного события `resync_required`/`truncated`.
  - Форматирование SSE (`id: <epoch>:<seq>`) и чистый stdlib RFC 6455 WebSocket-кодек (рукопожатие + text/ping/pong/close).
  - Тонкий контракт поверхности: только `status`, `review` и лёгкий `steer`, без чата и без произвольной записи/выполнения.
- **`I1-WEB-GATEWAY`**:
  - Интеграция `WebAuthGate` + `WebStreamBroker` в тонком stdlib web-шлюзе `harness_remote/web_gateway.py` + подкоманда `web` в `harness_remote/cli_plugins.py`, без включения HTTP-сервера в минимальное CLI-ядро `sqwidix` (`test_jev.py` и `minimal_cli_wheel.py` остаются зелёными).
