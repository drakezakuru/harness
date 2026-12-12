# Sqwidix v0.1.4.0 — руководство пользователя

## Установка и обновление

Пакеты предназначены для Linux x64 и arm64. Выберите AppImage или DEB для своего варианта
Desktop и архитектуры. Для полной проверки скачайте файлы из манифеста `SHA256SUMS` и файл
подписи `SHA256SUMS.sigstore.json` в один каталог.

```bash
sha256sum --check --strict SHA256SUMS
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity 'https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.4.0' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
```

Для обновления с v0.1.3 завершите активный цикл или сохраните его контрольную точку. Закройте
приложение и установите v0.1.4 в том же варианте Desktop: каталог данных, профиль модели и
история сеансов сохраняются, контрольные точки v0.1.3 продолжаются текущей версией. Откройте
проект, проверьте профиль модели и историю. Для CLI проверьте `sqwidix --version` — ожидается
`0.1.4`.

Откат: на копии пользовательских данных установите пакет v0.1.3 и убедитесь, что старый профиль
открывается и сеанс продолжается. Не откатывайте рабочую копию данных без резервной проверки.

Поддерживаемая матрица v0.1.4 — Linux x64 и arm64. На целевых Linux-платформах доступность
разблокировки рабочего пространства зависит от механизма Desktop; на прочих платформах
операция может завершиться с `unlock_unavailable`.

## Подключение модели

Укажите базовый URL и точный Model ID в настройках Desktop. Кнопка «Проверить модель»
обращается к каталогу и проверяет ID. В CLI команда `doctor` показывает эти проверки отдельно.
Добавьте `--test-generation`, чтобы явно отправить модели один короткий синтетический запрос
(он может расходовать квоту).

```bash
sqwidix init --model-url 'http://127.0.0.1:12040/v1' --model 'local'
sqwidix doctor --offline
sqwidix doctor --offline --test-generation --json
sqwidix run --offline 'Покажи структуру проекта'
```

Для провайдера с ключом передайте в `init` флаг `--model-key-file` и путь к файлу с правами
`0600` вне репозитория. Файл содержит строку `SQWIDIX_API_KEY=...` (допускается
`HARNESS_API_KEY`). В JSON-отчёте ищите `model`, `model.id` и `model.generation`.

Именованные маршруты сохраняются в профиле и переключаются посреди сессии:

```toml
[profiles.fast]
base_url = "http://127.0.0.1:12040/v1"
model = "local-fast"

[model.architect]      # план — архитектор
base_url = "https://api.example/v1"
model = "big-model"

[model.editor]         # применение — редактор
base_url = "https://api.example/v1"
model = "fast-model"
```

Переключение — `/model <имя>` в чате или действие `switch_llm`; при отсутствии профиля
используется основной маршрут, при ошибке — настроенный fallback.

## Бюджет: только время и шаги (A20)

В 0.1.4 у задачи нет лимита токенов. Ключ `[limits].tokens` — ошибка конфигурации, а
cycle-команды с `tokens` отвергаются: токены не являются бюджетом ни на одном входе. Бюджет —
время, шаги и раунды review→fix:

```toml
[limits]
steps = 100          # мягкий: финальный ход, partial
seconds = 1800       # жёсткий wall-clock: отказ до вызова, seconds_exhausted
cycles = 24          # раунды review→fix
max_children = 3     # одновременные дети
max_depth = 3        # глубина вложенности
```

Отсутствие строки или `"off"` означает «без лимита». Мягкий лимит исчерпан — финальный ход и
отчёт с `partial`; жёсткий (`seconds`) — остановка с `seconds_exhausted` и возможностью
продолжить позже. Счётчики токенов по-прежнему пишутся в журнал и `/status` как факт
потребления, но ничего не ограничивают. В Desktop кнопка «Raise limit» добавляет минуты к
дедлайну цикла; поля «Token limit» больше нет.

## Режимы plan и goal

Plan-режим — свойство сессии, а не глобальная настройка. В нём разрешены чтение, поиск, web,
`ask_user` и `finish`; запись, edit, browser и MCP запрещены, единственная разрешённая запись —
файл плана в каталоге сессии. Переключение:

```bash
sqwidix chat --offline --mode plan
```

В чате — `/plan` и `/build`. `plan_write` переводит сессию в `waiting_plan`; продолжение — после
`plan.approve`.

Goal-режим (`/goal` в чате) ведёт задачу к цели с независимым verifier'ом: он требует свежее
tool-доказательство (цитата вывода или exit code), иначе цикл продолжается. Пауза всегда имеет
причину: `interrupted`, `verifier_failed`, `no_progress`, `limit`. `/goal-draft` собирает
черновик цели с проверками из идей проекта; запуск — только после подтверждения владельца.

## Субагенты

Действие `spawn` запускает дочернюю роль с отдельным worktree; `background: true` возвращает
`child_id` сразу, а результат приходит событием `background-result`. `wait_children` остаётся
блокирующим, продолжение ребёнка — по `child_id` или `task_id`. Результат роли проверяется по
JSON-схеме (`summary`, `files`, `findings`, `openQuestions` / `filesChanged`, `testsRun`,
`blockers` / `verdict`, `findings`, `evidence`); несоответствие — `invalid_role_result`.

