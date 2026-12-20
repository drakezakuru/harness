# Sqwidix v0.1.5.0 — подробный план релиза

Внутренняя версия пакета: `0.1.50` (после `0.1.4.9` / `0.1.20`; рабочая ветка `v0.1.5.0-work`).  
База: `main` / `v0.1.4.0-work` (тег `v0.1.4.9` стоит на `844145f`).

## 1. Инварианты и ограничения (обязательно для всех волн)
- **A20**: бюджет ограничивается временем и шагами, токены — никогда не жёсткий лимит.
- **Лицензии**: ядро `sqwidix` и `sqwidix-remote` — только MIT/Apache-2.0/BSD (чистый stdlib там, где это уже инвариант); Desktop `harness-app` — AGPL-3.0-or-later.
- **Безопасность**: запрещено ослаблять `FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`, `confirm.request`, CSP, `sandbox`, `contextBridge`. Секреты не попадают в логи, промпты, JSONL или renderer.
- **Экономия памяти (14 GiB RAM)**: локально запускать только затронутые тесты (Vitest/pytest/Playwright); все браузерные и Electron-тесты — строго с `--workers=1`.
- **Проверки перед коммитом каждой волны**:
  - `npm run typecheck` (при правках `harness-app`)
  - `npm run build` (при правках `harness-app`)
  - `python3 scripts/unwired_guard.py`
  - `python3 scripts/rename_guard.py`
  - `./scripts/check-docs`
- **Stop-points владельца**: публикация релиза и слияние в `main` — только по явному подтверждению.

---

## 2. Решения по 9 кандидатам `scripts/unwired-allowlist.json`

| Модуль | Решение | Волна | Обоснование |
|---|---|---|---|
| `harness.secret_manager` | **Подключить** | W1 | Per-session opaque placeholders, чтобы секреты не попадали в контекст модели и логи |
| `harness.swarm_monitor` | **Подключить** | W1 + W3 | Stall watchdog + генерация `view.json`, показ статуса субагентов в правой панели |
| `harness_remote.remote_mode` | **Подключить** | W2 | Opt-in переключатель local/remote SSH host mode с fail-closed проверками |
| `harness.ui_cards` | **Подключить** | W3 | Интерактивные UI-карточки результатов инструментов (через `sanitizeCardHtml` / CSP) |
| `harness.sqlite_store` | **Удалить** | W1 | Дублирует рабочие JSONL-сессии (`0600`, атомарная запись, диагностика) |
| `harness.tool_registry` | **Удалить** | W1 | Дублирует существующий каталог инструментов |
| `harness.role_router` | **Удалить** | W1 | Не используется; отдельного сценария авто-роутинга ролей нет |
| `harness.tool_passport` | Оставить в allowlist | — | Барьерный планировщик батчей (оптимизация на будущее) |
| `harness.skills_kb` | Оставить в allowlist | — | Индекс базы знаний скиллов (`skills.root` по умолчанию пуст) |

`S136-08` (адаптер SWE-bench) остаётся отложенным. Серверные и распределённые модули (`harness.distributed*`, `harness_remote.server_*`, `harness.worker_adapter` и др.) в этой версии не трогаются.

---

## 3. Архитектурные, продуктовые и роевые задачи (сверх allowlist)

**Главный фокус Sqwidix — система роя (`swarm`) + `Persistent`-режим.** Все новые фичи усиливают работу оркестратора и субагентов, а не раздувают одиночный чат.

> [!NOTE]
> Ориентиры UX ниже вдохновлены открытыми описаниями релизов `AnnenkovLabs/flecten` (`v0.2.5`–`v0.2.9`, AGPL-3.0), `anomalyco/opencode` (`v2.6.1`–`v2.6.6`), `zai-org/ZCode`, `NousResearch/hermes-agent` (`v1.0.4`–`v1.0.7`), `Claude Code`, `OpenAI Codex CLI` (`0.178+`) и `Gemini CLI`. Реализация строго **clean-room**: берутся только идеи и пользовательские сценарии, **без копирования кода**.

### Сводка отбора (одобрено в `v0.1.5.0` / отложено)

- **Одобрено из OpenCode `v2.6.x`**:
  - сайдбар сессий (`Running` / `Unread` / `Recent`) + сворачиваемые `Pinned`/`Projects` + быстрый старт с заголовка проекта + bulk-действия;
  - настраиваемые шорткаты отправки (`Enter` vs `Mod+Enter`);
  - единый Model Picker (Favorites + Recent + Catalog + индикатор reasoning effort);
  - full-width toggle для diff/превью в правой панели;
  - чистый Home-экран (сессии по дням/проектам/хостам) и изоляция настроек/плагинов per-host при `remote_mode`.
