# Sqwidix v0.0.2 — клиент и цикл работы

> **Исторический снимок v0.0.2.** Статус и «Current engine gaps» ниже относятся к первоначальному плану, не к текущему дереву. Фактически проверенный срез — в [приёмке v0.0.3](../sqwidix-v0.0.3/ACCEPTANCE-EVIDENCE.md), дальнейшие работы и ограничения — в [v0.0.4](../sqwidix-v0.0.4/README.md). Исходные аудиты на переходе к v0.0.3: [CLI](../sqwidix-v0.0.3/CLI-READINESS.md) и [UI](../sqwidix-v0.0.3/UI-READINESS.md).

**Статус:** проектный пакет. Код цикла не реализован, тесты v0.0.2 не запускались. Документ не выдаёт текущую локальную симуляцию за работающего кодирующего агента и не утверждает, что `question`, `stage`, локальные роли, режимы `read_only|ask|full`, атомарная запись, `cycle.*` bridge или per-write checkpoint уже есть. Фактическое состояние — в §Current engine gaps; допуск к live writes — в `SECURITY-BLOCKERS.md`.

**Рабочее имя:** Sqwidix. Внутренние имена пакетов и репозитория `harness` временно сохраняются, чтобы не ломать импорты; внешнее переименование — отдельная фаза после подтверждения.

**Единый scope:** `SCOPE.md`. Все решения владельца остаются в **v0.0.2**; поздние работы помечены **«v0.0.2, поздняя фаза»**, а не «v2». `ask_user`, `stage`, `stop(interrupt)`, глобальный `Стоп`, третий арбитр, идеи субагентами и серверный режим не удалены и не отправлены в v2.

## Что это

**Sqwidix — полный клиент** (окно, чат, задачи, субагенты, настройки, permissions, skills/hooks, diff, usage). **Harness — локальное ядро и обвязка** (CLI-цикл, loop, tools, sessions, checkpoint, compaction, роли). По решению владельца от 2026-12-01 идём по схеме **CLI-first**: сначала делаем безопасный и рабочий Python CLI + `harness sidecar`, а затем подключаем десктопный GUI-клиент Sqwidix поверх рабочего sidecar (`fake-core` Фазы 0.5 сохраняется для офлайн UI-тестов). Это повторяет схему ZCode / Claude Code: Electron/Tauri-host + CLI-ядро.

В клиенте и CLI предусмотрен режим цикла в открытой папке (в GUI — кнопка или фраза «вруби цикл»). Один цикл — одна цель. Он работает в живой папке, сохраняет снимок, применяет правки с diff, проверяет их и в конце отдаёт честный итог. Это **целевое** поведение; до прохождения CLI Safety Gate (Фаза 1) live writes запрещены.

Это не отдельный продукт-рой и не серверная панель. По умолчанию всё локально; серверный запуск — только явный выбор пользователя, если он не хочет расходовать ресурсы своей машины. Серверный режим — решение владельца, сохранено в v0.0.2, поздняя фаза, opt-in; по умолчанию его нет.

## Scope v0.0.2

Полная таблица — `SCOPE.md §2`. Кратко:

| Входит в v0.0.2 (после `go`) | Поздняя фаза v0.0.2 (реальный engine) | Не входит в v0.0.2 |
|---|---|---|
| Документы, терминология, `SCOPE.md`, `PROTOCOL.md`, `SECURITY-BLOCKERS.md` | `ask_user` + `question` + `waiting_user` + `answer` (UI fake — **0.5**, обязательно) | Marketplace/plugins, замена серверного роя и удалённой панели |
| UI-каркас на fake-core: чат, карточка запуска, статус, итог, **fake `question`/`stage`/`stop(interrupt)`/глобальный `Стоп`** | `stage` как объект и `stage.started/finished` (UI fake — **0.5**, обязательно) | Автоматическое повышение прав или обход staging/grants |
| Sidecar + `cycle.*` bridge (allowlist, grant, E2E) | `stop(interrupt)` + `aborted`/`effect` (UI fake — **0.5**, реальный — 6) | Бесконечный повтор одной и той же ошибки |
| Snapshot/atomic/rollback/permissions/network-gate | Per-write checkpoint / write journal | Обещание «секреты не читаются» |
| Локальный реестр ролей `roles/local/*.md` + 6+4 промптов | Глобальный межпапочный `Стоп` / `Стоп всех` (UI fake — **0.5**, реальный — 6) | Переписывание всех старых документов Harness под новое имя |
| Graceful stop и checkpoint на session-dir | Третий арбитр, идеи субагентами, серверный режим | `never` как UI-режим, скрытый `full`, auto-submit `default` |
| `PROTOCOL.md` contract test | Typed findings, board/narrator (только при потребителе) | Выдавать fake-core/документ за работающий движок |

