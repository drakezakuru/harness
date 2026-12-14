# 0.1.4.2 — план версии (UX чата, Electron UI, единый /rewind, инструменты и провайдеры)

Вторая собирающая версия после `0.1.4.1`: пользовательские улучшения `sqwidix chat` и `harness-app/` (Electron), откат `/rewind`, правки и failover провайдеров.
Машинный источник: [decisions.json](./decisions.json). Всего пунктов: **24**.

## Слияния внутри версии

- `H08-S01-11 + H08-S04-16` → **/btw**: единый ephemeral /btw в sqwidix chat и Electron UI (_DenyAllToolset, max 2 steps A20)
- `H08-S01-07 + H08-S03-10` → **/rewind**: единый /rewind (Esc Esc) с 3 режимами отката, edit-and-resend и fork

## Чат, Electron UI и клавиатура (13)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S01-11` | ui | Добавить в `sqwidix chat` UX-команду `/btw` для короткого бокового вопроса по текущему контексту без засорения основной истории воркера (строго UX-идея без заимствования кода). | low | Proprietary (UX-only) | слить с H08-S04-16 в один ephemeral /btw |
| `H08-S04-16` | chat/cache | Add an ephemeral `/btw` side-question command in `sqwidix chat` (and Electron UI) reusing the exact system prompt, normalized history, and tool schemas (`_DenyAllToolset`, max 2 steps per A20) so prompt cache stays warm without polluting session history. | low | Apache-2.0 | слить с H08-S01-11 в один ephemeral /btw |
| `H08-S02-05` | ui/keyboard | В Electron-оболочке harness-app ввести стек Escape-слоёв (openLayers), чтобы нажатие Escape закрывало ровно верхний открытый popover/menu/drawer, не сбрасывая нижние панели и не перехватывая диалоги с собственным обработчиком | low | MIT | — |
| `H08-S02-07` | modes | При переходе из plan-фазы в build генерировать структурированный handover-блок (Discoveries / Relevant Files / Implementation Notes) с находками исследования, не дублирующий сам текст plan-N.md | low | MIT | — |
| `H08-S02-08` | ui/chat | Добавить неблокирующие suggestion-чипсы (blocking=false, 1–2 кнопки следующего действия с label/description/prompt) для вывода в Electron и текстовых подсказок в sqwidix chat после finish без блокировки основного ввода | low | MIT | — |
| `H08-S04-09` | ui/worker | Clean-room UX adoption: extend Sqwidix summary cards with `sandbox='allow-scripts'` (no `allow-same-origin`) human-gesture-verified action buttons and add an optional `Sprint` Worker pacing mode (`seconds` countdown with `[time: elapsed, left]` step annotation per A20), without copying any AGPL-3.0 code. | medium | AGPL-3.0 | — |
| `H08-S04-17` | ui/chat | Collapse large clipboard pastes (>1000 chars or >15 lines) into `[Pasted text #n]` chips in `sqwidix chat` (expanded on submit/`$EDITOR`) and separate `Ctrl-S` immediate steer from `Enter` queue. | low | Apache-2.0 | — |
| `H08-S05-09` | ui/sessions | Взять UX-паттерны Copilot CLI: скрывать пустые сессии без пользовательских сообщений из списка `sessions` (даже если менялись режим/права), уточнить подсказку прерывания при ожидании фона и изолировать сохранённые MCP-секреты пользователя от repo-плагинов. | low | Proprietary (UX-only) | — |
| `H08-S06-02` | ui/keymap | Добавить в `sqwidix chat` и `sqwidix doctor` детектор конфликтов горячих клавиш `/keys` (сверка биндингов с системными хоткеями ОС и настройками терминала, кэшированный снимок и однократное уведомление с дебаунсом по сигнатуре набора конфликтов). | low | MIT | — |
| `H08-S07-02` | ui | Добавить санитизацию управляющих терминальных последовательностей (ANSI/OSC) для вывода команд, ответов модели и reasoning перед отрисовкой в `sqwidix chat`, предотвращая перерисовку TUI или подмену буфера обмена через OSC 52. | low | MIT | — |
| `H08-S07-06` | desktop | Добавить в Electron UI действие «Цитировать в ввод» для выделенного фрагмента ответа и Design Mode во встроенном окне предпросмотра (клик по DOM-элементу с передачей селектора, стилей и кроп-скриншота в чат). | low | MIT | урезать: взять только кнопку «Цитировать в ввод», БЕЗ Design Mode DOM-инспектора |
| `H08-S08-02` | diagnostics | Добавить детерминированный двухуровневый классификатор простоя воркера в `sqwidix chat` и `sqwidix web`: `120` секунд без событий — предупреждение, `600` секунд — липкий статус `stalled`, сбрасываемый только при поступлении нового события прогресса. | low | Apache-2.0 | — |
| `H08-S08-04` | context | Стандартизировать ленивую загрузку документации проекта (`docs/harness/index.md`) через 3-колоночную таблицу (`файл`, `назначение`, `триггер загрузки`) и внутрисессионный кэш по `mtime`/`stat`, чтобы воркер загружал профильные правила только при попадании триггера и не перечитывал неизменившиеся файлы. | low | Apache-2.0 | — |