- **Одобрено из ZCode**:
  - полноценный `/goal` поверх `Persistent` + роя (план → правки → проверки → итерации до подтверждённого результата, строго A20);
  - режим «вне проекта» (без обязательного git-репо).
- **Одобрено из Hermes `v1.0.4–1.0.7`**:
  - явное уведомление в Desktop при crash-recovery sidecar/субагента;
  - защита сессии от сброса при слишком большом запросе + человекочитаемая диагностика при gateway timeout;
  - process-owned manifest locking при параллельной записи отчётов роя.
- **Одобрено из Claude Code / Codex CLI / Gemini CLI**:
  - жёсткая worktree-граница: изолированный субагент роя не может мутировать основной checkout;
  - lifecycle-хуки `WorktreeCreate`/`WorktreeRemove`/`PreCompact`/`PostCompact`/`PreModelSwitch` с fail-closed блокировкой;
  - запрет чтения сохранённых SSH/cloud-кредов из sandboxed bash по умолчанию + фильтрация чувствительных proxy/TLS переменных из `.env`;
  - жёсткие timeout + abort-handling для внешних вызовов;
  - Command Center-вид в правой панели (pin задач, автоархив завершённых фоновых джобов, параллельные треки роя) и быстрый шорткат отклонения заблокированной команды.
- **Отложено / отклонено (чтобы не раздувать релиз)**:
  - `v0.1.5.1+` (сильные, но отдельные): `Mission Contract` (`mission.md`/`validation-contract.md`, Factory), `/handoff` (Amp), VPS env snapshot + SSH `Takeover` (Cursor), одноразовые `pair`-ссылки (OpenCode), `Architect/Editor` split и Tree-sitter repo map (Aider), read-only `Librarian` (Amp), API key rotation pool (`mini-swe-agent`), синхронный Adversary Mode и Idle-time очередь / Recipes (Goose/ZCode), Remote steering через Telegram.
  - Не берём: `harness/src/harness/distributed/*` (заморожен до реальной 2-й ноды), USD/token-лимиты SwarmDeck (`roy_budget.py` — нарушает A20), Kanban-доска (flecten), DSPy/GEPA self-evolution, in-process LLM, 64 параллельных субагента (на 14 GiB RAM держим текущие лимиты `[subagents]`), Cline/Roo/Kilo.

### Одобрено по результатам ресёрча SwarmDeck и топ-харнесов (3 сабагента)

- **Из нашего SwarmDeck (`backend/swarmdeck/`, проверено по коду)**:
  - `swarm_monitor.py:274-276`: перевести `SwarmNarrator.write_view_atomic` на `0600` + `O_NOFOLLOW` + `fsync`;
  - `zone_merge.py`: добавить **diff secret scan (`blocked_secret`)** и подтверждение **`protected_confirmed`** перед слиянием worktree субагента (`roy_integrator.py`);
  - `hung` ≠ `timeout` (`watchdog.py`): субагенты в `waiting`/`paused`/`permission_ask` никогда не помечаются `hung`;
  - **очистка осиротевших групп процессов + finish marker** (`roy_scope_reaper.py`, лог `0600`) — защита 14 GiB RAM;
  - **идемпотентный `(parent_id, spawn_key)`** и **cancel-tree** (`harness_children.py`, `orchestrator.py`) — повторы не плодят дубликаты, дети не переживают родителя;
  - **`SecretScope(host_id, zones)`** для `remote_mode` (`roy_node_secrets.py`);
  - **курсор `(task_id, seq)` (`after=seq`)** для переподключения к live-событиям субагентов (`agent_events.py`).
