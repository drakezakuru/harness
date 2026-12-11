<!-- Источник: клон https://github.com/AnnenkovLabs/flecten, тег v0.2.6,
     commit 735383702ad31e84dbb03e00e7b2e236fa0b03cb.
     Лицензия: AGPL-3.0. Здесь только собственные UX-наблюдения и ссылки на файлы;
     код и фрагменты кода flecten не переносятся. -->

# flecten v0.2.6: UX-наблюдения (конспект)

## Talker + Worker

Источники: `README.md`, `docs/TALKER-WORKER.md`, `prompts/response-summary.md`.

- Две изолированные сессии под одним интерфейсом: Talker разговаривает, Worker исполняет.
  Пользователь видит один «связный» агент: Talker говорит от первого лица и не упоминает
  Worker/Talker/брифинги.
- Включение: «Separate conversation from execution» в Settings > Models; применяется к новым
  чатам. `session.started.role` фиксирует архитектуру на момент создания чата.
- Модели: основная, отдельные Talker и Worker, роли субагентов, Vision. В dual-role чате
  выбор модели в композере задаёт Worker, Talker берёт свою; не задан Worker — наследует
  основную, не задан Talker — наследует Worker.
- Worker вызывается инструментом `worker` с пятью операциями: `start`, `steer`, `resume`,
  `status`, `stop`. Одновременно не больше одного Worker на чат; повторный `start` при
  активном Worker отклоняется в пользу `steer`.
- Talker имеет только чтение/поиск и `skill`; все изменения файлов и shell — у Worker.
- `start` принимает либо `task` (сжатый английский бриф, последняя дословная цитата
  пользователя сохраняется в `userConstraints`), либо структурный `assignment` с
  `acceptanceCriteria` (`tool_result` / `model_assertion`), `expectedOutputs`, границами шагов.
- Приёмка: успешные результаты инструментов текущей ревизии привязываются к открытым
  критериям; завершение с `tool_result`-критерием без успешного инструмента отклоняется.
  Steering или замечание Twin повышает `revision` и переоткрывает критерии.
- Во время работы Worker пользователь может писать Talker: Send — steer на следующей
  границе шага, Queue — на следующий запуск, Stop Worker — только Worker, общий Stop — оба.
- Каждый ход Talker занимает своё место между карточками инструментов Worker; внутренние
  инструменты (`worker`, `ask_talker`, `criterion`, `context`) скрыты из ленты.
- Прогресс Worker к Talker коалесцируется: не чаще одного автоматического пробуждения раз в
  2.5 минуты, завершение — сразу.
- Компактится только Worker; Talker всегда хранит полную историю диалога.
- Персистентность: один общий очередь событий, Worker-события в конвертах `worker.event`;
  после краха незавершённый Worker помечается interrupted, shell-команды слепо не повторяются.

## Интерактивные HTML-ответы

Источники: `README.md`, `prompts/response-summary.md`, `docs/SECURITY.md`,
`src/app/summary-interactions.ts`.

- Два вида HTML-блоков в ответе: `<status>...</status>` для промежуточного прогресса и
  `<summary>...</summary>` / `<complete>...</complete>` для финального результата.
  Закрытие `</summary>` завершает задачу. Вопросы и обычная беседа — Markdown вне HTML.
- Встроенный набор классов без кастомного CSS/JS: `.lead`, `.meta`, `.callout`, `.pill-row`,
  `.stat-grid`, `.bars`, `.thumb`, `.infobox`, `.flow`, `.timeline`, `.diagram`, таблицы с
  `data-sort`, `input[type=search][data-filter]`, табы `data-tabs`, disclosure `data-toggle`,
  копирование `data-copy`.
- Навигация: `flecten://settings/<section>`, `flecten://panel/<panel>`, `flecten://models`,
  `flecten://file?path=...&line=...`.
- Интерактив: `window.flectenSummary` или декларативные `data-deliver`, `data-capture`,
  `data-value`, `data-flush`; `deliver({ when, delayMs })` с режимами `next-message`,
  `after-delay`, `after-first-interaction`, `on-action`.
- Клики проверяются как настоящий пользовательский жест; скрипт внутри отчёта не может
  подделать клик. Захваты — недоверенные данные, не инструкции; значения ≤ 256 символов,
  имена ≤ 64; сырой ввод и секреты не захватываются.
- HTML рендерится в iframe с opaque origin, `sandbox="allow-scripts"`, без сети и вложенных
  фреймов; доступ к parent DOM/диску запрещён.
- Четыре ритма доставки: ждать следующего сообщения, сразу по кнопке, после первых кликов,
  после таймера.

## Субагенты

Источники: `docs/PROMPTS.md`, `docs/TOOLS.md`, `docs/SECURITY.md`.

- Инструмент `task` с операциями `run` / `list` / `wait` / `stop`; `run` требует `agent` и
  `prompt`, `wait`/`stop` — `id`. Дочерняя сессия делит рабочее дерево, имеет свой журнал,
  бюджет и потолок 30 минут.
- Роли: `Explore` (read-only, 12 ходов, 24k токенов), `Implement` (правки, 40 ходов, 96k),
  `Review` (read-only аудит, 20 ходов, 48k). Выход — JSON по схеме: `summary`, `files`,
  `findings`, `openQuestions`; `filesChanged`, `testsRun`, `blockers`; `verdict`, `findings`,
  `evidence`.
- Права ребёнка — строгое пересечение своих прав, прав родителя и `allowedTools` активного
  скилла родителя. Любой вызов, требующий интерактивного подтверждения, у ребёнка сразу
  отклоняется.
- Остановка родителя завершает `wait`, но не убивает ребёнка; для остановки ребёнка — `stop`.

## Twin

Источники: `docs/TWIN.md`, `README.md`.

- Twin — «буквальный клон пользователя»: отдельный persona-профиль, учится из импортов
  транскриптов 10 харнессов (Claude Code, Codex, Cursor, OpenCode, OMP, Gemini CLI, Kilo,
  DeepSeek, Command Code, сам Flecten) и на лету из сообщений/реакций/раздражения.
- До 50 000 дедуплицированных сообщений локально, до 200 «живых» правил с дословными
  цитатами и интенсивностью (`like`, `delight`, `anger`).
- Базовые read-only инструменты: `read`, `grep`, `glob`, `inspect_messages`.
- Наблюдает за работой, может вклиниться в чат как `actor: "twin"` в первом лице
  пользователя; модель не знает, что это Twin, и воспринимает как прямое указание.
- После завершения аудитирует summary и доказательства; `revise` запускает новый прогон в
  той же ветке.
- Вопросы Worker `ask` сначала уходят Twin; реальные security/filesystem approvals остаются
  за `PermissionEngine`.
- Неудачный review-вызов Twin не считается одобрением; новый ввод пользователя отменяет
  in-flight вердикты; stop отменяет активные review.
- Нет фиксированных потолков шагов/ревизий, но есть детерминированные doom-loop guards
  (повторы символов/слов/предложений, осцилляции вызовов, повторные директивы).
- Хранение: `.flecten/twin.json` (schema v2, атомарная запись), отдельно от
  `.flecten/memory.json`.