**Фазы — только `SCOPE.md §1`.** 0.5 — полный UI на fake-core, включая question/stage/interrupt/global stop; реальные engine-версии этих функций — поздняя фаза 6. Слово «поздняя» относится к engine, не к UI fake-core: вырезать fake-сценарии из 0.5 нельзя.

## Current engine gaps

Проверено по коду на 2026-11-30. Это **не** список «сделано», а разрыв между документами и engine.

1. **Нет `ask_user`.** `actions.py:25-41` содержит `jev_ask` (вопрос к JEV-классификатору, не владельцу) и `finish`; `loop.py:163` принимает только `confirm: Callable[[str,str],bool]`. Состояния `waiting_user` и события `question` нет. Работа — **v0.0.2, поздняя фаза**, контракт `PROTOCOL.md §7`.
2. **Нет понятия `stage`.** Есть `step` (`loop.py:695`) и checkpoint; `stage.started` — только проектируемое событие. Работа — **v0.0.2, поздняя фаза**, контракт `PROTOCOL.md §8`.
3. **Локальных ролей нет, и registry не подключён во всех точках.** `children.py:15` — только `lead/coder/researcher/browser`; `spawn` — `children.py:67`; `system_prompt()` (`loop.py:96`) не читает `roles/*.md`; `loop.py:190,258,438,813,838,847,929` и `server_children.py:113,126-151` используют тот же хардкод; `server_runtime.py:41` — `SERVER_ROLES = ("coder","researcher")`; `cli.py:176,701,1225` (`--role` теряется, `resume` хардкодит `coder`); `offline_worker.py:73,246` (`parity_client.py:95` — мёртвый список, не runtime call site). `foreground`-implementer вне `ROLES`; `arbiter` — поздняя фаза. `roles/manifest.json` — 38 серверных `{file,source,bytes}`; `roles/reviewer.md` — серверный промпт (`kind: server-role`). Нужны `roles/local/*.md`, `SubagentRegistry` и работа `local-roles` (6+4 промпта и поведенческие тесты). `self_dev.py:51` ищет `roles/self-dev`, а в репо лежит `roles/rooms/self-dev` — отдельный разрыв.
4. **`max_turns` не маппится в `Limits.steps`.** В Python нет `max_turns`; `Limits.steps` (`limits.py:50`) задаётся только общим лимитом. Роль с `max_turns:4` не ограничена четырьмя ходами; `maxTurns` в документе — обещание, не факт.
5. **Права другие и fail-open.** Фактически `allowlist → danger/secret → confirm → JEV → PreToolUse → tool` (`loop.py:697-760`), режимы `ultra/careful/smart/always/never` (`safety.py:16`). `needs_confirmation` возвращает `None` для `never` и неизвестного режима **до** hard floor (`safety.py:119-136`); `Deps.approval_mode` по умолчанию `never` (`loop.py:801`), у `harness run` нет `--mode` (`cli.py:162-180`). `never` отсутствует; `read_only|ask|full` — целевой UI (wire enum, label `read-only`), не engine. Сеть (`web_search/web_fetch`) в `READ_ONLY_ACTIONS` и не спрашивается. `PreToolUse` `updated_input` не перепроверяет hard floor, а `hooks.py` fail-open с полным `os.environ`. Блокеры — `SECURITY-BLOCKERS.md §1`.
6. **Checkpoint не там, где обещано; per-write нет.** Владелец — `Session.write_checkpoint` (`session.py:92`), файл `<session.dir>/<session>/checkpoint.json`; `.harness/cycles/<cycle_id>/checkpoint.json` не существует и не должен появиться (в `read_only` служебные файлы цикла выносятся в `<session.dir>/cycles/<folder_token>/<cycle_id>/`, `active.lock` — `<session.dir>/cycles/<folder_token>/active.lock`). Cadence — 10 шагов (`config.py:53`), не до/после каждой записи. `CHECKPOINT_VERSION = 2` (`session.py:18`); v3 для stage — работа поздней фазы. `harness/tests/test_server_children_recovery.py:465-470` сейчас ждёт отказа для v3 — тест надо обновить (v3 принимается, v9 отклоняется).
7. **`write` не atomic и не защищает `.env`.** `LocalPort.write` — `target.write_text(...)` + `chmod 0600` (`tools.py:216-231`), без temp/fsync/hash/secret-guard; `patch.apply_*` имеет secret-guard (`patch.py:25-33`), но тоже `write_text` (`patch.py:115,157`); `LocalPort.search_files` (`tools.py:235-247`) и `code_search.py:202-244,301` не проверяют `symlink`/`secret_paths`/`redact()`; списки `read`/`write`/`patch`/`safety` расходятся (N1). Работа `atomic-write` + `SEC-08` — до живых правок; блокер `SECURITY-BLOCKERS.md §1 B2`.
8. **Bridge не умеет `cycle.*` и имеет grant-обход.** `bridge-contract.json` — 34 операции, `cycle.*` (вкл. `cycle.diff`/`cycle.rollbackPreview`/`cycle.rollback`) нет; `task.run` — `--detach` + SSH (`ssh:true`) и остаётся **серверной** операцией: локальная отправка не использует его, `--detach`, `--key-file` или `--known-hosts` (`client/CLIENT-ARCH.md §7.6`). Grant проверяется только при `folderId` (`bridge.ts:128-134`); Tauri повторяет (`src-tauri/src/bridge.rs:224`). `ContractError` без `category` теряет коды в `bridge.ts:254`, а `{workspace}` отсутствует в `BuildContext` для `code.search`. Renderer получает `cli` (`app.info`) и `stderrTail`, может задать owner password (`bridge.ts:51-58,145,234`; `shared/ipc.ts:40,48,62,123-127`). Нужны `cycle.*`, единый grant, `stdin` вместо `argv` для секретных/длинных параметров, redaction и parity Electron/Tauri.
9. **Stop не убивает child и не даёт `aborted`.** `should_stop` кооперативный (`loop.py:457-470`); `ChildManager.wait_children` делает `join` (`children.py:113-155`), отдельного cancel нет; `Report`/`TerminalStatus` не содержат `aborted`/`effect`; `TerminalStatus` не содержит `waiting_user` (`handoff.py:94-101`, и по `PROTOCOL.md §6.1` `waiting_user` не является terminal). `max_children` считается кумулятивно (`children.py:72-79`), хотя сообщение говорит «одновременно».
10. **Cycle token/ledger нет.** `harness/cycle.py` отсутствует; `run`/`resume_task` не вызывают claim/release; `HandoffStore` — только терминальная квитанция. `Budget.cycles` — счётчик review→fix, не cycle token.
11. **Steer локально не подключён.** `SteerTransport` и `_apply_steers` есть (`loop.py:472-506`), но локальный `run` transport не передаёт; sidecar-канала нет.
12. **Fake-core/persistence не держат DoD.** Чат — `setTimeout(1300)` (`renderer/studio/conversations.ts:88-101`); `threads/pins/drafts` — `useState` (`:32-38`); reload теряет состояние; Electron делает `app.quit()` без `before-quit` (`main/index.ts:69-71`); Tauri без close-handler. Pinned/recovery DoD недостижим; нужен durable store или честная маркировка demo.
13. **`permissionMode` — локализованная строка.** `studio.tsx:126` — `t("Local","Локально")`; `workspace.tsx:93` — `"smart"`; это не wire-enum `read_only|ask|full`, и такая строка не может управлять правами (`SECURITY-BLOCKERS.md §1 B6`).
14. **Tauri parity не закрыта (контракт общий).** `src-tauri/src/contract.rs:8` встраивает тот же `src/shared/bridge-contract.json`, поэтому «отдельного контракта для Tauri» нет. Gap — parity-тесты Electron↔Tauri, два ручных валидатора (`contract.ts`/`contract.rs` → `contract-rules.json`), close-checkpoint, license/NOTICE и `withGlobalTauri`. Блокер B7; формулировка «Tauri не учтён» устарела.
15. **Лицензии/права не закрыты.** `harness` — MIT (`harness/LICENSE`, `harness/NOTICE`); `harness-app` — AGPL-3.0-or-later только в `package.json:7`, файла LICENSE нет; `backend/pyproject.toml:5` — AGPL, LICENSE нет; 38 серверных `roles/*.md` — права не подтверждены (quarantine/reference); `roles/local` отсутствует; hoplite — без лицензии, только clean-room. Раздел — `DECISIONS.md §5`, чеклист — `core/ACCEPTANCE-PLAN.md §4`.
16. **Единого test-manifest нет.** Имена тестов в `core/ENGINE-PLAN.md` и `core/ACCEPTANCE-PLAN.md` расходятся; канонический список — `PLAN.md §Test manifest`. Все статусы — `NOT RUN`, пока нет лога прогона.

