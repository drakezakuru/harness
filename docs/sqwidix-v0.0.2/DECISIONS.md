# Sqwidix v0.0.2 — решения и границы

**Дата:** 2026-11-30
**Статус:** единый decision record. Реализация не начата; тесты v0.0.2 не запускались. Пометки:
- `[v0.0.2, ранняя фаза]` — входит в ранние фазы; первый срез — UI на fake-core;
- `[v0.0.2, поздняя фаза]` — решение владельца сохранено и входит в v0.0.2, но реализуется позже; это **не** v2 и не удаление;
- `[сейчас]` — фактическое состояние кода.

Единый scope — `SCOPE.md`; сообщения — `PROTOCOL.md`; блокеры — `SECURITY-BLOCKERS.md`. Если другой документ говорит «v2» про `ask_user`, `stage`, `stop(interrupt)`, глобальный `Стоп`, арбитра, идеи или серверный режим — он устарел и должен быть исправлен по этому файлу.

## 1. Имя

- Внешнее имя продукта — **Sqwidix** (владелец выбрал вариант «новое имя продукта»).
- Внутренние имена `harness`, пакеты и репозиторий временно не переименовываются: это отдельная фаза, чтобы не ломать импорты.
- Документация новой версии: `docs/sqwidix-v0.0.2/`.

## 2. Подтверждённые решения владельца

### Запуск и цель `[v0.0.2, ранняя фаза; UI fake-core]`

- Цикл — **встроенная возможность обычного чата в открытой папке**, не отдельный тред и не отдельная рабочая копия.
- Входы: кнопка **«Цикл»** у поля сообщения и текстовая фраза (`вруби цикл`, `работай 2 часа над этим`).
- Скилл — **рецепт работы**, не движок и не обязательный плагин. По умолчанию `Авто`: Harness подбирает и показывает скилл, пользователь может сменить.
- Агент может предложить цикл, но запуск — только после подтверждения.
- Один цикл — одна цель. Если цель выполнена раньше, работа продолжается по её сценариям, а не уходит в случайный редизайн.
- Один активный цикл на проект; в разных папках циклы могут идти одновременно.
- Цикл привязан к папке и треду; переход в другой тред/папку не меняет цель и не останавливает работу.

### Время `[v0.0.2, ранняя фаза — карточка; deadline — lifecycle]`

- Пользователь выбирает срок сам: 30 минут, 1 час, 2 часа, своё число или **«Пока не скажу стоп»**.
- Если срок не назван, Harness предлагает варианты; не выбирает молча.
- В режиме «до стопа» **нет общего временного/шагового лимита**. Провайдерские лимиты и ошибки действуют.
- Пользователь может задать лимит сам; агент может спросить о лимитах только после `ask_user` `[v0.0.2, поздняя фаза]`; до этого лимит задаётся в карточке.
- По истечении срока новые правки/вызовы модели не начинаются; запущенный локальный тест может завершиться до 5 минут; непроверенное помечается `[v0.0.2, lifecycle]`.
- `Стоп` в composer/header/sidebar — **одно действие и один `cycle.stop`**, без permission-карточки. Ранний срез — **только graceful**: текущий tool не прерывается, `Stopping…` до terminal `stopped partial:true`. `stop(interrupt)` и диалог «дождаться/прервать» — `[v0.0.2, поздняя фаза]` при capability `interrupt`, с `aborted`/`effect`/`stop.deferred`; прерванный шаг, когда появится, — `aborted`, не `passed`; `stopped aborted:true effect:unknown` не выдаётся за успех. `Esc` не останавливает.

### Сообщения и уточнения `[v0.0.2, sidecar]`

- Пользователь может писать в чат в любой момент.
- Сообщение ставится в очередь и применяется на безопасной границе — после текущего инструмента/шага, без обрыва атомарной записи (как в Codex).
- Уточнение к той же цели добавляется к работе; другая задача — `Отложить`/`Сменить цель`, без тихого переключения `[v0.0.2, поздняя фаза, вместе с ask_user]`.
- Если цикл ждёт ответа, уже запущенные независимые проверки продолжаются; зависимая ветка ждёт `[v0.0.2, поздняя фаза, ask_user]`. Новые независимые проверки во время ожидания не запускаются — честная граница v0.0.2, не полный branch-scheduler.

### Файлы, снимок, откат `[v0.0.2, safety-фаза]`