- **Из топ-харнесов (Hermes, Claude Code, Codex CLI, OpenCode, Aider, `mini-swe-agent`, OpenHands — clean-room)**:
  - **mid-flight steering субагента** и ранняя остановка с сохранением частичного результата (Hermes Pantheon);
  - **durable delivery ledger (`0600`)** с ACK и `recovered`-меткой для отчётов после краша (Hermes);
  - **skip LLM when unchanged** — хэш файлов/вывода в повторяющихся проверках (Hermes, A20);
  - **content-hash trust gating** для проектных хуков и строгая повторная валидация `updatedInput` (Codex CLI / Claude Code; локальные хуки не могут неявно auto-approve);
  - **auto-lint / auto-test gate** внутри worktree воркера + атомарные step-коммиты до передачи Reviewer'у (Aider);
  - **stateless subprocess bash mode** + лёгкий **Trajectory Inspector** для отладки упавших VPS/headless-запусков (`mini-swe-agent`);
  - **init-failure fallback** для плагинов + `--standalone` режим (OpenCode v2.x);
  - **Overview-метрики** в Command Center/Home: количество запусков, принятые патчи, время и шаги — строго A20 (OpenHands v1.57).
- **Волна 2 ресёрча (Devin, Windsurf, Copilot, Jules, Warp, Anthropic Agent Teams, Zed, MCP 2026, E2B/Daytona — clean-room)**:
  - *Одобрено в `v0.1.5.0`*:
    - **addressable action blocks** в `CycleFeed` (`exit code` + `duration` + `worker ID`, Warp);
    - **attention-transition OS-уведомления** только на `permission_ask`/`blocked_host`/`hung`/`done` с click-to-focus (Warp);
    - **incremental delta review** для фонового `Persistent` Reviewer'а (теги `bug`/`security`/`architecture`/`fyi`, Devin Review 2.0);
    - **opt-in `Follow Agent`** в правой панели diff с мгновенной паузой при действии пользователя (Zed);
    - **pre-mutation editable plan gate** до мультифайловой записи / fan-out роя (Anthropic Agent Teams / Jules);
    - **fail-closed `owned_paths`** до запуска параллельных воркеров (Anthropic Agent Teams);
    - **outbound domain allowlist** (блокировка `169.254.169.254` по умолчанию) + предупреждение `blocked_host` в `CycleFeed` (Copilot / E2B / Daytona).
  - *В очередь `v0.1.5.1+`*: DAG task lock-and-claim, scoped peer mailboxes (`0600`), session forking (CoW + worktree), inline diff comment → running agent, stacked diffs, post-session Knowledge Note proposals, MCP 2026 Elicitation (Form/URL) и stateless `resources/subscribe`, proxy-layer secret injection.
- **Финальный заход ресёрча (Kiro, Replit Agent, Qwen Code, Crush, Harbor/Terminal-Bench, OTel GenAI, Letta/Mem0, Playwright MCP/Stagehand, Sentry/Linear — clean-room)**:
  - *Одобрено в `v0.1.5.0`*:
    - **Bugfix Spec Trio** (`Current` / `Expected` / `Unchanged Behavior`) → передаётся фоновому `Persistent` Reviewer'у (Kiro);
    - **path-scoped steering rules (`fileMatch` globs)** — подгружать компактные правила только под `owned_paths` воркера (Kiro);
    - **failure taxonomy + anti-reward-hacking audit** (`behavioral` / `environment` / `reward-hacking` — ловить ослабленные тесты и хардкод, Harbor/Terminal-Bench);
    - **metadata-only trace capture by default (`0600`)** для безопасной выгрузки логов VPS/Desktop без промптов и секретов (OTel GenAI);
    - **fingerprinted failure intake & dedup** по stack-trace, чтобы не плодить дублирующие воркеры на одну и ту же ошибку (Sentry/Linear).
  - *В очередь `v0.1.5.1+`*: dependency-ordered wave scheduler (Kiro), isolated UI self-test subagent (`--workers=1`, Replit Agent), in-loop screenshot-diff + cached semantic targets (Playwright MCP / Stagehand), interactive terminal handover (`ctrl+t`) и LSP diagnostics adapter (Charm Crush), 2-candidate `Arena` worktree race (Qwen Code), local OTel GenAI latency waterfall, `failing-test-first` bug contract, tiered memory blocks (read-only pinned vs mutable) + conflict-superseding fact chains (Letta/Mem0).

1. **Не раздувать монолит `harness/src/harness/loop.py` (`4 447` строк)**:
   - вынести интеграционные адаптеры для `secret_manager`, `swarm_monitor`, `ui_cards`, `todo`-слияния, `temporal`-контекста и `reviewer`-субагента в отдельные тонкие модули-хелперы;
   - то же правило для `cli.py` (`2 443` строки): новые подкоманды/флаги — в отдельных `cli_*.py`.