## Чекпоинты, /rewind и worktrees (4)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S01-07` | checkpoints | Расширить `/rewind` (`Esc Esc`) выбором одного из трёх режимов (откат диалога + файлов, только диалога или только файлов) и добавить именованные закладки состояния `/resume save <tag>`. | low | Apache-2.0 | слить с H08-S03-10 в единый /rewind (Esc Esc, 3 режима + fork) |
| `H08-S03-10` | ui/chat | Add Codex/Hermes-style backtrack navigation (`Esc Esc` / `/rewind`) in `sqwidix chat` to browse prior user turns, edit-and-resend with atomic session/snapshot rewind on submit, or fork a child session. | low | MIT | слить с H08-S01-07 в единый /rewind |
| `H08-S01-08` | worktrees | Добавить автоматическую уборку немодифицированных worktree (`maybeCleanup`: если нет отличий от `base_sha`, удалять worktree при завершении, иначе сохранять). | low | Apache-2.0 | — |
| `H08-S10-10` | checkpoints | Снимать CoW-снапшоты рабочего дерева через временный приватный `GIT_INDEX_FILE` (не затрагивая `.git/index` и staged-правки пользователя) с сохранением краткого `<dead-end-note>` при откате тупиковой гипотезы. | medium | MIT | — |

## Инструменты, провайдеры и completion-gate (7)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S05-04` | providers | Поддержать ссылки `env:VAR_NAME` в конфиге провайдеров (хранить имя переменной, а не сам ключ) и `!command` резолвер секретов с кэшем только в памяти процесса (в дополнение к `S134-01`). | low | MIT / Apache-2.0 | — |
| `H08-S05-05` | tools/edit | Добавить опциональный hashline-режим в `edit` (якоря по короткому хэшу содержимого строк с отказом при несовпадении хэша) для снижения промахов `search/replace` и лишних повторов. | medium | MIT | — |
| `H08-S05-06` | tools/hints | Добавить компактный 1-строчный `shell-mismatch-hint` при ошибках диалекта внешних проверок и опциональный перехват антипаттернов (`cat`/`grep`/`find`) с подсказкой нативных действий Sqwidix (`read`/`grep`/`search_files`/`code_map`). | low | MIT / Apache-2.0 | — |
| `H08-S08-12` | providers | Добавить при сохранении нового API-ключа или маршрута опциональную минимальную 1-шаговую проверку валидности с rate-limit (и отключением для офлайн-конфигов), а кастомные заголовки шлюзов (`headers`) удерживать в прокси-слое хоста, не передавая их в среду подпроцесса агента. | low | Apache-2.0 | — |
| `H08-S09-05` | providers | Добавить буферизацию события `start` до получения первого реального фрагмента ответа для бесшовного failover между провайдерами/ключами, типизированные кулдауны (`auth` на провайдер 6 ч, `daily_cap` до `00:00 UTC`, `rate_limit` 60 с) и zero-cost проверки доступности эндпоинтов в `sqwidix doctor`. | low | MIT | — |
| `H08-S09-06` | tools | Добавить диагностику оборванного JSON аргументов инструмента (ремонт незакрытых скобок/кавычек в копии для точного хинта модели), чтение сырых выводов из архива после компакции (`archive_read`) и автоматический non-streaming retry при пустом оборванном SSE-ответе. | low | MIT / Proprietary (UX-only) | урезать: взять диагностику битого JSON и archive_read, БЕЗ неявного non-stream retry (B29) |
| `H08-S10-02` | acceptance | Добавить одноразовый `completion-gate` перед `finish` для задач без формального WORK-чеклиста: сверять утверждения модели («исправил», «тесты прошли») с реальными успешными edit/test вызовами в сессии и при отсутствии доказательств возвращать шаг. | low | Apache-2.0 | — |

## Правила серии

- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только из MIT/Apache-2.0/BSD; все `UX-only` пункты (AGPL/FSL/BUSL/Proprietary) пишутся чистой комнатой с нуля.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []`.
- Десктопный стек: Electron-only (`harness-app/`); матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`); Draft Release Electron-only (8 вложений).
- Перед тегом: `PHASES.md`, волны до 3 параллельных субагентов в `impl/<версия>-<зона>`, последовательный merge, локальный + CI-гейт (`acceptance.yml` 5/5 + `nightly.yml`), `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, независимая проверка Draft Release; публикация — отдельно.