- Работа идёт **в живой открытой папке**, не в подменной копии. Для bridge это per-folder `--config` (`bridge.ts:97-107`), где `[workspace].root = folder.path`.
- Перед первой правкой — локальный снимок, включая незакоммиченные изменения владельца.
- Снимок и метаданные цикла — в `.harness/cycles/<cycle_id>/` внутри проекта (в режиме `read_only` — в `<session.dir>/cycles/<folder_token>/<cycle_id>/`, без записи в `workspace`); `.harness/` обязателен в `.gitignore`. **Checkpoint продолжения — не здесь:** владелец `Session.write_checkpoint` (`session.py:92`), файл `<session.dir>/<session>/checkpoint.json`.
- Исключения по умолчанию (`D1–D3` закрыты 2026-12-01): `.env*`, ключи/сертификаты/секреты, `.git`, `node_modules`, кэши, symlink’и, ignored-файлы (секреты никогда не попадают в снимок); лимит `512 MiB` / `5000` файлов (ENOSPC → fail-closed), хранение `5` циклов или `7` дней; исключение означает неполный откат и показывается.
- Агент сам применяет правки и показывает diff; каждая группа правок имеет откат (этап как объект — `[v0.0.2, поздняя фаза, stage]`). Откат заблокирован во время активного/waiting цикла и строится с 3-way предпросмотром `Safe / Unsafe / Ignored`.
- Записи атомарные (пошагово через `dir_fd` + `O_NOFOLLOW | O_DIRECTORY`, `st_nlink == 1`/`st_dev`, temp + `O_EXCL` + `fsync` + `replace` + `fsync(dir)`). **Сейчас** `LocalPort.write` — `write_text` + `chmod` (`tools.py:216-231`), без temp/fsync/hash и **без запрета `.env`/ключей**; `patch.apply_*` имеет secret-guard (`patch.py:25-33`), но тоже `write_text` (`patch.py:115,157`). Это gap и блокер B2; работа `atomic-write`.
- Перед откатом — `base hash`/`result hash` и 3-way конфликт; свежая правка владельца не затирается.
- Созданные/удалённые агентом файлы откатываются только при совпадении hash; иначе конфликт.
- Импортированные патчи и чужие файлы не получают права записи.

### Права и команды `[v0.0.2, mapping]`

- Цикл наследует режим проекта. Целевые UI-режимы: wire-enum `read_only|ask|full` (UI-label для `read_only` — «read-only», default `ask`) — **типизированный enum**, не локализованная строка. `Local`/«Локально» — не режим и не состояние.
- **В текущем Studio этих режимов ещё нет:** `studio.tsx:126` показывает `t("Local","Локально")`, а `workspace.tsx:93` — `"smart"`; такая строка не может управлять правами. Это блокер B6. До исправления цикл стартует в `ask`/diff-only и не обходит staging.
- Mapping: `read_only` → `careful` + `READ_ONLY_TOOLS` (`{"read","search_files","skill_view","code_search","wait_children"}` без `write`/`spawn`/сети/MCP); `ask` → `careful`; `full` → `ultra`. Engine-режимы: `ultra/careful/smart/always/never` (`safety.py:16`); `never` обходит hard floor и не выставляется из UI; `smart`/`always` — легаси. В `read_only`, `waiting_plan` и `read_only`-субагентах любые MCP-вызовы запрещены (до отдельного решения по `D29`).
- **Фактический fail-open:** `needs_confirmation` возвращает `None` для `never` и неизвестного режима до проверки `danger/secret` (`safety.py:119-136`); `Deps.approval_mode` по умолчанию `never` (`loop.py:801`), у `harness run` нет `--mode` (`cli.py:162-180`). Блокер B1: неизвестный режим — fail-closed; `run` требует явный `careful`/`ultra`; `never` недостижим из UI; `PreToolUse` `updated_input` повторно прогоняет `actions.validate() → allowlist → hard floor → confirm → JEV`; `hooks.py` fail-closed с очищенным `env`.
- Фактический порядок: `allowlist → danger/secret → confirm → JEV → PreToolUse → tool → PostToolUse`. Это не порядок `deny → ask → static checks → allow → mode → hook` из reverse; последний — ориентир, не текущий код. Целевой UI approval-контракт — 4-scope `PermissionCard` (`allow_once|allow_session|allow_project|deny` + `note` при `deny`) поверх engine `confirm`.
- `full` — только явный выбор. Выход за папку, удаление пользовательских данных, сеть, установка пакетов и платёжные действия всё равно требуют отдельного разрешения. **Сеть сейчас не спрашивается** (`web_search/web_fetch` в `READ_ONLY_ACTIONS`); работа `network-gate`.
- Скилл/промпт не повышают права. Опасные команды и секреты не обходятся «умным» промптом; `.env`/ключи не пишутся (`LocalPort.write` сейчас этого не гарантирует — B2).

### Ревью `[v0.0.2, reviewer; поздняя фаза — arbiter]`

- Этап закрывается по фактическим тестам и самопроверке; независимый ревьюер — финальный шлюз перед итогом/следующей крупной частью.
- Ревьюер — **та же модель в отдельной подсессии/контексте**, без истории исполнителя. Модель ревьюера можно сменить в настройках проекта.
- При двух разногласиях подключается третий арбитр; если он не решил — пауза спорной ветки и вопрос владельцу. **Решение владельца сохранено; `arbiter` — v0.0.2, поздняя фаза.** До этого спор останавливается с отчётом/паузой, не выдуманным вердиктом.
- Два одинаковых отказа без новых данных блокируют шаг; бесконечный повтор запрещён.
- Ревьюер не пишет файлы.