2. **Роевые и агентные возможности (clean-room UX)**:
   - **Профили работы рядом с `Composer`** (независимо от выбора модели): `Flash` (минимум шагов, без лишнего аудита всего репо), `Cardinal` (поиск корневой причины), `Persistent` (долгая работа + независимый проверяющий субагент перед закрытием), `Crash Test` (попытка сломать результат на локальных копиях/тестовых данных). Выбор сохраняется в чате/цикле.
   - **Фоновый Reviewer / Diff Critic (`Persistent`)**: результат автора показывается сразу, а отдельный read-only субагент роя параллельно проверяет запрос, diff, список изменённых файлов и результаты команд; замечания приходят в тот же тред (без блокировки просмотра). При расхождении без новых результатов пользователь видит, с чем проверяющий не согласился.
   - **Умное слияние TODO-списка**: если агент/рой прислал сокращённый список дел, открытые пункты не исчезают, пока явно не отмечены выполненными или отменёнными.
   - **Детектор «пообещал шаг и остановился»**: ловить ситуацию, когда после tool-call'а модель обещает следующий шаг, но завершает ход без действия.
   - **Temporal awareness (строго A20)**: агент видит локальное время, смену даты, паузу между сообщениями и время ожидания в очереди; субагенты роя получают **оставшееся время** основной задачи (никаких лимитов по токенам).
   - **Память правок владельца («было → стало»)**: сохранять повторяющиеся исправления (минимум из **2 разных чатов**) с контекстом просьбы, просмотром и удалением в настройках.
   - **Кликабельные ссылки на файлы/строки в Markdown-ответах**: открытие diff/файла прямо из ответа.
   - **Упрощённая вкладка/режим «Код-ревью»**: срез (незакоммиченные правки / последний коммит / ветка) + базовые линзы (корректность, безопасность, тесты) + «исправить выбранные замечания в 1 клик» через рой/агента.
3. **Добиться единого CSS-слоя в настройках**:
   - удалить оставшийся legacy `.ss-*` слой в `src/renderer/styles/settings.css` и перевести все разделы настроек на единый `.sx-*` слой (`controls.css` + `settings-mode.css` + токены);
   - устранить расхождение ритма, кнопок, инпутов и хрупкие `@media`-костыли на узких экранах (`320px`).
4. **Усилить UX ленты цикла и первого экрана Desktop**:
   - свёрнутый по умолчанию прогресс шагов в `CycleFeed` («Выполнено N шагов · изменено M файлов») с раскрытием деталей по клику;
   - безопасные карточки инструментов (`ui_cards`) вместо сырого текстового лога там, где есть структурированный результат;
   - явный визуальный приоритет карточек решений (`Approve` / `Diff` / `PermissionCard` / `Stop`);
   - быстрый `Rewind` конкретного шага прямо из карточки результата (с подтверждением, без потери истории других шагов);
   - более спокойный первый/пустой экран Desktop: меньше конкурирующих контролов и служебных бейджей.
5. **Закрыть дыры в CI/документации, которые уже всплыли на `v0.1.4.9`**:
   - расширить `scripts/check-docs`, чтобы он проверял `docs/sqwidix-v0.1.4.6`–`v0.1.4.9` и `v0.1.5.0+` автоматически (сейчас проверка останавливается на `v0.1.4.5`);
   - добавить pre-tag проверку наличия `USER-GUIDE.md` и `ACCEPTANCE-EVIDENCE.md` (чтобы релизный workflow не падал в `publish-release` после сборки `.deb`);
   - сверить и закрыть устаревшие статусы `in_progress` у `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md` (их код уже в `main`, пометить честно с учётом реальных артефактов/тегов).

---

## 4. Волны реализации

### W1 — Чистка allowlist, `secret_manager`, `swarm_monitor`, базовые роевые хелперы
- Удалить `harness.sqlite_store`, `harness.tool_registry`, `harness.role_router`, их прямые тесты и записи в `scripts/unwired-allowlist.json`.
- Проверить через `grep` отсутствие висячих импортов и упоминаний в коде/документах.
- Подключить `harness.secret_manager` через тонкий модуль-обёртку:
  - замена секретов на opaque placeholders на входе/выходе шагов и при записи журналов/событий;
  - гарантированное отсутствие «сырых» значений секретов в `summary`, JSONL и событиях для Desktop.
- Подключить `harness.swarm_monitor` через тонкий модуль-обёртку:
  - фиксация зависаний субагентов (stall watchdog);
  - атомарная запись `view.json` с правами `0600`.