## Документы

| Файл | Что внутри |
|---|---|
| [`SCOPE.md`](SCOPE.md) | Единый scope: feature → фаза v0.0.2 → статус → source of truth; поздняя фаза вместо v2 |
| [`SECURITY-BLOCKERS.md`](SECURITY-BLOCKERS.md) | Fail-open, `.env`, grant без folder, CLI/stderr/env, stop child, permissionMode enum, Tauri parity; live-write gate |
| [`PROTOCOL.md`](PROTOCOL.md) | Единый envelope/status/answer/options для UI/sidecar; contract test; aliases |
| [`DESIGN.md`](DESIGN.md) | Экраны, карточки, состояния, клавиатура, EN/RU; question/stage — поздняя фаза |
| [`FUNCTIONAL.md`](FUNCTIONAL.md) | Поведение, права, файлы, откат, ревью, ошибки, данные; `ask_user`/`stage` — v0.0.2, поздняя фаза |
| [`SUBAGENTS.md`](SUBAGENTS.md) | Субагенты, роли, инструменты, каталог и UI как в ZCode; registry all call sites, max_turns |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Локальный sidecar, протокол, состояние, реестр ролей, интеграция с `AgentLoop`, bridge, Tauri parity |
| [`OTHER-HARNESSES.md`](OTHER-HARNESSES.md) | Разбор Flecten, Hermes, Antigravity, Claude/Codex, OpenCode/Cline/Roo/Goose и ZCode; clean-room паттерны и анти-паттерны |
| [`REVERSE-FINDINGS.md`](REVERSE-FINDINGS.md) | Глубокие findings пяти исследователей, path:line, лицензии и что берём |
| [`PLAN.md`](PLAN.md) | Поэтапная реализация, work items, единый test manifest, traceability matrix, rollback |
| [`DECISIONS.md`](DECISIONS.md) | Единый decision record: решения владельца (`D1–D31` закрыты 2026-12-01), ответы на критику, лицензии/права |
| [`CRITIQUE-WAVES-REPORT.md`](CRITIQUE-WAVES-REPORT.md) | Итоговый отчёт по 5 волнам критики: закрытые P0/P1, clean-room таблица сравнения харнесов, открытые решения перед `go` |
| [`FEATURE-WAVES-6-12-REPORT.md`](FEATURE-WAVES-6-12-REPORT.md) | Итоговый отчёт по Волнам 6–12: новые и углублённые фичи по фазам, clean-room паттерны №20–38, решения `D28–D31` и граница перед `go` |
| [`client/CLIENT-ARCH.md`](client/CLIENT-ARCH.md) | Клиентская архитектура: HostPort, Electron/Tauri parity, `cycle.*` RPC, sidecar, replay, security |
| [`client/CLIENT-UX.md`](client/CLIENT-UX.md) | Клиентский UX, экраны, 10 страниц Settings, клавиатура, состояния и критерии C-UX-* |
| [`core/ENGINE-PLAN.md`](core/ENGINE-PLAN.md) | Engine-работы A–G: ask_user, stage, steer, stop/interrupt, write-hook, cycle token, sidecar |
| [`core/IMPLEMENTATION-BACKLOG.md`](core/IMPLEMENTATION-BACKLOG.md) | 70+ implementation/acceptance work items (`NOT STARTED`), live-write gate, owner gates `D1–D31` |
| [`core/SECURITY-FIX-DESIGN.md`](core/SECURITY-FIX-DESIGN.md) | Точные design-fix для блокеров B1–B7 и N1–N7 (`CLOSED-BY-PLAN`, код `OPEN`) |
| [`core/SECURITY-READINESS.md`](core/SECURITY-READINESS.md) | Аудит безопасности и детальный разбор N1–N7 |
| [`core/ACCEPTANCE-PLAN.md`](core/ACCEPTANCE-PLAN.md) | План приёмки: инварианты, наборы тестов, evidence, лицензии, переименование |
| [`core/SUBAGENT-PLAN.md`](core/SUBAGENT-PLAN.md) | Детальный план локальных ролей `roles/local/*.md` |