### Идеи и «до стопа» `[v0.0.2, поздняя фаза]`

- В рамках цели агент может реализовывать необходимые улучшения.
- Соседние идеи вне цели — только карточка предложения; без выбора пользователя не реализуются и не прерывают текущую задачу.
- В режиме «до стопа», когда проверяемая работа по цели закончена, агент может запускать субагентов для поиска идей/фич в пределах проекта. Субагенты по умолчанию read-only; реализация — через основного исполнителя и права проекта. **Решение владельца сохранено; работа `ideas` — v0.0.2, поздняя фаза.**
- При `Стоп` итог включает идеи и то, что не проверено.

### Окно, пауза, восстановление `[v0.0.2, lifecycle]`

- Свёрнутое окно не останавливает цикл.
- Полное закрытие — **целевое поведение**: пауза и продолжение с checkpoint в едином shutdown budget **5000 мс** + kill `-pgid` (`detached:true` / `process_group(0)`) до `app.exit(0)`. Сейчас Electron делает `app.quit()` (`harness-app/src/main/index.ts:69-71`) без `before-quit`; Tauri close-handler нет. Нужен graceful stop + checkpoint перед выходом.
- После открытия — `Продолжить с шага N`, diff того, что могло записаться после checkpoint.
- Жёсткое убийство — восстановление с предупреждением «сверьте diff»; не называть это паузой без graceful shutdown.
- Простой не засчитывается как выполненная работа.
- **Checkpoint cadence сейчас** — 10 шагов (`config.py:53`), не durable для каждого write; per-write checkpoint — `[v0.0.2, поздняя фаза]`.

### Ошибки и бюджет `[v0.0.2]`

- API/провайдер: до 3 повторов с backoff, затем пауза с checkpoint и причиной; без фиктивного успеха.
- Бюджет: по умолчанию **unlimited** (нет общего лимита времени/шагов); действует жёсткий денежный/токенный предохранитель (`budget fuse`); пользователь может задать лимит; агент может спросить только после `ask_user` `[v0.0.2, поздняя фаза]`.
- Провайдерские лимиты, глобальный `Стоп` и ошибки действуют всегда.
- Глобальный `Стоп` доступен из другой папки/треда (единый реестр `<session.dir>/active-cycles.json` с `active-cycles.lock`); без него цикл нельзя оставлять без присмотра. **`[v0.0.2, поздняя фаза]`**; в раннем срезе — локальный `Стоп`.

### Движок

- **Порядок реализации — CLI-first (решение владельца 2026-12-01):** сначала собирается и проверяется в терминале Python CLI-ядро (`harness/`: Фаза 1 CLI Safety → Фаза 2 Engine foundations → Фаза 2.5 Local roles → Фаза 3a CLI цикл + `harness sidecar --json`), затем Electron/Tauri host-безопасность и `cycle.*` bridge (Фаза 3b) и десктопный GUI-клиент Sqwidix сразу поверх рабочего sidecar (Фаза 4; бывшая Фаза 0.5 `fake-core` сохраняется как автономный контур офлайн UI-тестов и превью, не блокирующий старт CLI).
- По умолчанию **локальный harness** (долгоживущий `harness sidecar` duplex stdio JSONL под host-супервизором без `commands.jsonl` spool); сервер — опционально, только явный выбор пользователя, если он не хочет расходовать ресурсы машины. **`[v0.0.2, поздняя фаза, opt-in]`**; по умолчанию сервера нет.
- Новый TypeScript-оркестратор не обязателен; переиспользовать существующий loop/CLI, где возможно.
- Серверный режим не обходит права, снимок и ревью.
- Cycle token/ledger: один активный цикл на проект (`flock` на постоянном `active.lock` per-`folder_token` + `owner_nonce`, не `heartbeat > 30с`), at-least-once ledger; сейчас `harness/cycle.py` нет, `run`/`resume` токен не вызывают. `[v0.0.2, engine foundations]`

### Субагенты `[v0.0.2]`