Ограничения: до 6 спавнов за вызов и до 20 живых субагентов на корень, плюс `max_children` и
`max_depth`. Бюджет детей — только шаги и время. Роли могут сужать набор инструментов
(`disallowed_tools`) и получать ограниченный, отредактированный AGENTS.md проекта
(`inject_agents_md`).

## Сессии, чекпоинты и rewind

Чекпоинт создаётся на каждую мутирующую запись. Посмотреть точки и откатиться:

```bash
sqwidix sessions rewind <session_id> --list
sqwidix sessions rewind <session_id> --to 12 --files --dry-run
sqwidix sessions rewind <session_id> --to 12 --both --yes
```

Режимы: `--files` — только файлы, `--task` (`--conversation`) — только разговор, `--both` — и
файлы, и разговор. Восстановление не удаляет историю: создаётся fork с append-only
restore-событием. В чате доступен `/rewind`.

## Headless CLI

```bash
sqwidix run --offline --output-format json 'Собери отчёт'
sqwidix run --offline --ephemeral 'Проверь сборку'
sqwidix config dump --format toml
```

`--output-format json` печатает один финальный объект `{session_id, response, stats, error,
warnings}`; JSONL остаётся при `--json`. `--ephemeral` не пишет сессию и чекпоинт на диск
(CI/корпус); handoff для эфемерной сессии отвечает кодом 2. `config dump` не ходит в сеть и
редактирует секреты; неизвестный ключ конфигурации по-прежнему ошибка запуска.

## Инструменты

- `edit` — SEARCH/REPLACE-блоки с точным совпадением и допуском ведущих пробелов, подсказкой
  «did you mean»; после трёх неудач — fallback на `write`.
- `code_map` — read-only карта символов и ссылок с ранжированием; размер — через artifact
  offload, без token-бюджета.
- `run_background` / `stop_background` — фоновый запуск с событием завершения в журнале и чате.
- `skill_view` возвращает базовый каталог скилла, поэтому `scripts/`, `references/` и `assets/`
  резолвятся относительно скилла.
- Auto-commit после успешного батча правок — по умолчанию выключен; при включении сообщение
  детерминировано, есть trailer `Co-authored-by`, push не выполняется.

## Подтверждения, JEV и доверие

`[approvals]` задаёт правила «только человек» и auto-approve по классам:

```toml
[approvals]
human_only = ["write:path=release/*"]
auto_approve = ["read_project"]
```

Классы: `read_project`, `read_all`, `write_project`, `write_all`, `browser`, `mcp`. Правило
`human_only` не может быть удовлетворено ни JEV, ни auto-approve — только явным подтверждением
владельца; в non-interactive это `permission_required` и остановка. Auto-approve не отменяет
JEV для опасных действий.

`[jev] mode = "off"` разрешён в local-first профиле: в `doctor` и в отчёте появляется строка
«JEV выключен (решение владельца)». В server/careful JEV обязателен.

Автономные режимы (`goal`, `auto`, `spawn`) требуют доверенной рабочей папки:

```bash
sqwidix trust allow .
sqwidix trust list
sqwidix trust deny .
```

В non-interactive недоверенная папка даёт `permission_required`.

## ACP и MCP

`sqwidix acp` поднимает ACP-сервер на stdio: `initialize`, `session.new/load/cancel`,
`session/update` (`agent_message_chunk`, `tool_call`, `tool_call_update`),
`session.requestPermission`. Секреты ACP-клиента хранятся только в памяти.

Streamable HTTP MCP работает за `network_gate`: per-server allowlist, redaction и запрет в
read-only режимах. В plan-режиме MCP-действия запрещены.

## Скиллы

```bash
sqwidix skills search <запрос>
sqwidix skills install <id> --scope project
sqwidix skills install <id> --scope global
sqwidix skills list
```

Архив скилла проверяется строго до распаковки: один корень, имя равно id, без symlink,
hardlink, traversal и скрытых файлов, YAML-подмножество без eval. Назначение (`project` или
`global`) печатается до записи.

## Desktop

Карта состояний включает `rate_limited`, `awaiting_user_confirmation` и `user_rejected`
отдельными статусами. При обрыве связи показывается уведомление с grace-периодом, статусом
«still reconnecting» и кнопкой Retry. Context X-Ray показывает состав контекста и использование
окна — без введения лимитов. Вопросы владельцу поддерживают до 6 структурированных карточек с
заголовком, вариантами, множественным выбором, своим ответом, заметками и preview.

## Диагностика

| Состояние | Действие |
|---|---|
| Каталог недоступен | Проверьте базовый URL, сеть и состояние провайдера. |
| Каталог доступен, ID не подтверждён | Сверьте точный идентификатор и формат каталога. |
| HTTP 401/403 | Проверьте ключ API и доступ к выбранной модели (в том числе формат `KEY=VALUE`). |
| HTTP 404 | Проверьте базовый URL с версией API и Model ID. |
| Временный HTTP 429 | Посмотрите время повтора (UTC) и `Retry-After`; повтор ограничен политикой маршрута. В Desktop доступна кнопка «Отменить ожидание модели». |
| `seconds_exhausted` | Окно времени закрыто; продолжите сессию позже или увеличьте `seconds`. |
| `cycles_exhausted` | Достигнут потолок раундов review→fix. |
| `permission_required` | Нужно подтверждение владельца или `sqwidix trust allow` для автономного режима. |
| `invalid_role_result` | Ребёнок вернул результат не по JSON-схеме роли; смотрите журнал сессии. |