## Принципы (целевые, не текущее состояние)

1. **Живая папка, не поддельная копия.** Пользователь уже открыл проект; цикл работает в нём через per-folder config.
2. **Снимок до первой правки.** Записи атомарные, откат конфликтно-безопасный: свежая правка владельца не затирается.
3. **Права — не из промпта.** Wire-enum `read_only|ask|full` (UI-label `read-only`), default `ask`, `never` отсутствует; `Local`/«Локально» — не режим и не состояние. Режим проверяет приложение; скилл не может его повысить. В engine это mapping на `careful/ultra` + allowlist.
4. **Никаких тихих действий.** Запись, сеть, установка пакетов и выход за папку — по выбранному режиму и подтверждению. Сеть в текущем engine не спрашивается — это gap; до `network-gate` сетевые действия в цикле выключены.
5. **Честный статус.** «Не проверено» ≠ «готово». Ошибка провайдера, закрытие окна и прерванный шаг не выдаются за успех. `stopped`/`aborted`/`partial` никогда не `completed`.
6. **Один цикл на проект.** В разных папках можно вести разные циклы; глобальный «Стоп» доступен всегда (UI fake — фаза 0.5, реальный engine — поздняя фаза 6). Межпапочный реестр — `lifecycle`. `Стоп` в composer/header/sidebar — одно действие и один `cycle.stop`; ранний срез — только `graceful`, `interrupt` — поздняя фаза при capability `interrupt`.
7. **Скилл — рецепт, не движок.** Цикл — возможность Harness; скилл описывает порядок работы.
8. **Локально по умолчанию.** Сервер — опционально и с отдельным подтверждением; в v0.0.2 серверный режим — поздняя фаза, opt-in.
9. **CLI-first.** Сначала безопасный CLI-цикл и рабочий `harness sidecar` (Фазы `1 → 2 → 2.5 → 3a`), затем desktop host security/bridge (`3b`) и Sqwidix GUI поверх рабочего sidecar (`4`); `fake-core` (`0.5`) сохраняется как офлайн UI test driver; обвязка — на клиенте, ядро — в CLI.
10. **Субагенты по умолчанию фоновые.** `maxTurns≈4`, вложенность off; сложные роли могут быть foreground или получить override. `maxTurns` должен маппиться в `Limits.steps`; сейчас mapping отсутствует.
11. **Settings — 10 разделов.** General, Appearance, Model, Subagents, Skills, Commands, Hooks, MCP, Usage, Data; `Ctrl+,` открывает Settings, deep-link `settings.<section>`, default General; Data не теряется.

## Что не входит в v0.0.2

- Marketplace/plugins, замена серверного роя и удалённой панели.
- Автоматическое повышение прав или обход staging/grants.
- Бесконечный повтор одной и той же ошибки.
- Обещание «секреты не читаются»: гарантируется только отсутствие логирования/экспорта/отправки без разрешения и redaction.
- Выдавать fake-core, документ или существование файла роли за работающую интеграцию.
- `never` как UI-режим, скрытый `full`, auto-submit `default`, таймаут с автоподстановкой ответа.
- Переписывание всех старых документов Harness под новое имя.

## Как читать

Сначала `SCOPE.md` — что входит и в какой фазе. Затем `DECISIONS.md` — что решено, что открыто и почему. `SECURITY-BLOCKERS.md` — что запрещает live writes. `PROTOCOL.md` — единые сообщения UI/sidecar. `FUNCTIONAL.md` — точное поведение. `DESIGN.md` — как это выглядит. `PLAN.md` — порядок, work items, test manifest и traceability matrix.