- **Роль — шаблон субагента**, не UI-режим. Каждый запуск создаёт отдельную сессию с своим system prompt, инструментами, моделью и контекстом.
- **Скилл — не роль.** Скилл подмешивается в контекст; роль определяет инструменты и права.
- Источник локальных ролей — `roles/local/*.md`; серверный `roles/manifest.json` (38 ролей) и `roles/reviewer.md` — не локальный реестр, права не подтверждены, только quarantine/reference.
- **Registry обязан быть подключён во всех runtime call sites:** `children.py:15/67`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246` (`parity_client.py:95` — мёртвый список, не runtime call site). Иначе роль не запускается.
- **`max_turns` маппится в `Limits.steps`**; сейчас mapping отсутствует.
- **`background`** — дефолт `true`, но локальный `spawn` ставит ребёнка в очередь до `wait_children`; это не параллельный запуск. `max_children` сейчас кумулятивен (`children.py:72-79`) — исправить или переименовать.
- **Foreground-implementer вне `ROLES`:** `implementer` — отдельная foreground-роль, единственный писатель; `arbiter` — foreground, поздняя фаза. Через обычный `spawn` они не порождаются.
- Критики/клиенты — read-only, без `write`; вопросов не задают (`can_ask_user:false`). Основной агент получает `can_ask_user:true` только после `ask_user` (поздняя фаза).
- UI: `Settings → Subagents` — список, prompt, tools, model, `Inject AGENTS.md`, Save/Delete; запуск из чата, `Active/Completed`, `Stop subagent`, findings. `Asked N` — после `ask_user`.
- Модель: `inherit` по умолчанию; precedence `invocation > role > project > main`.
- Язык: English по умолчанию; UI локализуется, вывод роли следует языку пользователя, машинные поля — English.

## 3. Единый decision record: всё остаётся в v0.0.2

| Решение владельца | Статус / фаза | Работа | Источник |
|---|---|---|---|
| `ask_user`/`question`/`waiting_user`/`answer` | **v0.0.2, поздняя фаза** (UI fake-core — 0.5) | `ask_user` | `FUNCTIONAL.md §3.1`; `PROTOCOL.md §7`; `core/ENGINE-PLAN.md §3` |
| `stage` как объект | **v0.0.2, поздняя фаза** (UI fake-core — 0.5) | `stage` | `FUNCTIONAL.md §8`; `PROTOCOL.md §8`; `core/ENGINE-PLAN.md §4` |
| Per-write checkpoint / write journal | **v0.0.2, поздняя фаза** | `checkpoint-per-write` | `FUNCTIONAL.md §10`; `core/ENGINE-PLAN.md §7` |
| `stop(interrupt)` + `aborted`/`effect` | **v0.0.2, поздняя фаза** | `stop-interrupt` | `FUNCTIONAL.md §4`; `PROTOCOL.md §6.3`; `core/ENGINE-PLAN.md §6` |
| Глобальный межпапочный `Стоп` / `Стоп всех` | **v0.0.2, поздняя фаза** | `lifecycle`/`global-stop` | `FUNCTIONAL.md §13`; `PLAN.md` |
| Третий арбитр | **v0.0.2, поздняя фаза** | `arbiter` | `FUNCTIONAL.md §8`; `SUBAGENTS.md §3` |
| Идеи субагентами | **v0.0.2, поздняя фаза** | `ideas` | `FUNCTIONAL.md §9`; `SUBAGENTS.md §3` |
| Серверный режим (opt-in) | **v0.0.2, поздняя фаза** | `server-mode` | `FUNCTIONAL.md §14`; `ARCHITECTURE.md §2` |
| Typed findings | **v0.0.2, поздняя фаза** | `findings-typed` | `SUBAGENTS.md §7` |
| Board/narrator | **v0.0.2, поздняя фаза, только при потребителе** | `board-narrator` | `SUBAGENTS.md §10`; `ARCHITECTURE.md §13` |
| Локальный реестр ролей | **v0.0.2, фаза 2.5** | `local-roles` | `SUBAGENTS.md §8`; `core/SUBAGENT-PLAN.md` |
| `read_only\|ask\|full` как UI-режимы (default `ask`) | **v0.0.2, фаза 1 mapping** | `permissions` | `FUNCTIONAL.md §6`; `PROTOCOL.md §9`; `SECURITY-BLOCKERS.md` |
| `cycle.*` bridge | **v0.0.2, фаза 3** | `bridge-cycle` | `ARCHITECTURE.md §12`; `PROTOCOL.md` |
| Атомарная запись | **v0.0.2, фаза 1** | `atomic-write` | `FUNCTIONAL.md §5`; `SECURITY-BLOCKERS.md` |
| Cycle token/ledger | **v0.0.2, фаза 2** | `cycle` | `core/ENGINE-PLAN.md §8` |
| `max_turns` mapping | **v0.0.2, фаза 2** | `local-roles-runtime` | `SUBAGENTS.md §2`; `ARCHITECTURE.md §6` |
| Registry во всех call sites | **v0.0.2, фаза 2.5** | `local-roles-runtime` | `ARCHITECTURE.md §6` |
| Tauri parity | **v0.0.2, фаза 1/3** | `SEC-07`/`SID-06` | `SECURITY-BLOCKERS.md §1 B7` |
| License-notices / rights / quarantine | **v0.0.2, фаза 7** | `license-notices` | §5 ниже; `core/ACCEPTANCE-PLAN.md §4` |

Эти решения **не удалены** и не отправлены в v2. Поздняя фаза — часть v0.0.2, а не отдельный релиз.

## 4. Ответ на независимую критику

| Замечание | Ответ |
|---|---|
| **A. Split-brain:** CLIENT-UX/ARCH требуют `ask_user`/`stage` в v0.0.2, root docs держат их в v2 | Признано. `SCOPE.md` — единый scope; этот файл — единый decision record; все root docs синхронизированы. `ask_user`/`stage` — v0.0.2, поздняя фаза; UI fake-core — 0.5; в v2 не отправляются. |
| **B. Security blockers:** fail-open `never`/unknown, local run не задаёт режим, `LocalPort.write` не защищает `.env`, grant только при `folderId`, renderer получает CLI/stderr/env, stop не убивает child, `permissionMode` — строка, Tauri parity (общий контракт уже есть; нет parity-тестов/close/license) | Признано. Все семь — `SECURITY-BLOCKERS.md §1` B1–B7, статус `OPEN`; N1–N7 — `§2.1`. Live writes запрещены до их закрытия. |
| **C. Engine gaps:** roles/local не во всех call sites, `max_turns` не маппится, background — очередь до `wait_children`, foreground-implementer вне ROLES, `ask_user`/`stage`/steer root-only/синхронны, `waiting_user` нет в `TerminalStatus`, cycle token не вызывается, `max_children` кумулятивен, stop не даёт `aborted`, per-write checkpoint не durable | Признано. `SCOPE.md §2`; `README §Current engine gaps`; `PLAN.md` work items; `core/ENGINE-PLAN.md`. Все — worklist, не «уже есть». |
| **D. Protocol mismatch:** CLIENT-UX/ARCH разные envelope/status/answer/options | Признано. `PROTOCOL.md` — единая схема; обе доки ссылаются на него; aliases и contract-test в §11–§12. |
| **E. Fake-core/persistence:** чат `setTimeout`, threads/pins/drafts `useState`, Electron quits без `before-quit`; pinned/recovery DoD недостижим | Признано. `README gap 12`; `PLAN.md` 0.5/lifecycle; либо durable store, либо честная маркировка demo; `before-quit` обязателен для DoD. |
| **F. Tests/traceability:** имена ENGINE ≠ ACCEPTANCE; `test_server_children_recovery` ждёт отказ v3; нужен единый test-manifest | Признано. `PLAN.md §Test manifest` — канонические имена; aliases; `test_server_children_recovery.py:465-470` обновить (v3 принимать, v9 отклонять). Все статусы `NOT RUN`. |
| **G. Licenses:** harness MIT+NOTICE; harness-app AGPL без LICENSE; backend AGPL без LICENSE; 38 server_roles права не подтверждены; roles/local нет; hoplite clean-room | Признано. §5 ниже; release blocker; `roles/local` писать заново; серверные роли — quarantine/reference; hoplite не копировать. |
| Blocker: `question`/`waiting_user` обещаны, но `ask_user` нет | Признано. `ask_user` — v0.0.2, поздняя фаза, с `id/options/queue/safe boundary`; `jev_ask` — не вопрос владельцу. |
| Blocker: понятия «этап» нет; `stage.started` — только событие | Признано. `stage` — группировка, не checkpoint; `stage_start/finish`; UI не выдумывает. |
| High: роли несовместимы; manifest `{file,source,bytes}`, reviewer.md — серверный | Признано. `roles/local/*.md` — новый источник; 6+4 промпта; серверный `reviewer.md` не копировать; `system_prompt` не читает роли. |
| High: права не совпадают; режимы, JEV, сеть не спрашивает | Признано. Mapping, фактический порядок, `network-gate`, matrix test; fail-open — блокер B1. |
| High: `--workdir`; живая папка; второй checkpoint | Признано. `run --workdir` без конфига — `DIR/work`+`DIR/sessions`; `init` — `DIR/work`+`DIR/.harness/sessions`; живая папка — `bridge.ts:97-107`; один владелец checkpoint. |
| High: `write_text` не atomic/fsync/hash; sidecar раньше safety | Признано. `atomic-write` — фаза 1 до sidecar/live writes; `.env` deny — B2. |
| High: bridge не спланирован; `task.run` — ssh/detach | Признано. `bridge-cycle`: `cycle.*`, grant, preload, E2E; grant без folder — B3. |
| Medium: checkpoint каждые 10 шагов; interrupt невозможен | Признано. v0.0.2 graceful + cadence 10; per-write/interrupt — поздняя фаза; `aborted`/`effect` — контракт. |
| Medium: нет трассируемости §15 | Исправлено: `PLAN.md §Traceability matrix`; статусы `NOT RUN`, не «зелёные». |
| Medium: лицензии/права не описаны | Исправлено: §5; gaps перечислены явно. |

## 5. License / Rights / Clean-room

| Компонент | Факт на 2026-11-30 | Что можно / что делать |
|---|---|---|
| `harness` (Python) | MIT (`harness/LICENSE`), NOTICE (`harness/NOTICE`) | Код — с copyright notice; LICENSE/NOTICE в wheel/sdist. |
| `harness-app` | `package.json:7` — `AGPL-3.0-or-later`; **файла LICENSE/COPYING нет** | Добавить полный AGPL, включить в AppImage/deb; UI-код не переносить в MIT-часть без проверки. |
| `harness-app/src-tauri` | `Cargo.toml` без `license` | Добавить license и notice; проверить Rust-зависимости. |
| `backend` | `pyproject.toml:5` — AGPL-3.0-or-later; **LICENSE/COPYING нет** | Добавить AGPL или явно не распространять; решить до релиза. |
| `roles/*.md`, `roles/manifest.json` | 38 `server_roles` `{file,source,bytes}`, `source: backend/swarmdeck/agents/prompts/...`; права не подтверждены | **Quarantine/reference:** не копировать, не публиковать как свою разработку, не смешивать с `roles/local`; только README-указание источника. |
| `roles/rooms/self-dev/*` | отдельный flow; права не подтверждены | Не копировать в `roles/local`; self-dev не ломать; новые findings-промпты. |
| `roles/local/*.md` (новые) | ещё нет | Писать заново; provenance в manifest; лицензия — **MIT** (`RESOLVED D21`, владелец 2026-12-01). |
| `reference/deepseek-harness` | в папке AppImage/`ОБНОВЛЕНИЕ.md`, LICENSE/NOTICE нет; docs называют upstream MIT | При копировании кода — проверить upstream LICENSE и добавить notice; AppImage не лицензионное доказательство. |
| hoplite | лицензии нет (`LICENSE/COPYING` отсутствует, `private:true`) | Только clean-room паттерны (SSE/reconnect, SandboxProvider, semantic tokens); не код/схемы/API-карты. |
| Hermes | `harness/NOTICE`, `skills/hermes-reference/NOTICE.md` — reference без копирования кода | Сохранять notice; код не добавлять без проверки. |
| JS/Rust/Python зависимости | полный license-scan не запускался | `pnpm licenses list`/license-checker + cargo-license; приложить к релизу. |

- **Правило clean-room:** до копирования — запись «источник, лицензия, что взято, кто проверил, дата»; без записи код не попадает в репозиторий. `unknown`/отсутствие записи — запрет копирования.
- **Quarantine серверных ролей:** `roles/*.md` и `roles/manifest.json` замораживаются; `roles/local` не импортирует их автоматически; UI не показывает серверные роли как локальные.
- **Release blocker:** без LICENSE для `harness-app`/`backend` и решения по правам 38 ролей релиз не выпускается.

## 6. Решения `D1–D31` (закрыты владельцем 2026-12-01; синхронизированы с `core/IMPLEMENTATION-BACKLOG.md §12`)

Все вопросы `D1–D31` **закрыты** решениями владельца от 2026-12-01 (открытых решений, блокирующих `go` на фазу 0.5 или фазу 1, больше **нет**; реализация и тесты остаются `NOT STARTED` / `NOT RUN`):

**Зафиксированы дизайном ранее:**
- **D6 (транспорт и порядок CLI-first):** единый долгоживущий `harness sidecar --json --config ...` (duplex stdio JSONL под host-супервизором) — без `commands.jsonl` spool и `--detach` (`ENGINE-PLAN.md §15.3`, `PROTOCOL.md §1`); порядок исполнения — **CLI-first** (сначала CLI Фазы `1 → 2 → 2.5 → 3a`, затем Desktop host `3b` и GUI `4`, с сохранением `0.5 fake-core` для UI-тестов). `RESOLVED (2026-12-01)`
- **D16 (имена stage-действий):** зафиксированы `stage_start` и `stage_finish` (`PROTOCOL.md §8`, `ENGINE-PLAN.md §4.1`). `RESOLVED`

**Решения для фазы 0.5 (UI fake-core):**
- **5 (`D5`):** уведомления при вопросе/блокировке/завершении — **in-app всегда + системные OS-уведомления только когда окно в фоне / не в фокусе**. `RESOLVED (2026-12-01)`
- **9 (`D9`):** глобальный `Стоп` (`↻ N`) — **бейдж в верхнем header/рейле с выпадающим списком активных циклов (`Стоп` / `Стоп всех`), дублируется в `Ctrl+K`**. `RESOLVED (2026-12-01)`
- **19 (`D20`):** встроенные starter-роли в `Settings → Subagents` — **read-only шаблоны, редактирование только через `Duplicate`**. `RESOLVED (2026-12-01)`
- **20 (`D27`):** (a) в фазе 0.5 используется **durable store** (app-data/localStorage) для `threads`/`pins`/`drafts`/`follow-up`; (b) роль по умолчанию в карточке запуска — **`implementer`** (переопределяется пресетом, например `audit` → `read_only`); (c) кнопки этапа `Принять`/`Вернуть` (`DESIGN.md §5`) **показываются в 0.5 fake-сценариях и скрываются в реальном движке до подключения фазы 6 (`stage-RPC`)**. `RESOLVED (2026-12-01)`

**Решения для фазы 1 (Safety и live-write gate, B1–B7/N1–N7):**
- **1 (`D1`):** строгий список исключений снимка (`.env*`, ключи/сертификаты, `.git`, `node_modules`, кэши, symlink’и, `.gitignore`; секреты никогда не попадают в снимок); если исключённый файл нужен задаче — явное предупреждение + fail-closed по секретам. `RESOLVED (2026-12-01)`
- **2 (`D2`):** лимит объёма снимка — **`512 MiB` / `5000` файлов**; при превышении или `ENOSPC` — **fail-closed до первой правки** с предложением очистить старые снимки. `RESOLVED (2026-12-01)`
- **3 (`D3`):** срок хранения снимков/отчётов — хранить **5 последних циклов или 7 дней** (что наступит раньше); итоговые отчёты хранятся до ручной очистки. `RESOLVED (2026-12-01)`
- **14 (`D14`):** вся сеть (`web_search`, `web_fetch`, `browser_*`, `mcp/http`, `skills_marketplace`) — **default-deny с 4-scope подтверждением (`allow_once | allow_session | allow_project | deny`)**. `RESOLVED (2026-12-01)`
- **18 (`D26`):** тайминг Tauri-gate — **в фазе 1 закрывается `SEC-07` foundation (`contract-rules.json`, `init-bridge`, `withGlobalTauri:false`, close-foundation, `Cargo.toml` license), а `cycle.*` parity — в фазе 3 (`SID-06`)**. `RESOLVED (2026-12-01)`
- **21 (`D22`):** `allow_project` хранится в **app-data с привязкой к `folder_token`, TTL 7 дней и ручным отзывом в Settings**. `RESOLVED (2026-12-01)`
- **22 (`D25`):** серверный `allow_write` для закрытия B1 — **безусловно запретить серверную запись до фазы 6 (`LATE-02`)**. `RESOLVED (2026-12-01)`

**Решения для фаз 2–7:**
- **4 (`D4`):** `cycle.export` поддерживает **`markdown` (по умолчанию) и `json`**, сохранение через нативный Save-диалог (или `.harness/cycles/<id>/report.md`) (фаза 4/7). `RESOLVED (2026-12-01)`
- **7 (`D7`):** серверный режим (поздняя фаза 6, opt-in) — **строго opt-in на настроенный пользователем HTTPS/SSH-хост с явным подтверждением и без передачи `.env`/ключей**. `RESOLVED (2026-12-01)`
- **8 (`D8`):** дефолтный порог предупреждения бюджета — **`soft_warning_pct = 80%`**; пользовательские лимиты (минуты/шаги/токены) задаются в LaunchCard/Settings (фаза 5; для `Not tracked` — `D30`). `RESOLVED (2026-12-01)`
- **10 (`D10`):** переименование внутреннего кода/пакетов `harness → sqwidix` — **отдельной задачей после приёмки фазы 7**. `RESOLVED (2026-12-01)`
- **11 (`D11`):** стоимость ревьюера/арбитра — **учитывается в общем `Usage & Cost` и `budget fuse` с отдельной строкой детализации** (фазы 4/6). `RESOLVED (2026-12-01)`
- **12 (`D12`):** конфликт двух циклов в одной папке — **блокировать с `cycle_active` и кнопками «Перейти к активному» / «Остановить активный»** (фаза 2). `RESOLVED (2026-12-01)`
- **13 (`D13`):** отдельный **`roles/local/manifest.json`** (серверный `roles/manifest.json` остаётся в quarantine, фаза 2.5). `RESOLVED (2026-12-01)`
- **15 (`D18`):** `max_turns` hard cap — **`16`** (`implementer: 12`, `arbiter: 8`, фоновый default `4`, фазы 2/2.5). `RESOLVED (2026-12-01)`
- **16 (`D17`):** per-child **`Stop subagent` входит в позднюю фазу 6** v0.0.2 (в 0.5 показывается fake-кнопка, в фазе 6 подключается к engine). `RESOLVED (2026-12-01)`
- **17 (`D21`):** лицензия авторских локальных промптов `roles/local/*.md` — **MIT** (фазы 2.5/7). `RESOLVED (2026-12-01)`
- **23 (`D15`):** при `stop(interrupt)` (фаза 6) **safe point / `stop.deferred` имеет приоритет над `effect:unknown`**. `RESOLVED (2026-12-01)`
- **24 (`D19`):** лимит `AGENTS.md` — **`16 KiB` с детерминированным усечением и предупреждением внутри `<untrusted_content>`** (фаза 2.5). `RESOLVED (2026-12-01)`
- **25 (`D23`):** `board/narrator` — **остаётся `NOT STARTED` в поздней фазе 6 до появления реального потребителя**. `RESOLVED (2026-12-01)`
- **26 (`D24`):** дефолты feature flags после acceptance — **`opt-in` до первого стабильного soak** (фаза 7). `RESOLVED (2026-12-01)`
- **27 (`D28`):** **HTTP-хуки запрещены в v0.0.2** (фаза 5 `LIF-06`). `RESOLVED (2026-12-01)`
- **28 (`D29`):** **MCP-вызовы полностью запрещены в `read_only`, `waiting_plan` и `read_only`-субагентах** (фазы 3–4). `RESOLVED (2026-12-01)`
- **29 (`D30`):** при `usage = Not tracked` в режиме `until_stop` — **обязательный fallback-лимит `100` шагов / `60` минут** (фазы 3–5). `RESOLVED (2026-12-01)`
- **30 (`D31`):** `Project Memory` (`facts.json`) — **авто-запись по умолчанию `OFF` (opt-in в `Settings → Data`), лимит `200` фактов на папку** (фазы 3–4). `RESOLVED (2026-12-01)`

Все `D1–D31` закрыты и не отменяют решения владельца §2–§3. Текущие кодовые блокеры `B1–B7` / `N1–N7` остаются `OPEN` до реализации; тесты — `NOT RUN`.

## 7. Отклонено

- Отдельная «рабочая копия» вместо живой папки.
- Обязательный плагин для запуска.
- Отдельный новый тред для цикла.
- Автоматическое повышение прав промптом/скиллом.
- Бесконечный повтор одной и той же неудачной попытки.
- Молчаливый выбор срока/бюджета за пользователя.
- Обещание «секреты не читаются».
- Серверный режим по умолчанию.
- Выставлять `never` из UI (обходит hard floor).
- Копировать hoplite-код без лицензии.
- Выдавать существование файла роли/документа за работающую интеграцию.
- Отправлять `ask_user`/`stage`/`stop(interrupt)`/глобальный `Стоп`/арбитра/идеи/серверный режим в v2 или вырезать их.

## 8. Текущее состояние кода (на 2026-11-30) `[сейчас]`

- `harness-app/src/renderer/App.tsx:8` — активная студия монтирует только StudioShell/провайдеры; remote не подключён.
- `harness-app/src/renderer/studio.tsx:126` — `permissionMode: t("Local","Локально")`; `workspace.tsx:93` — `"smart"`; реальных enum-режимов прав нет.
- `harness-app/src/renderer/studio/conversations.ts:32-38,88-101` — threads/pins/drafts в `useState`, ответ через `setTimeout(1300)`; reload теряет состояние.
- `harness/src/harness/loop.py:457` — кооперативный `stopped`; локальной паузы нет; `stop_after_model` (`loop.py:805`) — только CLI-флаг.
- `harness/src/harness/loop.py:295` — checkpoint; `config.py:53` — каждые 10 шагов; `session.py:92` — атомарная запись; `session.py:18` — версия 2.
- `harness/src/harness/tools.py:216-231` — `write` через `write_text`, не atomic, без `.env` guard; `patch.py:115,157` — то же.
- `harness/src/harness/actions.py:25-41` — 13 действий, `ask_user` нет, `jev_ask` — JEV.
- `harness/src/harness/safety.py:16` — режимы `ultra/careful/smart/always/never`; `:119-136` — `never`/unknown fail-open.
- `harness/src/harness/loop.py:801` — `Deps.approval_mode="never"`; `cli.py:162-180` — у `run` нет `--mode`.
- `harness/src/harness/children.py:15` — только `lead/coder/researcher/browser`; `:67` — spawn; `:72-79` — кумулятивный `max_children`; `:113-155` — join без cancel.
- `harness/src/harness/handoff.py:94-101` — `TerminalStatus` без `waiting_user`/`aborted`.
- `harness/src/harness/hooks.py:20-21` — 4 события.
- `roles/manifest.json` — 38 `server_roles` `{file,source,bytes}`; `roles/reviewer.md` — серверный промпт; `roles/local/` нет.
- `harness-app/src/main/bridge.ts:51-58` — `app.info` отдаёт `cli`; `:128-134` — grant только при folder; `:145` — `HARNESS_OWNER_PASSWORD`; `:234` — `stderrTail`; `bridge-contract.json` — 34 ops, `cycle.*` нет; `task.run` — SSH/detach.
- `harness-app/src/main/index.ts:69-71` — Electron `app.quit()` без `before-quit`; Tauri close-handler нет.
- `harness-app/src-tauri/src/bridge.rs:224` — тот же grant-обход; `Cargo.toml` без license.
- `harness/src/harness/review.py:480` — два человеческих слота `client-1/client-2`, не AI-ревьюеры; к `AgentLoop` не подключён.
- `harness/src/harness/skills.py:100` — SkillBook; `skills/README.md:37` — живой автопилот store не читает; skills — opt-in/декларации.
- `harness/src/harness/self_dev.py:51` — ищет `roles/self-dev`, фактический каталог — `roles/rooms/self-dev`.
- `harness/tests/test_server_children_recovery.py:465-470` — ждёт отказа для checkpoint v3; обновить.
- `harness-app/src/renderer/quality/shift.ts:19` — существующая QA-смена: `active|stopped|completed`, без паузы; это не агентский цикл.
- `harness-app/src/renderer/shell/chatCounts.ts:10` — счётчики чата/плюрализация, не состояние цикла; путь не `renderer/studio/chatCounts.ts`.

## 9. Статус решений (сводка)

Все `D1–D31` закрыты в §6 (2026-12-01). Ни одно решение не отменяет §2–§3 и не возвращает работы в v2.