- Добавить тонкие stdlib-хелперы ядра (без раздувания `loop.py`):
  - **умное слияние TODO-списка** (открытые пункты сохраняются, пока явно не закрыты/отменены);
  - **детектор «пообещал шаг и остановился»**;
  - **Temporal awareness** (время, пауза между сообщениями, оставшееся время задачи для субагентов роя — строго A20).
- Убрать `harness.secret_manager` и `harness.swarm_monitor` из `scripts/unwired-allowlist.json`.
- Тесты:
  - unit/regression pytest на отсутствие утечек секретов (в промпте, JSONL, исключениях, событиях);
  - pytest на срабатывание watchdog и корректный `view.json` при зависании/нормальном завершении/исключении;
  - pytest на слияние TODO, детектор обещания и передачу оставшегося времени в субагенты;
  - `python3 scripts/unwired_guard.py`, `python3 scripts/rename_guard.py`.

### W2 — Remote host mode (`harness_remote.remote_mode`), профили работы и Reviewer роя
- Подключить `harness_remote.remote_mode` как opt-in переключатель local/remote SSH host mode:
  - строгая валидация конфигурации и путей;
  - fail-closed поведение при обрыве SSH, невалидном хосте, таймауте или запрещённой операции (честная ошибка без скрытого fallback на небезопасный путь);
  - секреты/ключи SSH не логируются и не передаются в renderer.
- Реализовать профили работы (`Flash` / `Cardinal` / `Persistent` / `Crash Test`) в конфигурации цикла/чата (отдельно от выбора модели).
- Реализовать **фонового read-only Reviewer / Diff Critic** для `Persistent`-режима (результат автора виден сразу; замечания роевого проверяющего приходят в тот же тред, без блокировки просмотра).
- Добавить хранение повторяющихся правок владельца («было → стало», порог ≥ 2 разных чатов) с просмотром и удалением.
- Убрать `harness_remote.remote_mode` из `scripts/unwired-allowlist.json`.
- Тесты:
  - unit-тесты переключения режимов, fail-closed отказов и отсутствия утечек в ошибках;
  - pytest на профили работы, фонового Reviewer'а и порог ≥ 2 чатов для памяти правок;
  - проверка совместимости с `sqwidix doctor` / существующим `cli_extras`.
  - `python3 scripts/unwired_guard.py`, `python3 scripts/rename_guard.py`, `./scripts/check-docs`.

### W3 — `harness.ui_cards`, редизайн `CycleFeed`, меню профилей и мини-«Код-ревью»
- Прокинуть `harness.ui_cards` через существующий безопасный контракт:
  - строгая валидация схемы payload в main/shared;
  - рендер HTML-фрагментов строго через `sanitizeCardHtml` в sandboxed-контейнере под текущим CSP (никаких `dangerouslySetInnerHTML` в обход санитайзера, никаких внешних скриптов/сети).
- Переработать `CycleFeed`:
  - сгруппированный и свёрнутый по умолчанию прогресс шагов («Выполнено N шагов · изменено M файлов») с раскрытием деталей и сохранением окна производительности;
  - карточки результатов инструментов (`ui_cards`) с аккуратным отображением кода/таблиц/ошибок;
  - чёткий визуальный акцент на `Approve` / `Diff` / `PermissionCard` / `Stop`;
  - кнопка `Rewind` конкретного шага из карточки результата с явным подтверждением;
  - кликабельные ссылки на файлы/строки в Markdown-ответах (переход к diff/файлу).
- Добавить выбор профиля работы (`Flash` / `Cardinal` / `Persistent` / `Crash Test`) рядом с `Composer`.
- Показать данные `swarm_monitor` (`view.json`) и замечания фонового `Reviewer`'а в правой панели цикла (кто активен, кто завис, сколько идёт шаг).
- Добавить упрощённый режим/вкладку **«Код-ревью»** (срез uncommitted / последний коммит / ветка, линзы корректность/безопасность/тесты, «исправить выбранные замечания в 1 клик»).
- Убрать `harness.ui_cards` из `scripts/unwired-allowlist.json`.
- Тесты:
  - security-тесты на санитизацию XSS/скриптов/ссылок в `ui_cards` и отказ на невалидной схеме;
  - Vitest на группировку/раскрытие `CycleFeed`, `Rewind`, меню профилей, кликабельные ссылки и отображение `swarm_monitor`;
  - Electron e2e (`playwright.electron.config.ts --workers=1`) для живого цикла с карточками, правами и diff.

### W4 — Единый `.sx-*` стиль настроек, упрощение первого экрана, визуальный аудит
- Мигрировать оставшиеся legacy `.ss-*` стили настроек на единый `.sx-*` слой (`controls.css` + `settings-mode.css` + CSS-токены) и удалить мёртвый `.ss-*` код.
- Упростить первый/пустой экран Desktop (чёткая точка входа, меньше визуального шума и конкурирующих контролов).
- Визуальный и адаптивный проход с `--workers=1`:
  - `320×568`, `360×640`, `800×600`, `1280×800`;
  - EN и RU, светлая и тёмная темы, размер шрифта 18px (включая `e2e/mockups-visual.spec.ts` и `e2e/studio-layout.spec.ts`).
- Проверка контрастности (WCAG AA), клавиатурной навигации и focus-trap на `Approve` / `FullAccessModal` / `ImportPresetDialog`.

### W5 — Гигиена CI, `check-docs` и `PLAN-QUEUE.md`
- Обновить `scripts/check-docs`:
  - автоматическое обнаружение всех `docs/sqwidix-v0.*` (включая `v0.1.4.6`–`v0.1.4.9` и `v0.1.5.0`);
  - режим проверки релизной готовности документации (`ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` для указанной версии), чтобы отлавливать пропуски до выставления тега.
- Исправить битые ссылки, если появятся в `v0.1.4.6`–`v0.1.4.9`.
- Сверить строки `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md` и обновить их статус на фактический.

### D1 — Релиз `0.1.5.0` (внутр. `0.1.50`)
- Бамп версий `0.1.20` → `0.1.50` (`harness-app/package.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`).
- Обновить `CHANGELOG.md`, `docs/sqwidix-v0.1.5.0/WORK.md`, `docs/sqwidix-v0.1.5.0/ACCEPTANCE-EVIDENCE.md` и `docs/sqwidix-v0.1.5.0/USER-GUIDE.md`.
- Запушить ветку и дождаться **`Sqwidix Acceptance Gate` 5/5 success**.
- Выставить аннотированный тег `v0.1.5.0`, дождаться сборки Draft Release и независимо проверить:
  - `isDraft: true`, все вложения на месте;
  - `sha256sum --check --strict SHA256SUMS`;
  - `cosign verify-blob --bundle SHA256SUMS.sigstore.json`;
  - `cmp -s` для `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`.
- Публикация релиза и слияние в `main` — только по отдельному подтверждению владельца.

---

## 5. Риски и меры защиты

| Риск | Мера |
|---|---|
| XSS или небезопасный HTML через `ui_cards` | Строгая JSON-схема + `sanitizeCardHtml` + sandbox + тесты на payload'ы атак |
| Утечка секрета через логи/ошибки/UI | Прогон через `secret_manager` + `redact` + negative-тесты на реальные тестовые маркеры секретов |
| Разрастание `loop.py` / `cli.py` | Новая интеграция выносится в отдельные модули; в `loop.py` — только тонкие вызовы |
| Регрессия узких экранов (`320px ru`) после удаления `.ss-*` | Обязательный прогон `studio-layout.spec.ts --workers=1` и `mockups-visual.spec.ts --workers=1` |
| Падение Draft Release из-за отсутствующей документации | Pre-tag проверка `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` в `scripts/check-docs` (W5) |
| Ошибка `rename_guard.py` / `bridge-parity.test.ts` | Тесты ядра используют `from sqwidix.*`; новые host-операции сразу добавляются в `bridge-cases.json` |

---

## 6. Критерии готовности `v0.1.5.0`
- Из `scripts/unwired-allowlist.json` убраны 7 записей (4 подключены, 3 удалены); остались только серверные/распределённые модули + `tool_passport` + `skills_kb`.
- `loop.py` не вырос за счёт новой бизнес-логики (адаптеры вынесены).
- Legacy `.ss-*` стили удалены, настройки полностью на едином `.sx-*` слое.
- В `CycleFeed`: свёрнутый прогресс шагов, безопасные `ui_cards`, усиленный акцент на `Approve`/`Diff`, `Rewind` шага, статус `swarm_monitor` в правой панели.
- `scripts/check-docs` проверяет `v0.1.4.6+` и релизную пару `USER-GUIDE.md`/`ACCEPTANCE-EVIDENCE.md`.
- Сквозной CI `Sqwidix Acceptance Gate` **5/5 success**, Draft Release `v0.1.5.0` собран и независимо проверен (`sha256`, `cosign`, `cmp -s`).
